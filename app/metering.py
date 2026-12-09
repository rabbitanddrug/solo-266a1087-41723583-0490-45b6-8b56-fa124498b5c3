"""Small, dependency-free counters for encoded-byte retention.

The export path must never hold a whole encoded clip in memory: encoding is
streamed chunk-by-chunk and the response is streamed in fixed-size reads.
This module makes that measurable instead of merely asserted:

* :func:`export_scope` opens a per-request scope (stored in a context
  variable) that records
    - ``peak_retained_encoded_bytes``: the largest number of encoded clip
      bytes alive at once while the encoder generator is suspended,
    - ``peak_write_chunk_bytes``: the largest encoded chunk handed to a
      disk write,
    - ``whole_clip_materializations``: increments whenever a consumer joins
      the whole stream into one buffer (must stay 0 on the export path),
* :func:`send_chunk` records the response-side chunk sizes globally so the
  demo can report the peak bytes held while sending.

Counters are plain integers; the cost when no scope is open is one context
variable lookup per chunk.
"""

from __future__ import annotations

import contextlib
import threading
from contextvars import ContextVar
from typing import Iterator


class ExportScope:
    """Running totals for one export request."""

    __slots__ = (
        "encoded_chunks",
        "peak_retained_encoded_bytes",
        "peak_write_chunk_bytes",
        "whole_clip_materializations",
        "_live",
    )

    def __init__(self) -> None:
        self.encoded_chunks = 0
        self.peak_retained_encoded_bytes = 0
        self.peak_write_chunk_bytes = 0
        self.whole_clip_materializations = 0
        self._live = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "encoded_chunks": self.encoded_chunks,
            "peak_retained_encoded_bytes": self.peak_retained_encoded_bytes,
            "peak_write_chunk_bytes": self.peak_write_chunk_bytes,
            "whole_clip_materializations": self.whole_clip_materializations,
        }


_CURRENT: ContextVar[ExportScope | None] = ContextVar("export_scope", default=None)


@contextlib.contextmanager
def export_scope() -> Iterator[ExportScope]:
    """Open the measurement scope used by the encoder and the disk writer."""
    scope = ExportScope()
    token = _CURRENT.set(scope)
    try:
        yield scope
    finally:
        _CURRENT.reset(token)


def _scope() -> ExportScope | None:
    return _CURRENT.get()


def encoded_chunk_retained(nbytes: int) -> None:
    """Called by the encoder when it yields a chunk of ``nbytes``."""
    scope = _scope()
    if scope is None:
        return
    scope.encoded_chunks += 1
    scope._live += nbytes
    if scope._live > scope.peak_retained_encoded_bytes:
        scope.peak_retained_encoded_bytes = scope._live


def encoded_chunk_released(nbytes: int) -> None:
    """Called when the consumer has taken the chunk and the encoder drops it."""
    scope = _scope()
    if scope is not None:
        scope._live -= nbytes


def write_chunk(nbytes: int) -> None:
    """Called by the atomic writer for every encoded chunk written."""
    scope = _scope()
    if scope is not None and nbytes > scope.peak_write_chunk_bytes:
        scope.peak_write_chunk_bytes = nbytes


def whole_clip_materialized(nbytes: int) -> None:
    """Called when a whole encoded clip is joined into one bytes object."""
    scope = _scope()
    if scope is not None:
        scope.whole_clip_materializations += 1


# --- response-sending side (global; streamed after the handler returns) -----

_send_lock = threading.Lock()
_send_chunks = 0
_send_peak_bytes = 0


def send_chunk(nbytes: int) -> None:
    global _send_chunks, _send_peak_bytes
    with _send_lock:
        _send_chunks += 1
        if nbytes > _send_peak_bytes:
            _send_peak_bytes = nbytes


def send_stats() -> dict[str, int]:
    with _send_lock:
        return {"chunks_sent": _send_chunks, "peak_send_chunk_bytes": _send_peak_bytes}


def reset_send_stats() -> None:
    global _send_chunks, _send_peak_bytes
    with _send_lock:
        _send_chunks = 0
        _send_peak_bytes = 0
