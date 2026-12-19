"""Compact SQLite by explicit rowid copies, never VACUUM-renumber business records."""

import hashlib
import sqlite3
from pathlib import Path


def _quote(value):
    return '"' + value.replace('"', '""') + '"'


def _layout(conn, name, sql):
    columns = [r[1] for r in conn.execute("PRAGMA table_xinfo(" + _quote(name) + ")") if r[6] == 0]
    rowid = "WITHOUT ROWID" not in sql.upper()
    selected = (["_rowid_"] if rowid else []) + columns
    order = "_rowid_" if rowid else ",".join(_quote(c) for c in columns)
    return selected, "SELECT " + ",".join(_quote(c) for c in selected) + " FROM " + _quote(name) + " ORDER BY " + order


def table_fingerprint(conn, query):
    count, digest = 0, hashlib.sha256()
    for row in conn.execute(query):
        digest.update(repr(tuple(row)).encode("utf-8"))
        digest.update(b"\n")
        count += 1
    return dict(rows=count, sha256=digest.hexdigest())


def compact_into(source, destination):
    source, destination = Path(source).resolve(strict=True), Path(destination).resolve()
    if destination.exists():
        raise ValueError("compaction destination already exists")
    with destination.open("xb"):
        pass
    original = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    output = sqlite3.connect(destination)
    try:
        original.execute("BEGIN")
        schema = original.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid").fetchall()
        if any("VIRTUAL TABLE" in r[3].upper() for r in schema):
            raise ValueError("virtual-table compaction requires a separate adapter")
        for pragma in ("application_id", "user_version", "page_size"):
            output.execute(f"PRAGMA {pragma}=" + str(original.execute("PRAGMA " + pragma).fetchone()[0]))
        output.execute("PRAGMA foreign_keys=OFF")
        output.execute("BEGIN IMMEDIATE")
        tables = [(name, sql) for kind, name, _, sql in schema if kind == "table" and not name.startswith("sqlite_")]
        for _name, sql in tables:
            output.execute(sql)
        results = {}
        for name, sql in tables:
            selected, query = _layout(original, name, sql)
            statement = "INSERT INTO " + _quote(name) + "(" + ",".join(_quote(c) for c in selected) + ") VALUES (" + ",".join("?" for _ in selected) + ")"
            reader = original.execute(query)
            while rows := reader.fetchmany(128):
                output.executemany(statement, rows)
            results[name] = table_fingerprint(original, query)
            if table_fingerprint(output, query) != results[name]:
                raise ValueError("compaction changed row contents/rowids: " + name)
        if original.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
            output.execute("DELETE FROM sqlite_sequence")
            output.executemany("INSERT INTO sqlite_sequence VALUES (?,?)", original.execute("SELECT * FROM sqlite_sequence"))
        for kind, name, _, sql in schema:
            if kind != "table" and not name.startswith("sqlite_"):
                output.execute(sql)
        output.commit()
        if output.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or output.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("compacted database integrity failed")
        # Runtime readers and the worker require WAL concurrency. Staging may
        # use DELETE, but a compacted runtime must not inherit that staging mode.
        if original.execute("PRAGMA application_id").fetchone()[0] == 1095653460:
            output.execute("PRAGMA journal_mode=WAL")
        output.close()
        return dict(status="passed", source_bytes=source.stat().st_size, compact_bytes=destination.stat().st_size,
                    original_rowids_preserved=True, tables=results)
    except BaseException:
        output.close()
        destination.unlink(missing_ok=True)
        raise
    finally:
        original.close()
