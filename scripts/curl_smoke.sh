#!/usr/bin/env bash
# Manual API smoke test using curl. Starts from an already running service
# (docker compose up, or `uvicorn app.main:app --port 8000`).
#
# Usage:  scripts/curl_smoke.sh [BASE_URL]
# Default: http://127.0.0.1:8000
set -u

BASE="${1:-http://127.0.0.1:8000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SAMPLE="$ROOT/samples/cross_boundary.mid"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

py() { python3 -c "$1" "${@:2}"; }

echo "== health: $BASE/health"
curl -sS -w '\nHTTP %{http_code}\n' "$BASE/health"

echo; echo "== upload $SAMPLE (multipart field 'file')"
curl -sS -o "$WORK/up.json" -w 'HTTP %{http_code}\n' \
  -F "file=@$SAMPLE;type=audio/midi" "$BASE/api/midi"
cat "$WORK/up.json"; echo
FID="$(py 'import json,sys; print(json.load(open(sys.argv[1]))["file_id"])' "$WORK/up.json")"
echo "file_id=$FID  (index_bytes=$(py 'import json,sys; print(json.load(open(sys.argv[1]))["index_bytes"])' "$WORK/up.json"))"

echo; echo "== GET index"
curl -sS -o "$WORK/idx.json" -w 'HTTP %{http_code}\n' "$BASE/api/midi/$FID"
py 'import json,sys; d=json.load(open(sys.argv[1])); print(json.dumps({k:d.get(k) for k in ("file_id","ppqn","channel","end_tick","note_count","tempo_count","index_bytes")}, ensure_ascii=False, indent=2))' "$WORK/idx.json"

echo; echo "== export [1200,2400) -> JSON report"
curl -sS -o "$WORK/exp.json" -w 'HTTP %{http_code}\n' \
  -X POST "$BASE/api/midi/$FID/exports" -H 'Content-Type: application/json' \
  -d '{"start_tick":1200,"end_tick":2400}'
cat "$WORK/exp.json"; echo
EID="$(py 'import json,sys; print(json.load(open(sys.argv[1]))["export_id"])' "$WORK/exp.json")"
echo "export_id=$EID"

echo; echo "== download exported MIDI (headers)"
curl -sS -D "$WORK/dl.h" -o "$WORK/export.mid" -w 'download HTTP %{http_code}, %{size_download} bytes, %{content_type}\n' \
  "$BASE/api/exports/$EID/file"
grep -iE '^(content-disposition|x-export-id|x-index-bytes|x-original-bytes-read):' "$WORK/dl.h" || true

echo; echo "== export directly as file bytes (?response=file)"
curl -sS -D "$WORK/file.h" -o "$WORK/export2.mid" -w 'file-mode HTTP %{http_code}, %{size_download} bytes\n' \
  -X POST "$BASE/api/midi/$FID/exports?response=file" -H 'Content-Type: application/json' \
  -d '{"start_tick":1200,"end_tick":2400}'
grep -iE '^(content-type|location|x-export-created|x-export-bytes|x-peak-retained-bytes|x-index-bytes|x-original-bytes-read):' "$WORK/file.h" || true
cmp -s "$WORK/export.mid" "$WORK/export2.mid" && echo "two downloads are byte-identical"

echo; echo "== bad fixtures (expect HTTP 400 with byte_offset)"
for f in bad_magic.mid bad_track_magic.mid bad_track_length.mid truncated_event.mid truncated_vlq.mid; do
  echo "-- $f"
  curl -sS -o "$WORK/bad.json" -w '  HTTP %{http_code}\n' \
    -F "file=@$ROOT/samples/$f" "$BASE/api/midi"
  py 'import json,sys
d=json.load(open(sys.argv[1]))
print("  byte_offset=%s byte_position=%s field=%s" % (d.get("byte_offset"), d.get("byte_position"), d.get("field")))' "$WORK/bad.json"
done

echo; echo "== valid upload again after rejections"
curl -sS -o "$WORK/up2.json" -w 'HTTP %{http_code}\n' \
  -F "file=@$SAMPLE" "$BASE/api/midi"
py 'import json,sys; d=json.load(open(sys.argv[1])); print("new file_id=%s index_bytes=%s status=%s" % (d["file_id"], d["index_bytes"], d["status"]))' "$WORK/up2.json"

echo; echo "== read back the export with the project codec"
PYTHONPATH="$ROOT" python3 - "$WORK/export.mid" <<'PY'
import sys
from app.midi_codec import parse_midi
doc = parse_midi(open(sys.argv[1], "rb").read())
print("format=%d ppqn=%d end_tick=%d" % (doc.midi_format, doc.ppqn, doc.end_tick))
print("notes:", sorted((n.pitch, n.on_tick, n.off_tick, n.on_velocity) for n in doc.notes))
print("tempos:", [(e.tick, e.us_per_quarter) for e in doc.tempos])
PY

echo; echo "smoke flow finished against $BASE"
