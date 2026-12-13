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
#include <set>
#include <cstdlib>
#include <algorithm>
#include <cctype>
#include <memory>
#include <mutex>
#include <sys/stat.h>

namespace {
struct CachedAsset { struct stat stamp{}; std::string content, etag; };
void serve_asset(WFHttpTask *task, const std::string &path, const std::string &type) {
    static std::mutex mutex;
    static std::map<std::string, std::shared_ptr<CachedAsset>> assets;
    auto *response = task->get_resp();
    struct stat stamp{};
    if (stat(path.c_str(), &stamp) != 0 || !S_ISREG(stamp.st_mode)) {
        response->set_status_code("404"); return;
    }
    std::shared_ptr<CachedAsset> asset;
    {
        std::lock_guard<std::mutex> lock(mutex);
        auto &cached = assets[path];
        if (!cached || cached->stamp.st_size != stamp.st_size || cached->stamp.st_ino != stamp.st_ino ||
            cached->stamp.st_mtim.tv_sec != stamp.st_mtim.tv_sec || cached->stamp.st_mtim.tv_nsec != stamp.st_mtim.tv_nsec ||
            cached->stamp.st_ctim.tv_sec != stamp.st_ctim.tv_sec || cached->stamp.st_ctim.tv_nsec != stamp.st_ctim.tv_nsec) {
            std::ifstream input(path, std::ios::binary);
            if (!input) { response->set_status_code("404"); return; }
            std::stringstream buffer; buffer << input.rdbuf();
            if (input.bad()) { response->set_status_code("500"); return; }
            auto fresh = std::make_shared<CachedAsset>();
            fresh->stamp = stamp;
            fresh->content = buffer.str();
            fresh->etag = "\"" + smartnas::utils::HashUtil::sha256(fresh->content.data(), fresh->content.size()) + "\"";
            cached = std::move(fresh);
        }
        asset = cached;
    }
    response->add_header_pair("Content-Type", type);
    response->add_header_pair("ETag", asset->etag);
    // Stable URLs revalidate on updates; only matching content-version URLs
    // may be cached permanently, including the formerly immutable WASM URL.
    const auto version = smartnas::api::detail::get_query_value(task->get_req()->get_request_uri(), "v");
    response->add_header_pair("Cache-Control", version == asset->etag.substr(1, asset->etag.size() - 2)
        ? "public, max-age=31536000, immutable" : "no-cache");
    protocol::HttpHeaderCursor headers(task->get_req());
    std::string condition;
    if (headers.find("If-None-Match", condition) || headers.find("if-none-match", condition)) {
        std::istringstream values(condition);
        std::string value;
        while (std::getline(values, value, ',')) {
            const auto start = value.find_first_not_of(" \t"), end = value.find_last_not_of(" \t");
            if (start == std::string::npos) continue;
            value = value.substr(start, end - start + 1);
            if (value.rfind("W/", 0) == 0) value.erase(0, 2);
            if (value == "*" || value == asset->etag) { response->set_status_code("304"); return; }
        }
    }
    if (task->get_req()->get_method() == std::string("HEAD"))
        response->add_header_pair("Content-Length", std::to_string(asset->content.size()));
    else response->append_output_body(asset->content);
}
}

namespace smartnas
{
    namespace api
    {
        using namespace detail;

        void Router::handle_home(WFHttpTask *task)
        {
            serve_asset(task, smartnas::config::AppConfig::get_instance().web_path("index.html").string(), "text/html; charset=utf-8");
        }

        void Router::handle_runtime_config(WFHttpTask *task)
        {
            auto *resp = task->get_resp();
            const auto &config = smartnas::config::AppConfig::get_instance();
            const std::string json =
                "{\"agentPort\":" + std::to_string(config.agent_port()) +
                ",\"uploadChunkSize\":" + std::to_string(config.upload_chunk_size()) +
                ",\"uploadConcurrency\":" + std::to_string(config.upload_concurrency()) +
                ",\"webCryptoLimit\":" + std::to_string(config.web_crypto_limit()) + "}";
            resp->add_header_pair("Content-Type", "application/json; charset=utf-8");
            resp->append_output_body(json.c_str(), json.size());
        }

        void Router::handle_hash_wasm_script(WFHttpTask *task)
        {
            serve_asset(task, smartnas::config::AppConfig::get_instance().web_path("vendor/hash-wasm-sha256.umd.min.js").string(), "application/javascript; charset=utf-8");
        }

        void Router::handle_static_asset(WFHttpTask *task)
        {
            auto *req = task->get_req();
            auto *resp = task->get_resp();
            const std::string uri = req->get_request_uri();
            const auto &config = smartnas::config::AppConfig::get_instance();
            const std::map<std::string, std::pair<std::string, std::string>> assets = {
                {"/assets/vendor/tailwind.min.css", {config.web_path("vendor/tailwind.min.css").string(), "text/css; charset=utf-8"}},
                {"/assets/vendor/fontawesome/css/all.min.css", {config.web_path("vendor/fontawesome/css/all.min.css").string(), "text/css; charset=utf-8"}},
                {"/assets/preview.html", {config.web_path("preview.html").string(), "text/html; charset=utf-8"}},
                {"/assets/js/preview.js", {config.web_path("js/preview.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/css/app.css", {config.web_path("css/app.css").string(), "text/css; charset=utf-8"}},
                {"/assets/js/state.js", {config.web_path("js/state.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/js/core.js", {config.web_path("js/core.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/js/files.js", {config.web_path("js/files.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/js/upload.js", {config.web_path("js/upload.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/js/hash-worker.js", {config.web_path("js/hash-worker.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/js/operations.js", {config.web_path("js/operations.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/js/file-qa.js", {config.web_path("js/file-qa.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/js/chat.js", {config.web_path("js/chat.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/js/resources.js", {config.web_path("js/resources.js").string(), "application/javascript; charset=utf-8"}},
                {"/assets/js/bootstrap.js", {config.web_path("js/bootstrap.js").string(), "application/javascript; charset=utf-8"}},
            };
            const auto url = uri.substr(0, uri.find('?'));
            const std::string font_prefix = "/assets/vendor/fontawesome/webfonts/";
            if (url.rfind(font_prefix, 0) == 0) {
                const auto name = url.substr(font_prefix.size());
                const std::set<std::string> names = {"fa-solid-900", "fa-regular-400", "fa-brands-400", "fa-v4compatibility"};
                const auto dot = name.rfind('.');
                if (dot == std::string::npos || !names.count(name.substr(0, dot)) ||
                    (name.substr(dot) != ".woff2" && name.substr(dot) != ".ttf")) {
                    resp->set_status_code("404"); return;
                }
                serve_asset(task, config.web_path("vendor/fontawesome/webfonts/" + name).string(),
                    name.substr(dot) == ".woff2" ? "font/woff2" : "font/ttf"); return;
            }
            const auto asset = assets.find(url);
            if (asset == assets.end())
            {
                resp->set_status_code("404");
                resp->append_output_body("Asset not found");
                return;
            }

            serve_asset(task, asset->second.first, asset->second.second);
        }

    } // namespace api
} // namespace smartnas
