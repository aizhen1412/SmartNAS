#include "smartnas/core/UploadStore.h"
#include "smartnas/core/FileManager.h"
#include "smartnas/config/AppConfig.h"
#include "smartnas/utils/HashUtil.h"
#include <chrono>
#include <fstream>
#include <unordered_map>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
#include <cerrno>
#include <stdexcept>
#include <regex>

namespace smartnas::core {
namespace {
std::mutex states_mutex;
std::unordered_map<std::string, std::shared_ptr<UploadState>> states;
bool regular(const std::filesystem::path &path) {
    std::error_code ec;
    return std::filesystem::is_regular_file(std::filesystem::symlink_status(path, ec)) && !ec;
}
bool write_all(int fd, const void *data, size_t size, off_t offset) {
    auto bytes = static_cast<const char *>(data);
    while (size) {
        const auto n = pwrite(fd, bytes, size, offset);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return false;
        bytes += n; size -= n; offset += n;
    }
    return true;
}
bool sync_path(const std::filesystem::path &path, bool directory = false) {
    int fd = open(path.c_str(), O_RDONLY | O_NOFOLLOW | (directory ? O_DIRECTORY : 0));
    if (fd < 0) return false;
    bool ok = fsync(fd) == 0; close(fd); return ok;
}
}

bool UploadState::discard() {
    ready = false;
    // Exact known targets only: an unexpected directory or file is not recursively removed.
    for (const auto *name : {"data.part", "done", "state", "publish.tmp"}) {
        if (unlink((path / name).c_str()) != 0 && errno != ENOENT) return false;
    }
    return true;
}

bool UploadState::initialize(long long bytes, long long chunk, int count) {
    if (std::filesystem::is_symlink(path.parent_path())) return false;
    std::filesystem::create_directories(path);
    if (std::filesystem::is_symlink(path)) return false;
    std::ifstream manifest(path / "state");
    std::string magic;
    long long stored_size = -1, stored_chunk = -1;
    int stored_total = -1;
    manifest >> magic >> stored_size >> stored_chunk >> stored_total;
    const bool matching = magic == "SMARTNAS-UPLOAD-1" && stored_size == bytes && stored_chunk == chunk && stored_total == count;
    const bool valid = matching && regular(path / "state") && regular(path / "data.part") && regular(path / "done") &&
        std::filesystem::file_size(path / "data.part") == static_cast<uintmax_t>(bytes) &&
        std::filesystem::file_size(path / "done") == static_cast<uintmax_t>(count);
    if (!valid) {
        // Published-but-uncommitted content must never be modified via a hard link.
        struct stat st{};
        if (lstat((path / "data.part").c_str(), &st) == 0 && st.st_nlink > 1) return false;
        if (!discard()) return false;
        int fd = open((path / "data.part").c_str(), O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW, 0600);
        if (fd < 0) return false;
        bool ok = ftruncate(fd, bytes) == 0 && fsync(fd) == 0;
        close(fd);
        if (!ok) return false;
        fd = open((path / "done").c_str(), O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW, 0600);
        if (fd < 0) return false;
        ok = ftruncate(fd, count) == 0 && fsync(fd) == 0;
        close(fd);
        if (!ok) return false;
        std::ofstream state(path / "state");
        state << "SMARTNAS-UPLOAD-1 " << bytes << ' ' << chunk << ' ' << count << '\n';
        state.close();
        if (!state || !sync_path(path / "state") || !sync_path(path, true) || !sync_path(path.parent_path(), true)) return false;
    }
    size = bytes; chunk_size = chunk; total = count; ready = true;
    std::filesystem::last_write_time(path / "state", std::filesystem::file_time_type::clock::now());
    return true;
}

std::vector<int> UploadState::missing() const {
    std::ifstream done(path / "done", std::ios::binary);
    if (!done) throw std::runtime_error("Upload checkpoint unavailable");
    std::vector<int> result;
    for (int i = 0; i < total; ++i) {
        char value = 0;
        if (!done.get(value)) throw std::runtime_error("Upload checkpoint incomplete");
        if (value != 1) result.push_back(i);
    }
    return result;
}

bool UploadState::write(int index, const void *data, size_t bytes) {
    std::lock_guard<std::mutex> lock(chunks[index % chunks.size()]);
    int fd = open((path / "data.part").c_str(), O_RDWR | O_NOFOLLOW);
    if (fd < 0) return false;
    struct stat st{};
    // Link count > 1 seals a verified file that may already be downloadable.
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_nlink != 1) { close(fd); return false; }
    int done = open((path / "done").c_str(), O_RDWR | O_NOFOLLOW);
    if (done < 0) { close(fd); return false; }
    char marker = 0;
    bool ok = pread(done, &marker, 1, index) == 1;
    // Only retries of durable chunks need invalidation before overwriting.
    if (ok && marker != 0) {
        marker = 0;
        ok = write_all(done, &marker, 1, index) && fdatasync(done) == 0;
    }
    if (ok) ok = write_all(fd, data, bytes, static_cast<off_t>(index) * chunk_size);
    if (ok) ok = checkpoint(fd, done, index);
    close(done); close(fd);
    std::error_code ec;
    std::filesystem::last_write_time(path / "state", std::filesystem::file_time_type::clock::now(), ec);
    return ok && !ec;
}

bool UploadState::checkpoint(int data_fd, int done_fd, int index) {
    auto ticket = std::make_shared<Checkpoint>();
    ticket->index = index;
    std::unique_lock<std::mutex> lock(checkpoint_mutex);
    pending.push_back(ticket);
    checkpoint_changed.notify_all();
    if (checkpoint_running) {
        checkpoint_changed.wait(lock, [&] { return ticket->finished; });
        return ticket->ok;
    }
    checkpoint_running = true;
    do {
        // Briefly gather concurrent writes. Success is acknowledged only after
        // both data and all completion markers in this group are durable.
        checkpoint_changed.wait_for(lock, std::chrono::milliseconds(1), [&] { return pending.size() >= 4; });
        std::vector<std::shared_ptr<Checkpoint>> group;
        group.swap(pending);
        lock.unlock();
        bool ok = fdatasync(data_fd) == 0;
        const char marker = 1;
        if (ok) for (const auto &item : group) {
            if (!write_all(done_fd, &marker, 1, item->index)) { ok = false; break; }
        }
        if (ok) ok = fdatasync(done_fd) == 0;
        lock.lock();
        for (const auto &item : group) { item->ok = ok; item->finished = true; }
        checkpoint_changed.notify_all();
    } while (!pending.empty());
    checkpoint_running = false;
    return ticket->ok;
}

std::string UploadState::digest() const {
    return utils::HashUtil::sha256_file((path / "data.part").string());
}

bool UploadState::publish(const std::string &hash) {
    const auto temporary = path / "publish.tmp";
    if (unlink(temporary.c_str()) != 0 && errno != ENOENT) return false;
    // A hard link avoids copying the complete file and retains a retry source
    // if the following database commit fails. Subsequent writes are sealed.
    if (link((path / "data.part").c_str(), temporary.c_str()) != 0) return false;
    const auto relative = std::filesystem::relative(temporary, config::AppConfig::get_instance().data_dir());
    return FileManager::publish_file(relative.string(), hash + ".bin");
}

void cleanup_uploads() {
    std::lock_guard<std::mutex> lock(states_mutex);
    static auto last = std::chrono::steady_clock::time_point{};
    const auto now = std::chrono::steady_clock::now();
    if (last != std::chrono::steady_clock::time_point{} && now - last < std::chrono::minutes(10)) return;
    last = now;
    const auto root = config::AppConfig::get_instance().data_dir() / ".uploads";
    const auto cutoff = std::filesystem::file_time_type::clock::now() - std::chrono::hours(24 * 7);
    // Legacy interrupted uploads have a strict generated name; arbitrary files
    // and final hash.bin blobs are never candidates for this cleanup.
    const std::regex legacy("^[0-9a-f]{64}(_chunk_[0-9]+(\\.tmp)?|\\.merge\\.tmp)$");
    for (const auto &entry : std::filesystem::directory_iterator(config::AppConfig::get_instance().data_dir())) {
        if (!entry.is_symlink() && entry.is_regular_file() &&
            std::regex_match(entry.path().filename().string(), legacy) && entry.last_write_time() < cutoff)
            std::filesystem::remove(entry.path());
    }
    for (auto it = states.begin(); it != states.end();) {
        if (it->second.use_count() == 1 && !std::filesystem::exists(it->second->path)) it = states.erase(it);
        else ++it;
    }
    if (!std::filesystem::exists(root) || std::filesystem::is_symlink(root)) return;
    for (const auto &entry : std::filesystem::directory_iterator(root)) {
        const std::string id = entry.path().filename().string();
        if (id.size() != 64 || id.find_first_not_of("0123456789abcdef") != std::string::npos ||
            entry.is_symlink() || !entry.is_directory()) continue;
        auto found = states.find(id);
        if (found != states.end() && found->second.use_count() > 1) continue;
        bool safe = true;
        auto newest = std::filesystem::last_write_time(entry.path());
        for (const auto &file : std::filesystem::directory_iterator(entry.path())) {
            auto name = file.path().filename().string();
            if ((name != "state" && name != "done" && name != "data.part" && name != "publish.tmp") ||
                file.is_symlink() || !file.is_regular_file()) { safe = false; break; }
            newest = std::max(newest, file.last_write_time());
        }
        if (!safe || newest >= cutoff) continue;
        UploadState stale; stale.path = entry.path();
        if (stale.discard()) {
            std::filesystem::remove(entry.path());
            states.erase(id);
        }
    }
}

std::shared_ptr<UploadState> upload_state(const std::string &id) {
    std::lock_guard<std::mutex> lock(states_mutex);
    auto &state = states[id];
    if (!state) {
        state = std::make_shared<UploadState>();
        state->path = config::AppConfig::get_instance().data_dir() / ".uploads" / id;
    }
    return state;
}
void forget_upload(const std::string &id) {
    std::lock_guard<std::mutex> lock(states_mutex);
    states.erase(id);
}
}
