#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "duckdb>=1.1.0",
#     "textual>=0.60.0",
# ]
# ///
"""
dataview - a terminal UI for viewing AND managing tabular data with DuckDB + SQL.

This is a generic evolution of duckdb-viewer/duckview.py, with an editing
feature borrowed from jungle-games-decomp/ne_tui.py: any cell in a plainly
browsed table can be opened in $EDITOR and written back to the database.

Usage:
    uv run dataview.py data.csv
    uv run dataview.py data.duckdb
    uv run dataview.py mydb.sqlite3
    uv run dataview.py report.xlsx
    uv run dataview.py *.csv data.parquet          # load several files as separate tables
    curl -s https://example.com/data.json | uv run dataview.py -    # read piped data
    wget -qO- https://example.com/data.csv | uv run dataview.py --format csv -
    uv run dataview.py --read-only mydb.duckdb     # browse only, disable editing

    # The NE decompilation browser (jungle-games-decomp's ne_tui.py) is folded
    # in as an optional mode rather than generalized, since its schema/screens
    # are specific to that pipeline:
    uv run dataview.py --mode ne-decomp --db ne_analysis.duckdb

Keys (generic mode):
    Tab / Shift+Tab   move focus between table list, SQL box, and results grid
    Enter (in SQL box)  run the query
    j / k or arrows   move around the results grid
    /                 focus the SQL box
    e                 edit the cell under the cursor in $EDITOR and save it back
                      (only works when browsing a table straight from the
                      sidebar, and only for writable sources - see below)
    Ctrl+L            clear the SQL box
    Ctrl+R            re-run last query
    q / Ctrl+C        quit

Editing / write-back:
    Only real tables can be edited: attached DuckDB (.duckdb/.db) and SQLite
    (.sqlite/.sqlite3/.db3) databases, attached read-write (the default -
    pass --read-only to disable this and get duckview.py's original
    look-only behavior). CSV/TSV/PSV/JSON/Parquet/Excel sources are loaded as
    read-only views over their files and can never be edited in place, since
    there's no single-row write path back into a flat file.

    A cell is only editable while the results grid is showing a plain
    "SELECT * FROM <table>" browse (e.g. from clicking a table in the
    sidebar) - not after a hand-written join/aggregate query, since there's
    no one underlying table to write back into.

    Since dataview.py doesn't try to look up primary keys across every
    backend it can attach (native DuckDB tables, attached DuckDB files,
    attached SQLite files), an edit's WHERE clause matches on ALL of the
    row's current column values. If that combination isn't unique (e.g. two
    fully-identical rows), the edit is refused rather than risking updating
    the wrong row(s).

Adding a new file format:
    See the `register_loader` calls near LOADERS below. A loader is just a
    function (path, con, table_name) -> None that makes `table_name` exist
    in the DuckDB connection `con`. Decorate it with @register_loader and
    list the extensions it should handle. Loaders are tried in registration
    order for the special "-" / stdin case, falling back through formats
    that can plausibly be sniffed.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import argparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import duckdb

from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    ListItem,
    ListView,
    Label,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)
from textual.binding import Binding
from textual import work


# --------------------------------------------------------------------------
# Loader registry — this is the extension point for new file formats.
# --------------------------------------------------------------------------

LoaderFn = Callable[[Path, "duckdb.DuckDBPyConnection", str], None]

_LOADERS: dict[str, LoaderFn] = {}
_LOADER_ORDER: list[str] = []  # extensions in registration order, for stdin sniffing

# Whether ATTACH'd DuckDB/SQLite sources are opened read-only. Set once from
# the CLI (--read-only) before load_all() runs; the loaders below read it at
# attach time. Flat-file loaders (csv/json/parquet/...) always produce
# read-only views regardless of this flag - there's no live file to write
# a single row back into.
_ATTACH_READ_ONLY = False


def register_loader(*extensions: str) -> Callable[[LoaderFn], LoaderFn]:
    """Decorator that registers a loader function for one or more file extensions.

    A loader receives (path, con, table_name) and must leave `table_name`
    queryable inside `con` (e.g. via CREATE TABLE/VIEW, or duckdb's native
    ATTACH for whole databases).
    """

    def decorator(fn: LoaderFn) -> LoaderFn:
        for ext in extensions:
            ext = ext.lower().lstrip(".")
            _LOADERS[ext] = fn
            if ext not in _LOADER_ORDER:
                _LOADER_ORDER.append(ext)
        return fn

    return decorator


def loader_for(extension: str) -> Optional[LoaderFn]:
    return _LOADERS.get(extension.lower().lstrip("."))


def supported_extensions() -> list[str]:
    return list(_LOADER_ORDER)


# ---- built-in loaders -----------------------------------------------------
#
# Each one is intentionally small. DuckDB does almost all the real work;
# these functions just point it at the right reader/extension.


@register_loader("csv")
def _load_csv(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None:
    con.execute(
        f"CREATE OR REPLACE VIEW {qident(table)} AS "
        f"SELECT * FROM read_csv({qstr(str(path))}, sample_size=-1, union_by_name=true)"
    )


@register_loader("tsv")
def _load_tsv(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None:
    con.execute(
        f"CREATE OR REPLACE VIEW {qident(table)} AS "
        f"SELECT * FROM read_csv({qstr(str(path))}, delim='\\t', sample_size=-1, union_by_name=true)"
    )


@register_loader("psv")
def _load_psv(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None:
    con.execute(
        f"CREATE OR REPLACE VIEW {qident(table)} AS "
        f"SELECT * FROM read_csv({qstr(str(path))}, delim='|', sample_size=-1, union_by_name=true)"
    )


@register_loader("json", "jsonl", "ndjson")
def _load_json(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None:
    con.execute(
        f"CREATE OR REPLACE VIEW {qident(table)} AS "
        f"SELECT * FROM read_json({qstr(str(path))}, format='auto', records='auto')"
    )


@register_loader("parquet")
def _load_parquet(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None:
    con.execute(
        f"CREATE OR REPLACE VIEW {qident(table)} AS SELECT * FROM read_parquet({qstr(str(path))})"
    )


@register_loader("xlsx", "xls")
def _load_excel(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None:
    con.execute("INSTALL excel")
    con.execute("LOAD excel")
    con.execute(
        f"CREATE OR REPLACE VIEW {qident(table)} AS "
        f"SELECT * FROM read_xlsx({qstr(str(path))}, all_varchar=false)"
    )


@register_loader("duckdb", "db")
def _load_duckdb(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None:
    # ATTACH the whole database; tables show up as alias.tablename. Read-only
    # unless the user opted into write access (the default - see --read-only).
    alias = qident(table)
    mode = " (READ_ONLY)" if _ATTACH_READ_ONLY else ""
    con.execute(f"ATTACH {qstr(str(path))} AS {alias}{mode}")


@register_loader("sqlite", "sqlite3", "db3")
def _load_sqlite(path: Path, con: duckdb.DuckDBPyConnection, table: str) -> None:
    con.execute("INSTALL sqlite")
    con.execute("LOAD sqlite")
    alias = qident(table)
    mode = "TYPE sqlite, READ_ONLY" if _ATTACH_READ_ONLY else "TYPE sqlite"
    con.execute(f"ATTACH {qstr(str(path))} AS {alias} ({mode})")


def qident(name: str) -> str:
    """Quote a SQL identifier safely."""
    return '"' + name.replace('"', '""') + '"'


def qstr(value: str) -> str:
    """Quote a SQL string literal safely.

    DuckDB doesn't allow `?` parameter binding for the path argument of
    table-producing functions (read_csv, read_json, ...) inside DDL like
    CREATE VIEW, so paths are inlined as escaped string literals instead.
    """
    return "'" + value.replace("'", "''") + "'"


# --------------------------------------------------------------------------
# Source resolution: turn CLI args / stdin into (alias, loader, real_path)
# --------------------------------------------------------------------------


@dataclass
class Source:
    alias: str  # name used inside DuckDB (table or attached-db alias)
    path: Path
    extension: str
    is_database: bool  # True for duckdb/sqlite (ATTACH, multiple tables inside)


def unique_alias(base: str, taken: set[str]) -> str:
    base = base or "t"
    # make it a valid-ish bare identifier; quoting handles the rest
    name = base
    n = 1
    while name in taken:
        n += 1
        name = f"{base}_{n}"
    taken.add(name)
    return name


def sniff_format(data: bytes) -> str:
    """Best-effort guess at a piped stream's format, defaulting to csv."""
    stripped = data.lstrip()
    if stripped[:1] in (b"{", b"["):
        return "json"
    # SQLite files start with this exact 16-byte header
    if data[:16] == b"SQLite format 3\x00":
        return "sqlite3"
    if data[:4] in (b"PK\x03\x04",):  # xlsx is a zip
        return "xlsx"
    head = stripped[:4096].decode("utf-8", errors="ignore")
    if "\t" in head.splitlines()[0] if head else False:
        return "tsv"
    if head.count("|") > head.count(",") and head.count("|") > 0:
        return "psv"
    return "csv"


def materialize_stdin(forced_format: Optional[str]) -> tuple[Path, str]:
    """Read stdin fully into a temp file and return (path, extension)."""
    data = sys.stdin.buffer.read()
    fmt = (forced_format or sniff_format(data)).lower().lstrip(".")
    if loader_for(fmt) is None:
        fmt = "csv"
    suffix = "." + fmt
    fd, name = tempfile.mkstemp(prefix="dataview_stdin_", suffix=suffix)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return Path(name), fmt


def build_sources(
    paths: list[str], forced_format: Optional[str]
) -> tuple[list[Source], list[Path]]:
    """Resolve CLI path arguments (including '-') into Source objects.

    Returns (sources, temp_files_to_clean_up).
    """
    sources: list[Source] = []
    temp_files: list[Path] = []
    taken: set[str] = set()

    for raw in paths:
        if raw == "-":
            tmp_path, ext = materialize_stdin(forced_format)
            temp_files.append(tmp_path)
            alias = unique_alias("stdin", taken)
            sources.append(
                Source(
                    alias=alias,
                    path=tmp_path,
                    extension=ext,
                    is_database=ext in ("duckdb", "db", "sqlite", "sqlite3", "db3"),
                )
            )
            continue

        p = Path(raw).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"No such file: {raw}")
        ext = (forced_format or p.suffix.lstrip(".")).lower()
        if loader_for(ext) is None:
            raise ValueError(
                f"Unsupported file extension '.{ext}' for {raw}. "
                f"Supported: {', '.join(supported_extensions())}"
            )
        alias = unique_alias(p.stem or ext, taken)
        sources.append(
            Source(
                alias=alias,
                path=p,
                extension=ext,
                is_database=ext in ("duckdb", "db", "sqlite", "sqlite3", "db3"),
            )
        )

    return sources, temp_files


# --------------------------------------------------------------------------
# Database setup: load every source into one DuckDB connection
# --------------------------------------------------------------------------


@dataclass
class LoadResult:
    con: duckdb.DuckDBPyConnection
    tables: list[str] = field(default_factory=list)  # fully-qualified, queryable names
    writable: set[str] = field(default_factory=set)  # subset of `tables` that can be edited
    errors: list[str] = field(default_factory=list)
    temp_files: list[Path] = field(default_factory=list)


def load_all(sources: list[Source]) -> LoadResult:
    con = duckdb.connect(":memory:")
    result = LoadResult(con=con)

    for src in sources:
        loader = loader_for(src.extension)
        if loader is None:
            result.errors.append(f"{src.path}: no loader for .{src.extension}")
            continue
        try:
            loader(src.path, con, src.alias)
        except Exception as exc:  # noqa: BLE001 - surface any backend error to the UI
            result.errors.append(f"{src.path.name}: {exc}")
            continue

        if src.is_database:
            # Enumerate tables/views inside the attached database.
            try:
                rows = con.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_catalog = ? ORDER BY table_name",
                    [src.alias],
                ).fetchall()
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"{src.path.name}: could not list tables ({exc})")
                rows = []
            for (tname,) in rows:
                fq = f"{qident(src.alias)}.{qident(tname)}"
                result.tables.append(fq)
                if not _ATTACH_READ_ONLY:
                    result.writable.add(fq)
            if not rows:
                result.errors.append(f"{src.path.name}: attached but contains no tables")
        else:
            result.tables.append(qident(src.alias))

    return result


# --------------------------------------------------------------------------
# Generic Textual UI
# --------------------------------------------------------------------------

MAX_PREVIEW_ROWS = 2000  # cap rows pulled into the DataTable per query

# Recognizes the exact "browse this table" query the sidebar/on_mount
# generate, so we know it's safe to map a grid cell back to a single table
# for editing. Deliberately conservative: any hand-written SQL (joins,
# aggregates, WHERE clauses, ...) disables editing rather than guessing.
_SIMPLE_BROWSE_RE = re.compile(
    r"^\s*SELECT\s+\*\s+FROM\s+(?P<table>[\w.\"]+)\s*(LIMIT\s+\d+)?\s*;?\s*$",
    re.IGNORECASE,
)


class ErrorScreen(ModalScreen[None]):
    """Simple dismissable modal for showing an error message."""

    BINDINGS = [Binding("escape,enter,q", "dismiss", "Close")]

    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="error-box"):
            yield Label("Error", id="error-title")
            yield Static(self._message, id="error-body")
            yield Label("(press Enter or Esc to close)", id="error-hint")

    def action_dismiss(self, result: None = None) -> None:
        self.dismiss(result)


class DataView(App):
    CSS = """
    Screen {
        layout: vertical;
    }
    #body {
        height: 1fr;
    }
    #sidebar {
        width: 28%;
        min-width: 18;
        border: round $accent;
        padding: 0 1;
    }
    #sidebar Label {
        text-style: bold;
        padding-top: 1;
    }
    #main {
        width: 1fr;
    }
    #sql-row {
        height: 3;
        padding: 0 1;
    }
    #sql-input {
        width: 1fr;
    }
    DataTable {
        height: 1fr;
    }
    #status-bar {
        height: 1;
        background: $panel;
        color: $text-muted;
        padding: 0 1;
    }
    #error-box {
        width: 70%;
        height: auto;
        max-height: 80%;
        border: thick $error;
        background: $surface;
        padding: 1 2;
        margin: 4 0;
        align: center middle;
    }
    #error-title {
        text-style: bold;
        color: $error;
    }
    #error-body {
        padding: 1 0;
    }
    """

    BINDINGS = [
        Binding("ctrl+c", "quit", "Quit", priority=True),
        Binding("q", "quit", "Quit"),
        Binding("slash", "focus_sql", "Search/SQL"),
        Binding("ctrl+l", "clear_sql", "Clear SQL"),
        Binding("ctrl+r", "rerun", "Re-run query"),
        Binding("e", "edit_cell", "Edit cell"),
    ]

    def __init__(self, sources: list[Source], load: LoadResult) -> None:
        super().__init__()
        self.sources = sources
        self.load_result = load
        self.con = load.con
        self.last_query: str = ""
        self.current_table: Optional[str] = None  # set only for plain table browses
        self._last_cols: list[str] = []
        self._last_rows: list[tuple] = []

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="body"):
            with Vertical(id="sidebar"):
                yield Label("Tables")
                yield ListView(
                    *[ListItem(Label(t)) for t in self.load_result.tables],
                    id="table-list",
                )
                if self.load_result.errors:
                    yield Label("Load warnings", id="warn-label")
                    yield Static(
                        "\n".join(self.load_result.errors), id="warn-body"
                    )
            with Vertical(id="main"):
                with Horizontal(id="sql-row"):
                    yield Input(
                        placeholder="SELECT * FROM ... (Enter to run)",
                        id="sql-input",
                    )
                yield DataTable(id="results", zebra_stripes=True)
        yield Static("", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#results", DataTable)
        table.cursor_type = "cell"
        if self.load_result.tables:
            first = self.load_result.tables[0]
            self.current_table = first
            self.run_query(f"SELECT * FROM {first} LIMIT {MAX_PREVIEW_ROWS}")
        mode_note = "read-only" if _ATTACH_READ_ONLY else "editing enabled for attached databases"
        self.set_status(
            f"{len(self.load_result.tables)} table(s) loaded ({mode_note}). "
            f"Press / for SQL, e to edit a cell, q to quit."
        )

    def set_status(self, text: str) -> None:
        self.query_one("#status-bar", Static).update(text)

    def action_focus_sql(self) -> None:
        self.query_one("#sql-input", Input).focus()

    def action_clear_sql(self) -> None:
        box = self.query_one("#sql-input", Input)
        box.value = ""
        box.focus()

    def action_rerun(self) -> None:
        if self.last_query:
            self.run_query(self.last_query)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "table-list":
            return
        label = event.item.query_one(Label)
        table_name = str(label.renderable)
        box = self.query_one("#sql-input", Input)
        box.value = f"SELECT * FROM {table_name} LIMIT {MAX_PREVIEW_ROWS}"
        self.current_table = table_name
        self.run_query(box.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "sql-input":
            match = _SIMPLE_BROWSE_RE.match(event.value)
            self.current_table = match.group("table") if match else None
            self.run_query(event.value)

    def run_query(self, sql: str) -> None:
        sql = sql.strip()
        if not sql:
            return
        self.last_query = sql
        self.set_status("Running query...")
        self._execute(sql)

    @work(exclusive=True, thread=True)
    def _execute(self, sql: str) -> None:
        try:
            cur = self.con.execute(sql)
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = cur.fetchmany(MAX_PREVIEW_ROWS)
            extra = cur.fetchone() is not None
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(self._on_query_error, str(exc))
            return
        self.call_from_thread(self._on_query_success, cols, rows, extra)

    def _on_query_success(self, cols: list[str], rows: list[tuple], truncated: bool) -> None:
        table = self.query_one("#results", DataTable)
        table.clear(columns=True)
        self._last_cols = cols
        self._last_rows = rows
        if cols:
            table.add_columns(*cols)
            for row in rows:
                table.add_row(*[self._fmt_cell(v) for v in row])
        suffix = " (truncated)" if truncated else ""
        self.set_status(f"{len(rows)} row(s){suffix} — {self.last_query}")

    def _on_query_error(self, message: str) -> None:
        self.set_status("Query failed — see error dialog")
        self.push_screen(ErrorScreen(message))

    @staticmethod
    def _fmt_cell(value) -> str:
        if value is None:
            return "[dim]NULL[/dim]"
        return str(value)

    # -- edit-in-$EDITOR ------------------------------------------------
    #
    # Generalizes ne_tui.py's "edit pseudocode in $EDITOR" feature: any cell
    # of a plainly-browsed, writable table can be edited as text and written
    # back. See the module docstring for exactly what "writable" means here.

    def action_edit_cell(self) -> None:
        if self.current_table is None or self.current_table not in self.load_result.writable:
            self.set_status(
                "Not editable — browse a table from the sidebar (not a custom "
                "query) on a database attached with write access."
            )
            return
        grid = self.query_one("#results", DataTable)
        coord = grid.cursor_coordinate
        if coord is None or not self._last_rows:
            return
        row_idx, col_idx = coord.row, coord.column
        if row_idx >= len(self._last_rows) or col_idx >= len(self._last_cols):
            return

        row = self._last_rows[row_idx]
        col_name = self._last_cols[col_idx]
        old_value = row[col_idx]
        old_text = "" if old_value is None else str(old_value)

        editor = os.environ.get("EDITOR", "nano")
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as tf:
            tf.write(old_text)
            tmp_path = tf.name

        with self.suspend():
            subprocess.run([editor, tmp_path])

        new_text = Path(tmp_path).read_text(encoding="utf-8")
        os.unlink(tmp_path)
        if new_text.endswith("\n"):
            new_text = new_text[:-1]

        if new_text == old_text:
            self.set_status("No change.")
            return

        try:
            self._write_cell(self.current_table, self._last_cols, row, col_name, new_text)
        except Exception as exc:  # noqa: BLE001
            self.push_screen(ErrorScreen(f"Edit failed: {exc}"))
            return

        self.set_status(f"Updated {col_name}. Re-running query...")
        self.run_query(self.last_query)

    def _write_cell(
        self,
        table: str,
        cols: list[str],
        row: tuple,
        col_name: str,
        new_value: str,
    ) -> None:
        """UPDATE one cell, matching the row by every current column value.

        There's no single reliable way to look up a primary key across
        native DuckDB tables, attached DuckDB files, and attached SQLite
        files, so instead the whole row's current values act as the match.
        If they don't identify exactly one row, the edit is refused.
        """
        clauses = []
        params: list = []
        for c, v in zip(cols, row):
            if v is None:
                clauses.append(f"{qident(c)} IS NULL")
            else:
                clauses.append(f"{qident(c)} = ?")
                params.append(v)
        where_sql = " AND ".join(clauses)

        (count,) = self.con.execute(
            f"SELECT count(*) FROM {table} WHERE {where_sql}", params
        ).fetchone()
        if count != 1:
            raise RuntimeError(
                f"row is not uniquely identified by its column values ({count} matches) "
                f"— edit aborted to avoid touching the wrong row(s)"
            )

        self.con.execute(
            f"UPDATE {table} SET {qident(col_name)} = ? WHERE {where_sql}",
            [new_value] + params,
        )

    def action_quit(self) -> None:
        self.exit()


# --------------------------------------------------------------------------
# NE decompilation plugin (jungle-games-decomp/ne_tui.py, opt-in)
# --------------------------------------------------------------------------
#
# This section is a near-verbatim port of ne_tui.py. It's kept as a
# self-contained, opt-in mode (--mode ne-decomp) rather than folded into the
# generic browser above, because its schema, screens (functions list +
# segments/resources/exports tabs), and pseudocode-write-back are specific
# to that one project's decompilation pipeline and don't generalize to
# arbitrary data. Point it at the pipeline's DuckDB file with --db.


def ne_connect(db_path: str) -> duckdb.DuckDBPyConnection:
    """Open (or create) the DuckDB database and ensure all tables exist."""
    con = duckdb.connect(db_path)
    ne_create_schema(con)
    return con


def ne_create_schema(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("""
        CREATE TABLE IF NOT EXISTS files (
            file_id        BIGINT PRIMARY KEY,
            path           VARCHAR NOT NULL,
            sha256         VARCHAR NOT NULL,
            is_dll         BOOLEAN,
            target_os      VARCHAR,
            linker_version VARCHAR,
            num_segments   INTEGER,
            parsed_at      TIMESTAMP DEFAULT current_timestamp
        )
    """)

    con.execute("CREATE SEQUENCE IF NOT EXISTS files_id_seq START 1")

    con.execute("""
        CREATE TABLE IF NOT EXISTS segments (
            file_id      BIGINT NOT NULL,
            seg_index    INTEGER NOT NULL,
            sector_base  INTEGER,
            file_offset  BIGINT,
            len_in_file  INTEGER,
            min_alloc    INTEGER,
            seg_type     VARCHAR,
            moveable     BOOLEAN,
            shareable    BOOLEAN,
            preloaded    BOOLEAN,
            has_relocs   BOOLEAN,
            flags_raw    INTEGER,
            PRIMARY KEY (file_id, seg_index)
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS resources (
            file_id       BIGINT NOT NULL,
            type_id       INTEGER,
            type_name     VARCHAR,
            resource_id   INTEGER,
            resource_name VARCHAR,
            file_offset   BIGINT,
            length        INTEGER,
            flags_raw     INTEGER
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS exports (
            file_id   BIGINT NOT NULL,
            name      VARCHAR,
            ordinal   INTEGER,
            source    VARCHAR
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS entry_points (
            file_id         BIGINT NOT NULL,
            entry_index     INTEGER,
            seg_index       INTEGER,
            offset_in_segment INTEGER,
            is_moveable     BOOLEAN,
            exported        BOOLEAN,
            uses_shared_seg BOOLEAN,
            file_offset     BIGINT
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS functions (
            file_id       BIGINT NOT NULL,
            address       VARCHAR NOT NULL,
            name          VARCHAR,
            source        VARCHAR,
            size_bytes    INTEGER,
            num_bbs       INTEGER,
            PRIMARY KEY (file_id, address)
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS pseudocode (
            file_id       BIGINT NOT NULL,
            address       VARCHAR NOT NULL,
            status        VARCHAR,
            code          VARCHAR,
            error         VARCHAR,
            decompiled_at TIMESTAMP DEFAULT current_timestamp,
            PRIMARY KEY (file_id, address)
        )
    """)


NE_RESOURCE_TYPE_NAMES = {
    1: "RT_CURSOR",
    2: "RT_BITMAP",
    3: "RT_ICON",
    4: "RT_MENU",
    5: "RT_DIALOG",
    6: "RT_STRING",
    7: "RT_FONTDIR",
    8: "RT_FONT",
    9: "RT_ACCELERATOR",
    10: "RT_RCDATA",
    12: "RT_GROUP_CURSOR",
    14: "RT_GROUP_ICON",
    15: "RT_VERSION",
}


class NeDb:
    """Thin query layer over the pipeline's DuckDB file. Read access plus
    the one write path needed for manual pseudocode edits."""

    def __init__(self, path: str):
        self.path = path
        self.con = ne_connect(path)

    def files(self):
        return self.con.execute("""
            SELECT
                f.file_id, f.path, f.is_dll, f.target_os,
                (SELECT count(*) FROM functions fn WHERE fn.file_id = f.file_id) AS n_functions,
                (SELECT count(*) FROM pseudocode p WHERE p.file_id = f.file_id AND p.status = 'ok') AS n_ok,
                (SELECT count(*) FROM pseudocode p WHERE p.file_id = f.file_id AND p.status = 'failed') AS n_failed
            FROM files f
            ORDER BY f.file_id
        """).fetchall()

    def functions(self, file_id: int, status_filter: str = "all", search: str = ""):
        query = """
            SELECT
                fn.address, fn.name, fn.source, fn.size_bytes, fn.num_bbs,
                COALESCE(p.status, 'unreviewed') AS status
            FROM functions fn
            LEFT JOIN pseudocode p ON p.file_id = fn.file_id AND p.address = fn.address
            WHERE fn.file_id = ?
        """
        params = [file_id]

        if status_filter == "ok":
            query += " AND p.status = 'ok'"
        elif status_filter == "failed":
            query += " AND p.status = 'failed'"
        elif status_filter == "unreviewed":
            query += " AND p.status IS NULL"

        if search:
            query += " AND (fn.name ILIKE ? OR fn.address ILIKE ?)"
            like = f"%{search}%"
            params += [like, like]

        query += " ORDER BY fn.address"
        return self.con.execute(query, params).fetchall()

    def pseudocode(self, file_id: int, address: str):
        row = self.con.execute(
            "SELECT status, code, error FROM pseudocode WHERE file_id = ? AND address = ?",
            [file_id, address],
        ).fetchone()
        return row  # (status, code, error) or None

    def save_pseudocode(self, file_id: int, address: str, new_code: str):
        self.con.execute(
            """
            INSERT INTO pseudocode (file_id, address, status, code, error)
            VALUES (?, ?, 'ok', ?, NULL)
            ON CONFLICT (file_id, address) DO UPDATE SET
                status = 'ok', code = excluded.code, error = NULL,
                decompiled_at = current_timestamp()
            """,
            [file_id, address, new_code],
        )
        self.con.commit()

    def segments(self, file_id: int):
        return self.con.execute("""
            SELECT seg_index, seg_type, file_offset, len_in_file, min_alloc,
                   moveable, shareable, preloaded, has_relocs
            FROM segments WHERE file_id = ? ORDER BY seg_index
        """, [file_id]).fetchall()

    def resources(self, file_id: int):
        return self.con.execute("""
            SELECT type_name, type_id, resource_id, file_offset, length
            FROM resources WHERE file_id = ? ORDER BY type_name, resource_id
        """, [file_id]).fetchall()

    def exports(self, file_id: int):
        return self.con.execute("""
            SELECT name, ordinal, source
            FROM exports WHERE file_id = ? ORDER BY ordinal
        """, [file_id]).fetchall()

    def close(self):
        self.con.close()


class NeFileListScreen(Screen):
    """Pick which binary (EXE/DLL) to browse."""

    BINDINGS = [
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, db: NeDb):
        super().__init__()
        self.db = db

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("Select a binary to browse  (Enter to open, q to quit)",
                      id="file_list_title")
        yield DataTable(id="file_table")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#file_table", DataTable)
        table.cursor_type = "row"
        table.add_columns("file_id", "path", "type", "target_os",
                           "functions", "decompiled_ok", "failed")
        rows = self.db.files()
        if not rows:
            self.notify(
                "No files found in this database. Run the parse/decompile "
                "pipeline stages first.",
                severity="warning",
                timeout=8,
            )
        for file_id, path, is_dll, target_os, n_fn, n_ok, n_failed in rows:
            table.add_row(
                str(file_id), path, "DLL" if is_dll else "EXE",
                target_os or "?", str(n_fn), str(n_ok), str(n_failed),
                key=str(file_id),
            )
        table.focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        file_id = int(event.row_key.value)
        self.app.push_screen(NeMainScreen(self.db, file_id))


class NeMainScreen(Screen):
    """Browse functions / pseudocode / segments / resources / exports for
    one selected file."""

    BINDINGS = [
        Binding("escape", "back", "Back to files"),
        Binding("e", "edit_pseudocode", "Edit in $EDITOR"),
        Binding("/", "focus_search", "Search"),
        Binding("1", "filter_all", "All"),
        Binding("2", "filter_ok", "OK"),
        Binding("3", "filter_failed", "Failed"),
        Binding("4", "filter_unreviewed", "Unreviewed"),
        Binding("r", "refresh", "Refresh"),
    ]

    def __init__(self, db: NeDb, file_id: int):
        super().__init__()
        self.db = db
        self.file_id = file_id
        self.status_filter = "all"
        self.search_term = ""
        self.current_address: Optional[str] = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal():
            with Vertical(id="left_pane"):
                yield Input(placeholder="search name/address...", id="search_box")
                yield DataTable(id="func_table")
            with Vertical(id="right_pane"):
                with TabbedContent(initial="pseudocode_tab"):
                    with TabPane("Pseudocode", id="pseudocode_tab"):
                        yield TextArea(
                            "", id="pseudocode_view",
                            read_only=True, show_line_numbers=True,
                        )
                    with TabPane("Segments", id="segments_tab"):
                        yield DataTable(id="segments_table")
                    with TabPane("Resources", id="resources_tab"):
                        yield DataTable(id="resources_table")
                    with TabPane("Exports", id="exports_tab"):
                        yield DataTable(id="exports_table")
        yield Footer()

    def on_mount(self) -> None:
        # Syntax highlighting requires the optional `textual[syntax]` extra
        # (tree-sitter + tree-sitter-languages). Degrade gracefully to
        # plain text if that's not installed rather than crashing the app.
        try:
            self.query_one("#pseudocode_view", TextArea).language = "c"
        except Exception:
            pass
        self.refresh_functions()
        self._populate_segments()
        self._populate_resources()
        self._populate_exports()

    # -- functions list ----------------------------------------------------

    def refresh_functions(self) -> None:
        table = self.query_one("#func_table", DataTable)
        table.clear(columns=True)
        table.cursor_type = "row"
        table.add_columns("address", "name", "source", "size", "status")
        rows = self.db.functions(self.file_id, self.status_filter, self.search_term)
        for address, name, source, size_bytes, num_bbs, status in rows:
            table.add_row(
                address, name or "(unnamed)", source,
                str(size_bytes) if size_bytes is not None else "?",
                status, key=address,
            )
        if rows:
            table.focus()
            self._load_pseudocode(rows[0][0])
        else:
            self.current_address = None
            self.query_one("#pseudocode_view", TextArea).text = "(no functions match this filter)"

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "func_table" and event.row_key is not None:
            self._load_pseudocode(event.row_key.value)

    def _load_pseudocode(self, address: str) -> None:
        self.current_address = address
        row = self.db.pseudocode(self.file_id, address)
        view = self.query_one("#pseudocode_view", TextArea)
        if row is None:
            view.text = (
                f"// No pseudocode recorded yet for {address}\n"
                f"// Run the decompile stage of the pipeline for this function."
            )
        else:
            status, code, error = row
            if status == "ok":
                view.text = code or ""
            else:
                view.text = f"// DECOMPILE FAILED for {address}\n// {error}\n"

    # -- side tabs -----------------------------------------------------------

    def _populate_segments(self) -> None:
        table = self.query_one("#segments_table", DataTable)
        table.add_columns("seg#", "type", "file_offset", "len", "min_alloc",
                           "moveable", "shareable", "preloaded", "relocs")
        for row in self.db.segments(self.file_id):
            table.add_row(*[str(v) for v in row])

    def _populate_resources(self) -> None:
        table = self.query_one("#resources_table", DataTable)
        table.add_columns("type", "type_id", "res_id", "file_offset", "length")
        for row in self.db.resources(self.file_id):
            table.add_row(*[str(v) for v in row])

    def _populate_exports(self) -> None:
        table = self.query_one("#exports_table", DataTable)
        table.add_columns("name", "ordinal", "source")
        for row in self.db.exports(self.file_id):
            table.add_row(*[str(v) for v in row])

    # -- search --------------------------------------------------------------

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search_box":
            self.search_term = event.value
            self.refresh_functions()

    def action_focus_search(self) -> None:
        self.query_one("#search_box", Input).focus()

    # -- filters -------------------------------------------------------------

    def action_filter_all(self) -> None:
        self.status_filter = "all"
        self.refresh_functions()

    def action_filter_ok(self) -> None:
        self.status_filter = "ok"
        self.refresh_functions()

    def action_filter_failed(self) -> None:
        self.status_filter = "failed"
        self.refresh_functions()

    def action_filter_unreviewed(self) -> None:
        self.status_filter = "unreviewed"
        self.refresh_functions()

    def action_refresh(self) -> None:
        self.refresh_functions()

    def action_back(self) -> None:
        self.app.pop_screen()

    # -- edit in $EDITOR -------------------------------------------------------

    def action_edit_pseudocode(self) -> None:
        if self.current_address is None:
            return
        row = self.db.pseudocode(self.file_id, self.current_address)
        existing_code = row[1] if row and row[0] == "ok" else (row[2] if row else "")
        editor = os.environ.get("EDITOR", "nano")

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".c", delete=False, encoding="utf-8"
        ) as tf:
            tf.write(existing_code or "")
            tmp_path = tf.name

        # Suspend the Textual app, run the editor in the real terminal,
        # then resume and reload whatever was saved.
        with self.app.suspend():
            subprocess.run([editor, tmp_path])

        new_code = Path(tmp_path).read_text(encoding="utf-8")
        os.unlink(tmp_path)

        self.db.save_pseudocode(self.file_id, self.current_address, new_code)
        self._load_pseudocode(self.current_address)
        self.refresh_functions()
        self.notify(f"Saved edits for {self.current_address}")


class NeTuiApp(App):
    """Top-level Textual application for the NE decompilation browser."""

    CSS = """
    #left_pane {
        width: 45%;
        border-right: solid $primary;
    }
    #right_pane {
        width: 55%;
    }
    #search_box {
        margin: 0 0 1 0;
    }
    #file_list_title {
        padding: 1;
        text-style: bold;
    }
    DataTable {
        height: 1fr;
    }
    TextArea {
        height: 1fr;
    }
    """

    TITLE = "NE Decompilation Browser"

    def __init__(self, db_path: str):
        super().__init__()
        self.db = NeDb(db_path)

    def on_mount(self) -> None:
        self.push_screen(NeFileListScreen(self.db))

    def on_unmount(self) -> None:
        self.db.close()


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="dataview",
        description="Terminal UI for viewing and managing CSV/TSV/PSV/JSON/Parquet/"
        "Excel/DuckDB/SQLite data with DuckDB SQL.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="File(s) to load, or '-' to read from stdin (e.g. a curl/wget pipe). "
        "Ignored in --mode ne-decomp.",
    )
    parser.add_argument(
        "--format",
        "-f",
        default=None,
        help=(
            "Force the file format instead of guessing from the extension "
            f"(or sniffing stdin). One of: {', '.join(supported_extensions())}"
        ),
    )
    parser.add_argument(
        "--sql",
        default=None,
        help="Run this query immediately on startup instead of the default preview.",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Attach DuckDB/SQLite sources read-only, disabling cell editing.",
    )
    parser.add_argument(
        "--mode",
        choices=["generic", "ne-decomp"],
        default="generic",
        help="'generic' (default): browse/edit any supported file. "
        "'ne-decomp': the jungle-games-decomp NE decompilation browser (needs --db).",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to a DuckDB file with the NE decompilation schema. Only used "
        "with --mode ne-decomp (default: ne_analysis.duckdb).",
    )
    parser.add_argument(
        "--list-formats",
        action="store_true",
        help="Print supported file extensions and exit.",
    )
    return parser.parse_args(argv)


def _run_ne_decomp(args: argparse.Namespace) -> int:
    db_path = args.db or "ne_analysis.duckdb"
    if not Path(db_path).exists():
        print(
            f"NOTE: {db_path} does not exist yet — it will be created with "
            f"empty tables. Run the parse/decompile pipeline stages to "
            f"populate it with real data.",
            file=sys.stderr,
        )
    app = NeTuiApp(db_path)
    app.run()
    return 0


def _run_generic(args: argparse.Namespace) -> int:
    if not args.paths:
        print("dataview: at least one file path (or '-' for stdin) is required.", file=sys.stderr)
        return 2

    if any(p == "-" for p in args.paths) and sys.stdin.isatty():
        print(
            "dataview: '-' was given but stdin is a terminal (nothing piped in).",
            file=sys.stderr,
        )
        return 2

    global _ATTACH_READ_ONLY
    _ATTACH_READ_ONLY = args.read_only

    try:
        sources, temp_files = build_sources(args.paths, args.format)
    except (FileNotFoundError, ValueError) as exc:
        print(f"dataview: {exc}", file=sys.stderr)
        return 2

    load_result = load_all(sources)
    load_result.temp_files = temp_files

    if not load_result.tables:
        print("dataview: nothing could be loaded.", file=sys.stderr)
        for err in load_result.errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    app = DataView(sources, load_result)
    if args.sql:
        # Seed the first query; on_mount still runs but we override after.
        original_mount = app.on_mount

        def patched_mount() -> None:
            original_mount()
            app.query_one("#sql-input", Input).value = args.sql
            app.current_table = None
            app.run_query(args.sql)

        app.on_mount = patched_mount  # type: ignore[method-assign]

    try:
        app.run()
    finally:
        for tmp in temp_files:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])

    if args.list_formats:
        print("\n".join(supported_extensions()))
        return 0

    if args.mode == "ne-decomp":
        return _run_ne_decomp(args)

    return _run_generic(args)


if __name__ == "__main__":
    raise SystemExit(main())
