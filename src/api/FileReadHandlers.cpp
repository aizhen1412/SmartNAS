#include "smartnas/api/Router.h"
#include "RouterInternal.h"
#include "smartnas/core/FileManager.h"
#include "smartnas/utils/HashUtil.h"
#include "smartnas/db/DatabaseManager.h"
#include "smartnas/config/AppConfig.h"
#include "workflow/HttpUtil.h"
#include "workflow/WFTaskFactory.h"
#include <jwt-cpp/jwt.h>
#include <chrono>
#include <iostream>
#include <string>
#include <fstream>
#include <sstream>
#include <map>
#include <cstdlib>
#include <algorithm>
#include <cctype>
#include <cerrno>
#include <cstring>
#include <filesystem>
#include <memory>
#include <fcntl.h>
#include <sys/mman.h>
#include <unistd.h>

namespace smartnas
{
    namespace api
    {
        using namespace detail;

        void Router::handle_activity(WFHttpTask *task)
        {
            auto *resp = task->get_resp();
            const auto owner = get_authenticated_user(task->get_req());
            if (owner.empty()) { send_json_error(resp, "Authentication required", "401"); return; }
            const std::string uri = task->get_req()->get_request_uri();
            const auto value = get_query_value(uri, "offset");
            if (value.size() > 6 || value.find_first_not_of("0123456789") != std::string::npos)
            { send_json_error(resp, "Invalid offset", "400"); return; }
            int offset = value.empty() ? 0 : std::stoi(value);
            std::vector<db::DatabaseManager::Activity> rows;
            if (!db::DatabaseManager::get_instance().recent_activity(owner, get_query_value(uri, "kind"),
                get_query_value(uri, "q"), offset, rows))
            { send_json_error(resp, "Activity unavailable", "500"); return; }
            std::string body = R"({"events":[)";
            for (size_t i = 0; i < rows.size() && i < 50; ++i)
            {
                if (i) body += ",";
                const auto &row = rows[i];
                body += R"({"time":")" + row.time + R"(","kind":")" + row.kind +
                        R"(","path":")" + escape_json_string(row.path) + R"(","destination":")" +
                        escape_json_string(row.destination) + R"("})";
            }
            body += rows.size() > 50 ? R"(],"more":true})" : R"(],"more":false})";
            resp->add_header_pair("Cache-Control", "private, no-store");
            send_json(resp, body);
        }

        void Router::handle_file_info(WFHttpTask *task)
        {
            auto *resp = task->get_resp();
            const auto user = get_authenticated_user(task->get_req());
            resp->add_header_pair("Content-Type", "application/json");
            resp->add_header_pair("Cache-Control", "no-store");
            if (user.empty()) { resp->set_status_code("401"); return; }
            core::FileMetadata meta;
            if (!db::DatabaseManager::get_instance().get_user_file_metadata(user,
                get_query_value(task->get_req()->get_request_uri(), "hash"), meta) || meta.deleted)
            { resp->set_status_code("404"); return; }
            resp->append_output_body("{\"name\":\"" + escape_json_string(meta.filename) + "\",\"summary\":\"" + escape_json_string(meta.summary) + "\"}");
        }

        void Router::handle_transfer_ticket(WFHttpTask *task)
        {
            auto *resp = task->get_resp();
            const auto user = get_authenticated_user(task->get_req());
            const std::string uri = task->get_req()->get_request_uri();
            const auto hash = get_query_value(uri, "hash");
            const auto purpose = get_query_value(uri, "purpose");
            resp->add_header_pair("Content-Type", "application/json");
            resp->add_header_pair("Cache-Control", "no-store");
            core::FileMetadata meta;
            if (user.empty()) { resp->set_status_code("401"); return; }
            if (!is_sha256_hex(hash) || (purpose != "download" && purpose != "preview"))
            { resp->set_status_code("400"); return; }
            if (!db::DatabaseManager::get_instance().get_user_file_metadata(user, hash, meta) || meta.deleted)
            { resp->set_status_code("404"); return; }
            if (get_query_value(uri, "renew") != "1")
                db::DatabaseManager::get_instance().record_transfer(user, purpose, meta);
            const auto ticket = jwt::create().set_issuer("smartnas-transfer")
                .set_issued_at(std::chrono::system_clock::now())
                .set_expires_at(std::chrono::system_clock::now() + std::chrono::minutes(15))
                .set_payload_claim("user", jwt::claim(user))
                .set_payload_claim("hash", jwt::claim(hash))
                .set_payload_claim("purpose", jwt::claim(purpose))
                .sign(jwt::algorithm::hs256{jwt_secret()});
            const std::string body = "{\"ticket\":\"" + ticket + "\",\"expiresIn\":900}";
            if (purpose == "preview" && get_query_value(uri, "cookie") == "1")
            {
                std::string cookie = "smartnas_preview_" + hash + "=" + ticket +
                    "; Path=/api/preview; HttpOnly; SameSite=Strict; Max-Age=900";
                if (get_query_value(uri, "secure") == "1") cookie += "; Secure";
                resp->add_header_pair("Set-Cookie", cookie);
            }
            resp->append_output_body(body);
        }

        std::string Router::transfer_user(protocol::HttpRequest *req, const std::string &hash, const std::string &purpose)
        {
            const auto user = get_authenticated_user(req);
            if (!user.empty()) return user;
            try
            {
                auto ticket = get_query_value(req->get_request_uri(), "ticket");
                if (ticket.empty() && purpose == "preview" && is_sha256_hex(hash))
                {
                    protocol::HttpHeaderCursor cursor(req);
                    std::string cookies;
                    if (cursor.find("Cookie", cookies) || cursor.find("cookie", cookies))
                    {
                        std::istringstream stream(cookies);
                        std::string part;
                        const std::string key = "smartnas_preview_" + hash + "=";
                        while (std::getline(stream, part, ';'))
                        {
                            const auto begin = part.find_first_not_of(" \t");
                            if (begin != std::string::npos && part.compare(begin, key.size(), key) == 0)
                                ticket = part.substr(begin + key.size());
                        }
                    }
                }
                const auto decoded = jwt::decode(ticket);
                jwt::verify().allow_algorithm(jwt::algorithm::hs256{jwt_secret()})
                    .with_issuer("smartnas-transfer").verify(decoded);
                if (decoded.get_payload_claim("hash").as_string() != hash ||
                    decoded.get_payload_claim("purpose").as_string() != purpose) return "";
                const auto owner = decoded.get_payload_claim("user").as_string();
                return db::DatabaseManager::get_instance().is_owner(owner) ? owner : "";
            }
            catch (...) { return ""; }
        }

        void Router::handle_list_files(WFHttpTask *task)
        {
            auto *req = task->get_req();
            auto *resp = task->get_resp();

            // 1. 设置响应头
            resp->add_header_pair("Content-Type", "application/json");

            // 2. 获取当前用户
            std::string username = get_authenticated_user(req);

            // 如果没传用户，返回空数组或报错
            if (username.empty())
            {
                resp->set_status_code("401");
                resp->append_output_body("[]", 2);
                return;
            }

            std::string uri = req->get_request_uri();
            std::string directory = normalize_dir(get_query_value(uri, "dir"));
            bool deleted = get_query_value(uri, "deleted") == "1";

            // 3. 从数据库读取该用户的文件列表
            // 确保你的 DatabaseManager.cpp 里已经实现了 get_user_files
            const auto kind = get_query_value(uri, "kind");
            int limit = 100, offset = 0;
            try {
                const auto l = get_query_value(uri, "limit"), o = get_query_value(uri, "offset");
                if (!l.empty()) limit = std::stoi(l);
                if (!o.empty()) offset = std::stoi(o);
                if (limit < 1 || limit > 200 || offset < 0) throw std::invalid_argument("pagination");
            } catch (...) { resp->set_status_code("400"); resp->append_output_body("{\"error\":\"Invalid pagination\"}"); return; }
            long long total = 0, summaries = 0;
            std::string next_cursor;
            std::vector<core::FileMetadata> files;
            try { files = db::DatabaseManager::get_instance().get_file_page(username, directory, deleted,
                get_query_value(uri, "q"), get_query_value(uri, "sort"), get_query_value(uri, "desc") != "0",
                limit, offset, total, summaries, get_query_value(uri, "cursor"), next_cursor, kind); }
            catch (const std::invalid_argument &) {
                resp->set_status_code("400"); resp->append_output_body("{\"error\":\"Invalid listing cursor\"}"); return;
            }
            auto folders = (deleted || (!kind.empty() && kind != "all")) ? std::vector<core::FolderMetadata>{} :
                db::DatabaseManager::get_instance().get_user_folders(username, directory);

            // 4. 手动构造 JSON 字符串
            std::string json = "{\"total\":" + std::to_string(total) + ",\"summaries\":" + std::to_string(summaries) +
                ",\"offset\":" + std::to_string(offset) + ",\"limit\":" + std::to_string(limit) +
                ",\"nextCursor\":\"" + escape_json_string(next_cursor) + "\"" +
                ",\"directory\":\"" + escape_json_string(directory) + "\",\"folders\":[";
            bool first_folder = true;
            if (deleted && !offset && get_query_value(uri, "cursor").empty() && (kind.empty() || kind=="all"))
            {
                const auto query = get_query_value(uri, "q");
                for (const auto &tree : db::DatabaseManager::get_instance().trashed_trees(username))
                {
                    if (tree.path.find(query) == std::string::npos) continue;
                    if (!first_folder) json += ",";
                    json += R"({"name":")" + escape_json_string(tree.path) + R"(","path":")" +
                        escape_json_string(tree.path) + R"(","batch":")" + std::to_string(tree.created_time) +
                        R"(","createdTime":)" + std::to_string(tree.created_time) + "}";
                    first_folder = false;
                }
            }
            if (!deleted)
            {
                std::string prefix = directory == "/" ? "/" : directory + "/";
                for (const auto &folder : folders)
                {
                    if (folder.path == directory)
                        continue;
                    if (folder.path.rfind(prefix, 0) != 0)
                        continue;
                    std::string rest = folder.path.substr(prefix.size());
                    if (rest.empty() || rest.find("/") != std::string::npos)
                        continue;
                    if (!first_folder)
                        json += ",";
                    json += "{\"name\":\"" + escape_json_string(rest) + "\",\"path\":\"" + escape_json_string(folder.path) + "\",\"createdTime\":" + std::to_string(folder.created_time) + "}";
                    first_folder = false;
                }
            }
            json += "],\"files\":[";
            for (size_t i = 0; i < files.size(); ++i)
            {
                json += "{";
                json += "\"name\":\"" + escape_json_string(files[i].filename) + "\",";
                json += "\"hash\":\"" + escape_json_string(files[i].file_hash) + "\",";

                // 格式化大小
                double kb = files[i].file_size / 1024.0;
                char size_buf[32];
                snprintf(size_buf, sizeof(size_buf), "%.2f KB", kb);

                json += "\"size\":\"" + std::string(size_buf) + "\",";
                json += "\"rawSize\":" + std::to_string(files[i].file_size) + ",";
                json += "\"uploadTime\":" + std::to_string(files[i].upload_time) + ",";
                json += "\"summary\":\"" + escape_json_string(files[i].summary) + "\",";
                json += "\"tags\":" + (files[i].tags.empty() ? "[]" : files[i].tags) + ",";
                json += "\"directory\":\"" + escape_json_string(files[i].directory) + "\",";
                json += "\"deleted\":" + std::to_string(files[i].deleted) + ",";
                json += "\"deletedTime\":" + std::to_string(files[i].deleted_time);
                json += "}";
                if (i < files.size() - 1)
                    json += ",";
            }
            json += "]}";

            resp->append_output_body(json.c_str(), json.size());
        }

        void Router::handle_current_user(WFHttpTask *task)
        {
            auto *resp = task->get_resp();
            std::string username = get_authenticated_user(task->get_req());
            resp->add_header_pair("Content-Type", "application/json; charset=utf-8");
            if (username.empty())
            {
                resp->set_status_code("401");
                resp->append_output_body("{\"error\":\"Authentication required\"}");
                return;
            }
            std::string json = "{\"username\":\"" + escape_json_string(username) + "\"}";
            resp->append_output_body(json.c_str(), json.size());
        }

        void Router::handle_list_all_files(WFHttpTask *task)
        {
            auto *resp = task->get_resp();
            std::string username = get_authenticated_user(task->get_req());
            resp->add_header_pair("Content-Type", "application/json; charset=utf-8");
            if (username.empty())
            {
                resp->set_status_code("401");
                resp->append_output_body("{\"error\":\"Authentication required\"}");
                return;
            }

            auto files = db::DatabaseManager::get_instance().get_all_user_files(username, false);
            std::string json = "{\"files\":[";
            for (size_t i = 0; i < files.size(); ++i)
            {
                if (i)
                    json += ",";
                json += "{\"name\":\"" + escape_json_string(files[i].filename) + "\",";
                json += "\"hash\":\"" + escape_json_string(files[i].file_hash) + "\",";
                json += "\"rawSize\":" + std::to_string(files[i].file_size) + ",";
                json += "\"uploadTime\":" + std::to_string(files[i].upload_time) + ",";
                json += "\"summary\":\"" + escape_json_string(files[i].summary) + "\",";
                json += "\"tags\":" + (files[i].tags.empty() ? "[]" : files[i].tags) + ",";
                json += "\"directory\":\"" + escape_json_string(files[i].directory) + "\"}";
            }
            json += "]}";
            resp->append_output_body(json.c_str(), json.size());
        }

        void Router::handle_download(WFHttpTask *server_task)
        {
            auto *req = server_task->get_req();
            auto *resp = server_task->get_resp();

            std::string current_user = transfer_user(req, get_query_value(req->get_request_uri(), "hash"), "download");
            if (current_user.empty())
            {
                resp->set_status_code("401");
                resp->append_output_body("Authentication required");
                return;
            }

            std::string uri = req->get_request_uri();
            const std::string hash = get_query_value(uri, "hash");
            if (!is_sha256_hex(hash)) { send_json_error(resp, "Invalid file hash", "400"); return; }

            smartnas::core::FileMetadata meta;
            if (!smartnas::db::DatabaseManager::get_instance().get_user_file_metadata(current_user, hash, meta) || meta.deleted)
            {
                resp->set_status_code("404");
                resp->append_output_body("File not found in database");
                return;
            }

            serve_file_with_range(server_task, hash, meta, true);
        }

        void Router::handle_preview(WFHttpTask *server_task)
        {
            auto *req = server_task->get_req();
            auto *resp = server_task->get_resp();

            // 1. 获取当前访问者（鉴权）
            std::string current_user = transfer_user(req, get_query_value(req->get_request_uri(), "hash"), "preview");
            if (current_user.empty()) { resp->set_status_code("401"); return; }

            // 2. 解析 Hash 参数 (建议封装成 get_query_params 工具函数)
            std::string uri = req->get_request_uri();
            const std::string hash = get_query_value(uri, "hash");
            if (!is_sha256_hex(hash)) { send_json_error(resp, "Invalid file hash", "400"); return; }

            // 3. 从数据库获取元数据
            smartnas::core::FileMetadata meta;
            if (!smartnas::db::DatabaseManager::get_instance().get_user_file_metadata(current_user, hash, meta) || meta.deleted)
            {
                resp->set_status_code("404");
                resp->append_output_body("Error: File not found in database");
                return;
            }

            // 5. 交给分块发送函数处理 (is_download = false)
            serve_file_with_range(server_task, hash, meta, false);
        }

        void Router::serve_file_with_range(WFHttpTask *task, const std::string &hash, const smartnas::core::FileMetadata &meta, bool is_download)
        {
            auto *req = task->get_req();
            auto *resp = task->get_resp();
            std::string filename = hash + ".bin";

            const std::filesystem::path file_path = smartnas::config::AppConfig::get_instance().data_path(filename);
            std::error_code fs_error;
            if (!std::filesystem::exists(file_path, fs_error) || fs_error)
            {
                resp->set_status_code("404");
                resp->append_output_body("File not found.");
                return;
            }
            size_t total_size = smartnas::core::FileManager::get_file_size(filename);

            size_t start = 0;
            size_t end = total_size == 0 ? 0 : total_size - 1;
            bool client_requested_range = false;

            // Only single byte ranges are supported; ignore multi-range requests.
            protocol::HttpHeaderCursor cursor(req);
            std::string range_val;
            if (req->get_method() != std::string("HEAD") &&
                (cursor.find("Range", range_val) || cursor.find("range", range_val)) &&
                range_val.rfind("bytes=", 0) == 0 && range_val.find(',') == std::string::npos)
            {
                try
                {
                    const auto r = range_val.substr(6);
                    const auto dash = r.find('-');
                    if (dash == std::string::npos) throw std::invalid_argument("range");
                    auto number = [](const std::string &v) -> size_t {
                        if (v.empty() || v.find_first_not_of("0123456789") != std::string::npos)
                            throw std::invalid_argument("range");
                        return std::stoull(v);
                    };
                    if (dash == 0)
                    {
                        const auto suffix = number(r.substr(1));
                        if (!suffix || !total_size) throw std::invalid_argument("range");
                        start = suffix >= total_size ? 0 : total_size - suffix;
                    }
                    else
                    {
                        start = number(r.substr(0, dash));
                        if (dash + 1 < r.size()) end = number(r.substr(dash + 1));
                    }
                    if (!total_size || start > end || start >= total_size)
                        throw std::invalid_argument("range");
                    end = std::min(end, total_size - 1);
                    client_requested_range = true;
                }
                catch (...)
                {
                    resp->set_status_code("416");
                    resp->add_header_pair("Content-Range", "bytes */" + std::to_string(total_size));
                    return;
                }
            }
            const size_t content_length = total_size == 0 ? 0 : end - start + 1;
            std::string ext;
            const auto dot_pos = meta.filename.rfind('.');
            if (dot_pos != std::string::npos) ext = meta.filename.substr(dot_pos + 1);
            for (auto &c : ext) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
            resp->add_header_pair("Cache-Control", "private, no-store");
            resp->add_header_pair("Referrer-Policy", "no-referrer");
            resp->add_header_pair("X-Content-Type-Options", "nosniff");

            std::shared_ptr<void> mapping;
            const char *mapped_body = nullptr;
            if (content_length > 0 && req->get_method() != std::string("HEAD"))
            {
                const long page_size = sysconf(_SC_PAGESIZE);
                if (page_size <= 0)
                {
                    resp->set_status_code("500");
                    resp->append_output_body("Server mmap page size error.");
                    return;
                }
                const size_t page_offset = start % static_cast<size_t>(page_size);
                const size_t map_offset = start - page_offset;
                const size_t map_length = content_length + page_offset;

                int fd = open(file_path.c_str(), O_RDONLY);
                if (fd < 0)
                {
                    resp->set_status_code("500");
                    resp->append_output_body("Server file open error.");
                    return;
                }
                void *mapped = mmap(nullptr, map_length, PROT_READ, MAP_PRIVATE, fd, map_offset);
                close(fd);
                if (mapped == MAP_FAILED)
                {
                    resp->set_status_code("500");
                    resp->append_output_body("Server mmap error.");
                    return;
                }

                mapping = std::shared_ptr<void>(mapped, [map_length](void *addr)
                {
                    if (addr && addr != MAP_FAILED)
                        munmap(addr, map_length);
                });
                mapped_body = static_cast<const char *>(mapping.get()) + page_offset;
            }

            // --- 核心修复 A：准确设置 Content-Type ---
            std::string content_type = "application/octet-stream";
            if (!is_download)
            {
                if (ext == "jpg" || ext == "jpeg")
                    content_type = "image/jpeg";
                else if (ext == "png")
                    content_type = "image/png";
                else if (ext == "mp4")
                    content_type = "video/mp4";
                else if (ext == "webm")
                    content_type = "video/webm";
                else if (ext == "gif")
                    content_type = "image/gif";
                else if (ext == "webp")
                    content_type = "image/webp";
                else if (ext == "mp3")
                    content_type = "audio/mpeg";
                else if (ext == "wav")
                    content_type = "audio/wav";
                else if (ext == "m4a")
                    content_type = "audio/mp4";
                else if (ext == "pdf")
                    content_type = "application/pdf";
                else if (ext == "txt")
                    content_type = "text/plain; charset=utf-8";
            }
            resp->add_header_pair("Content-Type", content_type);

            // --- 核心修复 B：状态码与 Range 响应头 ---
            if (client_requested_range || content_length < total_size)
            {
                resp->set_status_code("206");
                std::string cr = "bytes " + std::to_string(start) + "-" + std::to_string(end) + "/" + std::to_string(total_size);
                resp->add_header_pair("Content-Range", cr);
            }
            else
            {
                resp->set_status_code("200");
            }

            resp->add_header_pair("Content-Length", std::to_string(content_length));
            resp->add_header_pair("Accept-Ranges", "bytes");

            // --- 核心修复 C：Content-Disposition ---
            std::string encoded_name = "";
            for (unsigned char c : meta.filename)
            {
                if (isalnum(c) || c == '-' || c == '_' || c == '.' || c == '~')
                    encoded_name += c;
                else
                {
                    char c_buf[4];
                    snprintf(c_buf, sizeof(c_buf), "%%%02X", c);
                    encoded_name += c_buf;
                }
            }

            // 预览用 inline，下载用 attachment
            std::string disposition = (is_download ? "attachment" : "inline");
            disposition += "; filename=\"" + encoded_name + "\"; filename*=UTF-8''" + encoded_name;
            resp->add_header_pair("Content-Disposition", disposition);

            if (req->get_method() == std::string("HEAD"))
                return;

            if (mapped_body)
            {
                resp->append_output_body_nocopy(mapped_body, content_length);
                task->set_callback([mapping](WFHttpTask *) {});
            }
        }

    } // namespace api
} // namespace smartnas
