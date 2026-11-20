# The context document is the specification

FakeNex reads everything it needs to build a database from one markdown document, by default
`context_2026-09-09.txt`: the tables, their columns and types, how each value is synthesised, and a few example rows.
The same document is what a person or an SQL agent reads to learn the database (it is served at `/context`).
To make FakeNex produce **another database**, rewrite that document and run the generator on it:

```bash
python -m datanex_fake --context my_hospital.md --out out_mine --patients 1000 --seed 7
```

Nothing else has to change: no code, no configuration. The same document and seed always give the same files.

## 1. What the generator reads

Only the `## Tables` chapter is read (everything before and after it is free text for the reader). In it, every
`### <table>` section can hold:

1. **The column table** (required), with the header `| Column | Type | Key | Description | Synthetic |`.
   - `Type`: `integer`, `bigint`, `double`, `real`, `date`, `timestamp(3)`, `varchar`, `varchar(n)`, `row(...)`,
     `array(...)`. Any other type stops the run with an error.
   - `Key`: `PK`, `FK` or empty. A single-column `PK` is checked for uniqueness; keys also drive the defaults below.
   - `Synthetic` (optional column): the **rule** for the column's values (section 3). Empty = default.
2. **A table directive** (optional), a line `**Synthetic table:** `<directive>`` anywhere in the section before the
   column table: how many rows the table gets and from which parent (section 4).
3. **Example rows** (optional): the first markdown table after a line containing `Example rows`, with the column
   names as header. They document the table for the reader, and the `examples` rule draws values from them.

A pipe inside a rule must be escaped as `\|` (GitHub-flavoured markdown table syntax), for example
`` `enum(F:55\|M:45)` ``.

## 2. Two engines

| `--engine` | What fills each table |
|---|---|
| `auto` (default) | Tables and columns that FakeNex's **clinical simulator** knows (the 30 DataNex tables, by name, or renamed with `sim(...)`) come from the simulator, with all its clinical logic (disease modules, itineraries, coding, laboratory, drugs, quirks). Everything else comes from the rules. |
| `generic` | Every table and column comes from the rules: the simulator is not used. |

When the document describes exactly the DataNex model (the 30 tables, same columns, nothing renamed, no column rule
other than `sim`), `auto` runs the release 1.0.0 path unchanged: the files are byte-identical to those of FakeNex 1.0.0
and the DataNex validator, the versioned clinical text and the query-driven cohort completion are used. With any other
document, the output is checked structurally (types, unique primary keys, `ref` and `parent` values that exist), the
free-text table is not exported to Trino, and the cohort completion of the running service uses the rules (section 7).

The shipped DataNex document writes every rule as `sim or <rule>`: with `auto` the simulator fills the column, with
`generic` the rule does. So `python -m datanex_fake --engine generic` builds a full DataNex-shaped database from the
document alone, which is the best example of how far the rules go (and of what they cannot do: see section 6).

## 3. Column rules

A rule is one term, optionally followed by modifiers separated by `;`: `enum(AM:60|EM:25|HOSP:15); null=0.02`.
`a..b` is an inclusive range.

| Term | Value |
|---|---|
| `sim` | the simulator's value, same table and column |
| `sim(column)` | the simulator's value from another column of the source table (renames a column) |
| `sim or <rule>` | `sim` with engine `auto`; `<rule>` with `generic` and in tables the simulator does not fill |
| `seq` / `seq(start)` | 1, 2, 3... (or start, start+1...): identifiers; text columns get `ABC000001`-style values |
| `enum(a\|b\|c)` | one of the values; `enum(a:3\|b:1)` with weights |
| `int(a..b)` | uniform integer |
| `float(a..b)` / `float(a..b, d)` | uniform real, optionally rounded to `d` decimals |
| `normal(mean, sd)` / `normal(mean, sd, d)` | normal real; combine with `min=` / `max=` |
| `date(a..b)` | uniform date (`YYYY-MM-DD`) |
| `timestamp(a..b)` | uniform timestamp (`YYYY-MM-DD` or `YYYY-MM-DD HH:MM:SS` bounds) |
| `after(column, a..b u)` | the value of `column` in the same row (else in the parent row) plus a uniform offset; `u` is `m`, `h` or `d`; NULL when `column` is NULL |
| `pattern(LAB####)` | `#` = a digit, `@` = a capital letter, anything else literal |
| `const(x)` | always `x` |
| `examples` | one of the column's values in the section's *Example rows* |
| `parent(column)` | the value of `column` in the parent row (tables with `rows=per(...)`) |
| `ref(table.column)` | a value of `table.column`: from the parent row when `table` is the parent, otherwise from a random row |
| `null` | always NULL |
| `llm` | free text written by a language model from the facts of the row's root entity (section 8); NULL until the text phase runs |

Modifiers: `null=p` (probability of NULL), `min=x` / `max=x` (clip numbers), `unique` (no repeated values in the
table; the value is redrawn up to 1,000 times, then the run stops with an error).

A rule other than `sim` on a column the simulator knows **replaces** the simulator's value for that column.

**Defaults** (empty rule), in this order: the simulator's value when it knows the column (engine `auto`); `seq` for a
single-column primary key; a copy of the parent row's column of the same name; `ref` to the table whose single-column
primary key has the same name; `examples` when the section has example values for the column; a plain value of the
column's type otherwise.

## 4. Table directives

| Directive | Rows |
|---|---|
| `rows=N` | N rows |
| `rows=patients` | as many rows as `--patients` |
| `rows=per(table, a..b)` | for every row of `table` (the parent), a uniform number of rows in `a..b` |
| `rows=per(table, a..b, p=x)` | the same, but only for a fraction `x` of the parent rows |
| `sim` / `sim(table)` | the simulator's rows of the table of the same name / of `table` (renames a table) |
| `sim or <directive>` | `sim` with engine `auto`; `<directive>` with `generic` |

Default (no directive): the simulator's rows when it knows the table; otherwise `rows=per(T, 0..3)` with `T` the table
whose primary key matches an `FK` column of this one; otherwise `rows=100`. Parents are built before their children;
a loop of `rows=per(...)` stops the run with an error.

## 5. Writing the document for your own database

1. Copy the `## Tables` chapter of `context_2026-09-09.txt` as a template, or write one section per table of your
   database with its column table (`Column | Type | Key | Description`). Descriptions and free text are for your
   readers; the generator ignores them.
2. Draft the rules from extracts of your database:

   ```bash
   python -m datanex_fake.describe --context my_hospital.md --data my_extracts/          # print the proposal
   python -m datanex_fake.describe --context my_hospital.md --data my_extracts/ --write  # fill the document
   ```

   `my_extracts/` holds one `<table>.csv` per table (header = column names). The drafter proposes the parent of each
   table (`rows=per(...)`, when every value of a column is the primary key of another table), `parent` / `ref`
   links, `enum` with weights, numeric and date ranges, `after` for timestamps that follow another one, `pattern` for
   codes, `examples` for free text, and `null=p`.
3. **Review the rules before you publish the document.** Disclosure control is built in but is not a guarantee:
   ranges are percentiles (p1..p99), never the minimum and maximum; an `enum` only lists values seen at least
   `--min-count` times (default 10) and is not proposed when that would hide more than 5 % of the rows; free text is
   never copied. The drafter never writes example rows: write them by hand with invented values, or generate the
   database once and copy rows of the synthetic output (`tools/refresh_examples.py` does that for FakeNex output; never
   point it at real extracts).
4. Generate and check: `python -m datanex_fake --context my_hospital.md --out out_mine`. The run ends with the
   structural checks; fix the rules it names and run again.
5. Optional, for the Trino service: build the image with your document in place of `context_2026-09-09.txt`
   (same file name, or change the three references in the `Dockerfile`).

## 6. What the rules cannot do

The rules describe each column independently, plus three links: `parent` (a child row inherits the parent's key),
`ref` (a value that exists in another table) and `after` (a time that follows another time). They do not reproduce
clinical coherence: with the generic engine a laboratory code and its description are drawn separately, a diagnosis is
not tied to a drug, and frequencies do not depend on age or sex. That coherence is what the clinical simulator adds for
the DataNex tables, and why FakeNex is a simulator and not just a table filler. The free-text table
(`clinical_reports_gestor`) is never generated from rules.

## 7. Online completion with your document

The running service completes small cohorts for any document, not only DataNex. When a query selects fewer than 10
entities of the **root table** (the table with `rows=patients`, or else the first table without a parent that has a
one-column primary key), the proxy generates 10 new ones that satisfy the query's filters and appends them to the
warehouse before the query runs (`runtime/gengrow.py`):

- the document's rules build a small batch (every table on the path from the root to a filtered table gives each parent at
  least one child row), and the filtered columns of one row per table are set to values that satisfy the filters, keeping
  rows on the same parent chain so that joins on the shared keys still match;
- identifiers are moved out of the base data's range (`>= 1,000,000,000`, text keys get `~g<batch>`), and references to
  tables outside the root's subtree (dictionaries) are re-drawn from values already in the warehouse;
- the batch is written atomically, with the same limits as the DataNex growth (30 per hour, 500 in total).

Your root key must appear in the tables your queries read (copy it into child tables with `parent(...)`), because the
proxy counts entities by it. Not generated: negations (`NOT EXISTS`, `NOT IN (subquery)`, `EXCEPT`), date spans, filters on
identifiers or on tables outside the root's subtree. The new rows are only as coherent as your rules, and their `llm`
columns stay empty. As for DataNex,
`FAKENEX_COMPLETE=false` turns the completion off, and excluding root keys `>= 1000000000` gives back the base data.

## 8. Free-text columns (`llm`)

A column with the rule `llm` (a note, a report, a comment) is left empty by the generator and filled afterwards by a
language model:

```bash
python -m datanex_fake --context my_hospital.md --out out_mine
python -m datanex_fake.text.generic --context my_hospital.md --data out_mine --out out_mine_text \
    --backend openai --base-url http://localhost:11434/v1 --model llama3.1      # or deepseek, or mock (offline)
```

- **The instruction is the column's Description**, written in the language the text should be in ("Breve nota clínica en
  español que resume la visita").
- **The facts come from your generated tables**: the root row and every row under the root with the same root key, dated on
  or before the text row's date (the first date or timestamp column of each table), at most 15 per table, labelled with
  the column Descriptions. Identifiers are left out; the rows of the text row's parent (its visit, say) are marked
  "current"; the text row's other columns (a note type, say) are given as document fields. The root key must be a column
  of the text table.
- **Audit**: the instruction is scanned for personal-data patterns before sending and the reply before saving; with
  `--seeds <folder>` both are also checked for 6-grams shared with your seed documents. Rejected replies are retried (up to
  3 calls) and otherwise the cell stays empty. `text_audit.jsonl` and `text_manifest.json` in `--out` record every row.
  The clinical consistency checks of the DataNex reports (sex, death, temperature) are DataNex-specific and do not apply.
- The column is filled **in place** in `<data>/<table>.csv`, so the Trino export picks it up. `--limit N` writes only N rows
  per table.
