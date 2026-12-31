import datetime

from agentevals.api.v1alpha1 import common_pb2 as _common_pb2
from agentevals.api.v1alpha1 import views_pb2 as _views_pb2
from google.protobuf import timestamp_pb2 as _timestamp_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class AnnotationLabel(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    ANNOTATION_LABEL_UNSPECIFIED: _ClassVar[AnnotationLabel]
    ANNOTATION_LABEL_LOOKS_CORRECT: _ClassVar[AnnotationLabel]
    ANNOTATION_LABEL_DOESNT_LOOK_CORRECT: _ClassVar[AnnotationLabel]
ANNOTATION_LABEL_UNSPECIFIED: AnnotationLabel
ANNOTATION_LABEL_LOOKS_CORRECT: AnnotationLabel
ANNOTATION_LABEL_DOESNT_LOOK_CORRECT: AnnotationLabel

class Annotation(_message.Message):
    __slots__ = ("label", "comment", "annotated_at")
    LABEL_FIELD_NUMBER: _ClassVar[int]
    COMMENT_FIELD_NUMBER: _ClassVar[int]
    ANNOTATED_AT_FIELD_NUMBER: _ClassVar[int]
    label: AnnotationLabel
    comment: str
    annotated_at: _timestamp_pb2.Timestamp
    def __init__(self, label: _Optional[_Union[AnnotationLabel, str]] = ..., comment: _Optional[str] = ..., annotated_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class AnnotationQueue(_message.Message):
    __slots__ = ("queue_id", "name", "session_ids", "created_at", "primary_trace_ids")
    QUEUE_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    SESSION_IDS_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    PRIMARY_TRACE_IDS_FIELD_NUMBER: _ClassVar[int]
    queue_id: str
    name: str
    session_ids: _containers.RepeatedScalarFieldContainer[str]
    created_at: _timestamp_pb2.Timestamp
    primary_trace_ids: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, queue_id: _Optional[str] = ..., name: _Optional[str] = ..., session_ids: _Optional[_Iterable[str]] = ..., created_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., primary_trace_ids: _Optional[_Iterable[str]] = ...) -> None: ...

class AnnotationQueueItem(_message.Message):
    __slots__ = ("item_id", "queue_id", "session_id", "primary_trace_id", "summary", "annotation", "created_at")
    ITEM_ID_FIELD_NUMBER: _ClassVar[int]
    QUEUE_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    PRIMARY_TRACE_ID_FIELD_NUMBER: _ClassVar[int]
    SUMMARY_FIELD_NUMBER: _ClassVar[int]
    ANNOTATION_FIELD_NUMBER: _ClassVar[int]
    CREATED_AT_FIELD_NUMBER: _ClassVar[int]
    item_id: str
    queue_id: str
    session_id: str
    primary_trace_id: str
    summary: _views_pb2.SessionSummary
    annotation: Annotation
    created_at: _timestamp_pb2.Timestamp
    def __init__(self, item_id: _Optional[str] = ..., queue_id: _Optional[str] = ..., session_id: _Optional[str] = ..., primary_trace_id: _Optional[str] = ..., summary: _Optional[_Union[_views_pb2.SessionSummary, _Mapping]] = ..., annotation: _Optional[_Union[Annotation, _Mapping]] = ..., created_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class CreateQueueRequest(_message.Message):
    __slots__ = ("name",)
    NAME_FIELD_NUMBER: _ClassVar[int]
    name: str
    def __init__(self, name: _Optional[str] = ...) -> None: ...

class CreateQueueResponse(_message.Message):
    __slots__ = ("queue",)
    QUEUE_FIELD_NUMBER: _ClassVar[int]
    queue: AnnotationQueue
    def __init__(self, queue: _Optional[_Union[AnnotationQueue, _Mapping]] = ...) -> None: ...

class ListQueuesRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ListQueuesResponse(_message.Message):
    __slots__ = ("queues",)
    QUEUES_FIELD_NUMBER: _ClassVar[int]
    queues: _containers.RepeatedCompositeFieldContainer[AnnotationQueue]
    def __init__(self, queues: _Optional[_Iterable[_Union[AnnotationQueue, _Mapping]]] = ...) -> None: ...

class DeleteQueueRequest(_message.Message):
    __slots__ = ("queue_id",)
    QUEUE_ID_FIELD_NUMBER: _ClassVar[int]
    queue_id: str
    def __init__(self, queue_id: _Optional[str] = ...) -> None: ...

class DeleteQueueResponse(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class AddQueueItemRequest(_message.Message):
    __slots__ = ("queue_id", "session_id", "primary_trace_id")
    QUEUE_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    PRIMARY_TRACE_ID_FIELD_NUMBER: _ClassVar[int]
    queue_id: str
    session_id: str
    primary_trace_id: str
    def __init__(self, queue_id: _Optional[str] = ..., session_id: _Optional[str] = ..., primary_trace_id: _Optional[str] = ...) -> None: ...

class AddQueueItemResponse(_message.Message):
    __slots__ = ("item", "created")
    ITEM_FIELD_NUMBER: _ClassVar[int]
    CREATED_FIELD_NUMBER: _ClassVar[int]
    item: AnnotationQueueItem
    created: bool
    def __init__(self, item: _Optional[_Union[AnnotationQueueItem, _Mapping]] = ..., created: _Optional[bool] = ...) -> None: ...

class ListQueueItemsRequest(_message.Message):
    __slots__ = ("queue_id", "page")
    QUEUE_ID_FIELD_NUMBER: _ClassVar[int]
    PAGE_FIELD_NUMBER: _ClassVar[int]
    queue_id: str
    page: _common_pb2.PageRequest
    def __init__(self, queue_id: _Optional[str] = ..., page: _Optional[_Union[_common_pb2.PageRequest, _Mapping]] = ...) -> None: ...

class ListQueueItemsResponse(_message.Message):
    __slots__ = ("items", "page")
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    PAGE_FIELD_NUMBER: _ClassVar[int]
    items: _containers.RepeatedCompositeFieldContainer[AnnotationQueueItem]
    page: _common_pb2.PageResponse
    def __init__(self, items: _Optional[_Iterable[_Union[AnnotationQueueItem, _Mapping]]] = ..., page: _Optional[_Union[_common_pb2.PageResponse, _Mapping]] = ...) -> None: ...

class DeleteQueueItemRequest(_message.Message):
    __slots__ = ("queue_id", "item_id")
    QUEUE_ID_FIELD_NUMBER: _ClassVar[int]
    ITEM_ID_FIELD_NUMBER: _ClassVar[int]
    queue_id: str
    item_id: str
    def __init__(self, queue_id: _Optional[str] = ..., item_id: _Optional[str] = ...) -> None: ...

class DeleteQueueItemResponse(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class AnnotateQueueItemRequest(_message.Message):
    __slots__ = ("queue_id", "item_id", "label", "comment", "replaces")
    QUEUE_ID_FIELD_NUMBER: _ClassVar[int]
    ITEM_ID_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    COMMENT_FIELD_NUMBER: _ClassVar[int]
    REPLACES_FIELD_NUMBER: _ClassVar[int]
    queue_id: str
    item_id: str
    label: AnnotationLabel
    comment: str
    replaces: _timestamp_pb2.Timestamp
    def __init__(self, queue_id: _Optional[str] = ..., item_id: _Optional[str] = ..., label: _Optional[_Union[AnnotationLabel, str]] = ..., comment: _Optional[str] = ..., replaces: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class AnnotateQueueItemResponse(_message.Message):
    __slots__ = ("item",)
    ITEM_FIELD_NUMBER: _ClassVar[int]
    item: AnnotationQueueItem
    def __init__(self, item: _Optional[_Union[AnnotationQueueItem, _Mapping]] = ...) -> None: ...

class RunAnnotation(_message.Message):
    __slots__ = ("trace_id", "session_id", "annotation")
    TRACE_ID_FIELD_NUMBER: _ClassVar[int]
    SESSION_ID_FIELD_NUMBER: _ClassVar[int]
    ANNOTATION_FIELD_NUMBER: _ClassVar[int]
    trace_id: str
    session_id: str
    annotation: Annotation
    def __init__(self, trace_id: _Optional[str] = ..., session_id: _Optional[str] = ..., annotation: _Optional[_Union[Annotation, _Mapping]] = ...) -> None: ...
