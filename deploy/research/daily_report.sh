#!/bin/sh
# Daily research report (owner request 2026-12-07): the V1/V2 paper comparison (fixed template) and the ML dataset
# readiness, written to /var/log/sirb-research/daily/<UTC date>.md. Read-only towards both databases: it runs the
# report CLIs inside the research worker container (research DB only, inside the research slice's limits).
set -eu
cd "${RESEARCH_DIR:-/opt/sirb-research}"
OUT="${REPORT_DIR:-/var/log/sirb-research/daily}"
mkdir -p "$OUT"
D=$(date -u +%F)
C="docker compose -p sirb-research -f docker-compose.research.yml -f docker-compose.research.slice.yml --env-file .env.research"
{
  echo "# Sirb research daily report $D (generated $(date -u +%FT%TZ), revision $(cat REVISION 2>/dev/null || echo ?))"
  echo
  $C exec -T intel-worker python -m app.intel.cli paper-compare --days 1 --markdown || echo "paper-compare FAILED ($?)"
  echo
  echo "## ML dataset readiness (24h horizon, label t50_s20)"
  echo '```json'
  $C exec -T intel-worker sh -c 'f=/tmp/ds-daily.jsonl; python -m app.intel.ml export --out $f >/dev/null && python -m app.intel.ml readiness --data $f; rc=$?; rm -f $f; exit $rc' \
    || echo "readiness exit $? (2 = not ready, the expected state until enough labels)"
  echo '```'
} > "$OUT/$D.md.tmp" 2>&1
mv "$OUT/$D.md.tmp" "$OUT/$D.md"
find "$OUT" -name '*.md' -mtime +90 -delete
