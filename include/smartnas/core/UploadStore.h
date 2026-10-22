#pragma once
#include <array>
#include <condition_variable>
#include <filesystem>
#include <memory>
#include <mutex>
#include <shared_mutex>
#include <string>
#include <vector>

namespace smartnas::core {
// gate excludes initialize/publish/cleanup; different chunk offsets can write concurrently.
struct UploadState {
    std::shared_mutex gate;
    std::array<std::mutex, 64> chunks;
    struct Checkpoint { int index; bool finished = false, ok = false; };
    std::mutex checkpoint_mutex;
    std::condition_variable checkpoint_changed;
    std::vector<std::shared_ptr<Checkpoint>> pending;
    bool checkpoint_running = false;
    long long size = 0, chunk_size = 0;
    int total = 0;
    bool ready = false;
    std::filesystem::path path;
    bool initialize(long long bytes, long long chunk, int count);
    std::vector<int> missing() const;
    bool write(int index, const void *data, size_t bytes);
    bool checkpoint(int data_fd, int done_fd, int index);
    bool publish(const std::string &hash);
    bool discard();
    std::string digest() const;
};
std::shared_ptr<UploadState> upload_state(const std::string &id);
void forget_upload(const std::string &id);
// Only expired, recognized upload directories are removed; never .bin files.
void cleanup_uploads();
}
