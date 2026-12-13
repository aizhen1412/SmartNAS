import json
import os
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = Path(os.getenv("SMARTNAS_CONFIG", PROJECT_ROOT / "config/config.json")).resolve()

try:
    CONFIG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    raise RuntimeError(f"无法加载 SmartNAS 配置: {CONFIG_PATH}: {exc}") from exc


def _value(key: str, env: str, default: Any, cast: Callable = str):
    raw = os.getenv(env, CONFIG.get(key, default))
    if cast is bool:
        return raw if isinstance(raw, bool) else str(raw).lower() not in {"0", "false", "no"}
    return cast(raw)


def _path(key: str, env: str, default: str) -> Path:
    value = Path(_value(key, env, default))
    return value if value.is_absolute() else PROJECT_ROOT / value


CORE_HOST = _value("core_host", "SMARTNAS_CORE_HOST", "127.0.0.1")
CORE_PORT = _value("core_port", "SMARTNAS_CORE_PORT", 8080, int)
AGENT_HOST = _value("agent_host", "SMARTNAS_AGENT_HOST", "127.0.0.1")
AGENT_PORT = _value("agent_port", "SMARTNAS_AGENT_PORT", 8081, int)
NAS_CORE_API = _value("core_api", "SMARTNAS_CORE_API", f"http://127.0.0.1:{CORE_PORT}")

DEEPSEEK_API_KEY = os.getenv("SMARTNAS_DEEPSEEK_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or CONFIG.get("deepseek_api_key", "")
DEEPSEEK_API_BASE = _value("deepseek_api_base", "SMARTNAS_DEEPSEEK_API_BASE", "https://api.deepseek.com").rstrip("/")
DEEPSEEK_MODEL = _value("deepseek_model", "SMARTNAS_DEEPSEEK_MODEL", "deepseek-chat")
DEEPSEEK_TIMEOUT = _value("deepseek_timeout", "SMARTNAS_DEEPSEEK_TIMEOUT", 60, float)
LLM_PROVIDER = CONFIG.get("llm_provider", "deepseek")
if LLM_PROVIDER == "qwen-local":
    LLM_API_BASE = CONFIG["qwen_api_base"].rstrip("/")
    endpoint = urlsplit(LLM_API_BASE)
    if (endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1" or
            not endpoint.port or endpoint.netloc != f"127.0.0.1:{endpoint.port}" or
            endpoint.path != "/v1" or endpoint.query or endpoint.fragment):
        raise ValueError("本地千问只允许 http://127.0.0.1:端口/v1")
    LLM_MODEL = CONFIG["qwen_model"]
    LLM_TIMEOUT = float(CONFIG.get("qwen_timeout", 300))
elif LLM_PROVIDER == "deepseek":
    LLM_API_BASE, LLM_MODEL, LLM_TIMEOUT = DEEPSEEK_API_BASE, DEEPSEEK_MODEL, DEEPSEEK_TIMEOUT
else:
    raise ValueError(f"不支持的模型服务 {LLM_PROVIDER!r}")

GENERATION_TEMPERATURE = _value("generation_temperature", "SMARTNAS_GENERATION_TEMPERATURE", 0.7, float)
GENERATION_TOP_P = _value("generation_top_p", "SMARTNAS_GENERATION_TOP_P", 0.8, float)

MAX_MARKDOWN_CHARS = _value("max_markdown_chars", "SMARTNAS_MAX_MARKDOWN_CHARS", 12000, int)
SUMMARY_CHUNK_CHARS = _value("summary_chunk_chars", "SMARTNAS_SUMMARY_CHUNK_CHARS", 7000, int)
FILE_QA_DIRECT_CHARS = _value("file_qa_direct_chars", "SMARTNAS_FILE_QA_DIRECT_CHARS", 30000, int)
CACHE_DIR = _path("markdown_cache_dir", "SMARTNAS_CACHE_DIR", "var/cache/markdown")
CACHE_FORMAT_VERSION = 2
TASK_DB_PATH = _path("task_db_path", "SMARTNAS_TASK_DB", "var/cache/agent_tasks.db")
SUMMARY_WORKER_COUNT = _value("summary_worker_count", "SMARTNAS_SUMMARY_WORKER_COUNT", 1, int)
EMBEDDING_THREADS = max(1, _value("embedding_threads", "SMARTNAS_EMBEDDING_THREADS", 2, int))
EMBEDDING_BATCH_SIZE = max(1, _value("embedding_batch_size", "SMARTNAS_EMBEDDING_BATCH_SIZE", 8, int))
os.environ.setdefault("OMP_NUM_THREADS", str(EMBEDDING_THREADS))
os.environ.setdefault("MKL_NUM_THREADS", str(EMBEDDING_THREADS))
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

VECTOR_DIR = _path("vector_dir", "SMARTNAS_VECTOR_DIR", "var/cache/vector")
EMBEDDING_MODEL_NAME = _value("embedding_model", "SMARTNAS_EMBEDDING_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
RAG_CHUNK_TOKENS = max(1, _value("rag_chunk_tokens", "SMARTNAS_RAG_CHUNK_TOKENS", 120, int))
RAG_CHUNK_OVERLAP_TOKENS = max(0, _value("rag_chunk_overlap_tokens", "SMARTNAS_RAG_CHUNK_OVERLAP_TOKENS", 24, int))
RAG_TOP_K = _value("rag_top_k", "SMARTNAS_RAG_TOP_K", 6, int)
RAG_MIN_SCORE = _value("rag_min_score", "SMARTNAS_RAG_MIN_SCORE", 0.28, float)
RAG_CANDIDATES = max(6, _value("rag_candidates", "SMARTNAS_RAG_CANDIDATES", 24, int))
RAG_CONTEXT_CHARS = max(1000, _value("rag_context_chars", "SMARTNAS_RAG_CONTEXT_CHARS", 12000, int))
RAG_MULTI_QUERY = _value("rag_multi_query", "SMARTNAS_RAG_MULTI_QUERY", False, bool)
RAG_HYDE = _value("rag_hyde", "SMARTNAS_RAG_HYDE", False, bool)
RAG_RERANK = _value("rag_rerank", "SMARTNAS_RAG_RERANK", True, bool)
RAG_GROUNDING = _value("rag_grounding", "SMARTNAS_RAG_GROUNDING", True, bool)

AUDIT_LOG_PATH = _path("audit_log_path", "SMARTNAS_AUDIT_LOG", "var/log/agent_audit.jsonl")
AUDIT_LOG_MAX_BYTES = _value("audit_log_max_bytes", "SMARTNAS_AUDIT_LOG_MAX_BYTES", 20 * 1024 * 1024, int)
AUDIT_LOG_BACKUPS = _value("audit_log_backups", "SMARTNAS_AUDIT_LOG_BACKUPS", 10, int)
AUDIT_LOG_FULL_CONTENT = _value("audit_log_full_content", "SMARTNAS_AUDIT_LOG_FULL_CONTENT", False, bool)
