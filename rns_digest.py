"""
Daily digest of the day's highest-impact UK market announcements (RNS and other
wires), published to the site.

Usage:
  python3 rns_digest.py                    Write the digest into the site repo, commit and push
  python3 rns_digest.py --dry-run          Print the posts; write nothing
  python3 rns_digest.py --date 2026-11-23  Digest for another day
  python3 rns_digest.py --top N            Number of announcements (default DIGEST_TOP, 3)
  python3 rns_digest.py --min-score S      Lowest score included (default DIGEST_MIN_SCORE, 7)
  python3 rns_digest.py --telegram         Also send the digest to Telegram (once per day)

Writes, inside GITHUB_REPO_PATH:
  <data dir>/announcements-today.json  (data dir = parent of GITHUB_COMPANIES_DIR, as for
                                export_companies.py). The site renders it at
                                /announcements/today (page) and /announcements/today.txt (posts).

announcements-today.json holds the date, the items, and "posts": the ready-to-post blocks
for the X bot, each at most POST_LIMIT characters as X counts them (URLs 23,
emoji and most symbols 2). /announcements/today.txt is the posts joined by a line holding
only "---". A day with nothing scored DIGEST_MIN_SCORE+ (weekends) writes an
empty digest for that date, so the bot never reposts a previous day.

Only our own stored fields are used: ticker, company name, headline, score and
the generated insight. No announcement text and no outbound announcement links.
"Today" is the announcement's own timestamp, not when it was enriched.
"""
import html
import json
import os
import re
import sys
from datetime import date, datetime

import db
from excluded_accounts import is_excluded
from routine_filings import routine_type
from config import log
from export_companies import (DEFAULT_COMPANIES_DIR, INDEX_FILENAME, clean_insight, commit_and_push, display_name,
                              parse_timestamp, read_text, serialise, write_if_changed)

DIGEST_TOP = int(os.environ.get("DIGEST_TOP", "3"))   # lead + 3 + link: a five-post thread
DIGEST_MIN_SCORE = int(os.environ.get("DIGEST_MIN_SCORE", "7"))
DIGEST_FILENAME = "announcements-today.json"
SENT_DIR = os.path.join("output", "digest")

POST_LIMIT = 280
POST_DELIMITER = "---"
TITLE = "Today's highest-impact UK market announcements 📋"
FOOTER = "Analysis for {n} UK companies → angloedge.com/announcements/today"


# ── selection ───────────────────────────────────────────────

def rows_for_day(con, day, min_score):
    """Enriched, non-routine rows announced on `day` with score >= min_score, best first.
    Routine filings (routine_filings.py) never make the digest, whatever their score."""
    cur = con.execute(
        "SELECT rns_number, timestamp, company_name, ticker, headline, impact_score, insight, url, category "
        "FROM rns_announcements WHERE impact_score IS NOT NULL AND impact_score >= ?",
        (min_score,))
    keys = ("rns_number", "timestamp", "company_name", "ticker", "headline", "impact_score", "insight", "url",
            "category")
    out = []
    for r in cur.fetchall():
        row = dict(zip(keys, r))
        if is_excluded(row["ticker"], row["url"]) or routine_type(row["headline"], row["category"]):
            continue
        ts = parse_timestamp(row["timestamp"])
        if ts is not None and ts.date() == day:
            row["_ts"] = ts
            out.append(row)
    out.sort(key=lambda r: (-r["impact_score"], -r["_ts"].timestamp(), r["rns_number"]))
    return out


def pick(rows, top):
    """Top rows, at most one per company (its highest-scoring, then latest)."""
    seen, out = set(), []
    for r in rows:
        key = (r["ticker"] or r["company_name"] or "").upper()
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
        if len(out) == top:
            break
    return out


# ── text ────────────────────────────────────────────────────

def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").casefold()).strip()


def display_headline(headline, company):
    """Drop a leading 'Company Name:' that repeats the company (as the site does)."""
    headline = (headline or "").strip()
    m = re.match(r"^\s*([^:]{2,80}?)\s*:\s+(.+)$", headline, re.S)
    if m and company:
        prefix, core = _norm(m.group(1)), _norm(company)
        for suffix in (" plc", " limited", " ltd", " group plc", " group"):
            core = core[: -len(suffix)] if core.endswith(suffix) else core
            prefix = prefix[: -len(suffix)] if prefix.endswith(suffix) else prefix
        if prefix and (prefix == core or (core.startswith(prefix) and len(prefix.split()[0]) >= 3)):
            return m.group(2).strip()
    return headline


def company_count_label(n):
    """1722 -> '1,700+'; small numbers stay exact."""
    if n < 100:
        return str(n)
    return f"{n // 100 * 100:,}+"


# X's weighted length (twitter-text v3): code points in these ranges weigh 1,
# everything else (most symbols, CJK, emoji) 2; any URL weighs 23.
_LIGHT_RANGES = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))
_URL_RE = re.compile(r"(?:https?://)?(?:[a-z0-9-]+\.)+(?:com|co\.uk|uk|org|net|io)(?:/[^\s]*)?", re.I)
_EMOJI_SEQ_RE = re.compile(r"[\U0001F000-\U0001FAFF☀-➿][️‍\U0001F3FB-\U0001F3FF"
                           r"\U0001F000-\U0001FAFF☀-➿]*")


def x_length(text):
    """Length of `text` as X counts it."""
    n, pos = 0, 0
    for m in _URL_RE.finditer(text):
        n += _plain_length(text[pos:m.start()]) + 23
        pos = m.end()
    return n + _plain_length(text[pos:])


def _plain_length(text):
    text = _EMOJI_SEQ_RE.sub("\x00\x00", text)          # each emoji sequence weighs 2
    return sum(1 if c == "\x00" or any(a <= ord(c) <= b for a, b in _LIGHT_RANGES) else 2
               for c in text)


def _fit(text, budget):
    """Trim text to `budget` (X length): whole sentences if possible, else words + '…'."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if x_length(text) <= budget:
        return text
    kept = ""
    for s in re.split(r"(?<=[.!?])\s+", text):
        candidate = f"{kept} {s}".strip()
        if x_length(candidate) > budget:
            break
        kept = candidate
    if kept:
        return kept
    out = ""
    for w in text.split(" "):
        candidate = f"{out} {w}".strip()
        if x_length(candidate + "…") > budget:
            break
        out = candidate
    return (out.rstrip(",;:—- ") + "…") if out else ""


def item_post(item):
    """One post for one announcement, within POST_LIMIT: who, the headline, our
    insight. No score: a bare "9/10" means nothing to a reader who doesn't know
    the scale, and the insight carries the weight (the site page shows scores)."""
    lead = f"${item['ticker']} {item['company']}" if item["ticker"] else item["company"]
    lead = _fit(lead, POST_LIMIT // 2)
    headline = _fit(item["headline"], POST_LIMIT - x_length(lead) - 1)
    post = f"{lead}\n{headline}"
    budget = POST_LIMIT - x_length(post) - 1
    insight = _fit(item["insight"], budget) if item["insight"] and budget > 20 else ""
    return f"{post}\n{insight}" if insight else post


def _no_delimiter_lines(post):
    return "\n".join(line for line in post.split("\n") if line.strip() != POST_DELIMITER)


def build_posts(items, company_count, lead=None):
    """The lead post (what the day was about) if there is one, one post per
    announcement, then the link post. Every post stands alone within POST_LIMIT."""
    posts = ([lead] if lead else []) + [item_post(i) for i in items]
    posts.append(FOOTER.format(n=company_count_label(company_count)))
    posts = [_no_delimiter_lines(p) for p in posts]
    too_long = [x_length(p) for p in posts if x_length(p) > POST_LIMIT]
    if too_long:
        raise ValueError(f"post over {POST_LIMIT}: {too_long}")
    return posts


def items_from_rows(rows, slugs):
    return [{
        "ticker":    r["ticker"] or "",
        "company":   display_name(r["company_name"] or "") or r["ticker"] or "",
        "slug":      slugs.get(r["ticker"]),
        "score":     r["impact_score"],
        "headline":  display_headline(r["headline"], r["company_name"]),
        "insight":   clean_insight(r["insight"]),
        "category":  r.get("category") or "",
        "timestamp": r["_ts"].isoformat(timespec="seconds"),
    } for r in rows]


# ── lead post ───────────────────────────────────────────────
# One or two generated sentences on what the day was about, from the selected
# announcements only (company, headline, insight; no internal category labels,
# which the model would echo). The model first names the larger event each
# announcement is a step in, then writes the lead from what they share. The text
# is checked mechanically; if it fails, the thread has no lead post at all
# (restating the top item would only duplicate the next post).

LEAD_TIMEOUT = 120

_LEAD_PROMPT = """\
You are writing the opening post of a daily thread about UK stock market
announcements. Below are today's {n} highest-impact announcements. You know only
what is below.

{items}

Step 1. For each announcement, decide what larger event it is a step in, in two to
four plain words: for example "takeover", "fundraise", "share suspension",
"board change", "results", "strategic review", "merger". Announcements about a
scheme document, Rule 15 proposals, court meetings or sanction, regulatory
conditions for a deal, an offer, or a delisting after an offer are all steps in a
takeover.

Step 2. Write the lead: ONE or TWO short sentences, at most 200 characters, about
what the announcements have in common as events. Do not summarise them one by one.
If two or more are steps in the same kind of event, say how many and what is
happening, for example "Three UK takeovers advanced today." or "Two takeovers moved
forward while a third company suspended its shares for a fundraise." If they share
nothing, say what the most important single event of the day was.

Rules for the lead — follow all of them:
- Use only what is above. Never name a company, person, sector, amount, date or
  place that does not appear above, and never describe what a company does.
- Never mention markets, prices, investors' mood or the wider economy.
- The only numbers allowed are counts of the announcements above; count carefully.
- Do not guess outcomes, reasons or terms that are not stated above.
- Never mention scores, ratings, categories, notes, filings being routine or
  uncategorised, or anything about how this list was made.
- Do not start with "Today's announcements" or "This"; no hashtags, emoji, links or
  quotation marks.

Respond with ONLY a JSON object, no markdown:
{{"events": ["<event for announcement 1>", ...], "lead": "<the lead>"}}"""

_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                 "seven": 7, "eight": 8, "nine": 9, "ten": 10, "single": 1, "both": 2}
_LEAD_ALWAYS_OK = {"uk", "i"}
_LEAD_BANNED_RE = re.compile(r"https?://|www\.|#\w|\bthis (announcement|headline|filing)\b"
                             r"|\b(headline|the title)\b", re.I)
# Internal vocabulary that must never reach public output: category labels and
# their placeholder, routine-filing classification, scores, prompt versions.
INTERNAL_JARGON_RE = re.compile(
    r"\buncategori[sz]ed\b|\bcategor(y|ies|ised|ized)\b|\broutine\b|\bscor(e|es|ed|ing)\b"
    r"|\brat(ed|ing|ings)\b|\d+\s*/\s*10\b|\bout of (10|ten)\b|\bimpact\b|\bversion\b"
    r"|\bv\d\b|\benrich|\bprompt\b|\binsights?\b|\bnotes?\b|\bhighest-impact\b", re.I)


def lead_prompt(items):
    lines = []
    for n, i in enumerate(items, 1):
        who = f"{i['company']} ({i['ticker']})" if i["ticker"] else i["company"]
        lines.append(f"{n}. {who}: {i['headline']}" + (f"\n   {i['insight']}" if i["insight"] else ""))
    return _LEAD_PROMPT.format(n=len(items), items="\n".join(lines))


def parse_lead(raw):
    """The "lead" from the model's JSON reply (or the bare text if it isn't JSON)."""
    if not raw:
        return None
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        try:
            lead = json.loads(m.group(0)).get("lead")
            return lead if isinstance(lead, str) else None
        except (ValueError, AttributeError):
            return None
    return None if "{" in raw else raw         # half a JSON object is not a lead


def check_lead(text, items):
    """The cleaned lead, or None if it breaks a rule we can check mechanically."""
    if not text:
        return None
    text = re.sub(r"\s+", " ", text).strip().strip('"\'“”‘’').strip()
    if (not text or x_length(text) > 240 or _LEAD_BANNED_RE.search(text) or _URL_RE.search(text)
            or INTERNAL_JARGON_RE.search(text)):
        return None
    if len(re.findall(r"[.!?](?:\s|$)", text)) > 2:
        return None
    source = " ".join(f"{i['company']} {i['ticker']} {i['headline']} {i['insight']}"
                      for i in items).lower()
    allowed = set(range(1, len(items) + 1))          # a count of the listed announcements
    for d in re.findall(r"\d+(?:[.,]\d+)?", text):
        if d.lower() not in source and not (d.isdigit() and int(d) in allowed):
            return None
    for w in re.findall(r"[a-z]+", text.lower()):
        if w in _NUMBER_WORDS and _NUMBER_WORDS[w] not in allowed and w not in source:
            return None
    # Capitalised words mid-sentence are names: each must come from the input.
    for m in re.finditer(r"(?<![.!?]\s)\b([A-Z][\w&'’-]*)", text):
        if m.start() == 0 or m.group(1).lower() in _LEAD_ALWAYS_OK:
            continue
        if re.sub(r"['’]s$", "", m.group(1).lower()) not in source:
            return None
    return text


def write_lead(items, call=None):
    """Generated lead, or None: then the thread starts with the first announcement."""
    if not items:
        return None
    if call is None:
        import ai
        from config import OLLAMA_ENRICH_MODEL
        call = lambda prompt: ai._ollama_call(prompt, max_tokens=250, model=OLLAMA_ENRICH_MODEL,
                                              timeout=LEAD_TIMEOUT)
    raw = call(lead_prompt(items))
    lead = check_lead(parse_lead(raw), items)
    if raw and not lead:
        log(f"  ⚠ Lead post rejected; thread starts with the first announcement: {raw!r}")
    return lead


def build_digest(rows, slugs, company_count, day, now=None, lead=None):
    items = items_from_rows(rows, slugs)
    posts = build_posts(items, company_count, lead) if items else []
    return {
        "date":         day.isoformat(),
        "generated_at": (now or datetime.now()).isoformat(timespec="seconds"),
        "lead":         lead if posts and lead else None,
        "items":        items,
        "posts":        posts,
    }


def format_telegram(digest):
    """The full digest as one Telegram HTML message (insights untrimmed)."""
    e = lambda t: html.escape(t, quote=False)       # Telegram HTML: only &, <, >
    parts = [e(TITLE) + (f"\n{e(digest['lead'])}" if digest.get("lead") else "")]
    for i in digest["items"]:
        lead = f"${e(i['ticker'])} {e(i['company'])}" if i["ticker"] else e(i["company"])
        block = [f"{lead} — {i['score']}/10", e(i["headline"])]
        if i["insight"]:
            block.append(e(i["insight"]))
        parts.append("\n".join(block))
    parts.append(e(digest["posts"][-1]))
    return f"\n{POST_DELIMITER}\n".join(parts)


# ── site repo ───────────────────────────────────────────────

def site_paths(repo_path, companies_rel):
    data_rel = os.path.dirname(companies_rel.rstrip("/\\"))
    return {
        "digest_rel": os.path.join(data_rel, DIGEST_FILENAME),
        "index":      os.path.join(repo_path, data_rel, INDEX_FILENAME),
    }


def load_index(index_path):
    """(ticker → slug for companies with a page, company count) from companies-index.json."""
    raw = read_text(index_path)
    if raw is None:
        return {}, None
    try:
        index = json.loads(raw)
    except ValueError:
        return {}, None
    return {c["ticker"]: c["slug"] for c in index if c.get("ticker") and c.get("slug")}, len(index)


def write_digest(digest, repo_path, digest_rel, branch, dry_run, git=None, generated=None):
    """Write announcements-today.json if its content changed, then commit and push it.
    The clone is repaired and synced with origin first (site_repo), so the
    comparison is against origin's copy and a stuck rebase can't swallow the write."""
    import site_repo
    generated = generated if generated is not None else [digest_rel]
    if not dry_run:
        site_repo.recover(repo_path, generated, git)
        site_repo.sync(repo_path, branch, generated, git)
    path = os.path.join(repo_path, digest_rel)
    existing = read_text(path)
    if existing is not None:
        try:
            old = json.loads(existing)
            if {k: v for k, v in old.items() if k != "generated_at"} == \
               {k: v for k, v in digest.items() if k != "generated_at"}:
                log(f"  ℹ {digest_rel}: unchanged")
                return "unchanged"
        except ValueError:
            pass
    status = write_if_changed(path, serialise(digest), dry_run)
    if dry_run:
        log(f"  ℹ {digest_rel}: would be {status} [DRY RUN]")
        return status
    message = f"announcements: digest for {digest['date']} ({len(digest['items'])} announcement(s))"
    kwargs = {"git": git} if git else {}
    commit_and_push(repo_path, branch, [digest_rel], message, generated=generated, **kwargs)
    return status


# ── run ─────────────────────────────────────────────────────

def sent_marker(day):
    return os.path.join(SENT_DIR, f"{day.isoformat()}.sent")


def parse_args(argv):
    def value(name, cast):
        i = argv.index(name)
        try:
            return cast(argv[i + 1])
        except (IndexError, ValueError):
            raise SystemExit(f"{name} needs a value")
    opts = {"dry_run": "--dry-run" in argv, "telegram": "--telegram" in argv, "day": date.today(),
            "top": DIGEST_TOP, "min_score": DIGEST_MIN_SCORE}
    if "--date" in argv:
        opts["day"] = value("--date", date.fromisoformat)
    if "--top" in argv:
        opts["top"] = value("--top", int)
    if "--min-score" in argv:
        opts["min_score"] = value("--min-score", int)
    if opts["top"] < 1:
        raise SystemExit("--top needs a positive integer")
    return opts


def send_telegram(digest, day, deliver=None):
    if not digest["items"]:
        log("  ℹ Telegram: nothing to send")
        return True
    if os.path.exists(sent_marker(day)):
        log(f"⏭  Telegram digest for {day} already sent ({sent_marker(day)}). Delete it to resend.")
        return False
    if deliver is None:
        from delivery import make_delivery
        deliver = make_delivery("telegram", dry_run=False).send
    if not deliver(format_telegram(digest)):
        log("❌ Telegram digest not sent.")
        return False
    os.makedirs(SENT_DIR, exist_ok=True)
    with open(sent_marker(day), "w") as f:
        f.write(datetime.now().isoformat(timespec="seconds") + "\n")
    log(f"  ✅ Telegram digest for {day} sent")
    return True


def main(argv, deliver=None, git=None, lead_call=None):
    opts = parse_args(argv)
    day = opts["day"]
    repo_path = os.environ.get("GITHUB_REPO_PATH", "")
    companies_rel = os.environ.get("GITHUB_COMPANIES_DIR", DEFAULT_COMPANIES_DIR)
    branch = os.environ.get("GITHUB_BRANCH", "main")
    if not repo_path or not os.path.isdir(os.path.join(repo_path, ".git")):
        log("❌ GITHUB_REPO_PATH must point at the site repo")
        return 1
    import alerts
    try:
        rc = _run(opts, repo_path, companies_rel, branch, deliver, git, lead_call)
    except Exception as e:       # any failure: the site would silently go stale
        log(f"❌ Digest publish failed: {e}")
        if not opts["dry_run"]:
            alerts.failure("digest", f"Digest publish failed: {e}")
        return 1
    if not opts["dry_run"]:
        alerts.resolved("digest")
    return rc


def _run(opts, repo_path, companies_rel, branch, deliver, git, lead_call=None):
    import site_repo
    day = opts["day"]
    paths = site_paths(repo_path, companies_rel)
    slugs, count = load_index(paths["index"])

    db.init_db()
    con = db._connect()
    try:
        rows = pick(rows_for_day(con, day, opts["min_score"]), opts["top"])
        if count is None:     # no export yet: distinct tickers (an overcount)
            count = con.execute("SELECT COUNT(DISTINCT ticker) FROM rns_announcements "
                                "WHERE ticker IS NOT NULL AND ticker != ''").fetchone()[0]
    finally:
        con.close()

    items = items_from_rows(rows, slugs)
    lead = write_lead(items, call=lead_call)
    digest = build_digest(rows, slugs, count, day, lead=lead)
    log(f"📋 Digest for {day}: {len(digest['items'])} announcement(s) scored {opts['min_score']}+")
    for p in digest["posts"]:
        log(f"\n[{x_length(p)}/{POST_LIMIT}]\n{p}")
    write_digest(digest, repo_path, paths["digest_rel"], branch, opts["dry_run"], git=git,
                 generated=site_repo.generated_paths(companies_rel))
    if opts["telegram"] and not opts["dry_run"]:
        if not send_telegram(digest, day, deliver):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
