# agent-cost: design

Status: approved by the user 2026-12-08 (this revision including "Calls made after the builder check"); amended after the plan's spec review, see "Amendments from the spec review" (author calls, reported to the user)
Date: 2026-12-08

## Intent

- A new self-contained skill, `agent-cost`, that answers "what would my local agent sessions have cost at API prices?"
- Input: one optional day window (default 30, like `agent-insights`).
- Output: an HTML report with one row per session: date/time, summary, input and output tokens, cost.
- Prices come from a CSV the user keeps in their home directory and edits by hand (e.g. a team price sheet with per-model input/output rates per 1M tokens).
- Why: the user didn't say more than the request. The inferred use is seeing real usage priced at the rates in their own price sheet.

## Goals

- Exact token counts only, read from logs that record them. No estimates of token counts.
- Every supported tool on one report, one row per session.
- Prices fully under the user's control, in a file they can paste a table into.
- Where a price is missing (cache rates), use a fixed, stated percentage, and say on the report which rows used it.

## Non-goals

- Tools that don't record tokens: Cursor (fields exist, always zero), Kiro, Antigravity, classic Copilot JetBrains (Xodus/Nitrite), the old Copilot VS Code `chatSessions/` format. Dropped by the user's decision.
- LLM-written summaries (user picked log-derived summaries).
- The tools' own cost figures (Claude Code `cost-state.totalCostUSD`, Copilot AIU / premium requests, OpenCode `cost`). They reflect other price lists; ignored.
- Currency conversion, budgets, alerts, CSV export of the report.
- Any change to `agent-insights`.

## Anti-goals (failure even if it "works")

- A number on the report that was guessed rather than read from a log or the price file, without being marked.
- The skill or the agent changing prices the user set, or inventing prices.
- Internal prices, client names or colleague names landing in this public repo (the shipped example rows use placeholder names and prices).
- Session data leaving the machine.

## Constraints

- Self-contained: everything the skill needs lives under `agent-cost/` (SKILL.md, scripts, references, tests, evals). No imports from `agent-insights`.
- Python 3 standard library only (repo rule). No YAML parser available: don't parse YAML beyond single-line `key: value`.
- Runs on macOS, Linux, Windows. Claude Code, Codex and Copilot are rooted in the home dir. Cowork paths per OS, and OpenCode's Windows `%LOCALAPPDATA%` / `%APPDATA%` variants, as in `agent-insights` (`_claude_cowork_roots`, `_opencode_bases`); env vars only when scanning the real home.
- Repo bookkeeping on adding a skill: `versions.json`, `.claude-plugin/marketplace.json` (skills array + count in description), `skills.sh.json` (Measure grouping, next to `agent-insights`), `README.md` catalogue (Measure), skill count in `CLAUDE.md`.

## Approaches

1. **Standalone skill with its own stdlib script (picked).** New `agent-cost/` dir, one script that scans, reads tokens, prices and renders. Scanner code adapted from `agent-insights` where useful. Cost: some overlap with `agent-insights` that can drift; small, because token reading is new code and only five sources are kept.
2. Add token reading to `agent-insights` and call its script. Rejected: breaks the self-contained requirement.
3. Agent reads logs itself, no script. Rejected: can't produce exact numbers across ~700 sessions per month.

Other decisions made with the user:
- Summary source: from the logs (titles, else first prompt). Not LLM-written.
- Price file format: CSV.

## Design

### Invocation

- `/agent-cost [days]`. SKILL.md normalizes the argument before running the script, as `agent-insights` does: clamp to 1..365 and tell the user; non-numeric → tell the user, use 30. Always state the window actually analyzed.
- One script command does everything (no LLM step in the pipeline):
  `python3 <SKILL_DIR>/scripts/agent_cost.py report --days N [--home DIR] [--data-dir DIR] [--pricing FILE]`
  - `--home`: scan this home instead of the real one (fixtures/evals). Env vars like `%APPDATA%` only consulted when scanning the real home.
  - `--data-dir`: default `~/.agent-cost/`.
  - `--pricing`: default `<data-dir>/pricing.csv`.

### Supported sources and token mapping

Every source is normalized to five buckets per model call: **fresh input**, **cache read**, **cache write 5m**, **cache write 1h**, **output**. Tools disagree on what "input" means, so the mapping is explicit. "Cache write" in the table goes to the 5m bucket unless the log splits it (only Claude Code / Cowork do: `usage.cache_creation.ephemeral_5m_input_tokens` / `ephemeral_1h_input_tokens`; when `cache_creation` is absent, all of `cache_creation_input_tokens` is 5m).

| Source | Where | Record used | Fresh input | Cache read | Cache write | Output | Model | Time |
|---|---|---|---|---|---|---|---|---|
| Claude Code | `~/.claude/projects/<enc>/<sid>.jsonl` | `type: assistant` → `message.usage` | `input_tokens` | `cache_read_input_tokens` | `cache_creation_input_tokens` | `output_tokens` (includes thinking) | `message.model`, skip `<synthetic>` | line `timestamp` |
| Claude Cowork | `local_<sid>/.claude/projects/<enc>/*.jsonl` under the Cowork root | same as Claude Code; all JSONL files of one Cowork session merge into it | | | | | | |
| Codex (newer) | `~/.codex/sessions/**/rollout-*.jsonl` + `archived_sessions/` | `type: token_usage_record` → `payload.usage` | `max(0, input_tokens − cached_input_tokens − cache_write_input_tokens)` | `cached_input_tokens` | `cache_write_input_tokens` | `output_tokens` (includes reasoning) | `payload.model`, else latest `turn_context.model` (93% of local records have no `payload.model`) | line `timestamp` |
| Codex (older) | same | `event_msg` `token_count`: deltas of `info.total_token_usage` | same fields | | | | latest `turn_context.model` | line `timestamp` |
| Copilot (newer) | `~/.copilot/session-state/<sid>/events.jsonl` | `session.usage_record` → `data.usage` | `inputTokens − cacheReadTokens − cacheWriteTokens` | `cacheReadTokens` | `cacheWriteTokens` | `outputTokens` | `usage.model` | event `timestamp` |
| Copilot (older, e.g. 1.0.83) | same | no per-call records: the **last** `session.shutdown` → `data.modelMetrics[<model>].usage` (cumulative session totals per model; a resumed session has several shutdown events, don't sum them) | same as above | | | | map key | shutdown `timestamp` |
| OpenCode | `~/.local/share/opencode/opencode.db` (`message.data`), older `storage/message/**.json` | assistant message `tokens` | `input` | `cache.read` | `cache.write` | `output + reasoning` (reasoning is separate here) | `modelID` | `time.created` (ms) |

Verified on real logs (2026-12-08):
- Claude Code writes one line per content block with the same `(message.id, requestId)`: 1,681 assistant lines held 879 unique responses in one session. Dedupe on that pair, keeping the **last** line (final `output_tokens`).
- Forked/resumed Claude sessions copy earlier responses into the new file with the same `(message.id, requestId)` and timestamps (4 local pairs, 229 shared responses, ~1.1% of tokens). Dedupe responses across **all** Claude files, not per file; the copy is credited to the session with the earliest first event, so rows add up to the total.
- 90% of local Claude cache-write tokens are 1-hour writes (86.3M of 95.9M in 30 days), which list prices bill at 2x input vs 1.25x for 5-minute writes. Hence the separate 1h bucket.
- Copilot `inputTokens` includes cache: 1,631,635 = 48 fresh + 1,542,301 read + 89,286 write. Sum of a session's `usage_record`s equalled the `session.shutdown` totals exactly.
- Codex: when `token_usage_record` lines exist, sum of `last_token_usage` equalled the final `total_token_usage`. Use `token_usage_record` when present (dedupe on `response_id`), else `token_count` deltas; never both for one session.
- Codex `cache_write_input_tokens` was never nonzero locally, so whether `input_tokens` includes it is unverified. The `max(0, …)` subtraction assumes it does (as Copilot's does); confirm with a real log or note the assumption in `references/data-sources.md`.
- Copilot sessions run from VS Code use the same `session-state/` store; `workspace.yaml` `client_name` says which client (`github/cli`, `vscode-agent-host`, `github/acp`, others). JetBrains sessions backed by Copilot CLI land here too.
- 24 of 68 local Copilot sessions have no `usage_record` (older builds); most of those have `modelMetrics` in `session.shutdown`. A session with neither has no tokens and is dropped.

### Sessions, subagents, dedupe, window

- One row per top-level session. **Subagent tokens roll into the parent row**:
  - Claude Code / Cowork: `<enc>/<sid>/subagents/agent-*.jsonl` (lines carry `isSidechain: true` and the parent `sessionId`). Also count any inline `isSidechain: true` lines in the parent file (older layout).
  - OpenCode: sessions with `parent_id` roll into their root session.
  - Copilot: all `usage_record`s in a session's `events.jsonl` belong to that session.
  - Codex: rollouts whose `session_meta` has `parent_thread_id` (their `source` is `{subagent: ...}`; 6 such rollouts locally) roll into the parent thread's row.
- Dedupe sessions by `(tool, session id)` (e.g. Codex `sessions/` vs `archived_sessions/`). Claude responses are also deduped across files (see Verified).
- Window: `since = now − days`. Prefilter files by mtime ≥ since. Count only calls whose timestamp ≥ since, so a 30-day total covers 30 days even when a session started earlier. A session appears if it has at least one in-window call with nonzero tokens.
- Row date/time: the session's first event, shown in local time.

### Summary and project (log-derived, no LLM)

One line, trimmed to ~120 chars. First available wins:
- Claude Code: a user-set title line if present (builder to confirm the line type), else the last `ai-title` (`aiTitle`), else the first real user prompt (skip `isMeta`, skip text starting with `<`).
- Cowork: metadata JSON `title`, else first prompt.
- Codex: `~/.codex/session_index.jsonl` `thread_name` for the session id (last entry wins), else first `user_message`.
- Copilot: `~/.copilot/session-store.db` `sessions.summary` (open read-only, copy on lock like `agent-insights`), else first `user.message` `content` not starting with `<`. Don't parse `workspace.yaml` names (YAML block scalars).
- OpenCode: session `title`, else first user text part.
- Project: basename of the session cwd (Claude `cwd`, Codex `session_meta.cwd`, Copilot `session.start` context cwd, OpenCode `directory`; Cowork `title`).
- Tool label: `Claude Code`, `Cowork`, `Codex`, `OpenCode`, and Copilot by client: `vscode-agent-host` → `Copilot VS Code`, `github/cli` → `Copilot CLI`, anything else → `Copilot (<client_name>)`. Read `client_name` as a single-line `key: value` from `workspace.yaml`.

### Price file

- Path `~/.agent-cost/pricing.csv`. Columns (header names matched case-insensitively, extra columns ignored):
  `model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m,cache_write_1h_per_1m,remarks`
  (`cache_write_per_1m` = 5-minute writes, and the rate for tools that don't split writes.)
- Parsing: `utf-8-sig` (Excel BOM). Numbers tolerate `$`, thousands commas, spaces. Blank cell = not set. Unparsable cell → stderr warning, treated as not set. Rows with blank `model` skipped.
- A model is **priced** when both `input_per_1m` and `output_per_1m` are set.
- Cache fallback when a cache column is blank: cache read = 10% of input price, cache write 5m = 125%, cache write 1h = 200%. One common set of percentages, as the user asked; per-model cache columns override them (real ratios vary by model, e.g. some models bill cache reads at 5%). Constants in the script, printed on the report.
- Matching: normalize both sides: lowercase; drop any provider prefix up to the last `/`; drop a bracketed suffix like `[1m]`; replace runs of non-alphanumerics with `-`; trim `-`. So `GPT 6.1 Sol` = `gpt-6.1-sol`, `claude-sonnet-5.5` = `claude-sonnet-5-5`. Exact match; if none, retry with a trailing `-YYYYMMDD` removed. No prefix/fuzzy matching. Aliases = extra rows with the same prices. Two rows with the same key: last wins, warn.
- First run: if the file doesn't exist, create it with the header and one row per distinct model seen in the window (sorted, prices blank), and report that it was created. **The script never modifies an existing price file.**
- The agent may edit `pricing.csv` only on the user's request: fill cells with numbers the user gives (typed or pasted), or add blank rows for newly seen models. If the user explicitly asks for public list prices, the agent may look them up and must put the source and date in `remarks`. It never fills prices on its own initiative.
- The repo ships no real prices. A documented example lives in `references/pricing.md` with placeholder model names and numbers.

### Cost

Per model bucket:

```
cost = (fresh × in + cache_read × cr + cache_write_5m × cw + cache_write_1h × cw1h + output × out) / 1,000,000
cr   = cache_read_per_1m     or in × 0.10
cw   = cache_write_per_1m    or in × 1.25
cw1h = cache_write_1h_per_1m or in × 2.00
```

- Session cost = sum over its models. Unpriced models contribute no cost; their tokens are tallied separately.
- Row states: priced; **partial** (some tokens on unpriced models: show priced cost + unpriced token count + model names); **no price** (all unpriced). A marker on rows where a cache fallback rate was applied to nonzero cache tokens.
- Currency symbol: `$` (the sheet's own currency; no conversion).

### Outputs

- HTML report at `<data-dir>/report-YYYY-MM-DD_<days>-days.html`, file mode 0600 (summaries contain prompt text). Self-contained (inline CSS/JS, no network), light/dark.
  - Header: title, window (dates + days), generated time, skill version, price file path.
  - Totals: total cost, sessions, input tokens (fresh + cache read + both cache writes), output tokens, unpriced tokens.
  - Breakdown by tool and by model: sessions, input, output, cost.
  - Session table, newest first: date/time, tool, project, summary, model(s), input (with the fresh / cache read / cache write split visible), output, cost, state markers.
  - Assumptions: the cache fallback rates and which models used them; unpriced models with token counts; what "input" means.
  - Visual design: done with `interface-kit` guidance after the functional build.
- Stdout JSON for the agent: `runtime` (see SKILL.md flow), `window_days`, `since`, `sources` (per tool: sessions, detected path), `sessions`, `tokens` (the five buckets), `total_cost`, `by_tool`, `by_model`, `unpriced_models` (name → tokens), `fallback_models`, `pricing_file` (`path`, `created`), `report_path`.
- Zero sessions with tokens across all sources: exit 2, stdout JSON with `error` naming every source path checked. No report.
- Adapter crash: stderr warning, continue with other sources (as `agent-insights`). Malformed lines skipped.

### SKILL.md flow

1. Normalize the day argument (see Invocation).
2. Run `report --days N`. The output's `runtime` comes from a trimmed port of `agent-insights`' sandbox detection (`detect_runtime`). If `runtime.sandboxed` is true (e.g. inside Claude Cowork, which can't see the host's logs), don't present the report as complete: tell the user the host logs aren't reachable from here and to run `/agent-cost` from a non-sandboxed agent (e.g. Claude Code in a terminal), unless they explicitly want only what the sandbox can see. Exit 2 inside a sandbox: relay that cause instead of the generic no-sessions message.
3. Exit 2: reply with the `error` verbatim, the window, and that no report was produced. Stop. Never write session logs or run fixture generators to get past an empty scan (same ground rule as `agent-insights`).
4. If `pricing_file.created`: tell the user the path, list the models that need prices, and that costs show as "no price" until filled; offer to re-run.
5. Otherwise tell the user: one stats line (sessions · total cost · input/output tokens · window dates), cost by tool and top models, unpriced models, fallback rates used, the report path (`open <path>`).

### Skill layout

```
agent-cost/
  SKILL.md                 # frontmatter: name, description (trigger text), metadata.version 1.0.0
  README.md
  scripts/agent_cost.py
  references/data-sources.md   # the token mapping table above, per-source notes
  references/pricing.md        # price file format, matching rules, fallback rates, placeholder example
  tests/make_fixtures.py       # synthetic home, timestamps relative to now
  tests/test_agent_cost.py     # plain asserts, prints ok
  evals/eval.yaml, evals/cases/*.yaml, evals/fixtures/...
```

### Tests and evals

- `tests/make_fixtures.py` builds a synthetic home covering: each source; Claude duplicate lines; Claude 5m and 1h cache writes; a forked Claude session sharing responses with its original; a Claude subagent file; a Codex child thread (`parent_thread_id`); a Codex `token_usage_record` without `model`; a Copilot session with two `session.shutdown` events; OpenCode child session; old Copilot (shutdown-only) and new Copilot (`usage_record`) sessions with `client_name` variants; Codex with `token_usage_record` and an older one with `token_count` only; a session straddling the window edge; a model with no price row; a model with cache columns set.
- `tests/test_agent_cost.py` (no test runner, plain asserts): name normalization; CSV parsing (BOM, `$`, commas, blanks, bad cells); cost formula incl. fallbacks; per-source bucket totals on the fixture home match hand-computed values; dedupe (incl. across forked Claude files); subagent rollup; window cut; first-run price file creation; existing file never rewritten; exit 2 on empty home.
- `evals/`: follow `agent-insights/evals` (seed the home at run time so it doesn't age out; deterministic judges; `CLAUDE_CONFIG_DIR: .eval-claude-config`). Cases: end-to-end fixture report (judge checks report file + totals in the reply); sandboxed runtime halts; empty home stops; window clamp; non-numeric window; first run creates the price file and the reply lists models needing prices. Header comment maps each SKILL.md behavior to its case.

## Left to the builder

- Internal structure of `agent_cost.py` and what to adapt from `agent-insights` (e.g. `open_sqlite_ro`, `iter_jsonl`, Cowork root discovery).
- Claude Code user-set title line type. Confirm with real logs, document in `references/data-sources.md`.
- HTML layout details and table interactions (sorting, sticky header), guided by `interface-kit`.
- Exact eval case wording and judge implementation.
- README and SKILL.md `description` trigger text.

## Calls made after the builder check

Settled by the author, not the user; listed so they can be checked:
- Separate 1-hour cache-write bucket and optional `cache_write_1h_per_1m` column, fallback 200% of input.
- Cache read fallback stays one common 10% (the user asked for a common percentage); per-model columns override.
- The agent may edit `pricing.csv` only on request; public list prices only when explicitly asked, source and date noted.
- Sandbox detection ported from `agent-insights`, so a Cowork run doesn't produce a report that looks complete but isn't.
- Responses copied into forked/resumed Claude sessions are credited to the original session.

## Amendments from the spec review

An independent review of the build plan found gaps that would let a complete-looking report rest on incomplete data. These rules override anything above that conflicts.

- **A1 Old Copilot (shutdown-only) and the window.** Its totals are cumulative, so they can't be split by time. Count such a session only when its `session.start` is inside the window. Otherwise leave it out of every total and report it under `coverage.cumulative_only_excluded` (session count + tokens) in the JSON and on the report's assumptions section.
- **A2 Codex counters.** When a rollout has `token_usage_record`s, their sum is authoritative and cumulative counters are ignored. In `token_count`-only rollouts: a top-level session bills deltas from 0; a child thread (`parent_thread_id`) treats its first counter as an inherited baseline and bills only later deltas; a counter that decreases is a reset, and the new value becomes the baseline. A child whose parent isn't among the scanned sessions gets its own row. If `input − cached − cache_write` would be negative, clamp to 0. Add a JSON `warnings` entry naming the session whenever a Codex session has nonzero `cache_write_input_tokens` (the input split is unverified), whenever a child's first counter is treated as a baseline, and whenever a counter reset is seen (in both cases some billable work may sit inside the baseline).
- **A2b Claude forks and the mtime prefilter.** Copied responses keep the original timestamps, so the call-timestamp window already drops pre-window copies. A copy with an in-window timestamp means the original file was written in-window too, so the mtime prefilter keeps it. Credit goes to the earliest session among the files actually scanned; if the original isn't scanned (e.g. its mtime was altered), the fork gets the credit. Either way a response counts once.
- **A3 Detect before anything is written.** Add a `detect` subcommand (port of `agent-insights` `detect_runtime`) that prints the runtime JSON and writes nothing. SKILL.md runs `detect` first and stops when `sandboxed` is true unless the user explicitly wants only what the sandbox sees; only then does it run `report`. `report` still includes `runtime` in its JSON.
- **A3b Source failures are visible.** An adapter that crashes or can't read a store adds `{path, error}` to `sources[<tool>].errors` in the JSON (also in the exit-2 JSON), and the report shows a notice naming the store whose data the totals exclude (a tool can have several stores, e.g. OpenCode db + JSON storage). Never only a stderr line.
- **A4 Price matching and values.**
  - Match order, first hit wins: (1) full normalized name, provider prefix kept; (2) the same with a trailing `-YYYYMMDD` removed; (3) prefix stripped; (4) prefix and date stripped. Rows are keyed the same way, so `azure/gpt-6-sol-20261208` finds an undated `azure/gpt-6-sol` row before any generic one. In steps 3-4, if the key maps to several sheet rows with different prices (e.g. a bare `gpt-6-sol` in the log vs `azure/…` and `openai/…` rows), the model is unpriced and a `warnings` entry says it was ambiguous.
  - Two rows with the same key and different prices: warning in JSON `warnings`; last row wins.
  - `0` is a price (a supplied zero cache rate overrides the fallback); blank means unset. Negative, NaN and infinite values are unparsable (warning, treated as unset).
  - First-run creation uses exclusive create, so a sheet created in the meantime is never overwritten.
  - Labels: a total with some unpriced tokens is shown as "priced subtotal"; with none priced, "no price". Same wording in the report and in what SKILL.md tells the user.
  - "One common percentage" means the same fallback rates for every model; there is one per cache bucket (10% read, 125% 5m write, 200% 1h write).
- **A5 Report safety.** Every log-derived string (summaries are raw prompt text) is HTML-escaped when inserted. Sorting JS reads cell text or data attributes and never builds HTML from log data. The template references no external resource (no remote `src`/`href`, `url(...)`, `@import`). The report and the sessions file are each written to a fresh temp file in the same directory created with `os.open(..., O_CREAT|O_EXCL, 0o600)`, then `os.replace`d onto the destination, so no existing file's permissions or a half-written file are ever exposed; on Windows the chmod is best-effort (documented in the README). A fixture summary containing markup (`<script>`, `<img src=...>`) must come out escaped.
- **A6 Per-session file.** `report` also writes `<data-dir>/sessions-YYYY-MM-DD_<days>-days.json` (mode 0600): one object per row with `tool`, `session_id`, `start`, `project`, `summary`, `models`, the five buckets, `cost`, `state` (`priced` / `partial` / `no price`) and `fallback_used`. The stdout JSON gives its path as `sessions_file`. Both files and the stdout JSON carry the same `run_id` (the generation timestamp), so a checker can tell they come from one scan. Tests and eval judges assert on it. The file holds raw prompt text: inspect it whole only on synthetic fixtures; a check against the real home prints only the target row's tool, model and buckets.
- **A7 Test and eval additions.** Fixtures add: a VS Code-client Copilot session with exactly the real-log shape and numbers of the verified run (fresh 48, cache read 1,542,301, cache write 89,286, output 20,245 over several `usage_record`s, plus a matching `session.shutdown`), as the durable version of the real-home check; an old Copilot session crossing the cutoff; a Codex child in `token_count`-only mode with a nonzero first counter; a summary containing markup; provider-prefixed price rows; a zero cache price; a negative price. Tests assert dollar amounts against a populated fixture price sheet. Eval judges get negative workspaces (wrong totals, missing report, modified `pricing.csv`, files written in the sandbox case). The sandbox eval case uses a sandbox that can see logs, and passes only if no report or price file was written.
- **Invocation names.** Standalone install: `/agent-cost`. Plugin install: `/ai-sdlc-skills:agent-cost`. The README shows both.

