#!/usr/bin/env python3
"""
Fetch arXiv paper metadata for a given time window and save as JSONL.

Defaults to the 7-day window ending last Monday at midnight UTC — designed to
run on Tuesday morning UTC, after arXiv's Monday 20:00 ET announcement (which
covers Fri–Mon submissions) has completed (~Tue 00:00 UTC). The query end is
extended +1 day internally to capture those Tuesday-published papers.

After fetching, papers announced this week but submitted earlier (moderation
holds, holiday delays) are appended too — see add_late_announced().

Usage:
    python scripts/fetch_arxiv_metadata.py
    python scripts/fetch_arxiv_metadata.py --window-days 30 --max-results 2000
    python scripts/fetch_arxiv_metadata.py --end-date 2026-05-25
    python scripts/fetch_arxiv_metadata.py --category "cat:cs.CL OR cat:cs.AI"
    python scripts/fetch_arxiv_metadata.py --end-date 2026-09-28 --add-late   # backfill an existing week
"""

import argparse
import json
import logging
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

import arxiv
import requests

sys.path.insert(0, str(Path(__file__).parent.parent))

from langtrend.html_processor import ARXIV_USER_AGENT

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

_DEFAULT_OUTPUT_DIR = Path(__file__).parent.parent / "data/raw/extracted_papers_metadata"
_OAI_BASE_URL = "https://oaipmh.arxiv.org/oai"
_OAI_USER_AGENT = "LangTrendBot (automated research tool; https://github.com/kavindu-w/langtrend; akwarnakulasuriya@gmail.com; supports OAI-PMH)"
_ARXIV_DIRECT_HEADERS = {
    "User-Agent": ARXIV_USER_AGENT,
    "Accept": "application/atom+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
}
_OAI_HEADERS = {
    "User-Agent": _OAI_USER_AGENT,
    "Accept": "application/xml,text/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
}
_ARXIV_DIRECT_BASE_URL = "https://export.arxiv.org/api/query"
_ARXIV_DIRECT_PAGE_SIZE = 500
_ARXIV_DIRECT_DELAY_SECONDS = 5.0
_ARXIV_DIRECT_TIMEOUT = 60
_ARXIV_CLIENT_PAGE_SIZE = 500
_ARXIV_CLIENT_DELAY_SECONDS = 10.0
_ARXIV_CLIENT_NUM_RETRIES = 0
_FETCH_ATTEMPTS = 3
_FETCH_BACKOFF_SECONDS = 600
_OAI_REQUEST_TIMEOUT = 120
_OAI_DELAY_SECONDS = 3.0
_OAI_CREATED_WINDOW_BUFFER_DAYS = 2


class ArxivFetchError(RuntimeError):
    """The fetch has no complete result: every source failed, or the OAI-PMH
    fallback stopped partway (HTTP error, OAI protocol error, unparseable page).

    Distinct from a complete fetch that found 0 papers. Saving an empty or
    truncated week file would let the pipeline treat the week as fetched (a
    non-empty file is never re-fetched) and publish or email it as if it were
    real, so the fetch fails instead and leaves no file, keeping it retryable.
    """


def _is_transient_arxiv_error(error: arxiv.HTTPError) -> bool:
    message = str(error)
    return any(code in message for code in ("HTTP 429", "HTTP 503", "HTTP 502", "HTTP 504"))


def _extract_category_tokens(category_query: str) -> list[str]:
    return sorted({match.group(1) for match in re.finditer(r"cat:([A-Za-z0-9.+\-]+)", category_query)})


def _category_token_to_oai_set_spec(category_token: str) -> str:
    parts = category_token.split(".", 1)
    archive = parts[0]
    if len(parts) == 1:
        return archive
    return f"{archive}:{archive}:{parts[1]}"


def _parse_oai_date(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _parse_resumption_token(xml_content: bytes | str) -> str | None:
    root = ET.fromstring(xml_content)
    ns = {"oai": "http://www.openarchives.org/OAI/2.0/"}
    token_node = root.find(".//oai:resumptionToken", ns)
    if token_node is None or not token_node.text:
        return None
    token = token_node.text.strip()
    return token or None


def _oai_text(parent: ET.Element | None, path: str, namespaces: dict[str, str]) -> str:
    if parent is None:
        return ""
    node = parent.find(path, namespaces)
    return (node.text or "").strip() if node is not None and node.text else ""


def _parse_oai_record(record: ET.Element) -> dict | None:
    ns = {
        "oai": "http://www.openarchives.org/OAI/2.0/",
        "arxiv": "http://arxiv.org/OAI/arXiv/",
    }
    header = record.find("oai:header", ns)
    metadata = record.find("oai:metadata", ns)
    arxiv_meta = metadata.find("arxiv:arXiv", ns) if metadata is not None else None
    if arxiv_meta is None:
        return None

    created = _oai_text(arxiv_meta, "arxiv:created", ns)
    updated = _oai_text(arxiv_meta, "arxiv:updated", ns) or created
    authors: list[str] = []
    for author in arxiv_meta.findall("arxiv:authors/arxiv:author", ns):
        forenames = _oai_text(author, "arxiv:forenames", ns)
        keyname = _oai_text(author, "arxiv:keyname", ns)
        name = " ".join(part for part in (forenames, keyname) if part)
        if name:
            authors.append(name)

    paper_id = _oai_text(arxiv_meta, "arxiv:id", ns)
    if not paper_id and header is not None:
        identifier = _oai_text(header, "oai:identifier", ns)
        paper_id = identifier.rsplit(":", 1)[-1]

    return {
        "id": f"https://arxiv.org/abs/{paper_id}" if paper_id else _oai_text(header, "oai:identifier", ns),
        "title": _oai_text(arxiv_meta, "arxiv:title", ns),
        "abstract": _oai_text(arxiv_meta, "arxiv:abstract", ns),
        "authors": authors,
        "published": f"{created}T00:00:00" if created else "",
        "updated": f"{updated}T00:00:00" if updated and len(updated) == 10 else updated,
        "categories": _oai_text(arxiv_meta, "arxiv:categories", ns).split(),
        "pdf_url": f"https://arxiv.org/pdf/{paper_id}.pdf" if paper_id else "",
        "created": created,
    }


def _fetch_oai_records(category_query: str, end_date: datetime, window_days: int) -> list[dict]:
    start_date = end_date - timedelta(days=window_days + _OAI_CREATED_WINDOW_BUFFER_DAYS)
    start_str = start_date.strftime("%Y-%m-%d")
    # OAI-PMH `until` is exclusive for same-day datestamps — papers submitted on the
    # last weekend (Sat/Sun) are announced on end_date Monday and get datestamp=end_date,
    # so extend by 1 day to include them.
    oai_end_date = end_date + timedelta(days=1)
    end_str = oai_end_date.strftime("%Y-%m-%d")
    category_tokens = _extract_category_tokens(category_query)
    set_specs = [_category_token_to_oai_set_spec(token) for token in category_tokens] or [None]

    log.info("OAI-PMH harvest: %s → %s  set(s)=%s", start_str, end_str,
             [s for s in set_specs if s])

    headers = _OAI_HEADERS

    records_by_id: dict[str, dict] = {}
    for set_spec in set_specs:
        params = {
            "verb": "ListRecords",
            "metadataPrefix": "arXiv",
            "from": start_str,
            "until": end_str,
        }
        if set_spec:
            params["set"] = set_spec

        page = 0
        url = _OAI_BASE_URL
        current_params = params
        while url:
            try:
                page += 1
                log.info("  OAI page %d (records so far: %d)", page, len(records_by_id))
                response = requests.get(url, params=current_params, headers=headers, timeout=_OAI_REQUEST_TIMEOUT)
                if response.status_code == 200:
                    try:
                        root = ET.fromstring(response.content)
                    except ET.ParseError as exc:
                        raise ArxivFetchError(
                            f"OAI-PMH page {page} (set={set_spec}) returned unparseable XML: {exc}"
                        ) from exc
                    ns = {"oai": "http://www.openarchives.org/OAI/2.0/"}
                    # Well-formed but not OAI (e.g. an XHTML maintenance page
                    # served as 200) would otherwise read as a last page with
                    # no records and no token, silently ending the harvest.
                    if root.tag != f"{{{ns['oai']}}}OAI-PMH":
                        raise ArxivFetchError(
                            f"OAI-PMH page {page} (set={set_spec}) is not an OAI-PMH response "
                            f"(root element {root.tag!r})"
                        )
                    # OAI-PMH reports protocol errors (badResumptionToken,
                    # badArgument, …) inside a 200 response. noRecordsMatch is
                    # the one legitimate "this set is empty" answer; anything
                    # else means the harvest didn't complete.
                    errors = [(e.get("code", "unknown"), (e.text or "").strip())
                              for e in root.findall("oai:error", ns)]
                    if errors:
                        if all(code == "noRecordsMatch" for code, _ in errors):
                            log.info("  OAI page %d: noRecordsMatch for set=%s", page, set_spec)
                            url = None
                            continue
                        detail = "; ".join(f"{code}: {text}" if text else code for code, text in errors)
                        raise ArxivFetchError(f"OAI-PMH page {page} (set={set_spec}) error: {detail}")
                    list_records = root.find("oai:ListRecords", ns)
                    if list_records is None:
                        raise ArxivFetchError(
                            f"OAI-PMH page {page} (set={set_spec}) has neither <ListRecords> nor <error>"
                        )
                    page_added = 0
                    for record in list_records.findall("oai:record", ns):
                        parsed = _parse_oai_record(record)
                        if not parsed:
                            continue
                        created = _parse_oai_date(parsed.get("created"))
                        # end_date is exclusive: papers created on end_date belong to the next window
                        if created is None or not (end_date - timedelta(days=window_days) <= created < end_date):
                            continue
                        paper_id = parsed["id"]
                        # Reject cross-listed papers: OAI sets <created> to the cross-listing
                        # date rather than the original submission date, so the created filter
                        # above passes them. Guard by checking the YYMM prefix in the paper ID
                        # against the window's month range.
                        id_match = re.search(r"(\d{2})(\d{2})\.\d+", paper_id)
                        if id_match:
                            id_year = 2000 + int(id_match.group(1))
                            id_month = int(id_match.group(2))
                            id_month_start = datetime(id_year, id_month, 1)
                            window_start = end_date - timedelta(days=window_days)
                            window_month_start = datetime(window_start.year, window_start.month, 1)
                            window_month_end = datetime(end_date.year, end_date.month, 1)
                            if not (window_month_start <= id_month_start <= window_month_end):
                                continue
                        if paper_id and paper_id not in records_by_id:
                            records_by_id[paper_id] = parsed
                            page_added += 1
                    log.info("  OAI page %d: +%d new records", page, page_added)

                    token = _parse_resumption_token(response.content)
                    if token:
                        current_params = {"verb": "ListRecords", "resumptionToken": token}
                        url = _OAI_BASE_URL
                    else:
                        url = None
                elif response.status_code == 429:
                    wait_time = int(response.headers.get("Retry-After", 60))
                    log.warning("OAI-PMH 429 Too Many Requests; retrying in %ds", wait_time)
                    time.sleep(wait_time)
                else:
                    # Fail the whole harvest, even with records already in hand:
                    # a truncated week saved as non-empty is never re-fetched.
                    log.error("OAI-PMH error: HTTP %d", response.status_code)
                    raise ArxivFetchError(
                        f"OAI-PMH page {page} (set={set_spec}) failed with HTTP {response.status_code}"
                        f" after {len(records_by_id)} record(s) — harvest incomplete"
                    )
            except requests.exceptions.RequestException as exc:
                log.error("OAI-PMH request failed: %s", exc)
                time.sleep(60)
                continue

    log.info("OAI-PMH harvest complete: %d records", len(records_by_id))
    return list(records_by_id.values())


_ATOM = "http://www.w3.org/2005/Atom"


def _parse_atom_entries(root: ET.Element) -> list[dict]:
    """Paper dicts from an arXiv Atom API response."""

    def _text(el: ET.Element, tag: str) -> str:
        node = el.find(f"{{{_ATOM}}}{tag}")
        return (node.text or "").strip() if node is not None else ""

    papers = []
    for entry in root.findall(f"{{{_ATOM}}}entry"):
        authors = [_text(author, "name") for author in entry.findall(f"{{{_ATOM}}}author")]
        categories = [
            cat.get("term", "")
            for cat in entry.findall(f"{{{_ATOM}}}category")
            if cat.get("term")
        ]
        pdf_url = next(
            (lnk.get("href", "") for lnk in entry.findall(f"{{{_ATOM}}}link")
             if lnk.get("type") == "application/pdf"),
            "",
        )
        papers.append({
            "id": _text(entry, "id"),
            "title": _text(entry, "title"),
            "abstract": _text(entry, "summary"),
            "authors": authors,
            "published": _text(entry, "published"),
            "updated": _text(entry, "updated"),
            "categories": categories,
            "pdf_url": pdf_url,
            "_fetch_source": "arxiv_direct",
        })
    return papers


def _fetch_arxiv_direct(query: str, max_results: int) -> list[dict]:
    """Fetch papers directly from the arXiv Atom API using requests, paginating until max_results."""
    OPENSEARCH = "http://a9.com/-/spec/opensearch/1.1/"

    papers: list[dict] = []
    start = 0
    total_available = max_results
    total_reported = False

    while start < min(max_results, total_available):
        page_size = min(_ARXIV_DIRECT_PAGE_SIZE, max_results - start)
        params = {
            "search_query": query,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
            "start": start,
            "max_results": page_size,
        }
        log.info("  arXiv direct: start=%d page_size=%d", start, page_size)
        resp = requests.get(
            _ARXIV_DIRECT_BASE_URL, params=params, headers=_ARXIV_DIRECT_HEADERS, timeout=_ARXIV_DIRECT_TIMEOUT
        )
        resp.raise_for_status()

        root = ET.fromstring(resp.content)

        if start == 0:
            total_node = root.find(f"{{{OPENSEARCH}}}totalResults")
            if total_node is not None and total_node.text:
                total_available = int(total_node.text)
                total_reported = True
                log.info("  arXiv direct: totalResults=%d", total_available)

        entries = _parse_atom_entries(root)
        if not entries:
            break
        papers.extend(entries)

        start += len(entries)
        if len(entries) < page_size:
            break
        if start < min(max_results, total_available):
            time.sleep(_ARXIV_DIRECT_DELAY_SECONDS)

    # The API intermittently serves an empty or short page mid-pagination;
    # stopping there would return a truncated week as if it were complete.
    expected = min(max_results, total_available)
    if total_reported and len(papers) < expected:
        raise ArxivFetchError(
            f"arXiv direct API stopped at {len(papers)} of {expected} result(s) (empty/short page)"
        )
    return papers


# ---------------------------------------------------------------------------
# Late-announced papers
#
# Every fetch path above selects a week's papers by *submission* date, but a
# paper only becomes public — with HTML/PDF to scan — when arXiv *announces*
# it, which can be days to months later (moderation holds, holidays). Such a
# paper is never in its submission week's file (not public yet when that week
# was fetched) nor in its announcement week's (submitted too early), so it
# was silently lost — ~10% of cs.CL in 2026.
#
# arXiv assigns IDs at announcement, in order, so a week's announcements are a
# contiguous ID range. add_late_announced() files each missed paper under the
# week whose range holds its ID: it lists cs.CL's IDs for the range from
# arXiv's monthly listing (cross-lists included, like the weekly fetch), and
# appends whichever no week has yet. Ranges tile: each starts right after the
# previous week's, so a paper on a boundary isn't lost either.
# ---------------------------------------------------------------------------

_LISTING_URL = "https://arxiv.org/list/{category}/{month}"
_LISTING_PAGE_SIZE = 2000  # arXiv's maximum `show`
# arxiv.org/robots.txt allows /list with Crawl-delay: 15 (export.arxiv.org
# disallows crawling entirely, so the listing pages have to come from here).
_LISTING_DELAY_SECONDS = 15.0
_LISTING_TIMEOUT = 120
_LISTING_TOTAL_RE = re.compile(r"Total of ([\d,]+) entries")
# The listing's per-paper Abstract link; abstracts/comments also mention other
# papers' IDs, so a bare ID pattern would over-match.
_LISTING_ENTRY_RE = re.compile(r'title="Abstract" id="(\d{4}\.\d{4,5})"')
_ID_KEY_RE = re.compile(r"(\d{4})\.(\d{4,5})")
_WEEK_FILE_RE = re.compile(r"arxiv_papers_(\d{8})_to_(\d{8})\.jsonl$")
_ID_LIST_BATCH = 100
_LATE_RETRY_STATUSES = (403, 429, 500, 502, 503, 504)
_LATE_RETRY_BACKOFF_SECONDS = 60
# A week's own papers are rarely more than a few hundred IDs apart (a holiday
# batch ~1.5k); a bigger jump means papers filed under their submission week
# by a retroactive fetch — they belong to a later week's range, not this one's.
_RANGE_GAP_LIMIT = 3000
_ABOVE_RANGE_LIMIT = 400
# Marker the CI fetch step greps for to push a notification.
LATE_FAILURE_MARKER = "ERROR: late-announced step failed"

IdKey = tuple[int, int]


def _id_key(arxiv_id: str) -> IdKey:
    """(YYMM, sequence) for an ID or abs URL, version ignored — sorts in announcement order."""
    m = _ID_KEY_RE.search(arxiv_id)
    if not m:
        raise ValueError(f"not an arXiv ID: {arxiv_id!r}")
    return int(m.group(1)), int(m.group(2))


def _format_id(key: IdKey) -> str:
    return f"{key[0]:04d}.{key[1]:05d}"


def _months_between(lo: IdKey, hi: IdKey) -> list[str]:
    """Listing months ('2026-09') whose IDs can fall in lo..hi."""
    months = []
    year, month = 2000 + lo[0] // 100, lo[0] % 100
    while (year % 100) * 100 + month <= hi[0]:
        months.append(f"{year}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def _main_block_top(keys: list[IdKey]) -> IdKey:
    """Highest ID of the week's main run of IDs, ignoring outliers past a big gap.

    Only a same-month gap can be measured (month sizes vary), so an outlier in
    the following month isn't split off here; for every week but the latest,
    _week_id_ranges caps the top at the next week's start, which covers that.
    """
    keys = sorted(keys)
    blocks, current = [], [keys[0]]
    for prev, key in zip(keys, keys[1:]):
        same_month_gap = key[0] == prev[0] and key[1] - prev[1] > _RANGE_GAP_LIMIT
        skips_a_month = key[0] != prev[0] and key[0] - prev[0] not in (1, 89)  # 89: Dec → Jan
        if same_month_gap or skips_a_month:
            blocks.append(current)
            current = []
        current.append(key)
    blocks.append(current)
    return max(blocks, key=len)[-1]


class _Week:
    def __init__(self, end: datetime, path: Path, regular: set[IdKey], late: set[IdKey]):
        self.end, self.path, self.regular, self.late = end, path, regular, late


def _load_weeks(output_dir: Path, window_days: int = 7) -> list[_Week]:
    """Every weekly file with the same window length, oldest first.

    `regular` = the week's own fetch; `late` = rows a previous late step
    appended. Ranges are built from `regular` only, so appending never moves
    a boundary.
    """
    weeks = []
    for path in output_dir.glob("arxiv_papers_*.jsonl"):
        m = _WEEK_FILE_RE.search(path.name)
        if not m:
            continue
        start, end = (datetime.strptime(d, "%Y%m%d") for d in m.groups())
        if (end - start).days != window_days:
            continue
        regular, late = set(), set()
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                row = json.loads(line)
                try:
                    key = _id_key(str(row.get("id", "")))
                except ValueError:
                    log.warning("Late-announced: %s has a row without an arXiv ID — ignored", path.name)
                    continue
                (late if row.get("_late_announced") else regular).add(key)
        weeks.append(_Week(end, path, regular, late))
    return sorted(weeks, key=lambda w: w.end)


def _week_id_ranges(weeks: list[_Week]) -> dict[Path, tuple[IdKey, IdKey]]:
    """Each week's announced-ID range as (exclusive low, inclusive high).

    A week's range ends at the top of its main run of IDs, or just before the
    next week's first ID if that's lower. The next week's first ID is a hard
    limit: its papers were submitted after this window, so nothing from them
    on was announced in it — that's what keeps the early, retroactively
    fetched weeks (whose papers spill into later weeks' IDs) from swallowing
    their successors. Using the own top otherwise (not just the next start)
    keeps a batch announced late, with no regular papers of its own — the
    Labor Day batch — in the week it was actually announced. Highs never go
    backwards, so ranges tile without overlap.
    """
    weeks = [w for w in weeks if w.regular]
    ranges = {}
    prev_hi = None
    for i, week in enumerate(weeks):
        hi = _main_block_top(list(week.regular))
        if i + 1 < len(weeks):
            next_first = min(weeks[i + 1].regular)
            hi = min(hi, (next_first[0], next_first[1] - 1))
        if prev_hi is None:
            first = min(week.regular)
            prev_hi = (first[0], first[1] - 1)
        hi = max(hi, prev_hi)
        ranges[week.path] = (prev_hi, hi)
        prev_hi = hi
    return ranges


def _get_with_retry(get, sleep, url: str, delay: float, **kwargs):
    """GET after `delay`, retrying throttling/5xx/network errors with backoff; raises on the last failure."""
    for attempt in range(1, _FETCH_ATTEMPTS + 1):
        sleep(delay)
        try:
            resp = get(url, **kwargs)
        except requests.exceptions.RequestException as err:
            if attempt == _FETCH_ATTEMPTS:
                raise
            log.warning("GET %s failed (%s); retrying (attempt %d/%d)", url, err, attempt, _FETCH_ATTEMPTS)
        else:
            if resp.status_code not in _LATE_RETRY_STATUSES or attempt == _FETCH_ATTEMPTS:
                resp.raise_for_status()
                return resp
            log.warning("GET %s -> HTTP %d; retrying (attempt %d/%d)", url, resp.status_code, attempt, _FETCH_ATTEMPTS)
        sleep(_LATE_RETRY_BACKOFF_SECONDS * attempt)


def _fetch_listing_ids(month: str, category: str = "cs.CL", get=requests.get, sleep=time.sleep) -> set[IdKey]:
    """Every ID in arXiv's listing of `category` for one month (cross-lists included)."""
    ids: set[IdKey] = set()
    skip = 0
    while True:
        resp = _get_with_retry(get, sleep, _LISTING_URL.format(category=category, month=month),
                               _LISTING_DELAY_SECONDS,
                               params={"skip": skip, "show": _LISTING_PAGE_SIZE},
                               headers={"User-Agent": _OAI_USER_AGENT}, timeout=_LISTING_TIMEOUT)
        page = [_id_key(i) for i in _LISTING_ENTRY_RE.findall(resp.text)]
        total_m = _LISTING_TOTAL_RE.search(resp.text)
        ids.update(page)
        skip += _LISTING_PAGE_SIZE
        if not page or not total_m or skip >= int(total_m.group(1).replace(",", "")):
            break
    if total_m and len(ids) != int(total_m.group(1).replace(",", "")):
        log.warning("%s %s listing says %s entries, parsed %d", category, month, total_m.group(1), len(ids))
    return ids


def _fetch_arxiv_by_ids(ids: list[str], get=requests.get, sleep=time.sleep) -> list[dict]:
    """Paper dicts for specific IDs via the Atom API's id_list, in batches.

    IDs the API can't resolve come back as an error entry, not a paper; those
    are dropped. If a batch still fails after its retries (the API throttles
    per IP), this and every later batch come from OAI-PMH instead
    (_fetch_oai_by_ids). So do IDs a successful response simply left out —
    a batch announced minutes ago may not be in the search index yet, which
    is exactly when the newest week's boundary-batch repair runs.
    """
    papers = []
    use_oai = False
    for i in range(0, len(ids), _ID_LIST_BATCH):
        batch = ids[i:i + _ID_LIST_BATCH]
        if not use_oai:
            try:
                resp = _get_with_retry(get, sleep, _ARXIV_DIRECT_BASE_URL, _ARXIV_DIRECT_DELAY_SECONDS,
                                       params={"id_list": ",".join(batch), "max_results": len(batch)},
                                       headers=_ARXIV_DIRECT_HEADERS, timeout=_ARXIV_DIRECT_TIMEOUT)
            except requests.exceptions.RequestException as err:
                # The search API throttles per IP (429s that outlast any backoff);
                # OAI-PMH is a separate service, so finish the run there.
                log.warning("arXiv id_list unavailable (%s); fetching the remaining %d paper(s) via OAI-PMH",
                            err, len(ids) - i)
                use_oai = True
            else:
                found = [p for p in _parse_atom_entries(ET.fromstring(resp.content))
                         if "/abs/" in p["id"] and _ID_KEY_RE.search(p["id"])]
                papers.extend(found)
                got = {_id_key(p["id"]) for p in found}
                missing = [arxiv_id for arxiv_id in batch if _id_key(arxiv_id) not in got]
                if missing:
                    log.info("arXiv id_list left out %d of %d ID(s); trying OAI-PMH for them", len(missing), len(batch))
                    papers.extend(_fetch_oai_by_ids(missing, get=get, sleep=sleep))
                continue
        papers.extend(_fetch_oai_by_ids(batch, get=get, sleep=sleep))
    return papers


def _fetch_oai_by_ids(ids: list[str], get=requests.get, sleep=time.sleep) -> list[dict]:
    """Paper dicts for specific IDs via OAI-PMH GetRecord, one request each.

    Unknown IDs are skipped, and so is an ID that still fails after its
    retries — nothing is written until the whole run ends, so one bad request
    mustn't discard the rest. add_late_announced reports any shortfall with
    the failure marker, since nothing retries it automatically.
    Rows carry OAI's `created` (v1 submission date) as `published`, and an ID
    without a version suffix (OAI doesn't say which version is current).
    """
    ns = {"oai": "http://www.openarchives.org/OAI/2.0/"}
    papers = []
    for arxiv_id in ids:
        try:
            resp = _get_with_retry(get, sleep, _OAI_BASE_URL, _OAI_DELAY_SECONDS,
                                   params={"verb": "GetRecord", "identifier": f"oai:arXiv.org:{arxiv_id}",
                                           "metadataPrefix": "arXiv"},
                                   headers=_OAI_HEADERS, timeout=_OAI_REQUEST_TIMEOUT)
            root = ET.fromstring(resp.content)
        except (requests.exceptions.RequestException, ET.ParseError) as err:
            log.warning("OAI-PMH GetRecord %s failed (%s) — skipped; reported below", arxiv_id, err)
            continue
        record = root.find(".//oai:record", ns)
        parsed = _parse_oai_record(record) if record is not None else None
        if parsed:
            parsed["_fetch_source"] = "oai_pmh"
            papers.append(parsed)
    return papers


def add_late_announced(week_path: Path, output_dir: Path | None = None, categories: tuple[str, ...] = ("cs.CL",),
                       window_days: int = 7, listing_fetcher=_fetch_listing_ids,
                       metadata_fetcher=_fetch_arxiv_by_ids, listing_cache: dict | None = None,
                       claim_boundary_batch: bool = False) -> int:
    """Append to week_path the papers announced in its ID range that no week has. Returns how many.

    A listed paper in this range but submitted on/after the window's end came
    out in the boundary batch; it's left to the next week. That week claims it
    — its regular fetch (by submission date) usually has it already, and if
    not, its own late step does: besides its own range, each week also takes
    papers from the previous week's range that were submitted inside its
    window. So every paper has exactly one owner, whichever week runs first.

    With claim_boundary_batch (only right after the week's first regular
    fetch, and only for the newest week), it also takes listed papers *above* its
    range that were submitted inside its window: its own weekend batch,
    announced Monday night, which the search API sometimes hasn't returned
    yet when the Tuesday fetch runs (5–12 Oct 2026 missed 134 that way; the
    next week's late step then filed them under 12–19 Oct). Tying it to the
    fetch run is the cutoff: it claims what was announced by then, before the
    week's digest is built. A batch announced later — a holiday batch out on
    Tuesday evening — is left to the next week, under the week it was
    announced in, so its papers still reach a digest. A later --add-late run
    never claims above its range, so placement doesn't depend on run timing.
    """
    output_dir = output_dir or week_path.parent
    weeks = _load_weeks(output_dir, window_days)
    ranges = _week_id_ranges(weeks)
    if week_path not in ranges:
        log.warning("Late-announced: %s isn't a non-empty %d-day weekly file — skipping", week_path.name, window_days)
        return 0
    lo, hi = ranges[week_path]
    end_date = next(w.end for w in weeks if w.path == week_path)
    start_date = end_date - timedelta(days=window_days)
    ordered = [w.path for w in weeks if w.path in ranges]
    index = ordered.index(week_path)
    prev_lo = ranges[ordered[index - 1]][0] if index else lo
    is_newest = claim_boundary_batch and index == len(ordered) - 1
    have = set().union(*(w.regular | w.late for w in weeks))

    # Listing months: the previous range through this one, plus — for the
    # newest week — the month after, where its boundary batch may have landed.
    top = hi
    if is_newest:
        year, month = 2000 + hi[0] // 100, hi[0] % 100
        nxt = (year % 100 + (month == 12)) * 100 + (1 if month == 12 else month + 1)
        now = datetime.now(timezone.utc)
        if nxt <= (now.year % 100) * 100 + now.month:
            top = (nxt, 0)
    cache = listing_cache if listing_cache is not None else {}
    listed: set[IdKey] = set()
    for category in categories:
        for month in _months_between((prev_lo[0], prev_lo[1] + 1), top):
            if (category, month) not in cache:
                cache[(category, month)] = listing_fetcher(month, category)
            listed |= cache[(category, month)]
    own = {k for k in listed if lo < k <= hi and k not in have}
    from_prev = {k for k in listed if prev_lo < k <= lo and k not in have}
    # The missed batch is the first announcement after the week (~150–300 cs.CL
    # papers incl. cross-lists); cap it so a run days later doesn't fetch
    # metadata for everything announced since.
    above_all = sorted(k for k in listed if k > hi) if is_newest else []
    if len(above_all) > _ABOVE_RANGE_LIMIT:
        log.warning("Late-announced: %d listed papers above this week's range; checking only the first %d — "
                    "any of this week's own papers past that land in the next week instead",
                    len(above_all), _ABOVE_RANGE_LIMIT)
    above = set(above_all[:_ABOVE_RANGE_LIMIT]) - have
    candidates = sorted(own | from_prev | above)
    log.info("Late-announced: ID range %s – %s, %d listed paper(s) not yet in any week "
             "(+%d from the previous range, +%d announced after this week's fetch)",
             _format_id((lo[0], lo[1] + 1)), _format_id(hi), len(own), len(from_prev), len(above))
    if not candidates:
        return 0

    found = metadata_fetcher([_format_id(k) for k in candidates])
    returned = {_id_key(p["id"]) for p in found}
    # Above-range IDs are mostly next week's Monday-morning submissions, which
    # this week skips anyway — and without metadata there's no date to tell.
    # Missing ones only get a warning; the alert counts this week's own range.
    unfetched = [_format_id(k) for k in candidates if k not in returned and k not in above]
    unfetched_above = [_format_id(k) for k in candidates if k not in returned and k in above]
    late, after_window = [], []
    for paper in found:
        published = _parse_oai_date(paper.get("published", "")[:10])
        if published is None:
            continue
        key = _id_key(paper["id"])
        if key in from_prev or key in above:
            # Previous week left it as submitted after its window, or it's our
            # own boundary batch the regular fetch missed: ours only if
            # submitted inside our window.
            if not start_date <= published < end_date:
                continue
        elif published >= end_date:
            after_window.append(paper["id"])
            continue
        paper["_late_announced"] = True
        late.append(paper)
    if after_window:
        log.info("Late-announced: %d submitted after this window, left to the next week: %s",
                 len(after_window), ", ".join(after_window))

    with week_path.open("a", encoding="utf-8") as fp:
        for paper in late:
            fp.write(json.dumps(paper, ensure_ascii=False) + "\n")
    log.info("Late-announced: appended %d paper(s) to %s", len(late), week_path.name)
    if unfetched_above:
        if _weekend_missing(week_path, end_date):
            # The regular fetch has nothing from the window's last two days —
            # the signature of a missed weekend batch, which these papers
            # probably are. Not an alert: nothing can claim them for this week
            # any more (--add-late never claims above the range), and next
            # week filing them under itself is the intended fallback.
            log.warning("Late-announced: no papers from this week's last two days, and %d paper(s) above its range "
                        "couldn't be fetched — likely its weekend batch; next week will file them: %s",
                        len(unfetched_above), ", ".join(unfetched_above[:20]))
        else:
            log.warning("Late-announced: no metadata for %d paper(s) above this week's range (probably next week's): %s",
                        len(unfetched_above), ", ".join(unfetched_above[:20]))
    if unfetched:
        # Nothing later covers this week's range, so say so loudly: CI greps
        # this marker and pushes a notification to rerun --add-late.
        log.error("%s — no metadata for %d of %d listed paper(s) from either the search API or OAI-PMH: %s",
                  LATE_FAILURE_MARKER, len(unfetched), len(candidates), ", ".join(unfetched[:20]))
    return len(late)


def _weekend_missing(week_path: Path, end_date: datetime) -> bool:
    """True if the week's regular rows have no paper submitted on its last two days.

    Every normal week has dozens on its Saturday and Sunday (28 Sep–5 Oct: 52
    and 67); 5–12 Oct had none on 10–11 Oct when its weekend batch was missed.
    """
    last_two = {(end_date - timedelta(days=d)).strftime("%Y-%m-%d") for d in (1, 2)}
    with week_path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            if not row.get("_late_announced") and str(row.get("published", ""))[:10] in last_two:
                return False
    return True


def _drop_papers_in_other_weeks(papers: list[dict], output_dir: Path, output_path: Path,
                                window_days: int) -> list[dict]:
    """Papers not already in another weekly file, so a re-fetch can't duplicate them."""
    others = set()
    for week in _load_weeks(output_dir, window_days):
        if week.path != output_path:
            others |= week.regular | week.late
    if not others:
        return papers
    kept = []
    for paper in papers:
        try:
            key = _id_key(str(paper.get("id", "")))
        except ValueError:
            kept.append(paper)
            continue
        if key not in others:
            kept.append(paper)
    if len(kept) < len(papers):
        # A re-fetch of an old week expects a few (its held papers); a fresh
        # weekly fetch normally drops none, so make any drop visible.
        log.warning("Dropped %d paper(s) already filed under another week", len(papers) - len(kept))
    return kept


def _last_monday_midnight() -> datetime:
    """Return the most recent Monday 00:00 UTC (treating today as Tuesday or later).

    Run this on Tuesday morning UTC: 'last Monday' then resolves to yesterday,
    giving a Mon-Mon window. By Tuesday morning, arXiv has finished its Monday
    20:00 ET announcement (Fri–Mon submissions), so the week is complete.
    """
    today = datetime.now(timezone.utc)
    days_since_monday = today.weekday()  # Mon=0, Tue=1, ...
    monday = today - timedelta(days=days_since_monday)
    return monday.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)


def fetch_and_save(
    end_date: datetime,
    window_days: int,
    max_results: int,
    category_query: str,
    output_dir: Path,
    oai_only: bool = False,
) -> Path:
    start_date = end_date - timedelta(days=window_days)
    start_str = start_date.strftime("%Y%m%d%H%M")
    end_str = end_date.strftime("%Y%m%d%H%M")

    log.info("Window:      %s → %s", start_date.strftime("%Y-%m-%d"), end_date.strftime("%Y-%m-%d"))

    paper_dicts: list[dict] = []
    fetch_source = "arxiv_direct"
    last_error: Exception | None = None

    query = f"{category_query} AND submittedDate:[{start_str} TO {end_str}]"
    log.info("Query:       %s", query)

    if oai_only:
        log.info("--oai-only: skipping arXiv API")
        last_error = Exception("oai_only")
    else:
        # --- Primary: direct requests to arXiv Atom API ---
        log.info("Max results: %d  page_size=%d  delay=%.1fs",
                 max_results, _ARXIV_DIRECT_PAGE_SIZE, _ARXIV_DIRECT_DELAY_SECONDS)
        for attempt in range(1, _FETCH_ATTEMPTS + 1):
            log.info("arXiv direct API attempt %d/%d …", attempt, _FETCH_ATTEMPTS)
            try:
                paper_dicts = _fetch_arxiv_direct(query, max_results)
                log.info("arXiv direct API returned %d results", len(paper_dicts))
                last_error = None
                fetch_source = "arxiv_direct"
                break
            except requests.HTTPError as err:
                last_error = err
                is_transient = err.response is not None and err.response.status_code in (429, 502, 503, 504)
                log.warning("arXiv direct error (attempt %d/%d): %s  [transient=%s]",
                            attempt, _FETCH_ATTEMPTS, err, is_transient)
                if not is_transient or attempt == _FETCH_ATTEMPTS:
                    log.error("Giving up on arXiv direct API after %d attempt(s)", attempt)
                    break
                wait_seconds = _FETCH_BACKOFF_SECONDS * attempt
                log.info("Retrying in %ds …", wait_seconds)
                time.sleep(wait_seconds)
            except Exception as err:
                last_error = err
                log.error("Unexpected error on direct API attempt %d/%d: %s: %s",
                          attempt, _FETCH_ATTEMPTS, type(err).__name__, err)
                break

        # --- Fallback 1: arxiv Python package ---
        if last_error is not None:
            log.warning("arXiv direct API failed; trying arxiv Python package …")
            fetch_source = "arxiv_api"
            search = arxiv.Search(
                query=query,
                max_results=max_results,
                sort_by=arxiv.SortCriterion.SubmittedDate,
            )
            client = arxiv.Client(
                page_size=_ARXIV_CLIENT_PAGE_SIZE,
                delay_seconds=_ARXIV_CLIENT_DELAY_SECONDS,
                num_retries=_ARXIV_CLIENT_NUM_RETRIES,
            )
            client._session.headers.update(_ARXIV_DIRECT_HEADERS)
            for attempt in range(1, _FETCH_ATTEMPTS + 1):
                log.info("arxiv package attempt %d/%d …", attempt, _FETCH_ATTEMPTS)
                # Collect into a local list and publish it only once the
                # iterator is exhausted: a failure after some pages must not
                # leave a truncated week in paper_dicts (it would skip the OAI
                # fallback and be saved as a complete, never re-fetched week).
                attempt_papers: list[dict] = []
                try:
                    for r in client.results(search):
                        attempt_papers.append({
                            "id": r.entry_id,
                            "title": r.title,
                            "abstract": r.summary,
                            "authors": [author.name for author in r.authors],
                            "published": r.published.isoformat(),
                            "updated": r.updated.isoformat(),
                            "categories": list(r.categories),
                            "pdf_url": r.pdf_url,
                            "_fetch_source": "arxiv_api",
                        })
                        if len(attempt_papers) % _ARXIV_CLIENT_PAGE_SIZE == 0:
                            log.info("  … fetched %d papers so far", len(attempt_papers))
                    log.info("arxiv package returned %d results on attempt %d", len(attempt_papers), attempt)
                    paper_dicts = attempt_papers
                    last_error = None
                    break
                except arxiv.HTTPError as err:
                    last_error = err
                    is_transient = _is_transient_arxiv_error(err)
                    log.warning("arxiv package HTTP error (attempt %d/%d) after %d partial result(s), "
                                "discarded: %s  [transient=%s]",
                                attempt, _FETCH_ATTEMPTS, len(attempt_papers), err, is_transient)
                    if not is_transient or attempt == _FETCH_ATTEMPTS:
                        log.error("Giving up on arxiv package after %d attempt(s): %s", attempt, err)
                        break
                    wait_seconds = _FETCH_BACKOFF_SECONDS * attempt
                    log.info("Retrying in %ds …", wait_seconds)
                    time.sleep(wait_seconds)
                except Exception as err:
                    last_error = err
                    log.error("Unexpected error on package attempt %d/%d: %s: %s",
                              attempt, _FETCH_ATTEMPTS, type(err).__name__, err)
                    break

    # --- Fallback 2: OAI-PMH ---
    # last_error is only ever cleared alongside a complete paper_dicts, so a
    # failed or partial API attempt always lands here, never in the save below.
    if last_error is not None:
        log.warning("All arXiv API methods failed; falling back to OAI-PMH harvest")
        oai_records = _fetch_oai_records(category_query, end_date, window_days)
        fetch_source = "oai_pmh"
        for rec in oai_records:
            rec["_fetch_source"] = "oai_pmh"
        paper_dicts = oai_records
        log.info("Retrieved %d papers via OAI-PMH fallback", len(paper_dicts))

    log.info("Retrieved %d papers (source: %s)", len(paper_dicts), fetch_source)

    if fetch_source in ("arxiv_direct", "arxiv_api") and len(paper_dicts) >= max_results:
        log.warning(
            "max_results limit (%d) reached — there may be more papers in this window. "
            "Consider increasing --max-results.", max_results
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    filename = (
        f"arxiv_papers_{start_date.strftime('%Y%m%d')}_to_{end_date.strftime('%Y%m%d')}.jsonl"
    )
    output_path = output_dir / filename

    # Re-fetching an old week by submission date also returns its held papers,
    # which the late step already filed under the week they were announced in.
    paper_dicts = _drop_papers_in_other_weeks(paper_dicts, output_dir, output_path, window_days)

    with output_path.open("w", encoding="utf-8") as fp:
        for paper_data in paper_dicts:
            fp.write(json.dumps(paper_data, ensure_ascii=False) + "\n")

    log.info("Saved %d papers to %s", len(paper_dicts), output_path)
    return output_path


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        description="Fetch arXiv paper metadata for a time window",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--window-days", type=int, default=7, help="Number of days to look back (default: 7)")
    parser.add_argument("--max-results", type=int, default=1000, help="Max papers to fetch (default: 1000)")
    parser.add_argument("--category", default="cat:cs.CL", help='arXiv category query (default: "cat:cs.CL")')
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=_DEFAULT_OUTPUT_DIR,
        help=f"Output directory for JSONL files (default: {_DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--end-date",
        default=None,
        metavar="YYYY-MM-DD",
        help="End date for the window (default: last Monday at midnight UTC — run on Tuesdays)",
    )
    parser.add_argument(
        "--oai-only",
        action="store_true",
        help="Skip the arXiv search API and go directly to OAI-PMH (recommended for automated runs)",
    )
    late_group = parser.add_mutually_exclusive_group()
    late_group.add_argument(
        "--add-late",
        action="store_true",
        help="Don't fetch: only append late-announced papers to the week's existing JSONL (backfill)",
    )
    late_group.add_argument(
        "--no-add-late",
        action="store_true",
        help="Skip the late-announced step after fetching",
    )
    args = parser.parse_args(argv)

    if args.end_date:
        end_date = datetime.strptime(args.end_date, "%Y-%m-%d")  # treated as UTC boundary
    else:
        end_date = _last_monday_midnight()
        log.info("Using last Monday as end date: %s", end_date.strftime("%Y-%m-%d"))

    categories = tuple(_extract_category_tokens(args.category)) or ("cs.CL",)
    late_kwargs = dict(output_dir=args.output_dir, categories=categories, window_days=args.window_days)

    if args.add_late:
        start_date = end_date - timedelta(days=args.window_days)
        week_path = args.output_dir / f"arxiv_papers_{start_date:%Y%m%d}_to_{end_date:%Y%m%d}.jsonl"
        if not week_path.exists():
            parser.error(f"{week_path} doesn't exist — fetch the week first")
        add_late_announced(week_path, **late_kwargs)
        return

    # The boundary-batch claim's cutoff is the week's *first* fetch. A later
    # re-fetch (e.g. make fetch-oai) may run days later, and would otherwise
    # claim batches announced since. An empty file means no fetch ever
    # succeeded, so replacing it still counts as the first.
    start_date = end_date - timedelta(days=args.window_days)
    existing = args.output_dir / f"arxiv_papers_{start_date:%Y%m%d}_to_{end_date:%Y%m%d}.jsonl"
    first_fetch = not existing.exists() or existing.stat().st_size == 0

    try:
        output_path = fetch_and_save(
            end_date=end_date,
            window_days=args.window_days,
            max_results=args.max_results,
            category_query=args.category,
            output_dir=args.output_dir,
            oai_only=args.oai_only,
        )
    except ArxivFetchError as err:
        log.error("All arXiv sources failed — not writing %s: %s", existing.name, err)
        sys.exit(1)
    if not args.no_add_late:
        # The week's regular papers are already saved; a listing/API hiccup here
        # must not fail the weekly run. Nothing later covers this week's range,
        # so the marker line makes CI push a notification to rerun by hand.
        try:
            add_late_announced(output_path, claim_boundary_batch=first_fetch, **late_kwargs)
        except Exception as err:
            log.error("%s (%s: %s) — rerun: python scripts/fetch_arxiv_metadata.py --add-late --end-date %s",
                      LATE_FAILURE_MARKER, type(err).__name__, err, end_date.strftime("%Y-%m-%d"))


if __name__ == "__main__":
    main()
