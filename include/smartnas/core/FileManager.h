#pragma once
#include <string>
#include <mutex>

namespace smartnas
{
    namespace core
    {

        class FileManager
        {
        public:
            static std::mutex &content_mutex(const std::string &hash);
            static bool publish_file(const std::string &temporary, const std::string &final_name);
            static bool delete_file(const std::string &filename);

            // 文件大小检查
            static size_t get_file_size(const std::string &filename);
            static bool file_has_size(const std::string &filename, size_t expected_size);
        };

    } // namespace core
} // namespace smartnas
