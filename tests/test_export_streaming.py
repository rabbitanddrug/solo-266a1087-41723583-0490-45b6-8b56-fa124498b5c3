"""Export-path tests: streaming, atomicity, byte identity, failure recovery.

These drive the FastAPI app in-process through Starlette's ``TestClient``
(requires ``httpx``, a test-only dependency — the service itself does not
import it). Set ``MIDI_DATA_DIR`` to a temp directory so the repository's
runtime data is never touched.

    python3 -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP_DATA = tempfile.mkdtemp(prefix="midi-test-data-")
os.environ["MIDI_DATA_DIR"] = TMP_DATA
os.environ.pop("MIDI_EXPORT_FAULT_AFTER_BYTES", None)

try:
    from fastapi.testclient import TestClient  # noqa: E402
    from app import storage  # noqa: E402
    from app.main import app  # noqa: E402
    from app.midi_codec import build_slice, parse_midi, read_track_span  # noqa: E402
except ImportError:  # pragma: no cover - fastapi/httpx not installed
    TestClient = None  # type: ignore[assignment,misc]

SAMPLE = ROOT / "samples" / "cross_boundary.mid"


@unittest.skipIf(TestClient is None, "fastapi/httpx not installed")
class ExportStreamingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)
        with SAMPLE.open("rb") as fh:
            resp = cls.client.post(
                "/api/midi",
                files={"file": (SAMPLE.name, fh.read(), "audio/midi")},
            )
        assert resp.status_code == 201, resp.text
        cls.file_id = resp.json()["file_id"]
        cls.sample_bytes = SAMPLE.read_bytes()
        doc = parse_midi(cls.sample_bytes)
        cls.expected = build_slice(doc, 1200, 2400).data

    def export_json(self, start: int = 1200, end: int = 2400) -> dict:
        resp = self.client.post(
            f"/api/midi/{self.file_id}/exports",
            json={"start_tick": start, "end_tick": end},
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        return resp.json()

    def export_file(self, start: int = 1200, end: int = 2400) -> tuple[dict, bytes]:
        resp = self.client.post(
            f"/api/midi/{self.file_id}/exports?response=file",
            json={"start_tick": start, "end_tick": end},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.headers, resp.content

    def test_direct_file_bytes_identical_to_download(self) -> None:
        report = self.export_json()
        headers, direct = self.export_file()
        download = self.client.get(report["download_url"])
        self.assertEqual(download.status_code, 200)
        self.assertEqual(direct, download.content)
        self.assertEqual(direct, self.expected)
        self.assertEqual(headers["x-export-bytes"], str(len(self.expected)))

    def test_direct_mode_reports_creation_via_location(self) -> None:
        headers, _ = self.export_file()
        self.assertTrue(headers["location"].startswith("/api/exports/"))
        self.assertEqual(headers["x-export-created"], "201")
        # Encoding retains at most the largest single chunk (14 B header),
        # independent of clip size.
        self.assertEqual(headers["x-peak-retained-bytes"], "14")

    def test_declared_track_length_matches_actual(self) -> None:
        _, direct = self.export_file()
        declared, actual = read_track_span(direct)
        self.assertEqual(declared, actual)
        self.assertEqual(int.from_bytes(direct[18:22], "big"), actual - 22)

    def test_readback_tempo_notes_end_tick(self) -> None:
        report = self.export_json()
        data = self.client.get(report["download_url"]).content
        doc = parse_midi(data)
        self.assertEqual(doc.end_tick, report["tick_length"])
        self.assertEqual(
            [(e.tick, e.us_per_quarter) for e in doc.tempos],
            [(0, 600_000), (600, 500_000)],
        )
        notes = sorted((n.pitch, n.on_tick, n.off_tick) for n in doc.notes)
        self.assertEqual(
            notes,
            [(60, 0, 720), (62, 600, 1080), (64, 0, 600),
             (67, 0, 1200), (69, 900, 1200), (72, 300, 900)],
        )

    def test_report_byte_accounting(self) -> None:
        report = self.export_json()
        self.assertEqual(report["original_bytes_read"], len(self.sample_bytes))
        self.assertEqual(report["original_file_size"], len(self.sample_bytes))
        self.assertEqual(report["export_bytes"], len(self.expected))
        self.assertEqual(report["original_truncated_by"], 0)
        self.assertIsNone(report["original_truncation_offset"])

    def test_tail_truncated_original_reports_byte_position(self) -> None:
        # Archive a copy whose MTrk length still claims the full track but
        # whose bytes were cut at EOF; the index must stay valid for download.
        truncated = self.sample_bytes[:-10]
        resp = self.client.post(
            "/api/midi?filename=truncated_tail.mid",
            content=truncated,
            headers={"Content-Type": "audio/midi"},
        )
        # A tail cut fails validation at upload time too, and already carries
        # the original-file truncation position. Seed the archive directly
        # instead to model truncation *after* archiving.
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["truncation_offset"], len(truncated))
        fid = "0" * 16
        storage.save_original(fid, truncated)
        storage.write_index(
            fid,
            {"file_id": fid, "original_filename": "truncated_tail.mid",
             "size_bytes": len(self.sample_bytes)},
        )
        resp = self.client.post(
            f"/api/midi/{fid}/exports", json={"start_tick": 1200, "end_tick": 2400}
        )
        self.assertEqual(resp.status_code, 400)
        body = resp.json()
        # The parser pinpoints the MTrk length field; the response also names
        # the original-file byte position where the bytes actually stop.
        self.assertEqual(body["field"], "track_length")
        self.assertEqual(body["truncation_offset"], len(truncated))
        self.assertEqual(body["truncation_position"], len(truncated) + 1)
        self.assertEqual(body["missing_bytes"], 10)
        self.assertEqual(body["declared_track_end"], len(self.sample_bytes))
        self.assertEqual(body["file_size"], len(truncated))
        self.assertEqual(self.client.get(f"/api/midi/{fid}/original").content
                         == truncated, True)

    def test_write_failure_leaves_no_receipt_no_export_then_retry(self) -> None:
        before = storage.export_ids()
        os.environ["MIDI_EXPORT_FAULT_AFTER_BYTES"] = "20"
        try:
            resp = self.client.post(
                f"/api/midi/{self.file_id}/exports",
                json={"start_tick": 1200, "end_tick": 2400},
            )
        finally:
            os.environ.pop("MIDI_EXPORT_FAULT_AFTER_BYTES", None)

        self.assertEqual(resp.status_code, 500)
        body = resp.json()
        self.assertEqual(body["error"], "export_write_failed")
        self.assertFalse(body["export_committed"])
        self.assertNotIn("export_id", body)
        self.assertEqual(storage.export_ids(), before)
        self.assertEqual(storage.temp_export_files(), [])
        listing = self.client.get("/api/exports").json()
        self.assertEqual(listing["count"], len(before))

        # Existing exports still download, and a retry succeeds.
        report = self.export_json()
        self.assertIn(report["export_id"], storage.export_ids())
        self.assertEqual(self.client.get(report["download_url"]).content, self.expected)

    def test_existing_exports_survive_the_fault(self) -> None:
        report = self.export_json()
        os.environ["MIDI_EXPORT_FAULT_AFTER_BYTES"] = "5"
        try:
            bad = self.client.post(
                f"/api/midi/{self.file_id}/exports",
                json={"start_tick": 0, "end_tick": 1200},
            )
        finally:
            os.environ.pop("MIDI_EXPORT_FAULT_AFTER_BYTES", None)
        self.assertEqual(bad.status_code, 500)
        still = self.client.get(report["download_url"])
        self.assertEqual(still.status_code, 200)
        self.assertEqual(still.content, self.expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
