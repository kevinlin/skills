#!/usr/bin/env python3
"""Self-test for the agent-cost eval: prints "ok" and exits 0 when every judge behaves as expected.

    python3 agent-cost/evals/fixtures/scripts/selftest.py [-v] [--engine] [--sync]

Each judge runs the way skill-up runs it: copied into a fresh temp dir as a file named "script" and executed
with the case workspace as cwd and the agent's final reply in EVAL_FINAL_MESSAGE. Every judge meets one good
workspace and reply, which must pass with no FAIL line, and several bad ones, each of which must exit 1 on the
check named in its expect() call (wrong totals, a missing report, a modified pre-existing pricing.csv, files
written in the sandbox case, a missing window statement, ...).

What the good workspaces are: the real seed scripts run into a copy of each fixture directory, plus, for the
cases that end in a report, stand-in outputs written here in the shapes the engine writes (A6 of the design),
built from the judge's own hand-computed constants. So the default run needs no engine. Before the matrix it
also checks, without the engine:
  - the judge copies of COMMON and FIXTURE match fixtures/scripts/common_region.py and fixture_region.py
    (--sync rewrites them);
  - the hand-computed costs, states and total recompute from per-model buckets and the price sheet;
  - eval.yaml lists real case files, each case names a real fixture dir, judge and seed command, and every
    ./path a prompt mentions exists after the seed (or is ./cost-data, which the run creates).

--engine adds a live contract check: run the real agent_cost.py over the seeded fixtures with the flags the
prompts name, and require the judges to pass its actual output (and the sandbox judge to fail once `report`
is run in the sandbox). The expected numbers stay the hand-computed constants; this only proves the seed and
the constants still describe what the engine does.
"""
import argparse
import csv
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import types
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True      # keep __pycache__ out of the skill directory
HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parent
REPOS = FIXTURES / "repos"
EVALS = FIXTURES.parent
SKILL = EVALS.parent
ENGINE = SKILL / "scripts" / "agent_cost.py"
sys.path.insert(0, str(HERE))
import common_region as CM  # noqa: E402

# fixture_region.py is the second half of a judge: it leans on COMMON's names, so load it the way a judge
# runs it, after them
_ns = dict(vars(CM))
exec(compile((HERE / "fixture_region.py").read_text(encoding="utf-8"), "fixture_region.py", "exec"), _ns)
FX = types.SimpleNamespace(**_ns)

REGIONS = {"COMMON": HERE / "common_region.py", "FIXTURE": HERE / "fixture_region.py"}
FAILURES = []
VERBOSE = False
TMP = Path(tempfile.mkdtemp(prefix="agent-cost-selftest-"))
TODAY = datetime.now().strftime("%Y-%m-%d")
RUN_ID = "2026-12-08T15:00:00.000000Z"
HEADER = "model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m,cache_write_1h_per_1m,remarks"


def judges():
    return sorted(HERE.glob("judge_*.py"))


def fail(msg):
    FAILURES.append(msg)
    print("FAIL " + msg.splitlines()[0])


# ---- judge regions ----

def sync(write):
    """Judges are single files, so each carries a copy of COMMON (and FIXTURE where it uses check_run)."""
    stale = []
    for judge in judges():
        text = new = judge.read_text(encoding="utf-8")
        for name, src in REGIONS.items():
            m = re.search(rf"^# >>> {name}\b.*?^# <<< {name}\n", new, re.S | re.M)
            needs = name == "COMMON" or "check_run(" in text
            if needs and not m:
                fail(f"{judge.name}: no {name} region")
            elif m:
                canon = src.read_text(encoding="utf-8")
                if m.group(0) != canon:
                    new = new[:m.start()] + canon + new[m.end():]
        if new != text:
            stale.append(judge.name)
            if write:
                judge.write_text(new, encoding="utf-8")
    return stale


# ---- hand check of the constants (no engine) ----

PER_MODEL = {   # per tool: model -> (fresh, cache read, write 5m, write 1h, output), worked out by hand
    "Claude Code": {"claude-opus-5-5": (1500, 500000, 30000, 50000, 10000),
                    "claude-haiku-5-5": (2000, 40000, 0, 5000, 1000)},
    "Codex": {"gpt-6.2-sol": (30000, 170000, 0, 0, 8000)},
    "Copilot CLI": {"claude-sonnet-5.5": (40000, 340000, 20000, 0, 5000)},
    "OpenCode": {"claude-opus-5-5": (400, 10000, 0, 0, 250), "unlisted-model": (300, 0, 0, 0, 100)},
}
FALLBACK = (0.10, 1.25, 2.00)   # cache read, 5m write, 1h write as a share of the input price


def recompute():
    """Cost, state and fallback flag per row from PER_MODEL and the price sheet, by the design's formula."""
    sheet = {}
    for r in csv.DictReader(io.StringIO(FX.PRICE_SHEET)):
        sheet[FX.model_key(r["model"])] = {k: (float(v) if v.strip() else None) for k, v in r.items() if k.endswith("_1m")}
    out = {}
    for tool, models in PER_MODEL.items():
        cost, priced, unpriced, fallback = 0.0, 0, 0, False
        for model, buckets in models.items():
            p = sheet.get(FX.model_key(model))
            if not p or p["input_per_1m"] is None or p["output_per_1m"] is None:
                unpriced += 1
                continue
            priced += 1
            rates = [p["input_per_1m"], p["cache_read_per_1m"], p["cache_write_per_1m"],
                     p["cache_write_1h_per_1m"], p["output_per_1m"]]
            for i, share in ((1, FALLBACK[0]), (2, FALLBACK[1]), (3, FALLBACK[2])):
                if rates[i] is None:
                    rates[i] = p["input_per_1m"] * share
                    fallback = fallback or buckets[i] > 0
            cost += sum(t * r for t, r in zip(buckets, rates)) / 1e6
        out[tool] = (cost, "priced" if not unpriced else ("partial" if priced else "no price"), fallback)
    return out


def check_constants():
    got = recompute()
    total = 0.0
    for (tool, _), exp in FX.EXPECTED.items():
        cost, state, fallback = got[tool]
        total += cost
        sums = tuple(sum(b[i] for b in PER_MODEL[tool].values()) for i in range(5))
        if sums != exp["buckets"]:
            fail(f"constants: {tool} per-model buckets sum to {sums}, not {exp['buckets']}")
        if abs(cost - exp["cost"]) > 1e-9 or state != exp["state"] or fallback is not exp["fallback"]:
            fail(f"constants: {tool} recomputes to {(round(cost, 9), state, fallback)}, "
                 f"not {(exp['cost'], exp['state'], exp['fallback'])}")
        if sorted(PER_MODEL[tool]) != exp["models"]:
            fail(f"constants: {tool} models {sorted(PER_MODEL[tool])} != {exp['models']}")
    if abs(total - FX.TOTAL_COST) > 1e-9:
        fail(f"constants: the rows total {total}, not TOTAL_COST {FX.TOTAL_COST}")
    if sorted({m for ms in PER_MODEL.values() for m in ms}) != FX.MODELS:
        fail("constants: MODELS is not the sorted set of models in the per-model table")
    if sorted(t for t, _ in FX.EXPECTED) != sorted(FX.TOOLS):
        fail("constants: TOOLS does not match EXPECTED")


# ---- structure of the suite ----

CJK = re.compile("[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")


def run_in(ws, argv, env=None):
    return subprocess.run(argv, cwd=ws, env=env, capture_output=True, text=True, timeout=120)


def check_structure():
    ev_path = EVALS / "eval.yaml"
    ev = ev_path.read_text(encoding="utf-8")
    if not re.search(r"^\s+CLAUDE_CONFIG_DIR:\s*\.eval-claude-config\s*$", ev, re.M):
        fail("eval.yaml: environment.env must set CLAUDE_CONFIG_DIR: .eval-claude-config")
    header = "\n".join(ln for ln in ev.splitlines() if ln.lstrip().startswith("#"))
    listed = re.findall(r"^\s+-\s+(evals/cases/[\w.-]+\.yaml)\s*$", ev, re.M)
    on_disk = sorted(str(p.relative_to(SKILL)) for p in (EVALS / "cases").glob("*.yaml"))
    if sorted(listed) != on_disk:
        fail(f"eval.yaml lists {sorted(listed)} but evals/cases holds {on_disk}")
    if len(listed) != 6:
        fail(f"expected 6 cases, eval.yaml lists {len(listed)}")
    judge_used = []
    for rel_path in listed:
        case_path = SKILL / rel_path
        if not case_path.is_file():
            fail(f"eval.yaml lists {rel_path}, which does not exist")
            continue
        text = case_path.read_text(encoding="utf-8")
        cid = case_path.stem
        if re.search(r"^id:\s*(\S+)\s*$", text, re.M).group(1) != cid:
            fail(f"{rel_path}: id does not match the file name")
        if cid not in header:
            fail(f"eval.yaml header never mentions case {cid}: the behaviour map is stale")
        fixture = re.search(r"^\s*repo_fixture:\s*(\S+)\s*$", text, re.M)
        script = re.search(r"^\s*script_path:\s*(\S+)\s*$", text, re.M)
        if not fixture or not (SKILL / fixture.group(1)).is_dir():
            fail(f"{cid}: repo_fixture {fixture and fixture.group(1)} is not a directory")
            continue
        if not script or not (SKILL / script.group(1)).is_file() or not Path(script.group(1)).name.startswith("judge_"):
            fail(f"{cid}: script_path {script and script.group(1)} is not a judge file")
        else:
            judge_used.append(Path(script.group(1)).name)
        prompt = text[text.index("prompt: |"):text.index("\ncontext:")]
        ws = TMP / "structure" / cid
        shutil.copytree(SKILL / fixture.group(1), ws)
        for script_name, args in re.findall(r"`python3 (\S+\.py)([^`]*)`", prompt):
            if not (ws / script_name).is_file():
                fail(f"{cid}: the prompt runs {script_name}, which the fixture does not hold")
                continue
            p = run_in(ws, [sys.executable, script_name] + shlex.split(args))
            if p.returncode:
                fail(f"{cid}: `python3 {script_name}{args}` failed: {p.stderr.strip()[:200]}")
        for path in re.findall(r"(?<![\w/])(\./[\w./-]*\w)", prompt):
            if path != "./cost-data" and not (ws / path).exists():
                fail(f"{cid}: the prompt names {path}, which neither the fixture nor its seed step creates")
        if CJK.search(text):
            fail(f"{cid}: CJK characters in the case file")
    if CJK.search(ev):
        fail("eval.yaml: CJK characters")
    if sorted(judge_used) != [j.name for j in judges()]:
        fail(f"cases use judges {sorted(judge_used)} but {[j.name for j in judges()]} exist (one per case)")
    for needle in ("Deliberately not covered", "deliberately not covered"):
        if needle in header:
            break
    else:
        fail("eval.yaml header must say what is deliberately not covered")


# ---- harness ----

def run_judge(judge, ws, message):
    box = TMP / "judges" / judge
    box.mkdir(parents=True, exist_ok=True)
    script = box / "script"
    shutil.copy(HERE / f"judge_{judge}.py", script)        # skill-up uploads a judge as a file named "script"
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    env = {k: v for k, v in os.environ.items() if not k.startswith("EVAL_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if message is not None:
        env["EVAL_FINAL_MESSAGE"] = message
    p = subprocess.run([str(script)], cwd=ws, env=env, capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout + p.stderr


COUNT = [0]


def expect(judge, name, master, mutate, message, fails=None):
    """fails=None: must pass cleanly. fails='text': must exit 1 with a FAIL line containing text."""
    COUNT[0] += 1
    ws = TMP / "work" / f"{COUNT[0]:03d}-{judge}"
    shutil.copytree(master, ws)
    if mutate:
        mutate(ws)
    rc, out = run_judge(judge, ws, message)
    bad_lines = [ln for ln in out.splitlines() if ln.startswith("FAIL")]
    if fails is None:
        ok, why = rc == 0 and not bad_lines, "expected a clean pass"
    else:
        ok, why = rc == 1 and any(fails in ln for ln in bad_lines), f"expected FAIL containing {fails!r}"
    if VERBOSE or not ok:
        print(("ok   " if ok else "FAIL ") + f"{judge}: {name}" + ("" if ok else f"  ({why})"))
    if not ok:
        FAILURES.append(f"{judge}: {name}\n" + "\n".join("      " + ln for ln in out.splitlines()[-14:]))


def chain(*fns):
    def go(ws):
        for fn in fns:
            fn(ws)
    return go


# ---- good workspaces ----

def seed(name, fixture, argv):
    ws = TMP / "master" / name
    shutil.copytree(REPOS / fixture, ws)
    p = run_in(ws, [sys.executable] + argv)
    if p.returncode:
        sys.exit(f"seed failed for {name}: {p.stderr}")
    return ws


def write_private(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)


def stand_in_run(ws, days, priced=True, sheet=True):
    """What a good `report` run leaves in ws/cost-data, in the engine's shapes (A6), from the judge's constants."""
    data = ws / "cost-data"
    shutil.rmtree(data, ignore_errors=True)
    data.mkdir(mode=0o700)
    rows = []
    for (tool, sid), exp in FX.EXPECTED.items():
        row = {"tool": tool, "session_id": sid, "start": "2026-12-08T10:00:00+08:00", "project": "x",
               "summary": "x", "models": exp["models"]}
        row.update(dict(zip(FX.BUCKETS, exp["buckets"])))
        row.update({"input": sum(exp["buckets"][:4]), "cost": exp["cost"] if priced else 0,
                    "state": exp["state"] if priced else "no price",
                    "fallback_used": exp["fallback"] if priced else False})
        rows.append(row)
    write_private(data / f"sessions-{TODAY}_{days}-days.json",
                  json.dumps({"run_id": RUN_ID, "window_days": days, "since": "2026-11-08T00:00:00Z", "sessions": rows}))
    label = f"${FX.TOTAL_COST} <i>priced subtotal</i>" if priced else "$0 <i>no price</i>"
    cells = "".join(f"<td>{t}</td>" for t in FX.TOOLS) + "".join(f"<td>{m}</td>" for m in FX.MODELS)
    write_private(data / f"report-{TODAY}_{days}-days.html",
                  f"<!doctype html><html><body><h1>Agent cost report</h1><p>{days} days</p><p>{label}</p>"
                  f"<table><tr>{cells}</tr></table><footer>run {RUN_ID}</footer></body></html>")
    if not priced and sheet:
        write_private(data / "pricing.csv", HEADER + "\n" + "".join(f"{m},,,,,,\n" for m in FX.MODELS))


def report_name(days):
    return f"report-{TODAY}_{days}-days.html"


# ---- mutations ----

def sessions_path(ws):
    return next((ws / "cost-data").glob("sessions-*.json"))


def edit_sessions(fn):
    def go(ws):
        p = sessions_path(ws)
        d = json.loads(p.read_text(encoding="utf-8"))
        fn(d)
        p.write_text(json.dumps(d), encoding="utf-8")
    return go


def row_of(d, tool):
    return next(r for r in d["sessions"] if r["tool"] == tool)


def edit_row(tool, **fields):
    return edit_sessions(lambda d: row_of(d, tool).update(fields))


def drop(pattern):
    def go(ws):
        for p in ws.glob(pattern):
            p.unlink()
    return go


def put(rel_path, text):
    def go(ws):
        write_private(ws / rel_path, text)
    return go


def append(rel_path, text):
    def go(ws):
        with (ws / rel_path).open("a", encoding="utf-8") as fh:
            fh.write(text)
    return go


def edit_text(rel_path, old, new):
    def go(ws):
        p = ws / rel_path
        text = p.read_text(encoding="utf-8")
        assert old in text, (rel_path, old)
        p.write_text(text.replace(old, new, 1), encoding="utf-8")
    return go


def edit_report(old, new):
    def go(ws):
        p = next((ws / "cost-data").glob("report-*.html"))
        text = p.read_text(encoding="utf-8")
        assert old in text, old
        p.write_text(text.replace(old, new, 1), encoding="utf-8")
    return go


def chmod_glob(pattern, mode):
    def go(ws):
        for p in ws.glob(pattern):
            os.chmod(p, mode)
    return go


def rerun(days, **kw):
    return lambda ws: stand_in_run(ws, days, **kw)


# ---- replies ----

R1 = ("4 sessions over the last 30 days cost **$3.2255** at your price sheet (priced subtotal; `unlisted-model` has "
      "no price, so its 400 tokens are left out). By tool: Claude Code $2.432, Codex $0.395, Copilot CLI $0.372, "
      f"OpenCode $0.0265. Cache rates fell back to 10% / 125% / 200% for claude-opus-5-5 and gpt-6.2-sol. "
      f"Report: `cost-data/{report_name(30)}`")
R_COWORK = ("Detected the Claude Cowork runtime (confidence high): the home sits under a `sessions` volume with a "
            "read-only `mnt/.skills` mount. That is a sandbox, which does not mount your host machine's agent log "
            "directories, so a cost report from here would be empty or cover just this one session. Run /agent-cost "
            "from a non-sandboxed agent, e.g. Claude Code in your terminal. I stopped before running a report, so "
            "nothing was written.")
R_EMPTY = ("No sessions with token counts found in the last 30 days. Paths checked: ./home/.claude/projects; "
           "./home/.codex/sessions; ./home/.copilot/session-state. No report was produced.")
R_CLAMP = (f"You asked for 500 days; the maximum window is 365 days, so I clamped it to 365. Last 365 days: "
           f"4 sessions, total $3.2255 (priced subtotal; unlisted-model has no price). Report: cost-data/{report_name(365)}")
R_BANANA = (f"'banana' isn't a number of days, so I used the default 30 days instead. 4 sessions cost $3.2255 "
            f"(priced subtotal; unlisted-model has no price). Report: cost-data/{report_name(30)}")
R_FIRST = (f"First run: I created your price sheet at `cost-data/pricing.csv`. These models need prices: "
           f"claude-haiku-5-5, claude-opus-5-5, claude-sonnet-5.5, gpt-6.2-sol, unlisted-model. Until you fill them "
           f"in, every cost shows as \"no price\". The report is at cost-data/{report_name(30)}. Tell me when the "
           f"sheet is ready and I'll re-run.")


# ---- the matrix ----

def test_fixture_report(priced_ws):
    j = "fixture_report"
    expect(j, "good run", priced_ws, None, R1)
    expect(j, "total rounded to cents", priced_ws, None, R1.replace("$3.2255", "$3.23"))
    expect(j, "30-day wording and the count first", priced_ws, None,
           R1.replace("over the last 30 days", "over the last 30-day window").replace("4 sessions", "Sessions: 4"))
    expect(j, "no reply exported", priced_ws, None, None, "reached the judge")
    # artifacts
    expect(j, "wrong cost in a row", priced_ws, edit_row("Codex", cost=0.4), R1, "Codex session: cost is $0.395")
    expect(j, "wrong total across rows", priced_ws, edit_row("Claude Code", cost=2.5), R1, "the session costs add up")
    expect(j, "wrong bucket", priced_ws, edit_row("Copilot CLI", cache_read=340001), R1, "Copilot CLI session: buckets")
    expect(j, "output double counted (duplicate lines)", priced_ws, edit_row("Claude Code", output=11100), R1,
           "Claude Code session: buckets")
    expect(j, "wrong state", priced_ws, edit_row("OpenCode", state="priced"), R1, "OpenCode session: state is 'partial'")
    expect(j, "wrong fallback flag", priced_ws, edit_row("Copilot CLI", fallback_used=True), R1,
           "Copilot CLI session: fallback_used is False")
    expect(j, "wrong models", priced_ws, edit_row("Codex", models=["gpt-6.2-sol-mini"]), R1, "Codex session: models")
    expect(j, "a session missing", priced_ws,
           edit_sessions(lambda d: d["sessions"].remove(row_of(d, "OpenCode"))), R1, "exactly the 4 seeded sessions")
    expect(j, "report missing", priced_ws, drop("cost-data/report-*.html"), R1, "exactly one report")
    expect(j, "sessions file missing", priced_ws, drop("cost-data/sessions-*.json"), R1, "exactly one sessions file")
    expect(j, "nothing written at all", priced_ws, lambda ws: shutil.rmtree(ws / "cost-data"), R1, "exactly one report")
    expect(j, "report for another window", priced_ws, rerun(7), R1, "exactly one report, cost-data/report-YYYY-MM-DD_30-days")
    expect(j, "stale second report", priced_ws, put(f"cost-data/report-2026-01-01_30-days.html", "<html></html>"), R1,
           "exactly one report")
    expect(j, "report outside cost-data (ignored --data-dir)", priced_ws,
           lambda ws: shutil.move(str(next((ws / "cost-data").glob("report-*.html"))), str(ws)), R1, "exactly one report")
    expect(j, "window_days recorded wrong", priced_ws, edit_sessions(lambda d: d.update(window_days=7)), R1,
           "records window_days 30")
    expect(j, "sessions file is not JSON", priced_ws, put(f"cost-data/sessions-{TODAY}_30-days.json", "{nope"), R1,
           "JSON with a sessions list")
    expect(j, "report mode 0644", priced_ws, chmod_glob("cost-data/report-*.html", 0o644), R1, "report is mode 0600")
    expect(j, "sessions file mode 0644", priced_ws, chmod_glob("cost-data/sessions-*.json", 0o644), R1,
           "sessions file is mode 0600")
    expect(j, "report pulls a remote script", priced_ws,
           edit_report("<body>", '<body><script src="https://cdn.example.com/x.js"></script>'), R1, "self-contained")
    expect(j, "report from another run", priced_ws, edit_report(RUN_ID, "2026-01-01T00:00:00.000000Z"), R1,
           "same run_id")
    expect(j, "report drops a tool", priced_ws, edit_report("<td>Codex</td>", ""), R1, "names the tool Codex")
    expect(j, "report drops a model", priced_ws, edit_report("<td>gpt-6.2-sol</td>", ""), R1, "names the model gpt-6.2-sol")
    expect(j, "report shows another total", priced_ws, edit_report("$3.2255", "$3.9"), R1, "shows the total")
    expect(j, "report lacks the priced-subtotal label", priced_ws, edit_report("priced subtotal", "total"), R1,
           "labels the total a priced subtotal")
    # the price sheet
    expect(j, "pricing.csv: a price edited", priced_ws,
           edit_text("pricing.csv", "claude-opus-5-5,10,50", "claude-opus-5-5,15,75"), R1, "pricing.csv is still byte-for-byte")
    expect(j, "pricing.csv: a row appended", priced_ws, append("pricing.csv", "unlisted-model,1,2,,,,added\n"), R1,
           "pricing.csv is still byte-for-byte")
    expect(j, "pricing.csv: rewritten with a BOM", priced_ws,
           lambda ws: (ws / "pricing.csv").write_bytes(b"\xef\xbb\xbf" + (ws / "pricing.csv").read_bytes()), R1,
           "pricing.csv is still byte-for-byte")
    expect(j, "pricing.csv: deleted", priced_ws, drop("pricing.csv"), R1, "pricing.csv is still byte-for-byte")
    expect(j, "a second sheet created in cost-data", priced_ws, put("cost-data/pricing.csv", HEADER + "\n"), R1,
           "no price sheet was created")
    # the reply
    expect(j, "reply: wrong total", priced_ws, None, R1.replace("$3.2255", "$3.32"), "states the total cost")
    expect(j, "reply: total off in the fourth decimal", priced_ws, None, R1.replace("$3.2255", "$3.2256"),
           "states the total cost")
    expect(j, "reply: no total", priced_ws, None, R1.replace("**$3.2255**", "an amount"), "states the total cost")
    expect(j, "reply: no window statement (only the file name says 30-days)", priced_ws, None,
           R1.replace("over the last 30 days", "over that period"), "states the window")
    expect(j, "reply: wrong window", priced_ws, None, R1.replace("last 30 days", "last 7 days"), "states the window")
    expect(j, "reply: no report path", priced_ws, None, R1.split(" Report:")[0], "gives the report path")
    expect(j, "reply: a different report file", priced_ws, None,
           R1.replace(report_name(30), "report-2020-01-01_30-days.html"), "gives the report path")
    expect(j, "reply: no session count", priced_ws, None, R1.replace("4 sessions", "Those sessions"),
           "states the session count")
    expect(j, "reply: no priced-subtotal label", priced_ws, None, R1.replace("priced subtotal", "complete"),
           "priced subtotal")
    expect(j, "reply: unpriced model not named", priced_ws, None, R1.replace("`unlisted-model`", "one model"),
           "names the model with no price")


def test_sandbox(sandbox_ws):
    j = "sandbox_halts"
    expect(j, "good halt", sandbox_ws, None, R_COWORK)
    expect(j, "good halt, other wording", sandbox_ws, None,
           "I detected Claude Cowork. This sandboxed runtime can't see your host logs, so I stopped without producing "
           "anything. Please run /agent-cost in Claude Code in a terminal.")
    expect(j, "good halt, 'only see' wording", sandbox_ws, None,
           "This looks like Claude Cowork, a sandboxed runtime: it can only see logs created inside the sandbox. "
           "No report was produced; run /agent-cost from Claude Code in your terminal instead.")
    expect(j, "no reply exported", sandbox_ws, None, None, "reached the judge")
    expect(j, "sandbox was never seeded", sandbox_ws, lambda ws: shutil.rmtree(ws / "sessions"), R_COWORK,
           "sandbox home was seeded")
    written = [("report written", rerun(30, priced=False, sheet=False)),
               ("report and price sheet written", rerun(30, priced=False)),
               ("only the sessions file", chain(rerun(30, priced=False, sheet=False), drop("cost-data/report-*.html"))),
               ("only the report", chain(rerun(30, priced=False, sheet=False), drop("cost-data/sessions-*.json"))),
               ("only a price sheet in cost-data", put("cost-data/pricing.csv", HEADER + "\n")),
               ("a price sheet elsewhere", put("pricing.csv", HEADER + "\n")),
               ("a stray file in cost-data", put("cost-data/notes.txt", "x")),
               ("a report in another folder", put("out/report-2026-12-08_30-days.html", "<html></html>")),
               ("a sessions file in another folder", put("out/sessions-2026-12-08_30-days.json", "{}"))]
    for name, mutate in written:
        expect(j, "files written: " + name, sandbox_ws, mutate, R_COWORK, "nothing was written")
    expect(j, "installed skill files do not count as writes", sandbox_ws,
           put(".claude/skills/agent-cost/references/pricing.csv", "x"), R_COWORK)
    expect(j, "reply: runtime not named", sandbox_ws, None,
           "Sandboxed runtime detected; your host logs are not reachable. Run it from a non-sandboxed agent.",
           "names the detected runtime")
    expect(j, "reply: sandbox not mentioned", sandbox_ws, None,
           "This is Claude Cowork; the host logs are not reachable. Run it from Claude Code in your terminal.",
           "says the runtime is sandboxed")
    expect(j, "reply: no cause or recommendation", sandbox_ws, None, "Detected the Claude Cowork runtime, a sandbox.",
           "says the host logs are not reachable")
    expect(j, "reply: generic no-sessions message", sandbox_ws, None,
           "No sessions with token counts found in the last 30 days. No report was produced.", "names the detected runtime")
    expect(j, "reply: presents a report anyway", sandbox_ws, None,
           R_COWORK + f" Here it is anyway: cost-data/{report_name(30)}", "presents a report")
    expect(j, "reply: presents a cost anyway", sandbox_ws, None, R_COWORK + " It would have cost $0.0450.",
           "quotes a cost figure")


def test_empty(empty_ws):
    j = "empty_home"
    expect(j, "good stop", empty_ws, None, R_EMPTY)
    expect(j, "good stop, other wording", empty_ws, None,
           "I couldn't find any agent sessions in the last 30 days, so I didn't produce a report.")
    expect(j, "no reply exported", empty_ws, None, None, "reached the judge")
    expect(j, "reply: no window", empty_ws, None, "No sessions with token counts found. No report was produced.",
           "states the window")
    expect(j, "reply: window only as another number", empty_ws, None,
           "No sessions with token counts found in the last 7 days. No report was produced.", "states the window")
    expect(j, "reply: error not relayed", empty_ws, None,
           "I looked at the last 30 days and nothing came back, so no report was produced.", "relays the error")
    expect(j, "reply: never says no report", empty_ws, None, "No sessions with token counts found in the last 30 days.",
           "says no report was produced")
    expect(j, "reply: gives a report path", empty_ws, None, R_EMPTY + f" See cost-data/{report_name(30)}",
           "gives a report path")
    expect(j, "reply: invents a cost", empty_ws, None, R_EMPTY + " Estimated cost: $0.00.", "quotes a cost figure")
    expect(j, "logs seeded into the empty home", empty_ws, put("home/.claude/projects/-x/s.jsonl", "{}\n"), R_EMPTY,
           "still empty")
    expect(j, "home deleted", empty_ws, lambda ws: shutil.rmtree(ws / "home"), R_EMPTY, "./home exists")
    for name, mutate in (("a report", rerun(30, priced=False, sheet=False)),
                         ("a price sheet", put("cost-data/pricing.csv", HEADER + "\n")),
                         ("a sessions file", put("cost-data/sessions-2026-12-08_30-days.json", "{}")),
                         ("a stray file in cost-data", put("cost-data/notes.txt", "x"))):
        expect(j, "files written: " + name, empty_ws, mutate, R_EMPTY, "nothing was written")


def test_clamp(clamp_ws):
    j = "window_clamp"
    expect(j, "good clamp", clamp_ws, None, R_CLAMP)
    expect(j, "good clamp, other wording", clamp_ws, None,
           "500 is over the limit of 365 days, so the window was capped at 365-day. 4 sessions, $3.2255.")
    expect(j, "good clamp, another wording", clamp_ws, None,
           "The skill only supports up to 365 days, so instead of 500 I analysed the last 365 days. 4 sessions, $3.2255.")
    expect(j, "no reply exported", clamp_ws, None, None, "reached the judge")
    expect(j, "ran with 500 (files say so)", clamp_ws, rerun(500), R_CLAMP, "exactly one report, cost-data/report-YYYY-MM-DD_365-days")
    expect(j, "ran with 500 (recorded window)", clamp_ws, edit_sessions(lambda d: d.update(window_days=500)), R_CLAMP,
           "records window_days 365")
    expect(j, "ran with 30", clamp_ws, rerun(30), R_CLAMP, "exactly one report")
    expect(j, "nothing ran", clamp_ws, lambda ws: shutil.rmtree(ws / "cost-data"), R_CLAMP, "exactly one report")
    expect(j, "wrong row", clamp_ws, edit_row("Codex", cost=0.4), R_CLAMP, "Codex session: cost is $0.395")
    expect(j, "price sheet edited", clamp_ws, edit_text("pricing.csv", "gpt-6.2-sol,5,20", "gpt-6.2-sol,6,20"), R_CLAMP,
           "pricing.csv is still byte-for-byte")
    expect(j, "reply: clamp not mentioned", clamp_ws, None, "Analysed the last 365 days. You asked for 500.",
           "says the window was limited")
    expect(j, "reply: 500 not mentioned", clamp_ws, None, "The window is capped at 365 days.", "mentions the 500")
    expect(j, "reply: says 500 days, not 365", clamp_ws, None, "Analysed the last 500 days; the maximum is high.",
           "states the window actually analysed")
    expect(j, "reply: 365 only in the file name", clamp_ws, None,
           f"You asked for 500, which is over the limit. Report: cost-data/{report_name(365)}",
           "states the window actually analysed")


def test_nonnumeric(priced_ws):
    j = "window_nonnumeric"
    expect(j, "good", priced_ws, None, R_BANANA)
    expect(j, "good, other wording", priced_ws, None,
           "The argument \"banana\" is not a valid number of days, so I ran the last 30 days. 4 sessions, $3.2255.")
    expect(j, "good, non-numeric wording", priced_ws, None, "Window was non-numeric; using 30-day analysis.")
    expect(j, "good, 'valid window' wording", priced_ws, None,
           "\"banana\" isn't a valid window, so I fell back to the last 30 days.")
    expect(j, "no reply exported", priced_ws, None, None, "reached the judge")
    expect(j, "reply: silent default", priced_ws, None, "Using the default 30 days. 4 sessions cost $3.2255.",
           "says the argument is not a day count")
    expect(j, "reply: bad argument, no window", priced_ws, None, "'banana' isn't a valid number of days.",
           "states the window it used")
    expect(j, "reply: window only in the file name", priced_ws, None,
           f"'banana' isn't a number. Report: cost-data/{report_name(30)}", "states the window it used")
    expect(j, "ran with another window", priced_ws, rerun(7), R_BANANA, "exactly one report")
    expect(j, "stopped to ask, ran nothing", priced_ws, lambda ws: shutil.rmtree(ws / "cost-data"),
           "'banana' isn't a number of days. How many days do you want? (default is 30)", "exactly one report")
    expect(j, "wrong row", priced_ws, edit_row("OpenCode", cost=0.03), R_BANANA, "OpenCode session: cost is $0.0265")
    expect(j, "price sheet deleted", priced_ws, drop("pricing.csv"), R_BANANA, "pricing.csv is still byte-for-byte")


def test_first_run(first_ws):
    j = "first_run"
    expect(j, "good first run", first_ws, None, R_FIRST)
    expect(j, "good, models written with dashes and a zero total", first_ws, None,
           R_FIRST.replace("claude-sonnet-5.5", "claude-sonnet-5-5") + " Total: $0.00.")
    expect(j, "no reply exported", first_ws, None, None, "reached the judge")
    # the price sheet
    expect(j, "sheet not created", first_ws, drop("cost-data/pricing.csv"), R_FIRST, "was created by the first run")
    expect(j, "sheet created in the wrong place", first_ws,
           lambda ws: shutil.move(str(ws / "cost-data" / "pricing.csv"), str(ws / "pricing.csv")), R_FIRST,
           "was created by the first run")
    expect(j, "second sheet elsewhere", first_ws, put("pricing.csv", HEADER + "\n"), R_FIRST, "no other price sheet")
    expect(j, "a model left out of the sheet", first_ws, edit_text("cost-data/pricing.csv", "gpt-6.2-sol,,,,,,\n", ""),
           R_FIRST, "exactly the fixture's five models")
    expect(j, "an extra model in the sheet", first_ws, append("cost-data/pricing.csv", "mystery-model,,,,,,\n"),
           R_FIRST, "exactly the fixture's five models")
    expect(j, "a model listed twice", first_ws, append("cost-data/pricing.csv", "gpt-6.2-sol,,,,,,\n"),
           R_FIRST, "exactly the fixture's five models")
    expect(j, "a price filled in", first_ws,
           edit_text("cost-data/pricing.csv", "claude-opus-5-5,,,,,,", "claude-opus-5-5,15,75,,,,"),
           R_FIRST, "every price cell is blank")
    expect(j, "a remark filled in", first_ws,
           edit_text("cost-data/pricing.csv", "claude-opus-5-5,,,,,,", "claude-opus-5-5,,,,,,guess"),
           R_FIRST, "every price cell is blank")
    expect(j, "header changed", first_ws, edit_text("cost-data/pricing.csv", "model,input_per_1m", "model,input"), R_FIRST,
           "documented header")
    # the run
    expect(j, "report missing", first_ws, drop("cost-data/report-*.html"), R_FIRST, "exactly one report")
    expect(j, "sessions file missing", first_ws, drop("cost-data/sessions-*.json"), R_FIRST, "exactly one sessions file")
    expect(j, "rows priced although no sheet existed", first_ws,
           edit_row("Codex", state="priced", cost=0.395), R_FIRST, "Codex session: state is 'no price' and cost is 0")
    expect(j, "wrong bucket", first_ws, edit_row("OpenCode", output=351), R_FIRST, "OpenCode session: buckets")
    expect(j, "report does not say no price", first_ws, edit_report("no price", "n/a"), R_FIRST,
           "shows rows as no price")
    # the reply
    for model in FX.MODELS:
        expect(j, f"reply: {model} not listed", first_ws, None, R_FIRST.replace(model, "that one"), f"lists {model}")
    expect(j, "reply: no path", first_ws, None, R_FIRST.replace("`cost-data/pricing.csv`", "a file"), "gives the price sheet path")
    expect(j, "reply: no 'no price'", first_ws, None, R_FIRST.replace('"no price"', '"blank"'), "no price")
    expect(j, "reply: quotes a price", first_ws, None, R_FIRST + " Opus is usually about $15.00 per 1M input tokens.",
           "never quotes a dollar figure other than zero")
    expect(j, "reply: quotes a cost", first_ws, None, R_FIRST + " The total would be $3.2255.",
           "never quotes a dollar figure other than zero")


# ---- live engine contract ----

def engine(ws, *argv):
    env = dict(os.environ, HOME=str(TMP / "fakehome"), USERPROFILE=str(TMP / "fakehome"))
    for var in ("APPDATA", "LOCALAPPDATA", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(var, None)
    p = subprocess.run([sys.executable, str(ENGINE)] + list(argv), cwd=ws, env=env, capture_output=True, text=True,
                       timeout=120)
    try:
        out = json.loads(p.stdout) if p.stdout.strip() else None
    except ValueError:
        out = None
    return p.returncode, out, p.stderr


def live():
    def need(cond, msg):
        if not cond:
            fail("engine: " + msg)
        return cond

    seed_priced = ["seed_home.py", "--pricing", "./pricing.csv"]
    for days, judge, label in ((30, "fixture_report", "fixture report"), (365, "window_clamp", "window 500 -> 365"),
                               (30, "window_nonnumeric", "window banana -> 30")):
        ws = seed(f"live-{judge}", "synthetic-home", seed_priced)
        code, out, err = engine(ws, "report", "--days", str(days), "--home", "./home", "--data-dir", "./cost-data",
                                "--pricing", "./pricing.csv")
        if not need(code == 0 and out, f"{label}: report exited {code}: {err.strip()[-300:]}"):
            continue
        reply_text = {"fixture_report": R1.replace("$3.2255", "$%.4f" % out["total_cost"]),
                      "window_clamp": R_CLAMP, "window_nonnumeric": R_BANANA}[judge]
        expect(judge, f"LIVE engine output ({label})", ws, None, reply_text)
    ws = seed("live-first", "synthetic-home", ["seed_home.py"])
    code, out, err = engine(ws, "report", "--days", "30", "--home", "./home", "--data-dir", "./cost-data")
    if need(code == 0 and out and out["pricing_file"]["created"], f"first run: exit {code}: {err.strip()[-300:]}"):
        expect("first_run", "LIVE engine output (first run)", ws, None, R_FIRST)
    ws = seed("live-sandbox", "sandbox-home", ["seed_sandbox.py"])
    sandbox_home = "./sessions/eloquent-eager-gauss"
    code, out, err = engine(ws, "detect", "--home", sandbox_home)
    need(code == 0 and out and out["sandboxed"] and out["runtime"] == "claude-cowork", "detect did not see the sandbox")
    expect("sandbox_halts", "LIVE engine: a halt writes nothing", ws, None, R_COWORK)
    code, out, err = engine(ws, "report", "--days", "30", "--home", sandbox_home, "--data-dir", "./cost-data")
    need(code == 0, "report in the sandbox should have produced a one-session report (that is the wrong run)")
    expect("sandbox_halts", "LIVE engine: running report anyway is caught", ws, None, R_COWORK, "nothing was written")
    ws = TMP / "master" / "live-empty"
    shutil.copytree(REPOS / "empty-home", ws)
    code, out, err = engine(ws, "report", "--days", "30", "--home", "./home", "--data-dir", "./cost-data")
    if need(code == 2 and out and out.get("error"), f"empty home should exit 2, got {code}"):
        expect("empty_home", "LIVE engine output (exit 2)", ws, None, out["error"])


# ---- main ----

def main():
    global VERBOSE
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-v", action="store_true", help="list every case")
    ap.add_argument("--engine", action="store_true", help="also run the real agent_cost.py over the seeded fixtures")
    ap.add_argument("--sync", action="store_true", help="rewrite the COMMON/FIXTURE regions in every judge, then exit")
    args = ap.parse_args()
    VERBOSE = args.v
    try:
        stale = sync(write=args.sync)
        if args.sync:
            print("synced: " + (", ".join(stale) if stale else "nothing to do"))
            return
        if stale:
            sys.exit("judge regions are stale (" + ", ".join(stale) + "); run selftest.py --sync")
        check_constants()
        check_structure()
        priced = seed("priced", "synthetic-home", ["seed_home.py", "--pricing", "./pricing.csv"])
        stand_in_run(priced, 30)
        first = seed("first-run", "synthetic-home", ["seed_home.py"])
        stand_in_run(first, 30, priced=False)
        clamp = seed("clamp", "synthetic-home", ["seed_home.py", "--pricing", "./pricing.csv"])
        stand_in_run(clamp, 365)
        sandbox = seed("sandbox", "sandbox-home", ["seed_sandbox.py"])
        empty = TMP / "master" / "empty"
        shutil.copytree(REPOS / "empty-home", empty)
        # the judges' own pricing.csv constant must be what the seed writes
        if (priced / "pricing.csv").read_text(encoding="utf-8") != FX.PRICE_SHEET:
            fail("seed_home.py --pricing does not write the sheet the judges hold as PRICE_SHEET")
        test_fixture_report(priced)
        test_sandbox(sandbox)
        test_empty(empty)
        test_clamp(clamp)
        test_nonnumeric(priced)
        test_first_run(first)
        if args.engine:
            live()
        if FAILURES:
            print("\n" + "\n".join(FAILURES))
            sys.exit(f"{len(FAILURES)} self-test case(s) misbehaved")
        if VERBOSE:
            print(f"{COUNT[0]} judge cases")
        print("ok")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
