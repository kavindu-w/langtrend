#!/usr/bin/env bash
# Send the late digest for one past week, but only from published data.
#
# Usage: scripts/send_late_digest.sh END_DATE SITE_URL
#   END_DATE  YYYY-MM-DD, the Monday the week ends on (exclusive)
#   SITE_URL  live site base URL for the email's links
# Environment: DIGEST_MODE (draft|send|dry-run), BUTTONDOWN_API_KEY
#
# Used by deploy.yml and judge-catchup.yml's late-digest job. The caller's
# "previous week is fully judged" check ran on its own working copy, which
# can hold verdicts that never reached main (a failed commit or push). So
# this re-checks against the checkout it's given — main — and skips unless
# the week is fully judged there, then rebuilds that week's manifest from
# main's verdicts (never committed) so the email can't be built from a
# manifest older than them.
#
# Exit codes: 0 sent / skipped (already has a digest, or not judged on main
# yet — a later run retries), non-zero only when sending itself failed.
set -euo pipefail

end_date="$1"
site_url="$2"
mode="${DIGEST_MODE:-draft}"
start_date=$(python -c "import sys; from datetime import date, timedelta; print((date.fromisoformat(sys.argv[1]) - timedelta(days=7)).isoformat())" "$end_date")
raw="data/raw/extracted_papers_metadata/arxiv_papers_${start_date//-/}_to_${end_date//-/}.jsonl"

# The usual case — the week got its on-time digest — ends here, before any
# install or rebuild (this runs on most judge catch-ups). Standard library
# only. 4 = missing, carry on; anything else (Buttondown error) is a failure.
if [ "$mode" != "dry-run" ]; then
  set +e
  python scripts/send_digest.py --mode check --end-date "$end_date"
  has_digest=$?
  set -e
  if [ "$has_digest" = "0" ]; then
    echo "Week ending $end_date already has a digest — nothing to send."
    exit 0
  elif [ "$has_digest" != "4" ]; then
    exit "$has_digest"
  fi
fi

# judge_languages.py --check-only and build_manifest.py need only these —
# not the torch/docling stack in requirements.txt.
python -m pip install --quiet --disable-pip-version-check requests tqdm python-dotenv

set +e
python scripts/judge_languages.py --window-days 7 --end-date "$end_date" --check-only
judged=$?
set -e
if [ "$judged" != "0" ]; then
  echo "Week ending $end_date is not fully judged on this checkout of main (check exit $judged) — its verdicts" \
       "may not have been pushed yet. Skipping the late digest; a later run retries."
  exit 0
fi

python scripts/build_manifest.py --input "$raw" --window-days 7

python scripts/send_digest.py --mode "$mode" --late --end-date "$end_date" --site-url "$site_url"
