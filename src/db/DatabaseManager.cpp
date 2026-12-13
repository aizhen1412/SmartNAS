#include "smartnas/db/DatabaseManager.h"
#include <iostream>

namespace smartnas
{
    namespace db
    {

        DatabaseManager &DatabaseManager::get_instance()
        {
            static DatabaseManager instance;
            return instance;
        }

        DatabaseManager::~DatabaseManager()
        {
            for (auto &reader : readers_) if (reader.db) sqlite3_close(reader.db);
            if (db_)
                sqlite3_close(db_);
        }

        DatabaseManager::ReadLease DatabaseManager::read_connection()
        {
            const auto first = next_reader_.fetch_add(1) % readers_.size();
            for (size_t i = 0; i < readers_.size(); ++i) {
                auto &slot = readers_[(first + i) % readers_.size()];
                if (slot.mutex.try_lock()) return {slot, std::unique_lock<std::mutex>(slot.mutex, std::adopt_lock)};
            }
            auto &slot = readers_[first];
            return {slot, std::unique_lock<std::mutex>(slot.mutex)};
        }

        bool DatabaseManager::init(const std::string &db_path)
        {
            if (sqlite3_open(db_path.c_str(), &db_) != SQLITE_OK)
                return false;

            sqlite3_busy_timeout(db_, 5000);
            sqlite3_exec(db_, "PRAGMA journal_mode=WAL;", nullptr, nullptr, nullptr);
            sqlite3_exec(db_, "PRAGMA synchronous=NORMAL;", nullptr, nullptr, nullptr);

            // 创建用户表和文件表
            const char *sql =
                "CREATE TABLE IF NOT EXISTS users ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "username TEXT UNIQUE,"
                "password_hash TEXT);"

                "CREATE TABLE IF NOT EXISTS files ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "file_hash TEXT," // 去掉 UNIQUE，因为不同用户可以拥有同一个哈希的文件
                "file_name TEXT,"
                "file_size INTEGER,"
                "storage_path TEXT,"
                "upload_time INTEGER,"
                "owner TEXT,"
                "summary TEXT,"
                "tags TEXT DEFAULT '[]',"
                "directory TEXT DEFAULT '/',"
                "deleted INTEGER DEFAULT 0,"
                "deleted_time INTEGER DEFAULT 0);"

                "CREATE TABLE IF NOT EXISTS folders ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "owner TEXT,"
                "path TEXT,"
                "created_time INTEGER,"
                "UNIQUE(owner, path));"


                "CREATE INDEX IF NOT EXISTS idx_files_owner_directory_deleted "
                "ON files(owner, directory, deleted);"
                "CREATE INDEX IF NOT EXISTS idx_files_directory_page "
                "ON files(owner, directory, deleted, upload_time DESC, id ASC);"
                "CREATE INDEX IF NOT EXISTS idx_files_owner_hash_deleted "
                "ON files(owner, file_hash, deleted);"
                "CREATE INDEX IF NOT EXISTS idx_files_owner_deleted_time "
                "ON files(owner, deleted, upload_time DESC);"
                "CREATE INDEX IF NOT EXISTS idx_files_hash "
                "ON files(file_hash);"
                "CREATE INDEX IF NOT EXISTS idx_files_page_time ON files(owner,directory,deleted,upload_time,id);"
                "CREATE INDEX IF NOT EXISTS idx_files_page_name ON files(owner,directory,deleted,file_name COLLATE NOCASE,id);"
                "CREATE INDEX IF NOT EXISTS idx_files_page_size ON files(owner,directory,deleted,file_size,id);"
                "CREATE INDEX IF NOT EXISTS idx_files_trash_time ON files(owner,deleted,upload_time,id);"
                "CREATE INDEX IF NOT EXISTS idx_files_trash_name ON files(owner,deleted,file_name COLLATE NOCASE,id);"
                "CREATE INDEX IF NOT EXISTS idx_files_trash_size ON files(owner,deleted,file_size,id);";
            char *errMsg = nullptr;
            if (sqlite3_exec(db_, sql, nullptr, nullptr, &errMsg) != SQLITE_OK)
            {
                std::cerr << "SQL error: " << errMsg << std::endl;
                sqlite3_free(errMsg);
                return false;
            }
            const char *migrations[] = {
                "ALTER TABLE files ADD COLUMN directory TEXT DEFAULT '/';",
                "ALTER TABLE files ADD COLUMN deleted INTEGER DEFAULT 0;",
                "ALTER TABLE files ADD COLUMN deleted_time INTEGER DEFAULT 0;",
                "ALTER TABLE files ADD COLUMN tags TEXT DEFAULT '[]';"};
            for (const char *migration : migrations)
            {
                char *migErr = nullptr;
                sqlite3_exec(db_, migration, nullptr, nullptr, &migErr);
                if (migErr)
                    sqlite3_free(migErr);
            }
            // File and folder changes are logged in the same transaction as the change.
            const char *activity_schema = R"SQL(
CREATE TABLE IF NOT EXISTS folder_bin (
    owner TEXT NOT NULL, batch INTEGER NOT NULL, root TEXT NOT NULL, path TEXT NOT NULL,
    created_time INTEGER NOT NULL, PRIMARY KEY(owner,batch,path)
);
-- Restoring a single file must also make its original path navigable.
CREATE TRIGGER IF NOT EXISTS restore_file_path AFTER UPDATE OF deleted ON files
WHEN OLD.deleted=1 AND NEW.deleted=0 AND NEW.directory<>'/' BEGIN
    INSERT OR IGNORE INTO folders(owner,path,created_time)
    WITH RECURSIVE dirs(path,rest) AS (
        SELECT '', substr(NEW.directory,2)||'/'
        UNION ALL SELECT path||'/'||substr(rest,1,instr(rest,'/')-1), substr(rest,instr(rest,'/')+1)
        FROM dirs WHERE rest<>''
    ) SELECT NEW.owner,path,OLD.deleted_time FROM dirs WHERE path<>'';
END;
CREATE TABLE IF NOT EXISTS drive_activity(
    id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, kind TEXT NOT NULL,
    path TEXT NOT NULL, destination TEXT NOT NULL DEFAULT '',
    occurred TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS activity_by_owner ON drive_activity(owner,id DESC);
CREATE TRIGGER IF NOT EXISTS drive_upload AFTER INSERT ON files WHEN NEW.owner IS NOT NULL BEGIN
    INSERT INTO drive_activity(owner,kind,path) VALUES(NEW.owner,'upload',rtrim(coalesce(NEW.directory,'/'),'/')||'/'||coalesce(NEW.file_name,''));
END;
CREATE TRIGGER IF NOT EXISTS drive_change AFTER UPDATE OF file_name,directory,deleted ON files
WHEN NEW.owner IS NOT NULL AND (OLD.file_name<>NEW.file_name OR OLD.directory<>NEW.directory OR OLD.deleted<>NEW.deleted) BEGIN
    INSERT INTO drive_activity(owner,kind,path,destination) VALUES(NEW.owner,
        CASE WHEN OLD.deleted<>NEW.deleted THEN CASE WHEN NEW.deleted THEN 'trash' ELSE 'restore' END
             WHEN OLD.directory<>NEW.directory THEN 'move' ELSE 'rename' END,
        rtrim(coalesce(OLD.directory,'/'),'/')||'/'||coalesce(OLD.file_name,''),
        CASE WHEN OLD.deleted=NEW.deleted THEN rtrim(coalesce(NEW.directory,'/'),'/')||'/'||coalesce(NEW.file_name,'') ELSE '' END);
END;
CREATE TRIGGER IF NOT EXISTS drive_purge AFTER DELETE ON files WHEN OLD.owner IS NOT NULL BEGIN
    INSERT INTO drive_activity(owner,kind,path) VALUES(OLD.owner,'purge',rtrim(coalesce(OLD.directory,'/'),'/')||'/'||coalesce(OLD.file_name,''));
END;
CREATE TRIGGER IF NOT EXISTS drive_mkdir AFTER INSERT ON folders WHEN NEW.path<>'/' BEGIN
    INSERT INTO drive_activity(owner,kind,path) VALUES(NEW.owner,'mkdir',NEW.path);
END;
CREATE TRIGGER IF NOT EXISTS drive_rmdir AFTER DELETE ON folders BEGIN
    INSERT INTO drive_activity(owner,kind,path) VALUES(OLD.owner,'rmdir',OLD.path);
END;
CREATE TRIGGER IF NOT EXISTS drive_folder_change AFTER UPDATE OF path ON folders WHEN OLD.path<>NEW.path BEGIN
    INSERT INTO drive_activity(owner,kind,path,destination) VALUES(NEW.owner,'folder_change',OLD.path,NEW.path);
END;
CREATE TRIGGER IF NOT EXISTS drive_trim AFTER INSERT ON drive_activity WHEN NEW.id % 100=0 BEGIN
    DELETE FROM drive_activity WHERE owner=NEW.owner AND id <= (
        SELECT id FROM drive_activity WHERE owner=NEW.owner ORDER BY id DESC LIMIT 1 OFFSET 20000
    );
END;
)SQL";
            if (sqlite3_exec(db_, activity_schema, nullptr, nullptr, nullptr) != SQLITE_OK)
                return false;
            for (auto &reader : readers_) {
                if (sqlite3_open_v2(db_path.c_str(), &reader.db, SQLITE_OPEN_READONLY | SQLITE_OPEN_FULLMUTEX, nullptr) != SQLITE_OK)
                    return false;
                sqlite3_busy_timeout(reader.db, 5000);
                sqlite3_exec(reader.db, "PRAGMA query_only=ON;", nullptr, nullptr, nullptr);
            }
            sqlite3_stmt *check = nullptr;
            bool existing_search = false;
            if (sqlite3_prepare_v2(db_, "SELECT 1 FROM sqlite_master WHERE name='file_search'", -1, &check, nullptr) == SQLITE_OK) {
                existing_search = sqlite3_step(check) == SQLITE_ROW;
                sqlite3_finalize(check);
            }
            // Optional SQLite trigram acceleration. Keep the original substring
            // predicate as a final filter; short queries retain scan semantics.
            sqlite3_exec(db_, "SAVEPOINT search_schema", nullptr, nullptr, nullptr);
            search_fts_ = sqlite3_exec(db_,
                "CREATE VIRTUAL TABLE IF NOT EXISTS file_search USING fts5(file_name,summary,tags,content='files',content_rowid='id',tokenize='trigram');"
                "CREATE TRIGGER IF NOT EXISTS file_search_insert AFTER INSERT ON files BEGIN "
                "INSERT INTO file_search(rowid,file_name,summary,tags) VALUES(new.id,new.file_name,new.summary,new.tags); END;"
                "CREATE TRIGGER IF NOT EXISTS file_search_delete AFTER DELETE ON files BEGIN "
                "INSERT INTO file_search(file_search,rowid,file_name,summary,tags) VALUES('delete',old.id,old.file_name,old.summary,old.tags); END;"
                "CREATE TRIGGER IF NOT EXISTS file_search_update AFTER UPDATE OF file_name,summary,tags ON files BEGIN "
                "INSERT INTO file_search(file_search,rowid,file_name,summary,tags) VALUES('delete',old.id,old.file_name,old.summary,old.tags);"
                "INSERT INTO file_search(rowid,file_name,summary,tags) VALUES(new.id,new.file_name,new.summary,new.tags); END;",
                nullptr, nullptr, nullptr) == SQLITE_OK;
            if (search_fts_ && !existing_search)
                search_fts_ = sqlite3_exec(db_, "INSERT INTO file_search(file_search) VALUES('rebuild')", nullptr, nullptr, nullptr) == SQLITE_OK;
            if (!search_fts_) sqlite3_exec(db_, "ROLLBACK TO search_schema", nullptr, nullptr, nullptr);
            sqlite3_exec(db_, "RELEASE search_schema", nullptr, nullptr, nullptr);
            return true;
        }

    } // namespace db
} // namespace smartnas
