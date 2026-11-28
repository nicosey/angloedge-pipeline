"""
Enrich the backlog: unenriched non-routine RNS announcements, plus every row
enriched under an older prompt (ai.RNS_PROMPT_VERSION), which is re-enriched in
place with the current prompt.

Usage:
  python3 enrich_backlog.py              Guard the backlog from Telegram, then enrich it
  python3 enrich_backlog.py --dry-run    Report what would be guarded and enriched; write nothing,
                                         call no model
  python3 enrich_backlog.py --limit N    Enrich at most N rows (the Telegram guard still covers
                                         the whole backlog)
  python3 enrich_backlog.py --force      Run inside the RNS collector's window (testing only)
  python3 enrich_backlog.py --workers N  Concurrent model calls (default ENRICH_WORKERS, 1). Needs
                                         Ollama started with OLLAMA_NUM_PARALLEL >= N; measure first
                                         with: python3 enrich_diagnostics.py --throughput
  python3 enrich_backlog.py --skip-sample-check
                                         Re-enrich older-prompt rows without an approved sample
                                         audit (see below). Don't.
  python3 enrich_backlog.py --clear-routine [--dry-run]
                                         Only clear the enrichment on rows that a newer
                                         routine_filings pattern now classes as routine (any time
                                         of day; every full run also does this first)

Selection and enrichment are the live path: db.get_unenriched_rns with
include_stale=True (routine filings and excluded accounts never sent; rows that
became routine after enrichment keep what they have), ai.enrich_rns_with_llm
(with each company's earlier announcements as context) and db.update_rns_enrichment,
which stamps the current version. Newest first. A re-enriched row keeps its old
enrichment until the new one is saved, so a failed call loses nothing.

Sample gate: rows enriched under an older prompt are re-enriched only when
audits/ holds an approved sample audit for the current prompt version
(enrich_diagnostics.py --sample-audit, hand-read, then "approved": true). Without
one, the run enriches only never-enriched rows and says why. A bulk
re-enrichment takes ~11 hours; each of the last three found its next problem
only afterwards, so the sample comes first.

Telegram guard: before any enrichment, every eligible row older than
GUARD_AGE_HOURS (or with an unparseable timestamp) that has never been sent gets
telegram_published_at set to the run time, in one transaction. It covers the
whole backlog even under --limit, because once the blocklist is live the
half-hourly job would otherwise enrich old rows and post them as news.

Resumable: enriched rows drop out of the selection, so an interrupted run loses
at most the call in progress. Rows that fail are not retried within a run.
Like recover_headlines.py, it refuses to start during the collector's
07:00–16:30 window and stops cleanly before it opens.
"""
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import ai
import db
from config import OLLAMA_ENRICH_MODEL, log
from export_companies import parse_timestamp
from recover_headlines import in_collector_window, QUIET_START, QUIET_END

GUARD_AGE_HOURS = 24
BATCH_SIZE = 10
MAX_CONSECUTIVE_FAILURES = 20     # model down or unparseable output: stop
ENRICH_WORKERS = int(os.environ.get("ENRICH_WORKERS", "1"))


def eligible_rows(con, include_stale=True):
    """Rows to (re-)enrich: rns_number, timestamp, category, telegram_published_at, stale."""
    con.create_function("routine_type", 2, db.routine_type, deterministic=True)
    con.create_function("excluded_account", 2, db.excluded_sql, deterministic=True)
    cur = con.execute(
        "SELECT rns_number, timestamp, category, telegram_published_at, "
        "       impact_score IS NOT NULL FROM rns_announcements "
        + (f"WHERE {db.ENRICH_WORK_SQL} OR {db.STALE_ENRICHMENT_SQL}" if include_stale
           else f"WHERE {db.ENRICH_WORK_SQL}"),
        (db.RNS_PROMPT_VERSION,) if include_stale else ())
    return [dict(zip(("rns_number", "timestamp", "category", "telegram_published_at", "stale"), r))
            for r in cur.fetchall()]


def _get_work(limit, skip, include_stale=True):
    return db.get_unenriched_rns(limit=limit, skip=skip, include_stale=include_stale)


def stale_allowed(skip_check=False):
    """(allowed, reason): may this run re-enrich older-prompt rows?"""
    if skip_check:
        return True, "--skip-sample-check"
    from enrich_diagnostics import approved_sample
    path = approved_sample(db.RNS_PROMPT_VERSION)
    if path:
        return True, f"approved sample {os.path.basename(path)}"
    return False, (f"no approved sample audit for prompt v{db.RNS_PROMPT_VERSION} in audits/ — run "
                   "enrich_diagnostics.py --sample-audit first; only never-enriched rows this run")


def rows_to_guard(rows, now):
    cutoff = now - timedelta(hours=GUARD_AGE_HOURS)
    out = []
    for r in rows:
        if r["telegram_published_at"] is not None:
            continue
        ts = parse_timestamp(r["timestamp"])
        if ts is None or ts < cutoff:
            out.append(r["rns_number"])
    return out


def apply_guard(con, rns_numbers, run_time):
    with con:
        con.executemany(
            "UPDATE rns_announcements SET telegram_published_at=? "
            "WHERE rns_number=? AND telegram_published_at IS NULL",
            [(run_time, n) for n in rns_numbers])


def _run_batch(batch, enrich_fn, pool):
    """{rns_number: enrichment} for a batch: one model call per row, `pool` workers at a time.
    Only model calls run in worker threads; every DB read and write stays on this thread."""
    if pool is None:
        return dict(enrich_fn(batch))
    out = {}
    for pairs in pool.map(lambda ann: enrich_fn([ann]), batch):
        out.update(dict(pairs))
    return out


def enrich(limit=None, force=False, now=datetime.now, get=None, enrich_fn=None, save=None, workers=1,
           include_stale=True):
    """Enrich newest-first in batches; returns a Counter of outcomes."""
    get = get or (lambda limit, skip: _get_work(limit, skip, include_stale))
    enrich_fn = enrich_fn or ai.enrich_rns_with_llm
    save = save or db.update_rns_enrichment
    batch_size = max(BATCH_SIZE, workers * 4)
    pool = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    try:
        return _enrich_loop(limit, force, now, get, enrich_fn, save, batch_size, pool)
    finally:
        if pool:
            pool.shutdown(wait=True)


def _enrich_loop(limit, force, now, get, enrich_fn, save, batch_size, pool):
    counts, failed, consecutive = Counter(), set(), 0
    started = time.monotonic()
    while limit is None or counts["enriched"] + counts["failed"] < limit:
        if not force and in_collector_window(now()):
            log(f"⏸  Stopping before the RNS collector's window ({QUIET_START:%H:%M}). "
                f"Progress is saved — re-run after {QUIET_END:%H:%M} to continue.")
            counts["stopped_for_window"] = 1
            break
        size = batch_size if limit is None else min(batch_size, limit - counts["enriched"] - counts["failed"])
        batch = get(limit=size, skip=frozenset(failed))
        if not batch:
            break
        results = _run_batch(batch, enrich_fn, pool)
        for ann in batch:
            e = results.get(ann["rns_number"])
            if e:
                save(ann["rns_number"], e["impact_score"], e["insight"], e["key_themes"])
                counts["enriched"] += 1
                counts[f"score_{e['impact_score']}"] += 1
                consecutive = 0
            else:
                failed.add(ann["rns_number"])
                counts["failed"] += 1
                consecutive += 1
        done = counts["enriched"] + counts["failed"]
        rate = (time.monotonic() - started) / done
        log(f"  … {counts['enriched']} enriched, {counts['failed']} failed  ({rate:.1f}s/row)")
        if consecutive >= MAX_CONSECUTIVE_FAILURES:
            log(f"🛑 {consecutive} consecutive failures — is Ollama running? Stopping; progress is saved.")
            counts["aborted"] = 1
            break
    return counts


def main(argv):
    dry_run, force = "--dry-run" in argv, "--force" in argv
    if "--clear-routine" in argv:
        # One quick transaction, safe at any time of day; no model calls.
        db.init_db()
        n = db.clear_routine_enrichment(dry_run=dry_run)
        log(f"🧹 Enriched rows now routine: {n} " + ("would be cleared (dry run)" if dry_run else "cleared"))
        return 0
    limit, workers = None, ENRICH_WORKERS
    if "--workers" in argv:
        try:
            workers = int(argv[argv.index("--workers") + 1])
        except (IndexError, ValueError):
            raise SystemExit("--workers needs a positive integer")
    if workers < 1:
        raise SystemExit("--workers needs a positive integer")
    if "--limit" in argv:
        try:
            limit = int(argv[argv.index("--limit") + 1])
            if limit < 1:
                raise ValueError
        except (IndexError, ValueError):
            raise SystemExit("--limit needs a positive integer")
    if not dry_run and not force and in_collector_window(datetime.now()):
        log(f"The RNS collector runs until 16:30 — start after {QUIET_END:%H:%M} "
            f"(or pass --force for a small test).")
        return 1

    db.init_db()
    n = db.clear_routine_enrichment(dry_run=dry_run)
    log(f"🧹 Enriched rows now routine: {n} " + ("would be cleared" if dry_run else "cleared"))
    include_stale, why = stale_allowed("--skip-sample-check" in argv)
    log(("✅ Re-enriching older-prompt rows: " if include_stale else "⏸  Not re-enriching: ") + why)
    con = db._connect()
    try:
        rows = eligible_rows(con, include_stale)
        guard = rows_to_guard(rows, datetime.now())
        by_cat = Counter((r["category"] or "(none)") for r in rows)
        stale = sum(1 for r in rows if r["stale"])
        log(f"🔎 To enrich: {len(rows)}  ({len(rows) - stale} new, {stale} re-enriched from an older "
            f"prompt)  — model {OLLAMA_ENRICH_MODEL}, prompt v{db.RNS_PROMPT_VERSION}")
        for cat, n in by_cat.most_common():
            log(f"    {n:6}  {cat}")
        log(f"🛡  Telegram guard: {len(guard)} row(s) older than {GUARD_AGE_HOURS}h "
            + ("would be marked" if dry_run else "to mark") + " as published")
        if dry_run:
            log(f"Would enrich {min(len(rows), limit) if limit else len(rows)} row(s). Dry run — nothing written.")
            return 0
        run_time = datetime.now().isoformat(timespec="seconds")
        apply_guard(con, guard, run_time)
        log(f"   guarded at {run_time}")
    finally:
        con.close()

    log(f"⚙️  {workers} worker(s)")
    counts = enrich(limit=limit, force=force, workers=workers, include_stale=include_stale)
    log("")
    log(f"Enriched: {counts['enriched']}")
    log(f"Failed:   {counts['failed']}  (left unenriched; retried on the next run)")
    scores = {k[6:]: v for k, v in counts.items() if k.startswith("score_")}
    if scores:
        log("Scores:   " + "  ".join(f"{s}:{n}" for s, n in sorted(scores.items(), key=lambda x: int(x[0]))))
    con = db._connect()
    try:
        log(f"Remaining: {len(eligible_rows(con, include_stale))}")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
