"""FastAPI service: validate + archive format-0 MIDI, export tick slices.

Run locally::

    uvicorn app.main:app --host 0.0.0.0 --port 8000

or via Docker Compose (see docker-compose.yml).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from fastapi import FastAPI, File, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile as StarletteUploadFile

from . import metering, storage
from .midi_codec import MIDIError, build_slice, parse_midi, read_track_span


class ExportFailed(Exception):
    """Disk/encoding failure while committing an export (no receipt is sent)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

# All ids are 16 lowercase hex chars (uuid4().hex[:16]); validate path ids so
# a crafted segment cannot escape the storage directories.
_ID_RE = re.compile(r"^[0-9a-f]{16}$")


def _valid_id(value: str) -> bool:
    return bool(_ID_RE.fullmatch(value))

app = FastAPI(
    title="MIDI Rehearsal Segment Cutter",
    version="1.0.0",
    description=(
        "Receive format-0 / PPQN / single-channel MIDI, validate the whole "
        "track with a self-written codec (running status supported), archive "
        "the original plus a disk index, and repeatedly export independent "
        "MIDI clips for half-open tick ranges [start, end)."
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(MIDIError)
async def midi_error_handler(_request: Request, exc: MIDIError) -> JSONResponse:
    """All codec errors become 400 with flat byte-position fields."""
    return JSONResponse(status_code=400, content=exc.to_dict())


@app.exception_handler(ExportFailed)
async def export_failed_handler(_request: Request, exc: ExportFailed) -> JSONResponse:
    """A mid-write export failure is a 500 with no receipt and no new clip."""
    return JSONResponse(
        status_code=500,
        content={
            "error": "export_write_failed",
            "message": exc.message,
            "export_committed": False,
        },
    )


def _not_found(message: str, **extra: Any) -> JSONResponse:
    content = {"error": "not_found", "message": message, **extra}
    return JSONResponse(status_code=404, content=content)


def _server_error(message: str, **extra: Any) -> JSONResponse:  # pragma: no cover
    content = {"error": "internal_error", "message": message, **extra}
    return JSONResponse(status_code=500, content=content)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class ExportRequest(BaseModel):
    start_tick: int = Field(..., ge=0, description="First tick of the clip (inclusive).")
    end_tick: int = Field(..., ge=0, description="One-past-last tick of the clip (exclusive).")
    filename: Optional[str] = Field(
        default=None, description="Optional base name for the downloaded file."
    )


# ---------------------------------------------------------------------------
# General
# ---------------------------------------------------------------------------


@app.get("/health", tags=["meta"])
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "midi-rehearsal-cutter",
        "data_dir": str(storage.DATA_DIR),
        "time": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "midi-rehearsal-cutter",
        "docs": "/docs",
        "endpoints": {
            "upload": "POST /api/midi  (multipart field 'file', or raw MIDI body)",
            "list": "GET /api/midi",
            "detail": "GET /api/midi/{file_id}",
            "original": "GET /api/midi/{file_id}/original",
            "export": "POST /api/midi/{file_id}/exports  {start_tick, end_tick}",
            "download_export": "GET /api/exports/{export_id}/file",
            "export_list": "GET /api/exports",
            "health": "GET /health",
        },
        "storage": {
            "originals": str(storage.ORIGINAL_DIR),
            "index": str(storage.INDEX_DIR),
            "exports": str(storage.EXPORT_DIR),
        },
    }


# ---------------------------------------------------------------------------
# Upload / archive / index
# ---------------------------------------------------------------------------


@app.post("/api/midi", status_code=201, tags=["midi"])
@app.post("/api/upload", status_code=201, tags=["midi"])
@app.post("/upload", status_code=201, tags=["midi"])
@app.post("/midi", status_code=201, tags=["midi"])
async def upload_midi(
    request: Request,
    file: Optional[UploadFile] = File(default=None),
) -> JSONResponse:
    """Validate the entire MIDI track, then save the original and its index.

    Accepts ``multipart/form-data`` (any file field name; the documented one
    is ``file``) or a raw MIDI request body (``Content-Type: audio/midi`` /
    ``application/octet-stream``). Malformed files are rejected with HTTP 400
    and a byte position; nothing is archived for a rejected upload.
    """
    is_multipart = request.headers.get("content-type", "").startswith(
        "multipart/form-data"
    )
    if file is None and is_multipart:
        # Tolerate clients that name the upload field differently (e.g. ``midi``).
        # The multipart parser yields Starlette UploadFile instances (FastAPI's
        # UploadFile is a subclass), so check against the Starlette base.
        form = await request.form()
        for value in form.values():
            if isinstance(value, StarletteUploadFile):
                file = value  # type: ignore[assignment]
                break

    if file is not None:
        data = await file.read()
        filename = Path(file.filename or "upload.mid").name or "upload.mid"
    elif is_multipart:
        # A multipart body without any file part; the stream was already
        # consumed by form parsing, so do not call request.body() here.
        data = b""
        filename = "upload.mid"
    else:
        data = await request.body()
        filename = Path(request.query_params.get("filename", "upload.mid")).name or "upload.mid"

    if not data:
        return JSONResponse(
            status_code=400,
            content={
                "error": "empty_upload",
                "message": "request body is empty; send a MIDI file as multipart 'file' or raw body",
                "byte_offset": 0,
                "byte_position": 1,
            },
        )

    # Validation happens BEFORE any byte is written to the archive.
    doc = parse_midi(data)

    file_id = storage.new_id()
    original_path = storage.save_original(file_id, data)

    index = doc.index_dict(file_id=file_id, original_filename=filename)
    index["created_at"] = datetime.now(timezone.utc).isoformat()
    index_path, index_bytes = storage.write_index(file_id, index)

    return JSONResponse(
        status_code=201,
        content={
            "file_id": file_id,
            "filename": filename,
            "status": "archived",
            "size_bytes": len(data),
            "midi_format": doc.midi_format,
            "ppqn": doc.ppqn,
            "channel": doc.channel,
            "end_tick": doc.end_tick,
            "event_count": len(doc.events),
            "note_count": len(doc.notes),
            "tempo_count": len(doc.tempos),
            "index_bytes": index_bytes,
            "index_path": str(index_path),
            "original_path": str(original_path),
            "index_url": f"/api/midi/{file_id}",
            "original_url": f"/api/midi/{file_id}/original",
            "export_url": f"/api/midi/{file_id}/exports",
        },
    )


@app.get("/api/midi", tags=["midi"])
def list_midi() -> dict[str, Any]:
    items = storage.list_indexes()
    return {"count": len(items), "items": items}


@app.get("/api/midi/{file_id}", tags=["midi"])
def get_midi(file_id: str) -> JSONResponse:
    if not _valid_id(file_id):
        return _not_found("unknown file_id", file_id=file_id)
    path = storage.index_path(file_id)
    if not path.exists():
        return _not_found("no archived MIDI with this file_id", file_id=file_id)
    try:
        index = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:  # pragma: no cover
        return _server_error(f"index unreadable: {exc}", file_id=file_id)
    index["index_bytes"] = path.stat().st_size
    return JSONResponse(content=index)


@app.get("/api/midi/{file_id}/original", tags=["midi"])
def download_original(file_id: str) -> Response:
    if not _valid_id(file_id):
        return _not_found("unknown file_id", file_id=file_id)
    path = storage.original_path(file_id)
    if not path.exists():
        return _not_found("no archived original with this file_id", file_id=file_id)
    filename = f"{file_id}.mid"
    idx = storage.index_path(file_id)
    if idx.exists():
        try:
            filename = json.loads(idx.read_text(encoding="utf-8")).get(
                "original_filename", filename
            )
        except (json.JSONDecodeError, OSError):
            pass
    return FileResponse(
        path,
        media_type="audio/midi",
        filename=filename,
        headers={"X-File-Id": file_id},
    )


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _wants_file_bytes(request: Request) -> bool:
    if request.query_params.get("response", "").lower() in ("file", "bytes", "download"):
        return True
    accept = request.headers.get("accept", "").lower()
    return "audio/midi" in accept or "application/octet-stream" in accept


DOWNLOAD_CHUNK = 4096  # fixed send buffer: peak send bytes do not follow clip size


async def _stream_export_file(
    export_file: Path, export_id: str
) -> AsyncIterator[bytes]:
    """Stream the committed export to the client in fixed-size chunks.

    The file on disk *is* the canonical export (the exact bytes
    ``GET /api/exports/{id}/file`` serves), so the direct-return mode reads
    it back chunk by chunk instead of holding a response-sized buffer.

    If the client disconnects before even the first chunk is sent, the
    just-committed export is removed again: no bytes of the clip reached the
    caller, so it must not appear as a new export.
    """
    sent = False
    try:
        with export_file.open("rb") as fh:
            while True:
                chunk = fh.read(DOWNLOAD_CHUNK)
                if not chunk:
                    break
                sent = True
                metering.send_chunk(len(chunk))
                yield chunk
    finally:
        if not sent:
            storage.delete_export(export_id)


@app.post("/api/midi/{file_id}/exports", status_code=201, tags=["export"])
@app.post("/api/midi/{file_id}/export", status_code=201, tags=["export"])
@app.post("/api/midi/{file_id}/slice", status_code=201, tags=["export"])
async def create_export(file_id: str, req: ExportRequest, request: Request) -> Response:
    if not _valid_id(file_id):
        return _not_found("unknown file_id", file_id=file_id)
    index_file = storage.index_path(file_id)
    original_file = storage.original_path(file_id)
    if not index_file.exists() or not original_file.exists():
        return _not_found("no archived MIDI with this file_id", file_id=file_id)

    # Every export genuinely re-reads the archived original track file from
    # disk; the byte count of that read is reported back to the caller.
    raw = original_file.read_bytes()
    original_bytes_read = len(raw)
    try:
        declared_track_end, actual_file_size = read_track_span(raw)
    except MIDIError:
        # Header too short/damaged to locate the MTrk length field: let
        # parse_midi below produce the precise byte-position error instead.
        declared_track_end = actual_file_size = len(raw)

    # Re-decode the bytes actually read (also re-validates the archive).
    try:
        doc = parse_midi(raw)
    except MIDIError as exc:
        # For a tail-truncated archive, add where the original file's bytes
        # actually stop so the operator sees the shortfall in file terms.
        if declared_track_end > actual_file_size:
            exc.extra.setdefault("declared_track_end", declared_track_end)
            exc.extra.setdefault("file_size", actual_file_size)
            exc.extra.setdefault("truncation_offset", actual_file_size)
            exc.extra.setdefault("truncation_position", actual_file_size + 1)
            exc.extra.setdefault("missing_bytes", declared_track_end - actual_file_size)
        raise
    slice_result = build_slice(doc, req.start_tick, req.end_tick)

    # Size comes from a counting pass over the same encoder that streams the
    # bytes; nothing proportional to the clip is materialised. The disk write
    # below streams event-sized chunks, so the peak retained encoded bytes is
    # one chunk regardless of clip length.
    export_bytes = slice_result.encoded_bytes

    export_id = storage.new_id()
    with metering.export_scope() as scope:
        try:
            export_file, written = storage.save_export(export_id, slice_result.iter_bytes())
            if written != export_bytes:  # pragma: no cover - deterministic encoder
                raise RuntimeError(
                    f"export encoder wrote {written} bytes, counted {export_bytes}"
                )
        except Exception as exc:  # noqa: BLE001 - disk failure becomes a JSON 500
            raise ExportFailed("export could not be written to disk") from exc
        encoding_stats = scope.as_dict()

    index_bytes = index_file.stat().st_size
    download_name = (
        f"{Path(req.filename).name if req.filename else f'export_{file_id}'}"
        f"_{req.start_tick}-{req.end_tick}.mid"
    )

    report: dict[str, Any] = {
        "export_id": export_id,
        "file_id": file_id,
        "filename": download_name,
        "start_tick": req.start_tick,
        "end_tick": req.end_tick,
        "tick_length": req.end_tick - req.start_tick,
        "half_open_interval": "[start, end)",
        "ppqn": doc.ppqn,
        "baseline_tempo_us_per_quarter": slice_result.baseline_tempo_us,
        "baseline_bpm": round(60_000_000 / slice_result.baseline_tempo_us, 6),
        "tempo_changes_inside": [
            {"tick": t.tick - req.start_tick, "us_per_quarter": t.us_per_quarter}
            for t in slice_result.tempo_events
        ],
        "exported_note_count": len(slice_result.exported_notes),
        "crossing_start_pitches": slice_result.crossing_pitches,
        "released_at_end_pitches": slice_result.released_at_end_pitches,
        "export_bytes": export_bytes,
        "index_bytes": index_bytes,
        "original_bytes_read": original_bytes_read,
        "original_file_size": actual_file_size,
        # Original-file byte accounting: the MTrk length field declares where
        # the track data should end; a truncated archive reports both the
        # declared end and the first byte actually missing (at EOF).
        "original_declared_track_end": declared_track_end,
        "original_truncated_by": max(0, declared_track_end - actual_file_size),
        "original_truncation_offset": (
            actual_file_size if declared_track_end > actual_file_size else None
        ),
        "export_path": str(export_file),
        "download_url": f"/api/exports/{export_id}/file",
        # Retention accounting (see app/metering.py): the encoded clip is
        # streamed in event-sized chunks, so these stay bounded as clips grow.
        "encoding": encoding_stats,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    if _wants_file_bytes(request):
        # The direct-return mode semantically creates the file (201), but HTTP
        # requires 201 to come with a Location header, and rfc9110 reserves
        # 201 for responses whose body describes the created resource. A raw
        # MIDI body is the file itself, so it is returned as a 200 exactly
        # like GET /api/exports/{id}/file (byte-identical, same media type).
        headers = {
            "Content-Disposition": f'attachment; filename="{download_name}"',
            "X-Export-Id": export_id,
            "X-Export-Created": "201",
            "X-File-Id": file_id,
            "X-Export-Bytes": str(export_bytes),
            "X-Index-Bytes": str(index_bytes),
            "X-Original-Bytes-Read": str(original_bytes_read),
            "X-Original-Truncated-By": str(report["original_truncated_by"]),
            "X-Peak-Retained-Bytes": str(encoding_stats["peak_retained_encoded_bytes"]),
            "Location": f"/api/exports/{export_id}/file",
            "X-Start-Tick": str(req.start_tick),
            "X-End-Tick": str(req.end_tick),
        }
        return StreamingResponse(
            _stream_export_file(export_file, export_id),
            status_code=200,
            media_type="audio/midi",
            headers=headers,
        )

    return JSONResponse(status_code=201, content=report)


@app.get("/api/exports", tags=["export"])
def list_exports() -> dict[str, Any]:
    items = []
    for p in sorted(storage.EXPORT_DIR.glob("*.mid")):
        items.append({
            "export_id": p.stem,
            "filename": p.name,
            "size_bytes": p.stat().st_size,
            "download_url": f"/api/exports/{p.stem}/file",
            "modified_at": datetime.fromtimestamp(
                p.stat().st_mtime, tz=timezone.utc
            ).isoformat(),
        })
    return {"count": len(items), "items": items}


@app.get("/api/exports/{export_id}/file", tags=["export"])
def download_export(export_id: str) -> Response:
    if not _valid_id(export_id):
        return _not_found("unknown export_id", export_id=export_id)
    path = storage.export_path(export_id)
    if not path.exists():
        return _not_found("no exported MIDI with this export_id", export_id=export_id)
    return FileResponse(
        path,
        media_type="audio/midi",
        filename=f"export_{export_id}.mid",
        headers={"X-Export-Id": export_id},
    )
