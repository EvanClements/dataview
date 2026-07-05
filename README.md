# dataview

A terminal UI for viewing **and** editing tabular data, backed by DuckDB and
SQL. Point it at a CSV, Parquet, Excel file, SQLite database, DuckDB database,
or a pipe from `curl`/`wget`, and browse it in a `textual` grid — or write
whatever SQL you want against it.

It's a self-contained [uv](https://docs.astral.sh/uv/) script: no virtualenv
setup needed, `uv` resolves `duckdb` and `textual` on first run.

## Usage

```bash
uv run dataview.py data.csv
uv run dataview.py data.duckdb
uv run dataview.py mydb.sqlite3
uv run dataview.py report.xlsx
uv run dataview.py *.csv data.parquet          # load several files as separate tables
curl -s https://example.com/data.json | uv run dataview.py -      # read piped data
wget -qO- https://example.com/data.csv | uv run dataview.py --format csv -
uv run dataview.py --read-only mydb.duckdb     # browse only, disable editing
```

Supported formats: CSV, TSV, PSV, JSON/JSONL/NDJSON, Parquet, Excel (`.xlsx`/`.xls`),
DuckDB (`.duckdb`/`.db`), SQLite (`.sqlite`/`.sqlite3`/`.db3`). Run
`uv run dataview.py --list-formats` to print the current list.

## Keys (generic mode)

| Key | Action |
|---|---|
| `Tab` / `Shift+Tab` | Move focus between table list, SQL box, and results grid |
| `Enter` (in SQL box) | Run the query |
| `j` / `k` or arrows | Move around the results grid |
| `/` | Focus the SQL box |
| `e` | Edit the cell under the cursor in `$EDITOR` and save it back |
| `Ctrl+L` | Clear the SQL box |
| `Ctrl+R` | Re-run the last query |
| `q` / `Ctrl+C` | Quit |

## Editing / write-back

Only real tables can be edited: attached DuckDB (`.duckdb`/`.db`) and SQLite
(`.sqlite`/`.sqlite3`/`.db3`) databases, attached read-write by default. Pass
`--read-only` to disable this and get a look-only view instead. CSV, TSV, PSV,
JSON, Parquet, and Excel sources are always loaded as read-only views over
their files — there's no single-row write path back into a flat file.

A cell is only editable while the results grid is showing a plain
`SELECT * FROM <table>` browse (e.g. from clicking a table in the sidebar) —
not after a hand-written join/aggregate query, since there's no single
underlying table to write back into.

Since dataview.py doesn't look up primary keys across every backend it can
attach (native DuckDB tables, attached DuckDB files, attached SQLite files),
an edit's `WHERE` clause matches on **all** of the row's current column
values. If that combination isn't unique (e.g. two fully-identical rows), the
edit is refused rather than risking updating the wrong row(s).

## CLI options

| Flag | Description |
|---|---|
| `paths` | File(s) to load, or `-` to read from stdin |
| `--format`, `-f` | Force the file format instead of guessing from extension/sniffing |
| `--sql` | Run this query immediately on startup instead of the default preview |
| `--read-only` | Attach DuckDB/SQLite sources read-only, disabling cell editing |
| `--mode` | `generic` (default) or `ne-decomp` (see below) |
| `--db` | DuckDB file to use with `--mode ne-decomp` |
| `--list-formats` | Print supported file extensions and exit |

## NE decompilation mode (opt-in)

`--mode ne-decomp --db ne_analysis.duckdb` launches a separate, purpose-built
browser for the `jungle-games-decomp` project's NE-executable decompilation
pipeline (functions, segments, resources, exports, pseudocode). It's folded
into this script as a self-contained mode rather than generalized, since its
schema and screens are specific to that one pipeline.

## Adding a new file format

See the `register_loader` calls near `LOADERS` in `dataview.py`. A loader is
just a function `(path, con, table_name) -> None` that makes `table_name`
exist in the DuckDB connection `con`. Decorate it with `@register_loader` and
list the extensions it should handle. Loaders are tried in registration order
for the special `-`/stdin case, falling back through formats that can
plausibly be sniffed.

For a full walkthrough of adding a new loader or a new `--mode` plugin, see
[EXTENDING.md](EXTENDING.md).
