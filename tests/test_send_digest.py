"""
Unit tests for scripts/send_digest.py and langtrend/buttondown.py.

Run with: pytest tests/test_send_digest.py -v
"""

import io
import json
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import send_digest as sd
from langtrend.buttondown import API_VERSION, ButtondownClient, ButtondownError


@pytest.fixture
def manifest_path(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({
        "week_start": "2026-09-07",
        "week_end": "2026-09-14",
        "counts": {"papers": 1, "flagged_papers": 1, "unique_languages": 1},
        "flagged_papers": [{"paper": {"id": "http://arxiv.org/abs/1", "title": "T"}, "languages": [{"language": "Sinhala"}]}],
    }), encoding="utf-8")
    return path


class FakeClient:
    instances = []

    def __init__(self, api_key, existing=None, fail=False):
        self.api_key = api_key
        self.existing = existing
        self.fail = fail
        self.created = []
        self.looked_up = []
        FakeClient.instances.append(self)

    def find_email_by_subjects(self, subjects):
        self.looked_up.append(tuple(subjects))
        if self.fail:
            raise ButtondownError("boom")
        return self.existing

    def create_email(self, subject, body, send=False):
        self.created.append((subject, body, send))
        return {"id": "em_1"}


def _readme(tmp_path, week_start, week_end):
    readme = tmp_path / "README.md"
    readme.write_text(
        "x\n<!-- LANGTREND_STATS_START -->\n## Latest Run Summary\n\n"
        f"_Latest processed week: **{week_start} – {week_end}**._\n\n"
        "| Papers scanned | 1 | 401 |\n<!-- LANGTREND_STATS_END -->\n",
        encoding="utf-8",
    )
    return readme


def test_dry_run_appends_readme_stats(manifest_path, tmp_path, capsys):
    readme = _readme(tmp_path, "2026-09-07", "2026-09-14")  # the manifest fixture's week
    assert sd.run(_args(manifest_path, "dry-run", readme=readme)) == sd.EXIT_OK
    assert "| Papers scanned | 1 | 401 |" in capsys.readouterr().out


def test_omits_readme_stats_describing_another_week(manifest_path, tmp_path, capsys):
    """A late (or hand-sent older) digest must not carry the latest week's numbers."""
    readme = _readme(tmp_path, "2026-09-14", "2026-09-21")  # the following week
    assert sd.run(sd.parse_args(["--manifest", str(manifest_path), "--late", "--readme", str(readme)])) == sd.EXIT_OK
    captured = capsys.readouterr()
    assert "Papers scanned | 1 | 401" not in captured.out
    assert "Latest Run Summary" not in captured.out
    assert "describes 2026-09-14 – 2026-09-21, not this digest's 2026-09-07 – 2026-09-14" in captured.err


def test_omits_readme_stats_whose_week_cannot_be_read(manifest_path, tmp_path, capsys):
    readme = tmp_path / "README.md"
    readme.write_text("<!-- LANGTREND_STATS_START -->\n| Papers scanned | 1 | 401 |\n<!-- LANGTREND_STATS_END -->\n",
                      encoding="utf-8")
    assert sd.run(_args(manifest_path, "dry-run", readme=readme)) == sd.EXIT_OK
    captured = capsys.readouterr()
    assert "401" not in captured.out and "an unknown week" in captured.err


def test_missing_readme_still_renders(manifest_path, tmp_path, capsys):
    assert sd.run(_args(manifest_path, "dry-run", readme=tmp_path / "nope.md")) == sd.EXIT_OK
    captured = capsys.readouterr()
    assert "papers scanned" in captured.out and "no run summary" in captured.err


def test_digest_imports_need_only_the_standard_library():
    # CI's digest step runs with no pip install; langtrend/__init__ must keep
    # importing its heavier submodules lazily for that to work.
    code = (
        "import sys; import langtrend.digest, langtrend.buttondown; "
        "heavy = [m for m in ('requests', 'bs4', 'tqdm', 'langtrend.pdf_processor', 'langtrend.html_processor') if m in sys.modules]; "
        "assert not heavy, heavy"
    )
    subprocess.run([sys.executable, "-c", code], cwd=PROJECT_ROOT, check=True)


@pytest.mark.parametrize("mode", ["draft", "send"])
def test_refuses_empty_week(manifest_path, monkeypatch, capsys, mode):
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["counts"] = {"papers": 0, "flagged_papers": 0, "unique_languages": 0}
    manifest["flagged_papers"] = []
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "k")
    FakeClient.instances.clear()

    assert sd.run(_args(manifest_path, mode), client_factory=FakeClient) == sd.EXIT_ERROR
    assert "empty week" in capsys.readouterr().err
    assert FakeClient.instances == []  # never even contacted Buttondown


def _args(manifest_path, mode, **kw):
    return sd.parse_args(["--manifest", str(manifest_path), "--mode", mode] + [a for k, v in kw.items() for a in (f"--{k}", str(v))])


# ---------------------------------------------------------------------------
# send_digest.run
# ---------------------------------------------------------------------------

def test_dry_run_prints_without_network(manifest_path, capsys, monkeypatch):
    monkeypatch.delenv("BUTTONDOWN_API_KEY", raising=False)
    assert sd.run(_args(manifest_path, "dry-run"), client_factory=None) == sd.EXIT_OK
    out = capsys.readouterr().out
    assert out.startswith("Subject: LangTrend weekly digest: 7–14 Sep 2026")
    assert '{% if ",Sinhala," in subscriber.metadata.languages %}' in out


def test_dry_run_writes_output_file(manifest_path, tmp_path):
    out = tmp_path / "digest.md"
    assert sd.run(_args(manifest_path, "dry-run", output=out)) == sd.EXIT_OK
    assert "papers scanned" in out.read_text(encoding="utf-8")


def test_draft_requires_api_key(manifest_path, monkeypatch):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "  ")
    assert sd.run(_args(manifest_path, "draft"), client_factory=FakeClient) == sd.EXIT_NO_KEY


@pytest.mark.parametrize("mode,send", [("draft", False), ("send", True)])
def test_creates_email_when_none_exists(manifest_path, monkeypatch, mode, send):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    assert sd.run(_args(manifest_path, mode), client_factory=FakeClient) == sd.EXIT_OK
    (client,) = FakeClient.instances
    assert client.api_key == "key"
    assert [(s, snd) for s, _, snd in client.created] == [("LangTrend weekly digest: 7–14 Sep 2026", send)]


def test_skips_when_digest_already_exists(manifest_path, monkeypatch, capsys):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    factory = lambda key: FakeClient(key, existing={"status": "sent"})
    assert sd.run(_args(manifest_path, "send"), client_factory=factory) == sd.EXIT_OK
    assert FakeClient.instances[0].created == []
    assert "already exists (sent)" in capsys.readouterr().out


def test_api_error_returns_error_code(manifest_path, monkeypatch):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    assert sd.run(_args(manifest_path, "draft"), client_factory=lambda k: FakeClient(k, fail=True)) == sd.EXIT_ERROR


def test_manifest_without_week_is_an_error(tmp_path):
    path = tmp_path / "m.json"
    path.write_text("{}", encoding="utf-8")
    assert sd.run(_args(path, "dry-run")) == sd.EXIT_ERROR


def test_missing_manifest_is_a_clean_error(tmp_path, capsys):
    assert sd.run(_args(tmp_path / "nope.json", "check")) == sd.EXIT_ERROR
    assert "no manifest" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Late digests, the on-time/late dedup, and --mode check
# ---------------------------------------------------------------------------

ON_TIME = "LangTrend weekly digest: 7–14 Sep 2026"
LATE = ON_TIME + " (late)"


def test_lookup_always_covers_on_time_and_late_subjects(manifest_path, monkeypatch):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    assert sd.run(_args(manifest_path, "draft"), client_factory=FakeClient) == sd.EXIT_OK
    assert set(FakeClient.instances[0].looked_up[0]) == {ON_TIME, LATE}


@pytest.mark.parametrize("mode,send", [("draft", False), ("send", True)])
def test_late_creates_late_subject_with_note(manifest_path, monkeypatch, mode, send):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    assert sd.run(sd.parse_args(["--manifest", str(manifest_path), "--mode", mode, "--late"]),
                  client_factory=FakeClient) == sd.EXIT_OK
    ((subject, body, sent),) = FakeClient.instances[0].created
    assert (subject, sent) == (LATE, send)
    assert body.startswith("_This digest is late")


@pytest.mark.parametrize("late_flag,existing_subject", [
    (True, ON_TIME),   # on-time already went out: never also send a late one
    (False, LATE),     # a late one went out: an on-time run must not duplicate it
])
def test_never_sends_both_on_time_and_late(manifest_path, monkeypatch, capsys, late_flag, existing_subject):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    argv = ["--manifest", str(manifest_path), "--mode", "send"] + (["--late"] if late_flag else [])
    factory = lambda key: FakeClient(key, existing={"status": "sent", "subject": existing_subject})
    assert sd.run(sd.parse_args(argv), client_factory=factory) == sd.EXIT_OK
    assert FakeClient.instances[0].created == []
    assert f"already exists (sent): {existing_subject}" in capsys.readouterr().out


def test_late_skips_week_deliberately_left_as_unsent_draft(manifest_path, monkeypatch):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    factory = lambda key: FakeClient(key, existing={"status": "draft", "subject": ON_TIME})
    assert sd.run(sd.parse_args(["--manifest", str(manifest_path), "--mode", "send", "--late"]),
                  client_factory=factory) == sd.EXIT_OK
    assert FakeClient.instances[0].created == []


def test_check_exits_0_when_digest_exists(manifest_path, monkeypatch, capsys):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    factory = lambda key: FakeClient(key, existing={"status": "sent", "subject": LATE})
    assert sd.run(_args(manifest_path, "check"), client_factory=factory) == sd.EXIT_OK
    assert FakeClient.instances[0].created == []
    assert f"Digest exists (sent): {LATE}" in capsys.readouterr().out


def test_check_exits_missing_and_creates_nothing(manifest_path, monkeypatch, capsys):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    assert sd.run(_args(manifest_path, "check"), client_factory=FakeClient) == sd.EXIT_MISSING
    assert FakeClient.instances[0].created == []
    assert "MISSING" in capsys.readouterr().out


def test_check_needs_key_and_reports_api_errors(manifest_path, monkeypatch):
    monkeypatch.delenv("BUTTONDOWN_API_KEY", raising=False)
    assert sd.run(_args(manifest_path, "check"), client_factory=FakeClient) == sd.EXIT_NO_KEY
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    assert sd.run(_args(manifest_path, "check"), client_factory=lambda k: FakeClient(k, fail=True)) == sd.EXIT_ERROR


def test_check_does_not_need_papers(manifest_path, monkeypatch):
    """The audit only asks 'was it sent?' — the empty-week guard is for sending."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["counts"]["papers"] = 0
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    assert sd.run(_args(manifest_path, "check"), client_factory=FakeClient) == sd.EXIT_MISSING


def test_check_with_end_date_needs_no_manifest(monkeypatch):
    """send_late_digest.sh checks Buttondown before it rebuilds the manifest."""
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    args = sd.parse_args(["--end-date", "2020-01-06", "--mode", "check"])
    assert not args.manifest.exists()
    assert sd.run(args, client_factory=FakeClient) == sd.EXIT_MISSING
    assert set(FakeClient.instances[0].looked_up[0]) == {
        "LangTrend weekly digest: 30 Dec 2019 – 6 Jan 2020",
        "LangTrend weekly digest: 30 Dec 2019 – 6 Jan 2020 (late)",
    }


def test_date_derived_subjects_match_manifest_subjects(manifest_path, monkeypatch):
    """The dedup key must be identical whether it came from the dates or a manifest."""
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    FakeClient.instances.clear()
    sd.run(_args(manifest_path, "check"), client_factory=FakeClient)  # fixture week: 2026-09-07 – 2026-09-14
    sd.run(sd.parse_args(["--end-date", "2026-09-14", "--mode", "check"]), client_factory=FakeClient)
    from_manifest, from_dates = (c.looked_up[0] for c in FakeClient.instances)
    assert from_manifest == from_dates


def test_end_date_selects_that_weeks_manifest():
    args = sd.parse_args(["--end-date", "2026-11-23"])
    assert args.manifest == sd.DEFAULT_WEEKS_DIR / "20261116_to_20261123" / "langtrend_manifest.json"


def test_end_date_and_manifest_are_mutually_exclusive(manifest_path):
    with pytest.raises(SystemExit):
        sd.parse_args(["--end-date", "2026-11-23", "--manifest", str(manifest_path)])


def test_bad_end_date_is_rejected():
    with pytest.raises(SystemExit):
        sd.parse_args(["--end-date", "23/11/2026"])


# Weeks end on Monday 00:00 UTC; "latest" is the week ending the most recent Monday.
@pytest.mark.parametrize("now,weeks_ago,expected", [
    ("2026-12-05T03:00:00", 0, "2026-11-30"),   # Saturday
    ("2026-12-05T03:00:00", 1, "2026-11-23"),
    ("2026-12-05T03:00:00", 2, "2026-11-16"),
    ("2026-12-05T03:00:00", -1, "2026-12-07"),  # when the previous week's late window closes
    ("2026-12-07T00:00:00", 0, "2026-12-07"),   # Monday midnight: the new week is latest
    ("2026-12-06T23:59:59", 0, "2026-11-30"),   # a second before
    ("2026-12-08T12:00:00", 1, "2026-11-30"),   # the Tuesday weekly run
])
def test_week_end(now, weeks_ago, expected):
    from datetime import datetime, timezone
    when = datetime.fromisoformat(now).replace(tzinfo=timezone.utc)
    assert sd.week_end(weeks_ago, now=when) == expected


def test_print_week_end_cli(capsys):
    assert sd.main(["--print-week-end", "1"]) == sd.EXIT_OK
    assert capsys.readouterr().out.strip() == sd.week_end(1)
    assert sd.main(["--print-week-end", "-1"]) == sd.EXIT_OK  # negative value parses as a value
    assert capsys.readouterr().out.strip() == sd.week_end(-1)


# ---------------------------------------------------------------------------
# ButtondownClient (HTTP layer stubbed via the opener hook)
# ---------------------------------------------------------------------------

class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RecordingOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return _Resp(json.dumps(nxt).encode("utf-8"))


def test_client_rejects_empty_key():
    with pytest.raises(ButtondownError):
        ButtondownClient("")


def test_find_email_follows_pagination():
    opener = RecordingOpener([
        {"results": [{"subject": "old"}], "next": "https://api.buttondown.com/v1/emails?page=2"},
        {"results": [{"subject": "wanted", "status": "draft"}], "next": None},
    ])
    client = ButtondownClient("k", opener=opener)
    assert client.find_email_by_subject("wanted") == {"subject": "wanted", "status": "draft"}
    assert opener.requests[1].full_url.endswith("page=2")
    headers = dict(opener.requests[0].header_items())
    assert headers["Authorization"] == "Token k"
    assert headers["X-api-version"] == API_VERSION


def test_find_email_by_subjects_matches_any_in_one_pass():
    opener = RecordingOpener([
        {"results": [{"subject": "other"}, {"subject": "B (late)", "status": "sent"}],
         "next": "https://api.buttondown.com/v1/emails?page=2"},
        {"results": [{"subject": "B"}], "next": None},
    ])
    client = ButtondownClient("k", opener=opener)
    assert client.find_email_by_subjects(["B", "B (late)"]) == {"subject": "B (late)", "status": "sent"}
    assert len(opener.requests) == 1  # stopped at the first (most recent) match


def test_find_email_returns_none_when_absent():
    client = ButtondownClient("k", opener=RecordingOpener([{"results": [], "next": None}]))
    assert client.find_email_by_subject("x") is None


def test_create_draft_does_not_send_live_header():
    opener = RecordingOpener([{"id": "em_1"}])
    ButtondownClient("k", opener=opener).create_email("S", "B")
    req = opener.requests[0]
    assert json.loads(req.data) == {"subject": "S", "body": "B", "status": "draft"}
    assert "X-buttondown-live-dangerously" not in dict(req.header_items())


def test_create_send_confirms_live_send():
    opener = RecordingOpener([{"id": "em_1"}])
    ButtondownClient("k", opener=opener).create_email("S", "B", send=True)
    req = opener.requests[0]
    assert json.loads(req.data)["status"] == "about_to_send"
    assert dict(req.header_items())["X-buttondown-live-dangerously"] == "true"


def test_http_error_is_wrapped():
    err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b'{"detail":"bad key"}'))
    client = ButtondownClient("k", opener=RecordingOpener([err]))
    with pytest.raises(ButtondownError, match="HTTP 401.*bad key"):
        client.create_email("S", "B")
