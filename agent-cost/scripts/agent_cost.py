#!/usr/bin/env python3
"""agent-cost: what would my local AI-agent sessions have cost at the API prices in my own CSV?

Subcommands:
  detect  [--home DIR]
      Print the runtime as JSON (host vs sandbox, which sources are reachable). Writes nothing.
  report  --days N [--home DIR] [--data-dir DIR] [--pricing FILE]
      Scan local session logs (Claude Code, Claude Cowork, Codex, Copilot, OpenCode), read the
      exact token counts they record, price them from the CSV, write an HTML report plus a
      per-session JSON file, and print a JSON summary on stdout.

Exit codes: 0 ok, 2 no sessions with token counts (the JSON carries `error`), 1 bad usage.

Every source is normalised to five token buckets per model call: fresh input, cache read,
cache write 5m, cache write 1h, output. Python 3 standard library only; nothing leaves the
machine; session logs are only ever read.
"""

import argparse
import csv
import glob
import html
import io
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

# --- constants ----------------------------------------------------------------------

BUCKETS = ("fresh_input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
INPUT_BUCKETS = BUCKETS[:4]

# Cache rates used when the price sheet leaves a cache column blank: one set for every model.
FALLBACK_PCT = {"cache_read": 0.10, "cache_write_5m": 1.25, "cache_write_1h": 2.00}
FALLBACK_LABEL = {"cache_read": "cache read", "cache_write_5m": "cache write 5m",
                  "cache_write_1h": "cache write 1h"}

PRICE_COLUMNS = ["model", "input_per_1m", "output_per_1m", "cache_read_per_1m",
                 "cache_write_per_1m", "cache_write_1h_per_1m", "remarks"]
PRICE_FIELDS = {"input_per_1m": "in", "output_per_1m": "out", "cache_read_per_1m": "cr",
                "cache_write_per_1m": "cw", "cache_write_1h_per_1m": "cw1h"}

SUMMARY_MAX = 120
SOURCE_KEYS = ("claude-code", "claude-cowork", "codex", "copilot", "opencode")

# Cowork installs its orchestrator as a global Node module at a fixed path (sandbox signal).
COWORK_SANDBOX_MODULE = Path(
    "/usr/local/lib/node_modules_global/lib/node_modules/@anthropic-ai/sandbox-runtime")


# --- small helpers ----------------------------------------------------------------------

_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?\s*(Z|[+-]\d{2}:?\d{2})?$")


def epoch_from_iso(s):
    """ISO-8601 string -> epoch seconds, or None."""
    if not s or not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    m = _ISO_RE.match(s.strip())
    if not m:
        return None
    y, mo, d, hh, mi, ss, frac, tz = m.groups()
    try:
        dt = datetime(int(y), int(mo), int(d), int(hh), int(mi), int(ss),
                      int((frac or "0")[:6].ljust(6, "0")), tzinfo=timezone.utc)
    except ValueError:
        return None
    ts = dt.timestamp()
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        digits = tz[1:].replace(":", "")
        ts -= sign * (int(digits[:2]) * 3600 + int(digits[2:4]) * 60)
    return ts


def epoch_from_ms(v):
    """Millisecond int/str -> epoch seconds, or None."""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n > 1e12:  # milliseconds
        n /= 1000.0
    return n if n > 1e9 else None


def to_int(v):
    """A non-negative integer token count from a JSON value, else 0."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0
    if v != v or v in (float("inf"), float("-inf")) or v <= 0:
        return 0
    return int(v)


def skill_version():
    """metadata.version from SKILL.md frontmatter, or 'unknown' when it isn't there."""
    skill_md = Path(__file__).resolve().parent.parent / "SKILL.md"
    try:
        text = skill_md.read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    m = re.search(r"^\s*version:\s*(\S+)", text, re.MULTILINE)
    return m.group(1).strip().strip("\"'") if m else "unknown"


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def parse_json_line(line):
    try:
        o = json.loads(line)
    except ValueError:
        return None
    return o if isinstance(o, dict) else None


def iter_lines(path):
    """Text lines of a JSONL file. `.zst` rollouts are decompressed with Python 3.14's
    `compression.zstd` or the `zstd` binary; otherwise a RuntimeError says what is missing.
    OSError / RuntimeError propagate: the caller records them as a visible source error."""
    path = str(path)
    if not path.endswith(".zst"):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                yield line
        return
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:
        zstd = None
    if zstd is not None:
        try:
            with zstd.open(path, "rt", encoding="utf-8", errors="replace") as f:
                for line in f:
                    yield line
        except Exception as e:  # corrupt stream etc.
            raise RuntimeError("cannot decompress zstd file: %s" % e)
        return
    exe = shutil.which("zstd")
    if not exe:
        raise RuntimeError("zstd-compressed file skipped: needs Python 3.14+ or the `zstd` binary on PATH")
    try:
        p = subprocess.run([exe, "-dc", "--", path], capture_output=True)
    except OSError as e:
        raise RuntimeError("cannot run zstd: %s" % e)
    if p.returncode != 0:
        msg = p.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError("zstd failed: %s" % (msg[-1] if msg else "exit %d" % p.returncode))
    for line in p.stdout.decode("utf-8", "replace").splitlines():
        yield line


def open_sqlite_ro(db_path):
    """Open a SQLite store for reading without writing anything under the source directory.

    A plain read-only open of a WAL-mode database still touches its `-shm` index, so it is
    avoided. With no pending WAL frames (no `-wal`, or an empty one) the file is opened
    `immutable=1`: nothing is created, locked or modified. Otherwise the db and its `-wal`
    are copied to a private temp dir and the copy is read. Returns
    (connection, tmpdir_to_clean_or_None, None) or (None, None, error_text)."""
    db_path = str(db_path)
    try:
        wal_size = os.path.getsize(db_path + "-wal")
    except OSError:
        wal_size = 0
    err = None
    if wal_size == 0:
        try:
            uri = Path(db_path).absolute().as_uri() + "?mode=ro&immutable=1"
            con = sqlite3.connect(uri, uri=True)
            con.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            return con, None, None
        except (sqlite3.Error, ValueError) as e:
            err = str(e)
    tmpdir = tempfile.mkdtemp(prefix="agent-cost-db-")
    dst = os.path.join(tmpdir, os.path.basename(db_path))
    try:
        shutil.copy2(db_path, dst)
        if os.path.exists(db_path + "-wal"):
            shutil.copy2(db_path + "-wal", dst + "-wal")
        con = sqlite3.connect(dst)   # a private copy: WAL recovery may write here, never at the source
        con.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
        return con, tmpdir, None
    except (sqlite3.Error, OSError) as e:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None, None, "cannot open database (%s)" % (err or e)


def one_line(text, limit=SUMMARY_MAX):
    text = " ".join(str(text or "").split())
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "\u2026"
    return text


def basename_of(path):
    path = str(path or "").rstrip("/\\")
    return re.split(r"[\\/]", path)[-1] if path else ""


def local_iso(epoch):
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def utc_iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- atomic, private writes ---------------------------------------------------------------

def atomic_write(path, text):
    """Write `text` to `path` through a fresh O_EXCL temp file (mode 0600) in the same
    directory, then os.replace it onto the destination: an existing file's permissions are
    never reused and a half-written file is never visible. chmod is best-effort on Windows."""
    path = Path(path)
    data = text.encode("utf-8") if isinstance(text, str) else text
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    tmp = None
    for _ in range(20):
        cand = path.with_name(".%s.%d.%s.tmp" % (path.name, os.getpid(), os.urandom(4).hex()))
        try:
            fd = os.open(str(cand), flags, 0o600)
        except FileExistsError:
            continue
        tmp = cand
        break
    if tmp is None:
        raise OSError("could not create a temp file next to %s" % path)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        try:
            os.chmod(str(tmp), 0o600)
        except OSError:
            pass  # best effort (Windows)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise


# --- runtime detection (trimmed port of agent-insights' detect_runtime) ----------------------

def _pid1_comm():
    try:
        return Path("/proc/1/comm").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def app_data_bases(home):
    """Per-OS application-data bases (macOS / Linux / Windows). %APPDATA% can be relocated, so
    the env var is honoured too, but only when scanning the real home (keeps --home runs clean)."""
    bases = [home / "Library" / "Application Support", home / ".config", home / "AppData" / "Roaming"]
    appdata = os.environ.get("APPDATA")
    if appdata and home == Path.home():
        bases.append(Path(appdata))
    out = []
    for b in bases:
        if b not in out:
            out.append(b)
    return out


def cowork_candidates(home):
    """Every Claude desktop Cowork session root worth checking, existing or not."""
    roots = [base / "Claude" / "local-agent-mode-sessions" for base in app_data_bases(home)]
    pkg = (Path("Packages") / "Claude_pzs8sxrjxfjjc" / "LocalCache" / "Roaming"
           / "Claude" / "local-agent-mode-sessions")
    roots.append(home / "AppData" / "Local" / pkg)
    if home == Path.home():
        localappdata = os.environ.get("LOCALAPPDATA")
        if localappdata:
            roots.append(Path(localappdata) / pkg)
    out = []
    for r in roots:
        if r not in out:
            out.append(r)
    return out


def opencode_candidates(home):
    """OpenCode data roots: ~/.local/share/opencode on every OS, plus Windows variants."""
    bases = [home / ".local" / "share" / "opencode", home / "AppData" / "Local" / "opencode",
             home / "AppData" / "Roaming" / "opencode"]
    if home == Path.home():
        for env in ("LOCALAPPDATA", "APPDATA"):
            v = os.environ.get(env)
            if v:
                bases.append(Path(v) / "opencode")
    out = []
    for b in bases:
        if b not in out:
            out.append(b)
    return out


def source_paths(home):
    """{source key: [every path that source is looked for at]}"""
    oc = []
    for b in opencode_candidates(home):
        oc += [b / "opencode.db", b / "storage"]
    return {
        "claude-code": [home / ".claude" / "projects"],
        "claude-cowork": cowork_candidates(home),
        "codex": [home / ".codex" / "sessions", home / ".codex" / "archived_sessions"],
        "copilot": [home / ".copilot" / "session-state", home / ".copilot" / "session-store.db"],
        "opencode": oc,
    }


def _reachable_sources(home):
    found = []
    for key, paths in source_paths(home).items():
        for p in paths:
            try:
                if p.exists():
                    found.append(key)
                    break
            except OSError:
                pass
    return sorted(found)


def detect_runtime(home):
    """Best-effort detection of the runtime: label, whether it is sandboxed (host filesystem
    not mounted), the signals that fired, reachable sources and a user-facing recommendation.
    Never raises; detection failures degrade to 'host'."""
    home = Path(home)
    cowork, generic = [], []
    home_under_sessions = home.parent.name == "sessions"
    if home_under_sessions:
        cowork.append("home '%s' sits directly under a per-session 'sessions' volume" % home)
    bindfs = next((sub for sub in (".skills", "uploads", "outputs")
                   if (home / "mnt" / sub).is_dir() or (home / sub).is_dir()), None)
    if bindfs:
        cowork.append("bindfs mount '%s' present in home (read-only skills/uploads layout)" % bindfs)
    try:
        module = COWORK_SANDBOX_MODULE.exists()
    except OSError:
        module = False
    if module:
        cowork.append("@anthropic-ai/sandbox-runtime installed globally")
    if _pid1_comm() == "bwrap":
        generic.append("PID 1 is bwrap (Bubblewrap container)")
    if "3128" in os.environ.get("HTTP_PROXY", "") or "socks5h" in os.environ.get("ALL_PROXY", "").lower():
        generic.append("network egress forced through a localhost sandbox proxy")

    strong_cowork = module or (home_under_sessions and bool(bindfs))
    if cowork:
        runtime, confidence = "claude-cowork", ("high" if strong_cowork else "medium")
    elif generic:
        runtime, confidence = "generic-sandbox", ("high" if len(generic) >= 2 else "medium")
    else:
        runtime, confidence = "host", "high"

    sandboxed = runtime != "host"
    if runtime == "claude-cowork":
        recommendation = (
            "This skill is running inside Claude Cowork's sandboxed Linux runtime, which does not "
            "mount your host machine's agent log directories. From here it can only see logs "
            "created inside the sandbox, so a cost report would be empty or cover just this one "
            "session. Run /agent-cost from a non-sandboxed agent that has direct access to your "
            "host files, e.g. Claude Code in your terminal.")
    elif runtime == "generic-sandbox":
        recommendation = (
            "This skill appears to be running inside a sandboxed runtime with restricted host "
            "filesystem access, so your host machine's agent logs may not be reachable. If the "
            "report comes back empty, re-run /agent-cost from a non-sandboxed agent with direct "
            "access to your home directory.")
    else:
        recommendation = ""
    return {
        "runtime": runtime,
        "sandboxed": sandboxed,
        "restricted_host_fs": sandboxed,
        "confidence": confidence,
        "signals": cowork + generic,
        "reachable_sources": _reachable_sources(home),
        "environment": {"platform": sys.platform, "system": platform.system(),
                        "release": platform.release(), "machine": platform.machine(),
                        "home": str(home),
                        "user": os.environ.get("USER") or os.environ.get("USERNAME") or ""},
        "recommendation": recommendation,
    }


# --- scan context ------------------------------------------------------------------------

class Scan:
    """What the adapters share: the home, the window start, per-source info and errors."""

    def __init__(self, home, since):
        self.home = Path(home)
        self.since = since
        self.paths = source_paths(self.home)
        self.info = {k: {"sessions": 0, "path": None, "paths_checked": [str(p) for p in self.paths[k]],
                         "errors": []} for k in SOURCE_KEYS}
        self._err_index = {}
        for k in SOURCE_KEYS:
            for p in self.paths[k]:
                try:
                    if p.exists():
                        self.info[k]["path"] = str(p)
                        break
                except OSError:
                    pass

    def error(self, key, path, err, affects="totals"):
        """Record a store that could not be read. Identical messages collapse into one entry
        (first path, `count` of files) so 700 unreadable files do not become 700 lines."""
        err = str(err)
        idx = (key, err, affects)
        entry = self._err_index.get(idx)
        if entry is None:
            entry = {"path": str(path), "error": err, "affects": affects}
            self._err_index[idx] = entry
            self.info[key]["errors"].append(entry)
        else:
            entry["count"] = entry.get("count", 1) + 1


def new_session(source, tool, sid, start, project, summary, calls, cumulative=False, notes=None):
    """calls: [(epoch, model, fresh, cache_read, cache_write_5m, cache_write_1h, output)]"""
    return {"source": source, "tool": tool, "sid": sid, "start": start, "project": project or "",
            "summary": one_line(summary), "calls": calls, "cumulative": cumulative,
            "notes": list(notes or [])}


def recent(paths, since):
    out = []
    for p in paths:
        try:
            if os.path.getmtime(p) >= since:
                out.append(p)
        except OSError:
            pass
    return out


def safe_glob(pattern, recursive=False):
    return glob.glob(pattern, recursive=recursive)


# --- Claude Code and Cowork --------------------------------------------------------------

def claude_prompt_text(o):
    """First real user prompt: skip meta, compact summaries, tool results, text starting with <."""
    if o.get("isMeta") or o.get("isCompactSummary") or o.get("isSidechain") or o.get("toolUseResult"):
        return None
    msg = o.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(b.get("text", "") for b in content
                        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    else:
        return None
    text = text.strip()
    return text if text and not text.startswith("<") else None


def claude_buckets(usage):
    """(fresh, cache_read, cache_write_5m, cache_write_1h, output) from a Claude usage block.
    When `cache_creation` splits the writes, honour it; otherwise (or for any unsplit
    remainder) the writes are 5-minute writes."""
    total_cc = to_int(usage.get("cache_creation_input_tokens"))
    cc = usage.get("cache_creation")
    if isinstance(cc, dict):
        w5 = to_int(cc.get("ephemeral_5m_input_tokens"))
        w1 = to_int(cc.get("ephemeral_1h_input_tokens"))
        if w5 + w1 < total_cc:
            w5 += total_cc - (w5 + w1)
    else:
        w5, w1 = total_cc, 0
    return (to_int(usage.get("input_tokens")), to_int(usage.get("cache_read_input_tokens")),
            w5, w1, to_int(usage.get("output_tokens")))


def parse_claude_file(path, g, scan, source_key):
    """Accumulate one Claude-format transcript into group `g`. Only lines that can matter are
    JSON-parsed (everything until the first timestamp, assistant usage, titles, and user lines
    until a prompt is found), which keeps 700-session scans quick."""
    found_ts = False
    last_ts = None
    lineno = 0
    try:
        for line in iter_lines(path):
            lineno += 1
            if not line.strip():
                continue
            need = (not found_ts
                    or ('"usage"' in line and '"assistant"' in line)
                    or '"custom-title"' in line or '"ai-title"' in line
                    or (g["prompt"] is None and '"user"' in line))
            if not need:
                continue
            o = parse_json_line(line)
            if o is None:
                continue
            ts = epoch_from_iso(o.get("timestamp"))
            if ts is not None:
                last_ts = ts
                if not found_ts:
                    found_ts = True
                    if g["start"] is None or ts < g["start"]:
                        g["start"] = ts
            if not g["cwd"] and isinstance(o.get("cwd"), str) and o["cwd"]:
                g["cwd"] = o["cwd"]
            t = o.get("type")
            if t == "assistant":
                msg = o.get("message")
                usage = msg.get("usage") if isinstance(msg, dict) else None
                model = msg.get("model") if isinstance(msg, dict) else None
                if not isinstance(usage, dict) or not model or model == "<synthetic>":
                    continue
                call_ts = ts if ts is not None else last_ts
                if call_ts is None:
                    continue
                mid = msg.get("id")
                key = (mid, o.get("requestId")) if mid else ("line", str(path), lineno)
                g["responses"][key] = (call_ts, str(model)) + claude_buckets(usage)  # last line wins
            elif t == "custom-title":
                if isinstance(o.get("customTitle"), str) and o["customTitle"].strip():
                    g["custom"] = o["customTitle"]
            elif t == "ai-title":
                if isinstance(o.get("aiTitle"), str) and o["aiTitle"].strip():
                    g["ai"] = o["aiTitle"]
            elif t == "user" and g["prompt"] is None:
                g["prompt"] = claude_prompt_text(o)
    except (OSError, RuntimeError) as e:
        scan.error(source_key, path, e)


def _new_claude_group(source, tool, sid):
    return {"source": source, "tool": tool, "sid": sid, "files": [], "start": None, "cwd": "",
            "custom": None, "ai": None, "prompt": None, "responses": {}, "meta_title": None,
            "created": None}


def scan_claude(scan):
    """Claude Code + Cowork. Subagent transcripts roll into their parent session; responses are
    deduplicated on (message.id, requestId) across every file, and a copied response is
    credited to the session with the earliest first event among the files actually scanned."""
    groups = []
    since = scan.since

    # Claude Code: <root>/<enc>/<sid>.jsonl and <root>/<enc>/<sid>/subagents/**/agent-*.jsonl
    root = scan.home / ".claude" / "projects"
    if root.is_dir():
        by_sid = {}
        base = glob.escape(str(root))
        for p in safe_glob(base + "/*/*.jsonl"):
            sid = Path(p).stem
            by_sid.setdefault(sid, _new_claude_group("claude-code", "Claude Code", sid))["files"].append(p)
        for p in safe_glob(base + "/*/*/subagents/**/*.jsonl", recursive=True):
            try:
                sid = Path(p).relative_to(root).parts[1]
            except (ValueError, IndexError):
                continue
            by_sid.setdefault(sid, _new_claude_group("claude-code", "Claude Code", sid))["files"].append(p)
        for g in by_sid.values():
            if recent(g["files"], since):
                g["files"].sort(key=lambda f: (f.count(os.sep), f))   # main transcript first
                groups.append(g)

    # Cowork: <root>/<account>/<workspace>/local_<sid>.json + local_<sid>/.claude/projects/**.jsonl
    for croot in cowork_candidates(scan.home):
        if not croot.is_dir():
            continue
        for mpath in safe_glob(glob.escape(str(croot)) + "/*/*/local_*.json"):
            files = safe_glob(glob.escape(mpath[:-len(".json")]) + "/.claude/projects/**/*.jsonl", recursive=True)
            if not recent([mpath] + files, since):
                continue
            meta = load_json(mpath)
            if not isinstance(meta, dict):
                scan.error("claude-cowork", mpath, "cannot read session metadata")
                continue
            sid = str(meta.get("sessionId") or Path(mpath).stem)
            g = _new_claude_group("claude-cowork", "Cowork", sid)
            g["files"] = sorted(files)
            g["meta_title"] = meta.get("title") if isinstance(meta.get("title"), str) else None
            g["created"] = epoch_from_ms(meta.get("createdAt"))
            groups.append(g)

    for g in groups:
        for path in g["files"]:
            parse_claude_file(path, g, scan, g["source"])

    # Dedupe responses across all files: the earliest-starting scanned session owns a copy.
    inf = float("inf")
    owner = {}
    for g in sorted(groups, key=lambda x: (x["start"] if x["start"] is not None else inf, x["sid"])):
        for key in g["responses"]:
            owner.setdefault(key, g)

    sessions = []
    for g in groups:
        calls = [c for key, c in g["responses"].items() if owner[key] is g]
        start = g["start"] if g["start"] is not None else g["created"]
        if g["source"] == "claude-cowork":
            summary = g["meta_title"] or g["prompt"] or ""
            project = g["meta_title"] or basename_of(g["cwd"])
        else:
            summary = g["custom"] or g["ai"] or g["prompt"] or ""
            project = basename_of(g["cwd"])
        sessions.append(new_session(g["source"], g["tool"], g["sid"], start, project, summary, calls))
    return sessions


# --- Codex --------------------------------------------------------------------------------

_CODEX_SKIP_PROMPT = ("<", "# AGENTS.md", "AGENTS.md instructions")


def _codex_prompt(text):
    text = (text or "").strip()
    if not text or text.startswith(_CODEX_SKIP_PROMPT):
        return None
    return text


def _codex_content_text(content):
    if not isinstance(content, list):
        return None
    for b in content:
        if isinstance(b, dict) and isinstance(b.get("text"), str):
            t = _codex_prompt(b["text"])
            if t:
                return t
    return None


def _codex_fields(usage):
    return (to_int(usage.get("input_tokens")), to_int(usage.get("cached_input_tokens")),
            to_int(usage.get("cache_write_input_tokens")), to_int(usage.get("output_tokens")))


def _codex_buckets(inp, cached, cw, out):
    # `input_tokens` includes cached and cache-write tokens; the split is clamped at zero.
    return (max(0, inp - cached - cw), cached, cw, 0, out)


def parse_rollout(path, scan):
    """One Codex rollout -> dict, or None when unreadable (recorded as a source error)."""
    r = {"path": str(path), "sid": None, "parent": None, "cwd": "", "start": None, "prompt": None,
         "records": [], "counters": []}
    model = None
    try:
        for line in iter_lines(path):
            if not line.strip():
                continue
            o = parse_json_line(line)
            if o is None:
                continue
            t = o.get("type")
            p = o.get("payload") if isinstance(o.get("payload"), dict) else {}
            ts = epoch_from_iso(o.get("timestamp"))
            if ts is not None and (r["start"] is None or ts < r["start"]):
                r["start"] = ts
            if t == "session_meta":
                r["sid"] = r["sid"] or p.get("id") or p.get("session_id")
                r["parent"] = r["parent"] or p.get("parent_thread_id")
                r["cwd"] = r["cwd"] or (p.get("cwd") if isinstance(p.get("cwd"), str) else "")
                mts = epoch_from_iso(p.get("timestamp"))
                if mts is not None and (r["start"] is None or mts < r["start"]):
                    r["start"] = mts
            elif t == "turn_context":
                if p.get("model"):
                    model = str(p["model"])
            elif t == "token_usage_record":
                usage = p.get("usage")
                if isinstance(usage, dict) and ts is not None:
                    r["records"].append((ts, str(p.get("model") or model or "unknown"),
                                         _codex_fields(usage), p.get("response_id")))
            elif t == "event_msg":
                pt = p.get("type")
                if pt == "token_count":
                    info = p.get("info")
                    tot = info.get("total_token_usage") if isinstance(info, dict) else None
                    if isinstance(tot, dict) and ts is not None:
                        r["counters"].append((ts, model or "unknown", _codex_fields(tot)))
                elif r["prompt"] is None:
                    if pt == "user_message":
                        r["prompt"] = _codex_prompt(p.get("message"))
                    elif pt == "item_completed" and isinstance(p.get("item"), dict) \
                            and p["item"].get("type") == "UserMessage":
                        r["prompt"] = _codex_content_text(p["item"].get("content"))
            elif t == "response_item" and r["prompt"] is None:
                if p.get("type") == "message" and p.get("role") == "user":
                    r["prompt"] = _codex_content_text(p.get("content"))
    except (OSError, RuntimeError) as e:
        scan.error("codex", path, e)
        return None
    if not r["sid"]:
        m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F-]{27,})\.jsonl", os.path.basename(str(path)))
        r["sid"] = m.group(1) if m else Path(str(path)).name
    return r


def _codex_thread_calls(r, root, seen_responses, notes):
    """Billable calls for one rollout (A2): token_usage_record sums are authoritative; otherwise
    deltas of the cumulative counters, with the child-baseline and reset rules."""
    calls = []
    label = ("Codex session %s" % root if r["sid"] == root
             else "Codex session %s (thread %s)" % (root, r["sid"]))
    if r["records"]:
        for ts, model, fields, rid in r["records"]:
            if rid:
                if rid in seen_responses:
                    continue
                seen_responses.add(rid)
            calls.append((ts, model) + _codex_buckets(*fields))
        return calls
    prev = None
    for ts, model, cur in r["counters"]:
        if prev is None:
            if r["parent"]:
                notes.append("%s: first counter of a child thread (parent %s) treated as an inherited "
                             "baseline; some billable work may sit inside it" % (label, r["parent"]))
                prev = cur
                continue
            prev = (0, 0, 0, 0)
        if any(c < p for c, p in zip(cur, prev)):
            notes.append("%s: a cumulative counter went down (reset); the new value became the baseline, "
                         "so some billable work may sit inside it" % label)
            prev = cur
            continue
        delta = tuple(c - p for c, p in zip(cur, prev))
        prev = cur
        if any(delta):
            calls.append((ts, model) + _codex_buckets(*delta))
    return calls


def scan_codex(scan):
    home = scan.home / ".codex"
    files = []
    for d in (home / "sessions", home / "archived_sessions"):
        if d.is_dir():
            base = glob.escape(str(d))
            files += safe_glob(base + "/**/rollout-*.jsonl", recursive=True)
            files += safe_glob(base + "/**/rollout-*.jsonl.zst", recursive=True)
    files = recent(sorted(set(files)), scan.since)
    rollouts = {}
    for path in files:
        r = parse_rollout(path, scan)
        if r is None:
            continue
        prev = rollouts.get(r["sid"])
        # one thread, several files (sessions/ vs archived_sessions/, plain vs .zst): keep one
        rank = (not path.endswith(".zst"), os.path.getsize(path))
        if prev is None or rank > prev["_rank"]:
            r["_rank"] = rank
            rollouts[r["sid"]] = r

    index = {}
    for o in (parse_json_line(line) for line in _safe_lines(home / "session_index.jsonl")):
        if o and o.get("id") and isinstance(o.get("thread_name"), str) and o["thread_name"].strip():
            index[o["id"]] = o["thread_name"]  # last entry wins

    def root_of(sid):
        seen = set()
        while True:
            parent = rollouts[sid]["parent"]
            if not parent or parent not in rollouts or sid in seen:
                return sid
            seen.add(sid)
            sid = parent

    members = {}
    for sid in rollouts:
        members.setdefault(root_of(sid), []).append(sid)

    sessions = []
    for root, sids in members.items():
        rr = rollouts[root]
        seen_responses, notes, calls = set(), [], []
        starts = [rollouts[s]["start"] for s in sids if rollouts[s]["start"] is not None]
        for s in sorted(sids, key=lambda x: (x != root, rollouts[x]["start"] or 0)):
            calls += _codex_thread_calls(rollouts[s], root, seen_responses, notes)
        sessions.append(new_session("codex", "Codex", root, min(starts) if starts else None,
                                    basename_of(rr["cwd"]), index.get(root) or rr["prompt"] or "", calls,
                                    notes=notes))
    return sessions


def _safe_lines(path):
    try:
        for line in iter_lines(path):
            if line.strip():
                yield line
    except (OSError, RuntimeError):
        return


# --- Copilot -----------------------------------------------------------------------------

def _yaml_value(text, key):
    m = re.search(r"^%s:[ \t]*(.*?)[ \t]*$" % re.escape(key), text, re.M)
    if not m:
        return ""
    v = m.group(1).strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


def copilot_label(client):
    if client == "vscode-agent-host":
        return "Copilot VS Code"
    if client == "github/cli":
        return "Copilot CLI"
    return "Copilot (%s)" % client if client else "Copilot"


def _copilot_buckets(inp, cr, cw, out):
    # `inputTokens` includes cache reads and writes
    return (max(0, inp - cr - cw), cr, cw, 0, out)


def _copilot_summaries(scan):
    db = scan.home / ".copilot" / "session-store.db"
    out = {}
    if not db.is_file():
        return out
    con, tmpdir, err = open_sqlite_ro(db)
    if con is None:
        scan.error("copilot", db, err, affects="summaries")
        return out
    try:
        for sid, summary in con.execute("SELECT id, summary FROM sessions"):
            if isinstance(summary, str) and summary.strip():
                out[sid] = summary
    except sqlite3.Error as e:
        scan.error("copilot", db, "cannot read sessions table (%s)" % e, affects="summaries")
    finally:
        con.close()
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return out


def scan_copilot(scan):
    root = scan.home / ".copilot" / "session-state"
    if not root.is_dir():
        return []
    event_files = recent(safe_glob(glob.escape(str(root)) + "/*/events.jsonl"), scan.since)
    if not event_files:
        return []
    summaries = _copilot_summaries(scan)
    sessions = []
    for path in sorted(event_files):
        sid = Path(path).parent.name
        first_ts = start_evt = None
        cwd = prompt = None
        usage_calls, shutdown = [], None
        try:
            for line in iter_lines(path):
                if not line.strip():
                    continue
                need = (first_ts is None or "session.usage_record" in line or "session.shutdown" in line
                        or "session.start" in line or (prompt is None and "user.message" in line))
                if not need:
                    continue
                o = parse_json_line(line)
                if o is None:
                    continue
                t = o.get("type")
                d = o.get("data") if isinstance(o.get("data"), dict) else {}
                ts = epoch_from_iso(o.get("timestamp"))
                if first_ts is None and ts is not None:
                    first_ts = ts
                if t == "session.start":
                    if start_evt is None:
                        start_evt = ts
                    ctx = d.get("context")
                    if cwd is None and isinstance(ctx, dict) and isinstance(ctx.get("cwd"), str):
                        cwd = ctx["cwd"]
                elif t == "session.usage_record":
                    u = d.get("usage")
                    if isinstance(u, dict) and u.get("model") and ts is not None:
                        usage_calls.append((ts, str(u["model"])) + _copilot_buckets(
                            to_int(u.get("inputTokens")), to_int(u.get("cacheReadTokens")),
                            to_int(u.get("cacheWriteTokens")), to_int(u.get("outputTokens"))))
                elif t == "session.shutdown":
                    mm = d.get("modelMetrics")
                    if isinstance(mm, dict):
                        shutdown = (ts, mm)        # the LAST one wins: totals are cumulative
                elif t == "user.message" and prompt is None:
                    c = d.get("content")
                    if isinstance(c, str) and c.strip() and not c.strip().startswith("<"):
                        prompt = c.strip()
        except (OSError, RuntimeError) as e:
            scan.error("copilot", path, e)
            continue

        client = ""
        try:
            client = _yaml_value(Path(path).with_name("workspace.yaml").read_text(
                encoding="utf-8", errors="replace"), "client_name")
        except OSError:
            pass
        start = start_evt if start_evt is not None else first_ts
        summary = summaries.get(sid) or prompt or ""
        label = copilot_label(client)
        project = basename_of(cwd)
        if usage_calls:
            sessions.append(new_session("copilot", label, sid, start, project, summary, usage_calls))
        elif shutdown is not None:
            sts, mm = shutdown
            calls = []
            for model, v in mm.items():
                u = v.get("usage") if isinstance(v, dict) else None
                if isinstance(u, dict):
                    calls.append((sts if sts is not None else start, str(model)) + _copilot_buckets(
                        to_int(u.get("inputTokens")), to_int(u.get("cacheReadTokens")),
                        to_int(u.get("cacheWriteTokens")), to_int(u.get("outputTokens"))))
            sessions.append(new_session("copilot", label, sid, start, project, summary, calls,
                                        cumulative=True))
    return sessions


# --- OpenCode ------------------------------------------------------------------------------

def _oc_buckets(tokens):
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    return (to_int(tokens.get("input")), to_int(cache.get("read")), to_int(cache.get("write")), 0,
            to_int(tokens.get("output")) + to_int(tokens.get("reasoning")))


def _oc_call(msg, fallback_ts):
    if not isinstance(msg, dict) or msg.get("role") != "assistant" or not isinstance(msg.get("tokens"), dict):
        return None
    model = msg.get("modelID")
    if not model:
        return None
    t = msg.get("time") if isinstance(msg.get("time"), dict) else {}
    ts = epoch_from_ms(t.get("created")) or fallback_ts
    if ts is None:
        return None
    return (ts, str(model)) + _oc_buckets(msg["tokens"])


def _oc_root(sid, parents):
    seen = set()
    while parents.get(sid) and parents[sid] in parents and sid not in seen:
        seen.add(sid)
        sid = parents[sid]
    return sid


def _scan_opencode_db(scan, db, seen):
    con, tmpdir, err = open_sqlite_ro(db)
    if con is None:
        scan.error("opencode", db, err)
        return []
    sessions = []
    try:
        meta = {}
        for sid, parent, directory, title, created in con.execute(
                "SELECT id, parent_id, directory, title, time_created FROM session"):
            meta[sid] = {"parent": parent or None, "dir": directory, "title": title,
                         "start": epoch_from_ms(created)}
        parents = {sid: m["parent"] for sid, m in meta.items()}
        calls = {}
        since_ms = int(scan.since * 1000)
        for sid, data, created in con.execute(
                "SELECT session_id, data, time_created FROM message WHERE time_created >= ?", (since_ms,)):
            if sid not in meta:
                continue
            try:
                msg = json.loads(data)
            except (ValueError, TypeError):
                continue
            c = _oc_call(msg, epoch_from_ms(created))
            if c:
                calls.setdefault(_oc_root(sid, parents), []).append(c)
        for root, cl in calls.items():
            if root in seen:
                continue
            m = meta[root]
            summary = m["title"] if isinstance(m["title"], str) and m["title"].strip() else ""
            if not summary:
                for mdata, pdata in con.execute(
                        "SELECT m.data, p.data FROM part p JOIN message m ON m.id = p.message_id "
                        "WHERE p.session_id = ? ORDER BY p.time_created LIMIT 60", (root,)):
                    try:
                        md, pd = json.loads(mdata), json.loads(pdata)
                    except (ValueError, TypeError):
                        continue
                    if md.get("role") == "user" and pd.get("type") == "text" and isinstance(pd.get("text"), str) \
                            and pd["text"].strip():
                        summary = pd["text"]
                        break
            seen.add(root)
            sessions.append(new_session("opencode", "OpenCode", root, m["start"], basename_of(m["dir"]),
                                        summary, cl))
    except sqlite3.Error as e:
        scan.error("opencode", db, "cannot read database (%s)" % e)
        sessions = []
    finally:
        con.close()
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return sessions


def _scan_opencode_storage(scan, storage, seen):
    base = glob.escape(str(storage))
    sess_files = safe_glob(base + "/session/**/ses_*.json", recursive=True)
    meta = {}
    for spath in sess_files:
        s = load_json(spath)
        if isinstance(s, dict) and s.get("id"):
            t = s.get("time") if isinstance(s.get("time"), dict) else {}
            meta[s["id"]] = {"parent": s.get("parentID") or None, "dir": s.get("directory"),
                             "title": s.get("title"), "start": epoch_from_ms(t.get("created")),
                             "path": spath}
    parents = {sid: m["parent"] for sid, m in meta.items()}
    calls, mfiles = {}, {}
    for sid in meta:
        files = safe_glob(glob.escape(str(storage / "message" / sid)) + "/*.json")
        if not files or not (recent(files, scan.since) or recent([meta[sid]["path"]], scan.since)):
            continue
        for mpath in sorted(files):
            msg = load_json(mpath)
            c = _oc_call(msg, None)
            if c and c[0] >= scan.since:
                calls.setdefault(_oc_root(sid, parents), []).append(c)
            if isinstance(msg, dict):
                mfiles.setdefault(sid, []).append((mpath, msg))
    sessions = []
    for root, cl in calls.items():
        if root in seen:
            continue
        m = meta[root]
        summary = m["title"] if isinstance(m["title"], str) and m["title"].strip() else ""
        if not summary:
            for mpath, msg in sorted(mfiles.get(root, [])):
                if msg.get("role") != "user":
                    continue
                for ppath in sorted(safe_glob(glob.escape(str(storage / "part" / str(msg.get("id")))) + "/*.json")):
                    part = load_json(ppath)
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str) \
                            and part["text"].strip():
                        summary = part["text"]
                        break
                if summary:
                    break
        seen.add(root)
        sessions.append(new_session("opencode", "OpenCode", root, m["start"], basename_of(m["dir"]),
                                    summary, cl))
    return sessions


def scan_opencode(scan):
    sessions, seen = [], set()
    for base in opencode_candidates(scan.home):
        db = base / "opencode.db"
        if db.is_file():
            sessions += _scan_opencode_db(scan, db, seen)
        storage = base / "storage"
        if storage.is_dir():
            try:
                sessions += _scan_opencode_storage(scan, storage, seen)
            except Exception as e:  # one unreadable store never takes the others down
                scan.error("opencode", storage, "cannot read JSON storage (%s)" % e)
    return sessions


# --- window, rows ------------------------------------------------------------------------

ADAPTERS = (("claude", scan_claude), ("codex", scan_codex), ("copilot", scan_copilot),
            ("opencode", scan_opencode))

_ADAPTER_SOURCES = {"claude": ("claude-code", "claude-cowork"), "codex": ("codex",),
                    "copilot": ("copilot",), "opencode": ("opencode",)}


def collect_sessions(scan):
    sessions = []
    for name, fn in ADAPTERS:
        try:
            sessions += fn(scan)
        except Exception as e:  # an adapter crash is a visible per-source error, never a stop
            for key in _ADAPTER_SOURCES[name]:
                scan.error(key, scan.info[key]["path"] or scan.paths[key][0], "adapter failed: %s" % e)
            print("warning: %s adapter failed: %s" % (name, e), file=sys.stderr)
    return sessions


def window_rows(sessions, since):
    """Apply the window on call timestamps. Returns (rows, coverage, notes)."""
    rows, notes = [], []
    cov = {"sessions": 0, "tokens": 0}
    for s in sessions:
        if s["cumulative"]:
            tokens = sum(sum(c[2:]) for c in s["calls"])
            if s["start"] is None or s["start"] < since:
                if tokens > 0:
                    cov["sessions"] += 1
                    cov["tokens"] += tokens
                continue
            calls = s["calls"]
        else:
            calls = [c for c in s["calls"] if c[0] is not None and c[0] >= since]
        by_model = {}
        times = []
        for c in calls:
            if not any(c[2:]):
                continue
            b = by_model.setdefault(c[1], [0, 0, 0, 0, 0])
            for i in range(5):
                b[i] += c[2 + i]
            times.append(c[0])
        if not by_model:
            continue
        if s["source"] == "codex" and any(c[4] for c in calls):
            s["notes"].append("Codex session %s: nonzero cache_write_input_tokens; whether input_tokens "
                              "includes cache writes is unverified, so the fresh-input split "
                              "(input - cached - cache_write) is an assumption" % s["sid"])
        notes += s["notes"]
        rows.append({"source": s["source"], "tool": s["tool"], "session_id": s["sid"],
                     "start": s["start"] if s["start"] is not None else min(times),
                     "project": s["project"], "summary": s["summary"], "by_model": by_model})
    rows.sort(key=lambda r: (r["start"], r["session_id"]), reverse=True)
    return rows, cov, notes


# --- price sheet ---------------------------------------------------------------------------

def norm_key(name):
    """lowercase, drop [bracketed] suffixes, non-alphanumeric runs -> '-', trim '-'."""
    s = re.sub(r"\[[^\]]*\]", "", str(name).strip().lower())
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def strip_prefix(name):
    return str(name).rsplit("/", 1)[-1]


def strip_date(key):
    return re.sub(r"-\d{8}$", "", key)


_NUM_RE = re.compile(r"^(?:\d+(?:\.\d*)?|\.\d+)$")


def parse_price_cell(raw):
    """-> (value or None, problem or None). Blank = unset. `$`, commas and spaces are tolerated;
    negative, NaN, infinite or non-numeric cells are unparsable."""
    s = re.sub(r"\s+", "", raw or "")
    if not s:
        return None, None
    s = s.replace("$", "").replace(",", "")
    if not _NUM_RE.match(s):
        return None, "unparsable"
    v = float(s)
    return (v, None) if math.isfinite(v) else (None, "unparsable")


def is_priced(prices):
    return prices.get("in") is not None and prices.get("out") is not None


def parse_price_sheet(text):
    """CSV text -> (rows, warnings). Header names match case-insensitively; extra columns are
    ignored; rows with a blank model are skipped."""
    warnings = []
    if text.startswith("\ufeff"):
        text = text[1:]
    reader = csv.reader(io.StringIO(text))
    header = None
    rows = []
    for raw in reader:
        if header is None:
            if not any(c.strip() for c in raw):
                continue
            header = [c.strip().lower() for c in raw]
            if "model" not in header:
                warnings.append("price sheet has no 'model' column in its header; no prices loaded")
                return [], warnings
            idx = {name: header.index(name) for name in PRICE_COLUMNS if name in header}
            continue
        if not any(c.strip() for c in raw):
            continue

        def cell(name):
            i = idx.get(name)
            return raw[i] if i is not None and i < len(raw) else ""

        model = cell("model").strip()
        if not model:
            continue
        prices = {}
        for col, key in PRICE_FIELDS.items():
            v, problem = parse_price_cell(cell(col))
            if problem:
                warnings.append("price sheet line %d: %r %s value %r is not a valid non-negative number; "
                                "treated as not set" % (reader.line_num, model, col, cell(col).strip()))
            prices[key] = v
        rows.append({"model": model, "prices": prices, "remarks": cell("remarks").strip(),
                     "line": reader.line_num})
    if header is None:
        warnings.append("price sheet is empty")
    return rows, warnings


def load_price_file(path):
    """-> (rows, warnings). Unreadable files are warnings, never exceptions."""
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        return [], ["cannot read price file %s: %s" % (path, e)]
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], ["price file %s is not valid UTF-8; no prices loaded" % path]
    rows, warns = parse_price_sheet(text)
    return rows, ["%s: %s" % (Path(path).name, w) if not w.startswith("price file") else w for w in warns]


def _price_tuple(prices):
    return tuple(prices.get(k) for k in ("in", "out", "cr", "cw", "cw1h"))


class PriceBook:
    """Rows keyed four ways for the match order (A4): full normalised name; the same with a
    trailing -YYYYMMDD removed; provider prefix stripped; prefix and date stripped. Rows
    without both input and output prices never match anything."""

    def __init__(self, rows):
        self.warnings = []
        self.by_k1 = {}
        for row in rows:
            if not is_priced(row["prices"]):
                continue
            k1 = norm_key(row["model"])
            old = self.by_k1.get(k1)
            if old is not None and _price_tuple(old["prices"]) != _price_tuple(row["prices"]):
                self.warnings.append("price sheet has two rows for %r with different prices (%r and %r); "
                                     "the last one wins" % (k1, old["model"], row["model"]))
            self.by_k1[k1] = row
        self.k2, self.k3, self.k4 = {}, {}, {}
        for k1, row in self.by_k1.items():
            k3 = norm_key(strip_prefix(row["model"]))
            self.k2.setdefault(strip_date(k1), []).append(row)
            self.k3.setdefault(k3, []).append(row)
            self.k4.setdefault(strip_date(k3), []).append(row)

    def lookup(self, model):
        """-> (prices dict or None, warning or None). None + warning = ambiguous."""
        m1 = norm_key(model)
        m3 = norm_key(strip_prefix(model))
        row = self.by_k1.get(m1)
        if row is not None:
            return row["prices"], None
        for index, key in ((self.k2, strip_date(m1)), (self.k3, m3), (self.k4, strip_date(m3))):
            cands = index.get(key)
            if not cands:
                continue
            if len({_price_tuple(c["prices"]) for c in cands}) == 1:
                return cands[-1]["prices"], None
            names = ", ".join(sorted(c["model"] for c in cands))
            return None, ("model %r is ambiguous: it matches several price rows with different prices "
                          "(%s); treated as unpriced" % (str(model), names))
        return None, None


def cost_for(buckets, price):
    """-> (cost, set of cache buckets that used a fallback rate on nonzero tokens)."""
    fresh, cr, w5, w1, out = buckets
    rin, rout = price["in"], price["out"]
    fallback = set()

    def rate(name, tokens, explicit):
        if explicit is not None:
            return explicit
        if tokens:
            fallback.add(name)
        return rin * FALLBACK_PCT[name]

    r_cr = rate("cache_read", cr, price.get("cr"))
    r_w5 = rate("cache_write_5m", w5, price.get("cw"))
    r_w1 = rate("cache_write_1h", w1, price.get("cw1h"))
    cost = (fresh * rin + cr * r_cr + w5 * r_w5 + w1 * r_w1 + out * rout) / 1000000.0
    return cost, fallback


def first_run_models(models):
    """Sorted distinct models for a new price sheet; spellings that normalise alike get one row."""
    out, seen = [], set()
    for m in sorted(set(models)):
        k = norm_key(m)
        if k not in seen:
            seen.add(k)
            out.append(m)
    return out


def ensure_private_dir(path):
    """Create `path` and any missing parents; every directory this call creates is 0700, whatever
    the umask (a umask only removes bits, so they are put back). Existing directories are left
    exactly as they are."""
    missing = []
    p = Path(path)
    while not p.is_dir():
        missing.append(p)
        if p.parent == p:
            break
        p = p.parent
    for d in reversed(missing):
        try:
            d.mkdir(mode=0o700)
        except FileExistsError:
            if d.is_dir():
                continue          # someone else created it meanwhile
            raise
        try:
            os.chmod(str(d), 0o700)
        except OSError:
            pass                  # best effort: some filesystems have no modes


def create_price_file(path, models):
    """Exclusive create (never overwrites). Returns True if created, False if it already exists."""
    path = Path(path)
    ensure_private_dir(path.parent)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(PRICE_COLUMNS)
        for m in first_run_models(models):
            w.writerow([m] + [""] * (len(PRICE_COLUMNS) - 1))
    return True


# --- pricing the rows ---------------------------------------------------------------------

def _tokens_dict(b):
    d = dict(zip(BUCKETS, b))
    d["input"] = sum(b[:4])
    return d


def price_rows(rows, book, warnings):
    """Fill cost / state / fallback per row; return (totals, by_tool, by_model, unpriced, fallback)."""
    cache = {}

    def price_for(model):
        if model not in cache:
            price, warn = book.lookup(model)
            if warn:
                warnings.append(warn)
            cache[model] = price
        return cache[model]

    tot = [0, 0, 0, 0, 0]
    total_cost = 0.0
    priced_tokens = unpriced_tokens = 0
    by_tool, by_model, unpriced, fallback = {}, {}, {}, {}

    def agg(table, key):
        a = table.setdefault(key, {"sessions": 0, "tokens": [0] * 5, "cost": 0.0, "unpriced": 0,
                                   "priced_tokens": 0})
        a["sessions"] += 1
        return a

    for r in rows:
        r_priced = r_unpriced = 0
        r_cost = 0.0
        r_fb = set()
        r_total = [0] * 5
        models = {}
        for model, b in r["by_model"].items():
            price = price_for(model)
            n = sum(b)
            entry = dict(zip(BUCKETS, b))
            if price is not None:
                cost, fb = cost_for(b, price)
                r_cost += cost
                r_priced += n
                entry["cost"] = round(cost, 10)
                entry["priced"] = True
                if fb:
                    r_fb.add(model)
                    fallback.setdefault(model, set()).update(fb)
            else:
                cost = 0.0
                r_unpriced += n
                unpriced[model] = unpriced.get(model, 0) + n
                entry["cost"] = 0.0
                entry["priced"] = False
            models[model] = entry
            for i in range(5):
                r_total[i] += b[i]
            a = agg(by_model, model)
            for i in range(5):
                a["tokens"][i] += b[i]
            a["cost"] += cost
            a["priced"] = price is not None
            a["priced_tokens" if price is not None else "unpriced"] += n
        r["by_model"] = models
        r["models"] = sorted(models, key=lambda m: (-sum(models[m][k] for k in BUCKETS), m))
        r["tokens"] = r_total
        r["cost"] = r_cost
        r["state"] = "priced" if not r_unpriced else ("partial" if r_priced else "no price")
        r["fallback_used"] = bool(r_fb)
        r["fallback_models"] = sorted(r_fb)
        r["unpriced_tokens"] = r_unpriced
        a = agg(by_tool, r["tool"])
        for i in range(5):
            a["tokens"][i] += r_total[i]
            tot[i] += r_total[i]
        a["cost"] += r_cost
        a["priced_tokens"] += r_priced
        a["unpriced"] += r_unpriced
        total_cost += r_cost
        priced_tokens += r_priced
        unpriced_tokens += r_unpriced
    label = "total" if not unpriced_tokens else ("priced subtotal" if priced_tokens else "no price")
    return {"tokens": tot, "cost": total_cost, "label": label, "unpriced_tokens": unpriced_tokens,
            "priced_tokens": priced_tokens}, by_tool, by_model, unpriced, fallback


def _agg_json(a):
    d = {"sessions": a["sessions"]}
    d.update(_tokens_dict(a["tokens"]))
    d["cost"] = round(a["cost"], 10)
    d["unpriced_tokens"] = a["unpriced"]
    return d


# --- HTML report --------------------------------------------------------------------------------

# Self-contained stylesheet (house style copied from agent-insights' REPORT_CSS): semantic HSL
# tokens, warm paper/ink palette, layered card shadows, Charter display + system body/mono stacks.
# Theme is user-toggled through html[data-theme] (see THEME_INIT_JS); every colour below the token
# blocks goes through a token. Nothing is fetched: no web fonts, no external references of any kind.
CSS = """
:root {
  color-scheme: light;
  --background: 40 33% 97%;
  --foreground: 222 30% 13%;
  --card: 0 0% 100%;
  --muted: 40 22% 93%;
  --muted-foreground: 222 12% 40%;
  --border: 40 14% 87%;
  --accent: 12 62% 42%;
  --ring: 12 62% 42%;
  --ink: 224 32% 13%;
  --ink-foreground: 40 30% 96%;
  --ink-muted: 224 16% 72%;
  /* state markers (text pills; each pair >= 4.5:1 on its own fill) */
  --warning: 38 92% 90%;
  --warning-foreground: 30 90% 20%;
  --danger: 0 80% 94%;
  --danger-foreground: 0 70% 30%;
  --info: 224 20% 90%;
  --info-foreground: 224 30% 22%;
  --shadow-card: 0 1px 2px hsl(224 32% 13% / .04), 0 2px 6px hsl(224 32% 13% / .05),
                 0 10px 28px hsl(224 32% 13% / .05);
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --background: 224 26% 9%;
  --foreground: 40 22% 92%;
  --card: 224 22% 13%;
  --muted: 224 18% 18%;
  --muted-foreground: 224 10% 68%;
  --border: 224 14% 23%;
  --accent: 12 72% 70%;
  --ring: 12 72% 70%;
  --ink: 224 28% 11%;
  --ink-foreground: 40 25% 94%;
  --ink-muted: 224 12% 66%;
  --warning: 38 45% 20%;
  --warning-foreground: 40 90% 82%;
  --danger: 0 40% 22%;
  --danger-foreground: 0 90% 87%;
  --info: 224 18% 22%;
  --info-foreground: 224 20% 88%;
  --shadow-card: 0 0 0 1px hsl(224 14% 23%), 0 10px 28px hsl(224 40% 4% / .5);
}
:root {
  --font-display: "Charter", "Iowan Old Style", "Palatino", Georgia, "Times New Roman", serif;
  --font-body: -apple-system, BlinkMacSystemFont, "Segoe UI", "Helvetica Neue", Arial, sans-serif;
  --font-mono: ui-monospace, "SF Mono", "Cascadia Code", Menlo, Consolas, monospace;
  --space-1: 4px; --space-2: 8px; --space-3: 12px; --space-4: 16px;
  --space-6: 24px; --space-8: 32px; --space-12: 48px;
  --radius-outer: 16px;   /* panel; its 8px padding + inner radius below keep nested corners concentric */
  --radius-inner: 8px;
  --radius-md: 12px;
  --radius-sm: 4px;
  --radius-pill: 999px;
  --z-base: 0; --z-sticky: 20; --z-overlay: 40;
  --ease-out: cubic-bezier(0.23, 1, 0.32, 1);
}
* { box-sizing: border-box; }
html {
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  text-rendering: optimizeLegibility;
}
body {
  margin: 0;
  font-family: var(--font-body);
  font-size: 16px;
  line-height: 1.5;
  background: hsl(var(--background));
  color: hsl(var(--foreground));
}
h1, h2, h3 { margin: 0; text-wrap: balance; }
p, li { text-wrap: pretty; }
a { color: hsl(var(--accent)); }
code {
  padding: 0 var(--space-1);
  border-radius: var(--radius-sm);
  background: hsl(var(--muted));
  font-family: var(--font-mono);
  font-size: 14px;
  overflow-wrap: anywhere;
}
.wrap { max-width: 1440px; margin: 0 auto; padding: 0 var(--space-4); }
.muted { color: hsl(var(--muted-foreground)); }
.sr-only {
  position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0; border: 0;
  overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap;
}
:focus-visible { outline: 2px solid hsl(var(--ring)); outline-offset: 2px; }
.band :focus-visible, .skip:focus-visible { outline-color: hsl(var(--ink-foreground)); }

/* skip link */
.skip {
  position: absolute;
  top: var(--space-2);
  left: var(--space-4);
  z-index: var(--z-overlay);
  display: inline-flex;
  align-items: center;
  min-height: 44px;
  padding: 0 var(--space-4);
  border-radius: var(--radius-inner);
  background: hsl(var(--card));
  color: hsl(var(--foreground));
  font-weight: 600;
  box-shadow: var(--shadow-card);
  transform: translateY(-300%);
}
.skip:focus { transform: none; }

/* ink band: masthead + totals */
.band { background: hsl(var(--ink)); color: hsl(var(--ink-foreground)); }
.band code { background: hsl(var(--ink-foreground) / .1); }
.masthead { padding: var(--space-6) 0 0; }
.masthead .wrap { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--space-4); }
h1 {
  font-family: var(--font-display);
  font-size: clamp(24px, 4vw, 32px);
  font-weight: 400;
  line-height: 1.2;
  letter-spacing: -0.01em;
}
.meta { margin: var(--space-2) 0 0; font-size: 14px; color: hsl(var(--ink-muted)); overflow-wrap: anywhere; }
.theme-toggle {
  flex: none;
  display: grid;
  place-items: center;
  width: 44px;
  height: 44px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: hsl(var(--ink-foreground) / .1);
  color: hsl(var(--ink-foreground));
  font-size: 18px;
  line-height: 1;
  cursor: pointer;
  transition: background-color 120ms var(--ease-out);
}
.theme-toggle .icon-sun { display: none; }
:root[data-theme="dark"] .theme-toggle .icon-sun { display: block; }
:root[data-theme="dark"] .theme-toggle .icon-moon { display: none; }
.hero { padding: var(--space-8) 0 var(--space-12); }
.kicker {
  margin: 0 0 var(--space-2);
  font-size: 14px;
  font-weight: 600;
  letter-spacing: .08em;
  text-transform: uppercase;
  color: hsl(var(--ink-muted));
}
.hero-total {
  margin: 0;
  font-family: var(--font-display);
  font-size: clamp(48px, 10vw, 64px);
  line-height: 1.05;
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
}
.hero-caption {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
  margin: var(--space-2) 0 var(--space-6);
  color: hsl(var(--ink-muted));
}
.tiles {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: var(--space-4);
  margin: 0;
  padding: 0;
  list-style: none;
}
.tile { padding: var(--space-4); border-radius: var(--radius-md); background: hsl(var(--ink-foreground) / .06); }
.tile-num {
  display: block;
  font-family: var(--font-display);
  font-size: 32px;
  line-height: 1.1;
  font-variant-numeric: tabular-nums;
}
.tile-label { display: block; margin-top: var(--space-1); font-size: 14px; color: hsl(var(--ink-muted)); }
.hero-note { max-width: 65ch; margin: var(--space-4) 0 0; font-size: 14px; color: hsl(var(--ink-muted)); }

/* sections */
.section { margin-top: var(--space-12); }
.section h2 {
  margin-bottom: var(--space-4);
  font-family: var(--font-display);
  font-size: 24px;
  font-weight: 400;
  line-height: 1.2;
  letter-spacing: -0.01em;
}
.hint { margin: calc(-1 * var(--space-2)) 0 var(--space-4); font-size: 14px; color: hsl(var(--muted-foreground)); }
.notices { display: grid; gap: var(--space-2); margin-top: var(--space-6); }
.notice {
  display: flex;
  align-items: baseline;
  gap: var(--space-3);
  margin: 0;
  padding: var(--space-3) var(--space-4);
  border-radius: var(--radius-inner);
  background: hsl(var(--card));
  box-shadow: var(--shadow-card);
}
.notice .pill { flex: none; }
.notice-text { min-width: 0; overflow-wrap: anywhere; }

/* state markers: text pills, never colour alone */
.pill {
  display: inline-block;
  padding: 0 var(--space-2);
  border-radius: var(--radius-pill);
  background: hsl(var(--info));
  color: hsl(var(--info-foreground));
  font-size: 14px;
  font-weight: 600;
  line-height: 24px;
  white-space: nowrap;
}
.pill-warn { background: hsl(var(--warning)); color: hsl(var(--warning-foreground)); }
.pill-bad { background: hsl(var(--danger)); color: hsl(var(--danger-foreground)); }

/* tables: panel (outer radius) holds a wrapper (inner radius = outer - padding) */
.panel {
  padding: var(--space-2);
  border-radius: var(--radius-outer);
  background: hsl(var(--card));
  box-shadow: var(--shadow-card);
}
.table-wrap { overflow: auto; border-radius: var(--radius-inner); }
.table-wrap.tall { max-height: 80vh; }
.table-wrap:focus-visible { outline-offset: -2px; }
table { width: 100%; border-collapse: separate; border-spacing: 0; font-size: 14px; line-height: 1.5; }
th, td {
  padding: var(--space-3) var(--space-4);
  border-bottom: 1px solid hsl(var(--border));
  text-align: left;
  vertical-align: top;
}
tbody tr:last-child > * { border-bottom: 0; }
thead th { background: hsl(var(--card)); color: hsl(var(--muted-foreground)); font-weight: 600; white-space: nowrap; }
tbody th { color: hsl(var(--foreground)); font-weight: 500; }
@media (hover: hover) and (pointer: fine) { tbody tr:hover > * { background: hsl(var(--muted) / .5); } }
.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.nowrap { white-space: nowrap; }
.sub, .split { display: block; font-size: 14px; font-weight: 400; color: hsl(var(--muted-foreground)); }
.sub { white-space: nowrap; }
.split { text-align: right; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.clip { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.clip-summary { max-width: 60ch; }
.state .pill { margin: 0 var(--space-1) var(--space-1) 0; }

/* sessions: fixed layout so the nine columns always fit the wrapper (Summary takes what is left and
   truncates with ellipsis; the full text is in each cell's title). Below min-width the wrapper scrolls. */
.sticky { table-layout: fixed; min-width: 1132px; }
.c-date { width: 134px; }
.c-tool { width: 100px; }
.c-project { width: 92px; }
.c-models { width: 108px; }
.c-input { width: 256px; }
.c-output { width: 80px; }
.c-cost { width: 114px; }
.c-state { width: 160px; }
.sticky td { padding: var(--space-2); }
.sticky thead th {
  position: sticky;
  top: 0;
  z-index: var(--z-sticky);
  padding: 0 var(--space-1);
  vertical-align: middle;
}
.sticky thead th.plain { padding: 0 var(--space-2); }
.sort-btn {
  appearance: none;
  display: flex;
  align-items: center;
  gap: var(--space-1);
  width: 100%;
  min-width: 44px;
  min-height: 44px;
  margin: 0;
  padding: 0 var(--space-1);
  border: 0;
  border-radius: var(--radius-inner);
  background: transparent;
  color: inherit;
  font: inherit;
  font-weight: 600;
  text-align: left;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 120ms var(--ease-out), color 120ms var(--ease-out);
}
th.num .sort-btn { justify-content: flex-end; }
.sort-btn:focus-visible { outline-offset: -2px; }
/* arrows are decoration: aria-sort carries the state (the second `content` adds empty alt text where supported) */
.sort-btn::after { content: "\\2195"; content: "\\2195" / ""; font-weight: 400; }
th[aria-sort="ascending"], th[aria-sort="descending"] { color: hsl(var(--foreground)); }
th[aria-sort="ascending"] .sort-btn::after { content: "\\2191"; content: "\\2191" / ""; }
th[aria-sort="descending"] .sort-btn::after { content: "\\2193"; content: "\\2193" / ""; }
@media (hover: hover) and (pointer: fine) {
  .sort-btn:hover { background: hsl(var(--muted)); color: hsl(var(--foreground)); }
  .theme-toggle:hover { background: hsl(var(--ink-foreground) / .18); }
}

/* proportional bars: decorative (aria-hidden), the share is always printed beside them */
.bar {
  display: inline-block;
  width: 120px;
  height: 8px;
  margin-right: var(--space-2);
  border-radius: var(--radius-sm);
  background: hsl(var(--muted));
  vertical-align: middle;
  overflow: hidden;
}
.bar-fill { display: block; height: 100%; border-radius: var(--radius-sm); background: hsl(var(--accent)); }
.share-val { display: inline-block; min-width: 4ch; text-align: right; }

/* assumptions, footer */
.assumptions { max-width: 65ch; margin: 0; padding-left: var(--space-6); }
.assumptions li { margin: var(--space-2) 0; }
.site-footer {
  margin-top: var(--space-12);
  padding: var(--space-6) 0 var(--space-12);
  border-top: 1px solid hsl(var(--border));
  font-size: 14px;
  color: hsl(var(--muted-foreground));
}
.site-footer p { margin: 0; }

@media (max-width: 640px) {
  .notice { flex-direction: column; gap: var(--space-2); }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation-duration: .01ms !important; transition-duration: .01ms !important; }
}
@media print {
  .skip, .theme-toggle, .hint { display: none; }
  .table-wrap.tall { max-height: none; overflow: visible; }
  .sticky thead th { position: static; }
}
"""

# Theme: html[data-theme] drives the tokens. The saved choice (or, with none saved, the OS
# preference) is applied in <head> before first paint; THEME_TOGGLE_JS flips it and persists it.
# Plain strings, not format strings: the JS braces must survive verbatim.
THEME_INIT_JS = """
(function () {
  var stored = null;
  try { stored = localStorage.getItem('agent-cost-theme'); } catch (e) {}
  var dark = stored ? stored === 'dark'
    : !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  if (dark) { document.documentElement.dataset.theme = 'dark'; }
})();
"""

# No emoji or icon font: plain text glyphs (U+263E moon, U+263C sun), hidden from assistive tech.
THEME_TOGGLE_HTML = (
    "<button id=\"theme-toggle\" class=\"theme-toggle\" type=\"button\" aria-pressed=\"false\" "
    "aria-label=\"Dark theme\" title=\"Toggle dark theme\">"
    "<span class=\"icon-moon\" aria-hidden=\"true\">&#9790;</span>"
    "<span class=\"icon-sun\" aria-hidden=\"true\">&#9788;</span></button>")

# Theme toggle + table sorter. Sorting reads each cell's data-sort attribute (raw value) and only
# re-appends the existing row nodes; it never builds HTML. Header buttons are native <button>s, so
# click, Enter and Space all arrive as one click event.
PAGE_JS = """
(function () {
  var root = document.documentElement;
  var toggle = document.getElementById('theme-toggle');
  if (toggle) {
    var sync = function () { toggle.setAttribute('aria-pressed', String(root.dataset.theme === 'dark')); };
    sync();
    toggle.addEventListener('click', function () {
      var dark = root.dataset.theme !== 'dark';
      root.dataset.theme = dark ? 'dark' : 'light';
      sync();
      try { localStorage.setItem('agent-cost-theme', dark ? 'dark' : 'light'); } catch (e) {}
    });
  }

  var table = document.getElementById('sessions-table');
  if (!table || !table.tHead || !table.tBodies.length) { return; }
  var tbody = table.tBodies[0];
  var status = document.getElementById('sort-status');
  var heads = Array.prototype.slice.call(table.tHead.rows[0].cells);
  heads.forEach(function (th, col) {
    var btn = th.querySelector('button');
    if (!btn || !th.hasAttribute('aria-sort')) { return; }
    btn.addEventListener('click', function () {
      var asc = th.getAttribute('aria-sort') !== 'ascending';
      var numeric = th.getAttribute('data-type') === 'num';
      heads.forEach(function (h) { if (h.hasAttribute('aria-sort')) { h.setAttribute('aria-sort', 'none'); } });
      th.setAttribute('aria-sort', asc ? 'ascending' : 'descending');
      var keyed = Array.prototype.map.call(tbody.rows, function (row, i) {
        var raw = row.cells[col].getAttribute('data-sort') || '';
        return { row: row, i: i, key: numeric ? (parseFloat(raw) || 0) : raw };
      });
      keyed.sort(function (a, b) {
        var c = numeric ? a.key - b.key : a.key.localeCompare(b.key);
        return c === 0 ? a.i - b.i : (asc ? c : -c);
      });
      keyed.forEach(function (e) { tbody.appendChild(e.row); });
      if (status) { status.textContent = 'Sorted by ' + btn.textContent + ', ' + (asc ? 'ascending' : 'descending'); }
    });
  });
})();
"""


def esc(v):
    return html.escape(str(v), quote=True)


def fmt_int(n):
    return "{:,}".format(int(n))


def fmt_compact(n):
    """Three significant digits with a K/M/B suffix (1,542,301 -> 1.54M); under 1,000 stays exact."""
    n = int(n)
    if n < 1000:
        return str(n)
    for suffix, div in (("K", 1e3), ("M", 1e6), ("B", 1e9)):
        v = n / div
        digits = 2 if v < 9.995 else (1 if v < 99.95 else 0)
        if round(v, digits) < 1000 or suffix == "B":
            return "%.*f%s" % (digits, v, suffix)


def fmt_money(v):
    return "${:,.2f}".format(v) if v >= 1 else "${:,.4f}".format(v)


def _local_date(epoch):
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d")


def _local_dt(epoch):
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M")


def _pill(text, kind="", title=None):
    """A state marker: always words, coloured only as reinforcement."""
    return "<span class=\"pill%s\"%s>%s</span>" % (
        " pill-" + kind if kind else "", " title=\"%s\"" % esc(title) if title else "", esc(text))


def _cost_html(cost, state):
    """Cost cell body for a priced / partial / no price row or aggregate."""
    if state == "no price":
        return "<span class=\"muted\">no price</span>"
    return esc(fmt_money(cost)) + ("<span class=\"sub\">priced subtotal</span>" if state == "partial" else "")


def _cost_cell(r):
    """(cell html, raw sort value) for a session row."""
    return _cost_html(r["cost"], r["state"]), ("-1" if r["state"] == "no price" else "%.10f" % r["cost"])


def _agg_state(a):
    return "priced" if not a["unpriced"] else ("partial" if a["priced_tokens"] else "no price")


def _share_html(cost, denom, state):
    """Proportional bar (decorative, aria-hidden) plus its share as text."""
    if state == "no price" or denom <= 0:
        pct, text = 0.0, "&ndash;"
    else:
        pct = max(0.0, min(100.0, cost / denom * 100.0))
        text = "&lt;1%" if 0 < pct < 0.5 else "%d%%" % round(pct)
    return ("<span class=\"bar\" aria-hidden=\"true\"><span class=\"bar-fill\" style=\"width:%.1f%%\"></span></span>"
            "<span class=\"share-val\">%s</span>" % (pct, text))


def _agg_table(title_col, table, caption, fallback=frozenset()):
    """Breakdown table (by tool / by model): the bar column shows each row's share of priced cost."""
    head = ("<thead><tr><th scope=\"col\">%s</th><th scope=\"col\" class=\"num\">Sessions</th>"
            "<th scope=\"col\" class=\"num\">Input tokens</th><th scope=\"col\" class=\"num\">Output tokens</th>"
            "<th scope=\"col\" class=\"num\">Cost</th><th scope=\"col\" class=\"num\">Share of cost</th>"
            "<th scope=\"col\">State</th></tr></thead>" % esc(title_col))
    denom = sum(a["cost"] for a in table.values())
    body = []
    for name, a in sorted(table.items(), key=lambda kv: (-kv[1]["cost"], kv[0])):
        d = _agg_json(a)
        state = _agg_state(a)
        pills = ""
        if state != "priced":
            pills += _pill(state, "warn")
        if name in fallback:
            pills += _pill("fallback cache rate", "", "cache fallback rates used for this model")
        body.append(
            "<tr><th scope=\"row\">%s</th><td class=\"num\">%s</td>"
            "<td class=\"num\" title=\"%s\">%s</td><td class=\"num\" title=\"%s\">%s</td>"
            "<td class=\"num\">%s</td><td class=\"num\">%s</td><td class=\"state\">%s</td></tr>"
            % (esc(name), fmt_int(d["sessions"]),
               fmt_int(d["input"]), fmt_compact(d["input"]), fmt_int(d["output"]), fmt_compact(d["output"]),
               _cost_html(a["cost"], state), _share_html(a["cost"], denom, state), pills))
    return ("<div class=\"panel\"><div class=\"table-wrap\"><table><caption class=\"sr-only\">%s</caption>%s"
            "<tbody>%s</tbody></table></div></div>" % (esc(caption), head, "".join(body)))


def _session_rows_html(rows):
    out = []
    for r in rows:
        b = r["tokens"]
        total_in = sum(b[:4])
        cost_html, cost_v = _cost_cell(r)
        markers = ""
        if r["state"] != "priced":
            markers += _pill(r["state"], "warn")
        if r["fallback_used"]:
            markers += _pill("fallback cache rate", "",
                             "cache fallback rates used for: " + ", ".join(r["fallback_models"]))
        in_title = ("Total input %s = fresh %s + cache read %s + cache write 5m %s + cache write 1h %s"
                    % (fmt_int(total_in), fmt_int(b[0]), fmt_int(b[1]), fmt_int(b[2]), fmt_int(b[3])))
        # one line, exact figures in the cell's title
        split = ("fresh %s &middot; read %s &middot; write %s"
                 % (fmt_compact(b[0]), fmt_compact(b[1]), fmt_compact(b[2] + b[3])))
        summary = r["summary"] or "(no summary)"
        project = r["project"]
        models = ", ".join(r["models"])
        out.append(
            "<tr>"
            "<td class=\"nowrap\" data-sort=\"%s\">%s</td>"
            "<td data-sort=\"%s\" title=\"%s\"><span class=\"clip\">%s</span></td>"
            "<td data-sort=\"%s\" title=\"%s\"><span class=\"clip\">%s</span></td>"
            "<td data-sort=\"%s\" title=\"%s\"><span class=\"clip clip-summary\">%s</span></td>"
            "<td data-sort=\"%s\" title=\"%s\"><span class=\"clip\">%s</span></td>"
            "<td class=\"num\" data-sort=\"%d\" title=\"%s\">%s<span class=\"split\">%s</span></td>"
            "<td class=\"num\" data-sort=\"%d\" title=\"%s\">%s</td>"
            "<td class=\"num\" data-sort=\"%s\">%s</td>"
            "<td class=\"state\">%s</td></tr>"
            % ("%.0f" % r["start"], esc(_local_dt(r["start"])),
               esc(r["tool"].lower()), esc(r["tool"]), esc(r["tool"]),
               esc(project.lower()), esc(project), esc(project),
               esc(summary.lower()), esc(summary), esc(summary),
               esc(models.lower()), esc(models), esc(models),
               total_in, esc(in_title), fmt_compact(total_in), split,
               b[4], fmt_int(b[4]), fmt_compact(b[4]),
               cost_v, cost_html,
               markers))
    return "".join(out)


def render_html(d, rows):
    """The whole report as one self-contained HTML string. `d` is the stdout summary (plus the
    fields below); every log-derived string goes through esc(). Styling lives in CSS."""
    t = d["tokens"]
    parts = []
    add = parts.append
    add("<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<meta name=\"run-id\" content=\"%s\"><title>Agent cost report</title><style>%s</style>"
        "<script>%s</script></head><body>"
        "<a class=\"skip\" href=\"#sessions\">Skip to sessions</a>" % (esc(d["run_id"]), CSS, THEME_INIT_JS))

    # header
    add("<header class=\"band masthead\"><div class=\"wrap\"><div><h1>Agent cost report</h1>")
    add("<p class=\"meta\">%s &ndash; %s &middot; last %d days &middot; generated %s &middot; "
        "agent-cost %s &middot; prices from <code>%s</code></p></div>%s</div></header>"
        % (esc(d["window_start_date"]), esc(d["window_end_date"]), d["window_days"], esc(d["generated"]),
           esc(d["skill_version"]), esc(d["pricing_file"]["path"]), THEME_TOGGLE_HTML))
    add("<main id=\"main\">")

    # totals: the total cost is the largest figure on the page
    label = d["total_cost_label"]
    figure = "no price" if label == "no price" else fmt_money(d["total_cost"])
    caption = "Total cost" + (" " + _pill(label, "warn") if label == "priced subtotal" else "")
    add("<section class=\"band hero\" aria-labelledby=\"h-totals\"><div class=\"wrap\">"
        "<h2 id=\"h-totals\" class=\"kicker\">Totals</h2>"
        "<p class=\"hero-total\">%s</p><p class=\"hero-caption\">%s</p><ul class=\"tiles\">"
        % (esc(figure), caption))
    for count, name in ((d["sessions"], "sessions"), (t["input"], "input tokens"),
                        (t["output"], "output tokens"), (d["unpriced_tokens"], "unpriced tokens")):
        add("<li class=\"tile\"><span class=\"tile-num\" title=\"%s\">%s</span><span class=\"tile-label\">%s</span></li>"
            % (esc(fmt_int(count)), esc(fmt_compact(count)), name))
    add("</ul><p class=\"hero-note\">Input = fresh %s + cache read %s + cache write 5m %s + cache write 1h %s."
        "</p></div></section>" % (fmt_int(t["fresh_input"]), fmt_int(t["cache_read"]),
                                  fmt_int(t["cache_write_5m"]), fmt_int(t["cache_write_1h"])))
    add("<div class=\"wrap\">")

    # notices: first run, source failures, excluded sessions (each opens with a text pill)
    notices = []
    if d["pricing_file"]["created"]:
        notices.append(("first run", "warn",
                        "The price sheet <code>%s</code> was just created with one blank row per "
                        "model seen. Costs show as <b>no price</b> until you fill it in."
                        % esc(d["pricing_file"]["path"])))
    for key, src in d["sources"].items():
        for e in src["errors"]:
            n = e.get("count", 1)
            more = " (%d files)" % n if n > 1 else ""
            if e.get("affects") == "summaries":
                kind = "warn"
                effect = "Summaries from it are missing (the first prompt is used instead); totals are unaffected."
            else:
                kind = "bad"
                effect = "Its sessions are NOT in the totals."
            notices.append(("source error", kind, "Could not read <code>%s</code>%s (%s: %s). %s"
                            % (esc(e["path"]), esc(more), esc(key), esc(e["error"]), esc(effect))))
    cum = d["coverage"]["cumulative_only_excluded"]
    if cum["sessions"]:
        notices.append(("excluded", "warn",
                        "%d older Copilot session(s) (%s tokens) record only cumulative totals and "
                        "started before the window; they are excluded from every total."
                        % (cum["sessions"], fmt_int(cum["tokens"]))))
    if notices:
        add("<section class=\"notices\" aria-labelledby=\"h-notices\"><h2 id=\"h-notices\" class=\"sr-only\">"
            "Notices</h2>")
        for pill_text, kind, body in notices:
            add("<p class=\"notice\">%s<span class=\"notice-text\">%s</span></p>" % (_pill(pill_text, kind), body))
        add("</section>")

    # breakdowns
    add("<section class=\"section\" aria-labelledby=\"h-tool\"><h2 id=\"h-tool\">By tool</h2>%s</section>"
        % _agg_table("Tool", d["_by_tool_raw"], "Cost by tool"))
    add("<section class=\"section\" aria-labelledby=\"h-model\"><h2 id=\"h-model\">By model</h2>%s</section>"
        % _agg_table("Model", d["_by_model_raw"], "Cost by model", set(d["fallback_models"])))

    # sessions
    def sort_th(name, kind, num=False):
        return ("<th scope=\"col\"%s aria-sort=\"%s\" data-type=\"%s\"><button type=\"button\" class=\"sort-btn\">%s"
                "</button></th>" % (" class=\"num\"" if num else "", "descending" if name == "Date / time" else "none",
                                    kind, name))

    add("<section class=\"section\" id=\"sessions\" tabindex=\"-1\" aria-labelledby=\"h-sessions\">"
        "<h2 id=\"h-sessions\">Sessions</h2>"
        "<p class=\"hint\">Newest first. Column headers sort the table; hover a figure for its exact count.</p>"
        "<p id=\"sort-status\" class=\"sr-only\" role=\"status\" aria-live=\"polite\"></p>"
        "<div class=\"panel\"><div class=\"table-wrap tall\" role=\"region\" tabindex=\"0\" "
        "aria-label=\"Sessions table (scrolls)\"><table id=\"sessions-table\" class=\"sticky\">"
        "<caption class=\"sr-only\">One row per session</caption>"
        "<colgroup><col class=\"c-date\"><col class=\"c-tool\"><col class=\"c-project\"><col>"
        "<col class=\"c-models\"><col class=\"c-input\"><col class=\"c-output\"><col class=\"c-cost\">"
        "<col class=\"c-state\"></colgroup><thead><tr>%s%s%s%s%s%s%s%s"
        "<th scope=\"col\" class=\"plain\">State</th></tr></thead><tbody>%s</tbody></table></div></div></section>"
        % (sort_th("Date / time", "num"), sort_th("Tool", "text"), sort_th("Project", "text"),
           sort_th("Summary", "text"), sort_th("Model(s)", "text"), sort_th("Input", "num", True),
           sort_th("Output", "num", True), sort_th("Cost", "num", True), _session_rows_html(rows)))

    # assumptions
    add("<section class=\"section\" aria-labelledby=\"h-assume\"><h2 id=\"h-assume\">Assumptions</h2>"
        "<ul class=\"assumptions\">")
    add("<li>Prices come from <code>%s</code>, a sheet you maintain; this tool never edits it. "
        "Currency is whatever the sheet uses (shown as $).</li>" % esc(d["pricing_file"]["path"]))
    rates = d["cache_fallback_rates"]
    add("<li>Where a cache price is blank, a fixed fallback is used for every model: cache read = %d%% of the "
        "input price, 5-minute cache write = %d%%, 1-hour cache write = %d%%.</li>"
        % (round(rates["cache_read"] * 100), round(rates["cache_write_5m"] * 100),
           round(rates["cache_write_1h"] * 100)))
    if d["fallback_detail"]:
        items = "; ".join("%s (%s)" % (m, ", ".join(FALLBACK_LABEL[b] for b in sorted(bs)))
                          for m, bs in sorted(d["fallback_detail"].items()))
        add("<li>Fallback rates were applied to: %s. Rows with <i>fallback cache rate</i> used them.</li>" % esc(items))
    else:
        add("<li>No fallback cache rate was needed.</li>")
    if d["unpriced_models"]:
        items = "; ".join("%s: %s tokens" % (m, fmt_int(n)) for m, n in sorted(d["unpriced_models"].items()))
        add("<li>Unpriced models (not in the sheet, or without both an input and an output price): %s. "
            "Rows using them are <i>partial</i> (priced subtotal) or <i>no price</i>.</li>" % esc(items))
    else:
        add("<li>Every model was priced.</li>")
    add("<li>&ldquo;Input&rdquo; is fresh input + cache reads + cache writes (5-minute and 1-hour). Tools disagree on "
        "whether their own input figure already includes cached tokens, so each source is mapped explicitly into "
        "five buckets and cost applies the matching rate to each. Output includes reasoning tokens.</li>")
    add("<li>Only calls inside the window are counted, by each call&rsquo;s own timestamp; a session that started "
        "earlier shows just its in-window tokens. Subagent tokens are part of their parent session&rsquo;s row.</li>")
    if cum["sessions"]:
        add("<li>%d older Copilot session(s) with only cumulative totals were excluded (see the notice above).</li>"
            % cum["sessions"])
    add("</ul></section>")
    if d["warnings"]:
        add("<section class=\"section\" aria-labelledby=\"h-warn\"><h2 id=\"h-warn\">Warnings</h2>"
            "<ul class=\"assumptions\">%s</ul></section>" % "".join("<li>%s</li>" % esc(w) for w in d["warnings"]))
    add("</div></main>")

    add("<footer class=\"site-footer\"><div class=\"wrap\"><p>run %s &middot; token counts are read from local "
        "logs, never estimated; nothing leaves this machine.</p></div></footer>" % esc(d["run_id"]))
    add("<script>%s</script></body></html>" % PAGE_JS)
    return "".join(parts)


# --- commands ------------------------------------------------------------------------------

def _public_sources(info):
    return {k: {"sessions": v["sessions"], "path": v["path"], "paths_checked": list(v["paths_checked"]),
                "errors": list(v["errors"])} for k, v in info.items()}


def _home_arg(args):
    return Path(args.home).expanduser() if getattr(args, "home", None) else Path.home()


def cmd_detect(args):
    print(json.dumps(detect_runtime(_home_arg(args)), indent=1))
    return 0


def emit(obj):
    print(json.dumps(obj, indent=1, ensure_ascii=False))


def cmd_report(args):
    days = args.days
    if days < 1 or days > 3650:
        emit({"error": "--days must be between 1 and 3650 (got %d)" % days})
        return 1
    now = time.time()
    since = now - days * 86400
    home = _home_arg(args)
    data_dir = Path(args.data_dir).expanduser() if args.data_dir else Path("~/.agent-cost").expanduser()
    pricing_path = Path(args.pricing).expanduser() if args.pricing else data_dir / "pricing.csv"
    run_id = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    runtime = detect_runtime(home)

    scan = Scan(home, since)
    sessions = collect_sessions(scan)
    rows, coverage, notes = window_rows(sessions, since)
    cov = {"cumulative_only_excluded": coverage}
    warnings = []

    if not rows:
        checked = "; ".join("%s: %s" % (k, ", ".join(v["paths_checked"])) for k, v in scan.info.items())
        emit({"error": "No sessions with token counts found in the last %d days. Paths checked: %s. "
                       "No report was produced." % (days, checked),
              "runtime": runtime, "window_days": days, "since": utc_iso(since),
              "sources": _public_sources(scan.info), "coverage": cov, "warnings": warnings,
              "run_id": run_id})
        return 2

    for r in rows:
        scan.info[r["source"]]["sessions"] += 1

    # the data dir holds prompt text, so it is created private (0700) before anything goes into it
    try:
        ensure_private_dir(data_dir)
    except OSError as e:
        emit({"error": "cannot create data dir %s: %s" % (data_dir, e)})
        return 1

    # price sheet: parse an existing one, or create it exclusively on the first run
    created = False
    book_rows = []
    if pricing_path.exists():
        book_rows, w = load_price_file(pricing_path)
        warnings += w
    else:
        models = sorted({m for r in rows for m in r["by_model"]})
        try:
            created = create_price_file(pricing_path, models)
        except OSError as e:
            warnings.append("cannot create price sheet %s: %s" % (pricing_path, e))
        if not created and pricing_path.exists():     # created by someone else in the meantime
            book_rows, w = load_price_file(pricing_path)
            warnings += w
    book = PriceBook(book_rows)
    warnings += book.warnings

    totals, by_tool, by_model, unpriced, fallback = price_rows(rows, book, warnings)
    warnings += notes

    stamp = "%s_%d-days" % (datetime.fromtimestamp(now).strftime("%Y-%m-%d"), days)
    report_path = data_dir / ("report-%s.html" % stamp)
    sessions_path = data_dir / ("sessions-%s.json" % stamp)

    t = _tokens_dict(totals["tokens"])
    summary = {
        "runtime": runtime,
        "window_days": days,
        "since": utc_iso(since),
        "skill_version": skill_version(),
        "run_id": run_id,
        "sources": _public_sources(scan.info),
        "sessions": len(rows),
        "tokens": t,
        "total_cost": round(totals["cost"], 10),
        "total_cost_label": totals["label"],
        "unpriced_tokens": totals["unpriced_tokens"],
        "by_tool": {k: _agg_json(v) for k, v in sorted(by_tool.items())},
        "by_model": {k: dict(_agg_json(v), priced=v["priced"]) for k, v in sorted(by_model.items())},
        "unpriced_models": dict(sorted(unpriced.items())),
        "fallback_models": sorted(fallback),
        "fallback_detail": {m: sorted(b) for m, b in sorted(fallback.items())},
        "cache_fallback_rates": dict(FALLBACK_PCT),
        "coverage": cov,
        "pricing_file": {"path": str(pricing_path), "created": created},
        "warnings": warnings,
        "report_path": str(report_path),
        "sessions_file": str(sessions_path),
    }

    session_objs = []
    for r in rows:
        o = {"tool": r["tool"], "session_id": r["session_id"], "start": local_iso(r["start"]),
             "project": r["project"], "summary": r["summary"], "models": r["models"]}
        o.update(dict(zip(BUCKETS, r["tokens"])))
        o["input"] = sum(r["tokens"][:4])
        o.update({"cost": round(r["cost"], 10), "state": r["state"], "fallback_used": r["fallback_used"],
                  "fallback_models": r["fallback_models"], "by_model": r["by_model"]})
        session_objs.append(o)

    render_data = dict(summary)
    render_data.update({
        "generated": datetime.fromtimestamp(now).astimezone().strftime("%Y-%m-%d %H:%M %Z").strip(),
        "window_start_date": _local_date(since), "window_end_date": _local_date(now),
        "_by_tool_raw": by_tool, "_by_model_raw": by_model,
    })
    try:
        atomic_write(sessions_path, json.dumps(
            {"run_id": run_id, "window_days": days, "since": utc_iso(since), "sessions": session_objs},
            indent=1, ensure_ascii=False))
        atomic_write(report_path, render_html(render_data, rows))
    except OSError as e:
        emit({"error": "cannot write outputs to %s: %s" % (data_dir, e)})
        return 1

    for w in warnings:
        print("warning: %s" % w, file=sys.stderr)
    emit(summary)
    return 0


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # exit 1, never 2: exit 2 means "no sessions"
        self.print_usage(sys.stderr)
        print("%s: error: %s" % (self.prog, message), file=sys.stderr)
        sys.exit(1)


def build_parser():
    p = _Parser(prog="agent_cost.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", parser_class=_Parser)
    d = sub.add_parser("detect", help="print the runtime as JSON; writes nothing")
    d.add_argument("--home", help="inspect this home instead of the real one")
    r = sub.add_parser("report", help="scan, price and write the report")
    r.add_argument("--days", type=int, default=30, help="window in days (default 30)")
    r.add_argument("--home", help="scan this home instead of the real one (fixtures/evals)")
    r.add_argument("--data-dir", help="where outputs go (default ~/.agent-cost)")
    r.add_argument("--pricing", help="price sheet CSV (default <data-dir>/pricing.csv)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.cmd == "detect":
        return cmd_detect(args)
    if args.cmd == "report":
        return cmd_report(args)
    build_parser().print_usage(sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
