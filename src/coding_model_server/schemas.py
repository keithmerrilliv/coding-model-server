"""Pydantic request/response models for the FastAPI server.

Extracted from server.py so the route modules and the app wiring can share one
schema source. Pure data definitions — no app, no services, no side effects.
"""
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class ChatMessage(BaseModel):
    """A single message in the chat conversation.

    Supports OpenAI tool-calling shape: assistant messages may carry
    `tool_calls`, and tool-result turns use role='tool' with `tool_call_id`.
    """
    role: Literal["system", "user", "assistant", "tool"]
    content: Optional[str] = None
    name: Optional[str] = None
    tool_call_id: Optional[str] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None

    @field_validator('content', mode='before')
    @classmethod
    def flatten_content_parts(cls, v):
        # OpenAI multimodal content: third-party clients (qwen-code, openai-python
        # ≥1.0) may send `content` as a list of parts like
        # [{"type":"text","text":"..."}]. Flatten to a plain string so the rest
        # of the pipeline (template formatting, marker scanning) keeps working.
        # Non-text parts are dropped — there's no vision pipeline here.
        if isinstance(v, list):
            parts = []
            for part in v:
                if isinstance(part, dict) and part.get('type') == 'text':
                    text = part.get('text')
                    if isinstance(text, str):
                        parts.append(text)
            return '\n'.join(parts) if parts else None
        return v

    @field_validator('content')
    @classmethod
    def content_not_empty(cls, v: Optional[str]) -> Optional[str]:
        # Empty content is permitted for assistant turns that carry only tool_calls.
        if v is None:
            return v
        if not v.strip():
            raise ValueError('content cannot be empty when provided')
        return v


class ChatCompletionRequest(BaseModel):
    """Request body for chat completions endpoint"""
    model: str = "implementer"
    messages: List[ChatMessage]
    stream: bool = False
    max_tokens: int = Field(default=16384, ge=1, le=524288)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Any] = None  # str ("auto"|"none"|"required") or {"type":"function","function":{"name":...}}
    parallel_tool_calls: Optional[bool] = None
    # Variables handed to llama-server's Jinja chat template, e.g.
    # {"enable_thinking": false} on a hybrid template like Qwen3.6's (DEV-556).
    # Overrides the agent's own `chat_template_kwargs` when present; when both
    # are unset nothing is sent and the template's default applies, which is
    # every request's behaviour before this field existed.
    chat_template_kwargs: Optional[Dict[str, Any]] = None

    @field_validator('messages')
    @classmethod
    def messages_not_empty(cls, v: List[ChatMessage]) -> List[ChatMessage]:
        if not v:
            raise ValueError('messages array cannot be empty')
        return v


class ChatMessageResponse(BaseModel):
    """Response message format"""
    role: str
    content: str


class ChatChoice(BaseModel):
    """A single choice in chat completion response"""
    index: int
    message: ChatMessageResponse
    finish_reason: str


class UsageStats(BaseModel):
    """Token usage statistics"""
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChatCompletionResponse(BaseModel):
    """Full chat completion response"""
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: List[ChatChoice]
    usage: UsageStats


class ModelInfo(BaseModel):
    """Model information for list endpoint"""
    id: str
    object: str = "model"
    created: int
    owned_by: str
    description: str


class ModelListResponse(BaseModel):
    """Response for list models endpoint"""
    object: str = "list"
    data: List[ModelInfo]


class HealthResponse(BaseModel):
    """Health check response"""
    status: str
    model_loaded: bool
    agents: List[str]
    timestamp: str
    # Gates waiting on a human (DEV-430). A quiet daemon and a green health
    # check used to look identical whether the pipeline was idle or blocked
    # on a review nobody knew had opened. None means the count is unavailable.
    open_review_gates: Optional[int] = None


class ErrorDetail(BaseModel):
    """Error response detail"""
    message: str
    type: str
    code: int


class ErrorResponse(BaseModel):
    """Error response wrapper"""
    error: ErrorDetail


class SearchRequest(BaseModel):
    """Request to search the web"""
    query: str


class DeepDocRequest(BaseModel):
    """Request for Apple Deep Docs"""
    tool: str
    arguments: Dict[str, Any]
