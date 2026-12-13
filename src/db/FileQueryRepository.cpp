#include "smartnas/db/DatabaseManager.h"
#include "smartnas/utils/HashUtil.h"
#include <string>
#include <vector>
#include <stdexcept>
#include <memory>

namespace {
std::string file_kind_filter(const std::string &kind) {
    if (kind.empty() || kind == "all") return "";
    auto matches = [](std::initializer_list<const char *> extensions) {
        std::string clause;
        for (auto extension : extensions) {
            if (!clause.empty()) clause += " OR ";
            clause += std::string("file_name LIKE '%.") + extension + "'";
        }
        return "(" + clause + ")";
    };
    static const auto photo = matches({"jpg","jpeg","png","webp","gif","bmp","tiff","tif","heic","avif","svg"});
    static const auto doc = matches({"pdf","doc","docx","xls","xlsx","ppt","pptx","txt","md","csv","epub","rtf","odt"});
    static const auto video = matches({"mp4","mov","avi","mkv","webm","m4v","flv"});
    if (kind == "photo") return " AND " + photo;
    if (kind == "doc") return " AND " + doc;
    if (kind == "video") return " AND " + video;
    if (kind == "other") return " AND NOT (" + photo + " OR " + doc + " OR " + video + ")";
    throw std::invalid_argument("Unknown file type");
}
std::string hex_text(const std::string &text) {
    static const char *digits = "0123456789abcdef";
    std::string hex;
    for (unsigned char ch : text) { hex += digits[ch >> 4]; hex += digits[ch & 15]; }
    return hex;
}
std::string unhex(const std::string &hex) {
    if (hex.size() % 2) throw std::invalid_argument("Invalid cursor");
    std::string text;
    for (size_t i = 0; i < hex.size(); i += 2) {
        const auto high = std::string("0123456789abcdef").find(hex[i]);
        const auto low = std::string("0123456789abcdef").find(hex[i + 1]);
        if (high == std::string::npos || low == std::string::npos) throw std::invalid_argument("Invalid cursor");
        text += static_cast<char>(high * 16 + low);
    }
    return text;
}
long long cursor_number(const std::string &value) {
    if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos)
        throw std::invalid_argument("Invalid cursor");
    try { return std::stoll(value); }
    catch (...) { throw std::invalid_argument("Invalid cursor"); }
}
}

namespace smartnas
{
    namespace db
    {
        std::vector<core::FileMetadata> DatabaseManager::get_file_page(const std::string &owner,
            const std::string &directory, bool deleted, const std::string &query, const std::string &sort,
            bool descending, int limit, int offset, long long &total, long long &summaries,
            const std::string &cursor, std::string &next_cursor, const std::string &kind)
        {
            auto reader = read_connection();
            auto *db = reader.get();
            next_cursor.clear();
            const auto kind_filter = file_kind_filter(kind);
            const std::string column = sort == "name" ? "file_name COLLATE NOCASE" : sort == "size" ? "file_size" : "upload_time";
            // Scope the opaque cursor to the exact filter/sort, and retain int64
            // timestamps as text rather than passing them through JS numbers.
            const auto context = hex_text(owner) + ":" + hex_text(directory) + ":" + std::to_string(deleted) +
                ":" + hex_text(query) + ":" + kind + ":" + column + ":" + std::to_string(descending);
            const auto scope = utils::HashUtil::sha256(context.data(), context.size()).substr(0, 16);
            std::string anchor;
            long long anchor_id = 0;
            if (!cursor.empty()) {
                const auto first = cursor.find(':'), second = cursor.find(':', first == std::string::npos ? first : first + 1);
                if (cursor.size() > 32768 || first == std::string::npos || second == std::string::npos || cursor.substr(0, first) != scope)
                    throw std::invalid_argument("Cursor does not match this listing");
                anchor_id = cursor_number(cursor.substr(first + 1, second - first - 1));
                anchor = unhex(cursor.substr(second + 1));
                if (sort != "name") cursor_number(anchor);
            }
            if (sqlite3_exec(db, "BEGIN", nullptr, nullptr, nullptr) != SQLITE_OK) return {};
            auto snapshot = std::unique_ptr<sqlite3, void(*)(sqlite3*)>(db,
                [](sqlite3 *connection) { sqlite3_exec(connection, "ROLLBACK", nullptr, nullptr, nullptr); });
            // Pin the WAL snapshot before checking its data_version/cache.
            if (sqlite3_exec(db, "SELECT 1 FROM files LIMIT 1", nullptr, nullptr, nullptr) != SQLITE_OK) return {};
            size_t characters = 0;
            for (unsigned char ch : query) if ((ch & 0xc0) != 0x80) ++characters;
            const bool trigram = search_fts_ && characters >= 3;
            std::string match = "\"";
            for (char ch : query) { match += ch; if (ch == '"') match += '"'; }
            match += '"';
            // For trigram candidates, use rowid lookups instead of letting SQLite
            // scan a whole directory's sorting index before applying the IN set.
            const std::string where = std::string(trigram ? " FROM files NOT INDEXED" : " FROM files") + " WHERE owner=?1 AND deleted=?2" +
                std::string(deleted ? "" : " AND directory=?4") + kind_filter +
                (query.empty() ? "" : " AND (instr(lower(file_name),lower(?5))>0 OR instr(lower(summary),lower(?6))>0 OR instr(lower(tags),lower(?7))>0)") +
                (trigram ? " AND id IN (SELECT rowid FROM file_search WHERE file_search MATCH ?8)" : "");
            auto bind = [&](sqlite3_stmt *stmt) {
                sqlite3_bind_text(stmt, 1, owner.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_int(stmt, 2, deleted);
                if (!deleted) sqlite3_bind_text(stmt, 4, directory.c_str(), -1, SQLITE_TRANSIENT);
                if (!query.empty()) for (int i = 5; i <= 7; ++i)
                    sqlite3_bind_text(stmt, i, query.c_str(), -1, SQLITE_TRANSIENT);
                if (trigram) sqlite3_bind_text(stmt, 8, match.c_str(), -1, SQLITE_TRANSIENT);
            };
            total = summaries = 0;
            sqlite3_stmt *stmt = nullptr;
            // data_version also detects changes made by another process. Cache
            // only on this connection and invalidate at every committed change.
            if (sqlite3_prepare_v2(db, "PRAGMA data_version", -1, &stmt, nullptr) != SQLITE_OK) return {};
            const int version = sqlite3_step(stmt) == SQLITE_ROW ? sqlite3_column_int(stmt, 0) : -1;
            sqlite3_finalize(stmt);
            if (version != reader.slot.version) { reader.slot.counts.clear(); reader.slot.version = version; }
            const auto count_key = hex_text(owner) + ":" + hex_text(directory) + ":" + std::to_string(deleted) + ":" + hex_text(query) + ":" + kind;
            const auto cached = reader.slot.counts.find(count_key);
            std::string sql;
            if (cached != reader.slot.counts.end()) total = cached->second;
            else {
                sql = "SELECT count(*)" + where;
                if (sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr) != SQLITE_OK) return {};
                bind(stmt);
                if (sqlite3_step(stmt) != SQLITE_ROW) { sqlite3_finalize(stmt); return {}; }
                total = sqlite3_column_int64(stmt, 0);
                sqlite3_finalize(stmt);
                if (reader.slot.counts.size() >= 128) reader.slot.counts.clear();
                reader.slot.counts[count_key] = total;
            }
            const auto direction = descending ? " DESC" : " ASC";
            sql = "SELECT file_hash,file_name,file_size,upload_time,substr(summary,1,180),tags,directory,deleted,deleted_time,id" +
                where + (cursor.empty() ? "" : " AND (" + column + ",id) " + (descending ? "<" : ">") + " (?11,?12)") +
                " ORDER BY " + column + direction + ",id" + direction + " LIMIT ?9 OFFSET ?10";
            if (sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr) != SQLITE_OK) return {};
            bind(stmt);
            sqlite3_bind_int(stmt, 9, limit + 1);
            sqlite3_bind_int(stmt, 10, cursor.empty() ? offset : 0);
            if (!cursor.empty()) {
                if (sort == "name") sqlite3_bind_text(stmt, 11, anchor.c_str(), -1, SQLITE_TRANSIENT);
                else sqlite3_bind_int64(stmt, 11, cursor_number(anchor));
                sqlite3_bind_int64(stmt, 12, anchor_id);
            }
            std::vector<core::FileMetadata> files;
            std::string last_cursor;
            while (sqlite3_step(stmt) == SQLITE_ROW)
            {
                if (files.size() == static_cast<size_t>(limit)) { next_cursor = last_cursor; break; }
                auto text = [&](int col) { const auto *p = sqlite3_column_text(stmt, col); return p ? std::string(reinterpret_cast<const char *>(p)) : std::string(); };
                core::FileMetadata meta;
                meta.file_hash = text(0); meta.filename = text(1);
                meta.file_size = sqlite3_column_int64(stmt, 2); meta.upload_time = sqlite3_column_int64(stmt, 3);
                meta.summary = text(4); meta.tags = text(5); meta.directory = text(6);
                if (!meta.summary.empty()) ++summaries;
                meta.deleted = sqlite3_column_int(stmt, 7); meta.deleted_time = sqlite3_column_int64(stmt, 8);
                const auto value = sort == "name" ? meta.filename : std::to_string(sort == "size" ? meta.file_size : meta.upload_time);
                last_cursor = scope + ":" + std::to_string(sqlite3_column_int64(stmt, 9)) + ":" + hex_text(value);
                files.push_back(meta);
            }
            sqlite3_finalize(stmt);
            return files;
        }

        std::vector<smartnas::core::FileMetadata> DatabaseManager::get_user_files(const std::string &username, const std::string &directory, bool include_deleted)
        {
            auto reader = read_connection();
            auto *db = reader.get();
            std::vector<smartnas::core::FileMetadata> files;

            std::string sql = include_deleted
                                  ? "SELECT file_hash, file_name, file_size, upload_time, summary, tags, directory, deleted, deleted_time FROM files WHERE owner = ? AND directory = ?;"
                                  : "SELECT file_hash, file_name, file_size, upload_time, summary, tags, directory, deleted, deleted_time FROM files WHERE owner = ? AND directory = ? AND deleted = 0;";
            sqlite3_stmt *stmt;

            if (sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_text(stmt, 1, username.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 2, directory.c_str(), -1, SQLITE_TRANSIENT);
                while (sqlite3_step(stmt) == SQLITE_ROW)
                {
                    smartnas::core::FileMetadata meta;
                    meta.file_hash = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 0));
                    meta.filename = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 1));
                    meta.file_size = sqlite3_column_int64(stmt, 2);
                    meta.upload_time = sqlite3_column_int64(stmt, 3);
                    const char *summary_ptr = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 4));
                    if (summary_ptr)
                        meta.summary = summary_ptr;
                    const char *tags_ptr = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 5));
                    if (tags_ptr)
                        meta.tags = tags_ptr;
                    const char *dir_ptr = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 6));
                    meta.directory = dir_ptr ? dir_ptr : "/";
                    meta.deleted = sqlite3_column_int(stmt, 7);
                    meta.deleted_time = sqlite3_column_int64(stmt, 8);
                    files.push_back(meta);
                }
                sqlite3_finalize(stmt);
            }
            return files;
        }

        std::vector<smartnas::core::FileMetadata> DatabaseManager::get_all_user_files(const std::string &username, bool include_deleted)
        {
            auto reader = read_connection();
            auto *db = reader.get();
            std::vector<smartnas::core::FileMetadata> files;
            const char *sql = include_deleted
                                  ? "SELECT file_hash, file_name, file_size, upload_time, summary, tags, directory, deleted, deleted_time FROM files WHERE owner = ?;"
                                  : "SELECT file_hash, file_name, file_size, upload_time, summary, tags, directory, deleted, deleted_time FROM files WHERE owner = ? AND deleted = 0;";
            sqlite3_stmt *stmt;
            if (sqlite3_prepare_v2(db, sql, -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_text(stmt, 1, username.c_str(), -1, SQLITE_TRANSIENT);
                while (sqlite3_step(stmt) == SQLITE_ROW)
                {
                    smartnas::core::FileMetadata meta;
                    meta.file_hash = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 0));
                    meta.filename = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 1));
                    meta.file_size = sqlite3_column_int64(stmt, 2);
                    meta.upload_time = sqlite3_column_int64(stmt, 3);
                    const char *summary = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 4));
                    const char *tags = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 5));
                    const char *directory = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 6));
                    meta.summary = summary ? summary : "";
                    meta.tags = tags ? tags : "[]";
                    meta.directory = directory ? directory : "/";
                    meta.deleted = sqlite3_column_int(stmt, 7);
                    meta.deleted_time = sqlite3_column_int64(stmt, 8);
                    files.push_back(meta);
                }
                sqlite3_finalize(stmt);
            }
            return files;
        }

        std::vector<smartnas::core::FileMetadata> DatabaseManager::get_deleted_files(const std::string &username)
        {
            auto reader = read_connection();
            auto *db = reader.get();
            std::vector<smartnas::core::FileMetadata> files;
            std::string sql = "SELECT file_hash, file_name, file_size, upload_time, summary, tags, directory, deleted, deleted_time FROM files WHERE owner = ? AND deleted = 1;";
            sqlite3_stmt *stmt;
            if (sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_text(stmt, 1, username.c_str(), -1, SQLITE_TRANSIENT);
                while (sqlite3_step(stmt) == SQLITE_ROW)
                {
                    smartnas::core::FileMetadata meta;
                    meta.file_hash = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 0));
                    meta.filename = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 1));
                    meta.file_size = sqlite3_column_int64(stmt, 2);
                    meta.upload_time = sqlite3_column_int64(stmt, 3);
                    const char *summary_ptr = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 4));
                    const char *tags_ptr = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 5));
                    const char *dir_ptr = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 6));
                    if (summary_ptr)
                        meta.summary = summary_ptr;
                    if (tags_ptr)
                        meta.tags = tags_ptr;
                    meta.directory = dir_ptr ? dir_ptr : "/";
                    meta.deleted = sqlite3_column_int(stmt, 7);
                    meta.deleted_time = sqlite3_column_int64(stmt, 8);
                    files.push_back(meta);
                }
                sqlite3_finalize(stmt);
            }
            return files;
        }

        std::vector<smartnas::core::FileMetadata> DatabaseManager::search_files_by_summary(const std::string &owner, const std::string &keyword)
        {
            auto reader = read_connection();
            auto *db = reader.get();
            std::vector<smartnas::core::FileMetadata> files;

            std::string sql = "SELECT file_hash, file_name, file_size, upload_time, owner, summary, tags FROM files WHERE owner = ? AND deleted = 0 AND (summary LIKE ? OR file_name LIKE ? OR tags LIKE ?);";
            sqlite3_stmt *stmt;

            if (sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                std::string like_query = "%" + keyword + "%";
                sqlite3_bind_text(stmt, 1, owner.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 2, like_query.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 3, like_query.c_str(), -1, SQLITE_TRANSIENT);
                sqlite3_bind_text(stmt, 4, like_query.c_str(), -1, SQLITE_TRANSIENT);
                while (sqlite3_step(stmt) == SQLITE_ROW)
                {
                    smartnas::core::FileMetadata meta;
                    meta.file_hash = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 0));
                    meta.filename = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 1));
                    meta.file_size = sqlite3_column_int64(stmt, 2);
                    meta.upload_time = sqlite3_column_int64(stmt, 3);
                    meta.owner = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 4));
                    const char *summary_ptr = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 5));
                    if (summary_ptr)
                        meta.summary = summary_ptr;
                    const char *tags_ptr = reinterpret_cast<const char *>(sqlite3_column_text(stmt, 6));
                    if (tags_ptr)
                        meta.tags = tags_ptr;
                    files.push_back(meta);
                }
                sqlite3_finalize(stmt);
            }
            return files;
        }

        long long DatabaseManager::get_user_storage_usage(const std::string &username)
        {
            auto reader = read_connection();
            auto *db = reader.get();
            std::string sql = "SELECT COALESCE(SUM(file_size), 0) FROM files WHERE owner = ? AND deleted = 0;";
            sqlite3_stmt *stmt;
            long long usage = 0;
            if (sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr) == SQLITE_OK)
            {
                sqlite3_bind_text(stmt, 1, username.c_str(), -1, SQLITE_TRANSIENT);
                if (sqlite3_step(stmt) == SQLITE_ROW)
                    usage = sqlite3_column_int64(stmt, 0);
                sqlite3_finalize(stmt);
            }
            return usage;
        }

    } // namespace db
} // namespace smartnas
