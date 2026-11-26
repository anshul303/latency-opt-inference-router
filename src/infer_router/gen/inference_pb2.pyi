from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class GenerateRequest(_message.Message):
    __slots__ = ("request_id", "model", "prompt", "max_tokens", "images", "think", "messages")
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    MODEL_FIELD_NUMBER: _ClassVar[int]
    PROMPT_FIELD_NUMBER: _ClassVar[int]
    MAX_TOKENS_FIELD_NUMBER: _ClassVar[int]
    IMAGES_FIELD_NUMBER: _ClassVar[int]
    THINK_FIELD_NUMBER: _ClassVar[int]
    MESSAGES_FIELD_NUMBER: _ClassVar[int]
    request_id: str
    model: str
    prompt: str
    max_tokens: int
    images: _containers.RepeatedScalarFieldContainer[bytes]
    think: bool
    messages: _containers.RepeatedCompositeFieldContainer[ChatMessage]
    def __init__(self, request_id: _Optional[str] = ..., model: _Optional[str] = ..., prompt: _Optional[str] = ..., max_tokens: _Optional[int] = ..., images: _Optional[_Iterable[bytes]] = ..., think: _Optional[bool] = ..., messages: _Optional[_Iterable[_Union[ChatMessage, _Mapping]]] = ...) -> None: ...

class ChatMessage(_message.Message):
    __slots__ = ("role", "content")
    ROLE_FIELD_NUMBER: _ClassVar[int]
    CONTENT_FIELD_NUMBER: _ClassVar[int]
    role: str
    content: str
    def __init__(self, role: _Optional[str] = ..., content: _Optional[str] = ...) -> None: ...

class GenerateChunk(_message.Message):
    __slots__ = ("text", "reasoning", "done", "metrics")
    TEXT_FIELD_NUMBER: _ClassVar[int]
    REASONING_FIELD_NUMBER: _ClassVar[int]
    DONE_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    text: str
    reasoning: str
    done: bool
    metrics: RequestMetrics
    def __init__(self, text: _Optional[str] = ..., reasoning: _Optional[str] = ..., done: _Optional[bool] = ..., metrics: _Optional[_Union[RequestMetrics, _Mapping]] = ...) -> None: ...

class RequestMetrics(_message.Message):
    __slots__ = ("node_id", "model", "queue_wait_ms", "worker_ttft_ms", "worker_ttfa_ms", "worker_total_ms", "output_tokens", "routing_ms", "prompt_tokens", "cached_tokens", "prefill_ms")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    MODEL_FIELD_NUMBER: _ClassVar[int]
    QUEUE_WAIT_MS_FIELD_NUMBER: _ClassVar[int]
    WORKER_TTFT_MS_FIELD_NUMBER: _ClassVar[int]
    WORKER_TTFA_MS_FIELD_NUMBER: _ClassVar[int]
    WORKER_TOTAL_MS_FIELD_NUMBER: _ClassVar[int]
    OUTPUT_TOKENS_FIELD_NUMBER: _ClassVar[int]
    ROUTING_MS_FIELD_NUMBER: _ClassVar[int]
    PROMPT_TOKENS_FIELD_NUMBER: _ClassVar[int]
    CACHED_TOKENS_FIELD_NUMBER: _ClassVar[int]
    PREFILL_MS_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    model: str
    queue_wait_ms: float
    worker_ttft_ms: float
    worker_ttfa_ms: float
    worker_total_ms: float
    output_tokens: int
    routing_ms: float
    prompt_tokens: int
    cached_tokens: int
    prefill_ms: float
    def __init__(self, node_id: _Optional[str] = ..., model: _Optional[str] = ..., queue_wait_ms: _Optional[float] = ..., worker_ttft_ms: _Optional[float] = ..., worker_ttfa_ms: _Optional[float] = ..., worker_total_ms: _Optional[float] = ..., output_tokens: _Optional[int] = ..., routing_ms: _Optional[float] = ..., prompt_tokens: _Optional[int] = ..., cached_tokens: _Optional[int] = ..., prefill_ms: _Optional[float] = ...) -> None: ...

class EmbedRequest(_message.Message):
    __slots__ = ("request_id", "model", "inputs")
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    MODEL_FIELD_NUMBER: _ClassVar[int]
    INPUTS_FIELD_NUMBER: _ClassVar[int]
    request_id: str
    model: str
    inputs: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, request_id: _Optional[str] = ..., model: _Optional[str] = ..., inputs: _Optional[_Iterable[str]] = ...) -> None: ...

class Embedding(_message.Message):
    __slots__ = ("values",)
    VALUES_FIELD_NUMBER: _ClassVar[int]
    values: _containers.RepeatedScalarFieldContainer[float]
    def __init__(self, values: _Optional[_Iterable[float]] = ...) -> None: ...

class EmbedResponse(_message.Message):
    __slots__ = ("embeddings", "metrics")
    EMBEDDINGS_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    embeddings: _containers.RepeatedCompositeFieldContainer[Embedding]
    metrics: RequestMetrics
    def __init__(self, embeddings: _Optional[_Iterable[_Union[Embedding, _Mapping]]] = ..., metrics: _Optional[_Union[RequestMetrics, _Mapping]] = ...) -> None: ...

class ModelSlot(_message.Message):
    __slots__ = ("model", "kind", "capabilities", "parallel", "active", "queued", "tokens_per_sec", "state", "vram_bytes", "idle_s", "age_s", "load_ms", "ctx_pool", "ctx_reserved", "max_request_ctx", "prompt_tokens_total", "cached_tokens_total", "prefill_tps")
    MODEL_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    PARALLEL_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    QUEUED_FIELD_NUMBER: _ClassVar[int]
    TOKENS_PER_SEC_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    VRAM_BYTES_FIELD_NUMBER: _ClassVar[int]
    IDLE_S_FIELD_NUMBER: _ClassVar[int]
    AGE_S_FIELD_NUMBER: _ClassVar[int]
    LOAD_MS_FIELD_NUMBER: _ClassVar[int]
    CTX_POOL_FIELD_NUMBER: _ClassVar[int]
    CTX_RESERVED_FIELD_NUMBER: _ClassVar[int]
    MAX_REQUEST_CTX_FIELD_NUMBER: _ClassVar[int]
    PROMPT_TOKENS_TOTAL_FIELD_NUMBER: _ClassVar[int]
    CACHED_TOKENS_TOTAL_FIELD_NUMBER: _ClassVar[int]
    PREFILL_TPS_FIELD_NUMBER: _ClassVar[int]
    model: str
    kind: str
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    parallel: int
    active: int
    queued: int
    tokens_per_sec: float
    state: str
    vram_bytes: int
    idle_s: float
    age_s: float
    load_ms: float
    ctx_pool: int
    ctx_reserved: int
    max_request_ctx: int
    prompt_tokens_total: int
    cached_tokens_total: int
    prefill_tps: float
    def __init__(self, model: _Optional[str] = ..., kind: _Optional[str] = ..., capabilities: _Optional[_Iterable[str]] = ..., parallel: _Optional[int] = ..., active: _Optional[int] = ..., queued: _Optional[int] = ..., tokens_per_sec: _Optional[float] = ..., state: _Optional[str] = ..., vram_bytes: _Optional[int] = ..., idle_s: _Optional[float] = ..., age_s: _Optional[float] = ..., load_ms: _Optional[float] = ..., ctx_pool: _Optional[int] = ..., ctx_reserved: _Optional[int] = ..., max_request_ctx: _Optional[int] = ..., prompt_tokens_total: _Optional[int] = ..., cached_tokens_total: _Optional[int] = ..., prefill_tps: _Optional[float] = ...) -> None: ...

class LoadableModel(_message.Message):
    __slots__ = ("model", "est_bytes", "parallel")
    MODEL_FIELD_NUMBER: _ClassVar[int]
    EST_BYTES_FIELD_NUMBER: _ClassVar[int]
    PARALLEL_FIELD_NUMBER: _ClassVar[int]
    model: str
    est_bytes: int
    parallel: int
    def __init__(self, model: _Optional[str] = ..., est_bytes: _Optional[int] = ..., parallel: _Optional[int] = ...) -> None: ...

class StatusRequest(_message.Message):
    __slots__ = ("interval_ms",)
    INTERVAL_MS_FIELD_NUMBER: _ClassVar[int]
    interval_ms: int
    def __init__(self, interval_ms: _Optional[int] = ...) -> None: ...

class NodeStatus(_message.Message):
    __slots__ = ("node_id", "accelerator", "vram_total_bytes", "vram_used_bytes", "models", "timestamp_ms", "loadable", "profile")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    ACCELERATOR_FIELD_NUMBER: _ClassVar[int]
    VRAM_TOTAL_BYTES_FIELD_NUMBER: _ClassVar[int]
    VRAM_USED_BYTES_FIELD_NUMBER: _ClassVar[int]
    MODELS_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_MS_FIELD_NUMBER: _ClassVar[int]
    LOADABLE_FIELD_NUMBER: _ClassVar[int]
    PROFILE_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    accelerator: str
    vram_total_bytes: int
    vram_used_bytes: int
    models: _containers.RepeatedCompositeFieldContainer[ModelSlot]
    timestamp_ms: int
    loadable: _containers.RepeatedCompositeFieldContainer[LoadableModel]
    profile: str
    def __init__(self, node_id: _Optional[str] = ..., accelerator: _Optional[str] = ..., vram_total_bytes: _Optional[int] = ..., vram_used_bytes: _Optional[int] = ..., models: _Optional[_Iterable[_Union[ModelSlot, _Mapping]]] = ..., timestamp_ms: _Optional[int] = ..., loadable: _Optional[_Iterable[_Union[LoadableModel, _Mapping]]] = ..., profile: _Optional[str] = ...) -> None: ...

class LoadRequest(_message.Message):
    __slots__ = ("model", "parallel")
    MODEL_FIELD_NUMBER: _ClassVar[int]
    PARALLEL_FIELD_NUMBER: _ClassVar[int]
    model: str
    parallel: int
    def __init__(self, model: _Optional[str] = ..., parallel: _Optional[int] = ...) -> None: ...

class UnloadRequest(_message.Message):
    __slots__ = ("model",)
    MODEL_FIELD_NUMBER: _ClassVar[int]
    model: str
    def __init__(self, model: _Optional[str] = ...) -> None: ...

class LoadResponse(_message.Message):
    __slots__ = ("model", "took_ms")
    MODEL_FIELD_NUMBER: _ClassVar[int]
    TOOK_MS_FIELD_NUMBER: _ClassVar[int]
    model: str
    took_ms: float
    def __init__(self, model: _Optional[str] = ..., took_ms: _Optional[float] = ...) -> None: ...

class ListModelsRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ModelInfo(_message.Message):
    __slots__ = ("id", "kind", "capabilities", "replicas", "nodes", "total_slots", "active", "queued")
    ID_FIELD_NUMBER: _ClassVar[int]
    KIND_FIELD_NUMBER: _ClassVar[int]
    CAPABILITIES_FIELD_NUMBER: _ClassVar[int]
    REPLICAS_FIELD_NUMBER: _ClassVar[int]
    NODES_FIELD_NUMBER: _ClassVar[int]
    TOTAL_SLOTS_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    QUEUED_FIELD_NUMBER: _ClassVar[int]
    id: str
    kind: str
    capabilities: _containers.RepeatedScalarFieldContainer[str]
    replicas: int
    nodes: _containers.RepeatedScalarFieldContainer[str]
    total_slots: int
    active: int
    queued: int
    def __init__(self, id: _Optional[str] = ..., kind: _Optional[str] = ..., capabilities: _Optional[_Iterable[str]] = ..., replicas: _Optional[int] = ..., nodes: _Optional[_Iterable[str]] = ..., total_slots: _Optional[int] = ..., active: _Optional[int] = ..., queued: _Optional[int] = ...) -> None: ...

class ModelList(_message.Message):
    __slots__ = ("models",)
    MODELS_FIELD_NUMBER: _ClassVar[int]
    models: _containers.RepeatedCompositeFieldContainer[ModelInfo]
    def __init__(self, models: _Optional[_Iterable[_Union[ModelInfo, _Mapping]]] = ...) -> None: ...
