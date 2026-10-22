#include "smartnas/api/Router.h"
#include "RouterInternal.h"
#include "smartnas/core/FileManager.h"
#include "smartnas/core/UploadStore.h"
#include "smartnas/utils/HashUtil.h"
#include "smartnas/db/DatabaseManager.h"
#include "smartnas/config/AppConfig.h"
#include "workflow/HttpUtil.h"
#include "workflow/WFTaskFactory.h"
#include "workflow/Workflow.h"
#include "workflow/Executor.h"
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cctype>
#include <map>
#include <stdexcept>

namespace smartnas::api {
using namespace detail;
namespace {
class UploadExecutor {
    Executor executor;
    std::array<ExecQueue, 4> queues;
    std::atomic<unsigned> next{0}, outstanding{0};
public:
    UploadExecutor() {
        if (executor.init(4) < 0) throw std::runtime_error("Upload executor unavailable");
        for (auto &queue : queues) if (queue.init() < 0) throw std::runtime_error("Upload queue unavailable");
    }
    ~UploadExecutor() { executor.deinit(); for (auto &queue : queues) queue.deinit(); }
    void submit(WFHttpTask *task, std::function<void()> work) {
        if (outstanding.fetch_add(1) >= 16) {
            outstanding.fetch_sub(1);
            task->get_resp()->add_header_pair("Retry-After", "1");
            send_json_error(task->get_resp(), "Upload queue busy; retry shortly", "503");
            return;
        }
        try {
            auto *go = WFTaskFactory::create_go_task(&queues[next.fetch_add(1) % queues.size()], &executor,
                [task, work = std::move(work)] {
                    try { work(); }
                    catch (...) { send_json_error(task->get_resp(), "Upload processing failed", "500"); }
                });
            go->set_callback([this, task](WFGoTask *finished) {
                if (finished->get_state() != WFT_STATE_SUCCESS)
                    send_json_error(task->get_resp(), "Upload worker unavailable", "503");
                outstanding.fetch_sub(1);
            });
            series_of(task)->push_back(go);
        } catch (...) { outstanding.fetch_sub(1); throw; }
    }
};
void schedule_upload(WFHttpTask *task, bool chunk, std::function<void()> work) {
    try {
        // Separate pools keep long whole-file verification from occupying all
        // chunk writers. Both execution and pending requests are bounded.
        static UploadExecutor chunks, control;
        (chunk ? chunks : control).submit(task, std::move(work));
    } catch (...) { send_json_error(task->get_resp(), "Upload worker unavailable", "503"); }
}
std::string storage_id(const std::string &owner, const std::string &hash) {
    const auto seed = owner + "\n" + hash;
    return utils::HashUtil::sha256(seed.data(), seed.size());
}
long long number(const std::string &value) {
    if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos)
        throw std::invalid_argument("Invalid upload number");
    return std::stoll(value);
}
std::map<std::string, std::string> headers(protocol::HttpRequest *req) {
    protocol::HttpHeaderCursor cursor(req);
    std::string key, value;
    std::map<std::string, std::string> result;
    while (cursor.next(key, value)) {
        std::transform(key.begin(), key.end(), key.begin(), [](unsigned char ch) { return std::tolower(ch); });
        result[key] = value;
    }
    return result;
}
}

void Router::handle_upload_init(WFHttpTask *task) {
    schedule_upload(task, false, [task] { perform_upload_init(task); });
}
void Router::handle_upload_chunk(WFHttpTask *task) {
    schedule_upload(task, true, [task] { perform_upload_chunk(task); });
}
void Router::handle_upload_merge(WFHttpTask *task) {
    schedule_upload(task, false, [task] { perform_upload_merge(task); });
}

void Router::perform_upload_init(WFHttpTask *task) {
    auto *req = task->get_req(); auto *resp = task->get_resp();
    const auto owner = get_authenticated_user(req);
    if (owner.empty()) { send_json_error(resp, "Authentication required", "401"); return; }
    const std::string uri = req->get_request_uri();
    const auto hash = get_query_value(uri, "hash");
    long long size, chunk, total;
    try {
        size = number(get_query_value(uri, "size"));
        chunk = number(get_query_value(uri, "chunkSize"));
        total = number(get_query_value(uri, "total"));
        if (!is_sha256_hex(hash) || chunk <= 0 || total > 1000000 ||
            total != size / chunk + (size % chunk != 0)) throw std::invalid_argument("Invalid upload dimensions");
    } catch (...) { send_json_error(resp, "Invalid hash, size or chunk count", "400"); return; }
    try {
        // Cleanup is best-effort: an unrelated stale file must not block uploads.
        try { core::cleanup_uploads(); } catch (...) {}
        std::lock_guard<std::mutex> content(core::FileManager::content_mutex(hash));
        core::FileMetadata existing;
        const bool owned = db::DatabaseManager::get_instance().get_user_file_metadata(owner, hash, existing) && !existing.deleted;
        if (owned && existing.file_size != static_cast<size_t>(size)) {
            send_json_error(resp, "Existing file size mismatch", "400"); return;
        }
        if (owned && core::FileManager::file_has_size(hash + ".bin", size)) {
            send_json(resp, "{\"status\":\"exists\"}"); return;
        }
        auto state = core::upload_state(storage_id(owner, hash));
        std::unique_lock<std::shared_mutex> gate(state->gate);
        if (!state->initialize(size, chunk, total)) {
            send_json_error(resp, "Cannot initialize upload; storage unavailable or pending publication uses different chunk parameters", "409"); return;
        }
        auto missing = state->missing();
        std::string body = "{\"status\":\"missing\",\"missing\":[";
        for (size_t i = 0; i < missing.size(); ++i) {
            if (i) body += ',';
            body += std::to_string(missing[i]);
        }
        send_json(resp, body + "]}");
    } catch (...) { send_json_error(resp, "Upload storage unavailable", "500"); }
}

void Router::perform_upload_chunk(WFHttpTask *task) {
    auto *req = task->get_req(); auto *resp = task->get_resp();
    const auto owner = get_authenticated_user(req);
    if (owner.empty()) { send_json_error(resp, "Authentication required", "401"); return; }
    auto h = headers(req);
    const auto hash = h["file-hash"];
    long long index;
    try {
        index = number(h["chunk-index"]);
        if (!is_sha256_hex(hash) || index >= 1000000) throw std::invalid_argument("Invalid chunk");
    } catch (...) { send_json_error(resp, "Invalid file hash or chunk index", "400"); return; }
    try {
        auto state = core::upload_state(storage_id(owner, hash));
        std::shared_lock<std::shared_mutex> gate(state->gate);
        if (!state->ready) { send_json_error(resp, "Upload session not initialized", "409"); return; }
        const void *body; size_t bytes;
        req->get_parsed_body(&body, &bytes);
        if (index >= state->total || bytes != static_cast<size_t>(std::min(state->chunk_size, state->size - index * state->chunk_size))) {
            send_json_error(resp, "Chunk size or index mismatch", "400"); return;
        }
        if (!state->write(index, body, bytes)) {
            send_json_error(resp, "Chunk write failed; check space, permissions or retry pending commit", "500"); return;
        }
        send_json(resp, "{\"status\":\"ok\"}");
    } catch (...) { send_json_error(resp, "Upload storage unavailable", "500"); }
}

void Router::perform_upload_merge(WFHttpTask *task) {
    auto *req = task->get_req(); auto *resp = task->get_resp();
    const auto owner = get_authenticated_user(req);
    if (owner.empty()) { send_json_error(resp, "Authentication required", "401"); return; }
    auto h = headers(req);
    const auto hash = h["file-hash"];
    const auto name = utils::HashUtil::url_decode(h["file-name"]);
    const auto directory = normalize_dir(utils::HashUtil::url_decode(h["directory"]));
    long long size, total;
    try {
        size = number(h["file-size"]); total = number(h["total-chunks"]);
        if (!is_sha256_hex(hash) || total > 1000000 || name.empty() ||
            name.find('/') != std::string::npos || name.find('\0') != std::string::npos)
            throw std::invalid_argument("Invalid merge");
    } catch (...) { send_json_error(resp, "Invalid merge headers", "400"); return; }
    try {
        std::lock_guard<std::mutex> content(core::FileManager::content_mutex(hash));
        auto &db = db::DatabaseManager::get_instance();
        auto state = core::upload_state(storage_id(owner, hash));
        std::unique_lock<std::shared_mutex> gate(state->gate);
        core::FileMetadata existing;
        const bool owned = db.get_user_file_metadata(owner, hash, existing) && !existing.deleted;
        if (owned && existing.file_size != static_cast<size_t>(size)) {
            send_json_error(resp, "Existing file size mismatch", "400"); return;
        }
        if (!owned && !db.folder_exists(owner, directory)) {
            send_json_error(resp, "Target folder no longer exists; select a folder and retry", "409"); return;
        }
        if (!owned || !core::FileManager::file_has_size(hash + ".bin", size)) {
            if (!state->ready || state->size != size || state->total != total) {
                send_json_error(resp, "Upload session unavailable or parameters changed; initialize again", "409"); return;
            }
            if (!state->missing().empty()) { send_json_error(resp, "Upload chunks are missing", "409"); return; }
            const auto digest = state->digest();
            if (digest.empty()) { send_json_error(resp, "Failed to read upload for verification", "500"); return; }
            if (digest != hash) {
                state->discard();
                send_json_error(resp, "Hash verification failed; reselect the file to upload again", "400"); return;
            }
            if (!state->publish(hash)) { send_json_error(resp, "Atomic publish failed; retry upload", "500"); return; }
        }
        if (!owned) {
            core::FileMetadata meta;
            meta.filename = name; meta.file_hash = hash; meta.file_size = size;
            meta.storage_path = config::AppConfig::get_instance().data_path(hash + ".bin").string();
            meta.upload_time = std::chrono::system_clock::now().time_since_epoch().count();
            meta.owner = owner; meta.directory = directory;
            if (!db.save_file_metadata(meta)) {
                const bool folder = db.folder_exists(owner, directory);
                send_json_error(resp, folder ? "Metadata commit failed; retry upload" :
                    "Target folder no longer exists; select a folder and retry", folder ? "500" : "409"); return;
            }
        }
        if (state->ready) state->discard();
        core::forget_upload(storage_id(owner, hash));
        send_json(resp, "{\"status\":\"success\",\"needsSummary\":" +
            std::string(owned && !existing.summary.empty() ? "false" : "true") + "}");
    } catch (...) { send_json_error(resp, "Upload storage unavailable", "500"); }
}
}
