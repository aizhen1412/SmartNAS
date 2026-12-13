#include "smartnas/db/DatabaseManager.h"
#include <chrono>
#include "smartnas/utils/HashUtil.h"
#include <string>
#include <vector>

namespace smartnas
{
    namespace db
    {

        bool DatabaseManager::create_folder(const std::string &username, const std::string &path)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            long long now = std::chrono::system_clock::now().time_since_epoch().count();
            std::string sql = "INSERT OR IGNORE INTO folders (owner, path, created_time) VALUES (?, ?, ?);";
            sqlite3_stmt *stmt;
            bool success = false;
            if (sqlite3_prepare_v2(db_, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_text(stmt, 1, username.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 2, path.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_int64(stmt, 3, now);
                success = sqlite3_step(stmt) == SQLITE_DONE;
                sqlite3_finalize(stmt);
            }
            return success;
        }

        bool DatabaseManager::delete_folder(const std::string &username, const std::string &path)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            const std::string child_prefix = path + "/";
            std::string check_sql =
                "SELECT EXISTS(SELECT 1 FROM folders WHERE owner = ?1 AND substr(path, 1, length(?2)) = ?2 COLLATE BINARY) "
                "OR EXISTS(SELECT 1 FROM files WHERE owner = ?3 AND NOT EXISTS(SELECT 1 FROM folder_bin WHERE owner=?3 AND batch=files.deleted_time) AND (directory = ?4 OR substr(directory, 1, length(?5)) = ?5 COLLATE BINARY));";
            sqlite3_stmt *check_stmt;
            if (sqlite3_prepare_v2(db_, check_sql.c_str(), -1, &check_stmt, nullptr) != SQLITE_OK)
                return false;
            sqlite3_bind_text(check_stmt, 1, username.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(check_stmt, 2, child_prefix.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(check_stmt, 3, username.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(check_stmt, 4, path.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(check_stmt, 5, child_prefix.c_str(), -1, SQLITE_TRANSIENT);
            const bool checked = sqlite3_step(check_stmt) == SQLITE_ROW;
            const bool has_contents = !checked || sqlite3_column_int(check_stmt, 0) != 0;
            sqlite3_finalize(check_stmt);
            if (has_contents)
                return false;

            std::string sql = "DELETE FROM folders WHERE owner = ? AND path = ?;";
            sqlite3_stmt *stmt;
            bool success = false;
            if (sqlite3_prepare_v2(db_, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_text(stmt, 1, username.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 2, path.c_str(), -1, SQLITE_TRANSIENT);
                success = sqlite3_step(stmt) == SQLITE_DONE && sqlite3_changes(db_) > 0;
                sqlite3_finalize(stmt);
            }
            return success;
        }

        bool DatabaseManager::move_folder(const std::string &username, const std::string &path, const std::string &new_path)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            if (path.empty() || new_path.empty() || path == "/" || path == new_path)
                return false;

            const std::string child_prefix = path + "/";
            if (new_path.rfind(path + "/", 0) == 0)
                return false;

            if (sqlite3_exec(db_, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr) != SQLITE_OK)
                return false;

            auto update_paths = [&](const char *sql) -> bool
            {
                sqlite3_stmt *stmt = nullptr;
                if (sqlite3_prepare_v2(db_, sql, -1, &stmt, nullptr) != SQLITE_OK)
                    return false;
                sqlite3_bind_text(stmt, 1, new_path.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 2, path.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 3, username.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 4, path.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 5, child_prefix.c_str(), -1, SQLITE_TRANSIENT);
                const bool ok = sqlite3_step(stmt) == SQLITE_DONE;
                sqlite3_finalize(stmt);
                return ok;
            };

            const bool folders_ok = update_paths(
                "UPDATE folders SET path = ? || substr(path, length(?) + 1) "
                "WHERE owner = ?3 AND (path = ?4 OR substr(path, 1, length(?5)) = ?5 COLLATE BINARY);");
            const bool folder_found = folders_ok && sqlite3_changes(db_) > 0;
            const bool files_ok = folder_found && update_paths(
                "UPDATE files SET directory = ? || substr(directory, length(?) + 1) "
                "WHERE owner = ?3 AND (directory = ?4 OR substr(directory, 1, length(?5)) = ?5 COLLATE BINARY);");
            if (!files_ok || sqlite3_exec(db_, "COMMIT;", nullptr, nullptr, nullptr) != SQLITE_OK)
            {
                sqlite3_exec(db_, "ROLLBACK;", nullptr, nullptr, nullptr);
                return false;
            }
            return true;
        }

        bool DatabaseManager::folder_exists(const std::string &username, const std::string &path)
        {
            if (path == "/") return true;
            std::lock_guard<std::mutex> lock(mtx_);
            sqlite3_stmt *stmt = nullptr;
            if (sqlite3_prepare_v2(db_, "SELECT 1 FROM folders WHERE owner=? AND path=?;", -1, &stmt, nullptr) != SQLITE_OK)
                return false;
            sqlite3_bind_text(stmt, 1, username.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(stmt, 2, path.c_str(), -1, SQLITE_TRANSIENT);
            const bool found = sqlite3_step(stmt) == SQLITE_ROW;
            sqlite3_finalize(stmt);
            return found;
        }

        std::vector<smartnas::core::FolderMetadata> DatabaseManager::get_user_folders(const std::string &username, const std::string &directory)
        {
            auto reader = read_connection();
            auto *db = reader.get();
            std::vector<smartnas::core::FolderMetadata> folders;
            std::string prefix = directory == "/" ? "/" : directory + "/";
            std::string upper = prefix; upper.back() = '0';
            std::string sql = "SELECT path, created_time FROM folders WHERE owner = ?1";
            if (!directory.empty()) sql += " AND path > ?2 COLLATE BINARY AND path < ?3 COLLATE BINARY AND instr(substr(path,length(?2)+1),'/')=0";
            sql += " ORDER BY path;";
            sqlite3_stmt *stmt;
            if (sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_text(stmt, 1, username.c_str(), -1, SQLITE_TRANSIENT);
                if (!directory.empty()) {
                    sqlite3_bind_text(stmt, 2, prefix.c_str(), -1, SQLITE_TRANSIENT);
                    sqlite3_bind_text(stmt, 3, upper.c_str(), -1, SQLITE_TRANSIENT);
                }
                while (sqlite3_step(stmt) == SQLITE_ROW)
                {
                    smartnas::core::FolderMetadata folder;
                    folder.path = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 0));
                    folder.created_time = sqlite3_column_int64(stmt, 1);
                    folders.push_back(folder);
                }
                sqlite3_finalize(stmt);
            }
            return folders;
        }


        // The read and the conditional write use the same snapshot algorithm.
        // Include row IDs to detect replacement even when names are unchanged.
        bool DatabaseManager::trash_tree(const std::string &owner, const std::string &root,
                                         const std::string &expected, TreeSnapshot &tree)
        {
            if (root.size() < 2 || root.front() != '/' || root.back() == '/') return false;
            std::lock_guard<std::mutex> lock(mtx_);
            if (sqlite3_exec(db_, "BEGIN IMMEDIATE", nullptr, nullptr, nullptr) != SQLITE_OK) return false;
            auto rollback = [&] { sqlite3_exec(db_, "ROLLBACK", nullptr, nullptr, nullptr); return false; };
            const char *sql = R"SQL(
                SELECT 0,id,path,'',created_time FROM folders WHERE owner=?1
                    AND (path=?2 OR instr(path,?2||'/')=1)
                UNION ALL
                SELECT 1,id,directory,file_name,upload_time FROM files WHERE owner=?1 AND deleted=0
                    AND (directory=?2 OR instr(directory,?2||'/')=1)
                ORDER BY 1,2
            )SQL";
            sqlite3_stmt *stmt = nullptr;
            if (sqlite3_prepare_v2(db_, sql, -1, &stmt, nullptr) != SQLITE_OK) return rollback();
            sqlite3_bind_text(stmt, 1, owner.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(stmt, 2, root.c_str(), -1, SQLITE_TRANSIENT);
            std::string signature;
            bool found = false;
            int result;
            while ((result = sqlite3_step(stmt)) == SQLITE_ROW)
            {
                const bool file = sqlite3_column_int(stmt, 0);
                if (file) ++tree.files;
                else ++tree.folders;
                for (int i=0; i<5; ++i)
                {
                    auto text = reinterpret_cast<const char *>(sqlite3_column_text(stmt, i));
                    if (!file && i == 2 && text && root == text) found = true;
                    int size = sqlite3_column_bytes(stmt, i);
                    signature += std::to_string(size) + ":";
                    if (text) signature.append(text, size);
                }
            }
            sqlite3_finalize(stmt);
            if (result != SQLITE_DONE || !found) return rollback();
            tree.version = utils::HashUtil::sha256(signature.data(), signature.size());
            if (!expected.empty())
            {
                if (tree.version != expected) return rollback();
                const auto stamp = std::chrono::system_clock::now().time_since_epoch().count();
                for (const char *change : {
                    "INSERT INTO folder_bin SELECT owner,?3,?2,path,created_time FROM folders WHERE owner=?1 AND (path=?2 OR instr(path,?2||'/')=1)",
                    "UPDATE files SET deleted=1,deleted_time=?3 WHERE owner=?1 AND deleted=0 AND (directory=?2 OR instr(directory,?2||'/')=1)",
                    "DELETE FROM folders WHERE owner=?1 AND (path=?2 OR instr(path,?2||'/')=1)"})
                {
                    if (sqlite3_prepare_v2(db_, change, -1, &stmt, nullptr) != SQLITE_OK) return rollback();
                    sqlite3_bind_text(stmt, 1, owner.c_str(), -1, SQLITE_TRANSIENT);
                    sqlite3_bind_text(stmt, 2, root.c_str(), -1, SQLITE_TRANSIENT);
                    if (sqlite3_bind_parameter_count(stmt) == 3) sqlite3_bind_int64(stmt, 3, stamp);
                    result = sqlite3_step(stmt);
                    sqlite3_finalize(stmt);
                    if (result != SQLITE_DONE) return rollback();
                }
            }
            if (sqlite3_exec(db_, "COMMIT", nullptr, nullptr, nullptr) != SQLITE_OK) return rollback();
            return true;
        }

        std::vector<core::FolderMetadata> DatabaseManager::trashed_trees(const std::string &owner)
        {
            auto reader = read_connection();
            std::vector<core::FolderMetadata> rows;
            sqlite3_stmt *stmt = nullptr;
            if (sqlite3_prepare_v2(reader.get(),
                "SELECT root,batch FROM folder_bin WHERE owner=? AND path=root ORDER BY batch DESC",
                -1, &stmt, nullptr) != SQLITE_OK) return rows;
            sqlite3_bind_text(stmt, 1, owner.c_str(), -1, SQLITE_TRANSIENT);
            while (sqlite3_step(stmt) == SQLITE_ROW)
            {
                core::FolderMetadata row;
                row.path = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 0));
                row.created_time = sqlite3_column_int64(stmt, 1);
                rows.push_back(row);
            }
            sqlite3_finalize(stmt);
            return rows;
        }

        bool DatabaseManager::restore_tree(const std::string &owner, const std::string &batch)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            if (sqlite3_exec(db_, "BEGIN IMMEDIATE", nullptr, nullptr, nullptr) != SQLITE_OK) return false;
            auto rollback = [&] { sqlite3_exec(db_, "ROLLBACK", nullptr, nullptr, nullptr); return false; };
            // Merge existing directories, but never replace live content.
            for (const char *sql : {
                "SELECT 1 FROM files old JOIN files live ON live.owner=old.owner AND live.deleted=0 "
                "AND (live.file_hash=old.file_hash OR (live.directory=old.directory AND live.file_name=old.file_name)) "
                "WHERE old.owner=?1 AND old.deleted=1 AND old.deleted_time=?2 LIMIT 1",
                "INSERT OR IGNORE INTO folders(owner,path,created_time) "
                "WITH RECURSIVE dirs(path,rest) AS (SELECT '',substr(root,2)||'/' FROM folder_bin "
                "WHERE owner=?1 AND batch=?2 AND root=path UNION ALL "
                "SELECT path||'/'||substr(rest,1,instr(rest,'/')-1),substr(rest,instr(rest,'/')+1) FROM dirs WHERE rest<>'') "
                "SELECT ?1,path,?2 FROM dirs WHERE path<>'' AND rest<>''",
                "INSERT OR IGNORE INTO folders(owner,path,created_time) SELECT owner,path,created_time FROM folder_bin WHERE owner=?1 AND batch=?2",
                "UPDATE files SET deleted=0,deleted_time=0 WHERE owner=?1 AND deleted=1 AND deleted_time=?2",
                "DELETE FROM folder_bin WHERE owner=?1 AND batch=?2"})
            {
                sqlite3_stmt *stmt = nullptr;
                if (sqlite3_prepare_v2(db_, sql, -1, &stmt, nullptr) != SQLITE_OK) return rollback();
                sqlite3_bind_text(stmt, 1, owner.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 2, batch.c_str(), -1, SQLITE_TRANSIENT);
                const auto status = sqlite3_step(stmt);
                sqlite3_finalize(stmt);
                if (status != SQLITE_DONE) return rollback();
            }
            if (!sqlite3_changes(db_) || sqlite3_exec(db_, "COMMIT", nullptr, nullptr, nullptr) != SQLITE_OK)
                return rollback();
            return true;
        }
    } // namespace db
} // namespace smartnas
