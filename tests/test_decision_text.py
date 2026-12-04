import os, shutil, subprocess, sys
from datetime import date
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import decision_text as T, health_check as H, text_backfill as B

needs_pdftotext = pytest.mark.skipif(shutil.which(T.PDFTOTEXT) is None and not os.path.exists(T.PDFTOTEXT), reason="pdftotext not installed")


def make_pdf(path, two_column=True, empty=False):
    """A two-column PDF whose columns are written one after the other: left column text, then right."""
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(path, pagesize=(612, 792))
    if not empty:
        left = ["The Board held that the employer violated", "Section 8(a)(1) by discharging the", "employee, and that the remedy"]
        right = ["should include reinstatement with back pay,", "because the judge's findings were", "supported by the record."]
        for i, line in enumerate(left):
            c.drawString(50, 700 - 14 * i, line)
        for i, line in enumerate(right):
            c.drawString(330, 700 - 14 * i, line)
        c.drawString(50, 60, "1 Footnote one text.")
    c.showPage()
    c.save()


class Resp:
    def __init__(self, status=200, body=b"", ctype="application/pdf"):
        self.status_code, self.body, self.headers = status, body, {"Content-Type": ctype}
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def iter_content(self, n): yield self.body


class Session:
    def __init__(self, resp): self.resp, self.calls = resp, []
    def get(self, url, **kw):
        self.calls.append((url, kw["headers"]))
        if isinstance(self.resp, Exception):
            raise self.resp
        return self.resp


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(T, "PAUSE", 0)
    monkeypatch.setattr(T.time, "sleep", lambda s: None)


@needs_pdftotext
def test_two_columns_in_reading_order_and_pdf_deleted(tmp_path):
    pytest.importorskip("reportlab")
    pdf = tmp_path / "a.pdf"
    make_pdf(str(pdf))
    text, status = T.extract(str(pdf))
    assert status == "ok"
    # left column before right column, never line by line across them
    assert text.index("the remedy") < text.index("should include reinstatement") < text.index("supported by the record")
    assert not any("employer violated" in l and "should include" in l for l in text.splitlines())  # -layout does this
    s = Session(Resp(body=pdf.read_bytes()))
    work = tmp_path / "w"; work.mkdir()
    r = T.fetch_text("board|x", "https://apps.nlrb.gov/link/document.aspx/x", s, ignore_robots=True, workdir=str(work))
    assert r["text_status"] == "ok" and r["text_chars"] == len(r["text"]) > 100
    assert os.listdir(work) == []  # PDF deleted
    assert s.calls[0][1]["User-Agent"] == "decision-text-mirror"


@needs_pdftotext
def test_no_text_layer(tmp_path):
    pytest.importorskip("reportlab")
    pdf = tmp_path / "e.pdf"
    make_pdf(str(pdf), empty=True)
    assert T.extract(str(pdf)) == ("", "no text layer")


def test_failures_are_statuses(tmp_path):
    work = str(tmp_path)
    f = lambda resp, url="https://apps.nlrb.gov/link/document.aspx/x": T.fetch_text("r", url, Session(resp), True, work)
    assert f(Resp(404))["text_status"] == "fetch failed: HTTP 404"
    assert f(Resp(503))["text_status"] == "fetch failed: HTTP 503"
    assert f(Resp(body=b"<html>", ctype="text/html"))["text_status"].startswith("fetch failed: not a PDF")
    denied = b"<html><body><p>You do not have permission to view this document.</p></body></html>"
    assert f(Resp(body=denied, ctype="text/html"))["text_status"] == "not public"
    assert not T.is_failure("not public")  # final: not retried
    import requests
    assert f(requests.ConnectionError("x"))["text_status"] == "fetch failed: ConnectionError"
    assert f(Resp(), url=None)["text_status"] == "no document_url"
    assert f(Resp(), url="")["text_status"] == "no document_url"
    assert os.listdir(work) == []


def test_robots_blocks_unless_overridden():
    rules = T.parse_robots("User-agent: *\nDisallow: /link/*\n")
    assert not T.robots_allows("https://apps.nlrb.gov/link/document.aspx/abc", rules)
    assert T.robots_allows("https://apps.nlrb.gov/other", rules)
    T._robots["apps.nlrb.gov"] = rules
    try:
        with pytest.raises(T.Blocked):
            T.fetch_text("r", "https://apps.nlrb.gov/link/document.aspx/abc", Session(Resp()))
    finally:
        T._robots.clear()


def dec(n=6):
    return pd.DataFrame({"record_id": [f"board|{i}" for i in range(n)], "document_url": [f"u{i}" for i in range(n)],
                         "issuance_date": [f"2026-01-0{i + 1}" for i in range(n)], "listing": "board",
                         "year": "2026"})


def test_todo_newest_first_and_retries_failures():
    ex = pd.DataFrame([T.row("board|0", "x", "ok"), T.row("board|1", "", "fetch failed: HTTP 500"),
                       T.row("board|2", "", "no text layer")])
    t = T.todo(dec(), ex)
    assert list(t["record_id"]) == ["board|5", "board|4", "board|3", "board|1"]
    assert "board|1" not in list(T.todo(dec(), ex, retry_failed=False)["record_id"])
    assert len(T.todo(dec(), ex, limit=2)) == 2 and len(T.todo(dec(), ex, since="2026-01-05")) == 2


def test_merge_replaces_and_keeps():
    old = pd.DataFrame([T.row("a", "x", "ok"), T.row("b", "", "fetch failed: HTTP 500")])
    m = T.merge(old, pd.DataFrame([T.row("b", "y", "ok"), T.row("c", "z", "ok")]))
    assert dict(zip(m["record_id"], m["text_status"])) == {"a": "ok", "b": "ok", "c": "ok"} and len(m) == 3


def test_backfill_resumes_and_writes_chunks(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(T, "fetch_text", lambda rid, url, s=None, ign=False: calls.append(rid) or T.row(rid, "t", "ok"))
    d = str(tmp_path / "chunks")
    B.process(T.todo(dec(), pd.DataFrame(columns=T.COLS)).head(3), d, True, chunk=2)
    assert len(os.listdir(d)) == 2 and set(B.load_chunks(d)["record_id"]) == {"board|5", "board|4", "board|3"}
    B.process(T.todo(dec(), B.load_chunks(d)), d, True, chunk=2)
    assert sorted(calls) == [f"board|{i}" for i in range(6)] and len(calls) == 6  # no repeats
    assert len(B.load_chunks(d)) == 6


def test_backfill_stops_on_repeated_403(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "fetch_text", lambda rid, url, s=None, ign=False: T.row(rid, "", "fetch failed: HTTP 403"))
    d = str(tmp_path / "c")
    done, blocked = B.process(dec(8), d, True)
    assert blocked and done == B.CONSECUTIVE_STOP and len(B.load_chunks(d)) == done


def test_spread_sample_covers_listings():
    df = pd.DataFrame({"record_id": [f"{l}|{i}" for l in ("board", "alj", "unpublished") for i in range(40)],
                       "listing": [l for l in ("board", "alj", "unpublished") for _ in range(40)],
                       "year": [str(1990 + i % 30) for i in range(120)], "document_url": "u"})
    s = B.spread_sample(df, 30)
    assert len(s) == 30 and set(s["listing"]) == {"board", "alj", "unpublished"}


# health check

TODAY = date(2026, 12, 4)


def health_fixture(ok=20, bad=0, missing=0, blank_name=False, newest="2026-12-02", week="2026-11-30"):
    n = ok + bad + missing
    d = pd.DataFrame({"record_id": [f"board|{i}" for i in range(n)], "listing": "board", "case_name": "A", "case_number": "1-CA-1",
                      "issuance_date": newest, "document_url": "u", "citation": "375 NLRB No. 1"})
    if blank_name:
        d.loc[0, "case_name"] = ""
    t = pd.DataFrame([T.row(f"board|{i}", "x", "ok" if i < ok else "no text layer") for i in range(n - missing)])
    return d, t, pd.DataFrame({"week_posted": [week]})


def statuses(**kw):
    en = kw.pop("text_enabled", True)
    return {n[0]: s for n, s, _ in H.run_checks(*health_fixture(**kw), today=TODAY, text_enabled=en)}


def test_health_passes():
    assert set(statuses().values()) == {"PASS"}
    assert statuses(ok=19, bad=1)["1"] == "PASS"  # 95%


def test_health_fails_each_way():
    assert statuses(ok=18, bad=2)["1"] == "FAIL"
    assert statuses(missing=1)["1"] == "FAIL"
    assert statuses(blank_name=True)["2"] == "FAIL"
    assert statuses(newest="2026-11-01")["3"] == "FAIL"
    assert statuses(week="2026-10-01")["4"] == "FAIL"


def test_health_text_not_enabled_is_reported_not_failed():
    s = statuses(missing=5, text_enabled=False)
    assert s["1"] == "NOT ENABLED" and s["2"] == "PASS"


def test_health_main_exits_nonzero_and_writes_summary(tmp_path, monkeypatch):
    d, t, s = health_fixture(ok=10, bad=10, newest=date.today().isoformat(), week=date.today().isoformat())
    for name, df in (("decisions", d), ("text", t), ("summaries", s)):
        df.to_parquet(tmp_path / f"{name}.parquet")
    summ = tmp_path / "summary.md"
    monkeypatch.setenv("DECISION_TEXT_ENABLED", "1")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summ))
    with pytest.raises(SystemExit) as e:
        H.main([str(tmp_path)])
    assert "HEALTH CHECK FAILED" in str(e.value) and "| 1 text for new decisions | FAIL |" in summ.read_text()


def test_merge_keep_done_never_loses_text():
    old = pd.DataFrame([T.row("a", "x", "ok"), T.row("b", "", "fetch failed: HTTP 500"), T.row("c", "", "not public")])
    new = pd.DataFrame([T.row("a", "", "fetch failed: HTTP 503"), T.row("b", "y", "ok"), T.row("c", "", "fetch failed: x"),
                        T.row("d", "", "fetch failed: x")])
    m = T.merge_keep_done(old, new)
    assert dict(zip(m["record_id"], m["text_status"])) == {"a": "ok", "b": "ok", "c": "not public", "d": "fetch failed: x"}
    assert m.loc[m["record_id"] == "a", "text"].iloc[0] == "x"


def test_ci_publishes_on_a_clock_and_stops_in_time(tmp_path, monkeypatch):
    """ci(): newest first, publishes into a FRESH copy each time (keeping rows added meanwhile), stops at the deadline."""
    monkeypatch.setattr(B, "CHUNKS", str(tmp_path / "chunks"))
    monkeypatch.setattr(B, "FINAL", str(tmp_path / "text.parquet"))
    published = {"text.parquet": pd.DataFrame([T.row("board|0", "old", "ok")]), "decisions.parquet": dec(6)}
    clock = [1000.0]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    fetched = []

    def fetch(rid, url, s=None, ign=False):
        clock[0] += 60  # each fetch "takes" a minute
        fetched.append(rid)
        if rid == "board|3":  # the daily refresh adds a row while the backfill runs
            published["text.parquet"] = T.merge(published["text.parquet"], pd.DataFrame([T.row("board|9", "r", "ok")]))
        return T.row(rid, "t", "ok")

    def upload_reader(name="text.parquet"):
        return published[name].copy()

    monkeypatch.setattr(T, "fetch_text", fetch)
    real_publish = B.publish

    def fake_publish(**kw):
        m = real_publish(**kw)
        published["text.parquet"] = m
        return m
    monkeypatch.setattr(B, "publish", fake_publish)
    B.ci(minutes=3.5, every_minutes=2, ignore_robots=True, read=upload_reader, upload=False)
    assert fetched == ["board|5", "board|4", "board|3", "board|2"]  # 4th starts at 3 min, before the 3.5 min deadline
    final = published["text.parquet"]
    assert set(final["record_id"]) == {"board|0", "board|9", "board|5", "board|4", "board|3", "board|2"}
    assert final.loc[final["record_id"] == "board|0", "text"].iloc[0] == "old"
