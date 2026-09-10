#include "smartnas/core/FileManager.h"
#include "smartnas/config/AppConfig.h"
#include <fstream> // C++ 文件流库
#include <iostream>
#include <cstdio>
#include <cerrno>
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>
#include <filesystem>
#include <vector>
#include <array>
#include <iomanip>
#include <sstream>
#include <openssl/evp.h>

namespace smartnas
{
    namespace core
    {
        std::mutex &FileManager::content_mutex(const std::string &hash)
        {
            static std::array<std::mutex, 256> locks;
            return locks[std::hash<std::string>{}(hash) % locks.size()];
        }

        bool FileManager::publish_file(const std::string &temporary, const std::string &final_name)
        {
            const auto &config = smartnas::config::AppConfig::get_instance();
            const auto from = config.data_path(temporary);
            const auto to = config.data_path(final_name);
            const int fd = open(from.c_str(), O_RDONLY);
            if (fd < 0) return false;
            const bool synced = fsync(fd) == 0;
            close(fd);
            if (!synced || rename(from.c_str(), to.c_str()) != 0) return false;
            const int dir = open(config.data_dir().c_str(), O_RDONLY | O_DIRECTORY);
            if (dir < 0) return false;
            const bool durable = fsync(dir) == 0;
            close(dir);
            return durable;
        }

        bool FileManager::delete_file(const std::string &filename)
        {
            std::string filepath = smartnas::config::AppConfig::get_instance().data_path(filename).string();
            // unlink never removes a directory; missing content is already deleted.
            if (unlink(filepath.c_str()) != 0 && errno != ENOENT)
            {
                std::cerr << "[FileManager] 错误: 无法删除文件 -> " << filepath << std::endl;
                return false;
            }
            std::cout << "[FileManager] 成功删除文件: " << filepath << std::endl;
            return true;
        }

        bool FileManager::file_has_size(const std::string &filename, size_t expected_size)
        {
            const auto path = smartnas::config::AppConfig::get_instance().data_path(filename);
            std::error_code error;
            if (!std::filesystem::is_regular_file(std::filesystem::symlink_status(path, error)) || error)
                return false;
            const auto size = std::filesystem::file_size(path, error);
            return !error && size == expected_size;
        }

        size_t FileManager::get_file_size(const std::string &filename)
        {
            std::string filepath = smartnas::config::AppConfig::get_instance().data_path(filename).string();
            struct stat stat_buf;
            if (stat(filepath.c_str(), &stat_buf) == 0)
            {
                return stat_buf.st_size;
            }
            return 0;
        }

    } // namespace core
} // namespace smartnas
