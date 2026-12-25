"""本机状态层：SQLite 存储（store）、状态机（transitions）、写回幂等与回执。"""

from .store import (
    REQUIRED_TRACE_FIELDS,
    SCHEMA_VERSION,
    TABLES,
    StoreError,
    StoreValidationError,
    connect,
    migrate,
    open_store,
    resolve_db_path,
)

__all__ = [
    "REQUIRED_TRACE_FIELDS",
    "SCHEMA_VERSION",
    "TABLES",
    "StoreError",
    "StoreValidationError",
    "connect",
    "migrate",
    "open_store",
    "resolve_db_path",
]
