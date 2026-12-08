#!/bin/sh
# Dashboard snapshot (owner request 2026-12-08: "show the research data in the dashboard"). The research DB stays
# isolated: the production API never connects to it. This writes the read-only snapshot JSON (app.intel.snapshot,
# run inside the research worker container, so inside the research slice's limits) to a file that the production API
# mounts read-only and serves at GET /api/research/snapshot. Atomic replace: a reader never sees a half-written file.
set -eu
cd "${RESEARCH_DIR:-/opt/sirb-research}"
OUT="${SNAPSHOT_DIR:-/var/lib/sirb-research/snapshot}"
mkdir -p "$OUT"
chmod 0755 "$OUT"
C="docker compose -p sirb-research -f docker-compose.research.yml -f docker-compose.research.slice.yml --env-file .env.research"
REV=$(cat REVISION 2>/dev/null || echo unknown)
$C exec -T intel-worker python -m app.intel.cli snapshot --days "${SNAPSHOT_DAYS:-7}" --revision "$REV" > "$OUT/research.json.tmp"
python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$OUT/research.json.tmp"   # never publish broken JSON
chmod 0644 "$OUT/research.json.tmp"
mv "$OUT/research.json.tmp" "$OUT/research.json"
