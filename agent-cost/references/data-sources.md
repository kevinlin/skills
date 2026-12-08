# agent-cost data sources

Where each supported agent tool stores session logs, which record carries the token counts,
and how `scripts/agent_cost.py` turns them into cost. All adapters are equal: if a source
exists it is processed, if not it is skipped silently. `report` exits 2 only when zero
sessions with token counts are found across ALL sources.

Only exact token counts are used. A tool that does not record them is not supported (see
the end of this file); nothing is estimated from text length.

## Locations

| Tool | macOS | Linux | Windows | Format |
|---|---|---|---|---|
| Claude Code | `~/.claude/projects/<encoded-path>/<session-id>.jsonl`, subagents in `<session-id>/subagents/**/*.jsonl` | same | same | JSONL |
| Claude Cowork | `~/Library/Application Support/Claude/local-agent-mode-sessions/` | `~/.config/Claude/local-agent-mode-sessions/` | `%APPDATA%\Claude\local-agent-mode-sessions\` or (Store build) `%LOCALAPPDATA%\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Roaming\Claude\local-agent-mode-sessions\` | JSON + JSONL |
| Codex | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl[.zst]`, `~/.codex/archived_sessions/`, `~/.codex/session_index.jsonl` | same | same | JSONL, optionally zstd-compressed |
| Copilot (VS Code, CLI, JetBrains via the CLI) | `~/.copilot/session-state/<session-id>/events.jsonl` + `workspace.yaml`, `~/.copilot/session-store.db` | same | same | JSONL + YAML + SQLite |
| OpenCode | `~/.local/share/opencode/opencode.db` (newer) and `~/.local/share/opencode/storage/{session,message,part}/` (older) | same | `%USERPROFILE%\.local\share\opencode\`, plus `%LOCALAPPDATA%\opencode\` and `%APPDATA%\opencode\` | SQLite + JSON |

Windows notes:

- Tools rooted in `~` (Claude Code, Codex, Copilot) resolve via `%USERPROFILE%`; no special
  handling.
- Cowork and OpenCode also probe the `<home>\AppData\...` defaults. The `%APPDATA%` and
  `%LOCALAPPDATA%` environment variables are consulted too, but only when scanning the real
  home, so runs with `--home` stay deterministic.

## The five token buckets

Tools disagree on what "input" means: some count cached tokens inside it, some report them
separately. Every source is normalized to five buckets per model call, and each bucket is
priced at its own rate:

1. **fresh input**: input tokens that were not served from cache and not written to it
2. **cache read**
3. **cache write 5m**: cache writes with the default 5-minute lifetime
4. **cache write 1h**: 1-hour cache writes (only Claude Code / Cowork logs split these out)
5. **output**: includes thinking / reasoning tokens

On the report and in the stdout JSON, `input` is the sum of the first four buckets. "Cache
write" in the table below goes to the 5m bucket unless the log splits it.

| Source | Record used | Fresh input | Cache read | Cache write | Output | Model | Time |
|---|---|---|---|---|---|---|---|
| Claude Code | `type: assistant` line, `message.usage` | `input_tokens` | `cache_read_input_tokens` | `cache_creation.ephemeral_5m_input_tokens` and `ephemeral_1h_input_tokens`; with no `cache_creation`, all of `cache_creation_input_tokens` is 5m | `output_tokens` (includes thinking) | `message.model`; `<synthetic>` skipped | line `timestamp` |
| Claude Cowork | same as Claude Code; every JSONL file of a Cowork session merges into it | same | same | same | same | same | same |
| Codex, newer | `type: token_usage_record`, `payload.usage` | `max(0, input_tokens - cached_input_tokens - cache_write_input_tokens)` | `cached_input_tokens` | `cache_write_input_tokens` | `output_tokens` (includes reasoning) | `payload.model`, else the latest `turn_context.model`, else `unknown` | line `timestamp` |
| Codex, older | `event_msg` with `payload.type: token_count`: deltas of `info.total_token_usage` | same fields | same | same | same | latest `turn_context.model` | line `timestamp` |
| Copilot, newer | `session.usage_record`, `data.usage` | `max(0, inputTokens - cacheReadTokens - cacheWriteTokens)` | `cacheReadTokens` | `cacheWriteTokens` | `outputTokens` | `usage.model` | event `timestamp` |
| Copilot, older | the LAST `session.shutdown`, `data.modelMetrics[<model>].usage`: cumulative session totals per model | same as above | same | same | same | the `modelMetrics` key | shutdown `timestamp` |
| OpenCode | assistant message `tokens` | `input` | `cache.read` | `cache.write` | `output + reasoning` (reasoning is a separate field here) | `modelID` | `time.created` (ms) |

Claude Code and Cowork are the only sources that fill the 1h bucket. If the 5m and 1h
figures under `cache_creation` add up to less than `cache_creation_input_tokens`, the
remainder is counted as 5m.

Calls whose five buckets are all zero are ignored. Negative or non-numeric counts count as
zero.

## Per-source notes

### Claude Code

- One JSONL file per session. Claude Code writes one line per content block, all carrying
  the same `(message.id, requestId)`, so a response appears on several lines with growing
  `output_tokens`. Responses are deduplicated on that pair and the LAST line wins (it holds
  the final output count). A line with no `message.id` is counted on its own.
- Responses are deduplicated across ALL Claude files, not per file. A forked or resumed
  session copies earlier responses into its new file with the same ids and timestamps; each
  response counts once, credited to the session with the earliest first event among the
  files actually scanned, so session rows add up to the total. Copies keep their original
  timestamps, so the window cut drops pre-window copies. If the original file is not among
  the scanned files, the fork gets the credit.
- Subagent tokens roll into the parent session's row: files under
  `<encoded-path>/<session-id>/subagents/**/*.jsonl`, and any inline `isSidechain: true`
  assistant lines in the parent file (older layout).
- Summary, first available: the user-set title, a `type: custom-title` line (`customTitle`),
  then the AI-generated title, a `type: ai-title` line (`aiTitle`), then the first real user
  prompt. The last title line of each kind wins. A prompt must not be `isMeta`,
  `isCompactSummary`, `isSidechain` or a tool result, and must not start with `<` (injected
  command and caveat wrappers).
- Project: basename of the first `cwd` found in the session.
- Models: `<synthetic>` entries and assistant lines without `usage` or `model` are skipped.

### Claude Cowork

- Claude desktop's local agent mode. Layout per session under the root:
  `<account-id>/<workspace-id>/local_<session-id>.json` (metadata) plus a sibling dir
  `local_<session-id>/`.
- Metadata JSON: `sessionId`, `title`, `createdAt` (epoch ms). An unreadable metadata file is
  a source error (its session is not counted).
- Transcripts: `local_<session-id>/.claude/projects/**/*.jsonl`. Cowork runs Claude Code
  under the hood, so they are parsed with the Claude Code rules above and merged into the one
  Cowork session (subagent files included).
- Summary: the metadata `title`, else the first prompt. Project: the metadata `title`, else
  the `cwd` basename. Start: the first transcript event, else `createdAt`.

### Codex

- One `rollout-*.jsonl` (or `.jsonl.zst`) per thread, in `sessions/` and `archived_sessions/`.
  The same thread in several files (live vs archived, plain vs compressed) is read once:
  the uncompressed file wins, then the larger one.
- **Compressed rollouts**: `.jsonl.zst` files are read with Python 3.14's `compression.zstd`
  or the `zstd` binary on PATH. With neither, or when the stream is corrupt, the file is
  skipped and a visible source error names it (`sources.codex.errors`); those sessions are
  not in the totals.
- `type: session_meta` gives `id`, `cwd`, `timestamp` and, for child threads,
  `parent_thread_id`. `type: turn_context` carries the model. Most `token_usage_record`
  lines have no `payload.model`, so the latest `turn_context.model` is used.
- **Counters (token counting rules)**:
  - When a rollout has `token_usage_record` lines, their sum is authoritative and the
    cumulative `token_count` counters are ignored. Records are deduplicated on `response_id`.
  - In a `token_count`-only rollout, a top-level session bills the deltas of the cumulative
    counter starting from 0. A child thread treats its first counter as an inherited
    baseline and bills only later deltas. A counter that goes down is a reset: the new value
    becomes the baseline.
  - Each baseline or reset adds a `warnings` entry naming the session, because some
    billable work may sit inside the baseline.
- **Subagents**: a rollout whose `session_meta` has `parent_thread_id` rolls into its
  parent thread's row. A child whose parent is not among the scanned rollouts gets its own
  row.
- **Unverified assumption**: `input_tokens` is assumed to include `cached_input_tokens` and
  `cache_write_input_tokens`, as Copilot's does, so fresh input is `input - cached -
  cache_write`, clamped at zero. No local log has had a nonzero `cache_write_input_tokens`
  to confirm the second half. Whenever a session does, a `warnings` entry says the split is
  an assumption.
- Summary: `session_index.jsonl` `thread_name` for the session id (the last entry wins),
  else the first user message (skipping text that starts with `<`, `# AGENTS.md` or
  `AGENTS.md instructions`). Project: basename of the session `cwd`.

### Copilot

- The `session-state/` store is shared by Copilot CLI, VS Code agent sessions and JetBrains
  sessions backed by the CLI. `workspace.yaml` `client_name` (read as a single-line
  `key: value`; the file is not parsed as YAML) says which client wrote the session.
- **Tool label** from `client_name`: `vscode-agent-host` becomes `Copilot VS Code`,
  `github/cli` becomes `Copilot CLI`, anything else becomes `Copilot (<client_name>)`, and a
  session with no `client_name` is labelled `Copilot`.
- **Newer builds** write `session.usage_record` events; each is one model call. `inputTokens`
  includes cache reads and writes (for one real session: 1,631,635 input tokens = 48 fresh +
  1,542,301 read + 89,286 write), hence the subtraction. The sum of a session's
  `usage_record`s equals its `session.shutdown` totals.
- **Older builds** (e.g. 1.0.83) have no per-call records. Only the LAST `session.shutdown`
  event is used, with `modelMetrics[<model>].usage`: cumulative totals per model. A resumed
  session has several shutdown events and they are never summed. A session with neither
  `usage_record`s nor a `modelMetrics` shutdown has no tokens and is dropped. A session that
  has `usage_record`s never also uses its shutdown totals.
- **Cumulative-only sessions and the window**: cumulative totals cannot be split by time.
  Such a session counts only when its `session.start` is inside the window. Otherwise it is
  left out of every total and reported under `coverage.cumulative_only_excluded` (session
  count and tokens) in the JSON and on the report.
- Summary: `~/.copilot/session-store.db` `sessions.summary` for the session id (an unreadable
  store is a source error with `affects: summaries`; totals are unaffected), else the first
  `user.message` `content` that does not start with `<`. Project: basename of the
  `session.start` `data.context.cwd`.

### OpenCode

- Newer builds: `opencode.db` tables `session` (`id`, `parent_id`, `directory`, `title`,
  `time_created`), `message` (`session_id`, `data` JSON, `time_created`) and `part`. Older
  builds: `storage/session/**/ses_*.json`, `storage/message/<session-id>/*.json`,
  `storage/part/<message-id>/*.json`. The database is read first; a session found in both is
  counted once, from the database.
- Only assistant messages with a `tokens` object and a `modelID` count. `output` and
  `reasoning` are summed into the output bucket; `cache.write` goes to the 5m bucket.
- Sessions with a `parent_id` are subagent sessions: their tokens roll up into the root
  session.
- Summary: the session `title`, else the first user text part. Project: basename of the
  session `directory`.

## Shared rules

- **Window**: `since = now - days`. Files are prefiltered by mtime (OpenCode's database by
  message `time_created`). Then only calls whose own timestamp is at or after `since` are
  counted, so a 30-day total covers 30 days even when a session started earlier. A session
  appears if it has at least one in-window call with nonzero tokens. Cumulative-only Copilot
  sessions follow the rule above.
- **One row per top-level session**, deduplicated by `(tool, session id)`. Row date and time
  are the session's first event, in local time. Summaries are single lines trimmed to 120
  characters.
- **Reading is read-only**: nothing under the agents' own directories is ever written.
  SQLite stores are opened with `immutable=1` when there is no pending WAL (no `-wal` file, or
  an empty one). Otherwise the db and its `-wal` are copied to a private temp dir, the copy is
  read, and the temp dir is removed.
- **Failures are visible**: a store that cannot be read (including an adapter that crashes)
  adds `{path, error, affects}` to `sources.<tool>.errors` in the stdout JSON, with a `count`
  when many files fail the same way, and the report shows a notice naming it. Malformed
  JSON lines are skipped silently.
- **Exit codes**: 0 ok, 2 no sessions with token counts (the JSON carries `error`), 1 usage
  or write error.
- **Output permissions**: the data dir is created 0700 and every output file is written
  0600 through a temp file and an atomic rename. On Windows the chmod is best-effort.

## Known limit: Claude Code figures are a lower bound

Claude Code transcripts carry slightly fewer tokens than Claude Code's own internal usage
totals. On a real 30-day sample the transcripts held about 95% of the cache-read tokens, about
97% of the cache-write tokens and about 99% of the output tokens, and some helper-model side
calls never appear in transcripts at all. So every Claude Code (and Cowork) figure here is a
lower bound, not a match for the tool's own totals. The other tools' sources have no known gap.

## Not supported

These tools do not record token counts in their local logs, so they are left out rather than
estimated:

- Cursor (the token fields exist but are always zero)
- Kiro
- Antigravity
- Classic Copilot for JetBrains (Xodus / Nitrite stores); sessions backed by the Copilot CLI
  are covered through `session-state/`
- The old Copilot VS Code `chatSessions/` format

The tools' own cost figures (Claude Code's cost state, Copilot AIU and premium requests,
OpenCode's `cost`) are ignored too: they reflect other price lists, and this skill prices
tokens from the user's own sheet.
