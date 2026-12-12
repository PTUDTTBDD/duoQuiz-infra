"""Lightweight Redis progress tracker for real-time PDF processing status."""

from __future__ import annotations

import json
import logging
import os
import socket
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger("docling-service.progress")

PROGRESS_KEY_PREFIX = "doc:progress:"
PROGRESS_TTL_SECONDS = 3600


def _resp_set_ex(redis_url: str, key: str, value: str, ttl_seconds: int) -> None:
    """Minimal RESP SET EX fallback using Python stdlib sockets when redis-py is absent."""
    parsed = urlparse(redis_url)
    host = parsed.hostname or "redis"
    port = parsed.port or 6379
    password = parsed.password
    parts_list: list[list[str]] = []
    if password:
        parts_list.append(["AUTH", password])
    parts_list.append(["SET", key, value, "EX", str(ttl_seconds)])

    chunks: list[bytes] = []
    for cmd in parts_list:
        chunks.append(f"*{len(cmd)}\r\n".encode("utf-8"))
        for arg in cmd:
            encoded = arg.encode("utf-8")
            chunks.append(f"${len(encoded)}\r\n".encode("utf-8") + encoded + b"\r\n")

    with socket.create_connection((host, port), timeout=1.5) as sock:
        sock.sendall(b"".join(chunks))
        sock.recv(128)


class ProgressTracker:
    """Writes live document parsing progress to Redis; never raises on Redis failure."""

    def __init__(self, redis_url: str | None = None) -> None:
        self._redis_url = redis_url or os.environ.get("REDIS_URL", "redis://redis:6379")
        self._client: Any | None = None
        self._use_socket_fallback = False

    def _get_client(self) -> Any | None:
        if self._use_socket_fallback:
            return None
        if self._client is not None:
            return self._client
        try:
            import redis

            self._client = redis.Redis.from_url(
                self._redis_url,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
                decode_responses=True,
            )
            return self._client
        except Exception:
            self._use_socket_fallback = True
            return None

    def report(
        self,
        document_id: str,
        *,
        percent: int,
        stage: str,
        stage_label: str,
        processed_pages: int = 0,
        total_pages: int = 0,
    ) -> None:
        clamped_percent = max(0, min(99, int(percent)))
        payload_json = json.dumps(
            {
                "percent": clamped_percent,
                "stage": stage,
                "stageLabel": stage_label,
                "processedPages": max(0, int(processed_pages)),
                "totalPages": max(0, int(total_pages)),
                "updatedAt": datetime.now(timezone.utc).isoformat(),
            },
            ensure_ascii=False,
        )
        key = f"{PROGRESS_KEY_PREFIX}{document_id}"
        try:
            client = self._get_client()
            if client is not None:
                client.set(key, payload_json, ex=PROGRESS_TTL_SECONDS)
            else:
                _resp_set_ex(self._redis_url, key, payload_json, PROGRESS_TTL_SECONDS)
        except Exception as exc:
            logger.debug("Failed to write progress for document_id=%s: %s", document_id, exc)
