from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class Tier(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    TIER_UNSPECIFIED: _ClassVar[Tier]
    TIER_SMALL: _ClassVar[Tier]
    TIER_MEDIUM: _ClassVar[Tier]
    TIER_LARGE: _ClassVar[Tier]

class Task(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    TASK_UNSPECIFIED: _ClassVar[Task]
    TASK_CHAT: _ClassVar[Task]
    TASK_VISION: _ClassVar[Task]
TIER_UNSPECIFIED: Tier
TIER_SMALL: Tier
TIER_MEDIUM: Tier
TIER_LARGE: Tier
TASK_UNSPECIFIED: Task
TASK_CHAT: Task
TASK_VISION: Task

class ModelSlot(_message.Message):
    __slots__ = ("task", "tier", "model", "parallel", "active", "queued", "tokens_per_sec", "state", "vram_bytes")
    TASK_FIELD_NUMBER: _ClassVar[int]
    TIER_FIELD_NUMBER: _ClassVar[int]
    MODEL_FIELD_NUMBER: _ClassVar[int]
    PARALLEL_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_FIELD_NUMBER: _ClassVar[int]
    QUEUED_FIELD_NUMBER: _ClassVar[int]
    TOKENS_PER_SEC_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    VRAM_BYTES_FIELD_NUMBER: _ClassVar[int]
    task: Task
    tier: Tier
    model: str
    parallel: int
    active: int
    queued: int
    tokens_per_sec: float
    state: str
    vram_bytes: int
    def __init__(self, task: _Optional[_Union[Task, str]] = ..., tier: _Optional[_Union[Tier, str]] = ..., model: _Optional[str] = ..., parallel: _Optional[int] = ..., active: _Optional[int] = ..., queued: _Optional[int] = ..., tokens_per_sec: _Optional[float] = ..., state: _Optional[str] = ..., vram_bytes: _Optional[int] = ...) -> None: ...

class GenerateRequest(_message.Message):
    __slots__ = ("request_id", "prompt", "max_tokens", "tier", "task", "images")
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    PROMPT_FIELD_NUMBER: _ClassVar[int]
    MAX_TOKENS_FIELD_NUMBER: _ClassVar[int]
    TIER_FIELD_NUMBER: _ClassVar[int]
    TASK_FIELD_NUMBER: _ClassVar[int]
    IMAGES_FIELD_NUMBER: _ClassVar[int]
    request_id: str
    prompt: str
    max_tokens: int
    tier: Tier
    task: Task
    images: _containers.RepeatedScalarFieldContainer[bytes]
    def __init__(self, request_id: _Optional[str] = ..., prompt: _Optional[str] = ..., max_tokens: _Optional[int] = ..., tier: _Optional[_Union[Tier, str]] = ..., task: _Optional[_Union[Task, str]] = ..., images: _Optional[_Iterable[bytes]] = ...) -> None: ...

class GenerateChunk(_message.Message):
    __slots__ = ("text", "done", "metrics")
    TEXT_FIELD_NUMBER: _ClassVar[int]
    DONE_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    text: str
    done: bool
    metrics: RequestMetrics
    def __init__(self, text: _Optional[str] = ..., done: _Optional[bool] = ..., metrics: _Optional[_Union[RequestMetrics, _Mapping]] = ...) -> None: ...

class RequestMetrics(_message.Message):
    __slots__ = ("node_id", "model", "tier", "queue_wait_ms", "worker_ttft_ms", "worker_total_ms", "output_tokens", "routing_ms", "task")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    MODEL_FIELD_NUMBER: _ClassVar[int]
    TIER_FIELD_NUMBER: _ClassVar[int]
    QUEUE_WAIT_MS_FIELD_NUMBER: _ClassVar[int]
    WORKER_TTFT_MS_FIELD_NUMBER: _ClassVar[int]
    WORKER_TOTAL_MS_FIELD_NUMBER: _ClassVar[int]
    OUTPUT_TOKENS_FIELD_NUMBER: _ClassVar[int]
    ROUTING_MS_FIELD_NUMBER: _ClassVar[int]
    TASK_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    model: str
    tier: Tier
    queue_wait_ms: float
    worker_ttft_ms: float
    worker_total_ms: float
    output_tokens: int
    routing_ms: float
    task: Task
    def __init__(self, node_id: _Optional[str] = ..., model: _Optional[str] = ..., tier: _Optional[_Union[Tier, str]] = ..., queue_wait_ms: _Optional[float] = ..., worker_ttft_ms: _Optional[float] = ..., worker_total_ms: _Optional[float] = ..., output_tokens: _Optional[int] = ..., routing_ms: _Optional[float] = ..., task: _Optional[_Union[Task, str]] = ...) -> None: ...

class StatusRequest(_message.Message):
    __slots__ = ("interval_ms",)
    INTERVAL_MS_FIELD_NUMBER: _ClassVar[int]
    interval_ms: int
    def __init__(self, interval_ms: _Optional[int] = ...) -> None: ...

class NodeStatus(_message.Message):
    __slots__ = ("node_id", "accelerator", "vram_total_bytes", "vram_used_bytes", "active_requests", "queued_requests", "max_concurrency", "models", "models_loaded", "ewma_tokens_per_sec", "timestamp_ms")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    ACCELERATOR_FIELD_NUMBER: _ClassVar[int]
    VRAM_TOTAL_BYTES_FIELD_NUMBER: _ClassVar[int]
    VRAM_USED_BYTES_FIELD_NUMBER: _ClassVar[int]
    ACTIVE_REQUESTS_FIELD_NUMBER: _ClassVar[int]
    QUEUED_REQUESTS_FIELD_NUMBER: _ClassVar[int]
    MAX_CONCURRENCY_FIELD_NUMBER: _ClassVar[int]
    MODELS_FIELD_NUMBER: _ClassVar[int]
    MODELS_LOADED_FIELD_NUMBER: _ClassVar[int]
    EWMA_TOKENS_PER_SEC_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_MS_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    accelerator: str
    vram_total_bytes: int
    vram_used_bytes: int
    active_requests: int
    queued_requests: int
    max_concurrency: int
    models: _containers.RepeatedCompositeFieldContainer[ModelSlot]
    models_loaded: _containers.RepeatedScalarFieldContainer[str]
    ewma_tokens_per_sec: float
    timestamp_ms: int
    def __init__(self, node_id: _Optional[str] = ..., accelerator: _Optional[str] = ..., vram_total_bytes: _Optional[int] = ..., vram_used_bytes: _Optional[int] = ..., active_requests: _Optional[int] = ..., queued_requests: _Optional[int] = ..., max_concurrency: _Optional[int] = ..., models: _Optional[_Iterable[_Union[ModelSlot, _Mapping]]] = ..., models_loaded: _Optional[_Iterable[str]] = ..., ewma_tokens_per_sec: _Optional[float] = ..., timestamp_ms: _Optional[int] = ...) -> None: ...
