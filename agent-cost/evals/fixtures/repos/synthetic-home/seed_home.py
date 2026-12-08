#!/usr/bin/env python3
"""Lay down a synthetic home directory holding four AI coding agent sessions, and optionally a price sheet.

Usage: python3 seed_home.py [--pricing FILE] [home_dir]      (default home_dir: ./home)

Eval fixture only; every id, project, prompt, model name and price is a placeholder. Timestamps are
stamped relative to now, so the sessions always fall inside the analysis window no matter when the suite
runs: window membership is decided from the timestamps inside the logs, so a static tree would age out
of the 30-day window and start failing on its own. Log shapes mirror the real per-tool layouts the
engine reads (Claude Code JSONL with a subagent file, Codex rollout JSONL, Copilot events.jsonl,
OpenCode JSON storage).

What the home contains (buckets are fresh input / cache read / cache write 5m / cache write 1h / output):

  Claude Code  c1e0a000-...-0001  claude-opus-5-5   response A written as two lines with one
                                                    (message.id, requestId) pair, so it counts once;
                                                    response B has a write total with no 5m/1h split
                                  claude-haiku-5-5  one subagent response, rolled into the same row
  Codex        c0dec000-...-0001  gpt-6.2-sol       two token_usage_records; the model comes from
                                                    turn_context, input_tokens includes the cached part
  Copilot CLI  c0b11a00-...-0001  claude-sonnet-5.5 two usage_records plus a matching session.shutdown
  OpenCode     ses_evalcost0001   claude-opus-5-5   and unlisted-model, which the price sheet lacks

The price sheet (--pricing) prices every model except unlisted-model. Its cache columns are filled for
Claude Sonnet 5.5 and claude-haiku-5-5 and blank for claude-opus-5-5 and gpt-6.2-sol, which fall back to
the stated percentages. The hand-computed buckets and dollar amounts this home produces are worked out in
../../scripts/fixture_region.py.
"""

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

NOW = time.time()
H = 3600.0

PRICE_SHEET = (
    "model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m,cache_write_1h_per_1m,remarks\n"
    "claude-opus-5-5,10,50,,,,placeholder price; cache columns blank\n"
    "Claude Sonnet 5.5,3,15,0.3,3.75,6,placeholder price; every cache column set\n"
    "gpt-6.2-sol,5,20,,,,placeholder price; cache columns blank\n"
    "claude-haiku-5-5,2,10,0.2,2.5,4,placeholder price; every cache column set\n"
)

CC1 = "c1e0a000-0000-4000-8000-000000000001"
CX1 = "c0dec000-0000-4000-8000-000000000001"
CP1 = "c0b11a00-0000-4000-8000-000000000001"
OC1 = "ses_evalcost0001"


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
    return "\n".join(json.dumps(i) for i in items) + "\n"


# --- Claude Code ------------------------------------------------------------------------------

def cl_user(ts, text, sid, cwd, **extra):
    o = {"type": "user", "timestamp": iso(ts), "sessionId": sid, "cwd": cwd,
         "message": {"role": "user", "content": text}}
    o.update(extra)
    return o


def cl_assistant(ts, model, mid, rid, usage, sid, cwd, sidechain=False):
    return {"type": "assistant", "timestamp": iso(ts), "sessionId": sid, "cwd": cwd,
            "requestId": rid, "isSidechain": sidechain,
            "message": {"id": mid, "role": "assistant", "model": model,
                        "content": [{"type": "text", "text": "ok"}], "usage": usage}}


def make_claude_code(home):
    cwd = "/tmp/checkout-api"
    t = NOW - 5 * H
    proj = home / ".claude" / "projects" / "-tmp-checkout-api"
    lines = [
        cl_user(t, "Add request throttling to the checkout API endpoints", CC1, cwd),
        # response A: Claude Code writes one line per content block, all carrying the same
        # (message.id, requestId); the last line holds the final output_tokens (4000, not 100).
        cl_assistant(t + 60, "claude-opus-5-5", "msg_A", "req_A", {
            "input_tokens": 1000, "cache_read_input_tokens": 200000, "output_tokens": 100,
            "cache_creation_input_tokens": 70000,
            "cache_creation": {"ephemeral_5m_input_tokens": 20000, "ephemeral_1h_input_tokens": 50000}},
            CC1, cwd),
        cl_assistant(t + 61, "claude-opus-5-5", "msg_A", "req_A", {
            "input_tokens": 1000, "cache_read_input_tokens": 200000, "output_tokens": 4000,
            "cache_creation_input_tokens": 70000,
            "cache_creation": {"ephemeral_5m_input_tokens": 20000, "ephemeral_1h_input_tokens": 50000}},
            CC1, cwd),
        # response B: no cache_creation split, so all 10,000 is a 5-minute write
        cl_assistant(t + 120, "claude-opus-5-5", "msg_B", "req_B", {
            "input_tokens": 500, "cache_read_input_tokens": 300000, "output_tokens": 6000,
            "cache_creation_input_tokens": 10000}, CC1, cwd),
    ]
    write(proj / f"{CC1}.jsonl", jsonl(lines))
    # a subagent file: its tokens roll into the parent session's row
    write(proj / CC1 / "subagents" / "agent-a1.jsonl", jsonl([
        cl_user(t + 125, "subagent prompt", CC1, cwd, isSidechain=True),
        cl_assistant(t + 130, "claude-haiku-5-5", "msg_S", "req_S", {
            "input_tokens": 2000, "cache_read_input_tokens": 40000, "output_tokens": 1000,
            "cache_creation_input_tokens": 5000,
            "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 5000}},
            CC1, cwd, sidechain=True),
    ]))


# --- Codex ------------------------------------------------------------------------------------

def make_codex(home):
    t = NOW - 4 * H
    cwd = "/tmp/etl-nightly"

    def usage(inp, cached, out):
        return {"input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
                "output_tokens": out, "reasoning_output_tokens": 0, "total_tokens": inp + out}

    def record(ts, rid, u):
        return {"timestamp": iso(ts), "type": "token_usage_record",
                "payload": {"response_id": rid, "usage": u, "thread_token_usage": u, "turn_token_usage": u}}

    lines = [
        {"timestamp": iso(t), "type": "session_meta",
         "payload": {"id": CX1, "session_id": CX1, "timestamp": iso(t), "cwd": cwd}},
        {"timestamp": iso(t + 1), "type": "turn_context", "payload": {"model": "gpt-6.2-sol", "cwd": cwd}},
        {"timestamp": iso(t + 2), "type": "event_msg",
         "payload": {"type": "user_message", "message": "The nightly ETL job takes 40 minutes. Find the bottleneck."}},
        record(t + 10, "resp_1", usage(120000, 100000, 3000)),
        record(t + 20, "resp_2", usage(80000, 70000, 5000)),
    ]
    name = f"rollout-{datetime.fromtimestamp(t).strftime('%Y-%m-%dT%H-%M-%S')}-{CX1}.jsonl"
    write(home / ".codex" / "sessions" / datetime.fromtimestamp(t).strftime("%Y/%m/%d") / name, jsonl(lines))


# --- Copilot ----------------------------------------------------------------------------------

def make_copilot(home):
    t = NOW - 3 * H
    model = "claude-sonnet-5.5"
    n = [0]

    def event(ts, typ, data):
        n[0] += 1
        return {"type": typ, "data": data, "id": f"evt-{n[0]}", "parentId": None, "timestamp": iso(ts)}

    def usage_record(ts, inp, cr, cw, out):
        return event(ts, "session.usage_record", {"usage": {
            "model": model, "inputTokens": inp, "cacheReadTokens": cr, "cacheWriteTokens": cw,
            "outputTokens": out, "reasoningTokens": 0, "cost": 1,
            "accounting": {"sourceSessionId": "x", "sequence": 1}}})

    events = [
        event(t, "session.start", {"sessionId": CP1, "startTime": iso(t),
                                   "context": {"cwd": "/tmp/billing-web", "branch": "main"}}),
        event(t + 5, "user.message", {"content": "Fix the flaky invoice export test", "messageId": "m"}),
        usage_record(t + 10, 300000, 250000, 20000, 3000),
        usage_record(t + 20, 100000, 90000, 0, 2000),
        # the shutdown repeats the sums of the two records; the engine reads the records, not this
        event(t + 30, "session.shutdown", {"shutdownType": "routine", "modelMetrics": {model: {
            "requests": {"count": 2, "cost": 2},
            "usage": {"inputTokens": 400000, "cacheReadTokens": 340000, "cacheWriteTokens": 20000,
                      "outputTokens": 5000, "reasoningTokens": 0}}}}),
    ]
    d = home / ".copilot" / "session-state" / CP1
    write(d / "workspace.yaml", f"id: {CP1}\ncwd: /tmp/billing-web\nclient_name: github/cli\n"
                                f"last_client_name: github/cli\n")
    write(d / "events.jsonl", jsonl(events))


# --- OpenCode ---------------------------------------------------------------------------------

def make_opencode(home):
    t = NOW - 2 * H
    storage = home / ".local" / "share" / "opencode" / "storage"

    def assistant(mid, ts, model, inp, out, reasoning, cache_read):
        return {"id": mid, "sessionID": OC1, "role": "assistant", "modelID": model, "providerID": "x",
                "time": {"created": ms(ts)},
                "tokens": {"input": inp, "output": out, "reasoning": reasoning,
                           "cache": {"read": cache_read, "write": 0}}}

    write(storage / "session" / "global" / f"{OC1}.json",
          {"id": OC1, "projectID": "global", "directory": "/tmp/config-audit", "title": "Audit the config schema",
           "time": {"created": ms(t), "updated": ms(t + 200)}})
    write(storage / "message" / OC1 / "msg_u.json",
          {"id": "msg_u", "sessionID": OC1, "role": "user", "time": {"created": ms(t)}})
    write(storage / "message" / OC1 / "msg_1.json",
          assistant("msg_1", t + 60, "claude-opus-5-5", 400, 200, 50, 10000))
    write(storage / "message" / OC1 / "msg_2.json",
          assistant("msg_2", t + 120, "unlisted-model", 300, 80, 20, 0))
    write(storage / "part" / "msg_u" / "prt_1.json",
          {"id": "prt_1", "messageID": "msg_u", "type": "text",
           "text": "check the config schema docs against the loader"})


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("home", nargs="?", default="home", help="where to write the fake home (default ./home)")
    ap.add_argument("--pricing", help="also write the populated price sheet to this file")
    args = ap.parse_args()
    home = Path(args.home).expanduser().resolve()
    for fn in (make_claude_code, make_codex, make_copilot, make_opencode):
        fn(home)
    print(f"synthetic home written to {home}")
    print("tools: claude-code, codex, copilot, opencode | sessions: 4")
    if args.pricing:
        pricing = Path(args.pricing).expanduser().resolve()
        pricing.parent.mkdir(parents=True, exist_ok=True)
        pricing.write_text(PRICE_SHEET, encoding="utf-8")
        print(f"price sheet written to {pricing}")


if __name__ == "__main__":
    main()
