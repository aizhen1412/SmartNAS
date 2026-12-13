#pragma once
#include <sqlite3.h>
#include <string>
#include <mutex>
#include <vector>
#include <functional>
#include <array>
#include <atomic>
#include <unordered_map>
#include "smartnas/core/FileMetadata.h"
#include "smartnas/core/User.h"

namespace smartnas
{
    namespace db
    {

        class DatabaseManager
        {
        public:
            static DatabaseManager &get_instance();
            ~DatabaseManager();

            // 初始化：创建表结构
            bool init(const std::string &db_path);

            // --- 用户相关 ---
            bool configure_single_owner(const std::string &configured_owner, const std::string &initial_password);
            bool is_owner(const std::string &username) const { return !owner_.empty() && username == owner_; }
            const std::string &owner_name() const { return owner_; }
            bool authenticate_user(const std::string &username, const std::string &password);

            // --- 文件元数据、查询与变更 ---
            struct Activity { std::string time, kind, path, destination; };
            bool recent_activity(const std::string &, const std::string &, const std::string &, int, std::vector<Activity> &);
            void record_transfer(const std::string &, const std::string &, const core::FileMetadata &);
            bool apply_confirmed_action(const std::string &, const std::string &, const std::string &,
                                        const std::string &, const std::string &, const std::string &);
            bool save_file_metadata(const core::FileMetadata &meta);
            bool folder_exists(const std::string &username, const std::string &path);
            bool update_file_summary(const std::string &owner, const std::string &hash, const std::string &summary);
            bool update_file_tags(const std::string &owner, const std::string &hash, const std::string &tags);
            bool get_file_metadata(const std::string &hash, core::FileMetadata &out_meta);
            bool get_user_file_metadata(const std::string &username, const std::string &hash, core::FileMetadata &out_meta);
            enum class PurgeResult { Success, NotFound, Error };
            // The callback must not call DatabaseManager: the transaction lock is held.
            PurgeResult purge_deleted_file(const std::string &hash, const std::string &username,
                                           const std::function<bool()> &remove_content);
            bool soft_delete_file_metadata(const std::string &hash, const std::string &username);
            enum class RestoreResult { Success, Conflict, NotFound, Error };
            RestoreResult restore_file_metadata(const std::string &hash, const std::string &username);
            bool rename_file(const std::string &username, const std::string &hash, const std::string &new_name);
            bool move_file(const std::string &username, const std::string &hash, const std::string &directory);
            bool exists(const std::string &hash);
            bool user_has_file(const std::string &username, const std::string &hash);
            std::vector<core::FileMetadata> get_user_files(const std::string &username, const std::string &directory = "/", bool include_deleted = false);
            std::vector<core::FileMetadata> get_all_user_files(const std::string &username, bool include_deleted = false);
            std::vector<core::FileMetadata> get_deleted_files(const std::string &username);
            std::vector<core::FileMetadata> get_file_page(const std::string &owner, const std::string &directory,
                bool deleted, const std::string &query, const std::string &sort, bool descending,
                int limit, int offset, long long &total, long long &summaries,
                const std::string &cursor, std::string &next_cursor, const std::string &kind = "");
            long long get_user_storage_usage(const std::string &username);
            std::vector<core::FileMetadata> search_files_by_summary(const std::string &owner, const std::string &keyword);

            // --- 文件夹 ---
            struct TreeSnapshot { std::string version; int files=0, folders=0; };
            bool trash_tree(const std::string &, const std::string &, const std::string &, TreeSnapshot &);
            bool restore_tree(const std::string &, const std::string &);
            std::vector<core::FolderMetadata> trashed_trees(const std::string &);
            bool create_folder(const std::string &username, const std::string &path);
            bool delete_folder(const std::string &username, const std::string &path);
            bool move_folder(const std::string &username, const std::string &path, const std::string &new_path);
            std::vector<core::FolderMetadata> get_user_folders(const std::string &username, const std::string &directory = "");


        private:
            DatabaseManager() : db_(nullptr) {}
            bool create_owner(const std::string &username, const std::string &password);
            std::string owner_;
            bool search_fts_ = false;
            sqlite3 *db_;
            std::mutex mtx_;
            struct ReadSlot {
                sqlite3 *db = nullptr;
                std::mutex mutex;
                int version = -1;
                std::unordered_map<std::string, long long> counts;
            };
            struct ReadLease {
                ReadSlot &slot;
                std::unique_lock<std::mutex> lock;
                sqlite3 *get() const { return slot.db; }
            };
            std::array<ReadSlot, 4> readers_;
            std::atomic<unsigned> next_reader_{0};
            ReadLease read_connection();
        };

    } // namespace db
} // namespace smartnas
