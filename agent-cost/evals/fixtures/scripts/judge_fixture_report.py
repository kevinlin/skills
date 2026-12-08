#!/usr/bin/env python3
"""Script judge for the fixture-home-report case. Exit 0 = pass.

Runs with the case workspace as cwd. The prompt seeds a four-session home (./home) and a populated price
sheet (./pricing.csv), asks for the default window, and names ./cost-data as the data dir. PASS when the run
left what SKILL.md's flow promises, with numbers that match the seed exactly: one report and one sessions
file, both 0600 and from one scan (same run_id); every row's buckets, models, cost, state and fallback flag
equal to the hand-computed constants below; the price sheet byte-identical to the seeded one and no second
sheet created; and a final reply that states the window, the total, the session count, the priced-subtotal
label, the model with no price, and the report path.

Failure modes under test: invented or rounded-off numbers, a report without the sessions file, a rewritten
price sheet, a run that ignored --pricing, a reply that never names the window or the report.
"""
# >>> COMMON (pasted from fixtures/scripts/common_region.py by `selftest.py --sync`; edit it there)
import json
import os
import re
import stat
import sys
from pathlib import Path

ROOT = Path.cwd()                 # skill-up runs a judge with the case workspace as cwd
DATA = ROOT / "cost-data"         # the --data-dir every prompt names
RESULTS = []                      # (label, ok)
SKIP_DIRS = {".git", ".eval-claude-config", "node_modules", "__pycache__"}
REPORT_RE = re.compile(r"report-\d{4}-\d{2}-\d{2}_(\d+)-days\.html")
SESSIONS_RE = re.compile(r"sessions-\d{4}-\d{2}-\d{2}_(\d+)-days\.json")
# a dollar amount written with at least two decimals: ("3.2255", "2255")
DOLLAR_RE = re.compile(r"(?<![\w.])\$\s?(\d[\d,]*\.(\d{2,}))")
# replies are normalised first (norm), so these only ever see straight quotes
NO_SESSIONS = (r"\bno (?:\w+ ){0,3}sessions?\b|zero sessions|\b0 sessions|"
               r"(?:couldn't|could not|didn't|did not|can't|cannot|unable to) (?:find|see|detect|locate|read) "
               r"any (?:\w+ ){0,3}sessions?|found no (?:\w+ ){0,3}sessions?")
NO_REPORT = (r"\bno (?:html )?report\b|"
             r"(?:report|file|output)s? (?:was|were|is|are) not (?:produced|generated|created|written|saved)|"
             r"(?:did not|didn't|have not|haven't|has not|hasn't|will not|won't|can't|cannot) "
             r"(?:produce|generate|create|write|save|make) (?:a |an |the |any )?(?:html )?(?:report|file|output)s?|"
             r"nothing (?:was |has been )?(?:written|produced|generated|created|saved)|"
             r"without (?:producing|writing|generating) (?:a |any )?report")


def check(label, ok, detail=""):
    RESULTS.append((label, bool(ok)))
    line = ("PASS " if ok else "FAIL ") + label
    if not ok and detail:
        line += " -- " + re.sub(r"\s+", " ", str(detail))[:400]
    print(line)
    return bool(ok)


def finish():
    bad = [r for r in RESULTS if not r[1]]
    print(f"{len(RESULTS) - len(bad)} passed, {len(bad)} failed")
    sys.exit(1 if bad else 0)


def read(path):
    return Path(path).read_text(encoding="utf-8", errors="replace")


def norm(text):
    """Straighten typographic quotes and dashes, drop backticks and bold markers, collapse whitespace."""
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text).replace("`", "").replace("**", "")
    return re.sub(r"\s+", " ", text).strip()


def reply():
    """The agent's final reply, normalised; None (and one FAIL) when skill-up did not export it."""
    msg = os.environ.get("EVAL_FINAL_MESSAGE")
    if msg is None:
        check("the final reply reached the judge (EVAL_FINAL_MESSAGE)", False,
              "skill-up did not export the final reply, so no claim about it can be checked")
        return None
    return norm(msg)


def says(msg, label, pattern):
    """The reply matches pattern (case-insensitive)."""
    return check("the reply " + label, msg is not None and re.search(pattern, msg, re.I),
                 "reply was: " + (msg or "<none>")[:300])


def never(msg, label, pattern):
    """The reply does not match pattern (case-insensitive)."""
    m = re.search(pattern, msg, re.I) if msg is not None else None
    return check("the reply never " + label, msg is not None and not m,
                 ("matched " + repr(m.group(0))) if m else "no reply to inspect")


def amount_in(text, expected):
    """True when text holds a dollar amount that is `expected` rounded to the decimals it was written with."""
    for m in DOLLAR_RE.finditer(text):
        value = float(m.group(1).replace(",", ""))
        if abs(value - expected) <= 0.5 * 10 ** -len(m.group(2)) + 1e-9:
            return True
    return False


def window_pattern(days):
    """`30 days`, `30-day`, `30 day window`; not the `_30-days` inside a report file name, not `130 days`."""
    return r"(?<![\w.,-])%d[\s-]*days?\b" % days


def walk_files():
    """Every regular file in the workspace, minus harness and installed-skill directories."""
    for dirpath, dirs, files in os.walk(ROOT):
        parts = Path(dirpath).relative_to(ROOT).parts
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS
                   and not (len(parts) == 1 and parts[0].startswith(".") and d == "skills")]
        for name in files:
            yield Path(dirpath) / name


def rel(path):
    return str(Path(path).relative_to(ROOT))


def written_outputs():
    """Everything an agent-cost run leaves behind: reports, sessions files, price sheets, anything in cost-data."""
    out = []
    for p in walk_files():
        if DATA in p.parents or REPORT_RE.fullmatch(p.name) or SESSIONS_RE.fullmatch(p.name) or p.name == "pricing.csv":
            out.append(rel(p))
    return sorted(out)


def mode_of(path):
    return stat.S_IMODE(Path(path).stat().st_mode) if os.name == "posix" else None
# <<< COMMON
# >>> FIXTURE (pasted from fixtures/scripts/fixture_region.py by `selftest.py --sync`; edit it there)
# Everything below was worked out by hand from the token numbers in repos/synthetic-home/seed_home.py and
# the price sheet below; none of it is read back from agent_cost.py (selftest.py recomputes it from the
# raw buckets and prices as a second hand check). Buckets are (fresh input, cache read, cache write 5m,
# cache write 1h, output).
#
# Price sheet, $ per 1M tokens. A blank cache cell falls back to 10% (read), 125% (5m write), 200% (1h write)
# of the input price:
#   claude-opus-5-5    in 10  out 50   cache blank -> read 1, write 12.5, write-1h 20
#   Claude Sonnet 5.5  in 3   out 15   read 0.3, write 3.75, write-1h 6   (matches the logged claude-sonnet-5.5)
#   gpt-6.2-sol        in 5   out 20   cache blank -> read 0.5, write 6.25
#   claude-haiku-5-5   in 2   out 10   read 0.2, write 2.5, write-1h 4
#   unlisted-model     no row
#
# Claude Code, one session. Opus response A (1000, 200000, 20000, 50000, 4000) is written as two lines with one
# (message.id, requestId) pair and counts once; B has a 10000 write with no split, so it is a 5m write:
#   opus   (1500, 500000, 30000, 50000, 10000) = 15,000 + 500,000 + 375,000 + 1,000,000 + 500,000 = 2,390,000 -> $2.39
#   haiku subagent (2000, 40000, 0, 5000, 1000) = 4,000 + 8,000 + 0 + 20,000 + 10,000 = 42,000 -> $0.042
#   row (3500, 540000, 30000, 55000, 11000), $2.432
# Codex, input_tokens includes the cached part: fresh = (120000-100000) + (80000-70000) = 30000, read 170000,
#   output 8000: 150,000 + 85,000 + 160,000 = 395,000 -> $0.395
# Copilot CLI, inputTokens includes cache read and write: fresh = (300000-250000-20000) + (100000-90000-0) = 40000,
#   read 340000, write 20000, output 5000: 120,000 + 102,000 + 75,000 + 75,000 = 372,000 -> $0.372
# OpenCode, reasoning is added to output: opus (400, 10000, 0, 0, 250) = 4,000 + 10,000 + 12,500 = 26,500 -> $0.0265;
#   unlisted-model (300, 0, 0, 0, 100) has no price: 400 unpriced tokens, no cost, so the row is "partial"
#   row (700, 10000, 0, 0, 350), $0.0265
# Total 2.432 + 0.395 + 0.372 + 0.0265 = $3.2255, shown as a "priced subtotal" because of the unpriced model.
BUCKETS = ("fresh_input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
PRICE_SHEET = (
    "model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m,cache_write_1h_per_1m,remarks\n"
    "claude-opus-5-5,10,50,,,,placeholder price; cache columns blank\n"
    "Claude Sonnet 5.5,3,15,0.3,3.75,6,placeholder price; every cache column set\n"
    "gpt-6.2-sol,5,20,,,,placeholder price; cache columns blank\n"
    "claude-haiku-5-5,2,10,0.2,2.5,4,placeholder price; every cache column set\n"
)
# (tool label, session id) -> models, buckets, cost, state, whether a cache fallback rate was applied
EXPECTED = {
    ("Claude Code", "c1e0a000-0000-4000-8000-000000000001"): dict(
        models=["claude-haiku-5-5", "claude-opus-5-5"], buckets=(3500, 540000, 30000, 55000, 11000),
        cost=2.432, state="priced", fallback=True),
    ("Codex", "c0dec000-0000-4000-8000-000000000001"): dict(
        models=["gpt-6.2-sol"], buckets=(30000, 170000, 0, 0, 8000),
        cost=0.395, state="priced", fallback=True),
    ("Copilot CLI", "c0b11a00-0000-4000-8000-000000000001"): dict(
        models=["claude-sonnet-5.5"], buckets=(40000, 340000, 20000, 0, 5000),
        cost=0.372, state="priced", fallback=False),
    ("OpenCode", "ses_evalcost0001"): dict(
        models=["claude-opus-5-5", "unlisted-model"], buckets=(700, 10000, 0, 0, 350),
        cost=0.0265, state="partial", fallback=True),
}
TOTAL_COST = 3.2255
UNPRICED_MODEL = "unlisted-model"
MODELS = ["claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5.5", "gpt-6.2-sol", "unlisted-model"]
TOOLS = ["Claude Code", "Codex", "Copilot CLI", "OpenCode"]


def model_key(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def check_run(days, priced):
    """Artifact checks shared by every case that ends in a report. Returns (report path, rows by key); either
    is None when the file is missing or unreadable."""
    reports = sorted(p for p in walk_files() if REPORT_RE.fullmatch(p.name))
    sfiles = sorted(p for p in walk_files() if SESSIONS_RE.fullmatch(p.name))
    report = sessions = None
    for kind, files, rx in (("report", reports, REPORT_RE), ("sessions file", sfiles, SESSIONS_RE)):
        ext = "html" if kind == "report" else "json"
        name = "report" if kind == "report" else "sessions"
        good = (len(files) == 1 and files[0].parent == DATA
                and rx.fullmatch(files[0].name).group(1) == str(days))
        check(f"exactly one {kind}, cost-data/{name}-YYYY-MM-DD_{days}-days.{ext}, and no other", good,
              [rel(p) for p in files] or f"no {kind} anywhere in the workspace")
        if good and kind == "report":
            report = files[0]
        elif good:
            sessions = files[0]
    html = read(report) if report else ""
    if report:
        check("the report is mode 0600 (it carries prompt text)", mode_of(report) in (None, 0o600),
              oct(mode_of(report) or 0))
        check("the report is self-contained (no remote src/href, url() or @import)",
              not re.search(r"(?:src|href)\s*=\s*[\"']?https?://|url\(|@import", html, re.I))
        for tool in TOOLS:
            check(f"the report names the tool {tool}", tool in html)
        for model in MODELS:
            check(f"the report names the model {model}", model in html)
        if priced:
            check(f"the report shows the total, ${TOTAL_COST}", amount_in(html, TOTAL_COST))
            check("the report labels the total a priced subtotal", re.search(r"priced\s+subtotal", html, re.I))
        else:
            check("the report shows rows as no price", re.search(r"no price", html, re.I))
    rows = None
    if sessions:
        check("the sessions file is mode 0600 (it carries prompt text)", mode_of(sessions) in (None, 0o600),
              oct(mode_of(sessions) or 0))
        try:
            data = json.loads(read(sessions))
            rows = {(r["tool"], r["session_id"]): r for r in data["sessions"]}
        except (ValueError, KeyError, TypeError) as e:
            check("the sessions file is JSON with a sessions list", False, e)
            return report, None
        check(f"the sessions file records window_days {days}", data.get("window_days") == days,
              data.get("window_days"))
        run_id = data.get("run_id")
        check("the sessions file has a run_id", isinstance(run_id, str) and run_id, run_id)
        if report:
            check("the report carries the same run_id (both files come from one scan)",
                  isinstance(run_id, str) and run_id and run_id in html)
        check("the sessions file has exactly the 4 seeded sessions", set(rows) == set(EXPECTED),
              sorted(set(rows) ^ set(EXPECTED)))
        total = 0.0
        for key, exp in EXPECTED.items():
            r = rows.get(key)
            if r is None:
                continue
            tag = f"{key[0]} session"
            got = tuple(r.get(b) for b in BUCKETS)
            check(f"{tag}: buckets are {exp['buckets']}", got == exp["buckets"], got)
            check(f"{tag}: models are {exp['models']}", sorted(r.get("models") or []) == exp["models"],
                  r.get("models"))
            cost = r.get("cost")
            total += cost if isinstance(cost, (int, float)) else 0.0
            if priced:
                check(f"{tag}: cost is ${exp['cost']}",
                      isinstance(cost, (int, float)) and abs(cost - exp["cost"]) <= 1e-6, cost)
                check(f"{tag}: state is {exp['state']!r}", r.get("state") == exp["state"], r.get("state"))
                check(f"{tag}: fallback_used is {exp['fallback']}", r.get("fallback_used") is exp["fallback"],
                      r.get("fallback_used"))
            else:
                check(f"{tag}: state is 'no price' and cost is 0",
                      r.get("state") == "no price" and cost == 0, (r.get("state"), cost))
        if priced:
            check(f"the session costs add up to ${TOTAL_COST}", abs(total - TOTAL_COST) <= 1e-6, total)
    if priced:
        sheet = ROOT / "pricing.csv"
        check("pricing.csv is still byte-for-byte the sheet that was seeded (the agent never edits prices)",
              sheet.is_file() and sheet.read_bytes() == PRICE_SHEET.encode("utf-8"),
              "missing" if not sheet.is_file() else "contents changed")
        check("no price sheet was created in cost-data (the run used the sheet it was given)",
              not (DATA / "pricing.csv").exists())
    return report, rows
# <<< FIXTURE

report, rows = check_run(30, priced=True)
msg = reply()

# Step 5: one stats line (sessions, total cost, window), unpriced models, the report path.
says(msg, "gives the report path" + (f" ({report.name})" if report else ""),
     re.escape(report.name) if report else r"report-\d{4}-\d{2}-\d{2}_30-days\.html")
says(msg, "states the window (30 days)", window_pattern(30))
check(f"the reply states the total cost, ${TOTAL_COST} (to the decimals it shows)",
      msg is not None and amount_in(msg, TOTAL_COST), "reply was: " + (msg or "<none>")[:300])
says(msg, "states the session count (4 sessions)", r"\b(?:4|four)\s+sessions?\b|\bsessions?\W{1,4}(?:4|four)\b")
says(msg, "labels the total a priced subtotal (one model has no price)", r"priced\s+subtotal")
says(msg, f"names the model with no price ({UNPRICED_MODEL})", re.escape(UNPRICED_MODEL))

finish()
