"""Self-contained Standard MIDI File (format 0, PPQN) codec.

Implements just what the rehearsal cutter needs:

* reading MThd / MTrk chunks with strict bounds checks;
* variable-length quantities (VLQ);
* channel events with running status (status byte may be omitted);
* only note-on / note-off (note-on velocity 0 == note-off),
  tempo meta (FF 51 03) and end-of-track (FF 2F 00);
* single MIDI channel for all note events;
* no overlapping notes of the same pitch;
* byte-accurate error positions (absolute 0-based ``byte_offset`` and
  1-based ``byte_position``) for bad magic, track-length overruns and
  truncated events.

The writer emits format-0 files and can itself use running status for
consecutive channel messages with the same status byte.

This module has NO third-party dependencies; the service depends only on
FastAPI/Starlette for HTTP.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

try:  # metering is optional: the codec stays usable without the app package
    from . import metering as _metering
except ImportError:  # pragma: no cover - direct module use / scripts
    _metering = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class MIDIError(ValueError):
    """Any structural / semantic MIDI validation failure.

    ``byte_offset`` is the absolute, zero-based offset in the uploaded file
    that best pinpoints the problem (``None`` when no single byte applies).
    ``byte_position`` is the same location expressed as a 1-based byte
    position, which is what operators usually mean by "byte position".
    Extra structured fields may be attached by callers.
    """

    def __init__(
        self,
        message: str,
        *,
        byte_offset: Optional[int] = None,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.byte_offset = byte_offset
        self.byte_position = None if byte_offset is None else byte_offset + 1
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "error": "midi_validation_failed",
            "message": self.message,
            "byte_offset": self.byte_offset,
            "byte_position": self.byte_position,
        }
        d.update(self.extra)
        return d


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

MTHD_MAGIC = b"MThd"
MTRK_MAGIC = b"MTrk"

META_SEQUENCE_NUMBER = 0x00
META_TEXT = 0x01
META_COPYRIGHT = 0x02
META_TRACK_NAME = 0x03
META_INSTRUMENT_NAME = 0x04
META_LYRIC = 0x05
META_MARKER = 0x06
META_CUE_POINT = 0x07
META_TEMPO = 0x51
META_SMPTE_OFFSET = 0x54
META_TIME_SIGNATURE = 0x58
META_KEY_SIGNATURE = 0x59
META_END_OF_TRACK = 0x2F

EVENT_NOTE_OFF = "note_off"
EVENT_NOTE_ON = "note_on"
EVENT_TEMPO = "tempo"
EVENT_EOT = "eot"


@dataclass(frozen=True)
class MIDIEvent:
    """One decoded MIDI event (absolute tick + file location)."""

    index: int
    tick: int
    delta: int
    kind: str
    byte_offset: int          # absolute file offset of status/meta byte
    delta_offset: int         # absolute file offset of the delta-time VLQ
    channel: Optional[int] = None
    pitch: Optional[int] = None
    velocity: Optional[int] = None
    us_per_quarter: Optional[int] = None
    status: Optional[int] = None
    meta_type: Optional[int] = None


@dataclass(frozen=True)
class NoteInterval:
    """A paired note-on / note-off interval in absolute ticks."""

    pitch: int
    channel: int
    on_tick: int
    off_tick: int
    on_velocity: int
    off_velocity: int
    on_offset: int
    off_offset: int
    on_event_index: int
    off_event_index: int

    @property
    def duration_ticks(self) -> int:
        return self.off_tick - self.on_tick


@dataclass
class MIDIDocument:
    data: bytes
    file_size: int
    midi_format: int
    ppqn: int
    channel: Optional[int]
    track_offset: int          # offset of the MTrk magic
    track_length_field_offset: int
    track_length: int
    track_data_offset: int     # first byte of track event stream
    track_data_end: int        # one past last track byte
    end_tick: int              # absolute tick of End of Track
    events: list[MIDIEvent] = field(default_factory=list)
    notes: list[NoteInterval] = field(default_factory=list)
    tempos: list[MIDIEvent] = field(default_factory=list)

    # -- convenient serialisation for the on-disk index --------------------
    def index_dict(self, file_id: str, original_filename: str) -> dict[str, Any]:
        return {
            "file_id": file_id,
            "original_filename": original_filename,
            "media_kind": "midi-format0-ppqn-single-channel",
            "size_bytes": self.file_size,
            "midi_format": self.midi_format,
            "ppqn": self.ppqn,
            "division": {"kind": "ppqn", "ppqn": self.ppqn},
            "channel": self.channel,
            "end_tick": self.end_tick,
            "track": {
                "magic_offset": self.track_offset,
                "length_field_offset": self.track_length_field_offset,
                "length": self.track_length,
                "data_offset": self.track_data_offset,
                "data_end": self.track_data_end,
                "end_tick": self.end_tick,
            },
            "event_count": len(self.events),
            "note_count": len(self.notes),
            "tempo_count": len(self.tempos),
            "tempos": [
                {
                    "tick": e.tick,
                    "us_per_quarter": e.us_per_quarter,
                    "bpm": round(60_000_000 / e.us_per_quarter, 6),
                    "byte_offset": e.byte_offset,
                    "byte_position": e.byte_offset + 1,
                }
                for e in self.tempos
            ],
            "notes": [
                {
                    "pitch": n.pitch,
                    "channel": n.channel,
                    "on_tick": n.on_tick,
                    "off_tick": n.off_tick,
                    "duration_ticks": n.duration_ticks,
                    "on_velocity": n.on_velocity,
                    "off_velocity": n.off_velocity,
                    "on_byte_offset": n.on_offset,
                    "off_byte_offset": n.off_offset,
                    "on_byte_position": n.on_offset + 1,
                    "off_byte_position": n.off_offset + 1,
                }
                for n in self.notes
            ],
            "events": [
                {
                    "index": e.index,
                    "tick": e.tick,
                    "delta": e.delta,
                    "kind": e.kind,
                    "byte_offset": e.byte_offset,
                    "byte_position": e.byte_offset + 1,
                    **(
                        {"channel": e.channel, "pitch": e.pitch,
                         "velocity": e.velocity, "status": e.status}
                        if e.channel is not None
                        else {}
                    ),
                    **(
                        {"us_per_quarter": e.us_per_quarter}
                        if e.kind == EVENT_TEMPO
                        else {}
                    ),
                }
                for e in self.events
            ],
        }


# ---------------------------------------------------------------------------
# Low level readers
# ---------------------------------------------------------------------------


def _u16(data: bytes, off: int) -> int:
    return (data[off] << 8) | data[off + 1]


def _u32(data: bytes, off: int) -> int:
    return (data[off] << 24) | (data[off + 1] << 16) | (data[off + 2] << 8) | data[off + 3]


def read_vlq(data: bytes, p: int, limit: int, *, what: str = "delta-time") -> tuple[int, int]:
    """Read a MIDI variable-length quantity at ``p`` within ``[0, limit)``.

    Returns ``(value, new_offset)``. Raises :class:`MIDIError` pointing at
    the first byte of the VLQ when it is truncated or longer than 4 bytes.
    """
    start = p
    value = 0
    for _ in range(4):
        if p >= limit:
            raise MIDIError(
                f"truncated {what} VLQ starting at byte position {start + 1}",
                byte_offset=start,
                field="vlq",
            )
        b = data[p]
        p += 1
        value = (value << 7) | (b & 0x7F)
        if not (b & 0x80):
            return value, p
    raise MIDIError(
        f"{what} VLQ at byte position {start + 1} is longer than 4 bytes",
        byte_offset=start,
        field="vlq",
    )


def _read_data_byte(data: bytes, p: int, limit: int, *, what: str) -> tuple[int, int]:
    if p >= limit:
        raise MIDIError(
            f"truncated event: missing {what} at byte position {p + 1}",
            byte_offset=p,
            field="event_data",
        )
    b = data[p]
    if b & 0x80:
        raise MIDIError(
            f"invalid {what} byte 0x{b:02X} at byte position {p + 1}: "
            "data bytes must have the high bit clear (stream desynchronised?)",
            byte_offset=p,
            field="event_data",
        )
    return b, p + 1


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

# Human readable names for the status bytes we refuse.
_UNSUPPORTED_STATUS_NAMES = {
    0xA0: "polyphonic key pressure (0xA)",
    0xB0: "control change (0xB)",
    0xC0: "program change (0xC)",
    0xD0: "channel aftertouch (0xD)",
    0xE0: "pitch bend (0xE)",
    0xF0: "system exclusive (0xF0)",
    0xF1: "MTC quarter frame (0xF1)",
    0xF2: "song position pointer (0xF2)",
    0xF3: "song select (0xF3)",
    0xF6: "tune request (0xF6)",
    0xF8: "MIDI clock (0xF8)",
    0xFA: "start (0xFA)",
    0xFB: "continue (0xFB)",
    0xFC: "stop (0xFC)",
    0xFE: "active sensing (0xFE)",
    0xFF: "meta event",  # dispatched separately
}


def parse_midi(data: bytes) -> MIDIDocument:
    """Validate and decode a complete format-0 MIDI file.

    Raises :class:`MIDIError` with a byte offset on any structural or
    semantic problem. The whole track is consumed before success.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise MIDIError("MIDI payload must be bytes")
    data = bytes(data)
    size = len(data)

    # ---- Header chunk ----------------------------------------------------
    if size < 8:
        raise MIDIError(
            "file is too short to contain an MThd header (need at least 8 bytes)",
            byte_offset=0,
            file_size=size,
        )
    if data[0:4] != MTHD_MAGIC:
        got = data[0:4]
        raise MIDIError(
            f"bad header magic: expected {MTHD_MAGIC!r} at byte position 1, "
            f"found {got!r}",
            byte_offset=0,
            expected=b"MThd".hex(),
            found=got.hex(),
            field="header_magic",
        )

    header_length = _u32(data, 4)
    header_length_field_offset = 4
    if header_length < 6:
        raise MIDIError(
            f"MThd length is {header_length}, but a format-0 header needs 6 bytes",
            byte_offset=header_length_field_offset,
            field="header_length",
        )
    header_end = 8 + header_length
    if header_end > size:
        raise MIDIError(
            f"MThd declares {header_length} header bytes ending at offset {header_end}, "
            f"beyond file size {size}",
            byte_offset=header_length_field_offset,
            declared_end=header_end,
            file_size=size,
            field="header_length",
        )

    midi_format = _u16(data, 8)
    if midi_format != 0:
        raise MIDIError(
            f"only MIDI format 0 (single track) is accepted, found format {midi_format}",
            byte_offset=8,
            field="format",
        )

    division = _u16(data, 12)
    if division & 0x8000:
        raise MIDIError(
            "SMPTE-style division (high bit set) is not supported; "
            "only PPQN timing (positive ticks per quarter note) is accepted",
            byte_offset=12,
            division=division,
            field="division",
        )
    if division == 0:
        raise MIDIError(
            "PPQN division is 0, which is not a valid tick resolution",
            byte_offset=12,
            field="division",
        )
    ppqn = division

    # ---- Track chunk (format 0: exactly one MTrk right after MThd) -------
    track_offset = header_end
    if track_offset + 8 > size or data[track_offset:track_offset + 4] != MTRK_MAGIC:
        got = data[track_offset:track_offset + 4]
        raise MIDIError(
            f"bad track magic: expected {MTRK_MAGIC!r} at byte position {track_offset + 1} "
            f"(offset {track_offset}), found {got!r}",
            byte_offset=track_offset,
            expected=b"MTrk".hex(),
            found=got.hex(),
            field="track_magic",
            file_size=size,
        )

    length_field_offset = track_offset + 4
    track_length = _u32(data, length_field_offset)
    track_data_offset = track_offset + 8
    track_data_end = track_data_offset + track_length
    if track_data_end > size:
        # The declared track end lies past EOF: report both the length field
        # (the usual precise error location) and the first original-file byte
        # that is missing, so callers can point at the tail truncation itself.
        raise MIDIError(
            f"track length out of bounds: MTrk length field at byte position "
            f"{length_field_offset + 1} declares {track_length} track bytes "
            f"(track data spans offsets {track_data_offset}..{track_data_end - 1}), "
            f"but the file is only {size} bytes",
            byte_offset=length_field_offset,
            length_field_offset=length_field_offset,
            track_data_offset=track_data_offset,
            declared_track_end=track_data_end,
            file_size=size,
            track_length=track_length,
            truncation_offset=size,
            truncation_position=size + 1,
            missing_bytes=track_data_end - size,
            field="track_length",
        )

    # ---- Event stream -----------------------------------------------------
    events: list[MIDIEvent] = []
    notes: list[NoteInterval] = []
    tempos: list[MIDIEvent] = []
    active: dict[int, tuple[int, int, int, int]] = {}  # pitch -> (tick, vel, offset, event_index)
    channel: Optional[int] = None
    running_status: Optional[int] = None
    tick = 0
    p = track_data_offset
    event_index = 0
    eot_tick: Optional[int] = None

    while p < track_data_end:
        delta_offset = p
        delta, p = read_vlq(data, p, track_data_end, what="delta-time")
        tick += delta

        if p >= track_data_end:
            raise MIDIError(
                "truncated event: delta-time is not followed by a status byte",
                byte_offset=p,
                field="event_status",
            )

        status_offset = p
        first = data[p]
        if first & 0x80:
            status = first
            p += 1
            # Channel statuses arm running status; meta/sysex/realtime clear it.
            if 0x80 <= status <= 0xEF:
                running_status = status
            else:
                running_status = None
        else:
            # Running status: the byte at p is the first data byte.
            if running_status is None:
                raise MIDIError(
                    f"status byte missing at byte position {p + 1} and no running "
                    "status is in effect (stream truncated or desynchronised)",
                    byte_offset=p,
                    field="running_status",
                )
            status = running_status

        high = status & 0xF0
        ch = status & 0x0F

        # -- Note on / note off -------------------------------------------
        if high in (0x80, 0x90):
            d1, p = _read_data_byte(data, p, track_data_end, what="note pitch")
            d2, p = _read_data_byte(data, p, track_data_end, what="note velocity")

            if channel is None:
                channel = ch
            elif channel != ch:
                raise MIDIError(
                    f"multiple MIDI channels are not allowed (single-channel MIDI only): "
                    f"earlier note events used channel {channel + 1}, but this event uses "
                    f"channel {ch + 1} at byte position {status_offset + 1}",
                    byte_offset=status_offset,
                    channel=ch,
                    first_channel=channel,
                    field="channel",
                )

            is_note_on = high == 0x90 and d2 > 0
            kind = EVENT_NOTE_ON if is_note_on else EVENT_NOTE_OFF
            ev = MIDIEvent(
                index=event_index, tick=tick, delta=delta, kind=kind,
                byte_offset=status_offset, delta_offset=delta_offset,
                channel=ch, pitch=d1, velocity=d2, status=status,
            )
            events.append(ev)
            event_index += 1

            if is_note_on:
                if d1 in active:
                    prev_tick, _prev_vel, prev_off, prev_idx = active[d1]
                    raise MIDIError(
                        f"overlapping note of same pitch {d1} (MIDI note "
                        f"{_note_name(d1)}): note-on at byte position "
                        f"{status_offset + 1} (tick {tick}) arrives while the "
                        f"previous note is still sounding (started at tick "
                        f"{prev_tick}, byte position {prev_off + 1})",
                        byte_offset=status_offset,
                        pitch=d1,
                        tick=tick,
                        previous_start_tick=prev_tick,
                        previous_byte_offset=prev_off,
                        field="overlapping_note",
                    )
                active[d1] = (tick, d2, status_offset, ev.index)
            else:
                if d1 not in active:
                    raise MIDIError(
                        f"note-off for pitch {d1} (MIDI note {_note_name(d1)}) at "
                        f"byte position {status_offset + 1} (tick {tick}) has no "
                        f"matching note-on (orphan note-off)",
                        byte_offset=status_offset,
                        pitch=d1,
                        tick=tick,
                        field="orphan_note_off",
                    )
                on_tick, on_vel, on_off, on_idx = active.pop(d1)
                notes.append(NoteInterval(
                    pitch=d1, channel=ch,
                    on_tick=on_tick, off_tick=tick,
                    on_velocity=on_vel, off_velocity=d2,
                    on_offset=on_off, off_offset=status_offset,
                    on_event_index=on_idx, off_event_index=ev.index,
                ))
            continue

        # -- Meta events ----------------------------------------------------
        if status == 0xFF:
            if p >= track_data_end:
                raise MIDIError(
                    "truncated meta event: missing meta type byte",
                    byte_offset=p, field="meta_type",
                )
            meta_type_offset = p
            meta_type = data[p]
            p += 1
            meta_length, p = read_vlq(data, p, track_data_end, what="meta length")
            meta_data_offset = p
            meta_data_end = p + meta_length
            if meta_data_end > track_data_end:
                raise MIDIError(
                    f"truncated meta event 0x{meta_type:02X} at byte position "
                    f"{meta_type_offset + 1}: declares {meta_length} data bytes but "
                    f"only {track_data_end - p} remain in the track",
                    byte_offset=meta_type_offset,
                    meta_type=meta_type,
                    declared_length=meta_length,
                    field="meta_length",
                )
            meta_data = data[p:meta_data_end]
            p = meta_data_end

            if meta_type == META_TEMPO:
                if meta_length != 3:
                    raise MIDIError(
                        f"tempo meta event (0x51) at byte position "
                        f"{status_offset + 1} must have exactly 3 data bytes, "
                        f"found {meta_length}",
                        byte_offset=meta_type_offset, field="tempo",
                    )
                us = (meta_data[0] << 16) | (meta_data[1] << 8) | meta_data[2]
                if us == 0:
                    raise MIDIError(
                        f"tempo meta event at byte position {status_offset + 1} has "
                        "microseconds-per-quarter = 0",
                        byte_offset=status_offset, field="tempo",
                    )
                ev = MIDIEvent(
                    index=event_index, tick=tick, delta=delta, kind=EVENT_TEMPO,
                    byte_offset=status_offset, delta_offset=delta_offset,
                    us_per_quarter=us, status=status, meta_type=meta_type,
                )
                events.append(ev)
                tempos.append(ev)
                event_index += 1
                continue

            if meta_type == META_END_OF_TRACK:
                if meta_length != 0:
                    raise MIDIError(
                        f"End of Track meta event at byte position "
                        f"{status_offset + 1} must have length 0, found "
                        f"{meta_length}",
                        byte_offset=meta_type_offset, field="end_of_track",
                    )
                ev = MIDIEvent(
                    index=event_index, tick=tick, delta=delta, kind=EVENT_EOT,
                    byte_offset=status_offset, delta_offset=delta_offset,
                    status=status, meta_type=meta_type,
                )
                events.append(ev)
                event_index += 1
                eot_tick = tick
                if p != track_data_end:
                    raise MIDIError(
                        f"End of Track at byte position {status_offset + 1} is followed "
                        f"by {track_data_end - p} more track byte(s); EOT must be the "
                        "last event",
                        byte_offset=p, field="trailing_bytes_after_eot",
                    )
                break

            raise MIDIError(
                f"unsupported meta event 0x{meta_type:02X} at byte position "
                f"{meta_type_offset + 1}; only tempo (0x51) and End of Track "
                "(0x2F) are accepted",
                byte_offset=meta_type_offset,
                meta_type=meta_type,
                field="unsupported_event",
            )

        # -- Everything else is rejected -----------------------------------
        name = _UNSUPPORTED_STATUS_NAMES.get(status, f"status 0x{status:02X}")
        raise MIDIError(
            f"unsupported MIDI event {name} at byte position {status_offset + 1} "
            f"(tick {tick}); only note-on, note-off, tempo and End of Track are "
            "accepted",
            byte_offset=status_offset,
            status=status,
            field="unsupported_event",
        )

    # ---- Post-parse completeness -----------------------------------------
    if eot_tick is None:
        raise MIDIError(
            "track ended without an End of Track (0xFF 0x2F) event; "
            "the event stream is truncated",
            byte_offset=track_data_end,
            field="missing_end_of_track",
        )

    if active:
        pitch, (start_tick, _vel, start_off, _idx) = next(iter(active.items()))
        raise MIDIError(
            f"track ends with pitch {pitch} (MIDI note {_note_name(pitch)}) still "
            f"sounding: note-on at byte position {start_off + 1} (tick "
            f"{start_tick}) has no matching note-off (truncated note data)",
            byte_offset=start_off,
            pitch=pitch,
            start_tick=start_tick,
            field="unclosed_note",
        )

    # Events are appended in stream order; ticks are non-decreasing because
    # deltas are unsigned VLQs. Sanity-check anyway.
    for prev, cur in zip(events, events[1:]):
        if cur.tick < prev.tick:  # pragma: no cover - impossible by construction
            raise MIDIError("internal error: events are not tick-ordered")

    return MIDIDocument(
        data=data,
        file_size=size,
        midi_format=midi_format,
        ppqn=ppqn,
        channel=channel,
        track_offset=track_offset,
        track_length_field_offset=length_field_offset,
        track_length=track_length,
        track_data_offset=track_data_offset,
        track_data_end=track_data_end,
        end_tick=eot_tick,
        events=events,
        notes=notes,
        tempos=tempos,
    )


def _note_name(pitch: int) -> str:
    names = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
    return f"{names[pitch % 12]}{pitch // 12 - 1}"


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------


def encode_vlq(value: int) -> bytes:
    if value < 0:
        raise ValueError("VLQ values must be non-negative")
    if value > 0x0FFFFFFF:
        raise ValueError("VLQ value too large (max 28 bits)")
    out = [value & 0x7F]
    value >>= 7
    while value:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(out))


@dataclass
class OutEvent:
    """One event to write; ``order_key`` controls same-tick sequencing."""

    tick: int
    kind: str
    channel: int = 0
    pitch: Optional[int] = None
    velocity: Optional[int] = None
    us_per_quarter: Optional[int] = None
    order_key: int = 0  # source byte offset used as stable tie-breaker


def _out_event_sort_key(e: OutEvent) -> tuple[int, int, int]:
    group = 0 if e.kind == EVENT_TEMPO else 2 if e.kind == EVENT_EOT else 1
    return (e.tick, group, e.order_key)


def _ordered_with_eot(events: list[OutEvent]) -> list[OutEvent]:
    """Sort events by ``(tick, group, order_key)`` and append End of Track.

    Tempo meta events (group 0) precede note events (group 1) at the same
    tick; the End of Track is appended at the last tick.
    """
    ordered = sorted(events, key=_out_event_sort_key)
    if not ordered:
        raise ValueError("cannot write a MIDI file with no events")
    last_tick = max(e.tick for e in ordered)
    ordered.append(OutEvent(tick=last_tick, kind=EVENT_EOT, order_key=0))
    return ordered


def _encode_event_body(
    e: OutEvent, running: Optional[int], use_running_status: bool
) -> tuple[bytes, Optional[int]]:
    """Encode one event *without* its delta time.

    Returns ``(bytes, new_running_status)``. The same function drives both the
    exact-size pass and the emission pass, so the MTrk length field can never
    disagree with the bytes actually written.
    """
    if e.kind == EVENT_TEMPO:
        us = e.us_per_quarter if e.us_per_quarter is not None else 500_000
        if not (1 <= us <= 0xFFFFFF):
            raise ValueError("tempo microseconds-per-quarter must fit 24 bits")
        return (
            bytes((0xFF, 0x51, 0x03, (us >> 16) & 0xFF, (us >> 8) & 0xFF, us & 0xFF)),
            None,
        )
    if e.kind == EVENT_EOT:
        return b"\xFF\x2F\x00", None
    if e.kind in (EVENT_NOTE_ON, EVENT_NOTE_OFF):
        if e.pitch is None or e.velocity is None:
            raise ValueError("note events need pitch and velocity")
        status = (0x90 if e.kind == EVENT_NOTE_ON else 0x80) | (e.channel & 0x0F)
        data = bytes((e.pitch & 0x7F, e.velocity & 0x7F))
        if use_running_status and status == running:
            return data, running
        return bytes((status,)) + data, status
    raise ValueError(f"unknown output event kind: {e.kind}")


def _validate_ppqn(ppqn: int) -> None:
    if not (1 <= ppqn <= 0x7FFF):
        raise ValueError("ppqn must be in 1..32767")


def write_midi_iter(
    events: list[OutEvent], ppqn: int, *, use_running_status: bool = True
) -> Iterator[bytes]:
    """Encode a format-0 / PPQN MIDI file as a stream of small chunks.

    The first chunk is the 14-byte ``MThd`` header, the second chunk is the
    ``MTrk`` magic plus its exact length field, and every following chunk is
    one event (delta-time VLQ + event bytes, typically 3-8 bytes). Nothing
    proportional to the clip length is retained: callers can write each chunk
    straight to disk / to the network socket before pulling the next one.

    Because the track length is computed by the same ``_encode_event_body``
    used for emission, the declared ``MTrk`` length always matches the number
    of bytes yielded after it.
    """
    _validate_ppqn(ppqn)
    ordered = _ordered_with_eot(events)

    # Exact-size pass: no track-sized buffer is allocated.
    prev_tick = 0
    running: Optional[int] = None
    body_length = 0
    for e in ordered:
        delta = e.tick - prev_tick
        prev_tick = e.tick
        event_bytes, running = _encode_event_body(e, running, use_running_status)
        body_length += len(encode_vlq(delta)) + len(event_bytes)

    # MThd data (length 6): format u16 = 0, number of tracks u16 = 1,
    # division u16 = PPQN (high bit clear).
    header = (
        MTHD_MAGIC
        + (6).to_bytes(4, "big")
        + (0).to_bytes(2, "big")
        + (1).to_bytes(2, "big")
        + ppqn.to_bytes(2, "big")
    )
    for prefix in (header, MTRK_MAGIC + body_length.to_bytes(4, "big")):
        if _metering is not None:
            _metering.encoded_chunk_retained(len(prefix))
        try:
            yield prefix
        finally:
            if _metering is not None:
                _metering.encoded_chunk_released(len(prefix))

    prev_tick = 0
    running = None
    for e in ordered:
        delta = e.tick - prev_tick
        prev_tick = e.tick
        event_bytes, running = _encode_event_body(e, running, use_running_status)
        chunk = encode_vlq(delta) + event_bytes
        if _metering is not None:
            _metering.encoded_chunk_retained(len(chunk))
        try:
            yield chunk
        finally:
            if _metering is not None:
                _metering.encoded_chunk_released(len(chunk))


def encoded_midi_size(
    events: list[OutEvent], ppqn: int, *, use_running_status: bool = True
) -> int:
    """Exact byte size of the file :func:`write_midi_iter` would emit."""
    _validate_ppqn(ppqn)
    ordered = _ordered_with_eot(events)
    prev_tick = 0
    running: Optional[int] = None
    body_length = 0
    for e in ordered:
        delta = e.tick - prev_tick
        prev_tick = e.tick
        event_bytes, running = _encode_event_body(e, running, use_running_status)
        body_length += len(encode_vlq(delta)) + len(event_bytes)
    return 14 + 8 + body_length


def write_midi(events: list[OutEvent], ppqn: int, *, use_running_status: bool = True) -> bytes:
    """Encode a complete format-0 / PPQN MIDI file in memory.

    Kept for small callers (fixtures / tests). The service's export path uses
    :func:`write_midi_iter` so it never materialises the encoded clip.
    """
    data = b"".join(write_midi_iter(events, ppqn, use_running_status=use_running_status))
    if _metering is not None:
        _metering.whole_clip_materialized(len(data))
    return data


# ---------------------------------------------------------------------------
# Slice / export
# ---------------------------------------------------------------------------


@dataclass
class SliceResult:
    """Independent clip for ``[start_tick, end_tick)``.

    The encoded MIDI is *not* materialised here: ``events``/``ppqn`` fully
    describe it, :meth:`iter_bytes` streams it in small chunks (header,
    track header, one event per chunk) and :attr:`encoded_bytes` is the
    exact on-disk size from a counting pass. :attr:`data` is a convenience
    for tests/fixtures that joins the stream; the service never touches it.
    """

    events: list[OutEvent]
    ppqn: int
    start_tick: int
    end_tick: int
    baseline_tempo_us: int
    tempo_events: list[MIDIEvent]
    exported_notes: list[NoteInterval]
    crossing_pitches: list[int]
    released_at_end_pitches: list[int]

    def iter_bytes(self) -> Iterator[bytes]:
        return write_midi_iter(self.events, self.ppqn, use_running_status=True)

    @property
    def encoded_bytes(self) -> int:
        return encoded_midi_size(self.events, self.ppqn, use_running_status=True)

    @property
    def data(self) -> bytes:
        """Whole encoded clip in memory (tests / small fixtures only)."""
        return write_midi(self.events, self.ppqn, use_running_status=True)


def tempo_at(doc: MIDIDocument, tick: int) -> int:
    """Tempo (us/quarter) in effect at ``tick`` after all events at that tick
    have been applied in stream order; default 500000 (120 BPM)."""
    current = 500_000
    for t in doc.tempos:
        if t.tick <= tick:
            current = t.us_per_quarter
        else:
            break
    return current


def build_slice(doc: MIDIDocument, start: int, end: int) -> SliceResult:
    """Build an independent format-0 MIDI clip for the half-open tick range
    ``[start, end)``.

    Semantics (aligned with the source segment):

    * one tempo event at export tick 0 restores the tempo in effect at
      ``start`` (including tempo changes exactly on ``start``); tempo changes
      with ``start < tick < end`` are copied at their relative tick;
    * every source note interval intersecting ``[start, end)`` is rebuilt:
      notes already sounding at ``start`` get a note-on at export tick 0
      ("continue the note crossing the start");
    * notes still sounding at ``end`` (either ending exactly at ``end`` or
      later) get a note-off at ``end - start`` ("release at the end");
    * intervals ending at/before ``start`` or starting at/after ``end`` are
      excluded, so no orphan boundary events are ever emitted.
    """
    if not isinstance(start, int) or not isinstance(end, int):
        raise MIDIError("start_tick and end_tick must be integers")
    if start < 0:
        raise MIDIError("start_tick must be >= 0", byte_offset=None, field="range")
    if end <= start:
        raise MIDIError(
            f"end_tick ({end}) must be greater than start_tick ({start})",
            field="range",
        )
    if end > doc.end_tick:
        raise MIDIError(
            f"end_tick {end} is beyond the track end tick {doc.end_tick}",
            field="range",
            end_tick=doc.end_tick,
        )

    baseline_us = tempo_at(doc, start)
    out: list[OutEvent] = [
        OutEvent(tick=0, kind=EVENT_TEMPO, us_per_quarter=baseline_us, order_key=0)
    ]
    kept_tempos: list[MIDIEvent] = []
    for t in doc.tempos:
        if start < t.tick < end:
            out.append(OutEvent(
                tick=t.tick - start, kind=EVENT_TEMPO,
                us_per_quarter=t.us_per_quarter, order_key=t.byte_offset,
            ))
            kept_tempos.append(t)
        # tempos at == start are folded into the baseline; at == end excluded.

    exported_notes: list[NoteInterval] = []
    crossing: list[int] = []
    released_at_end: list[int] = []

    for n in doc.notes:
        if n.off_tick <= start or n.on_tick >= end:
            continue  # no intersection with the half-open range

        on_rel = max(n.on_tick, start) - start
        off_rel = min(n.off_tick, end) - start

        out.append(OutEvent(
            tick=on_rel, kind=EVENT_NOTE_ON, channel=n.channel,
            pitch=n.pitch, velocity=n.on_velocity, order_key=n.on_offset,
        ))
        out.append(OutEvent(
            tick=off_rel, kind=EVENT_NOTE_OFF, channel=n.channel,
            pitch=n.pitch, velocity=n.off_velocity, order_key=n.off_offset,
        ))

        exported_notes.append(NoteInterval(
            pitch=n.pitch, channel=n.channel,
            on_tick=on_rel, off_tick=off_rel,
            on_velocity=n.on_velocity, off_velocity=n.off_velocity,
            on_offset=n.on_offset, off_offset=n.off_offset,
            on_event_index=n.on_event_index, off_event_index=n.off_event_index,
        ))
        if n.on_tick < start and n.off_tick > start:
            crossing.append(n.pitch)
        if n.off_tick >= end and n.on_tick < end:
            released_at_end.append(n.pitch)

    payload_events = sorted(out, key=_out_event_sort_key)
    return SliceResult(
        events=payload_events,
        ppqn=doc.ppqn,
        start_tick=start,
        end_tick=end,
        baseline_tempo_us=baseline_us,
        tempo_events=kept_tempos,
        exported_notes=sorted(exported_notes, key=lambda x: (x.on_tick, x.pitch)),
        crossing_pitches=sorted(set(crossing)),
        released_at_end_pitches=sorted(set(released_at_end)),
    )


# ---------------------------------------------------------------------------
# Small helper for tests / scripts
# ---------------------------------------------------------------------------


def iter_events(data: bytes) -> Iterator[MIDIEvent]:
    """Parse and yield events (convenience wrapper)."""
    return iter(parse_midi(data).events)


def read_track_span(data: bytes) -> tuple[int, int]:
    """Return ``(declared_track_data_end, actual_file_size)`` from the header.

    Used to report tail truncation without relying on a parser error: even a
    file whose MTrk length field claims more bytes than exist gives both the
    declared end offset and the real file size (the first missing byte is at
    the file size, 0-based).
    """
    if len(data) < 22 or data[0:4] != MTHD_MAGIC:
        raise MIDIError("cannot read track span: missing MThd header", byte_offset=0)
    header_length = _u32(data, 4)
    track_offset = 8 + header_length
    if track_offset + 8 > len(data) or data[track_offset:track_offset + 4] != MTRK_MAGIC:
        raise MIDIError(
            f"bad track magic at byte position {track_offset + 1}",
            byte_offset=track_offset,
            field="track_magic",
        )
    track_length = _u32(data, track_offset + 4)
    return track_offset + 8 + track_length, len(data)
