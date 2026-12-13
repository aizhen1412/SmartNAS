#include "smartnas/db/DatabaseManager.h"
#include <chrono>
#include <iostream>
#include <string>

namespace smartnas
{
    namespace db
    {

        void DatabaseManager::record_transfer(const std::string &owner, const std::string &purpose,
                                              const core::FileMetadata &file)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            sqlite3_stmt *stmt = nullptr;
            if (sqlite3_prepare_v2(db_, "INSERT INTO drive_activity(owner,kind,path) VALUES(?,?,?)",
                                   -1, &stmt, nullptr) != SQLITE_OK) return;
            const auto path = (file.directory == "/" ? "" : file.directory) + "/" + file.filename;
            sqlite3_bind_text(stmt, 1, owner.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(stmt, 2, purpose.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(stmt, 3, path.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_step(stmt);
            sqlite3_finalize(stmt);
        }

        bool DatabaseManager::recent_activity(const std::string &owner, const std::string &kind,
                                              const std::string &query, int offset, std::vector<Activity> &rows)
        {
            auto reader = read_connection();
            sqlite3_stmt *stmt = nullptr;
            const char *sql =
                "SELECT occurred,kind,path,destination FROM drive_activity WHERE owner=?1 "
                "AND (?2='' OR kind=?2) AND (?3='' OR instr(lower(path),lower(?3)) OR instr(lower(destination),lower(?3))) "
                "ORDER BY id DESC LIMIT 51 OFFSET ?4";
            if (sqlite3_prepare_v2(reader.get(), sql, -1, &stmt, nullptr) != SQLITE_OK) return false;
            sqlite3_bind_text(stmt, 1, owner.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(stmt, 2, kind.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(stmt, 3, query.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_int(stmt, 4, offset);
            int status;
            auto column = [&](int i) { return reinterpret_cast<const char *>(sqlite3_column_text(stmt, i)); };
            while ((status = sqlite3_step(stmt)) == SQLITE_ROW)
                rows.push_back({column(0), column(1), column(2), column(3)});
            sqlite3_finalize(stmt);
            return status == SQLITE_DONE;
        }

        // Bind the mutation to the exact record displayed in a confirmation dialog.
        bool DatabaseManager::apply_confirmed_action(const std::string &owner, const std::string &hash,
            const std::string &time, const std::string &name, const std::string &source, const std::string &target)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            const bool trash = target.empty();
            std::string sql = trash ? "UPDATE files SET deleted=1,deleted_time=?6 " : "UPDATE files SET directory=?6 ";
            sql += "WHERE owner=?1 AND file_hash=?2 AND deleted=0 AND CAST(upload_time AS TEXT)=?3 "
                   "AND file_name=?4 AND directory=?5 ";
            if (!trash)
                sql += "AND (?6='/' OR EXISTS(SELECT 1 FROM folders WHERE owner=?1 AND path=?6)) "
                       "AND NOT EXISTS(SELECT 1 FROM files WHERE owner=?1 AND deleted=0 AND directory=?6 AND file_name=?4)";
            sqlite3_stmt *stmt = nullptr;
            if (sqlite3_prepare_v2(db_, sql.c_str(), -1, &stmt, nullptr) != SQLITE_OK) return false;
            int n = 1;
            for (const auto *value : {&owner, &hash, &time, &name, &source})
                sqlite3_bind_text(stmt, n++, value->c_str(), -1, SQLITE_TRANSIENT);
            if (trash) sqlite3_bind_int64(stmt, 6, std::chrono::system_clock::now().time_since_epoch().count());
            else sqlite3_bind_text(stmt, 6, target.c_str(), -1, SQLITE_TRANSIENT);
            bool ok = sqlite3_step(stmt) == SQLITE_DONE && sqlite3_changes(db_) == 1;
            sqlite3_finalize(stmt);
            return ok;
        }

        DatabaseManager::PurgeResult DatabaseManager::purge_deleted_file(
            const std::string &hash, const std::string &username,
            const std::function<bool()> &remove_content)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            if (sqlite3_exec(db_, "BEGIN IMMEDIATE;", nullptr, nullptr, nullptr) != SQLITE_OK)
                return PurgeResult::Error;
            auto rollback = [&](PurgeResult result) {
                sqlite3_exec(db_, "ROLLBACK;", nullptr, nullptr, nullptr);
                return result;
            };
            sqlite3_stmt *stmt = nullptr;
            const char *sql = "DELETE FROM files WHERE file_hash = ? AND owner = ? AND deleted = 1;";
            if (sqlite3_prepare_v2(db_, sql, -1, &stmt, nullptr) != SQLITE_OK)
                return rollback(PurgeResult::Error);
            sqlite3_bind_text(stmt, 1, hash.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(stmt, 2, username.c_str(), -1, SQLITE_TRANSIENT);
            const bool removed = sqlite3_step(stmt) == SQLITE_DONE;
            const int changes = sqlite3_changes(db_);
            sqlite3_finalize(stmt);
            if (!removed) return rollback(PurgeResult::Error);
            if (!changes) return rollback(PurgeResult::NotFound);

            // Include active files, other trash entries and legacy owners. The
            // transaction also prevents restore racing the last-reference check.
            if (sqlite3_prepare_v2(db_, "SELECT COUNT(*) FROM files WHERE file_hash = ?;",
                                   -1, &stmt, nullptr) != SQLITE_OK)
                return rollback(PurgeResult::Error);
            sqlite3_bind_text(stmt, 1, hash.c_str(), -1, SQLITE_TRANSIENT);
            const bool counted = sqlite3_step(stmt) == SQLITE_ROW;
            const int references = counted ? sqlite3_column_int(stmt, 0) : -1;
            sqlite3_finalize(stmt);
            if (!counted) return rollback(PurgeResult::Error);
            try
            {
                if (references == 0 && !remove_content())
                    return rollback(PurgeResult::Error);
            }
            catch (...)
            {
                return rollback(PurgeResult::Error);
            }
            if (sqlite3_exec(db_, "COMMIT;", nullptr, nullptr, nullptr) != SQLITE_OK)
                return rollback(PurgeResult::Error);
            return PurgeResult::Success;
        }

        bool DatabaseManager::soft_delete_file_metadata(const std::string &hash, const std::string &username)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            long long now = std::chrono::system_clock::now().time_since_epoch().count();
            std::string sql = "UPDATE files SET deleted = 1, deleted_time = ? WHERE file_hash = ? AND owner = ? AND deleted = 0;";
            sqlite3_stmt *stmt;
            bool success = false;
            if (sqlite3_prepare_v2(db_, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_int64(stmt, 1, now);
                sqlite3_bind_text(stmt, 2, hash.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 3, username.c_str(), -1, SQLITE_TRANSIENT);
                success = sqlite3_step(stmt) == SQLITE_DONE && sqlite3_changes(db_) > 0;
                sqlite3_finalize(stmt);
            }
            return success;
        }

        DatabaseManager::RestoreResult DatabaseManager::restore_file_metadata(
            const std::string &hash, const std::string &username)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            // Atomically restore just the newest record, only if no active copy
            // exists. Older trash records remain untouched for explicit cleanup.
            const char *sql =
                "UPDATE files SET deleted = 0, deleted_time = 0 WHERE id = "
                "(SELECT id FROM files WHERE file_hash = ?1 AND owner = ?2 AND deleted = 1 ORDER BY id DESC LIMIT 1) "
                "AND NOT EXISTS (SELECT 1 FROM files WHERE file_hash = ?1 AND owner = ?2 AND deleted = 0);";
            sqlite3_stmt *stmt = nullptr;
            if (sqlite3_prepare_v2(db_, sql, -1, &stmt, nullptr) != SQLITE_OK)
                return RestoreResult::Error;
            sqlite3_bind_text(stmt, 1, hash.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(stmt, 2, username.c_str(), -1, SQLITE_TRANSIENT);
            const bool updated = sqlite3_step(stmt) == SQLITE_DONE;
            const int changes = sqlite3_changes(db_);
            sqlite3_finalize(stmt);
            if (!updated) return RestoreResult::Error;
            if (changes == 1) return RestoreResult::Success;

            if (sqlite3_prepare_v2(db_,
                "SELECT EXISTS(SELECT 1 FROM files WHERE file_hash = ? AND owner = ? AND deleted = 0);",
                -1, &stmt, nullptr) != SQLITE_OK)
                return RestoreResult::Error;
            sqlite3_bind_text(stmt, 1, hash.c_str(), -1, SQLITE_TRANSIENT);
            sqlite3_bind_text(stmt, 2, username.c_str(), -1, SQLITE_TRANSIENT);
            const bool checked = sqlite3_step(stmt) == SQLITE_ROW;
            const bool active = checked && sqlite3_column_int(stmt, 0) != 0;
            sqlite3_finalize(stmt);
            if (!checked) return RestoreResult::Error;
            return active ? RestoreResult::Conflict : RestoreResult::NotFound;
        }

        bool DatabaseManager::rename_file(const std::string &username, const std::string &hash, const std::string &new_name)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            std::string sql = "UPDATE files SET file_name = ? WHERE file_hash = ? AND owner = ? AND deleted = 0;";
            sqlite3_stmt *stmt;
            bool success = false;
            if (sqlite3_prepare_v2(db_, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_text(stmt, 1, new_name.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 2, hash.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 3, username.c_str(), -1, SQLITE_TRANSIENT);
                success = sqlite3_step(stmt) == SQLITE_DONE && sqlite3_changes(db_) > 0;
                sqlite3_finalize(stmt);
            }
            return success;
        }

        bool DatabaseManager::move_file(const std::string &username, const std::string &hash, const std::string &directory)
        {
            std::lock_guard<std::mutex> lock(mtx_);
            std::string sql = "UPDATE files SET directory = ? WHERE file_hash = ? AND owner = ? AND deleted = 0;";
            sqlite3_stmt *stmt;
            bool success = false;
            if (sqlite3_prepare_v2(db_, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_text(stmt, 1, directory.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 2, hash.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 3, username.c_str(), -1, SQLITE_TRANSIENT);
                success = sqlite3_step(stmt) == SQLITE_DONE && sqlite3_changes(db_) > 0;
                sqlite3_finalize(stmt);
            }
            return success;
        }

    } // namespace db
} // namespace smartnas
