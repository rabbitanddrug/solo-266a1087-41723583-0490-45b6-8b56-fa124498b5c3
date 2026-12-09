#!/usr/bin/env python3
"""Generate the bundled MIDI fixtures for the rehearsal cutter.

Produces in ``samples/``:

* ``cross_boundary.mid`` — format 0 / PPQN=480 / channel 0 piece with a
  designed cut [1200, 2400): a note ending exactly at the start, a same-pitch
  legato re-trigger at the start, notes crossing the start and the end, and
  tempo changes at 0 / 960 / 1800 / 2400. The encoder uses running status
  for consecutive same-status note messages.
* ``cross_boundary.plan.json`` — the exact expected export for the cut,
  used by scripts/verify_e2e.py and documented in README.md.
* ``bad_magic.mid`` — MThd magic corrupted (error at byte offset 0).
* ``bad_track_magic.mid`` — correct header, wrong MTrk magic (offset 8).
* ``bad_track_length.mid`` — MTrk length declares far more bytes than exist
  (length field at offset 12).
* ``truncated_event.mid`` — note-on cut after its pitch byte (missing
  velocity data byte).
* ``truncated_vlq.mid`` — delta-time VLQ cut mid-continuation.

Run:  .venv/bin/python scripts/make_samples.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.midi_codec import (  # noqa: E402
    MTRK_MAGIC,
    MTHD_MAGIC,
    OutEvent,
    parse_midi,
    write_midi,
)

SAMPLES = ROOT / "samples"
SAMPLES.mkdir(parents=True, exist_ok=True)

PPQN = 480
CUT_START = 1200
CUT_END = 2400

# ---------------------------------------------------------------------------
# Cross-boundary piece
# ---------------------------------------------------------------------------
#
# Note intervals [on, off) in ticks (480 ticks = one quarter):
#   A p60 [0,    1200) v80 -> off exactly at cut start S (boundary event)
#   I p67 [0,     480) v64 -> opening chord with A (running status trigger)
#   B p64 [600,  1800) v70 -> crosses S=1200, released inside the clip
#   D p60 [1200, 1920) v90 -> same pitch as A, legato re-trigger at S
#   C p67 [1200, 2400) v75 -> starts at S, ends exactly at E=2400
#   E p72 [1500, 2100) v60 -> fully inside
#   F p62 [1800, 2280) v65 -> fully inside
#   G p69 [2100, 2700) v80 -> crosses E
#   H p65 [2400, 3000) v55 -> starts exactly at E (must be excluded)
#
# Tempos (us per quarter):
#   t=0    500000 (120 BPM)
#   t=960  600000 (100 BPM)  -> effective at S=1200 (restored at export 0)
#   t=1800 500000 (120 BPM)  -> inside the export at relative tick 600
#   t=2400 750000 ( 80 BPM)  -> exactly at E (excluded)

events: list[OutEvent] = []
_seq = 0


def add(tick: int, kind: str, **kw) -> None:
    global _seq
    events.append(OutEvent(tick=tick, kind=kind, order_key=_seq, **kw))
    _seq += 1


add(0, "tempo", us_per_quarter=500_000)
add(0, "note_on", channel=0, pitch=60, velocity=80)   # A on
add(0, "note_on", channel=0, pitch=67, velocity=64)   # I on (running status)
add(480, "note_off", channel=0, pitch=67, velocity=64)  # I off
add(600, "note_on", channel=0, pitch=64, velocity=70)   # B on (crosses S)
add(960, "tempo", us_per_quarter=600_000)              # 100 BPM at S
add(1200, "note_off", channel=0, pitch=60, velocity=64)  # A off == S
add(1200, "note_on", channel=0, pitch=60, velocity=90)      # D on (legato)
add(1200, "note_on", channel=0, pitch=67, velocity=75)     # C on @S (running)
add(1500, "note_on", channel=0, pitch=72, velocity=60)     # E on
add(1800, "tempo", us_per_quarter=500_000)                  # 120 BPM inside
add(1800, "note_off", channel=0, pitch=64, velocity=64)   # B off
add(1800, "note_on", channel=0, pitch=62, velocity=65)       # F on
add(1920, "note_off", channel=0, pitch=60, velocity=64)     # D off
add(2100, "note_off", channel=0, pitch=72, velocity=64)   # E off
add(2100, "note_on", channel=0, pitch=69, velocity=80)      # G on (crosses E)
add(2280, "note_off", channel=0, pitch=62, velocity=64)     # F off
add(2400, "tempo", us_per_quarter=750_000)                  # 80 BPM at E
add(2400, "note_off", channel=0, pitch=67, velocity=64)    # C off == E
add(2400, "note_on", channel=0, pitch=65, velocity=55)      # H on == E (excluded)
add(2700, "note_off", channel=0, pitch=69, velocity=64)    # G off
add(3000, "note_off", channel=0, pitch=65, velocity=64)    # H off

cross_bytes = write_midi(events, PPQN, use_running_status=True)
(SAMPLES / "cross_boundary.mid").write_bytes(cross_bytes)

# The exact readback expectation for POST export [1200, 2400).
plan = {
    "source_file": "cross_boundary.mid",
    "ppqn": PPQN,
    "start_tick": CUT_START,
    "end_tick": CUT_END,
    "interval": "[start, end)",
    "expected_tempos_relative": [
        {"tick": 0, "us_per_quarter": 600_000, "bpm": 100.0},
        {"tick": 600, "us_per_quarter": 500_000, "bpm": 120.0},
    ],
    "expected_notes_relative": [
        {"pitch": 64, "on_tick": 0, "off_tick": 600, "on_velocity": 70, "off_velocity": 64, "note": "E4", "role": "crosses start"},
        {"pitch": 60, "on_tick": 0, "off_tick": 720, "on_velocity": 90, "off_velocity": 64, "note": "C4", "role": "legato re-trigger at start"},
        {"pitch": 67, "on_tick": 0, "off_tick": 1200, "on_velocity": 75, "off_velocity": 64, "note": "G4", "role": "starts at start, ends at end -> released at end"},
        {"pitch": 72, "on_tick": 300, "off_tick": 900, "on_velocity": 60, "off_velocity": 64, "note": "C5", "role": "inside"},
        {"pitch": 62, "on_tick": 600, "off_tick": 1080, "on_velocity": 65, "off_velocity": 64, "note": "D4", "role": "inside"},
        {"pitch": 69, "on_tick": 900, "off_tick": 1200, "on_velocity": 80, "off_velocity": 64, "note": "A4", "role": "crosses end -> released at end"},
    ],
    "excluded_notes": [
        {"pitch": 60, "on_tick": 0, "off_tick": 1200, "why": "ends exactly at start (boundary off dropped)"},
        {"pitch": 67, "on_tick": 0, "off_tick": 480, "why": "entirely before start"},
        {"pitch": 65, "on_tick": 2400, "off_tick": 3000, "why": "starts exactly at end (exclusive)"},
    ],
}
(SAMPLES / "cross_boundary.plan.json").write_text(
    json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
)

# Sanity: our own parser must accept the fixture and see running-status bytes.
doc = parse_midi(cross_bytes)
assert doc.ppqn == PPQN and doc.midi_format == 0 and doc.channel == 0
assert doc.end_tick == 3000, doc.end_tick
assert len(doc.notes) == 9, len(doc.notes)
assert any(b < 0x80 for i, b in enumerate(cross_bytes) if i > 14), "expected running-status data bytes"

# ---------------------------------------------------------------------------
# Bad fixtures
# ---------------------------------------------------------------------------

# 1. Bad header magic (corrupt the first four bytes of the valid piece).
bad_magic = bytearray(cross_bytes)
bad_magic[0:4] = b"XXXX"
(SAMPLES / "bad_magic.mid").write_bytes(bytes(bad_magic))

# 2. Correct MThd, wrong track magic.
# Correct MThd header: length 6 -> format=0, ntrks=1, division=PPQN.
header = (
    MTHD_MAGIC
    + (6).to_bytes(4, "big")
    + (0).to_bytes(2, "big")
    + (1).to_bytes(2, "big")
    + PPQN.to_bytes(2, "big")
)
bad_track_magic = header + b"MXXX" + (4).to_bytes(4, "big") + b"\x00\xff\x2f\x00"
(SAMPLES / "bad_track_magic.mid").write_bytes(bad_track_magic)

# 3. Track length out of bounds: declares 4096 bytes, only 4 present.
bad_length = header + MTRK_MAGIC + (0x1000).to_bytes(4, "big") + b"\x00\xff\x2f\x00"
(SAMPLES / "bad_track_length.mid").write_bytes(bad_length)

# 4. Truncated event: delta=0, note-on 0x90, pitch 0x3C, velocity missing.
truncated_event = header + MTRK_MAGIC + (3).to_bytes(4, "big") + b"\x00\x90\x3c"
(SAMPLES / "truncated_event.mid").write_bytes(truncated_event)

# 5. Truncated VLQ: delta-time starts with a continuation byte and runs out.
truncated_vlq = header + MTRK_MAGIC + (1).to_bytes(4, "big") + b"\x81"
(SAMPLES / "truncated_vlq.mid").write_bytes(truncated_vlq)

print(f"wrote fixtures to {SAMPLES}")
for p in sorted(SAMPLES.glob("*")):
    print(f"  {p.name:28s} {p.stat().st_size:6d} bytes")
print("cross_boundary.mid parsed OK:",
      f"{len(doc.events)} events, {len(doc.notes)} notes, {len(doc.tempos)} tempos, "
      f"end_tick={doc.end_tick}")
