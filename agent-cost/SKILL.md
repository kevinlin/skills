---
name: agent-cost
description: Report what locally stored AI coding agent sessions (Claude Code, Claude Cowork, Codex, GitHub Copilot, OpenCode) cost at API prices, using a price CSV the user keeps by hand, over the last N days, default 30. Use when the user invokes /agent-cost, asks what their agent sessions cost or would have cost at API prices, how much they spend or how many tokens they use across their coding agents, wants the cost per session, tool or model, or wants their agent usage priced against their own price sheet, even when they don't say "report".
permissions:
  - env
  - file_read
  - file_write
  - shell
metadata:
  version: 1.0.0
---

# agent-cost

Prices the user's local agent sessions at the API prices in a CSV they maintain, and
reports the result per session, tool and model. Token counts are read from the logs, never
estimated. Everything runs locally; no session data leaves the machine.

`SKILL_DIR` below means this skill's directory; `SCRIPT` means
`python3 <SKILL_DIR>/scripts/agent_cost.py`. Outputs live in `~/.agent-cost/` (override
with `--data-dir` on `report`); the price file is `<data-dir>/pricing.csv` (override with
`--pricing`). `--home DIR` on `detect` and `report` points at another home directory; use
it only when the user asks or for tests.

Invoked as `/agent-cost [days]`, or `/ai-sdlc-skills:agent-cost [days]` when installed as a
plugin.

## Ground rules

These hold at every step, including on runs that stop early:

1. **Analyze only the sessions that are already there.** Never write session logs, and
   never run a fixture or seed generator, including `<SKILL_DIR>/tests/make_fixtures.py`
   (a development helper for this skill's own parsers), to get past an empty scan. Do not
   offer it either. An empty home is a finding to report, not a problem to fix: stopping
   with a zero-session message is a complete, successful run of this skill.
2. **State the window you actually analyzed** (in days, after clamping) in whatever you
   tell the user: the final reply or a one-line stop.
3. **Every number comes from the `report` JSON.** Never estimate a token count, guess a
   price, or recompute a cost yourself.
4. **The price file is the user's.** Edit it only as the section "Editing the price file"
   allows, which means only on request.
5. **Do not paste session summaries into chat.** Summaries are raw prompt text, held in the
   report and in `sessions_file`. The final reply needs none, so do not open either file to
   fill it. If the user asks about one session, read only that row and give its tool,
   models, token buckets and cost.

## Arguments

One optional argument: number of days to analyze. Default 30. Normalize it yourself before
Step 1; the script accepts a wider range than this skill promises, so an unreported clamp
misstates the window:

- Outside 1..365: clamp to the nearest bound and tell the user the window actually
  analyzed (`500` becomes 365 days).
- Non-numeric, or not a whole number: tell the user it isn't a day count, then proceed
  with 30.

## Pipeline

### Step 0: Detect runtime

```bash
SCRIPT detect
```

Detects whether this skill runs on the host machine (where the user's agent logs live) or
inside a **sandboxed runtime** such as Claude Cowork, whose container does not mount the
host filesystem. It writes nothing. Read the JSON result:

- If `sandboxed` is `false`, continue to Step 1.
- If `sandboxed` is `true`, the host's agent logs are **not reachable** from here. Do
  **not** run `report`: it would be empty or cover only the sandbox's own session. Tell
  the user:
  - the detected `runtime` and `confidence`, and the `signals` that fired;
  - the `recommendation` verbatim (run `/agent-cost` from a non-sandboxed agent with direct
    host access, e.g. Claude Code in a terminal);
  - `reachable_sources` (what little, if anything, is visible from inside the sandbox).

  Then stop, unless the user explicitly asks to analyze only what the sandbox can see; only
  then continue to Step 1.

### Step 1: Report

```bash
SCRIPT report --days <N>
```

Scans every supported tool, reads the token counts the logs record, prices them from the
price file, writes the HTML report and a per-session JSON file into the data dir, and
prints a JSON summary on stdout. Exit codes:

- **0**: success; go to Step 2.
- **2**: no sessions with token counts in the window; see below.
- **1**: usage or write error. Tell the user the `error` from stdout (or the message on
  stderr) and the window, and stop. Do not retry with guessed flags.

On exit 2, reply with exactly these things: the `error` string verbatim (it names every
path checked), the window in days, and that no report was produced. Add any entries from
`sources.<tool>.errors` (path and error), because an unreadable store can be the reason
nothing was found. Nothing else: no further pipeline steps, no seeding the home, no offer
to seed it. If `runtime.sandboxed` is `true`, the cause is the sandboxed runtime: relay
`runtime.recommendation` in place of the generic no-sessions message.

### Step 2: First run

If `pricing_file.created` is `true`, the price file did not exist and the script just
created it at `pricing_file.path`: one row per model seen in the window, prices blank.
Every cost therefore shows as "no price". Tell the user:

- the path of the price file;
- the models that need prices (the keys of `by_model`, with their token counts);
- that costs stay "no price" until the sheet is filled in, and that you can fill it in
  from numbers they give you and re-run.

Then give the stats line, coverage exclusions, source errors, warnings and report path from
Step 3, and skip the cost breakdown, unpriced models and fallback rates (items 2 to 4).

### Step 3: Tell the user

Output, in this order. Every figure comes from the `report` JSON; the currency is whatever
the user's sheet uses, shown as `$`, with no conversion.

1. **Stats line**, in this shape:

   `N sessions · <cost> · <input> input / <output> output tokens · <first day> to today (<days> days)`

   - `N` is `sessions`; tokens are `tokens.input` and `tokens.output`; the first day is the
     date part of `since`; `<days>` is the window after clamping.
   - `<cost>` follows `total_cost_label`: `total` gives `$<total_cost>`; `priced subtotal`
     gives `$<total_cost> priced subtotal` (some tokens had no price); `no price` gives
     "no price" with no dollar figure.
2. **Cost by tool and top models.** One line per `by_tool` entry: sessions and cost. A tool
   with `unpriced_tokens` above zero shows its cost as "priced subtotal"; a tool whose
   `unpriced_tokens` equals its `input` plus `output` shows "no price" instead of a figure.
   Then the top five models by `cost` among the `by_model` entries with `priced: true`.
3. **Unpriced models**, when `unpriced_models` is not empty: each name with its token
   count, and that these models are missing from the price file or lack an input or output
   price, so their tokens add no cost. Offer to fill in prices from numbers the user gives.
4. **Fallback cache rates**, when `fallback_models` is not empty: name those models, with
   the buckets from `fallback_detail`, and state the percentages in `cache_fallback_rates`
   (cache read, 5-minute cache write and 1-hour cache write, each as a share of the input
   price). A blank cache price in the sheet used these rates instead of a number the user
   set.
5. **Coverage exclusions**, when `coverage.cumulative_only_excluded.sessions` is above
   zero: that many older Copilot sessions (with `tokens` tokens) record only cumulative
   totals and started before the window, so they are left out of every total.
6. **Source errors**, for every entry in `sources.<tool>.errors`: the tool, the `path` and
   the `error`, plus the effect. `affects: totals` means that store's sessions are NOT in
   the totals; `affects: summaries` means summaries are missing but totals are unaffected.
   If `count` is above 1, say how many files failed.
7. **Warnings**, one line for each entry in `warnings` (ambiguous or duplicate price rows,
   unparsable price cells, Codex baseline and reset notes). With more than five, group
   them by kind.
8. **The report path** (`report_path`), suggesting `open <report_path>` to view it.

Skip an item whose condition does not hold. Add nothing else.

## Editing the price file

`pricing.csv` is the user's file; the script never modifies an existing one, and neither do
you unless the user asks:

- Edit only on request. Never fill prices on your own initiative, including right after a
  first run or when models show up unpriced: offer, then wait.
- Fill cells with numbers the user gives you, typed or pasted. Map pasted columns to the
  sheet's header; values are per 1M tokens. Or add blank rows (model name only) for newly
  seen models.
- Use public list prices only when the user explicitly asks for them. Look them up, and
  put the source and the date in that row's `remarks` cell.
- Change only the cells asked for. Keep the header, every other row, and any extra
  columns. Never overwrite a price the user set unless they ask for that change, and never
  invent one.
- After an edit, offer to re-run so the report uses the new prices.

Column meanings, number parsing, match order and the example sheet are in
`<SKILL_DIR>/references/pricing.md`; read it when the user asks how a model was matched,
why one shows as unpriced, or how to lay out the sheet.

## Notes

- Claude Code and Cowork figures are a lower bound: transcripts carry slightly fewer tokens
  than Claude Code's own usage totals. Say so when the user compares these numbers with
  Claude Code's own figures. Details in `<SKILL_DIR>/references/data-sources.md`.
- Storage locations, the per-tool token mapping and parsing caveats:
  `<SKILL_DIR>/references/data-sources.md` (read when a source is missing or errored, or
  when the user asks what counts as input).
- Codex rollouts can be zstd-compressed (`.jsonl.zst`). They need Python 3.14+ or the
  `zstd` binary on PATH; otherwise the report shows a source error naming the file, and
  those sessions are not in the totals.
- Session logs and SQLite stores are only ever read; nothing in the agents' own
  directories is written. The data dir is created private (0700) and every output file is
  mode 0600.
- Requires Python 3 (stdlib only). If `python3` is unavailable, stop and tell the user.
