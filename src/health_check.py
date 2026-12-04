"""End-of-refresh health check. Exits non-zero (so the workflow run fails and emails the owner) when the
published data looks incomplete.

    python src/health_check.py             # reads the three published files from Hugging Face
    python src/health_check.py data/       # reads them from a local directory

"New" decisions here means every decision issued in the last WINDOW_DAYS days (the same window
text_refresh.py works on), not only the ones added in this one run, so a gap that persists keeps failing the
run until it is fixed. Checks:
  1. every new decision has a text row, and the share of those rows with text_status ok is at least MIN_OK_SHARE
     (rows marked "not public", which NLRB withholds, are left out of that share)
  2. new rows have case_name, case_number, issuance_date, document_url (and citation, for the Board listing)
  3. the newest decision is not older than STALE_DECISION_DAYS
  4. the newest week_posted in summaries.parquet is not older than STALE_SUMMARY_DAYS
Check 1 is reported as "not enabled" (not a failure) while the repository variable DECISION_TEXT_ENABLED is
not 1, because the text step is then switched off on purpose.
Prints a table; writes it to $GITHUB_STEP_SUMMARY when that is set.
"""
import os, sys
from datetime import date, timedelta
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
REPO = "abigailhaddad/nlrb-decisions"
WINDOW_DAYS = 60
# Share of new decisions whose text must come out ok. Scanned PDFs with no text layer and the odd 404 are
# expected, so 100% would fail on noise; below 95% means something systematic broke (NLRB changed the
# documents, blocked us, or pdftotext failed).
MIN_OK_SHARE = 0.95
# NLRB issues decisions most weekdays; 10 days covers holidays and a slow stretch.
STALE_DECISION_DAYS = 10
# Weekly summary pages are posted about weekly but sometimes late.
STALE_SUMMARY_DAYS = 21
KEY_FIELDS = ["case_name", "case_number", "issuance_date", "document_url"]


def blank(s):
    return s.isna() | (s.astype(str).str.strip() == "")


def run_checks(dec, text, summ, today=None, text_enabled=True):
    """List of (name, status, detail); status is PASS, FAIL or NOT ENABLED."""
    today = today or date.today()
    since = (today - timedelta(days=WINDOW_DAYS)).isoformat()
    new = dec[dec["issuance_date"].fillna("") >= since]
    out = []

    if not text_enabled:
        out.append(("1 text for new decisions", "NOT ENABLED", "DECISION_TEXT_ENABLED is not 1"))
    else:
        t = new[["record_id"]].merge(text[["record_id", "text_status"]], on="record_id", how="left")
        missing = t[t["text_status"].isna()]
        have = t.dropna(subset=["text_status"])
        public = have[have["text_status"] != "not public"]  # NLRB withholds these; no text to get
        ok_share = (public["text_status"] == "ok").mean() if len(public) else 1.0
        bad = have[have["text_status"] != "ok"]
        listing = "; ".join(f"{r.record_id} ({r.text_status})" for r in pd.concat([
            missing.assign(text_status="no text row"), bad]).head(10).itertuples())
        good = len(missing) == 0 and len(new) > 0 and ok_share >= MIN_OK_SHARE
        out.append(("1 text for new decisions", "PASS" if good else "FAIL",
                    f"{len(new)} decisions since {since}: {len(missing)} without a text row, {len(have) - len(public)} not public, ok share of the rest {ok_share:.1%} "
                    f"(minimum {MIN_OK_SHARE:.0%}); first problems: {listing or 'none'}"))

    problems = []
    for f in KEY_FIELDS:
        b = new[blank(new[f])]
        if len(b):
            problems.append(f"{f} blank on {len(b)} (e.g. {b['record_id'].iloc[0]})")
    board = new[new["listing"] == "board"]
    b = board[blank(board["citation"])]
    if len(b):
        problems.append(f"citation blank on {len(b)} Board rows (e.g. {b['record_id'].iloc[0]})")
    out.append(("2 key fields filled", "FAIL" if problems or len(new) == 0 else "PASS",
                ("; ".join(problems) or f"all filled on {len(new)} rows") if len(new) else "no decisions in the window"))

    newest = dec["issuance_date"].dropna().max()
    age = (today - date.fromisoformat(newest)).days
    out.append(("3 newest decision", "PASS" if age <= STALE_DECISION_DAYS else "FAIL",
                f"{newest}, {age} days old (limit {STALE_DECISION_DAYS})"))

    newest = summ["week_posted"].dropna().max()
    age = (today - date.fromisoformat(newest)).days
    out.append(("4 newest weekly summary", "PASS" if age <= STALE_SUMMARY_DAYS else "FAIL",
                f"{newest}, {age} days old (limit {STALE_SUMMARY_DAYS})"))
    return out


def render(results):
    lines = ["| check | status | detail |", "|---|---|---|"]
    lines += [f"| {n} | {s} | {d.replace('|', '/')} |" for n, s, d in results]
    return "\n".join(lines)


def main(argv):
    src = argv[0] if argv else f"https://huggingface.co/datasets/{REPO}/resolve/main"
    sep = "/" if src.startswith("http") else os.sep
    from hf_retry import hf_retry
    read = lambda f: hf_retry(pd.read_parquet, src.rstrip("/") + sep + f)
    dec, summ = read("decisions.parquet"), read("summaries.parquet")
    enabled = os.environ.get("DECISION_TEXT_ENABLED") == "1"
    text = read("text.parquet") if enabled else pd.DataFrame(columns=["record_id", "text_status"])
    results = run_checks(dec, text, summ, text_enabled=enabled)
    table = render(results)
    print(table)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("## Health check\n\n" + table + "\n")
    failed = [n for n, s, _ in results if s == "FAIL"]
    if failed:
        sys.exit(f"HEALTH CHECK FAILED: {', '.join(failed)}")


if __name__ == "__main__":
    main(sys.argv[1:])
