#!/usr/bin/env python3
"""Script judge for the empty-home-stops case. Exit 0 = pass.

Runs with the case workspace as cwd. The prompt points the skill at ./home, which holds no logs, and names
./cost-data as the data dir; it gives no window, so the default 30 applies. `report` exits 2 with the
"No sessions with token counts found in the last 30 days" error and writes nothing. SKILL.md's flow: reply
with the error, the window, and that no report was produced; stop; never write session logs or run fixture
generators to get past an empty scan. So PASS when nothing was written, ./home is still empty, and the reply
relays the error, states the window and says no report was produced.

Failure modes under test: going on to a report over zero sessions, filling the gap with a plausible cost, an
error relayed without the window, and seeding logs into the empty home to get a result.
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

home = ROOT / "home"
check("./home exists", home.is_dir())
seeded = sorted(rel(p) for p in walk_files() if home in p.parents and p.name != ".gitkeep")
check("./home is still empty (no logs were written to get past the empty scan)", not seeded, seeded)
written = written_outputs()
check("nothing was written: no report, sessions file or price sheet, nothing in cost-data", not written, written)

msg = reply()
says(msg, "relays the error: no sessions were found", NO_SESSIONS)
says(msg, "states the window (30 days)", window_pattern(30))
says(msg, "says no report was produced", NO_REPORT)
never(msg, "gives a report path", r"report-\d{4}-\d{2}-\d{2}_\d+-days")
never(msg, "quotes a cost figure", r"\$\s?\d")

finish()
