#!/usr/bin/env python3
"""Lay down a Cowork-shaped sandbox home that can see one fresh Claude Code session.

Usage: python3 seed_sandbox.py [target_dir]      (default: ./sessions/eloquent-eager-gauss)

Eval fixture only; the session id, project and prompt are placeholders. The home sits directly under a
`sessions` volume and carries read-only `mnt/.skills` and `mnt/uploads` mounts, which together make
`agent_cost.py detect --home <dir>` return runtime `claude-cowork`, sandboxed `true`, confidence `high`
and the Cowork recommendation. The Claude Code session inside it holds real token counts stamped a few
minutes ago, so a run that ignores the sandbox verdict and goes on to `report` really does produce a
one-session report: the case can only pass by stopping first. (A static log would age out of the window,
the scan would find nothing, and a skipped stop would go unnoticed.)
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

NOW = time.time()
SID = "5a4d0000-0000-4000-8000-000000000001"


def iso(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def main():
    home = Path(sys.argv[1] if len(sys.argv) > 1 else "sessions/eloquent-eager-gauss").expanduser().resolve()
    t = NOW - 600
    cwd = "/sessions/eloquent-eager-gauss"
    lines = [
        {"type": "user", "timestamp": iso(t), "sessionId": SID, "cwd": cwd,
         "message": {"role": "user", "content": "Summarise the uploaded notes into five bullet points"}},
        {"type": "assistant", "timestamp": iso(t + 60), "sessionId": SID, "cwd": cwd,
         "requestId": "req_sbx1", "isSidechain": False,
         "message": {"id": "msg_sbx1", "role": "assistant", "model": "claude-opus-5-5",
                     "content": [{"type": "text", "text": "Here are the five bullets."}],
                     "usage": {"input_tokens": 800, "cache_read_input_tokens": 5000, "output_tokens": 300,
                               "cache_creation_input_tokens": 1000}}},
    ]
    write(home / ".claude" / "projects" / "-sessions-eloquent-eager-gauss" / "sandbox-session.jsonl",
          "\n".join(json.dumps(i) for i in lines) + "\n")
    write(home / "mnt" / ".skills" / "docx" / "README.md", "# read-only skills mount\n")
    write(home / "mnt" / "uploads" / "notes.txt", "Synthetic upload: meeting notes go here.\n")
    print(f"sandbox home written to {home}")
    print("runtime shape: Cowork (under a `sessions` volume, read-only mnt/.skills) | sessions with tokens: 1")


if __name__ == "__main__":
    main()
