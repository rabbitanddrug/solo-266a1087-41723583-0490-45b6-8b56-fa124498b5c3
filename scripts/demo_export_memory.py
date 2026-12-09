#!/usr/bin/env python3
"""Local Python-API demo for the streamed export path.

Runs the FastAPI app in-process (no network, no Docker) and records, for a
short clip and a long clip built from many more notes:

* the peak number of *encoded* clip bytes retained while encoding the clip
  to disk, and while sending it back to the caller;
* direct-return file bytes vs ``GET /api/exports/{id}/file`` (must be
  byte-identical), the declared ``MTrk`` length vs the real track length,
  and the readback tempo / note / end-tick values;
* a tail-truncated original (cut after it was archived): the export is
  rejected and the error names the original-file byte position where the
  data stops;
* an injected mid-write disk failure: no success receipt, no new entry in
  the exports list or on disk, existing exports still download, and the
  same export succeeds once the fault is removed.

Afterwards it prints a summary and writes ``data/verify/export_memory_demo.json``.

Usage:
    python3 scripts/demo_export_memory.py
    python3 scripts/demo_export_memory.py --long-repeats 20000
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SAMPLE = ROOT / "samples" / "cross_boundary.mid"
OUT_DIR = ROOT / "data" / "verify"

# Isolated data dir: the demo must not touch the service's real archive.
_TMP_DATA = tempfile.mkdtemp(prefix="midi-demo-data-")
os.environ["MIDI_DATA_DIR"] = _TMP_DATA
os.environ.pop("MIDI_EXPORT_FAULT_AFTER_BYTES", None)

from fastapi.testclient import TestClient  # noqa: E402

from app import metering, storage  # noqa: E402
from app.main import app  # noqa: E402
from app.midi_codec import (  # noqa: E402
    EVENT_NOTE_OFF,
    EVENT_NOTE_ON,
    EVENT_TEMPO,
    OutEvent,
    build_slice,
    parse_midi,
    read_track_span,
    write_midi,
)


def build_long_track(ppqn: int, bars: int) -> bytes:
    """A format-0 track with ``bars`` bars, each adding on/off/tempo events.

    Encoded size grows linearly with ``bars``; that is the point — the
    retained-bytes peaks must not.
    """
    events: list[OutEvent] = [OutEvent(0, EVENT_TEMPO, us_per_quarter=500_000)]
    seq = 1
    bar = ppqn * 4
    for i in range(bars):
        tick = i * bar
        # Alternate pitches every 24 bars: same-pitch notes must never
        # overlap, and each pitch needs its own on/off pair.
        pitch = 60 + (i % 24)
        events.append(OutEvent(tick, EVENT_NOTE_ON, pitch=pitch,
                               velocity=80, order_key=seq))
        seq += 1
        events.append(OutEvent(tick + ppqn * 2, EVENT_NOTE_OFF,
                               pitch=pitch, velocity=64, order_key=seq))
        seq += 1
        events.append(OutEvent(tick + bar - 1, EVENT_TEMPO,
                               us_per_quarter=500_000 + (i % 5) * 10_000,
                               order_key=seq))
        seq += 1
    return write_midi(events, ppqn)


def upload(client: TestClient, data: bytes, name: str) -> str:
    resp = client.post(
        "/api/midi", content=data,
        headers={"Content-Type": "audio/midi"},
        params={"filename": name},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["file_id"]


def export_json(client: TestClient, file_id: str, start: int, end: int) -> dict:
    resp = client.post(
        f"/api/midi/{file_id}/exports",
        json={"start_tick": start, "end_tick": end},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def export_direct(client: TestClient, file_id: str, start: int, end: int) -> tuple:
    """Direct-return mode; returns (headers, body). 200, as GET serves it."""
    resp = client.post(
        f"/api/midi/{file_id}/exports?response=file",
        json={"start_tick": start, "end_tick": end},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-export-created"] == "201"
    return resp.headers, resp.content


def measure_clip(client: TestClient, file_id: str, start: int, end: int) -> dict:
    """JSON receipt + encode-side peaks; direct-mode send-side peaks."""
    before = storage.export_ids()

    report = export_json(client, file_id, start, end)
    encoding = report["encoding"]

    metering.reset_send_stats()
    headers, direct = export_direct(client, file_id, start, end)
    send = metering.send_stats()
    download = client.get(f"/api/exports/{headers['x-export-id']}/file")

    return {
        "start_tick": start,
        "end_tick": end,
        "export_bytes": report["export_bytes"],
        "encode_peak_retained_bytes": encoding["peak_retained_encoded_bytes"],
        "encode_peak_chunk_bytes": encoding["peak_write_chunk_bytes"],
        "whole_clip_materializations": encoding["whole_clip_materializations"],
        "send_peak_chunk_bytes": send["peak_send_chunk_bytes"],
        "send_chunks": send["chunks_sent"],
        "direct_bytes": len(direct),
        "direct_equals_download": direct == download.content,
        "new_export_committed": len(storage.export_ids() - before) == 2,
    }


def measure_pure_stream(original: bytes, start: int, end: int) -> dict:
    """Encode -> temp file with no HTTP layer; report retained-byte peaks."""
    doc = parse_midi(original)
    slice_result = build_slice(doc, start, end)
    with metering.export_scope() as scope:
        counted = slice_result.encoded_bytes
        with tempfile.NamedTemporaryFile(suffix=".mid", delete=False) as fh:
            path = Path(fh.name)
        try:
            written = storage._write_atomic(path, slice_result.iter_bytes())
            stats = scope.as_dict()
        finally:
            path.unlink(missing_ok=True)
    return {
        "clip_bytes": written,
        "counted_bytes": counted,
        "peak_retained_encoded_bytes": stats["peak_retained_encoded_bytes"],
        "peak_write_chunk_bytes": stats["peak_write_chunk_bytes"],
        "whole_clip_materializations": stats["whole_clip_materializations"],
    }


def check_identity_and_readback(client: TestClient, file_id: str) -> dict:
    idx = client.get(f"/api/midi/{file_id}").json()
    payload = {"start_tick": 0, "end_tick": idx["end_tick"]}
    report = export_json(client, file_id, 0, idx["end_tick"])
    downloaded = client.get(report["download_url"]).content
    _headers, direct = export_direct(client, file_id, 0, idx["end_tick"])
    declared, actual = read_track_span(direct)
    back = parse_midi(direct)
    return {
        "export_bytes": len(direct),
        "direct_equals_download": direct == downloaded,
        "declared_track_end": declared,
        "actual_file_size": actual,
        "declared_length_matches": declared == actual,
        "mtrk_declared_body": int.from_bytes(direct[18:22], "big"),
        "mtrk_actual_body": len(direct) - 22,
        "readback_end_tick": back.end_tick,
        "expected_end_tick": payload["end_tick"] - payload["start_tick"],
        "readback_tempos": [[e.tick, e.us_per_quarter] for e in back.tempos],
        "readback_notes": [
            [n.pitch, n.on_tick, n.off_tick, n.on_velocity] for n in back.notes
        ],
    }


def demo_tail_truncation(client: TestClient, original: bytes) -> dict:
    """Seed an archive entry whose original was cut at the tail, then export."""
    truncated = original[:-12]  # last 12 bytes missing (mid tail event)
    file_id = "0123456789abcde0"
    storage.save_original(file_id, truncated)
    storage.write_index(file_id, {
        "file_id": file_id,
        "original_filename": "cross_boundary_cut.mid",
        "size_bytes": len(original),
        "note": "demo: archived original truncated at the tail",
    })
    resp = client.post(
        f"/api/midi/{file_id}/exports", json={"start_tick": 0, "end_tick": 3000}
    )
    body = resp.json()
    return {
        "status": resp.status_code,
        "error": body.get("error"),
        "field": body.get("field"),
        "byte_offset": body.get("byte_offset"),
        "byte_position": body.get("byte_position"),
        "declared_track_end": body.get("declared_track_end"),
        "file_size": body.get("file_size"),
        "truncation_offset": body.get("truncation_offset"),
        "truncation_position": body.get("truncation_position"),
        "missing_bytes": body.get("missing_bytes"),
        "no_receipt": "export_id" not in body,
        "original_size_on_disk": len(truncated),
    }


def demo_write_failure_then_retry(client: TestClient, file_id: str) -> dict:
    before = storage.export_ids()
    listing_before = client.get("/api/exports").json()["count"]
    os.environ["MIDI_EXPORT_FAULT_AFTER_BYTES"] = "20"
    try:
        failed = client.post(
            f"/api/midi/{file_id}/exports",
            json={"start_tick": 1200, "end_tick": 2400},
        )
    finally:
        os.environ.pop("MIDI_EXPORT_FAULT_AFTER_BYTES", None)
    body = failed.json()
    ids_after_failure = storage.export_ids()
    listing_after_failure = client.get("/api/exports").json()["count"]

    # Existing exports still download.
    oldest = sorted(before)[0]
    existing = client.get(f"/api/exports/{oldest}/file")

    # Fault removed: the same export must now succeed.
    retry = client.post(
        f"/api/midi/{file_id}/exports",
        json={"start_tick": 1200, "end_tick": 2400},
    )
    retry_body = retry.json()
    retry_file = client.get(retry_body["download_url"]).content
    return {
        "fault_after_bytes": 20,
        "failed_status": failed.status_code,
        "failed_error": body.get("error"),
        "failed_has_export_id": "export_id" in body,
        "failed_committed_flag": body.get("export_committed"),
        "new_exports_after_failure": len(ids_after_failure - before),
        "listing_count_before": listing_before,
        "listing_count_after_failure": listing_after_failure,
        "leftover_temp_files": [p.name for p in storage.temp_export_files()],
        "existing_export_status": existing.status_code,
        "existing_export_bytes": len(existing.content),
        "retry_status": retry.status_code,
        "retry_export_bytes": retry_body.get("export_bytes"),
        "retry_file_matches_expected": retry_file[:4] == b"MThd"
        and parse_midi(retry_file).end_tick == retry_body["tick_length"],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--long-repeats", type=int, default=4000,
                        help="bars in the long demo track (default 4000)")
    parser.add_argument("--out", default=str(OUT_DIR / "export_memory_demo.json"))
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    original = SAMPLE.read_bytes()
    long_bytes = build_long_track(480, args.long_repeats)
    client = TestClient(app)

    short_id = upload(client, original, "cross_boundary.mid")
    long_id = upload(client, long_bytes, "long_demo.mid")
    long_end = parse_midi(long_bytes).end_tick

    short = measure_clip(client, short_id, 1200, 2400)
    long_clip = measure_clip(client, long_id, 0, long_end)
    stream_short = measure_pure_stream(original, 1200, 2400)
    stream_long = measure_pure_stream(long_bytes, 0, long_end)

    identity = check_identity_and_readback(client, short_id)
    truncated = demo_tail_truncation(client, original)
    retry = demo_write_failure_then_retry(client, short_id)

    size_ratio = long_clip["export_bytes"] / max(1, short["export_bytes"])
    record = {
        "service": "midi-rehearsal-cutter",
        "mode": "in-process FastAPI TestClient, isolated MIDI_DATA_DIR",
        "short_clip": short,
        "long_clip": long_clip,
        "stream_short": stream_short,
        "stream_long": stream_long,
        "byte_identity_and_readback": identity,
        "tail_truncation": truncated,
        "write_failure_then_retry": retry,
        "clip_size_ratio_long_over_short": size_ratio,
    }
    Path(args.out).write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    ok = True

    def show(label: str, value: object) -> None:
        print(f"  {label:<44} {value}")

    def require(condition: bool, label: str) -> None:
        nonlocal ok
        ok &= condition
        if not condition:
            print(f"  !! FAILED: {label}")

    print("== clip sizes")
    show("short clip bytes", short["export_bytes"])
    show("long clip bytes", long_clip["export_bytes"])
    show("long / short size ratio", f"{size_ratio:.1f}x")

    print("== peak encoded bytes retained")
    show("short, encode -> disk", short["encode_peak_retained_bytes"])
    show("long,  encode -> disk", long_clip["encode_peak_retained_bytes"])
    show("short, direct send", short["send_peak_chunk_bytes"])
    show("long,  direct send", long_clip["send_peak_chunk_bytes"])
    show("whole-clip materializations (short / long)",
         f"{short['whole_clip_materializations']} / "
         f"{long_clip['whole_clip_materializations']}")
    show("pure stream short (encode+write)",
         stream_short["peak_retained_encoded_bytes"])
    show("pure stream long (encode+write)",
         stream_long["peak_retained_encoded_bytes"])

    print("== byte identity and readback")
    show("direct bytes == downloaded bytes", identity["direct_equals_download"])
    show("MTrk declared end == file size", identity["declared_length_matches"])
    show("declared / actual track body", f"{identity['mtrk_declared_body']} / "
         f"{identity['mtrk_actual_body']}")
    show("readback end tick (expected)", f"{identity['readback_end_tick']} "
         f"({identity['expected_end_tick']})")
    show("readback tempos", identity["readback_tempos"])
    print("  readback notes:", identity["readback_notes"])

    print("== tail-truncated original")
    for key in ("status", "field", "byte_offset", "byte_position",
                "truncation_offset", "truncation_position",
                "declared_track_end", "file_size", "missing_bytes",
                "no_receipt"):
        show(key, truncated[key])

    print("== injected write failure, then retry")
    for key, value in retry.items():
        show(key, value)

    print("== retention summary")
    short_peak = max(short["encode_peak_retained_bytes"],
                     short["send_peak_chunk_bytes"],
                     stream_short["peak_retained_encoded_bytes"])
    long_peak = max(long_clip["encode_peak_retained_bytes"],
                    long_clip["send_peak_chunk_bytes"],
                    stream_long["peak_retained_encoded_bytes"])
    show("max peak, short clip", short_peak)
    show("max peak, long clip", long_peak)
    show("clip grew by", f"{size_ratio:.1f}x")

    require(identity["direct_equals_download"], "direct bytes equal download")
    require(identity["declared_length_matches"], "MTrk length matches")
    require(identity["readback_end_tick"] == identity["expected_end_tick"],
            "readback end tick")
    require(short["direct_equals_download"] and long_clip["direct_equals_download"],
            "per-clip direct bytes equal download")
    require(short["new_export_committed"] and long_clip["new_export_committed"],
            "each mode committed exactly one export")
    require(truncated["status"] == 400 and truncated["no_receipt"],
            "truncated original rejected without receipt")
    require(truncated["truncation_offset"] == truncated["original_size_on_disk"],
            "truncation offset names first missing original byte")
    require(retry["failed_status"] == 500 and not retry["failed_has_export_id"],
            "write failure returns 500 with no receipt")
    require(retry["new_exports_after_failure"] == 0,
            "write failure adds no export")
    require(retry["listing_count_after_failure"] == retry["listing_count_before"],
            "write failure leaves exports list unchanged")
    require(retry["existing_export_status"] == 200, "existing export still downloads")
    require(retry["retry_status"] == 201 and retry["retry_file_matches_expected"],
            "retry succeeds after fault removal")
    require(size_ratio >= 100, "long clip is at least 100x the short clip")
    # Send peaks are capped by the fixed download chunk; encode peaks by one
    # event-sized chunk. Neither may scale with the encoded clip.
    from app.main import DOWNLOAD_CHUNK
    require(long_peak <= max(short_peak, DOWNLOAD_CHUNK),
            "retained-byte peak does not grow with clip")
    require(long_clip["encode_peak_retained_bytes"] ==
            short["encode_peak_retained_bytes"],
            "encode peak identical for short and long clips")
    require(long_clip["whole_clip_materializations"] == 0
            and short["whole_clip_materializations"] == 0,
            "no whole-clip materialization")
    require(long_clip["direct_equals_download"],
            "long clip direct bytes equal download")

    shutil.rmtree(_TMP_DATA, ignore_errors=True)
    print(f"\nrecord written to {args.out}")
    print("DEMO OK" if ok else "DEMO FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
