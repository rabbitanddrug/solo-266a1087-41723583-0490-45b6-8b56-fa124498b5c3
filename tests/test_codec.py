"""Dependency-free unit tests for app.midi_codec.

Run from the repository root:
    .venv/bin/python -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.midi_codec import (  # noqa: E402
    MIDIError,
    OutEvent,
    build_slice,
    encode_vlq,
    encoded_midi_size,
    parse_midi,
    read_track_span,
    write_midi,
    write_midi_iter,
)

SAMPLES = ROOT / "samples"

HEADER = (
    b"MThd" + (6).to_bytes(4, "big") + (0).to_bytes(2, "big")
    + (1).to_bytes(2, "big") + (480).to_bytes(2, "big")
)


def midi_file(body: bytes, *, track_len: int | None = None) -> bytes:
    length = len(body) if track_len is None else track_len
    return HEADER + b"MTrk" + length.to_bytes(4, "big") + body


class VLQTests(unittest.TestCase):
    def test_encode_known_values(self) -> None:
        self.assertEqual(encode_vlq(0), b"\x00")
        self.assertEqual(encode_vlq(127), b"\x7f")
        self.assertEqual(encode_vlq(128), b"\x81\x00")
        self.assertEqual(encode_vlq(16383), b"\xff\x7f")
        self.assertEqual(encode_vlq(16384), b"\x81\x80\x00")
        self.assertEqual(encode_vlq(0x0FFFFFFF), b"\xff\xff\xff\x7f")

    def test_roundtrip_through_parser(self) -> None:
        # A file whose deltas exercise multi-byte VLQs (128 and 16384).
        body = b""
        body += encode_vlq(0) + b"\xff\x51\x03\x07\xa1\x20"   # tempo @0
        body += encode_vlq(128) + b"\x90\x3c\x40"             # note on @128
        body += encode_vlq(16384) + b"\x80\x3c\x40"            # note off @16512
        body += encode_vlq(0) + b"\xff\x2f\x00"
        doc = parse_midi(midi_file(body))
        self.assertEqual(doc.end_tick, 16512)
        self.assertEqual(doc.notes[0].on_tick, 128)
        self.assertEqual(doc.notes[0].off_tick, 16512)


class RunningStatusTests(unittest.TestCase):
    def test_hand_crafted_running_status(self) -> None:
        # Not produced by our writer: explicit status once, then omitted.
        body = b""
        body += b"\x00\xff\x51\x03\x07\xa1\x20"   # tempo @0
        body += b"\x00\x90\x3c\x40"               # note on p60 v64 explicit
        body += encode_vlq(480) + b"\x40\x40"     # running 0x90: on p64 @480
        body += encode_vlq(480) + b"\x80\x3c\x40"  # explicit off p60 @960
        body += b"\x00\x40\x40"                   # running 0x80: off p64 @960
        body += b"\x00\xff\x2f\x00"
        doc = parse_midi(midi_file(body))
        self.assertEqual(doc.channel, 0)
        notes = {(n.pitch, n.on_tick, n.off_tick): n for n in doc.notes}
        self.assertIn((60, 0, 960), notes)
        self.assertIn((64, 480, 960), notes)
        ons = [e for e in doc.events if e.kind == "note_on"]
        self.assertEqual(len(ons), 2)

    def test_writer_running_status_roundtrip(self) -> None:
        events = [
            OutEvent(0, "tempo", us_per_quarter=500_000, order_key=0),
            OutEvent(0, "note_on", pitch=60, velocity=80, order_key=1),
            OutEvent(0, "note_on", pitch=64, velocity=70, order_key=2),
            OutEvent(480, "note_off", pitch=60, velocity=64, order_key=3),
            OutEvent(480, "note_off", pitch=64, velocity=64, order_key=4),
        ]
        data = write_midi(events, 480, use_running_status=True)
        # First on is explicit (90 3C 50); the second same-tick on carries
        # delta 00 and then running-status data bytes (40 46) with no status.
        self.assertIn(b"\x90\x3c\x50\x00\x40\x46", data)
        doc = parse_midi(data)
        self.assertEqual({n.pitch for n in doc.notes}, {60, 64})
        for n in doc.notes:
            self.assertEqual(n.on_tick, 0)
            self.assertEqual(n.off_tick, 480)


class ErrorPositionTests(unittest.TestCase):
    def test_bad_header_magic(self) -> None:
        with self.assertRaises(MIDIError) as cm:
            parse_midi(b"XXXX" + b"\x00" * 32)
        self.assertEqual(cm.exception.byte_offset, 0)
        self.assertEqual(cm.exception.byte_position, 1)
        self.assertEqual(cm.exception.extra["field"], "header_magic")

    def test_bad_track_magic_offset(self) -> None:
        data = (
            HEADER + b"MXXX" + (4).to_bytes(4, "big") + b"\x00\xff\x2f\x00"
        )
        with self.assertRaises(MIDIError) as cm:
            parse_midi(data)
        self.assertEqual(cm.exception.byte_offset, len(HEADER))  # 14
        self.assertEqual(cm.exception.extra["field"], "track_magic")

    def test_track_length_out_of_bounds(self) -> None:
        data = SAMPLES / "bad_track_length.mid"
        with self.assertRaises(MIDIError) as cm:
            parse_midi(data.read_bytes())
        # MThd is 14 bytes; MTrk magic at 14; length field at 18.
        self.assertEqual(cm.exception.byte_offset, 18)
        self.assertEqual(cm.exception.byte_position, 19)
        self.assertEqual(cm.exception.extra["field"], "track_length")
        self.assertGreater(cm.exception.extra["declared_track_end"], len(data.read_bytes()))

    def test_truncated_note_event_position(self) -> None:
        data = (SAMPLES / "truncated_event.mid").read_bytes()
        with self.assertRaises(MIDIError) as cm:
            parse_midi(data)
        # Track data starts at 22; bytes: 00 (delta), 90 (status), 3c (pitch);
        # the missing velocity byte would be at offset 25 == EOF.
        self.assertEqual(cm.exception.byte_offset, 25)
        self.assertEqual(cm.exception.extra["field"], "event_data")

    def test_truncated_vlq_position(self) -> None:
        data = (SAMPLES / "truncated_vlq.mid").read_bytes()
        with self.assertRaises(MIDIError) as cm:
            parse_midi(data)
        self.assertEqual(cm.exception.byte_offset, 22)
        self.assertEqual(cm.exception.extra["field"], "vlq")

    def test_overlapping_same_pitch_rejected_with_position(self) -> None:
        body = (
            b"\x00\x90\x3c\x40"   # on p60 @0
            + b"\x00\x90\x3c\x40"  # on p60 again @0 (overlap)
            + b"\x00\xff\x2f\x00"
        )
        with self.assertRaises(MIDIError) as cm:
            parse_midi(midi_file(body))
        self.assertEqual(cm.exception.extra["field"], "overlapping_note")
        # Header 14 + MTrk magic 4 + length field 4 => track data @22.
        # Body: [00][90 3c 40] [00][90 ...]; second status at relative 5 -> 27
        self.assertEqual(cm.exception.byte_offset, 27)

    def test_multiple_channels_rejected(self) -> None:
        body = (
            b"\x00\x90\x3c\x40"   # channel 0 on
            + b"\x00\x91\x3e\x40"  # channel 1 on -> single channel violation
            + b"\x00\x80\x3c\x40"
            + b"\x00\x81\x3e\x40"
            + b"\x00\xff\x2f\x00"
        )
        with self.assertRaises(MIDIError) as cm:
            parse_midi(midi_file(body))
        self.assertEqual(cm.exception.extra["field"], "channel")

    def test_unsupported_control_change_rejected(self) -> None:
        body = b"\x00\xb0\x07\x64\x00\xff\x2f\x00"
        with self.assertRaises(MIDIError) as cm:
            parse_midi(midi_file(body))
        self.assertEqual(cm.exception.extra["field"], "unsupported_event")
        # Track data starts at 22; body begins with delta 00 at 22, status at 23.
        self.assertEqual(cm.exception.byte_offset, 23)

    def test_missing_eot_rejected(self) -> None:
        body = b"\x00\x90\x3c\x40\x00\x80\x3c\x40"  # complete note, no EOT
        with self.assertRaises(MIDIError) as cm:
            parse_midi(midi_file(body))
        self.assertEqual(cm.exception.extra["field"], "missing_end_of_track")


class WriterStreamTests(unittest.TestCase):
    def test_stream_chunks_are_small_and_concatenate_to_bytes(self) -> None:
        events = [
            OutEvent(0, "tempo", us_per_quarter=500_000, order_key=0),
            OutEvent(0, "note_on", pitch=60, velocity=80, order_key=1),
            OutEvent(480, "note_off", pitch=60, velocity=64, order_key=2),
        ]
        chunks = list(write_midi_iter(events, 480))
        data = b"".join(chunks)
        self.assertEqual(data, write_midi(events, 480))
        # Header (14 B), track header (8 B), then one chunk per input event
        # plus EOT; no chunk carries more than a single small event.
        self.assertEqual(len(chunks), 2 + 4)
        self.assertEqual(len(chunks[0]), 14)
        self.assertEqual(len(chunks[1]), 8)
        self.assertLessEqual(max(len(c) for c in chunks[2:]), 8)

    def test_declared_track_length_matches_emitted_bytes(self) -> None:
        events = [OutEvent(tick=0, kind="note_on", pitch=60, velocity=80, order_key=0),
                  OutEvent(tick=4096, kind="note_off", pitch=60, velocity=64, order_key=1)]
        data = write_midi(events, 480)
        declared, actual = read_track_span(data)
        self.assertEqual(declared, actual)
        # MTrk length field counted by the separate sizing pass.
        self.assertEqual(encoded_midi_size(events, 480), len(data))
        declared_len = int.from_bytes(data[18:22], "big")
        self.assertEqual(declared_len, len(data) - 22)

    def test_invalid_event_raises_during_sizing_before_any_bytes(self) -> None:
        bad = [OutEvent(0, "pitch_bend", pitch=60, velocity=1, order_key=0)]
        with self.assertRaises(ValueError):
            encoded_midi_size(bad, 480)


class SliceSemanticsTests(unittest.TestCase):
    def test_cross_boundary_fixture_plan(self) -> None:
        plan_path = SAMPLES / "cross_boundary.plan.json"
        if not plan_path.exists():
            self.skipTest("samples not generated; run scripts/make_samples.py")
        import json
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        doc = parse_midi((SAMPLES / "cross_boundary.mid").read_bytes())
        r = build_slice(doc, plan["start_tick"], plan["end_tick"])

        self.assertEqual(r.baseline_tempo_us, 600_000)
        self.assertEqual(
            [(t.tick - plan["start_tick"], t.us_per_quarter) for t in r.tempo_events],
            [(600, 500_000)],
        )
        got = sorted(
            (n.pitch, n.on_tick, n.off_tick, n.on_velocity) for n in r.exported_notes
        )
        expected = sorted(
            (n["pitch"], n["on_tick"], n["off_tick"], n["on_velocity"])
            for n in plan["expected_notes_relative"]
        )
        self.assertEqual(got, expected)
        self.assertEqual(r.crossing_pitches, [64])
        self.assertEqual(r.released_at_end_pitches, [67, 69])

        # The exported bytes must parse cleanly and satisfy the same intervals.
        back = parse_midi(r.data)
        self.assertEqual(back.ppqn, 480)
        self.assertEqual(back.end_tick, 1200)
        self.assertEqual(len(r.data), r.encoded_bytes)
        self.assertEqual(b"".join(r.iter_bytes()), r.data)
        back_intervals = sorted(
            (n.pitch, n.on_tick, n.off_tick) for n in back.notes
        )
        self.assertEqual(
            back_intervals,
            sorted((n["pitch"], n["on_tick"], n["off_tick"])
                   for n in plan["expected_notes_relative"]),
        )

    def test_range_validation(self) -> None:
        doc = parse_midi((SAMPLES / "cross_boundary.mid").read_bytes())
        with self.assertRaises(MIDIError):
            build_slice(doc, 100, 100)
        with self.assertRaises(MIDIError):
            build_slice(doc, 200, 100)
        with self.assertRaises(MIDIError):
            build_slice(doc, 0, 3001)
        with self.assertRaises(MIDIError):
            build_slice(doc, -1, 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
