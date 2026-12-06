"""Scheduled refresh of text.parquet: fetch the text of decisions that are new in decisions.parquet, retry
recent failures, upload.

    python src/text_refresh.py            # uploads if HF_TOKEN is set and a row was added or changed
    python src/text_refresh.py --dry-run  # fetch, write out/text.parquet, upload nothing

Run after refresh.py. Uses out/decisions.parquet if refresh.py just wrote it, else the copy on Hugging Face.
Candidates are decisions with no row in text.parquet, or a row whose last try failed, that were issued in the
last WINDOW_DAYS days, newest first, at most MAX_PER_RUN a run (one request a second). Older decisions are
the backfill's job (src/text_backfill.py), so a missing or partial text.parquet does not turn this run into
the whole backfill. The run never drops a row, and stops without uploading if the table would shrink.
Does nothing unless robots.txt allows the documents or --ignore-robots is given (see decision_text.py).
"""
import os, sys
from datetime import date, timedelta
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import decision_text as T
from hf_retry import hf_retry, require_token

REPO = "abigailhaddad/nlrb-decisions"
FILE = "text.parquet"
WINDOW_DAYS = 60
MAX_PER_RUN = 400


def read_existing(path_or_url):
    try:
        return hf_retry(pd.read_parquet, path_or_url)
    except Exception as e:
        code = getattr(getattr(e, "response", None), "status_code", None) or getattr(e, "code", None)
        if code == 404 or isinstance(e, FileNotFoundError):
            return pd.DataFrame(columns=T.COLS)
        raise


def main():
    dry = "--dry-run" in sys.argv
    if not dry:
        require_token()
    url = f"https://huggingface.co/datasets/{REPO}/resolve/main/"
    dec = hf_retry(pd.read_parquet, "out/decisions.parquet" if os.path.exists("out/decisions.parquet") else url + "decisions.parquet")
    old = read_existing(url + FILE)
    since = (date.today() - timedelta(days=WINDOW_DAYS)).isoformat()
    todo = T.todo(dec, old, since=since, limit=MAX_PER_RUN)
    print(f"{len(todo)} decisions issued since {since} need text (cap {MAX_PER_RUN})", flush=True)
    rows = []
    for r in todo.itertuples():
        try:
            rows.append(T.fetch_text(r.record_id, r.document_url, ignore_robots="--ignore-robots" in sys.argv))
        except T.Blocked as e:
            print(f"SKIP: robots.txt disallows {e}; no text fetched, nothing uploaded")
            return
    if not rows:
        print("nothing to fetch; nothing uploaded")
        return
    new = pd.DataFrame(rows, columns=T.COLS)
    merged = T.merge(old, new)
    if len(merged) < len(old):
        sys.exit("STOP: the merge would shrink the table; nothing uploaded")
    assert merged["record_id"].is_unique
    print({"rows": len(merged), "fetched": len(new), "fetched_by_status": T.counts(new)})
    os.makedirs("out", exist_ok=True)
    merged.to_parquet(f"out/{FILE}", index=False, row_group_size=2000)
    if dry:
        print("dry run: wrote out/text.parquet, uploaded nothing")
        return
    if not os.environ.get("HF_TOKEN"):
        print("SKIP UPLOAD: the HF_TOKEN secret is empty. Nothing was uploaded.")
        return
    from huggingface_hub import HfApi
    hf_retry(HfApi().upload_file, path_or_fileobj=f"out/{FILE}", path_in_repo=FILE, repo_id=REPO, repo_type="dataset",
             commit_message=f"Text refresh: {len(new)} fetched ({', '.join(f'{k} {v}' for k, v in T.counts(new).items())})")


if __name__ == "__main__":
    main()
