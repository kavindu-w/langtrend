#!/usr/bin/env python3
"""
Build this week's email digest and hand it to Buttondown.

Reads:
  - data/processed/langtrend_manifest_last_7_days.json  (or --manifest, or
    --end-date for a specific week's data/processed/weeks/<slug>/ manifest)

Modes:
  --mode dry-run  (default) print subject + body, or write them with --output; no network
  --mode draft    create a Buttondown *draft* to review and send by hand
  --mode send     create and send immediately
  --mode check    create nothing: exit 0 if the week's digest exists in
                  Buttondown (on-time or late, any status), 4 if it doesn't

draft/send look for an existing email for the week first and do nothing if
they find one, so it's safe to run after every deploy (the daily catch-up
deploys included) — each week gets at most one digest. The lookup is by
exact subject and covers both the on-time subject and the "(late)" one, so
deleting or renaming a week's draft in Buttondown makes the next deploy
recreate it; to skip a week, leave the draft unsent.

--late marks a digest sent after the following week had already begun (the
week's LLM checks finished too late for the on-time send): "(late)" subject
suffix plus a one-line note at the top. deploy.yml sends these for the
previous week only, once it's fully judged.

Environment:
  BUTTONDOWN_API_KEY   required for draft/send/check

Usage:
    python scripts/send_digest.py
    python scripts/send_digest.py --output /tmp/digest.md
    python scripts/send_digest.py --mode draft
    python scripts/send_digest.py --end-date 2026-11-23 --late --mode draft
    python scripts/send_digest.py --end-date 2026-11-23 --mode check
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from langtrend.buttondown import ButtondownClient, ButtondownError
from langtrend.digest import digest_subjects, extract_run_summary, render_digest, run_summary_for, run_summary_week

_PROJECT_ROOT = Path(__file__).parent.parent
DEFAULT_MANIFEST = _PROJECT_ROOT / "data" / "processed" / "langtrend_manifest_last_7_days.json"
DEFAULT_WEEKS_DIR = _PROJECT_ROOT / "data" / "processed" / "weeks"
DEFAULT_README = _PROJECT_ROOT / "README.md"
DEFAULT_SITE_URL = "https://kavindu-w.github.io/langtrend"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NO_KEY = 3  # not 2: argparse already exits 2 on bad arguments
EXIT_MISSING = 4  # --mode check: no digest for this week in Buttondown


def week_end(weeks_ago: int = 0, now: datetime | None = None) -> str:
    """End date (YYYY-MM-DD) of the week ``weeks_ago`` before the latest one.

    The latest week ends on the most recent Monday 00:00 UTC (today, on a
    Monday) — the same boundary the pipeline and judge_languages.py use.
    """
    now = now or datetime.now(timezone.utc)
    monday = (now - timedelta(days=now.weekday())).date()
    return (monday - timedelta(weeks=weeks_ago)).isoformat()


def week_manifest_path(end_date: str, window_days: int = 7, weeks_dir: Path = DEFAULT_WEEKS_DIR) -> Path:
    """The per-week manifest for the window ending ``end_date`` (YYYY-MM-DD, exclusive)."""
    end = datetime.strptime(end_date, "%Y-%m-%d")
    start = end - timedelta(days=window_days)
    return weeks_dir / f"{start:%Y%m%d}_to_{end:%Y%m%d}" / "langtrend_manifest.json"


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    source.add_argument("--end-date", metavar="YYYY-MM-DD",
                        help="use the manifest of the week ending on this date (a Monday) instead")
    parser.add_argument("--window-days", type=int, default=7, help="with --end-date: the week's length (default: 7)")
    parser.add_argument("--late", action="store_true",
                        help='send as a late digest: "(late)" subject suffix and a note at the top')
    parser.add_argument("--readme", type=Path, default=DEFAULT_README, help="source of the run-summary stats table")
    parser.add_argument("--site-url", default=DEFAULT_SITE_URL)
    parser.add_argument("--mode", choices=["dry-run", "draft", "send", "check"], default="dry-run")
    parser.add_argument("--output", type=Path, help="dry-run only: write the rendered digest here instead of stdout")
    parser.add_argument("--print-week-end", type=int, metavar="WEEKS_AGO",
                        help="just print the end date of the week WEEKS_AGO before the latest (for CI) and exit")
    args = parser.parse_args(argv)
    args.week = None
    if args.end_date:
        try:
            args.manifest = week_manifest_path(args.end_date, args.window_days)
        except ValueError:
            parser.error(f"--end-date {args.end_date!r} is not a YYYY-MM-DD date")
        end = datetime.strptime(args.end_date, "%Y-%m-%d").date()
        args.week = {"week_start": (end - timedelta(days=args.window_days)).isoformat(), "week_end": end.isoformat()}
    return args


def _client(client_factory):
    api_key = os.environ.get("BUTTONDOWN_API_KEY", "").strip()
    if not api_key:
        print("ERROR: BUTTONDOWN_API_KEY is not set", file=sys.stderr)
        return None
    return client_factory(api_key)


def run(args: argparse.Namespace, client_factory=ButtondownClient) -> int:
    if args.mode == "check" and getattr(args, "week", None):
        # The subjects depend only on the week's dates, so with --end-date the
        # check needs no manifest: one that's missing (and that
        # send_late_digest.sh would rebuild) mustn't block it.
        manifest = args.week
    else:
        try:
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        except FileNotFoundError:
            print(f"ERROR: no manifest at {args.manifest} — was this week ever fetched?", file=sys.stderr)
            return EXIT_ERROR
    if not manifest.get("week_start") or not manifest.get("week_end"):
        print(f"ERROR: {args.manifest} has no week_start/week_end", file=sys.stderr)
        return EXIT_ERROR

    if args.mode == "check":
        client = _client(client_factory)
        if client is None:
            return EXIT_NO_KEY
        try:
            existing = client.find_email_by_subjects(digest_subjects(manifest))
        except ButtondownError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_ERROR
        if existing:
            print(f"Digest exists ({existing.get('status', 'unknown status')}): {existing.get('subject')}")
            return EXIT_OK
        print(f"MISSING: no digest for {manifest['week_start']} – {manifest['week_end']} in Buttondown")
        return EXIT_MISSING

    try:
        run_summary = extract_run_summary(args.readme.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"WARNING: no run summary ({exc})", file=sys.stderr)
        run_summary = None
    if run_summary and run_summary_for(manifest, run_summary) is None:
        described = run_summary_week(run_summary)
        print(f"NOTE: omitting the run summary — it describes "
              f"{' – '.join(described) if described else 'an unknown week'}, not this digest's "
              f"{manifest['week_start']} – {manifest['week_end']}", file=sys.stderr)
        run_summary = None
    subject, body = render_digest(manifest, args.site_url, run_summary=run_summary, late=args.late)

    if args.mode == "dry-run":
        rendered = f"Subject: {subject}\n\n{body}"
        if args.output:
            args.output.write_text(rendered, encoding="utf-8")
            print(f"Wrote digest to {args.output}")
        else:
            print(rendered)
        return EXIT_OK

    # A week with no papers means the fetch failed (cs.CL is never empty);
    # emailing it would tell subscribers nothing happened.
    if not manifest.get("counts", {}).get("papers"):
        print(f"ERROR: {args.manifest} has 0 papers for {manifest['week_start']}–{manifest['week_end']}"
              " — refusing to create a digest for an empty week (failed fetch?)", file=sys.stderr)
        return EXIT_ERROR

    client = _client(client_factory)
    if client is None:
        return EXIT_NO_KEY
    try:
        # Both subjects: a week gets an on-time digest or a late one, never both.
        existing = client.find_email_by_subjects(digest_subjects(manifest))
        if existing:
            print(f"Digest already exists ({existing.get('status', 'unknown status')}): "
                  f"{existing.get('subject')} — skipping")
            return EXIT_OK
        created = client.create_email(subject, body, send=args.mode == "send")
    except ButtondownError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR

    action = "Queued for sending" if args.mode == "send" else "Created draft"
    print(f"{action}: {subject} (id={created.get('id', '?')})")
    return EXIT_OK


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.print_week_end is not None:
        print(week_end(args.print_week_end))
        return EXIT_OK
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
