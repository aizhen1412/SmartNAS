// Test-only LD_PRELOAD shim; production has no test-specific branches.
#include <atomic>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <dlfcn.h>
#include <fcntl.h>
#include <unistd.h>
#include <cstdio>

extern "C" int fdatasync(int fd) {
    static auto original = reinterpret_cast<int(*)(int)>(dlsym(RTLD_NEXT, "fdatasync"));
    static std::atomic<bool> failed{false};
    char link[64], path[4096];
    std::snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
    const auto n = readlink(link, path, sizeof(path) - 1);
    if (n > 0) {
        path[n] = '\0';
        const auto name = std::strrchr(path, '/');
        const bool data = name && std::strcmp(name, "/data.part") == 0;
        const bool done = name && std::strcmp(name, "/done") == 0;
        if (data || done) {
            if (const auto trace = std::getenv("SMARTNAS_TEST_SYNC_TRACE")) {
                const int log = open(trace, O_WRONLY | O_CREAT | O_APPEND, 0600);
                if (log >= 0) { const char mark = data ? 'D' : 'M'; write(log, &mark, 1); close(log); }
            }
            if (const auto mode = std::getenv("SMARTNAS_TEST_SYNC_MODE")) {
                if ((data && std::strcmp(mode, "fail-data") == 0) || (done && std::strcmp(mode, "fail-marker") == 0)) {
                    if (!failed.exchange(true)) { errno = EIO; return -1; }
                }
                if (data && std::strcmp(mode, "slow") == 0) usleep(200000);
            }
        }
    }
    return original(fd);
}
