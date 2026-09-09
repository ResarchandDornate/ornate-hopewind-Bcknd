"""Redis Streams buffer between MQTT ingestion and the batch DB writer.

Streams rather than a plain list (LPUSH/BRPOP) for the consumer-group
semantics: at-least-once delivery with explicit ACKs, so if the batch worker
dies mid-batch its unacked messages are still claimable on restart instead of
being silently lost.

Keys are namespaced with REDIS_KEY_PREFIX — never assume this Redis DB belongs
to us alone.
"""

from __future__ import annotations

import logging
from typing import List, Optional, Tuple

import redis
from django.conf import settings

logger = logging.getLogger(__name__)

STREAM_KEY = f"{settings.REDIS_KEY_PREFIX}mqtt:stream"
GROUP_NAME = "device_batch_workers"

_client: Optional[redis.Redis] = None


def get_redis_client() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis(
            host=settings.REDIS_HOST,
            port=settings.REDIS_PORT,
            db=settings.REDIS_DB,
            decode_responses=True,
        )
    return _client


def enqueue_message(topic: str, payload: str) -> None:
    """Called from the MQTT worker's on_message — the only thing it does. No
    validation and no DB access here; that all happens in the batch worker."""
    get_redis_client().xadd(STREAM_KEY, {"topic": topic, "payload": payload})


def ensure_consumer_group() -> None:
    """Idempotent — safe to call on every batch-worker start."""
    client = get_redis_client()
    try:
        client.xgroup_create(STREAM_KEY, GROUP_NAME, id="0", mkstream=True)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def read_batch(consumer_name: str, count: int = 100, block_ms: int = 2000) -> List[Tuple]:
    """Pull up to `count` pending messages, waiting up to `block_ms` when the
    stream is empty. Returns [(message_id, {"topic":..., "payload":...}), ...].
    """
    response = get_redis_client().xreadgroup(
        GROUP_NAME, consumer_name, {STREAM_KEY: ">"}, count=count, block=block_ms
    )
    if not response:
        return []
    # response shape: [(stream_key, [(msg_id, {field: value, ...}), ...])]
    _, entries = response[0]
    return entries


def ack(message_ids) -> None:
    """ACK only after a successful write — an unacked message is re-claimable
    by a restarted worker rather than lost."""
    if not message_ids:
        return
    get_redis_client().xack(STREAM_KEY, GROUP_NAME, *message_ids)


def queue_depth() -> int:
    """Approximate backlog length — surfaced by the health endpoint."""
    try:
        return int(get_redis_client().xlen(STREAM_KEY))
    except Exception:
        logger.exception("Failed to read queue depth")
        return -1
