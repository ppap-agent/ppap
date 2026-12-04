"""What the panel draws, read in one go: `eval.py status` plus, per batch, each file and each of its clauses.

    python progress.py <eval.py> <RUN>

A clause is `todo`, `running` (begun in the container now at work), `again` (begun in an earlier sitting and
cut off: audited again), `unaudited` (ended without a verdict) or `done` with its verdict. Times are epoch
seconds: `start` when its current attempt began, `end` when its verdict was written. Only reads the run's files.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


def _load(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("pure_audit_eval", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _since(bench: Any, name: str) -> float | None:
    """When the container now at work started, or None when none is."""
    if bench._container_state(name) != "running":
        return None
    done = bench.subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", bench._container(name)], capture_output=True, text=True)
    stamp = done.stdout.strip()
    return bench._clock(stamp).timestamp() if stamp else None


def _clause(folder: Path, since: float | None) -> dict[str, Any]:
    result = folder / "result.json"
    begun = _mtime(folder / "logs" / "audit.err")
    if result.is_file():
        row = json.loads(result.read_text(encoding="utf-8"))["row"]
        cell: dict[str, Any] = {"state": "unaudited" if row.get("unaudited") else "done", "end": _mtime(result)}
        if not row.get("unaudited"):
            cell["verdict"] = row.get("status", "")
        if begun is not None and begun <= cell["end"]:
            cell["start"] = begun
        return cell
    if begun is None:
        return {"state": "todo"}
    if since is not None and begun >= since - 5:
        return {"state": "running", "start": begun, "touched": _mtime(folder / "logs" / "audit.jsonl") or begun}
    return {"state": "again"}


def detail(out: Path, since: float | None) -> list[dict[str, Any]]:
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    width = max(2, len(str(len(meta["batches"]))))
    batches = []
    for number, batch in enumerate(meta["batches"], 1):
        work = out / f"batch-{number:0{width}d}"
        spec = json.loads((work / "batch.json").read_text(encoding="utf-8")) if (work / "batch.json").is_file() else {"targets": []}
        names = json.loads((work / "names.json").read_text(encoding="utf-8")) if (work / "names.json").is_file() else {}
        files = []
        # The auditor keeps a clause under the target's place among the batch's targets, not under its file's name.
        for place, target in enumerate(spec["targets"], 1):
            folder = work / "audits" / f"{place:02d}"
            files.append(
                {
                    "file": names.get(target["name"], target["name"]),
                    "type": target["document_type"],
                    "clauses": [{"id": rule["id"], **_clause(folder / re.sub(r"[^0-9A-Za-z]+", "-", rule["id"]), since)} for rule in target["rules"]["rules"]],
                }
            )
        batches.append({"batch": batch, "files": files})
    return batches


def main() -> None:
    bench = _load(Path(sys.argv[1]).resolve())
    name = sys.argv[2]
    now = bench.state(name)
    if now["state"] != "absent":
        since = _since(bench, name)
        now["since"] = since
        now["now"] = datetime.now().timestamp()
        now["detail"] = detail(bench.HERE / "runs" / name, since)
    print(json.dumps(now, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
