from pydantic import BaseModel, Field, StrictBool
from typing import Optional

from .config import RAG_TOP_K


class ChatRequest(BaseModel):
    prompt: str
    visible: list[str] = Field(default_factory=list, max_length=100)
    directory: Optional[str] = Field(default=None, max_length=4096)


class ActionDecision(BaseModel):
    id: str = Field(min_length=16, max_length=64)
    confirmed: StrictBool


class SummarizeRequest(BaseModel):
    hash: str
    force: bool = False


class FileQuestionRequest(BaseModel):
    hash: str
    question: str


class RagQueryRequest(BaseModel):
    query: str
    top_k: int = RAG_TOP_K
    file_hash: Optional[str] = None
    hash: Optional[str] = None
    directory: Optional[str] = None


class IndexRebuildRequest(BaseModel):
    hash: Optional[str] = None
    force: bool = False
    include_keyword: bool = True
