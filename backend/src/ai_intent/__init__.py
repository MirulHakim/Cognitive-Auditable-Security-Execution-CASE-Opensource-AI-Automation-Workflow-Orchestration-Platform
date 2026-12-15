"""CASE — AI Intent (Ollama LLM, file reading, drafting, matching, content)."""

from .content import fallback_body, generate_body
from .drafter import CLARIFY_QUESTION, draft_template
from .extraction import ExtractionError, RequestExtraction, extract_request
from .file_reader import FileReadError, read_upload
from .llm import LlmClient, LlmUnavailable, get_llm_client
from .matcher import NO_MATCH, MatchResult, match_templates

__all__ = [
    "LlmClient",
    "LlmUnavailable",
    "get_llm_client",
    "read_upload",
    "FileReadError",
    "draft_template",
    "CLARIFY_QUESTION",
    "extract_request",
    "RequestExtraction",
    "ExtractionError",
    "match_templates",
    "MatchResult",
    "NO_MATCH",
    "generate_body",
    "fallback_body",
]
