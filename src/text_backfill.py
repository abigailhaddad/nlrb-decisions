"""Backfill decision text for the decisions that have none yet. Resumable, polite, small on disk.

    python src/text_backfill.py run [--limit N] [--listing board|unpublished|alj] [--since YYYY-MM-DD]
                                    [--oldest-first] [--no-retry] [--ignore-robots]
    python src/text_backfill.py sample N [--ignore-robots]   # N decisions spread over listings and years -> out/text_sample/
    python src/text_backfill.py status
    python src/text_backfill.py merge   # chunks (+ published text.parquet if present locally) -> out/text.parquet
    python src/text_backfill.py publish # merge the chunks into the text.parquet on Hugging Face and upload it
    python src/text_backfill.py ci --minutes 320 --publish-every 60 [--ignore-robots]

`ci` is what .github/workflows/text-backfill.yml runs: it downloads decisions.parquet and text.parquet from
Hugging Face, fetches the decisions with no text yet (and retries failures) newest first, and every
--publish-every minutes merges what it has fetched into a fresh download of text.parquet and uploads it. It
stops fetching after --minutes, publishes once more and exits, so a GitHub job (6 hours at most) loses at most
one interval of work if it is killed. A failed try never replaces a row that has text (merge_keep_done), and a
publish that would shrink the table stops. Exits 1 if NLRB answered 403/429 too many times in a row.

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
import glob, os, sys, time
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import decision_text as T

CHUNK = 200
CONSECUTIVE_STOP = 5
DECISIONS = "out/decisions.parquet"
CHUNKS = "out/text_chunks"
FINAL = "out/text.parquet"
REPO = "abigailhaddad/nlrb-decisions"
HF = f"https://huggingface.co/datasets/{REPO}/resolve/main/"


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


def process(todo, chunk_dir, ignore_robots, chunk=CHUNK, session=None, stop_at=None, every=None, on_tick=None):
    """Fetch each row of todo, writing a chunk every `chunk` rows. stop_at: a time.time() after which no new
    fetch starts. every/on_tick: call on_tick() (after flushing the buffer) each `every` seconds.
    Returns (done, blocked)."""
    buf, bad, done, blocked = [], 0, 0, False
    tick = time.time()
    try:
        for r in todo.itertuples():
            if stop_at and time.time() >= stop_at:
                print(f"time is up after {done} decisions", flush=True)
                break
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
                blocked = True
                break
            if on_tick and every and time.time() - tick >= every:
                if buf:
                    write_chunk(buf, chunk_dir)
                    buf = []
                on_tick()
                tick = time.time()
    finally:
        if buf:
            write_chunk(buf, chunk_dir)
    return done, blocked


def read_published(name="text.parquet"):
    """A file from the Hugging Face dataset; for text.parquet, an empty table if it does not exist yet."""
    from hf_retry import hf_retry
    try:
        return hf_retry(pd.read_parquet, HF + name)
    except Exception as e:
        code = getattr(getattr(e, "response", None), "status_code", None) or getattr(e, "code", None)
        if name == "text.parquet" and code == 404:
            return pd.DataFrame(columns=T.COLS)
        raise


def publish(chunk_dir=None, out=None, read=read_published, upload=True):
    """Merge the chunks into a fresh copy of the published text.parquet, write it to out and upload it.
    Reading it fresh keeps rows the daily refresh added since this run started."""
    chunk_dir, out = chunk_dir or CHUNKS, out or FINAL
    have = load_chunks(chunk_dir)
    if not len(have):
        print("publish: no chunks, nothing to do", flush=True)
        return None
    old = read()
    m = T.merge_keep_done(old, have)
    if len(m) < len(old) or not m["record_id"].is_unique:
        sys.exit(f"STOP: merged table has {len(m)} rows (published {len(old)}) or repeated ids; nothing uploaded")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    m.to_parquet(out, index=False, row_group_size=2000)
    added = len(m) - len(old)
    print(f"publish: {len(m)} rows ({added:+d}), {len(have)} from this backfill;", T.counts(m), flush=True)
    if not upload:
        return m
    from hf_retry import require_token
    require_token()
    if not os.environ.get("HF_TOKEN"):
        print("publish: HF_TOKEN is not set, so nothing was uploaded", flush=True)
        return m
    from huggingface_hub import HfApi
    from hf_retry import hf_retry
    hf_retry(HfApi().upload_file, path_or_fileobj=out, path_in_repo="text.parquet", repo_id=REPO,
             repo_type="dataset", commit_message=f"Text backfill: {len(m)} rows ({added:+d})")
    return m


def main(argv):
    cmd = argv[0] if argv else "status"
    opt = lambda f, d=None: argv[argv.index(f) + 1] if f in argv else d
    ign = "--ignore-robots" in argv
    try:
        return _main(cmd, argv, opt, ign)
    except T.Blocked as e:
        sys.exit(f"STOP: robots.txt disallows {e}. Nothing fetched. Pass --ignore-robots only if you have decided to; see README.md.")


def _main(cmd, argv, opt, ign):
    if cmd == "publish":
        publish()
        return
    if cmd == "ci":
        return ci(float(opt("--minutes", 320)), float(opt("--publish-every", 60)), ign)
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


def ci(minutes, every_minutes, ignore_robots, read=read_published, upload=True):
    if upload:
        from hf_retry import require_token
        require_token()
    start = time.time()
    dec = read("decisions.parquet")
    have = T.merge_keep_done(read(), load_chunks(CHUNKS))
    t = T.todo(dec, have, retry_failed=True, newest_first=True)
    print(f"{len(dec)} decisions, {len(have)} text rows, {len(t)} to fetch (about {len(t) / 3600:.1f} hours at one "
          f"a second); fetching for at most {minutes:.0f} minutes, publishing every {every_minutes:.0f}", flush=True)
    if not len(t):
        return
    pub = lambda: publish(read=read, upload=upload)
    done, blocked = process(t, CHUNKS, ignore_robots, stop_at=start + minutes * 60, every=every_minutes * 60, on_tick=pub)
    pub()
    left = len(t) - done
    print(f"fetched {done}; {left} left for the next run", flush=True)
    if blocked:
        sys.exit("NLRB refused repeated requests (403/429); stopped early")


if __name__ == "__main__":
    main(sys.argv[1:])
