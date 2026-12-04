"""Fetch one decision document, extract its text with pdftotext, delete the PDF. Shared by
text_refresh.py (daily) and text_backfill.py (older decisions).

The text table has one row per decision, keyed by record_id:

    record_id, text, text_chars, text_status, fetched_at

text_status is one of
    ok                            text extracted
    no text layer                 the PDF has pages but (almost) no extractable text; no OCR is attempted
    no document_url               the listing row has no link to a document
    fetch failed: HTTP <code>     NLRB answered with that status (after retries for 429 and 5xx)
    fetch failed: <error>         a network error, or an answer that is not a PDF
    not public                    NLRB answered with its "You do not have permission to view this document" page;
                                  not retried (the other not-a-PDF answers are, and usually succeed the next time)
    extract failed: <error>       pdftotext could not read the file

Text is read in reading order (no -layout). NLRB decisions are two-column, and -layout interleaves the
columns line by line. Footnotes come out where pdftotext meets them, usually at the foot of the page text.

The documents are under apps.nlrb.gov/link/, which NLRB's robots.txt disallows. This module refuses to fetch
one unless robots.txt allows it or the caller passes ignore_robots=True (the scripts take --ignore-robots,
and the daily workflow step only runs when the repository variable DECISION_TEXT_ENABLED is 1). That choice
belongs to the dataset owner; see README.md.
"""
import os, re, subprocess, sys, tempfile, time
from datetime import datetime, timezone
from urllib.parse import urlparse

import pandas as pd
import requests

UA = "decision-text-mirror"
PAUSE = 1.0
PDFTOTEXT = os.environ.get("PDFTOTEXT") or ("/opt/homebrew/bin/pdftotext" if os.path.exists("/opt/homebrew/bin/pdftotext") else "pdftotext")
COLS = ["record_id", "text", "text_chars", "text_status", "fetched_at"]
MIN_CHARS_PER_PAGE = 25  # fewer non-space characters per page than this on average: no text layer
MAX_BYTES = 200 * 1024 * 1024
NOT_PUBLIC_MARK = b"do not have permission to view this document"
_last = [0.0]
_robots = {}


class Blocked(Exception):
    """robots.txt disallows the URL."""


def parse_robots(txt):
    """Google-style rules for User-agent: * as (is_allow, length, regex)."""
    rules, active = [], False
    for line in txt.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        k, v = (s.strip() for s in line.split(":", 1))
        if k.lower() == "user-agent":
            active = v == "*"
        elif active and k.lower() in ("allow", "disallow") and v:
            pat = re.escape(v).replace(r"\*", ".*")
            if pat.endswith(r"\$"):
                pat = pat[:-2] + "$"
            rules.append((k.lower() == "allow", len(v), re.compile(pat)))
    return rules


def robots_allows(url, rules=None):
    u = urlparse(url)
    if rules is None:
        if u.netloc not in _robots:
            r = requests.get(f"{u.scheme}://{u.netloc}/robots.txt", headers={"User-Agent": UA}, timeout=30)
            _robots[u.netloc] = parse_robots(r.text) if r.status_code == 200 else []
        rules = _robots[u.netloc]
    path = u.path + ("?" + u.query if u.query else "")
    hits = [(n, a) for a, n, rx in rules if rx.match(path)]
    if not hits:
        return True
    n = max(h[0] for h in hits)
    return any(a for m, a in hits if m == n)


def now():
    return datetime.now(timezone.utc).date().isoformat()


def row(record_id, text, status):
    return {"record_id": record_id, "text": text, "text_chars": len(text), "text_status": status, "fetched_at": now()}


def extract(pdf_path):
    """(text, status) for a PDF on disk. Reading order, pages joined by a blank line."""
    try:
        p = subprocess.run([PDFTOTEXT, "-enc", "UTF-8", pdf_path, "-"], capture_output=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "", f"extract failed: {type(e).__name__}"
    if p.returncode != 0:
        return "", "extract failed: pdftotext exit %d: %s" % (p.returncode, p.stderr.decode("utf-8", "replace").strip()[:100])
    raw = p.stdout.decode("utf-8", "replace")
    pages = raw.split("\f")
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    body = "\n\n".join(pg.strip("\n") for pg in pages).strip()
    nonspace = len(re.sub(r"\s", "", body))
    if not pages or nonspace / len(pages) < MIN_CHARS_PER_PAGE:
        return "", "no text layer"
    return body, "ok"


def pace():
    wait = PAUSE - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()


def download(url, dest, session=None, tries=3):
    """Stream url to the file dest. Returns None on success, else the failure status string."""
    get = (session or requests).get
    err = "fetch failed: no attempt"
    for attempt in range(tries):
        pace()
        try:
            with get(url, headers={"User-Agent": UA}, timeout=(20, 120), stream=True) as r:
                if r.status_code != 200:
                    err = f"fetch failed: HTTP {r.status_code}"
                    if r.status_code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                        time.sleep(10 * 2 ** attempt)
                        continue
                    return err
                size, first = 0, b""
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(65536):
                        if not first:
                            first = chunk[:5]
                        size += len(chunk)
                        if size > MAX_BYTES:
                            return "fetch failed: over 200 MB"
                        f.write(chunk)
                if not first.startswith(b"%PDF"):
                    with open(dest, "rb") as f:
                        if NOT_PUBLIC_MARK in f.read(200_000):
                            return "not public"
                    return f"fetch failed: not a PDF (content-type {r.headers.get('Content-Type', '?')[:40]})"
                return None
        except requests.RequestException as e:
            err = f"fetch failed: {type(e).__name__}"
            if attempt < tries - 1:
                time.sleep(10 * 2 ** attempt)
    return err


def fetch_text(record_id, url, session=None, ignore_robots=False, workdir=None):
    """One text-table row for a decision. The PDF lives in a temp file that is deleted before returning."""
    if not isinstance(url, str) or not url.strip():
        return row(record_id, "", "no document_url")
    if not ignore_robots and not robots_allows(url):
        raise Blocked(url)
    fd, path = tempfile.mkstemp(suffix=".pdf", dir=workdir)
    os.close(fd)
    try:
        err = download(url, path, session)
        if err:
            return row(record_id, "", err)
        text, status = extract(path)
        return row(record_id, text, status)
    finally:
        if os.path.exists(path):
            os.remove(path)


def merge(old, new):
    """New rows replace old ones by record_id; rows only in old are kept."""
    kept = old[~old["record_id"].isin(set(new["record_id"]))]
    return pd.concat([kept, new], ignore_index=True)[COLS].sort_values("record_id").reset_index(drop=True)


def merge_keep_done(old, new):
    """merge(), except a failed try never replaces a row that already has text (or a final status)."""
    final = set(old.loc[~old["text_status"].map(is_failure), "record_id"]) if len(old) else set()
    drop = new["record_id"].isin(final) & new["text_status"].map(is_failure)
    return merge(old, new[~drop])


def is_failure(status):
    return status.startswith("fetch failed") or status.startswith("extract failed")


def todo(decisions, existing, retry_failed=True, newest_first=True, since=None, limit=None):
    """Decisions that have no text row yet (and, if retry_failed, those whose last try failed), as a frame
    with record_id, document_url, issuance_date. since: only issuance_date >= that ISO date."""
    status = dict(zip(existing["record_id"], existing["text_status"])) if len(existing) else {}
    d = decisions[["record_id", "document_url", "issuance_date"]]
    keep = [(r not in status) or (retry_failed and is_failure(status[r])) for r in d["record_id"]]
    d = d[keep]
    if since:
        d = d[d["issuance_date"].fillna("") >= since]
    d = d.sort_values(["issuance_date", "record_id"], ascending=[not newest_first, True], na_position="last")
    return d.head(limit) if limit else d


def counts(df):
    return df["text_status"].str.replace(r"^(fetch failed: HTTP \d+).*", r"\1", regex=True).value_counts().to_dict()
