#!/usr/bin/env python3
"""Generate a synthetic HOME for agent-cost: every supported source, every edge the design lists.

Usage: python3 make_fixtures.py [target_dir]      (default: a fresh temp dir)
  <target>/home/           the fake home to pass as `agent_cost.py report --home`
  <target>/pricing.csv     a populated fixture price sheet (placeholder prices) to pass as `--pricing`

Everything is synthetic: placeholder ids, projects, prompts and prices. Timestamps are
stamped relative to NOW so the sessions always sit inside (or, on purpose, outside) a
30-day window. `build()` returns the fixture's NOW so tests can derive expectations.

The numbers below are the ones tests/test_agent_cost.py expects, worked out by hand; see
the table at the top of that file before changing any of them.
"""

import json
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

H = 3600.0
D = 86400.0

# Price sheet: placeholder names and round numbers. Exercises the BOM, mixed-case headers,
# an extra column, `$` / thousands commas / spaces, blank cells, a blank model row, a zero
# cache price, provider-prefixed rows with different prices, and a negative price.
PRICE_SHEET = (
    "Model,Input_Per_1M,output_per_1m,cache_read_per_1m,cache_write_per_1m,"
    "cache_write_1h_per_1m,remarks,extra_col\n"
    "claude-opus-5-5,$10,50,,,,cache columns blank (fallback rates),x\n"
    'Claude Haiku 5.5,"$2.00", 10 ,0.2,2.5,4,every cache column set,x\n'
    "Claude Sonnet 5.5,3,15,0,3.75,,zero cache read price,x\n"
    "gpt-6.2-sol,5,20,,,,fallback,x\n"
    "gpt-6.2-sol-mini,1,4,,,,fallback,x\n"
    "azure/gpt-6-sol,7,28,,,,provider row,x\n"
    "openai/gpt-6-sol,8,32,,,,provider row (different price),x\n"
    "neg-model,-5,10,,,,negative input price,x\n"
    '"big-model","$1,000","2,000",,,,thousands commas,x\n'
    ",,,,,,blank model: skipped,x\n"
)

# Session ids (placeholders).
CC1 = "c1000000-0000-4000-8000-000000000001"   # main Claude session
CC2 = "c1000000-0000-4000-8000-000000000002"   # fork of CC1 (shares two responses)
CC3 = "c1000000-0000-4000-8000-000000000003"   # straddles the window edge
CC4 = "c1000000-0000-4000-8000-000000000004"   # entirely older than the window
COWORK = "local_c0c00000-0000-4000-8000-000000000009"
CX1 = "019ffff1-0000-7000-8000-000000000001"   # newer Codex, token_usage_record
CX1_CHILD = "019ffff1-0000-7000-8000-000000000101"
CX2 = "019ffff1-0000-7000-8000-000000000002"   # older Codex, token_count only
CX3 = "019ffff1-0000-7000-8000-000000000003"   # token_count-only parent
CX3_KID = "019ffff1-0000-7000-8000-000000000103"
CX4 = "019ffff1-0000-7000-8000-000000000004"   # child whose parent is not scanned
CX_MISSING_PARENT = "019ffff1-0000-7000-8000-00000000dead"
CP1 = "07d4d599-0000-4000-8000-00000000f001"   # VS Code client, real-log shape and numbers
CP2 = "07d4d599-0000-4000-8000-00000000f002"   # github/cli, usage_records, stray shutdown
CP3 = "07d4d599-0000-4000-8000-00000000f003"   # old build: two shutdowns, github/acp
CP4 = "07d4d599-0000-4000-8000-00000000f004"   # old build, session.start before the cutoff
OC_ROOT = "ses_fixtureroot0001"
OC_CHILD = "ses_fixturechild001"
OC_LEGACY = "ses_fixturelegacy01"

MARKUP_TITLE = '<img src=x onerror=alert(1)><script>alert("xss")</script>'


def iso(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def ms(t):
    return int(t * 1000)


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, (dict, list)):
        path.write_text(json.dumps(content), encoding="utf-8")
    else:
        path.write_text(content, encoding="utf-8")


def jsonl(items):
    return "\n".join(i if isinstance(i, str) else json.dumps(i) for i in items) + "\n"


def age(path, t):
    os.utime(path, (t, t))


# --- Claude Code / Cowork ---------------------------------------------------------

def cl_usage(inp, cr, out, cw5=None, cw1=None, cc_total=None):
    """Claude usage block. With cw5/cw1 given, `cache_creation` splits the writes; with
    only cc_total, the split is absent (all of it is a 5-minute write)."""
    if cw5 is not None or cw1 is not None:
        cw5, cw1 = cw5 or 0, cw1 or 0
        return {"input_tokens": inp, "cache_read_input_tokens": cr, "output_tokens": out,
                "cache_creation_input_tokens": cw5 + cw1,
                "cache_creation": {"ephemeral_5m_input_tokens": cw5, "ephemeral_1h_input_tokens": cw1}}
    return {"input_tokens": inp, "cache_read_input_tokens": cr, "output_tokens": out,
            "cache_creation_input_tokens": cc_total or 0}


def cl_assistant(ts, model, mid, rid, usage, sid, sidechain=False, cwd="/tmp/proj-alpha"):
    return {"type": "assistant", "timestamp": iso(ts), "sessionId": sid, "cwd": cwd,
            "requestId": rid, "isSidechain": sidechain,
            "message": {"id": mid, "role": "assistant", "model": model,
                        "content": [{"type": "text", "text": "ok"}], "usage": usage}}


def cl_user(ts, text, sid, cwd="/tmp/proj-alpha", **extra):
    o = {"type": "user", "timestamp": iso(ts), "sessionId": sid, "cwd": cwd,
         "message": {"role": "user", "content": text}}
    o.update(extra)
    return o


# The two responses the fork copies, with their original ids, timestamps and usage.
def _resp_a(t0, sid, last=True):
    return cl_assistant(t0 + 60 + (1 if last else 0), "claude-opus-5-5", "msg_A", "req_A",
                        cl_usage(5, 1000, 150 if last else 10, cw5=100, cw1=200), sid)


def _resp_b(t0, sid):
    return cl_assistant(t0 + 120, "claude-opus-5-5", "msg_B", "req_B",
                        cl_usage(7, 2000, 250, cc_total=400), sid)


def make_claude_code(home, now):
    proj = home / ".claude" / "projects" / "-tmp-proj-alpha"
    t0 = now - 5 * H
    # CC1: duplicate content-block lines, 5m + 1h writes, a write total with no split,
    # a <synthetic> line, an inline sidechain line, a malformed line, titles of both kinds.
    cc1 = [
        {"type": "queue-operation", "operation": "enqueue", "sessionId": CC1},  # no timestamp
        cl_user(t0, "Add input validation to the signup form", CC1),
        {"type": "ai-title", "sessionId": CC1, "aiTitle": "AI chosen title"},
        _resp_a(t0, CC1, last=False),   # first content-block line of response A
        _resp_a(t0, CC1, last=True),    # last line of response A: the final output_tokens
        {"type": "custom-title", "sessionId": CC1, "customTitle": "Signup form work"},
        _resp_b(t0, CC1),
        cl_assistant(t0 + 125, "<synthetic>", "msg_SYN", "req_SYN", cl_usage(999, 999, 999), CC1),
        cl_assistant(t0 + 130, "claude-haiku-5-5", "msg_I", "req_I", cl_usage(1, 0, 9), CC1,
                     sidechain=True),
        "{this line is not json",
        cl_user(t0 + 140, "meta line, must be ignored", CC1, isMeta=True),
    ]
    write(proj / f"{CC1}.jsonl", jsonl(cc1))
    # CC1 subagent: rolls into CC1
    sub = [
        cl_user(t0 + 135, "subagent prompt", CC1, isSidechain=True),
        cl_assistant(t0 + 140, "claude-haiku-5-5", "msg_S", "req_S",
                     cl_usage(3, 500, 40, cw5=0, cw1=50), CC1, sidechain=True),
    ]
    write(proj / CC1 / "subagents" / "agent-a1.jsonl", jsonl(sub))

    # CC2: a fork. Its own first event is an hour after CC1's; it carries copies of A and B
    # (same ids, original timestamps) plus one new response F.
    t2 = t0 + H
    cc2 = [
        cl_user(t2, "Fork: refactor the validators into one module", CC2),
        _resp_a(t0, CC2),
        _resp_b(t0, CC2),
        cl_assistant(t2 + 60, "claude-opus-5-5", "msg_F", "req_F",
                     cl_usage(2, 100, 20, cw5=0, cw1=0), CC2),
    ]
    write(proj / f"{CC2}.jsonl", jsonl(cc2))

    # CC3: first event 31 days ago (outside a 30-day window), one old call, one recent call.
    t3 = now - 31 * D
    cc3 = [
        cl_user(t3, "A long-lived session that started before the window", CC3),
        cl_assistant(t3 + 60, "claude-opus-5-5", "msg_X1", "req_X1",
                     cl_usage(1000, 0, 1000, cc_total=0), CC3),
        cl_assistant(now - 2 * H, "claude-opus-5-5", "msg_X2", "req_X2",
                     cl_usage(11, 22, 44, cc_total=33), CC3),
    ]
    write(proj / f"{CC3}.jsonl", jsonl(cc3))

    # CC4: wholly old; file mtime aged too, so the mtime prefilter drops it as well.
    t4 = now - 50 * D
    cc4 = [cl_user(t4, "Ancient session", CC4),
           cl_assistant(t4 + 60, "claude-opus-5-5", "msg_O1", "req_O1", cl_usage(500, 500, 500), CC4)]
    write(proj / f"{CC4}.jsonl", jsonl(cc4))
    age(proj / f"{CC4}.jsonl", t4 + 60)


def make_claude_cowork(home, now):
    t0 = now - 4 * H
    ws = (home / "Library" / "Application Support" / "Claude" / "local-agent-mode-sessions"
          / "fixture-account" / "fixture-workspace")
    write(ws / f"{COWORK}.json",
          {"sessionId": COWORK, "cliSessionId": "cli-fixture-0009", "cwd": "/tmp/cowork-sandbox/outputs",
           "createdAt": ms(t0), "lastActivityAt": ms(t0 + 600), "model": "claude-opus-5-5[1m]",
           "title": "Draft release notes"})
    enc = ws / COWORK / ".claude" / "projects" / "-tmp-cowork-sandbox-outputs"
    cwd = "/tmp/cowork-sandbox/outputs"
    write(enc / "cli-1.jsonl", jsonl([
        cl_user(t0 + 2, "Draft release notes for v2.3 from the merged PRs", COWORK, cwd=cwd),
        cl_assistant(t0 + 60, "claude-opus-5-5", "msg_W1", "req_W1",
                     cl_usage(4, 40, 30, cc_total=20), COWORK, cwd=cwd)]))
    write(enc / "cli-2.jsonl", jsonl([
        cl_assistant(t0 + 300, "claude-opus-5-5", "msg_W2", "req_W2",
                     cl_usage(6, 60, 70, cc_total=0), COWORK, cwd=cwd)]))


# --- Codex --------------------------------------------------------------------------

def cx_meta(ts, tid, cwd, parent=None):
    p = {"id": tid, "session_id": parent or tid, "timestamp": iso(ts), "cwd": cwd}
    if parent:
        p["parent_thread_id"] = parent
        p["source"] = {"subagent": {"other": "guardian"}}
    return {"timestamp": iso(ts), "type": "session_meta", "payload": p}


def cx_ctx(ts, model):
    return {"timestamp": iso(ts), "type": "turn_context", "payload": {"model": model, "cwd": "/tmp/x"}}


def cx_usage(inp, cached, cw, out):
    return {"input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": cw,
            "output_tokens": out, "reasoning_output_tokens": 0, "total_tokens": inp + out}


def cx_record(ts, rid, usage, model=None):
    p = {"response_id": rid, "usage": usage, "thread_token_usage": usage, "turn_token_usage": usage}
    if model:
        p["model"] = model
    return {"timestamp": iso(ts), "type": "token_usage_record", "payload": p}


def cx_counter(ts, total):
    return {"timestamp": iso(ts), "type": "event_msg",
            "payload": {"type": "token_count",
                        "info": {"total_token_usage": total, "last_token_usage": total}}}


def cx_rollout(home, ts, tid, lines, archived=False):
    name = f"rollout-{datetime.fromtimestamp(ts).strftime('%Y-%m-%dT%H-%M-%S')}-{tid}.jsonl"
    d = home / ".codex" / ("archived_sessions" if archived else "sessions")
    if not archived:
        d = d / datetime.fromtimestamp(ts).strftime("%Y/%m/%d")
    write(d / name, jsonl(lines))
    return d / name


def make_codex(home, now):
    t = now - 6 * H
    cwd = "/tmp/proj-gamma"
    # CX1: token_usage_record mode. r1/r2 carry no model (turn_context supplies it), r3 does.
    # r2 appears twice (same response_id) and has a nonzero cache write.
    cx1 = [
        cx_meta(t, CX1, cwd),
        cx_ctx(t + 1, "gpt-6.2-sol"),
        {"timestamp": iso(t + 2), "type": "event_msg",
         "payload": {"type": "user_message", "message": "Wire up the exporter"}},
        cx_record(t + 10, "resp_1", cx_usage(1000, 600, 0, 50)),
        cx_record(t + 20, "resp_2", cx_usage(2000, 1500, 100, 80)),
        cx_record(t + 21, "resp_2", cx_usage(2000, 1500, 100, 80)),
        cx_record(t + 30, "resp_3", cx_usage(500, 0, 0, 20), model="gpt-6.2-sol-mini"),
        cx_counter(t + 31, cx_usage(3500, 2100, 100, 150)),  # ignored: records are authoritative
    ]
    cx_rollout(home, t, CX1, cx1)
    cx_rollout(home, t, CX1, cx1, archived=True)   # same thread in archived_sessions/
    # its child thread rolls into CX1
    child = [cx_meta(t + 40, CX1_CHILD, cwd, parent=CX1), cx_ctx(t + 41, "gpt-6.2-sol"),
             cx_record(t + 50, "resp_4", cx_usage(300, 100, 0, 10))]
    cx_rollout(home, t + 40, CX1_CHILD, child)
    write(home / ".codex" / "session_index.jsonl", jsonl([
        {"id": CX1, "thread_name": "Old thread name", "updated_at": iso(t)},
        {"id": CX1, "thread_name": "Indexed thread name", "updated_at": iso(t + 60)},
        "not json"]))

    # CX2: token_count only; a repeated counter, then a reset (counter decreases).
    t2 = now - 7 * H
    cx2 = [
        cx_meta(t2, CX2, cwd),
        cx_ctx(t2 + 1, "gpt-6.2-sol"),
        {"timestamp": iso(t2 + 2), "type": "event_msg",
         "payload": {"type": "user_message", "message": "Older Codex prompt"}},
        cx_counter(t2 + 10, cx_usage(1000, 200, 0, 100)),
        cx_counter(t2 + 11, cx_usage(1000, 200, 0, 100)),   # repeat: delta 0
        cx_counter(t2 + 20, cx_usage(3000, 1000, 0, 300)),
        cx_counter(t2 + 30, cx_usage(500, 100, 0, 50)),      # reset: becomes the baseline
        cx_counter(t2 + 40, cx_usage(900, 100, 0, 90)),
        {"timestamp": iso(t2 + 41), "type": "event_msg",
         "payload": {"type": "token_count", "info": None}},  # rate-limit only: no counter
    ]
    cx_rollout(home, t2, CX2, cx2)
    cx_rollout(home, t2, CX2, cx2, archived=True)

    # CX3: token_count-only parent with a child thread whose first counter is nonzero.
    t3 = now - 8 * H
    cx_rollout(home, t3, CX3, [
        cx_meta(t3, CX3, cwd), cx_ctx(t3 + 1, "gpt-6.2-sol"),
        {"timestamp": iso(t3 + 2), "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": "<environment_context>x</environment_context>"},
                                 {"type": "input_text", "text": "Parent prompt from a response_item"}]}},
        cx_counter(t3 + 10, cx_usage(100, 0, 0, 10))])
    cx_rollout(home, t3 + 20, CX3_KID, [
        cx_meta(t3 + 20, CX3_KID, cwd, parent=CX3), cx_ctx(t3 + 21, "gpt-6.2-sol"),
        cx_counter(t3 + 30, cx_usage(5000, 4000, 0, 100)),   # inherited baseline, not billed
        cx_counter(t3 + 40, cx_usage(5600, 4000, 0, 150))])

    # CX4: a child whose parent is not among the scanned sessions: its own row.
    t4 = now - 9 * H
    cx_rollout(home, t4, CX4, [
        cx_meta(t4, CX4, cwd, parent=CX_MISSING_PARENT), cx_ctx(t4 + 1, "gpt-6.2-sol"),
        cx_record(t4 + 10, "resp_9", cx_usage(100, 0, 0, 5))])


# --- Copilot ------------------------------------------------------------------------

def cp_event(ts, typ, data, n=[0]):
    n[0] += 1
    return {"type": typ, "data": data, "id": f"evt-{n[0]}", "parentId": None, "timestamp": iso(ts)}


def cp_start(ts, sid, cwd):
    return cp_event(ts, "session.start", {"sessionId": sid, "startTime": iso(ts),
                                          "context": {"cwd": cwd, "branch": "main"}})


def cp_usage_record(ts, model, inp, cr, cw, out):
    return cp_event(ts, "session.usage_record", {"usage": {
        "model": model, "inputTokens": inp, "cacheReadTokens": cr, "cacheWriteTokens": cw,
        "outputTokens": out, "reasoningTokens": 0, "cost": 1,
        "accounting": {"sourceSessionId": "x", "sequence": 1}}})


def cp_shutdown(ts, metrics):
    return cp_event(ts, "session.shutdown", {"shutdownType": "routine", "modelMetrics": {
        m: {"requests": {"count": 1, "cost": 1},
            "usage": {"inputTokens": v[0], "cacheReadTokens": v[1], "cacheWriteTokens": v[2],
                      "outputTokens": v[3], "reasoningTokens": 0}}
        for m, v in metrics.items()}})


def cp_user(ts, text):
    return cp_event(ts, "user.message", {"content": text, "messageId": "m"})


def cp_session(home, sid, client, events):
    d = home / ".copilot" / "session-state" / sid
    write(d / "workspace.yaml", f"id: {sid}\ncwd: /tmp/ws\nname: |\n  multi-line\n  block\n"
                                f"client_name: {client}\nlast_client_name: {client}\n")
    write(d / "events.jsonl", jsonl(events))


def make_copilot(home, now):
    # CP1: the 07d4d599-shaped session: fresh 48 / cache read 1,542,301 / cache write 89,286
    # / output 20,245 over four usage_records, plus a matching shutdown (to be ignored).
    t = now - 3 * H
    sonnet = "claude-sonnet-5.5"
    cp_session(home, CP1, "vscode-agent-host", [
        cp_start(t, CP1, "/tmp/proj-copilot-vs"),
        cp_user(t + 5, "Summarise the notes folder"),
        cp_usage_record(t + 10, sonnet, 45233, 0, 45229, 5000),
        cp_usage_record(t + 20, sonnet, 500012, 480000, 20000, 6000),
        cp_usage_record(t + 30, sonnet, 570020, 560000, 10000, 4000),
        cp_usage_record(t + 40, sonnet, 516370, 502301, 14057, 5245),
        cp_shutdown(t + 60, {sonnet: (1631635, 1542301, 89286, 20245)}),
    ])
    # CP2: github/cli, two usage_records; the shutdown disagrees on purpose (usage_records win).
    t2 = now - 2 * H
    cp_session(home, CP2, "github/cli", [
        cp_start(t2, CP2, "/tmp/proj-copilot-cli"),
        cp_user(t2 + 1, "<system-reminder>injected, not a prompt</system-reminder>"),
        cp_user(t2 + 2, "Fix the flaky pipeline"),
        cp_usage_record(t2 + 10, "gpt-6.2-sol", 1000, 200, 100, 50),
        cp_usage_record(t2 + 20, "gpt-6.2-sol", 400, 400, 0, 25),
        cp_shutdown(t2 + 30, {"gpt-6.2-sol": (777777, 0, 0, 777)}),
    ])
    # CP3: older build, no usage_record. Two shutdowns (resumed): only the LAST counts.
    t3 = now - 10 * H
    cp_session(home, CP3, "github/acp", [
        cp_start(t3, CP3, "/tmp/proj-copilot-acp"),
        cp_user(t3 + 1, "Review the build script"),
        cp_shutdown(t3 + 600, {sonnet: (1000, 400, 100, 100)}),
        cp_event(t3 + 700, "session.resume", {}),
        cp_shutdown(t3 + 3000, {sonnet: (3000, 1500, 300, 250), "gpt-6-sol": (500, 0, 0, 40)}),
    ])
    # CP4: older build; session.start 31 days ago, shutdown now: cumulative, cannot be split.
    t4 = now - 31 * D
    cp_session(home, CP4, "github/cli", [
        cp_start(t4, CP4, "/tmp/proj-copilot-old"),
        cp_user(t4 + 1, "An old cumulative-only session"),
        cp_shutdown(now - 1 * H, {sonnet: (9000, 0, 0, 900)}),
    ])
    # session-store.db supplies summaries for CP1 and (empty) CP3
    db = home / ".copilot" / "session-store.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, repository TEXT, host_type TEXT,"
                " branch TEXT, summary TEXT, created_at TEXT, updated_at TEXT)")
    con.execute("INSERT INTO sessions (id, summary) VALUES (?, ?)", (CP1, "Stored summary for the VS Code session"))
    con.execute("INSERT INTO sessions (id, summary) VALUES (?, ?)", (CP3, ""))
    con.commit()
    con.close()


# --- OpenCode -----------------------------------------------------------------------

def oc_assistant(ts, model, inp, out, reasoning, cr, cw):
    return {"role": "assistant", "modelID": model, "providerID": "x", "time": {"created": ms(ts)},
            "tokens": {"input": inp, "output": out, "reasoning": reasoning,
                       "cache": {"read": cr, "write": cw}}}


def make_opencode(home, now):
    base = home / ".local" / "share" / "opencode"
    base.mkdir(parents=True, exist_ok=True)
    t = now - 12 * H
    con = sqlite3.connect(base / "opencode.db")
    con.execute("CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,"
                " directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER)")
    con.execute("CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,"
                " time_updated INTEGER, data TEXT)")
    con.execute("CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,"
                " time_created INTEGER, time_updated INTEGER, data TEXT)")
    con.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?)",
                (OC_ROOT, "p", None, "/tmp/proj-delta", MARKUP_TITLE, ms(t), ms(t + 900)))
    con.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?)",
                (OC_CHILD, "p", OC_ROOT, "/tmp/proj-delta", "child", ms(t + 200), ms(t + 300)))
    msgs = [
        ("m_u", OC_ROOT, t, {"role": "user", "time": {"created": ms(t)}}),
        ("m_1", OC_ROOT, t + 60, oc_assistant(t + 60, "claude-opus-5-5", 100, 40, 10, 1000, 200)),
        ("m_2", OC_ROOT, t + 120, oc_assistant(t + 120, "claude-opus-5-5", 50, 30, 0, 500, 0)),
        ("m_3", OC_CHILD, t + 250, oc_assistant(t + 250, "mystery-model", 20, 5, 2, 0, 0)),
        ("m_old", OC_ROOT, now - 45 * D, oc_assistant(now - 45 * D, "claude-opus-5-5", 9999, 9999, 0, 0, 0)),
    ]
    for mid, sid, ts, data in msgs:
        con.execute("INSERT INTO message VALUES (?,?,?,?,?)", (mid, sid, ms(ts), ms(ts), json.dumps(data)))
    con.commit()
    con.close()

    # older JSON file storage: a session with an empty title (summary = first user text)
    st = base / "storage"
    tl = now - 14 * H
    write(st / "session" / "global" / f"{OC_LEGACY}.json",
          {"id": OC_LEGACY, "directory": "/tmp/proj-epsilon", "title": "",
           "time": {"created": ms(tl), "updated": ms(tl + 100)}})
    write(st / "message" / OC_LEGACY / "msg_l1.json",
          {"id": "msg_l1", "sessionID": OC_LEGACY, "role": "user", "time": {"created": ms(tl)}})
    write(st / "message" / OC_LEGACY / "msg_l2.json",
          dict(oc_assistant(tl + 60, "azure/gpt-6-sol-20261208", 70, 30, 0, 0, 0),
               id="msg_l2", sessionID=OC_LEGACY))
    write(st / "part" / "msg_l1" / "prt_1.json",
          {"id": "prt_1", "messageID": "msg_l1", "type": "text", "text": "Legacy first prompt text"})


# --- sandbox (detect) --------------------------------------------------------------

def make_sandbox(home, now):
    """A Claude Cowork-style sandbox HOME (bindfs `mnt/.skills` under a `sessions` volume),
    for exercising `detect --home` on the sandboxed path."""
    sandbox = home / "sandbox-home" / "sessions" / "eloquent-eager-gauss"
    write(sandbox / "mnt" / ".skills" / "docx" / "SKILL.md", "# read-only mount\n")
    return sandbox


# --- entry points -----------------------------------------------------------------

def build(target, now=None):
    """Write <target>/home and <target>/pricing.csv. Returns the NOW used."""
    target = Path(target)
    now = time.time() if now is None else now
    home = target / "home"
    for fn in (make_claude_code, make_claude_cowork, make_codex, make_copilot, make_opencode):
        fn(home, now)
    (target / "pricing.csv").write_text(PRICE_SHEET, encoding="utf-8-sig")
    return now


def main():
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="agent-cost-fixture-"))
    target.mkdir(parents=True, exist_ok=True)
    build(target)
    print(f"fixture home:  {target / 'home'}")
    print(f"price sheet:   {target / 'pricing.csv'}")
    print(f"try: agent_cost.py report --days 30 --home {target / 'home'} "
          f"--pricing {target / 'pricing.csv'} --data-dir {target / 'out'}")


if __name__ == "__main__":
    main()
