"""出站写回层：幂等键与单飞写回（idempotency）、HIS 写回客户端（his_client）。"""

from .his_client import (
    BODY_FIELDS,
    PAYLOAD_SCHEMA,
    TICKETS_PATH,
    WritebackError,
    build_ticket_payload,
    payload_schema_errors,
    post_ticket,
    resolve_credentials,
    send_ticket,
    validate_payload,
)
from .idempotency import (
    IdempotencyError,
    WritebackAttempt,
    attempt_write,
    confirm_and_write,
    idempotency_key,
    parse_idempotency_key,
)

__all__ = [
    "BODY_FIELDS",
    "PAYLOAD_SCHEMA",
    "TICKETS_PATH",
    "IdempotencyError",
    "WritebackAttempt",
    "WritebackError",
    "attempt_write",
    "build_ticket_payload",
    "confirm_and_write",
    "idempotency_key",
    "parse_idempotency_key",
    "payload_schema_errors",
    "post_ticket",
    "resolve_credentials",
    "send_ticket",
    "validate_payload",
]
