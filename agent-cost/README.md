# agent-cost

An agent skill that answers one question: what would my local AI coding agent sessions have
cost at API prices? It scans the session logs your agents already keep on disk for the last N
days, reads the exact token counts they record, prices them from a CSV you maintain by hand,
and writes a self-contained HTML report with one row per session: date and time, summary,
input and output tokens, cost. A short summary lands in chat.

The prices are yours. The skill ships none; it creates a blank price sheet on the first run
and you fill it in (for example from a team price sheet with per-model input and output rates
per 1M tokens).

## Supported tools

Claude Code, Claude Cowork (desktop local agent mode), Codex, GitHub Copilot (CLI, VS Code
agent sessions, and JetBrains sessions backed by the Copilot CLI), OpenCode.

All sources are treated the same: if session logs exist they are processed, absent sources are
skipped silently. The skill only stops when zero sessions with token counts are found across
every source. Subagent tokens roll into the parent session's row, and responses copied into
forked Claude sessions are counted once.

### Not supported

These tools do not record token counts in their local logs. The skill reads exact counts and
never estimates them, so it leaves them out:

- Cursor (the token fields exist but are always zero)
- Kiro
- Antigravity
- Classic Copilot for JetBrains (Xodus / Nitrite stores)
- The old Copilot VS Code `chatSessions/` format

The tools' own cost figures (Claude Code's cost state, Copilot AIU and premium requests,
OpenCode's `cost`) are ignored as well, because they reflect other price lists. Currency
conversion, budgets, alerts and CSV export of the report are out of scope, and summaries come
from the logs (titles, else the first prompt), not from an LLM.

## Usage

Installed as a single skill:

```
/agent-cost          # last 30 days
/agent-cost 7        # last 7 days
/agent-cost 90       # last 90 days (clamped to 1..365)
```

Installed as a Claude Code plugin, the skill is namespaced:

```
/ai-sdlc-skills:agent-cost          # last 30 days
/ai-sdlc-skills:agent-cost 7        # last 7 days
```

Or describe the task ("what did my agent sessions cost this month at API prices?"). A
non-numeric argument falls back to 30 days, and the reply always states the window that was
actually analyzed.

The skill first checks whether it runs on the host or inside a sandboxed runtime such as
Claude Cowork, whose container does not mount your host's agent logs. In a sandbox it explains
this and points you at a non-sandboxed agent (for example Claude Code in a terminal) instead of
producing a report that looks complete but isn't.

## The price file

Prices live in `~/.agent-cost/pricing.csv`. On the first run the skill creates it with the
header and one blank row per model it saw, and tells you which models need prices. Until you
fill them in, costs show as "no price". Edit the file by hand, paste a table into it, or ask
the agent to fill in numbers you give it. The agent edits it only when you ask, and uses public
list prices only when you explicitly ask for them (with the source and date written into
`remarks`).

```
model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m,cache_write_1h_per_1m,remarks
example-large,10,30,,,,placeholder: cache columns blank so fallback rates apply
example-small,2,6,0.5,2.5,4,placeholder: every cache column set
vendor-a/example-large,10,30,,,,alias row for a provider-prefixed log name
```

- A model is priced when both `input_per_1m` and `output_per_1m` are set. Blank cells mean
  "not set"; `0` is a price.
- A blank cache column falls back to a fixed share of the input price, the same for every
  model: cache read 10%, 5-minute cache write 125%, 1-hour cache write 200%. A number in the
  sheet always overrides it. Rows that used a fallback are marked on the report, and the
  report lists which models used one.
- Model names are matched after normalizing case, punctuation, a provider prefix and a
  trailing `-YYYYMMDD` date, in a fixed four-step order. A name that matches several rows with
  different prices is left unpriced and flagged. See
  [references/pricing.md](references/pricing.md) for the columns, number parsing, match order
  and a worked example.
- A report total that includes unpriced tokens is labelled "priced subtotal"; a total with no
  priced tokens shows "no price". Models without a price are listed with their token counts.
- The script never modifies an existing price file.

## How it works

1. **Detect runtime** (`scripts/agent_cost.py detect`): reports host versus sandbox and which
   sources are reachable. Writes nothing.
2. **Report** (`scripts/agent_cost.py report --days N`): a Python 3 stdlib-only script finds
   the logs, reads the tokens per model call into five buckets (fresh input, cache read,
   cache write 5m, cache write 1h, output), deduplicates and rolls subagents into their
   sessions, applies the window by each call's own timestamp, prices every bucket from the
   price file, writes the HTML report and a per-session JSON file, and prints a JSON summary.
   There is no LLM step in the pipeline, so the numbers are deterministic.
3. **Reply**: the agent tells you the stats line (sessions, total cost, input and output
   tokens, window dates), cost by tool and top models, unpriced models, any fallback cache
   rates used, coverage exclusions, source errors and warnings, and the report path.

The token mapping per tool and the parsing caveats are in
[references/data-sources.md](references/data-sources.md). Codex rollouts can be
zstd-compressed (`rollout-*.jsonl.zst`); they are read with Python 3.14's `compression.zstd`
or the `zstd` binary, and otherwise show up as a visible source error instead of being
silently dropped.

Run the script directly:

```
python3 agent-cost/scripts/agent_cost.py detect [--home DIR]
python3 agent-cost/scripts/agent_cost.py report --days 30 [--home DIR] [--data-dir DIR] [--pricing FILE]
```

`--home` scans another home directory (fixtures and tests), `--data-dir` moves the outputs
(default `~/.agent-cost/`) and `--pricing` points at another price file (default
`<data-dir>/pricing.csv`). Exit codes: 0 ok, 2 no sessions with token counts (the JSON on
stdout carries an `error`), 1 usage error.

## Outputs

Everything goes into `~/.agent-cost/`:

| File | Contents |
|---|---|
| `report-YYYY-MM-DD_<days>-days.html` | The report: window, totals, breakdown by tool and by model, a sortable session table (newest first), notices for unreadable stores, and an assumptions section listing the fallback rates, unpriced models and what "input" means. Self-contained: inline CSS and JS, no network, light and dark. |
| `sessions-YYYY-MM-DD_<days>-days.json` | One object per session row: tool, session id, start, project, summary, models, the five token buckets, cost, state (`priced`, `partial`, `no price`) and whether a fallback rate was used. |
| `pricing.csv` | Your price sheet; created on the first run only. |

`<days>` is the window analyzed, and the report and the sessions file carry the same run id,
so you can tell they come from one scan.

## Privacy

Everything runs locally. The script makes no network calls, and no session data leaves the
machine. Session logs and SQLite stores are only ever read (stores are opened `immutable` when
there is no pending write-ahead log, otherwise a temporary copy is read), so nothing under your
agents' own directories is written. The data dir is created private (0700) and every output
file is written 0600, because summaries are raw prompt text. On Windows the permission change
is best-effort. Every log-derived string is HTML-escaped in the report, which references no
external resource.

## Known limit: Claude Code figures are a lower bound

For Claude Code, transcripts carry slightly fewer tokens than Claude Code's own internal usage
totals. On a real 30-day sample they held about 95% of the cache-read tokens, about 97% of the
cache-write tokens and about 99% of the output tokens, and some helper-model side calls never
appear in transcripts at all. Treat Claude Code and Cowork figures as a lower bound; they will
not match the tool's own totals. See [references/data-sources.md](references/data-sources.md).

## Layout

```
agent-cost/
├── SKILL.md                    # skill definition (pipeline orchestration)
├── scripts/agent_cost.py       # detect / report (Python 3 stdlib only)
├── references/
│   ├── data-sources.md         # per-tool storage locations, token mapping, parsing notes
│   └── pricing.md              # price file columns, parsing, matching, fallback rates, example
├── evals/                      # eval suite (eval.yaml, cases/, fixtures/)
└── tests/
    ├── make_fixtures.py        # generates a synthetic home with logs for every source
    └── test_agent_cost.py      # plain-assert unit and fixture checks (prints ok)
```

## Design

Spec: `docs/superpowers/specs/2026-12-08-agent-cost-design.md` (repo root).
