# agent-cost price file

The skill prices tokens from a CSV the user keeps by hand. The repo ships no real prices; the
example below uses placeholder model names and made-up round numbers.

Default path: `~/.agent-cost/pricing.csv` (that is `<data-dir>/pricing.csv`; `--data-dir`
moves it, `--pricing FILE` points at any other file). The path in use is `pricing_file.path`
in the `report` JSON and in the report header.

## Columns

```
model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m,cache_write_1h_per_1m,remarks
```

| Column | Meaning |
|---|---|
| `model` | Model name as the sheet's owner writes it. Matched against the model names in the logs (see Matching). |
| `input_per_1m` | Price per 1,000,000 fresh input tokens. |
| `output_per_1m` | Price per 1,000,000 output tokens (thinking / reasoning tokens included). |
| `cache_read_per_1m` | Price per 1,000,000 cache-read tokens. Blank means use the fallback. |
| `cache_write_per_1m` | Price per 1,000,000 5-minute cache-write tokens, and the rate for tools whose logs do not split cache writes (every tool except Claude Code and Cowork). Blank means use the fallback. |
| `cache_write_1h_per_1m` | Price per 1,000,000 1-hour cache-write tokens. Blank means use the fallback. |
| `remarks` | Free text, never parsed. Put the source and date here for any price that was looked up. |

- Header names are matched case-insensitively. Extra columns are ignored. A missing price
  column counts as blank. A header with no `model` column loads no prices (a warning says so).
- Rows with a blank `model` are skipped.
- The currency is whatever the sheet uses; the report shows it as `$` and never converts.

## Number parsing

- The file is read as UTF-8; a BOM from Excel is fine. A file that is not valid UTF-8 loads no
  prices (a warning says so).
- A blank cell is "not set". `0` is a price: a `0` in a cache column overrides the fallback.
- Tolerated inside a number: `$`, thousands commas and spaces (a cell with a comma must be
  quoted in the CSV, e.g. `"1,000"`). Plain decimals such as `2.5` and `.5` are fine;
  exponent notation is not.
- Anything else (text, negative values, NaN, infinity) is unparsable: a `warnings` entry
  names the line and column, and the cell is treated as not set.

A model is **priced** when both `input_per_1m` and `output_per_1m` are set. A row without both
never matches anything, so a blank row is a placeholder that leaves its model unpriced.

## Matching

Both the model name from the log and every sheet `model` are normalized into a key:
lowercase; any bracketed suffix such as `[1m]` dropped; each run of non-alphanumeric
characters replaced by one `-`; leading and trailing `-` trimmed. So `Example Large 2.5`,
`example-large-2.5` and `example-large-2-5` all give `example-large-2-5`.

The first hit wins, in this order:

1. **Full name.** The full normalized names, provider prefix kept (`vendor-a/example-large`
   becomes `vendor-a-example-large`).
2. **Without a date.** The same, with a trailing `-YYYYMMDD` (exactly eight digits) removed
   from both the log name and the sheet rows. `example-large-20260101` in a log finds an
   undated `example-large` row, and a bare `example-large` finds a dated row.
3. **Without the provider prefix.** Everything up to the last `/` is dropped from both sides
   before normalizing. `vendor-a/example-large` in a log finds an `example-large` row.
4. **Without prefix and date.** Both removals together.

There is no prefix-of-a-name or fuzzy matching: `example-large` does not match
`example-large-fast`. To cover another spelling, add a row for it with the same prices; the
sheet is the alias list.

**Ambiguity rule.** At steps 2 to 4, if the key maps to several sheet rows with different
prices (say a bare `example-large` in a log, with `vendor-a/example-large` and
`vendor-b/example-large` rows that differ), the model is left unpriced and a `warnings`
entry says it was ambiguous. Rows that agree on every price are not ambiguous. At step 1,
two rows with the same key and different prices produce a `warnings` entry and the last row
wins.

## Cost

Per model, per bucket (the buckets are defined in `data-sources.md`):

```
cost = (fresh x in + cache_read x cr + cache_write_5m x cw + cache_write_1h x cw1h + output x out) / 1,000,000

cr   = cache_read_per_1m     if set, else in x 0.10
cw   = cache_write_per_1m    if set, else in x 1.25
cw1h = cache_write_1h_per_1m if set, else in x 2.00
```

**Fallback cache rates.** When a cache column is blank, the model uses a fixed share of its
input price: cache read 10%, 5-minute cache write 125%, 1-hour cache write 200%. The same
three percentages apply to every model (the stdout JSON prints them as
`cache_fallback_rates`). Real ratios vary by model, so a number in the sheet always overrides
the fallback. The fallback is only counted as used when the bucket has nonzero tokens; the
JSON lists the models in `fallback_models` and the buckets in `fallback_detail`, and the
report marks the rows that used a fallback and lists those models in its assumptions.

A session's cost is the sum over its models. Models that are unpriced contribute no cost;
their tokens are tallied separately (`unpriced_models`, `unpriced_tokens`).

## Labels

| Where | Label | When |
|---|---|---|
| Session row | `priced` | every token on a priced model |
| Session row | `partial` | some tokens on unpriced models: the cost shown is the priced part |
| Session row | `no price` | no token on a priced model |
| Total (`total_cost_label`) | `total` | no unpriced tokens |
| Total | `priced subtotal` | some tokens unpriced; the figure excludes them |
| Total | `no price` | no priced tokens; there is no dollar figure |

The report and the reply to the user use the same wording ("priced subtotal", "no price").

## First run

If the price file does not exist, `report` creates it: the header row above, then one row per
distinct model seen in the window (sorted; spellings that normalize to the same key share one
row), all price cells blank. The `report` JSON then has `pricing_file.created: true`, and
every cost shows as "no price" until the user fills the sheet. Creation is exclusive, so a
sheet that appears in the meantime is never overwritten. The data dir is created 0700 and
the file 0600.

An existing price file is never modified by the script. A model that appears later and is not
in the sheet shows up under `unpriced_models`; add a row for it.

## Editing

Edit the file by hand, or ask the agent. The agent may only edit it on request: fill cells
with numbers the user gives (typed or pasted), or add blank rows for newly seen models. If
the user explicitly asks for public list prices it may look them up, and it must write the
source and the date in that row's `remarks`. It never fills prices on its own initiative.

## Example sheet

Placeholder model names and made-up prices; replace them with your own.

```
model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m,cache_write_1h_per_1m,remarks
example-large,10,30,,,,placeholder: cache columns blank so fallback rates apply
example-small,2,6,0.5,2.5,4,placeholder: every cache column set
vendor-a/example-large,10,30,,,,alias row for a provider-prefixed log name
example-unreleased,,,,,,blank prices: never matches, tokens stay unpriced
```

Worked cost for one `example-large` session with 1,000,000 fresh input, 2,000,000 cache read,
400,000 cache write (5m), 100,000 cache write (1h) and 500,000 output tokens. The cache
columns are blank, so the fallback rates give cache read 1.00 (10% of 10), 5-minute write
12.50 (125%) and 1-hour write 20.00 (200%):

```
(1,000,000 x 10 + 2,000,000 x 1 + 400,000 x 12.5 + 100,000 x 20 + 500,000 x 30) / 1,000,000
= (10,000,000 + 2,000,000 + 5,000,000 + 2,000,000 + 15,000,000) / 1,000,000
= 34
```

That session shows $34.00, and its row is marked as having used fallback cache rates.
