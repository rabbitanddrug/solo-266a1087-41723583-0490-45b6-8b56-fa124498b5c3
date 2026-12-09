"""On-disk storage for original MIDI files, validation indexes and exports.

Layout (root defaults to ``<project>/data``, override with ``MIDI_DATA_DIR``)::

    data/
      originals/<file_id>.mid     # the validated original bytes, untouched
      index/<file_id>.json        # persisted validation index (byte count reported)
      exports/<export_id>.mid     # every exported independent clip

The index is written atomically; the reported ``index_bytes`` is the actual
size of the JSON file on disk.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("MIDI_DATA_DIR", str(PROJECT_ROOT / "data")))
ORIGINAL_DIR = DATA_DIR / "originals"
INDEX_DIR = DATA_DIR / "index"
EXPORT_DIR = DATA_DIR / "exports"

for _d in (ORIGINAL_DIR, INDEX_DIR, EXPORT_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def original_path(file_id: str) -> Path:
    return ORIGINAL_DIR / f"{file_id}.mid"


def index_path(file_id: str) -> Path:
    return INDEX_DIR / f"{file_id}.json"


def export_path(export_id: str) -> Path:
    return EXPORT_DIR / f"{export_id}.mid"


def save_original(file_id: str, data: bytes) -> Path:
    path = original_path(file_id)
    tmp = path.with_suffix(".mid.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return path


def write_index(file_id: str, index: dict[str, Any]) -> tuple[Path, int]:
    """Persist the index as UTF-8 JSON; return (path, on-disk byte count)."""
    path = index_path(file_id)
    payload = json.dumps(index, ensure_ascii=False, indent=2, sort_keys=False).encode("utf-8")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, path)
    return path, path.stat().st_size


def read_index(file_id: str) -> dict[str, Any]:
    path = index_path(file_id)
    return json.loads(path.read_text(encoding="utf-8"))


def index_bytes_on_disk(file_id: str) -> int:
    return index_path(file_id).stat().st_size


def save_export(export_id: str, data: bytes) -> Path:
    path = export_path(export_id)
    tmp = path.with_suffix(".mid.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return path


def list_indexes() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in sorted(INDEX_DIR.glob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        out.append({
            "file_id": doc.get("file_id"),
            "original_filename": doc.get("original_filename"),
            "size_bytes": doc.get("size_bytes"),
            "index_bytes": p.stat().st_size,
            "ppqn": (doc.get("division") or {}).get("ppqn"),
            "channel": doc.get("channel"),
            "end_tick": (doc.get("track") or {}).get("end_tick"),
            "note_count": doc.get("note_count"),
            "tempo_count": doc.get("tempo_count"),
            "event_count": doc.get("event_count"),
        })
    return out
