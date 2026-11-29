"""Portable document snapshots, explicit table bindings, and read-only SQL evidence.

This module does not decide audit status or select customer templates.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from documents.original import check_snapshot_size, digest, snapshot
from documents.read_limits import ReadLimits, preflight
from documents.table.address import col_number
from documents.table.reader import EvidenceBudget, TableReader


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate published rule JSON key")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError("Non-finite published rule JSON number")


def source_snapshot(filename: str | Path, *, limits: ReadLimits | None = None) -> dict[str, Any]:
    """Open a frozen document or the published rule source supplied to a Deep guest."""
    path = Path(filename)
    if path.suffix.lower() != ".json":
        return snapshot(path, limits=limits)
    limits = limits or ReadLimits()
    preflight(path, limits)
    result: dict[str, Any] = {"source": {"file": path.name, "sha256": digest(path), "format": ".json"}, "reader_parameters": dict(vars(limits)), "tables": [], "limitations": []}
    try:
        published = json.loads(path.read_bytes(), object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
    except (UnicodeError, ValueError) as exc:
        raise ValueError("Invalid published rule JSON") from exc
    if not isinstance(published, dict) or published.get("kind") != "published_rule":
        raise ValueError("Expected a published rule source")
    body = published.get("rule_body")
    clauses = published.get("clauses")
    version = published.get("rule_version_id")
    if (
        not isinstance(version, str)
        or not version.strip()
        or not isinstance(body, dict)
        or not isinstance(body.get("rules"), list)
        or not isinstance(clauses, list)
        or not 1 <= len(clauses) <= 256
        or clauses != body["rules"]
    ):
        raise ValueError("Published rule body and clauses differ")
    ids: set[str] = set()
    for clause in clauses:
        if not isinstance(clause, dict):
            raise ValueError("Invalid published rule clause")
        clause_id, text = clause.get("id"), clause.get("rule_to_check")
        if not isinstance(clause_id, str) or not clause_id.strip() or clause_id in ids or not isinstance(text, str) or not text.strip():
            raise ValueError("Invalid published rule clause")
        ids.add(clause_id)
    result.update(kind="published_rule", rule_version_id=version, rule_body=body, clauses=clauses)
    if "origin" in published:
        origin = published["origin"]
        if not isinstance(origin, dict) or not isinstance(origin.get("file_version_id"), str) or not origin["file_version_id"].strip():
            raise ValueError("Invalid published rule provenance")
        result["origin"] = origin
    check_snapshot_size(result, limits)
    return result


def save(path: str | Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def table_window(table: dict[str, Any], rows: list[int], columns: list[int], *, budget: EvidenceBudget | None = None) -> dict[str, Any]:
    """Show a source-addressed window without repeating merged observations.

    Ordinary known null cells use an explicit default within the selection.
    All other observed metadata stays on the cell; merges or aliases retain
    each selected position, including anchors outside the requested window.
    This view never changes the snapshot or the evaluator's reading range.
    """

    rows = list(dict.fromkeys(row for row in rows if 1 <= row <= table["rows"]))
    columns = list(dict.fromkeys(column for column in columns if 1 <= column <= table["cols"]))
    reader = TableReader(table, budget if budget is not None else EvidenceBudget())
    merges = [span for span in table.get("merges", []) if any(span[0] <= row <= span[2] for row in rows) and any(span[1] <= column <= span[3] for column in columns)]
    cells: dict[str, dict[str, Any]] = {}
    aliases: dict[str, str] = {}
    default = {"value": None, "state": "known"}
    for row in rows:
        for column in columns:
            item = reader.cell(row, column)
            address, anchor, merge = item.pop("cell"), item.pop("anchor"), item.pop("merge")
            if item == default and address == anchor and merge is None:
                continue
            # Python dict equality would collapse False/0 and 1/1.0. Display
            # deduplication must preserve the native JSON scalar representation.
            observed_json = json.dumps(item, sort_keys=True)
            if address != anchor and merge is None:
                original_anchor = {key: value for key, value in table["cells"].get(anchor, default).items() if key != "anchor"}
                cells.setdefault(anchor, original_anchor)
                if observed_json != json.dumps(original_anchor, sort_keys=True):
                    cells[address] = {**item, "anchor": anchor}
                    continue
            if anchor not in cells:
                cells[anchor] = item
            elif json.dumps(cells[anchor], sort_keys=True) != observed_json:
                # Preserve unexpected per-position metadata instead of letting
                # grouping silently choose one of two different observations.
                cells[address] = {**item, "anchor": anchor}
                continue
            if address != anchor and merge is None:
                aliases[address] = anchor
    return {
        **{key: value for key, value in table.items() if key not in {"id", "rows", "cols", "cells", "merges"}},
        "table": table["id"],
        "rows": table["rows"],
        "cols": table["cols"],
        "selection": {"rows": rows, "columns": columns},
        "default_cell": default,
        "merges": merges,
        "cells": cells,
        "aliases": aliases,
    }


def sequence(text: str) -> list[int]:
    values: list[int] = []
    for part in text.split(","):
        start, *end = part.split(":")
        first, last = int(start), int(end[0]) if end else int(start)
        if first < 1 or last < first:
            raise ValueError("Rows must be positive and increasing")
        values.extend(range(first, last + 1))
    return list(dict.fromkeys(values))


def bind(data: dict[str, Any], config: dict[str, Any], *, budget: EvidenceBudget | None = None) -> dict[str, Any]:
    """Materialize one reviewed physical Binding, including unknowns.

    Imports are local because bindings/evidence also use this module's cell readers.
    No second SQL binding schema or row-selection policy is introduced here.
    """
    from documents.table.reader import EvidenceBudget

    from audit.bindings import Binding, binding_scope
    from audit.evidence import cell_locator, resolve

    binding = Binding.model_validate(config)
    budget = budget if budget is not None else EvidenceBudget()
    table = binding_scope(binding, data, budget)
    reader = TableReader(table, budget)
    rows = range(binding.first_row, binding.last_row + 1)
    columns = {name: col_number(column) for name, column in binding.columns.items()}
    header_paths = {}
    for name, column in columns.items():
        parts, seen = [], set()
        for row in binding.header_rows:
            item = reader.cell(row, column)
            if item["anchor"] not in seen and item["value"] is not None:
                parts.append(item)
                seen.add(item["anchor"])
        header_paths[name] = parts
    records: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    for row in rows:
        budget.consume(1)
        record: dict[str, Any] = {"row_id": row, "scope_state": "known", "values": {}, "states": {}, "evidence": {}}
        for name, column in columns.items():
            item = reader.cell(row, column)
            locator = cell_locator(data["source"]["format"], binding.table, row, column)
            if data["source"]["format"] == ".pdf" and item["state"] == "known":
                resolve(data, locator, budget)
            record["values"][name] = item["value"]
            record["states"][name] = item["state"]
            record["evidence"][name] = {**item, "citation": {"document_id": binding.document_id, "locator": locator.model_dump(mode="json")}}
            if item["state"] != "known":
                unknown.append({"row_id": row, "field": name, "state": item["state"]})
        for name, hole in binding.field_holes.items():
            record["values"][name] = None
            record["states"][name] = hole.state
            unknown.append({"row_id": row, "field": name, "state": hole.state})
        records.append(record)
    return {
        "source": data["source"],
        "binding": binding.model_dump(mode="json"),
        "header_paths": header_paths,
        "candidate_row_count": len(rows),
        "selected_row_count": len(records),
        "unknown_cells": unknown,
        "unresolved_rows": [],
        "records": records,
    }


def run_queries(tables: dict[str, Any], queries: list[dict[str, Any]]) -> dict[str, Any]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.create_function("empty", 1, lambda v: int(v is None or not str(v).strip()))
    connection.create_function("norm", 1, lambda v: " ".join(str(v).split()).casefold() if v is not None else None)
    inventory = {}
    for alias, table in tables.items():
        if not re.fullmatch("[a-z][a-z0-9_]*", alias):
            raise ValueError("SQL table alias must be snake_case")
        fields = [*table["binding"]["columns"], *table["binding"]["field_holes"]]
        invalid_names = any(not name or "\x00" in name or name.casefold() in ("row_id", "evidence_json", "states_json", "scope_state") for name in fields)
        if invalid_names or len({name.casefold() for name in fields}) != len(fields):
            raise ValueError("Invalid SQL field")
        column_sql = ",".join('"' + name.replace('"', '""') + '"' for name in fields)
        connection.execute(f'CREATE TABLE "{alias}" (row_id INTEGER, {column_sql}, evidence_json TEXT, states_json TEXT, scope_state TEXT)')
        for record in table["records"]:
            values = [
                record["row_id"],
                *[record["values"][name] for name in fields],
                json.dumps(record["evidence"], ensure_ascii=False),
                json.dumps(record["states"], ensure_ascii=False),
                record["scope_state"],
            ]
            connection.execute(f'INSERT INTO "{alias}" VALUES ({",".join("?" for _ in values)})', values)
        inventory[alias] = {"source": table["source"], "rows": len(table["records"]), "unknown_cells": table["unknown_cells"], "unresolved_rows": table["unresolved_rows"]}
    connection.commit()
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    connection.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY)
    results = []
    for query in queries:
        ticks = 0

        def progress() -> bool:
            nonlocal ticks
            ticks += 1
            return ticks > 10000

        connection.set_progress_handler(progress, 1000)
        try:
            cursor = connection.execute(query["sql"])
            results.append({"id": query["id"], "sql": query["sql"], "rows": [dict(row) for row in cursor], "error": None})
        except sqlite3.Error as error:
            results.append({"id": query["id"], "sql": query["sql"], "rows": None, "error": str(error)})
    connection.close()
    return {"tables": inventory, "queries": results, "warning": "SQL rows are evidence only. Check binding, prerequisites, unknown cells and empty-scope policy before assigning audit status."}


def _print_view(data: dict[str, Any], args: argparse.Namespace) -> None:
    if args.offset < 0 or args.max_bytes < 4096:
        raise ValueError("View offset must be non-negative and max-bytes at least 4096")
    records: list[dict[str, Any]] = []
    if data.get("pages") and args.table is None:
        pages = sequence(args.pages)
        records.extend({**page, "kind": "page"} for page in data["pages"] if page["page"] in pages)
    else:
        tables = [table for table in data["tables"] if args.table is None or table["id"] == args.table]
        if args.table is not None and not tables:
            raise ValueError(f"Table not found: {args.table}")
        for table in tables:
            columns = list(range(1, table["cols"] + 1))
            if args.columns is not None:
                limits = args.columns.split(":")
                if len(limits) > 2 or any(not re.fullmatch(r"[A-Za-z]{1,3}", item) for item in limits):
                    raise ValueError("Choose one column or an inclusive column range")
                first, last = col_number(limits[0].upper()), col_number(limits[-1].upper())
                if not 1 <= first <= last <= table["cols"]:
                    raise ValueError("Column selection is outside the table")
                columns = list(range(first, last + 1))
            window = table_window(table, sequence(args.rows), columns)
            records.append({"kind": "table", **{key: value for key, value in window.items() if key not in {"merges", "cells", "aliases"}}})
            records.extend({"kind": "merge", "table": table["id"], "range": span} for span in window["merges"])
            records.extend({"kind": "alias", "table": table["id"], "cell": cell, "anchor": anchor} for cell, anchor in window["aliases"].items())
            records.extend({"kind": "cell", "table": table["id"], "cell": cell, **item} for cell, item in window["cells"].items())

    # Stable fragments make even one unusually large cell or PDF page readable
    # within a tool response. Offsets count these display records, never rows.
    # Joining all parts reconstructs the exact original JSON record.
    lines: list[str] = []
    for record_id, record in enumerate(records):
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        if len(line.encode("utf-8")) <= 2048:
            lines.append(line)
            continue
        parts = [line[start : start + 256] for start in range(0, len(line), 256)]
        lines.extend(
            json.dumps({"kind": "json_fragment", "record_id": record_id, "part": part, "parts": len(parts), "text": text}, ensure_ascii=False, separators=(",", ":")) for part, text in enumerate(parts)
        )
    if args.offset > len(lines):
        raise ValueError("View offset is outside the selected records")
    header = {
        "kind": "view",
        "document_id": args.document,
        "source": data["source"],
        "selection": {"table": args.table, "rows": args.rows, "columns": args.columns, "pages": args.pages},
        "offset": args.offset,
        "total_records": len(lines),
    }
    used = max(len(json.dumps({**header, "next_offset": end}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1 for end in (None, len(lines)))
    if used > args.max_bytes:
        raise ValueError("View metadata exceeds max-bytes; narrow the selection or increase max-bytes")
    selected = []
    for line in lines[args.offset :]:
        size = len(line.encode("utf-8")) + 1
        if used + size > args.max_bytes:
            break
        selected.append(line)
        used += size
    if not selected and args.offset < len(lines):
        raise ValueError("View record exceeds remaining max-bytes; increase max-bytes")
    end = args.offset + len(selected)
    header["next_offset"] = end if end < len(lines) else None
    print(json.dumps(header, ensure_ascii=False, separators=(",", ":")))
    for line in selected:
        print(line)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect", help="Read files once into source-addressed JSON snapshots")
    inspect.add_argument("files", nargs="+")
    inspect.add_argument("--out-dir", required=True)
    view = commands.add_parser("view", help="Print only requested snapshot rows or PDF pages")
    view.add_argument("snapshot", help="A single snapshot, or the frozen documents.json index")
    view.add_argument("--document", help="Exact document_id when reading the frozen index")
    view.add_argument("--table")
    view.add_argument("--rows", default="1:12")
    view.add_argument("--columns", help="One column or an inclusive column range, such as A or B:F")
    view.add_argument("--pages", default="1")
    view.add_argument("--offset", type=int, default=0, help="Display record offset from the previous page's next_offset")
    view.add_argument("--max-bytes", type=int, default=16000, help="Maximum UTF-8 stdout bytes including page metadata (minimum 4096)")
    binding = commands.add_parser("bind", help="Apply a reviewed per-document table binding")
    binding.add_argument("documents", help="Frozen documents.json, keyed by document_id")
    binding.add_argument("--binding", required=True, help="One physical Binding as JSON")
    binding.add_argument("--out", required=True)
    query = commands.add_parser("query", help="Execute SELECT queries on bound tables; never assigns PASS")
    query.add_argument("--table", action="append", required=True, help="alias=bound-table.json")
    query.add_argument("--queries", required=True, help="JSON array of {id,sql}")
    query.add_argument("--out", required=True)
    args = parser.parse_args()
    if args.command == "inspect":
        for filename in args.files:
            data = source_snapshot(filename)
            output = Path(args.out_dir) / (Path(filename).name + ".json")
            if output.exists() and json.loads(output.read_text())["source"] != data["source"]:
                raise ValueError("Output name collision: use a separate output directory")
            save(output, data)
            print(
                json.dumps(
                    {
                        "snapshot": str(output),
                        "source": data["source"],
                        "tables": [{k: t[k] for k in ("id", "rows", "cols")} for t in data["tables"]],
                        "pages": len(data.get("pages", [])),
                        "limitations": data["limitations"],
                    },
                    ensure_ascii=False,
                )
            )
    elif args.command == "view":
        data = json.loads(Path(args.snapshot).read_text())
        if args.document is not None:
            selected_document = data.get(args.document) if isinstance(data, dict) else None
            if not isinstance(selected_document, dict) or not isinstance(selected_document.get("tables"), list) or not isinstance(selected_document.get("source"), dict):
                raise ValueError("Document identity is not in the frozen index")
            data = selected_document
        elif not isinstance(data, dict) or not isinstance(data.get("tables"), list) or not isinstance(data.get("source"), dict):
            raise ValueError("Choose a frozen document_id with --document")
        _print_view(data, args)
    elif args.command == "bind":
        from audit.bindings import Binding

        selected = Binding.model_validate_json(Path(args.binding).read_text())
        documents = json.loads(Path(args.documents).read_text())
        if selected.document_id not in documents:
            raise ValueError("Binding document outside frozen submission")
        data = bind(documents[selected.document_id], selected.model_dump(mode="json"))
        save(args.out, data)
        print(
            json.dumps(
                {
                    "output": args.out,
                    "binding_id": data["binding"]["id"],
                    "rows": data["selected_row_count"],
                    "unknown_cells": len(data["unknown_cells"]),
                    "unresolved_rows": len(data["unresolved_rows"]),
                },
                ensure_ascii=False,
            )
        )  # noqa: E501
    else:
        query_tables = {}
        for item in args.table:
            alias, filename = item.split("=", 1)
            if alias in query_tables:
                raise ValueError(f"Duplicate table alias: {alias}")
            query_tables[alias] = json.loads(Path(filename).read_text())
        data = run_queries(query_tables, json.loads(Path(args.queries).read_text()))
        save(args.out, data)
        print(
            json.dumps(
                {
                    "output": args.out,
                    "tables": {name: {"rows": item["rows"], "unknown_cells": len(item["unknown_cells"]), "unresolved_rows": len(item["unresolved_rows"])} for name, item in data["tables"].items()},
                    "queries": [{"id": q["id"], "row_count": len(q["rows"]) if q["rows"] is not None else None, "error": q["error"]} for q in data["queries"]],
                },
                ensure_ascii=False,
            )
        )
        if any(q["error"] for q in data["queries"]):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
