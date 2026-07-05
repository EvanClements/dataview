# Extending dataview.py

dataview.py has two extension points: **loaders** (teach it to read a new file
format) and **modes** (bolt on an entirely different screen/workflow, the way
`--mode ne-decomp` does). Both live directly in `dataview.py` — there's no
external plugin discovery mechanism, so "writing a plugin" means adding a
branch to this one file.

## Adding a new file format (loader)

A loader is a small function that makes a DuckDB table or view exist for a
given file. The registry is defined near the top of `dataview.py`:

```python
LoaderFn = Callable[[Path, "duckdb.DuckDBPyConnection", str], None]

_LOADERS: dict[str, LoaderFn] = {}
_LOADER_ORDER: list[str] = []
```

`register_loader` (dataview.py:123) is a decorator that maps one or more file
extensions to your function. Loaders are tried in registration order when
sniffing stdin (`-`), so put more specific/confident formats before looser
fallbacks like CSV.

### Steps

1. **Write the function.** Signature is `(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None`. Use `con.execute(...)` to create a view or table named `table` inside `con`. Use the `qident`/`qstr` helpers (dataview.py:223) to safely quote identifiers and string literals — never f-string a raw path or table name into SQL.

   ```python
   @register_loader("avro")
   def _load_avro(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None:
       con.execute("INSTALL avro")
       con.execute("LOAD avro")
       con.execute(
           f"CREATE OR REPLACE VIEW {qident(table)} AS "
           f"SELECT * FROM read_avro({qstr(str(path))})"
       )
   ```

2. **Decide read-only vs. writable.** Flat-file loaders (CSV/JSON/Parquet/Excel/...) create a `VIEW`, which is always read-only — there's no single-row write path back into a flat file. Whole-database loaders (DuckDB/SQLite) use `ATTACH` instead, which is what makes cell editing possible; see `_load_duckdb` (dataview.py:205) and `_load_sqlite` (dataview.py:214) for the pattern, including honoring the module-level `_ATTACH_READ_ONLY` flag.

3. **If it's a whole-database format** (multiple tables inside one file, like DuckDB/SQLite), also add its extensions to the `is_database` check in `build_sources` (dataview.py:315, dataview.py:335) so `load_all` enumerates its tables instead of treating it as one flat table.

4. **Sniffing for stdin (optional).** If piped input in your format should be auto-detected without `--format`, add a case to `sniff_format` (dataview.py:263) — check a magic byte sequence or structural cue, similar to the SQLite header check or the `{`/`[` JSON check.

5. **Test it.**
   ```bash
   uv run dataview.py --list-formats            # confirm the extension is registered
   uv run dataview.py sample.avro                # load a real file
   cat sample.avro | uv run dataview.py --format avro -   # exercise the stdin path
   ```

That's the entire contract — DuckDB does the real parsing work, the loader
just points it at the right reader.

## Writing a plugin (a new `--mode`)

The `ne-decomp` mode (dataview.py:712 onward) is the existing example of this:
a completely separate Textual `App`, with its own schema, screens, and
key bindings, wired in as an alternative to the generic browser rather than
generalized into it. Use the same pattern when your workflow doesn't fit the
generic "browse tables + run SQL" model — e.g. a fixed schema with
domain-specific views and navigation.

### Steps

1. **Build your own `textual.app.App` subclass** (and any `Screen`s it
   pushes), independent of `DataView`. `NeTuiApp` (dataview.py:1156) and its
   two screens, `NeFileListScreen` (dataview.py:930) and `NeMainScreen`
   (dataview.py:974), are the template: a thin data-access class
   (`NeDb`, dataview.py:842) wrapping whatever DuckDB queries your schema
   needs, then Textual screens that call into it.

2. **Own your schema.** If your plugin needs specific tables, write a
   `..._create_schema(con)` function using `CREATE TABLE IF NOT EXISTS` (see
   `ne_create_schema`, dataview.py:731) and call it from a `..._connect(path)`
   helper (see `ne_connect`, dataview.py:724) so the database is
   self-initializing on first run.

3. **Add a runner function** `_run_<name>(args: argparse.Namespace) -> int`
   that constructs your `App` and calls `.run()` — see `_run_ne_decomp`
   (dataview.py:1252) for the shape (existence check / helpful message, then
   `app.run()`, then `return 0`).

4. **Register the mode.** Add your mode's name to the `choices` list of
   `--mode` in `parse_args` (dataview.py:1232-1237), and add any
   mode-specific CLI flags your plugin needs (following how `--db` is
   defined at dataview.py:1238 for `ne-decomp`).

5. **Dispatch to it from `main()`** (dataview.py:1321): add an
   `if args.mode == "<name>": return _run_<name>(args)` branch alongside the
   existing `ne-decomp` check.

6. **Document it** in the module docstring at the top of `dataview.py` and in
   `README.md`, the same way `--mode ne-decomp` is described there, so users
   discover it via `--help` and the README rather than only by reading code.

### When *not* to add a mode

If what you need is just "browse this new file type as a table," that's a
loader, not a mode — see above. Reach for a mode only when the generic
"sidebar of tables + SQL box + results grid" UI genuinely doesn't fit (custom
schema, custom navigation, custom write-back logic like pseudocode edits).
