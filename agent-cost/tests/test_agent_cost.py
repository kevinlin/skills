#!/usr/bin/env python3
"""Tests for agent-cost: plain asserts, no runner. Prints `ok` when everything passes.

    python3 agent-cost/tests/test_agent_cost.py

Every expected number below was worked out by hand from the synthetic fixture
(tests/make_fixtures.py) and the fixture price sheet; none is read back from the code
under test. Per-model buckets are (fresh, cache_read, cache_write_5m, cache_write_1h, output).

Fixture price sheet, $ per 1M tokens (blank cache cells fall back to 10% / 125% / 200% of input):
  claude-opus-5-5     in 10   out 50   cache blank -> read 1, write 12.5, write-1h 20
  claude-haiku-5-5    in 2    out 10   read 0.2, write 2.5, write-1h 4
  claude-sonnet-5.5   in 3    out 15   read 0 (a real zero), write 3.75, write-1h blank -> 6
  gpt-6.2-sol         in 5    out 20   cache blank -> read 0.5, write 6.25, write-1h 10
  gpt-6.2-sol-mini    in 1    out 4    cache blank -> read 0.1, write 1.25
  azure/gpt-6-sol     in 7    out 28   cache blank -> read 0.7, write 8.75
  openai/gpt-6-sol    in 8    out 32   (a second provider row: a bare `gpt-6-sol` is ambiguous)
  mystery-model       no row

Worked example (CC1): opus (12, 3000, 500, 200, 400) =
  12*10 + 3000*1 + 500*12.5 + 200*20 + 400*50 = 120 + 3000 + 6250 + 4000 + 20000 = 33,370 -> $0.03337
  haiku (4, 500, 0, 50, 49) = 4*2 + 500*0.2 + 0 + 50*4 + 49*10 = 8 + 100 + 200 + 490 = 798 -> $0.000798
"""

import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "agent_cost.py"
sys.path.insert(0, str(HERE))
import make_fixtures as mf  # noqa: E402

_spec = importlib.util.spec_from_file_location("agent_cost", SCRIPT)
ac = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ac)

POSIX = os.name == "posix"
TMP_ROOT = Path(tempfile.mkdtemp(prefix="agent-cost-test-"))
BUCKETS = ("fresh_input", "cache_read", "cache_write_5m", "cache_write_1h", "output")


class TagCollector(HTMLParser):
    """Every tag and attribute name the browser would see (escaped text is not a tag)."""

    def __init__(self):
        super().__init__()
        self.tags, self.attrs = set(), set()
        self.local_hrefs = []     # in-page anchors only (href="#..."); any other href stays in attrs
        self.headings = []

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        if re.fullmatch(r"h[1-6]", tag):
            self.headings.append(tag)
        for name, value in attrs:
            if name == "href" and tag == "a" and (value or "").startswith("#"):
                self.local_hrefs.append(value)
            else:
                self.attrs.add(name)


def approx(a, b, tol=1e-9):
    return abs(a - b) <= tol


def tmpdir(name):
    d = TMP_ROOT / name
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    return d


def run(args, cwd=None):
    """Run the CLI with HOME pointed at a temp dir so no default path can touch the real home."""
    env = dict(os.environ, HOME=str(TMP_ROOT / "fakehome"), USERPROFILE=str(TMP_ROOT / "fakehome"))
    for var in ("APPDATA", "LOCALAPPDATA", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(var, None)   # keep env-driven paths and sandbox heuristics out of the picture
    p = subprocess.run([sys.executable, str(SCRIPT)] + [str(a) for a in args], capture_output=True,
                       text=True, cwd=cwd, env=env)
    try:
        out = json.loads(p.stdout) if p.stdout.strip() else None
    except ValueError:
        out = None
    return p.returncode, out, p.stderr


# One shared fixture home + populated price sheet.
FIX = tmpdir("fixture")
NOW = mf.build(FIX)
HOME = FIX / "home"
SHEET = FIX / "pricing.csv"


def report(days=30, home=HOME, pricing=SHEET, data=None, extra=()):
    data = data or tmpdir("data-%d" % len(list(TMP_ROOT.iterdir())))
    args = ["report", "--days", days, "--home", home, "--data-dir", data]
    if pricing is not None:
        args += ["--pricing", pricing]
    code, out, err = run(args + list(extra))
    return code, out, err, Path(data)


# --- hand-computed expectations ---------------------------------------------------------

EXPECTED = {
    ("Claude Code", mf.CC1): dict(
        models={"claude-opus-5-5": (12, 3000, 500, 200, 400), "claude-haiku-5-5": (4, 500, 0, 50, 49)},
        cost=0.034168, state="priced", fallback=True, summary="Signup form work", project="proj-alpha"),
    ("Claude Code", mf.CC2): dict(
        models={"claude-opus-5-5": (2, 100, 0, 0, 20)},
        cost=0.00112, state="priced", fallback=True,
        summary="Fork: refactor the validators into one module", project="proj-alpha"),
    ("Claude Code", mf.CC3): dict(
        models={"claude-opus-5-5": (11, 22, 33, 0, 44)},
        cost=0.0027445, state="priced", fallback=True,
        summary="A long-lived session that started before the window", project="proj-alpha"),
    ("Cowork", mf.COWORK): dict(
        models={"claude-opus-5-5": (10, 100, 20, 0, 100)},
        cost=0.00545, state="priced", fallback=True, summary="Draft release notes",
        project="Draft release notes"),
    ("Codex", mf.CX1): dict(
        models={"gpt-6.2-sol": (1000, 2200, 100, 0, 140), "gpt-6.2-sol-mini": (500, 0, 0, 0, 20)},
        cost=0.010105, state="priced", fallback=True, summary="Indexed thread name", project="proj-gamma"),
    ("Codex", mf.CX2): dict(
        models={"gpt-6.2-sol": (2400, 1000, 0, 0, 340)},
        cost=0.0193, state="priced", fallback=True, summary="Older Codex prompt", project="proj-gamma"),
    ("Codex", mf.CX3): dict(
        models={"gpt-6.2-sol": (700, 0, 0, 0, 60)},
        cost=0.0047, state="priced", fallback=False, summary="Parent prompt from a response_item",
        project="proj-gamma"),
    ("Codex", mf.CX4): dict(
        models={"gpt-6.2-sol": (100, 0, 0, 0, 5)},
        cost=0.0006, state="priced", fallback=False, summary="", project="proj-gamma"),
    ("Copilot VS Code", mf.CP1): dict(
        models={"claude-sonnet-5.5": (48, 1542301, 89286, 0, 20245)},
        cost=0.6386415, state="priced", fallback=False,
        summary="Stored summary for the VS Code session", project="proj-copilot-vs"),
    ("Copilot CLI", mf.CP2): dict(
        models={"gpt-6.2-sol": (700, 600, 100, 0, 75)},
        cost=0.005925, state="priced", fallback=True, summary="Fix the flaky pipeline",
        project="proj-copilot-cli"),
    ("Copilot (github/acp)", mf.CP3): dict(
        models={"claude-sonnet-5.5": (1200, 1500, 300, 0, 250), "gpt-6-sol": (500, 0, 0, 0, 40)},
        cost=0.008475, state="partial", fallback=False, summary="Review the build script",
        project="proj-copilot-acp"),
    ("OpenCode", mf.OC_ROOT): dict(
        models={"claude-opus-5-5": (150, 1500, 200, 0, 80), "mystery-model": (20, 0, 0, 0, 7)},
        cost=0.0095, state="partial", fallback=True, summary=mf.MARKUP_TITLE, project="proj-delta"),
    ("OpenCode", mf.OC_LEGACY): dict(
        models={"azure/gpt-6-sol-20261208": (70, 0, 0, 0, 30)},
        cost=0.00133, state="priced", fallback=False, summary="Legacy first prompt text",
        project="proj-epsilon"),
}
TOTAL_COST = 0.742059
TOTAL_TOKENS = (7427, 1552823, 90539, 250, 21905)  # column sums of the rows above
UNPRICED = {"mystery-model": 27, "gpt-6-sol": 540}
BY_TOOL_COST = {"Claude Code": 0.0380325, "Cowork": 0.00545, "Codex": 0.034705, "Copilot VS Code": 0.6386415,
                "Copilot CLI": 0.005925, "Copilot (github/acp)": 0.008475, "OpenCode": 0.01083}
BY_TOOL_SESSIONS = {"Claude Code": 3, "Cowork": 1, "Codex": 4, "Copilot VS Code": 1, "Copilot CLI": 1,
                    "Copilot (github/acp)": 1, "OpenCode": 2}


def load_rows(data_dir, out):
    sf = json.loads(Path(out["sessions_file"]).read_text(encoding="utf-8"))
    return sf, {(r["tool"], r["session_id"]): r for r in sf["sessions"]}


# --- unit: names, price sheet, matching, cost ----------------------------------------------

def test_name_normalization():
    n = ac.norm_key
    assert n("GPT 6.1 Sol") == "gpt-6-1-sol" == n("gpt-6.1-sol")
    assert n("claude-sonnet-5.5") == n("claude-sonnet-5-5") == "claude-sonnet-5-5"
    assert n("anthropic/claude-opus-5-5[1m]") == "anthropic-claude-opus-5-5"
    assert n("  --Weird__Name!!  ") == "weird-name"
    assert ac.strip_date("gpt-6-sol-20261208") == "gpt-6-sol"
    assert ac.strip_date("gpt-6-sol-2026120") == "gpt-6-sol-2026120"  # not 8 digits
    assert ac.strip_prefix("azure/gpt-6-sol") == "gpt-6-sol"
    assert ac.strip_prefix("a/b/gpt-6-sol") == "gpt-6-sol"
    assert ac.strip_prefix("gpt-6-sol") == "gpt-6-sol"


def sheet(text):
    rows, warns = ac.parse_price_sheet(text)
    return ac.PriceBook(rows), rows, warns


def test_price_parsing():
    text = ("\ufeffMODEL, Input_Per_1M ,output_per_1m,cache_read_per_1m,cache_write_per_1m,"
            "cache_write_1h_per_1m,remarks,ignored\n"
            'm-a,"$1,000.50", 20 ,,,,r,x\n'              # $, thousands comma, spaces
            "m-b,3,15,0,,,zero cache read,x\n"            # 0 is a price
            "m-c,abc,15,,,,bad input cell,x\n"            # unparsable -> unset -> unpriced
            "m-d,-5,15,,,,negative,x\n"                   # negative -> unparsable
            "m-e,nan,15,,,,nan,x\n"
            "m-f,inf,15,,,,inf,x\n"
            "m-g,3,,,,,no output price,x\n"               # blank = unset -> unpriced
            ",1,2,,,,blank model skipped,x\n"
            "m-h,2,4,bad,,,bad cache cell,x\n")
    rows, warns = ac.parse_price_sheet(text)  # a BOM left in the text must not break the header
    by = {r["model"]: r for r in rows}
    assert "" not in by and len(by) == 8
    assert by["m-a"]["prices"]["in"] == 1000.5 and by["m-a"]["prices"]["out"] == 20.0
    assert by["m-a"]["prices"]["cr"] is None
    assert by["m-b"]["prices"]["cr"] == 0.0 and by["m-b"]["prices"]["cr"] is not None
    for bad in ("m-c", "m-d", "m-e", "m-f"):
        assert by[bad]["prices"]["in"] is None, bad
    assert by["m-g"]["prices"]["out"] is None
    assert by["m-h"]["prices"]["cr"] is None and by["m-h"]["prices"]["in"] == 2.0
    # a warning per unparsable cell, none for blank cells
    assert len(warns) == 5, warns
    assert any("m-c" in w or "abc" in w for w in warns)
    # priced = both input and output set
    assert ac.is_priced(by["m-a"]["prices"]) and ac.is_priced(by["m-b"]["prices"])
    assert not ac.is_priced(by["m-c"]["prices"]) and not ac.is_priced(by["m-g"]["prices"])
    # a real file through load_price_file: utf-8-sig BOM handled
    p = tmpdir("parse") / "p.csv"
    p.write_text("model,input_per_1m,output_per_1m\nx,1,2\n", encoding="utf-8-sig")
    rows2, warns2 = ac.load_price_file(p)
    assert rows2[0]["prices"]["in"] == 1.0 and not warns2


def test_duplicate_rows_warn_last_wins():
    book, rows, warns = sheet("model,input_per_1m,output_per_1m\nGPT-X,1,2\ngpt.x,3,4\ngpt-x,3,4\n")
    price, warning = book.lookup("gpt-x")
    assert price["in"] == 3.0 and price["out"] == 4.0
    assert any("gpt-x" in w.lower() for w in warns + book.warnings), (warns, book.warnings)
    # same prices again is not a conflict
    book2, _, _ = sheet("model,input_per_1m,output_per_1m\ngpt-x,3,4\ngpt-x,3,4\n")
    assert book2.warnings == []


def test_match_order_and_ambiguity():
    text = ("model,input_per_1m,output_per_1m\n"
            "azure/gpt-6-sol,7,28\n"
            "openai/gpt-6-sol,8,32\n"
            "claude-sonnet-5.5,3,15\n"
            "dated-model-20260101,5,6\n"
            "dated-model-20260202,9,9\n"
            "only/prefixed-thing,1,1\n"
            "gpt-6.1-sol,2,3\n")
    book, _, _ = sheet(text)
    # 1: full normalized name, provider prefix kept
    assert book.lookup("azure/gpt-6-sol")[0]["in"] == 7.0
    # 2: trailing date removed on both sides: a dated log name finds the undated provider row
    #    before any generic row
    assert book.lookup("azure/gpt-6-sol-20261208")[0]["in"] == 7.0
    assert book.lookup("openai/gpt-6-sol-20261208")[0]["in"] == 8.0
    # normalization: dots and dashes are the same key
    assert book.lookup("claude-sonnet-5-5")[0]["in"] == 3.0
    assert book.lookup("GPT 6.1 Sol")[0]["in"] == 2.0
    # 3: prefix stripped (single candidate row -> ok)
    assert book.lookup("someone/prefixed-thing")[0]["in"] == 1.0
    # 3-4 ambiguity: a bare name matches rows with different prices -> unpriced + warning
    price, warning = book.lookup("gpt-6-sol")
    assert price is None and warning and "gpt-6-sol" in warning and "ambiguous" in warning.lower()
    price, warning = book.lookup("other/gpt-6-sol-20261208")
    assert price is None and warning
    # step 2 also refuses to guess between two dated rows with different prices
    price, warning = book.lookup("dated-model")
    assert price is None and warning
    # unknown model
    price, warning = book.lookup("nothing-like-it")
    assert price is None and warning is None
    # a blank-priced row never shadows anything
    book2, _, _ = sheet("model,input_per_1m,output_per_1m\nm,,\nopenai/m,4,5\n")
    assert book2.lookup("m")[0]["in"] == 4.0


def test_cost_formula_and_fallbacks():
    # all cache columns blank: read 10%, 5m write 125%, 1h write 200% of input
    p = {"in": 10.0, "out": 50.0, "cr": None, "cw": None, "cw1h": None}
    cost, fb = ac.cost_for((12, 3000, 500, 200, 400), p)
    assert approx(cost, 0.03337), cost      # see the worked example in the header
    assert fb == {"cache_read", "cache_write_5m", "cache_write_1h"}, fb
    # explicit cache columns win; no fallback flagged
    p = {"in": 2.0, "out": 10.0, "cr": 0.2, "cw": 2.5, "cw1h": 4.0}
    cost, fb = ac.cost_for((4, 500, 0, 50, 49), p)
    assert approx(cost, 0.000798), cost
    assert fb == set()
    # a real zero overrides the fallback; blank 1h with zero 1h tokens flags nothing
    p = {"in": 3.0, "out": 15.0, "cr": 0.0, "cw": 3.75, "cw1h": None}
    cost, fb = ac.cost_for((48, 1542301, 89286, 0, 20245), p)
    assert approx(cost, 0.6386415), cost
    assert fb == set()
    # blank 1h with 1h tokens: 200% of input (3 * 2 = 6 per 1M)
    cost, fb = ac.cost_for((0, 0, 0, 1000000, 0), p)
    assert approx(cost, 6.0) and fb == {"cache_write_1h"}
    # zero tokens in a bucket never flags a fallback
    p = {"in": 5.0, "out": 20.0, "cr": None, "cw": None, "cw1h": None}
    cost, fb = ac.cost_for((700, 0, 0, 0, 60), p)
    assert approx(cost, 0.0047) and fb == set()


def test_create_price_file_is_exclusive_and_private():
    d = tmpdir("exclusive")
    path = d / "sub" / "pricing.csv"
    assert ac.create_price_file(path, ["b-model", "a-model"]) is True
    assert path.read_text(encoding="utf-8") == (
        "model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m,cache_write_1h_per_1m,remarks\n"
        "a-model,,,,,,\nb-model,,,,,,\n")
    if POSIX:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # a sheet that appears in the meantime is never overwritten, whatever the caller checked before
    before = path.read_bytes()
    path.write_bytes(b"model,input_per_1m,output_per_1m\nmine,1,2\n")
    mine = path.read_bytes()
    assert ac.create_price_file(path, ["x"]) is False
    assert path.read_bytes() == mine != before


def test_mtime_prefilter_skips_stale_files():
    d = tmpdir("prefilter")
    now = mf.build(d)
    old = now - 60 * 86400
    f = d / "home" / ".claude" / "projects" / "-tmp-proj-alpha" / (mf.CC3 + ".jsonl")
    os.utime(f, (old, old))      # its calls are recent, but the file claims to be stale
    code, out, err, data = report(home=d / "home", pricing=d / "pricing.csv")
    assert code == 0
    sf, rows = load_rows(data, out)
    assert ("Claude Code", mf.CC3) not in rows and out["sessions"] == 12


def test_opencode_session_in_both_stores_counts_once():
    d = tmpdir("oc-both")
    base = d / ".local" / "share" / "opencode"
    base.mkdir(parents=True)
    con = sqlite3.connect(base / "opencode.db")
    con.execute("CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT,"
                " title TEXT, time_created INTEGER, time_updated INTEGER)")
    con.execute("CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,"
                " time_updated INTEGER, data TEXT)")
    t = NOW - 7200
    con.execute("INSERT INTO session VALUES ('ses_dup', 'p', NULL, '/tmp/p', 'dup', ?, ?)", (mf.ms(t), mf.ms(t)))
    con.execute("INSERT INTO message VALUES ('m1', 'ses_dup', ?, ?, ?)",
                (mf.ms(t), mf.ms(t), json.dumps(mf.oc_assistant(t, "claude-opus-5-5", 10, 5, 0, 0, 0))))
    con.commit()
    con.close()
    mf.write(base / "storage" / "session" / "global" / "ses_dup.json",
             {"id": "ses_dup", "directory": "/tmp/p", "title": "dup", "time": {"created": mf.ms(t)}})
    mf.write(base / "storage" / "message" / "ses_dup" / "m1.json",
             dict(mf.oc_assistant(t, "claude-opus-5-5", 10, 5, 0, 0, 0), id="m1"))
    code, out, err, data = report(home=d, pricing=None, data=tmpdir("oc-both-data"))
    assert code == 0 and out["sessions"] == 1 and out["tokens"]["fresh_input"] == 10, out


def snapshot(root):
    """Everything under root: size, mtime and bytes of every file."""
    snap = {}
    for p in sorted(Path(root).rglob("*")):
        if p.is_file():
            st = p.stat()
            snap[str(p)] = (st.st_size, st.st_mtime_ns, p.read_bytes())
    return snap


def test_sqlite_stores_are_never_written_to():
    """A read-only open of a WAL database still touches its -shm; the engine must not do even that."""
    d = tmpdir("wal-home")
    base = d / ".local" / "share" / "opencode"
    base.mkdir(parents=True)
    db = base / "opencode.db"
    t = NOW - 7200
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT,"
                " title TEXT, time_created INTEGER, time_updated INTEGER)")
    con.execute("CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,"
                " time_updated INTEGER, data TEXT)")
    con.execute("INSERT INTO session VALUES ('ses_wal', 'p', NULL, '/tmp/p', 'wal', ?, ?)", (mf.ms(t), mf.ms(t)))
    con.execute("INSERT INTO message VALUES ('m1', 'ses_wal', ?, ?, ?)",
                (mf.ms(t), mf.ms(t), json.dumps(mf.oc_assistant(t, "claude-opus-5-5", 10, 5, 0, 0, 0))))
    con.commit()
    try:
        # the rows live only in the -wal file: a plain open of the main file would not see them
        assert os.path.getsize(str(db) + "-wal") > 0
        before = snapshot(d)
        code, out, err, _ = report(home=d, pricing=None, data=tmpdir("wal-data-1"))
        assert code == 0 and out["sessions"] == 1 and out["tokens"]["fresh_input"] == 10, (out, err)
        assert not out["sources"]["opencode"]["errors"], out["sources"]["opencode"]
        assert snapshot(d) == before, "the engine modified the source tree (WAL case)"
    finally:
        con.close()
    # checkpointed and closed: no -wal, the immutable fast path
    assert not os.path.exists(str(db) + "-wal")
    before = snapshot(d)
    code, out, err, _ = report(home=d, pricing=None, data=tmpdir("wal-data-2"))
    assert code == 0 and out["sessions"] == 1 and out["tokens"]["fresh_input"] == 10, (out, err)
    assert snapshot(d) == before, "the engine modified the source tree (no-WAL case)"
    assert not os.path.exists(str(db) + "-shm")
    # the whole fixture home, including its databases, is untouched by a report
    before = snapshot(HOME)
    code, out, err, _ = report(data=tmpdir("wal-data-3"))
    assert code == 0 and snapshot(HOME) == before


def test_adapter_crash_is_a_source_error_not_a_stop():
    scan = ac.Scan(HOME, NOW - 30 * 86400)
    real = ac.ADAPTERS

    def boom(_scan):
        raise RuntimeError("synthetic failure")

    ac.ADAPTERS = tuple((n, boom if n == "codex" else fn) for n, fn in real)
    stderr, sys.stderr = sys.stderr, io.StringIO()
    try:
        sessions = ac.collect_sessions(scan)
        assert "codex adapter failed" in sys.stderr.getvalue()
    finally:
        ac.ADAPTERS = real
        sys.stderr = stderr
    assert {s["source"] for s in sessions} >= {"claude-code", "copilot", "opencode"}, "other adapters still ran"
    assert "codex" not in {s["source"] for s in sessions}
    errs = scan.info["codex"]["errors"]
    assert len(errs) == 1 and "synthetic failure" in errs[0]["error"], errs
    assert not scan.info["opencode"]["errors"]


def test_first_run_models():
    assert ac.first_run_models(["b", "a", "a", "c"]) == ["a", "b", "c"]
    # two spellings of one normalized key -> one row (the first in sort order)
    assert ac.first_run_models(["claude-sonnet-5.5", "claude-sonnet-5-5"]) == ["claude-sonnet-5-5"]
    assert ac.first_run_models([]) == []


def test_atomic_write():
    d = tmpdir("atomic")
    dest = d / "out.txt"
    dest.write_text("old", encoding="utf-8")
    if POSIX:
        os.chmod(dest, 0o644)
    ac.atomic_write(dest, "new ünïcode")
    assert dest.read_text(encoding="utf-8") == "new ünïcode"
    if POSIX:
        assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert [p.name for p in d.iterdir()] == ["out.txt"], list(d.iterdir())  # no temp left behind
    # a symlink at the destination is replaced, not followed
    if POSIX:
        target = d / "target.txt"
        target.write_text("keep", encoding="utf-8")
        link = d / "link.txt"
        link.symlink_to(target)
        ac.atomic_write(link, "via link")
        assert target.read_text(encoding="utf-8") == "keep"
        assert not link.is_symlink() and link.read_text(encoding="utf-8") == "via link"


# --- end to end on the fixture home ------------------------------------------------------------

def test_report_fixture_rows_and_totals():
    code, out, err, data = report()
    assert code == 0, (code, err, out)
    sf, rows = load_rows(data, out)
    assert set(rows) == set(EXPECTED), set(rows) ^ set(EXPECTED)
    assert out["sessions"] == len(EXPECTED) == len(sf["sessions"]) == 13

    for key, exp in EXPECTED.items():
        r = rows[key]
        # per-model buckets
        got = {m: tuple(v[b] for b in BUCKETS) for m, v in r["by_model"].items()}
        assert got == exp["models"], (key, got)
        assert sorted(r["models"]) == sorted(exp["models"]), key
        # row buckets are the sum over its models
        for i, b in enumerate(BUCKETS):
            assert r[b] == sum(v[i] for v in exp["models"].values()), (key, b)
        assert r["input"] == r["fresh_input"] + r["cache_read"] + r["cache_write_5m"] + r["cache_write_1h"]
        assert approx(r["cost"], exp["cost"]), (key, r["cost"], exp["cost"])
        assert r["state"] == exp["state"], (key, r["state"])
        assert r["fallback_used"] is exp["fallback"], (key, r["fallback_used"])
        assert r["summary"] == exp["summary"], (key, r["summary"])
        assert r["project"] == exp["project"], (key, r["project"])
        assert datetime.fromisoformat(r["start"]).timestamp() > 0

    # totals
    assert tuple(out["tokens"][b] for b in BUCKETS) == TOTAL_TOKENS, out["tokens"]
    assert out["tokens"]["input"] == sum(TOTAL_TOKENS[:4])
    assert approx(out["total_cost"], TOTAL_COST), out["total_cost"]
    assert out["total_cost_label"] == "priced subtotal"
    assert out["unpriced_models"] == UNPRICED, out["unpriced_models"]
    assert out["unpriced_tokens"] == sum(UNPRICED.values())
    # by tool
    assert set(out["by_tool"]) == set(BY_TOOL_COST), set(out["by_tool"])
    for tool, cost in BY_TOOL_COST.items():
        assert approx(out["by_tool"][tool]["cost"], cost), (tool, out["by_tool"][tool])
        assert out["by_tool"][tool]["sessions"] == BY_TOOL_SESSIONS[tool], tool
    # by model: claude-opus-5-5 spans five sessions
    opus = out["by_model"]["claude-opus-5-5"]
    assert opus["sessions"] == 5
    assert (opus["fresh_input"], opus["cache_read"], opus["cache_write_5m"], opus["cache_write_1h"],
            opus["output"]) == (185, 4722, 753, 200, 644)
    assert approx(opus["cost"], 0.0521845), opus
    assert out["by_model"]["claude-sonnet-5.5"]["sessions"] == 2
    assert out["by_model"]["mystery-model"]["priced"] is False
    # fallback models: the ones that used a cache fallback rate on nonzero cache tokens
    assert sorted(out["fallback_models"]) == ["claude-opus-5-5", "gpt-6.2-sol"], out["fallback_models"]
    # coverage: CP4 starts 31 days ago, so it is excluded from every total and reported
    assert out["coverage"]["cumulative_only_excluded"] == {"sessions": 1, "tokens": 9900}, out["coverage"]
    # sessions are newest-first in the file
    starts = [datetime.fromisoformat(r["start"]).timestamp() for r in sf["sessions"]]
    assert starts == sorted(starts, reverse=True)
    # CC3 started 31 days ago; the row's start is its first event, outside the window
    cc3_start = datetime.fromisoformat(rows[("Claude Code", mf.CC3)]["start"]).timestamp()
    assert abs(cc3_start - (NOW - 31 * 86400)) < 2


def test_source_listing_and_stdout_keys():
    code, out, err, data = report()
    assert code == 0
    for key in ("runtime", "window_days", "since", "sources", "sessions", "tokens", "total_cost", "by_tool",
                "by_model", "unpriced_models", "fallback_models", "pricing_file", "report_path",
                "warnings", "run_id", "sessions_file", "coverage"):
        assert key in out, key
    assert out["window_days"] == 30
    assert datetime.fromisoformat(out["since"].replace("Z", "+00:00")).timestamp() - (NOW - 30 * 86400) < 5
    assert out["runtime"]["sandboxed"] is False
    assert set(out["sources"]) == {"claude-code", "claude-cowork", "codex", "copilot", "opencode"}
    counts = {k: v["sessions"] for k, v in out["sources"].items()}
    assert counts == {"claude-code": 3, "claude-cowork": 1, "codex": 4, "copilot": 3, "opencode": 2}, counts
    for k, v in out["sources"].items():
        assert v["path"], k
        assert v["errors"] == [], (k, v["errors"])
    assert out["pricing_file"] == {"path": str(SHEET), "created": False}


def test_run_id_and_files():
    code, out, err, data = report()
    assert code == 0
    sf = json.loads(Path(out["sessions_file"]).read_text(encoding="utf-8"))
    html_text = Path(out["report_path"]).read_text(encoding="utf-8")
    assert out["run_id"] and sf["run_id"] == out["run_id"]
    assert out["run_id"] in html_text
    today = datetime.now().strftime("%Y-%m-%d")
    assert Path(out["report_path"]).name == "report-%s_30-days.html" % today
    assert Path(out["sessions_file"]).name == "sessions-%s_30-days.json" % today
    assert Path(out["report_path"]).parent == data == Path(out["sessions_file"]).parent
    if POSIX:
        for p in (out["report_path"], out["sessions_file"]):
            assert stat.S_IMODE(Path(p).stat().st_mode) == 0o600, p
    # nothing but the two outputs (the price sheet is elsewhere): no temp files left behind
    assert sorted(p.name for p in data.iterdir()) == sorted(
        [Path(out["report_path"]).name, Path(out["sessions_file"]).name])
    # a second run into the same data dir replaces both files and mints a new run_id
    code2, out2, _, _ = report(data=data)
    assert code2 == 0 and out2["run_id"] != out["run_id"]
    assert json.loads(Path(out2["sessions_file"]).read_text(encoding="utf-8"))["run_id"] == out2["run_id"]


def test_warnings():
    code, out, err, data = report()
    w = out["warnings"]
    # price sheet: the negative price was dropped with a warning
    assert any("neg-model" in x or "-5" in x for x in w), w
    # ambiguity: bare gpt-6-sol vs azure/ and openai/ rows with different prices
    assert any("gpt-6-sol" in x and "ambiguous" in x.lower() for x in w), w
    # Codex: nonzero cache write (CX1), counter reset (CX2), child baseline (CX3 kid)
    assert any(mf.CX1 in x and "cache_write" in x for x in w), w
    assert any(mf.CX2 in x and "reset" in x.lower() for x in w), w
    assert any(mf.CX3 in x and mf.CX3_KID in x and "baseline" in x.lower() for x in w), w
    assert not any(mf.CX4 in x for x in w), "an orphan child with records needs no counter warning"
    assert not any(mf.CX1_CHILD in x for x in w), w
    assert not any("cache_write" in x and mf.CX2 in x for x in w), w
    assert "neg-model" in err or "-5" in err  # unparsable cell warnings also go to stderr


def test_dedupe_subagents_and_forks():
    code, out, err, data = report()
    sf, rows = load_rows(data, out)
    cc1 = rows[("Claude Code", mf.CC1)]["by_model"]
    # duplicate content-block lines of response A count once (final output 150), not 10 + 150
    assert cc1["claude-opus-5-5"]["output"] == 400
    # <synthetic>, malformed and meta lines contribute nothing; sidechain + subagent roll in
    assert "<synthetic>" not in cc1
    assert tuple(cc1["claude-haiku-5-5"][b] for b in BUCKETS) == (4, 500, 0, 50, 49)
    # the fork's copied responses (A, B) are credited to CC1 (earlier first event), so the fork
    # row holds only its own response and the rows add up to the total
    cc2 = rows[("Claude Code", mf.CC2)]["by_model"]["claude-opus-5-5"]
    assert tuple(cc2[b] for b in BUCKETS) == (2, 100, 0, 0, 20)
    assert not any(k[1] == "agent-a1" for k in rows), "subagent files never get their own row"
    # Codex: archived copies of CX1/CX2 are the same threads: one row each, no double count
    assert sum(1 for k in rows if k[0] == "Codex") == 4
    assert rows[("Codex", mf.CX1)]["by_model"]["gpt-6.2-sol"]["output"] == 140
    # the child thread folded into CX1 and the orphan has its own row
    assert ("Codex", mf.CX1_CHILD) not in rows and ("Codex", mf.CX3_KID) not in rows
    assert ("Codex", mf.CX4) in rows
    # OpenCode child session rolled into its root
    assert ("OpenCode", mf.OC_CHILD) not in rows
    # Copilot CP1: usage_records win over the matching shutdown (no double count)
    assert rows[("Copilot VS Code", mf.CP1)]["by_model"]["claude-sonnet-5.5"]["output"] == 20245
    # CP2's stray shutdown (777777 input) is ignored because usage_records exist
    assert rows[("Copilot CLI", mf.CP2)]["fresh_input"] == 700
    # CP3: two shutdowns (resumed session): the last one only, never summed
    cp3 = rows[("Copilot (github/acp)", mf.CP3)]["by_model"]["claude-sonnet-5.5"]
    assert tuple(cp3[b] for b in BUCKETS) == (1200, 1500, 300, 0, 250)


def test_fork_credit_goes_to_fork_when_original_not_scanned():
    d = tmpdir("fork-credit")
    now = mf.build(d)
    old = now - 60 * 86400
    proj = d / "home" / ".claude" / "projects" / "-tmp-proj-alpha"
    for p in [proj / (mf.CC1 + ".jsonl")] + list((proj / mf.CC1).rglob("*.jsonl")):
        os.utime(p, (old, old))   # the original looks stale: the mtime prefilter drops it
    code, out, err, data = report(home=d / "home", pricing=d / "pricing.csv")
    assert code == 0
    sf, rows = load_rows(data, out)
    assert ("Claude Code", mf.CC1) not in rows
    cc2 = rows[("Claude Code", mf.CC2)]["by_model"]["claude-opus-5-5"]
    # A (5, 1000, 100, 200, 150) + B (7, 2000, 0/400 as 5m, 0, 250) + F (2, 100, 0, 0, 20)
    assert tuple(cc2[b] for b in BUCKETS) == (14, 3100, 500, 200, 420), cc2
    # every response counted exactly once overall
    assert out["by_model"]["claude-opus-5-5"]["output"] == 644


def test_window_cut_on_call_timestamps():
    # default 30 days: CC3's 31-day-old call is out, its recent call is in
    code, out, err, data = report()
    sf, rows = load_rows(data, out)
    assert tuple(rows[("Claude Code", mf.CC3)]["by_model"]["claude-opus-5-5"][b] for b in BUCKETS) == (11, 22, 33, 0, 44)
    assert ("Claude Code", mf.CC4) not in rows               # 50 days old
    assert ("OpenCode", mf.OC_ROOT) in rows and rows[("OpenCode", mf.OC_ROOT)]["by_model"]["claude-opus-5-5"]["fresh_input"] == 150
    # 40 days: CC3's old call (1000 in / 1000 out) now counts; CP4 (start 31 days ago) is in
    # the window, so its cumulative totals count; the 45-day-old OpenCode message and CC4 stay out
    code, out, err, data = report(days=40)
    assert code == 0
    sf, rows = load_rows(data, out)
    cc3 = rows[("Claude Code", mf.CC3)]["by_model"]["claude-opus-5-5"]
    assert tuple(cc3[b] for b in BUCKETS) == (1011, 22, 33, 0, 1044), cc3
    cp4 = rows[("Copilot CLI", mf.CP4)]["by_model"]["claude-sonnet-5.5"]
    assert tuple(cp4[b] for b in BUCKETS) == (9000, 0, 0, 0, 900), cp4
    assert out["coverage"]["cumulative_only_excluded"] == {"sessions": 0, "tokens": 0}
    assert rows[("OpenCode", mf.OC_ROOT)]["by_model"]["claude-opus-5-5"]["fresh_input"] == 150
    assert ("Claude Code", mf.CC4) not in rows
    assert out["sessions"] == 14


# --- price file lifecycle ------------------------------------------------------------------------------

def test_first_run_creates_price_file():
    data = tmpdir("first-run")
    code, out, err, _ = report(pricing=None, data=data)
    assert code == 0, err
    pricing = data / "pricing.csv"
    assert out["pricing_file"] == {"path": str(pricing), "created": True}
    text = pricing.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines[0] == ("model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m,"
                        "cache_write_1h_per_1m,remarks")
    models = [ln.split(",")[0] for ln in lines[1:]]
    assert models == ["azure/gpt-6-sol-20261208", "claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5.5",
                      "gpt-6-sol", "gpt-6.2-sol", "gpt-6.2-sol-mini", "mystery-model"], models
    for ln in lines[1:]:   # prices blank
        assert ln.split(",")[1:] == [""] * 6, ln
    if POSIX:
        assert stat.S_IMODE(pricing.stat().st_mode) == 0o600
    # same-run costs: every model is unpriced, so there is no number to show
    assert out["total_cost_label"] == "no price" and out["total_cost"] == 0
    sf, rows = load_rows(data, out)
    assert {r["state"] for r in rows.values()} == {"no price"}
    assert all(r["cost"] == 0 for r in rows.values())
    assert out["by_tool"]["Copilot VS Code"]["sessions"] == 1
    # tokens are still reported exactly
    assert tuple(out["tokens"][b] for b in BUCKETS) == TOTAL_TOKENS
    assert out["unpriced_tokens"] == sum(sum(v) for e in EXPECTED.values() for v in e["models"].values())
    # re-running now finds the file and neither recreates nor rewrites it
    before = pricing.read_bytes()
    code, out2, err, _ = report(pricing=None, data=data)
    assert out2["pricing_file"]["created"] is False and pricing.read_bytes() == before


def test_fresh_data_dir_is_private():
    """The data dir holds prompt text: a dir the first run creates is 0700 whatever the umask, and
    a dir that already exists keeps the mode it had."""
    if not POSIX:
        return
    for i, mask in enumerate((0o022, 0o000, 0o177)):
        parent = tmpdir("fresh-%d" % i)
        data = parent / "nested" / "agent-cost"       # neither level exists yet
        old = os.umask(mask)
        try:
            code, out, err, _ = report(pricing=None, data=data)
        finally:
            os.umask(old)
        assert code == 0 and out["pricing_file"]["created"] is True, (code, err)
        assert stat.S_IMODE(data.stat().st_mode) == 0o700, (oct(mask), oct(data.stat().st_mode))
        for name in ("pricing.csv", Path(out["report_path"]).name, Path(out["sessions_file"]).name):
            assert stat.S_IMODE((data / name).stat().st_mode) == 0o600, name
    # an existing directory is never re-moded
    keep = tmpdir("fresh-keep")
    os.chmod(keep, 0o755)
    code, out, err, _ = report(pricing=None, data=keep)
    assert code == 0 and stat.S_IMODE(keep.stat().st_mode) == 0o755
    # a --pricing path in a directory that does not exist yet is private too
    other = tmpdir("fresh-pricing") / "sheets"
    code, out, err, _ = report(pricing=other / "p.csv", data=tmpdir("fresh-pricing-data"))
    assert code == 0 and out["pricing_file"]["created"] is True
    assert stat.S_IMODE(other.stat().st_mode) == 0o700


def test_existing_price_file_is_byte_identical():
    data = tmpdir("existing-price")
    original = ("\ufeffmodel,input_per_1m,output_per_1m\r\nclaude-opus-5-5, $10 ,50\r\n"
                "weird,,\n  \n").encode("utf-8")
    pricing = data / "pricing.csv"
    pricing.write_bytes(original)
    os.utime(pricing, (1_000_000_000, 1_000_000_000))
    code, out, err, _ = report(pricing=None, data=data)
    assert code == 0 and out["pricing_file"]["created"] is False
    assert pricing.read_bytes() == original
    assert pricing.stat().st_mtime == 1_000_000_000
    # newly seen models are not added to it either
    assert b"gpt-6.2-sol" not in pricing.read_bytes()
    sf, rows = load_rows(data, out)
    assert rows[("Claude Code", mf.CC2)]["state"] == "priced"       # opus matched through the sheet
    assert rows[("Codex", mf.CX4)]["state"] == "no price"


def test_unreadable_price_file_is_a_warning():
    data = tmpdir("bad-price")
    (data / "pricing.csv").write_bytes(b"\xff\xfe\x00 not utf-8 \x80\x81")
    code, out, err, _ = report(pricing=None, data=data)
    assert code == 0
    assert out["total_cost_label"] == "no price"
    assert any("pricing" in w.lower() for w in out["warnings"]), out["warnings"]
    (data / "pricing.csv").write_text("nothing,useful\n1,2\n", encoding="utf-8")
    code, out, err, _ = report(pricing=None, data=data)
    assert code == 0 and any("model" in w for w in out["warnings"]), out["warnings"]


# --- exit 2, source errors -------------------------------------------------------------------------------

def test_empty_home_exit_2_names_every_path():
    empty = tmpdir("empty-home")
    data = TMP_ROOT / "empty-parent" / "empty-data"
    code, out, err, _ = report(home=empty, pricing=None, data=data)
    assert code == 2, (code, err)
    assert out and out["error"]
    assert not data.parent.exists(), "exit 2 creates nothing: no data dir, report, sessions or price file"
    expected = [
        empty / ".claude" / "projects",
        empty / ".codex" / "sessions", empty / ".codex" / "archived_sessions",
        empty / ".copilot" / "session-state",
        empty / ".local" / "share" / "opencode" / "opencode.db",
        empty / ".local" / "share" / "opencode" / "storage",
        empty / "Library" / "Application Support" / "Claude" / "local-agent-mode-sessions",
        empty / ".config" / "Claude" / "local-agent-mode-sessions",
        empty / "AppData" / "Roaming" / "Claude" / "local-agent-mode-sessions",
        empty / "AppData" / "Local" / "opencode" / "opencode.db",
        empty / "AppData" / "Roaming" / "opencode" / "storage",
    ]
    for p in expected:
        assert str(p) in out["error"], (str(p), out["error"])
    # and every path the sources claim to have checked is in the message
    for key, src in out["sources"].items():
        assert src["paths_checked"], key
        for p in src["paths_checked"]:
            assert p in out["error"], (key, p)
        assert src["sessions"] == 0 and src["path"] is None
    for key in ("runtime", "window_days", "run_id", "warnings"):
        assert key in out


def test_sessions_without_tokens_are_not_sessions():
    d = tmpdir("zero-token-home")
    mf.write(d / ".claude" / "projects" / "-x" / "s.jsonl", mf.jsonl([
        mf.cl_user(NOW - 3600, "hello", "s"),
        mf.cl_assistant(NOW - 3000, "claude-opus-5-5", "m1", "r1", mf.cl_usage(0, 0, 0, cc_total=0), "s")]))
    code, out, err, data = report(home=d, pricing=None, data=tmpdir("zero-token-data"))
    assert code == 2, (code, out)


def test_source_errors_are_visible():
    d = tmpdir("errors-home")
    # a corrupt OpenCode db next to a good legacy store: the db is reported, the legacy store counts
    base = d / ".local" / "share" / "opencode"
    base.mkdir(parents=True)
    (base / "opencode.db").write_bytes(b"this is not a sqlite database at all" * 50)
    mf.write(base / "storage" / "session" / "global" / "ses_ok.json",
             {"id": "ses_ok", "directory": "/tmp/p", "title": "legacy ok", "time": {"created": mf.ms(NOW - 7200)}})
    mf.write(base / "storage" / "message" / "ses_ok" / "msg_1.json",
             dict(mf.oc_assistant(NOW - 7000, "claude-opus-5-5", 10, 5, 0, 0, 0), id="msg_1"))
    # an unreadable Copilot summary store and a compressed Codex rollout nobody can decompress
    mf.write(d / ".copilot" / "session-store.db", "garbage, not sqlite")
    cp_dir = d / ".copilot" / "session-state" / "cp-ok"
    mf.write(cp_dir / "events.jsonl", mf.jsonl([
        mf.cp_start(NOW - 3600, "cp-ok", "/tmp/p"), mf.cp_usage_record(NOW - 3500, "gpt-6.2-sol", 100, 0, 0, 10)]))
    bad = d / ".codex" / "sessions" / "2026" / "12" / "08" / "rollout-2026-12-08T00-00-00-bad.jsonl.zst"
    mf.write(bad, "definitely not zstd")
    code, out, err, data = report(home=d, pricing=None, data=tmpdir("errors-data"))
    assert code == 0, (code, out, err)
    src = out["sources"]
    oc = src["opencode"]["errors"]
    assert len(oc) == 1 and oc[0]["path"].endswith("opencode.db") and oc[0]["error"], oc
    assert src["opencode"]["sessions"] == 1
    cp = src["copilot"]["errors"]
    assert len(cp) == 1 and cp[0]["path"].endswith("session-store.db"), cp
    assert src["copilot"]["sessions"] == 1
    cx = src["codex"]["errors"]
    assert len(cx) == 1 and cx[0]["path"].endswith(".jsonl.zst") and cx[0]["error"], cx
    html_text = Path(out["report_path"]).read_text(encoding="utf-8")
    assert "opencode.db" in html_text and "session-store.db" in html_text and ".jsonl.zst" in html_text
    # the exit-2 JSON carries source errors too
    d2 = tmpdir("errors-home-2")
    (d2 / ".local" / "share" / "opencode").mkdir(parents=True)
    (d2 / ".local" / "share" / "opencode" / "opencode.db").write_bytes(b"nope" * 100)
    code, out, err, _ = report(home=d2, pricing=None, data=tmpdir("errors-data-2"))
    assert code == 2 and len(out["sources"]["opencode"]["errors"]) == 1


def test_compressed_codex_rollout_when_a_decompressor_exists():
    zstd = shutil.which("zstd")
    if not zstd and sys.version_info < (3, 14):
        return
    d = tmpdir("zst-home")
    plain = d / "plain.jsonl"
    tid = "019ffff1-0000-7000-8000-0000000000aa"
    lines = [mf.cx_meta(NOW - 3600, tid, "/tmp/p"), mf.cx_ctx(NOW - 3599, "gpt-6.2-sol"),
             mf.cx_record(NOW - 3500, "resp_z", mf.cx_usage(1000, 400, 0, 50))]
    plain.write_text(mf.jsonl(lines), encoding="utf-8")
    dest = d / ".codex" / "sessions" / "2026" / "12" / "08"
    dest.mkdir(parents=True)
    if zstd:
        subprocess.run([zstd, "-q", str(plain), "-o", str(dest / ("rollout-2026-12-08T00-00-00-%s.jsonl.zst" % tid))],
                       check=True)
    else:
        from compression import zstd as z  # Python 3.14+
        (dest / ("rollout-2026-12-08T00-00-00-%s.jsonl.zst" % tid)).write_bytes(z.compress(plain.read_bytes()))
    code, out, err, data = report(home=d, pricing=None, data=tmpdir("zst-data"))
    assert code == 0, (out, err)
    sf, rows = load_rows(data, out)
    assert tuple(rows[("Codex", tid)]["by_model"]["gpt-6.2-sol"][b] for b in BUCKETS) == (600, 400, 0, 0, 50)


# --- report content and safety -----------------------------------------------------------------------------

def test_html_report_content_and_safety():
    code, out, err, data = report()
    text = Path(out["report_path"]).read_text(encoding="utf-8")
    # every log-derived string is escaped: the markup title shows as text, never as markup
    assert mf.MARKUP_TITLE not in text
    assert "&lt;img src=x onerror=alert(1)&gt;" in text and "&lt;script&gt;alert(" in text
    assert "<img" not in text and "<script>alert" not in text
    # exactly two script elements (theme init in <head>, then theme toggle + sorter); neither builds HTML
    assert len(re.findall(r"<script\b", text)) == 2
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", text, re.S)
    assert len(scripts) == 2
    for script in scripts:
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function("):
            assert banned not in script, banned
    # no external resource of any kind
    assert not re.search(r"https?://", text)
    tags = TagCollector()
    tags.feed(text)
    assert not tags.tags & {"img", "link", "iframe", "object", "embed", "form", "base", "video", "audio",
                            "source", "input", "svg"}, tags.tags
    assert not tags.attrs & {"src", "href", "srcset", "action", "poster", "formaction", "data", "onclick",
                             "onerror", "onload"}, tags.attrs
    assert "url(" not in text and "@import" not in text
    assert "prefers-color-scheme" in text
    # sections the design lists
    for needle in ("Agent cost report", "Totals", "By tool", "By model", "Sessions", "Assumptions",
                   "priced subtotal", "$0.7421"):
        assert needle in text, needle
    # header facts
    assert str(SHEET) in text and "30 days" in text
    assert "10%" in text and "125%" in text and "200%" in text      # fallback rates stated
    assert "claude-opus-5-5" in text                                  # which models used them
    assert "mystery-model" in text and "gpt-6-sol" in text            # unpriced models listed
    assert "Copilot VS Code" in text and "1,542,301" in text and "89,286" in text and "20,245" in text
    assert "cumulative" in text.lower()                              # the excluded old-Copilot session
    # rows carry sortable data attributes, not log HTML; every log string in a title attribute is escaped too
    assert "data-sort=" in text
    # structure: one h1, headings in order, a skip link to a real target, header sort buttons with aria-sort
    assert tags.headings[0] == "h1" and tags.headings.count("h1") == 1
    assert all(int(b[1]) - int(a[1]) <= 1 for a, b in zip(tags.headings, tags.headings[1:])), tags.headings
    assert tags.local_hrefs == ["#sessions"] and 'id="sessions"' in text and "Skip to sessions" in text
    heads = re.findall(r'<th scope="col"[^>]*aria-sort="(none|ascending|descending)"[^>]*><button type="button"', text)
    assert len(heads) == 8 and heads.count("descending") == 1, heads
    assert "agent-cost-theme" in text and "data-theme" in text


def test_html_report_marks_states():
    code, out, err, data = report()
    text = Path(out["report_path"]).read_text(encoding="utf-8")
    assert "partial" in text and "fallback" in text      # CP3 / OC row are partial; opus rows used fallback
    assert "unpriced" in text
    # the first-run report says the price sheet was just created and every row has no price
    d = tmpdir("first-run-html")
    code, out, err, _ = report(pricing=None, data=d)
    text = Path(out["report_path"]).read_text(encoding="utf-8")
    assert "no price" in text and str(d / "pricing.csv") in text and "created" in text.lower()


def test_detect_writes_nothing_and_sees_sandboxes():
    work = tmpdir("detect-cwd")
    before = sorted(p for p in FIX.rglob("*"))
    code, out, err = run(["detect", "--home", HOME], cwd=work)
    assert code == 0 and out["sandboxed"] is False and out["runtime"] == "host", (out, err)
    assert set(out["reachable_sources"]) == {"claude-code", "claude-cowork", "codex", "copilot", "opencode"}
    assert sorted(p for p in FIX.rglob("*")) == before and not list(work.iterdir())
    assert not (TMP_ROOT / "fakehome" / ".agent-cost").exists()
    sandbox = mf.make_sandbox(tmpdir("sandbox"), NOW)
    code, out, err = run(["detect", "--home", sandbox], cwd=work)
    assert code == 0 and out["sandboxed"] is True and out["runtime"] == "claude-cowork", out
    assert "/agent-cost" in out["recommendation"] and "agent-insights" not in out["recommendation"]
    assert not list(work.iterdir())
    # report inside a sandbox-shaped home still carries the runtime
    code, out2, err, _ = report(home=sandbox, pricing=None, data=tmpdir("sandbox-data"))
    assert code == 2 and out2["runtime"]["sandboxed"] is True


def test_cli_misuse_is_not_exit_2():
    code, out, err = run(["report", "--days", "0", "--home", HOME, "--data-dir", tmpdir("misuse")])
    assert code == 1 and out and out["error"], (code, out)
    code, out, err = run(["bogus"])
    assert code == 1
    code, out, err = run([])
    assert code == 1


TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]


def main():
    try:
        for t in TESTS:
            t()
    finally:
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
    print("ok")


if __name__ == "__main__":
    main()
