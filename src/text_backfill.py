"""Backfill decision text for the decisions that have none yet. Resumable, polite, small on disk.

    python src/text_backfill.py run [--limit N] [--listing board|unpublished|alj] [--since YYYY-MM-DD]
                                    [--oldest-first] [--no-retry] [--ignore-robots]
    python src/text_backfill.py sample N [--ignore-robots]   # N decisions spread over listings and years -> out/text_sample/
    python src/text_backfill.py status
    python src/text_backfill.py merge   # chunks (+ published text.parquet if present locally) -> out/text.parquet

Reads out/decisions.parquet. One request per second, User-Agent "decision-text-mirror". Each decision's PDF
is downloaded to a temp file, read with pdftotext and deleted at once; only text is kept. Results are written
every CHUNK decisions to out/text_chunks/chunk_<n>.parquet (about 6 MB of disk per 200 decisions at an
estimated 30 KB of text each), and a rerun skips every record_id already in a chunk, so Ctrl-C and rerun is
safe. Decisions whose last try failed (fetch failed / extract failed) are tried again unless --no-retry.

Newest first by default: the newsletter needs recent decisions first, and the oldest scans (1935 on) are the
most likely to have no text layer, so they are the worst use of the early requests.

Stops without writing past the chunk if NLRB answers 403 or 429 to CONSECUTIVE_STOP decisions in a row.
Refuses to fetch while robots.txt disallows the documents unless --ignore-robots (see decision_text.py).
"""
import glob, os, sys
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import decision_text as T

CHUNK = 200
CONSECUTIVE_STOP = 5
DECISIONS = "out/decisions.parquet"
CHUNKS = "out/text_chunks"
FINAL = "out/text.parquet"


def load_chunks(path=CHUNKS):
    files = sorted(glob.glob(os.path.join(path, "chunk_*.parquet")))
    if not files:
        return pd.DataFrame(columns=T.COLS)
    return pd.concat([pd.read_parquet(f) for f in files], ignore_index=True).drop_duplicates("record_id", keep="last")


def next_chunk_number(path=CHUNKS):
    nums = [int(os.path.basename(f)[6:-8]) for f in glob.glob(os.path.join(path, "chunk_*.parquet"))]
    return max(nums, default=-1) + 1


def write_chunk(rows, path=CHUNKS):
    os.makedirs(path, exist_ok=True)
    n = next_chunk_number(path)
    tmp = os.path.join(path, f"chunk_{n:06d}.tmp")
    pd.DataFrame(rows, columns=T.COLS).to_parquet(tmp, index=False)
    os.replace(tmp, os.path.join(path, f"chunk_{n:06d}.parquet"))


def spread_sample(decisions, n, seed=0):
    """About n decisions spread over listings and decades: round-robin over (listing, decade) groups, random inside."""
    d = decisions[decisions["document_url"].notna()].copy()
    d["decade"] = d["year"].fillna("").str[:3]
    groups = [g.sample(frac=1, random_state=seed) for _, g in d.groupby(["listing", "decade"])]
    out, i = [], 0
    while len(out) < n and any(i < len(g) for g in groups):
        out += [g.iloc[i] for g in groups if i < len(g)][: n - len(out)]
        i += 1
    return pd.DataFrame(out)


def process(todo, chunk_dir, ignore_robots, chunk=CHUNK, session=None):
    buf, bad, done = [], 0, 0
    try:
        for r in todo.itertuples():
            res = T.fetch_text(r.record_id, r.document_url, session, ignore_robots)
            buf.append(res)
            done += 1
            bad = bad + 1 if res["text_status"].startswith(("fetch failed: HTTP 403", "fetch failed: HTTP 429")) else 0
            if len(buf) >= chunk:
                write_chunk(buf, chunk_dir)
                print(f"{done}/{len(todo)} written", T.counts(pd.DataFrame(buf)), flush=True)
                buf = []
            if bad >= CONSECUTIVE_STOP:
                print(f"STOP: {bad} 403/429 answers in a row; rerun later", flush=True)
                break
    finally:
        if buf:
            write_chunk(buf, chunk_dir)
    return done


def main(argv):
    cmd = argv[0] if argv else "status"
    opt = lambda f, d=None: argv[argv.index(f) + 1] if f in argv else d
    ign = "--ignore-robots" in argv
    try:
        return _main(cmd, argv, opt, ign)
    except T.Blocked as e:
        sys.exit(f"STOP: robots.txt disallows {e}. Nothing fetched. Pass --ignore-robots only if you have decided to; see README.md.")


def _main(cmd, argv, opt, ign):
    dec = pd.read_parquet(DECISIONS)
    if cmd == "status":
        have = load_chunks()
        t = T.todo(dec, have, retry_failed=False)
        print({"decisions": len(dec), "in_chunks": len(have), "not_yet_fetched": len(t),
               "chunk_statuses": T.counts(have) if len(have) else {}})
    elif cmd == "run":
        have = load_chunks()
        t = T.todo(dec, have, retry_failed="--no-retry" not in argv, newest_first="--oldest-first" not in argv,
                   since=opt("--since"), limit=int(opt("--limit", 0)) or None)
        if opt("--listing"):
            t = t[t["record_id"].str.startswith(opt("--listing") + "|")]
        print(f"{len(t)} decisions to fetch, about {len(t) / 60:.0f} minutes at one request a second", flush=True)
        process(t, CHUNKS, ign)
    elif cmd == "sample":
        s = spread_sample(dec, int(argv[1]))
        out = "out/text_sample"
        process(s, out, ign, chunk=10)
        res = load_chunks(out).merge(dec[["record_id", "listing", "year", "case_name", "document_url"]], on="record_id")
        res.to_parquet("out/text_sample.parquet", index=False)
        print(res.groupby(["listing", "text_status"]).size())
        print("chars: median", int(res["text_chars"].median()), "mean", int(res["text_chars"].mean()))
    elif cmd == "merge":
        have = load_chunks()
        old = pd.read_parquet(FINAL) if os.path.exists(FINAL) else pd.DataFrame(columns=T.COLS)
        m = T.merge(old, have)
        assert m["record_id"].is_unique and len(m) >= len(old)
        m.to_parquet(FINAL, index=False, row_group_size=2000)
        print(f"wrote {FINAL}: {len(m)} rows", T.counts(m))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
