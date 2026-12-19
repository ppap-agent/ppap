"""Run the auditor over a benchmark and read its verdicts against the reference.

    eval.py run --batch NAME [--batch NAME ...] [--name RUN] [--repeat 3]
    eval.py run --corpus li --all
    eval.py report RUN [RUN ...] [--deep bench/deep-audit/runs/NAME]

A run is one container named after it, so it can be left alone and steered from outside:

    eval.py run ... --name RUN --detach     start it and return
    eval.py status RUN [--detail]           where it stands, as JSON; --detail adds each file and clause
    eval.py runs                            every run, newest first, and what a new full run would audit, as JSON
    eval.py pause RUN                       wind down: sittings under way finish, no new one starts
    eval.py stop RUN                        stop now: clauses under way are audited again next time
    eval.py resume RUN                      take it up again with the options it was started with
    eval.py resume RUN --batch NAME ...     take up only these of its batches first; a later resume does the rest
    eval.py resume RUN --concurrency 12     take it up again with more (or fewer) auditors at once
    eval.py finish RUN                      after it ended on its own: keep its log, write the report

A UAES benchmark is audited against the rule mainline; its reference judgments are a
model's, so the report shows differences, not accuracy.
A corpus (``assets/corpus/<customer>-oracle.csv``) carries a person's judgments on that customer's samples.
"""

from __future__ import annotations

import argparse
import csv
import filecmp
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from audit.presets import customer_presets
from auditor.coding import CODING_KEYS, coding_settings
from auditor.run import recover_interrupted, target_result
from dotenv import dotenv_values

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BENCHMARK = ROOT / "assets/uaes/benchmarks/HEAD"
CORPUS = ROOT / "assets" / "corpus"
PRICES = ROOT / "bench" / "deep-audit" / "prices.json"
STATUS = {"PASS": "通过", "NG": "不通过", "NA": "不适用", "UNABLE": "待确认"}


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _main_checkout() -> Path:
    """Where the untracked .env lives: the main checkout, also when this runs from a worktree."""
    common = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True, check=True).stdout.strip()
    return Path(common).parent


def _benchmark() -> dict[str, Any]:
    """UAES HEAD. Only the host sees the expected rows and the model's judgments."""
    batches = _jsonl(BENCHMARK / "batches.jsonl")
    inventory = _jsonl(BENCHMARK / "file-inventory.jsonl")
    expected = _jsonl(BENCHMARK / "expected-rows.jsonl")
    reference = _jsonl(BENCHMARK / "reference-judgments.jsonl")
    # The clause files audits are given: where the compiled presets say UAES's mainline is (scripts/compile_preset_rules.py).
    clauses = (ROOT / next(preset.source_path for preset in customer_presets() if preset.customer == "UAES")).parent
    rules = {}
    for path in sorted(clauses.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        for rule in document["rules"]:
            rules[rule["id"]] = {"id": rule["id"], "category": rule.get("category", ""), "rule_to_check": rule["rule_to_check"], "title": document["title"]}
    files: dict[str, list[str]] = defaultdict(list)
    for row in inventory:
        files[row["batch"]].append(row["file"])
    targets: dict[tuple[str, str], dict[str, Any]] = {}
    for row in expected:
        rule = rules[row["clause"]]
        target = targets.setdefault((row["batch"], row["file"]), {"document_type": row["document_type"], "title": rule["title"], "rules": []})
        target["rules"].append({key: rule[key] for key in ("id", "category", "rule_to_check")})
    return {
        "label": f"UAES 基准 HEAD，按规则主线（{clauses.relative_to(ROOT)}）",
        # Bind a sitting to the rules, scope and reference it started with, even in an uncommitted checkout.
        "baseline": hashlib.sha256(json.dumps([rules, batches, inventory, expected, reference], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12],
        "human": False,
        "batches": [row["batch"] for row in batches],
        "files": dict(files),
        "targets": targets,
        "reference": {(row["batch"], row["file"], row["clause"]): {"verdict": row["verdict"], "reason": row["reason"]} for row in reference},
    }


def _corpus(customer: str) -> dict[str, Any]:
    """One customer's samples with a person's judgment on every clause: a batch is one submitted combination."""
    cases, oracle, reviewed = (CORPUS / f"{customer}-cases.csv", CORPUS / f"{customer}-oracle.csv", CORPUS / f"{customer}-reviewed-rules.json")
    if not cases.is_file() or not oracle.is_file() or not reviewed.is_file():
        sys.exit(f"没有 {customer} 的人工判定表")
    suites = json.loads(reviewed.read_text(encoding="utf-8"))
    files: dict[str, list[str]] = defaultdict(list)
    targets: dict[tuple[str, str], dict[str, Any]] = {}
    sources = {}
    with cases.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            files[row["组合ID"]].append(row["原件"])
            sources[(row["组合ID"], row["文件ID"])] = row["原件"]
            if row["角色"] == "target":
                suite = suites[row["Suite版本"]]
                wanted = set(row["Binding"].split(";"))
                targets[(row["组合ID"], row["原件"])] = {
                    "document_type": suite["document_type"],
                    "title": suite["rules"]["title"],
                    "rules": [{key: rule.get(key, "") for key in ("id", "category", "rule_to_check")} for rule in suite["rules"]["rules"] if rule["id"] in wanted],
                }
    reference = {}
    judges: Counter[str] = Counter()
    with oracle.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            judges[row["判定人"]] += 1
            reference[(row["组合ID"], sources[(row["组合ID"], row["文件ID"])], row["条款ID"])] = {"verdict": row["人工真值"], "reason": row["人工判定依据"], "gap": row["已知差距"]}
    return {
        "label": f"{customer} 人工判定表（判定人：{'、'.join(judges)}）",
        "human": not any("LLM" in judge for judge in judges),
        "batches": list(files),
        "files": dict(files),
        "targets": targets,
        "reference": reference,
    }


def _check_baseline(meta: dict[str, Any], given: dict[str, Any]) -> None:
    if meta.get("baseline") != given.get("baseline"):
        sys.exit("原运行与当前 UAES 条文或基准不同，请查看原报告或另起运行")


def compared(meta: dict[str, Any]) -> dict[str, Any]:
    given = _corpus(meta["corpus"]) if meta.get("corpus") else _benchmark()
    only = set(meta.get("only") or [])
    rows = {tuple(row) for row in meta.get("rows") or []}
    if only or rows:

        def selected(key: tuple[str, str, str]) -> bool:
            return (not only or key[2] in only) and (not rows or key in rows)

        # Keep related clauses available when a session audits only a subset.
        for (batch, source), target in given["targets"].items():
            target["context"] = target["rules"]
            target["rules"] = [rule for rule in target["context"] if selected((batch, source, rule["id"]))]
        given["reference"] = {key: row for key, row in given["reference"].items() if selected(key)}
        if rows:
            given["batches"] = [batch for batch in given["batches"] if any(row[0] == batch for row in rows)]
    return given


def prepare(given: dict[str, Any], batch: str, out: Path) -> dict[str, str]:
    """Lay out one batch for the auditor. Returns the auditor's file name → repository path.

    Files get neutral names: sample file and folder names describe planted defects, and a name is
    not evidence. The host selects clauses by document type but does not reveal that assignment.
    """
    if batch not in given["files"]:
        sys.exit(f"没有批次 {batch}")
    names, files = {}, []
    for number, source_path in enumerate(sorted(given["files"][batch]), 1):
        name = f"{number:02d}{Path(source_path).suffix.lower()}"
        names[name] = source_path
        files.append({"name": name, "path": f"files/{name}"})
    targets = []
    for name, source_path in names.items():
        target = given["targets"].get((batch, source_path))
        if target and target["rules"]:
            rules = {"rules": target["rules"]}
            if "context" in target:
                rules["context"] = target["context"]
            targets.append({"name": name, "rules": rules})
    spec = {"files": files, "targets": targets}
    manifest = out / "batch.json"
    if manifest.exists():
        if json.loads(manifest.read_text(encoding="utf-8")) != spec:
            sys.exit("已有批次的条款或审核范围不同，请另取运行名")
        _check_originals(out, names)
        return names
    (out / "files").mkdir(parents=True, exist_ok=True)
    for name, source in names.items():
        shutil.copyfile(ROOT / source, out / "files" / name)
        (out / "files" / name).chmod(0o444)
    manifest.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    return names


def _check_originals(work: Path, names: dict[str, str]) -> None:
    if json.loads(_names(work).read_text(encoding="utf-8")) != names or not all(filecmp.cmp(ROOT / source, work / "files" / name, shallow=False) for name, source in names.items()):
        sys.exit("本批原件或编号有变，请重新阅卷")


def _reuse_reading(previous: Path, work: Path, names: dict[str, str], *, with_dossier: bool) -> None:
    """Share views of identical originals. A run without readers gets no previous notes or sessions."""
    _check_originals(previous, names)
    snapshot = previous / "dossier-v0.jsonl"
    if with_dossier and not snapshot.exists():
        sys.exit("本批阅卷尚未完成")
    if (previous / "cache").is_dir():
        shutil.copytree(previous / "cache", work / "cache")
    if not with_dossier:
        return
    shutil.copyfile(snapshot, work / "dossier.jsonl")
    for step in previous.glob("read/*/step.json"):
        dest = work / step.relative_to(previous)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps({**json.loads(step.read_text(encoding="utf-8")), "reused": True}, ensure_ascii=False), encoding="utf-8")


def _names(work: Path) -> Path:
    # Completed runs can still have the mapping beside their originals.
    return work / "names.json" if (work / "names.json").is_file() else work.with_suffix(".names.json")


def _control(out: Path) -> Path:
    return out / "control" if (out / "control").is_dir() else out


def _environment(main: Path) -> dict[str, str]:
    """Pass only Coding and transcription settings to the auditor container."""
    values = dotenv_values(main / ".env")
    keys = (*CODING_KEYS, "PPAP_MODEL_VISION_API_KEY", "PPAP_MODEL_VISION_BASE_URL", "PPAP_MODEL_VISION_MODEL", "PPAP_MODEL_VISION_REASONING_EFFORT")
    for line in (ROOT / "deploy" / "tke" / "current.yaml").read_text(encoding="utf-8").splitlines():
        key, _, value = line.strip().partition(":")
        if key == "PPAP_MODEL_VISION_REASONING_EFFORT":
            values.setdefault(key, value.strip().strip('"'))
    return {key: os.environ.get(key, values.get(key) or "") for key in keys}


def _check_settings(meta: dict[str, Any], model: str, effort: str, vision: dict[str, str] | None = None) -> None:
    if meta["model"] != model or meta["thinking"] != effort or meta.get("hard_thinking", effort) != effort:
        sys.exit("已有结果的 Coding 模型或推理强度不同，请另取运行名重新阅卷和审核")
    if meta.get("vision") != vision:
        sys.exit("视觉模型或推理强度已变，请另取运行名重新阅卷和审核")


def run(args: argparse.Namespace) -> None:
    if args.detach and args.repeat > 1:
        sys.exit("--detach 一次只起一个运行，不和 --repeat 一起用")
    if getattr(args, "chosen", None) is not None:
        # A run taken up again audits the rows it was started with, whether or not the file that listed them is still there.
        chosen = args.chosen
    else:
        chosen = [json.loads(line) for line in Path(args.rows).read_text(encoding="utf-8").splitlines() if line.strip()] if args.rows else []
    if args.rows and not chosen:
        sys.exit("定向重审清单为空")
    given = compared({"corpus": args.corpus, "only": args.only, "rows": chosen})
    env = _environment(_main_checkout())
    model, effort = coding_settings(env)
    vision = {"model": env.get("PPAP_MODEL_VISION_MODEL", ""), "thinking": env.get("PPAP_MODEL_VISION_REASONING_EFFORT", "")}
    reading: dict[str, Path] = {}
    if args.reading_from:
        # The reading of an earlier run of the same batches (the files, what was derived from them, the dossier) serves again.
        source = HERE / "runs" / args.reading_from
        previous = json.loads((source / "meta.json").read_text(encoding="utf-8"))
        _check_settings(previous, model, effort, vision)
        if "types" not in previous:
            sys.exit("原阅卷含基准类型，不能作为盲审案卷")
        listed = previous["batches"]
        reading = {batch: source / f"batch-{number:0{max(2, len(str(len(listed))))}d}" for number, batch in enumerate(listed, 1)}
    if args.all:
        args.batch = given["batches"]
    if not args.batch:
        sys.exit("用 --batch 指定批次，或 --all 跑全部")
    width = max(2, len(str(len(args.batch))))
    image = f"ppap-auditor:{args.image_tag}"
    stamp = time.strftime("%Y%m%d-%H%M")
    for repeat in range(1, args.repeat + 1):
        name = (args.name or f"{stamp}-{effort}") + (f"-r{repeat}" if args.repeat > 1 else "")
        out = HERE / "runs" / name
        if out.exists() and not args.resume:
            sys.exit(f"已有同名运行：{out}（接着跑用 --resume）")
        if _container_state(name) == "running":
            sys.exit(f"{name} 正在跑；先 pause 或 stop")
        if (out / "meta.json").is_file():
            earlier = json.loads((out / "meta.json").read_text(encoding="utf-8"))
            if earlier.get("corpus") != args.corpus or earlier["batches"] != args.batch:
                sys.exit("续跑的对照或批次与原运行不同，请另取运行名")
            _check_baseline(earlier, given)
            _check_settings(earlier, model, effort, vision)
            if "types" not in earlier:
                sys.exit("原运行含基准类型，请另取运行名重新盲审")
            if earlier["read"] != (not args.no_read):
                sys.exit("续跑不能改变阅卷方式，请另取运行名")
            collect(out, quiet=True)
        if repeat == 1 and (args.build or subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode):
            subprocess.run(["docker", "build", "-f", "deploy/auditor/Dockerfile", "-t", image, "."], cwd=ROOT, check=True)
        out.mkdir(parents=True, exist_ok=True)
        challenge_mode = "off" if getattr(args, "no_challenge", False) else ("all" if args.challenge else getattr(args, "challenge_mode", "auto"))
        meta = {
            "name": name,
            "baseline": given.get("baseline"),
            "only": args.only,
            "rows": chosen,
            "reading_from": args.reading_from,
            "corpus": args.corpus,
            "batches": args.batch,
            # Only the host uses the benchmark's file roles. Never include them in a model prompt or mount.
            "types": {batch: {source: target["document_type"] for (group, source), target in given["targets"].items() if group == batch and target["rules"]} for batch in args.batch},
            "model": model,
            "thinking": effort,
            "vision": vision,
            "seconds": args.seconds,
            "concurrency": args.concurrency,
            "read": not args.no_read,
            "challenge": True if challenge_mode == "all" else (False if challenge_mode == "off" else "auto"),
            # Everything `resume` needs to start the same run again.
            "options": {
                key: value
                for key, value in vars(args).items()
                if key not in ("run", "command", "chosen", "rows", "resume", "build", "detach", "repeat", "name", "part", "model", "thinking", "hard_thinking")
            },
            "commit": subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(),
        }
        for number, batch in enumerate(args.batch, 1):
            work = out / f"batch-{number:0{width}d}"
            mapping = work.with_suffix(".names.json")
            names = prepare(given, batch, work)
            if not mapping.exists():
                if batch in reading:
                    _reuse_reading(reading[batch], work, names, with_dossier=not args.no_read)
                mapping.write_text(json.dumps(names, ensure_ascii=False, indent=1), encoding="utf-8")
        (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        # A resume may take up only some of the run's batches first; their folders keep the run's numbering.
        part = getattr(args, "part", None) or args.batch
        if unknown := [batch for batch in part if batch not in args.batch]:
            sys.exit(f"{name} 没有这些批次：{unknown}")
        numbers = [number for number, batch in enumerate(args.batch, 1) if batch in part]
        # One container for the whole run: every batch draws on the same pool of auditors.
        (out / "control").mkdir(exist_ok=True)
        (_control(out) / "hold").unlink(missing_ok=True)
        # Detached and named after the run: it outlives whoever started it, and pause, stop and status find it by name.
        # LibreOffice leaves orphaned GnuPG children. Reap them without exhausting the workers' shared process quota.
        command = ["docker", "run", "--init", "--detach", "--name", _container(name), "--user", "10001:10001"]
        for key in env:
            command += ["-e", key]
        # A crash in native code (exit 139) leaves no Python traceback otherwise: this prints each thread's stack to the log.
        command += ["-e", "PYTHONFAULTHANDLER=1", "-e", "AUDIT_VISION_USAGE=/work/run/vision-usage.jsonl"]
        # Only the neutral batches and the pause/concurrency files belong in the blind run.
        command += ["-v", f"{_control(out)}:/work/run"]
        for number in numbers:
            folder = f"batch-{number:0{width}d}"
            command += ["-v", f"{out / folder}:/work/run/{folder}"]
        if args.source:
            command += ["-v", f"{ROOT / 'packages' / 'auditor' / 'src'}:/opt/auditor:ro"]
        options = ["--seconds", str(args.seconds), "--concurrency", str(args.concurrency)]
        options += ["--read-seconds", str(args.read_seconds), "--challenge-mode", challenge_mode]
        if getattr(args, "batch_concurrency", 0):
            options += ["--batch-concurrency", str(args.batch_concurrency)]
        options += [
            flag
            for flag, on in (
                ("--no-read", args.no_read),
                ("--challenge", args.challenge),
                ("--no-challenge", getattr(args, "no_challenge", False)),
                ("--no-focus", args.no_focus),
                ("--no-transcribe", args.no_transcribe),
            )
            if on
        ]
        try:
            subprocess.run([*command, image, *(f"/work/run/batch-{number:0{width}d}" for number in numbers), *options], env={**os.environ, **env}, capture_output=True, text=True, check=True)
        except subprocess.CalledProcessError as error:
            sys.exit(f"容器没有起来：{error.stderr.strip()[-500:]}")
        if args.detach:
            print(f"{name} 已在后台开始；看进度用 status，暂停用 pause 或 stop")
            return
        try:
            subprocess.run(["docker", "wait", _container(name)], capture_output=True)
        except KeyboardInterrupt:
            sys.exit(f"\n{name} 还在后台跑；暂停用 pause 或 stop，跑完后用 finish 出汇总")
        collect(out)


def _container(name: str) -> str:
    return "pure-audit-" + re.sub(r"[^0-9A-Za-z_.-]+", "-", name)


def _container_state(name: str) -> str:
    """ "running", "exited" (ended, its log not yet kept), or "" when there is none."""
    done = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", _container(name)], capture_output=True, text=True)
    if done.returncode:
        return ""
    return "exited" if done.stdout.strip() in ("exited", "dead") else "running"


def _clock(stamp: str) -> datetime:
    return datetime.fromisoformat(re.sub(r"\.\d+", "", stamp.strip()).replace("Z", "+00:00"))


def _sitting(name: str, ended: bool) -> int:
    """Seconds the run's container has been at work, or was when it ended."""
    times = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}} {{.State.FinishedAt}}", _container(name)], capture_output=True, text=True).stdout.split()
    if len(times) != 2:
        return 0
    begun = _clock(times[0])
    return max(0, round(((_clock(times[1]) if ended else datetime.now(begun.tzinfo)) - begun).total_seconds()))


def _progress(out: Path) -> list[dict[str, Any]]:
    """Per batch: how many clauses the run is to audit and how many have a verdict. Read from the run's own files."""
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    width = max(2, len(str(len(meta["batches"]))))
    rows = []
    for number, batch in enumerate(meta["batches"], 1):
        work = out / f"batch-{number:0{width}d}"
        spec = json.loads((work / "batch.json").read_text(encoding="utf-8")) if (work / "batch.json").is_file() else {"targets": []}
        total = sum(len(target["rules"]["rules"]) for target in spec["targets"])
        done = unaudited = 0
        for kept in work.glob("audits/*/*/result.json"):
            if json.loads(kept.read_text(encoding="utf-8"))["row"].get("unaudited"):
                unaudited += 1
            else:
                done += 1
        rows.append({"batch": batch, "total": total, "done": done, "unaudited": unaudited, "closed": (work / "results.json").is_file()})
    return rows


def state(name: str) -> dict[str, Any]:
    """Where a run stands, derived from the container and the run's files: nothing is kept on the side."""
    out = HERE / "runs" / name
    if not (out / "meta.json").is_file():
        return {"name": name, "state": "absent"}
    container = _container_state(name)
    batches = _progress(out)
    if container == "running":
        stage = "winding_down" if (_control(out) / "hold").exists() else "running"
    elif container == "exited":
        stage = "ended"
    else:
        stage = "finished" if all(row["closed"] for row in batches) and (out / "summary.json").is_file() else "paused"
    earlier = sum(json.loads((out / "wall.json").read_text(encoding="utf-8"))) if (out / "wall.json").is_file() else 0
    return {
        "name": name,
        "state": stage,
        "total": sum(row["total"] for row in batches),
        "done": sum(row["done"] for row in batches),
        "unaudited": sum(row["unaudited"] for row in batches),
        "seconds": earlier + (_sitting(name, container == "exited") if container else 0),
        **_concurrency(out),
        "batches": batches,
        # Once through: how many of the compared rows agree with the reference.
        **({key: json.loads((out / "summary.json").read_text(encoding="utf-8"))[key] for key in ("rows", "agree")} if stage == "finished" else {}),
    }


def _concurrency(out: Path) -> dict[str, Any]:
    """How many auditors work at once: as started, and now if the run took fewer when the model service strained."""
    planned = json.loads((out / "meta.json").read_text(encoding="utf-8"))["concurrency"]
    changes = _jsonl(_control(out) / "concurrency.jsonl") if (_control(out) / "concurrency.jsonl").is_file() else []
    # Count reductions since the most recent start, which can retain an earlier reduced limit.
    starts = [index for index, line in enumerate(changes) if line.get("why") == "start"]
    current = changes[starts[-1] :] if starts else []
    lowered = [line for line in current if line.get("why") == "strained"]
    return {"concurrency": current[-1]["concurrency"] if current else planned, "concurrency_planned": planned, "concurrency_lowered": len(lowered)}


def collect(out: Path, quiet: bool = False) -> None:
    """After the container ended: keep its log and its time, remove it, and write the results and the report."""
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    name = meta["name"]
    container = _container_state(name)
    if container == "running":
        sys.exit(f"{name} 还在跑")
    earlier = json.loads((out / "wall.json").read_text(encoding="utf-8")) if (out / "wall.json").is_file() else []
    if container == "exited":
        logs = subprocess.run(["docker", "logs", _container(name)], capture_output=True, text=True)
        with (out / "container.log").open("a", encoding="utf-8") as stream:
            stream.write(logs.stdout + logs.stderr)
        earlier = [*earlier, _sitting(name, True)]
        (out / "wall.json").write_text(json.dumps(earlier), encoding="utf-8")
        subprocess.run(["docker", "rm", _container(name)], capture_output=True)
    if not meta.get("corpus") and (container == "exited" or not quiet):
        now = _benchmark()
        if container == "exited" and meta.get("baseline") != now["baseline"]:
            print(f"{name} 已保留日志并回收容器，原基准与当前不同，未重算")
            return
        _check_baseline(meta, now)
    (_control(out) / "hold").unlink(missing_ok=True)
    width = max(2, len(str(len(meta["batches"]))))
    rows: list[dict[str, Any]] = [{"kind": "run", "seconds": sum(earlier), "sittings": len(earlier)}]
    for number, batch in enumerate(meta["batches"], 1):
        work = out / f"batch-{number:0{width}d}"
        if not (work / "results.json").is_file():
            if not quiet:
                print(f"{batch}：没有跑完，见 {out / 'container.log'}", file=sys.stderr)
            # A stopped batch has no verdict yet. Reader steps are individual
            # attempts, whereas each current clause receipt already includes retries.
            attempts = [json.loads(p.read_text(encoding="utf-8")) for p in (work / "read").rglob("step.json")]
            for clause in work.glob("audits/*/*"):
                if clause.is_dir():
                    attempts.extend(recover_interrupted(clause, meta["thinking"]).get("steps", []))
            rows.append({"kind": "failed", "batch": batch, "steps": attempts})
            continue
        names = json.loads(_names(work).read_text(encoding="utf-8"))
        result = json.loads((work / "results.json").read_text(encoding="utf-8"))
        rows.append({"kind": "batch", "batch": batch, "wall": result["wall"], "prepare": result["prepare"], "notes": result["notes"], "steps": result["other_steps"]})
        for place, target in enumerate(result["targets"], 1):
            # A prior partial batch summary can survive a crash during its
            # continuation. Only per-clause receipts include the new work.
            if any(row.get("unaudited") for row in target["rows"]):
                folder = work / "audits" / f"{place:02d}"
                parts = [recover_interrupted(folder / re.sub(r"[^0-9A-Za-z]+", "-", row["clause"]), meta["thinking"]) for row in target["rows"]]
                if all(parts):
                    target = target_result(target["name"], parts, target["steps"])
            source = names[target["name"]]
            rows.append(
                {"kind": "file", "batch": batch, "file": source, "document_type": meta["types"][batch][source], "steps": target["steps"], "refused": target["refused"], "looks": target["looks"]}
            )
            rows += [{"kind": "verdict", "batch": batch, "file": source, **row} for row in target["rows"]]
    (out / "results.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    if meta.get("baseline"):
        (out / "candidate-run.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in _as_candidate_run(out, meta, rows)), encoding="utf-8")
    if not quiet:
        report(argparse.Namespace(runs=[str(out)], deep=None))


def _as_candidate_run(out: Path, meta: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The run as `corpus_contracts.candidate_run --benchmark --json` writes one, so `corpus_contracts.benchmark_diff`
    lays it beside the reference in the same categories as a run of the checker programs.

    A clause left without a verdict has no row, which that comparison reads as "没有输出". The agent recognises
    nothing: each file enters as the benchmark says, and its row here says so.
    """
    width = max(2, len(str(len(meta["batches"]))))
    told = "文件类型与角色取自基准，纯审核代理不做识别"
    found: list[dict[str, Any]] = []
    for number, batch in enumerate(meta["batches"], 1):
        work = out / f"batch-{number:0{width}d}"
        if not _names(work).is_file():
            continue
        names = json.loads(_names(work).read_text(encoding="utf-8"))
        kinds = meta["types"][batch]
        for name, source in names.items():
            found.append({"kind": "recognition", "batch": batch, "source": source, "state": "matched" if source in kinds else "reference", "document_type": kinds.get(source, ""), "notices": [told]})
    found += [
        {"kind": "finding", "batch": row["batch"], "source": row["file"], "clause": row["clause"], "status": row["status"], "reason": row["reason"]}
        for row in rows
        if row["kind"] == "verdict" and not row.get("unaudited")
    ]
    return found


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _clause_state(folder: Path, since: float | None) -> dict[str, Any]:
    """One clause: `todo` not begun; `running` begun in the container now at work; `again` cut off in an earlier
    sitting, audited again; `unaudited` ended without a verdict; `done` with its verdict. `start` is when its current
    attempt began, `end` when its verdict was written, `touched` when a running one's log last grew (epoch seconds)."""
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


def _detail(name: str) -> dict[str, Any]:
    """Per batch, each target file and each of its clauses, with when the container now at work started (`since`,
    None when none is) and when this was read (`now`). Read from the run's files, as `state` is."""
    out = HERE / "runs" / name
    since = None
    if _container_state(name) == "running":
        stamp = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", _container(name)], capture_output=True, text=True).stdout.strip()
        since = _clock(stamp).timestamp() if stamp else None
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))
    width = max(2, len(str(len(meta["batches"]))))
    batches = []
    for number, batch in enumerate(meta["batches"], 1):
        work = out / f"batch-{number:0{width}d}"
        spec = json.loads((work / "batch.json").read_text(encoding="utf-8")) if (work / "batch.json").is_file() else {"targets": []}
        names = json.loads(_names(work).read_text(encoding="utf-8")) if _names(work).is_file() else {}
        files = []
        # The auditor keeps a clause under the target's place among the batch's targets, not under its file's name.
        for place, target in enumerate(spec["targets"], 1):
            folder = work / "audits" / f"{place:02d}"
            clauses = [{"id": rule["id"], **_clause_state(folder / re.sub(r"[^0-9A-Za-z]+", "-", rule["id"]), since)} for rule in target["rules"]["rules"]]
            source = names.get(target["name"], target["name"])
            kind = meta.get("types", {}).get(batch, {}).get(source, target.get("document_type", ""))
            files.append({"file": source, "type": kind, "clauses": clauses})
        batches.append({"batch": batch, "files": files})
    return {"since": since, "now": time.time(), "detail": batches}


def status(args: argparse.Namespace) -> None:
    now = state(args.name)
    if args.detail and now["state"] != "absent":
        now |= _detail(args.name)
    print(json.dumps(now, ensure_ascii=False, separators=(",", ":") if args.detail else None))


def _what(meta: dict[str, Any], full: bool, outdated: bool) -> str:
    """What a run audits, in a few words: its scope, then each option it was started with that differs from the default."""
    options = meta.get("options", {})
    if meta.get("only"):
        scope = "只审 " + "、".join(meta["only"])
    elif meta.get("rows"):
        scope = f"指定 {len(meta['rows'])} 行"
    else:
        scope = "全量" if full else f"{len(meta['batches'])} 个批次"
    benchmark = "UAES 历史基准" if outdated else "UAES 基准 HEAD"
    words = [scope, f"{meta['corpus']} 人工判定" if meta.get("corpus") else benchmark]
    words += [
        said
        for said, on in (
            ("审核开头附原件内容", meta.get("file_layer") == "reading"),
            (f"推理 {meta.get('thinking')}", meta.get("thinking")),
            (f"模型 {meta.get('model', '').rsplit('/', 1)[-1]}", meta.get("model")),
            ("不阅卷", not meta.get("read", True)),
            ("质证", meta.get("challenge") is True),
            ("定向质证", meta.get("challenge") == "auto"),
            ("不聚焦", options.get("no_focus")),
            ("不转写", options.get("no_transcribe")),
        )
        if on
    ]
    return " · ".join(words)


def runs(args: argparse.Namespace) -> None:
    """List saved results without rescoring them. Only current full UAES runs can stand in for HEAD."""
    now = _benchmark()
    listed = []
    for path in (HERE / "runs").glob("*/meta.json"):
        out = path.parent
        meta = json.loads(path.read_text(encoding="utf-8"))
        uaes = not meta.get("corpus")
        outdated = uaes and meta.get("baseline") != now["baseline"]
        where = state(out.name)
        where.pop("batches", None)
        stamps = [path.stat().st_mtime for path in (out / "meta.json", out / "wall.json", out / "summary.json") if path.is_file()]
        stamps += [kept.stat().st_mtime for kept in out.glob("batch-*/audits/*/*/result.json")][-1:] if where["state"] == "running" else []
        all_batches = set(meta["batches"]) == set(now["batches"]) if uaes and not outdated else meta.get("options", {}).get("all", False)
        full = not meta.get("only") and not meta.get("rows") and all_batches
        listed.append(
            {
                **where,
                "what": _what(meta, full, outdated),
                "uaes": uaes,
                "full": full,
                "outdated": outdated,
                "begun": (out / "meta.json").stat().st_birthtime if hasattr(os.stat_result, "st_birthtime") else min(stamps),
                "updated": max(stamps),
            }
        )
    listed.sort(key=lambda row: row["updated"], reverse=True)
    through = [row for row in listed if row["uaes"] and not row["outdated"] and row["full"] and row["state"] == "finished" and row.get("seconds")]
    new = {"total": sum(len(target["rules"]) for target in now["targets"].values()), "seconds": through[0]["seconds"] if through else None}
    print(json.dumps({"runs": listed, "new": new}, ensure_ascii=False, separators=(",", ":")))


def pause(args: argparse.Namespace) -> None:
    if _container_state(args.name) != "running":
        sys.exit(f"{args.name} 没有在跑")
    (_control(HERE / "runs" / args.name) / "hold").write_text("", encoding="utf-8")
    print(f"{args.name}：正在审的审完就停，不再开始新的")


def stop(args: argparse.Namespace) -> None:
    if _container_state(args.name) != "running":
        sys.exit(f"{args.name} 没有在跑")
    subprocess.run(["docker", "stop", "--time", "5", _container(args.name)], capture_output=True)
    collect(HERE / "runs" / args.name, quiet=True)
    print(f"{args.name}：已停止；正在审的条款下次重审")


def finish(args: argparse.Namespace) -> None:
    collect(HERE / "runs" / args.name)


def resume(args: argparse.Namespace) -> None:
    path = HERE / "runs" / args.name / "meta.json"
    meta = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if meta and not meta.get("corpus"):
        _check_baseline(meta, _benchmark())
    if "options" not in meta:
        sys.exit(f"{args.name} 没有记下启动时的选项（旧运行）；用 run … --resume 接着跑")
    options = {**meta["options"], **({"concurrency": args.concurrency} if args.concurrency else {})}
    run(argparse.Namespace(**options, name=args.name, chosen=meta["rows"], rows=None, resume=True, build=False, detach=not args.wait, repeat=1, part=args.batch))


def _cost(steps: list[dict[str, Any]], price: dict[str, Any]) -> float:
    """Estimate at list price. Older steps with only aggregate usage use the base rate."""
    total = 0.0
    for step in steps:
        for request in step.get("request_tokens", [step]):
            fresh, cached, writes = request["input_tokens"], request["cached_input_tokens"], request.get("cache_write_tokens", 0)
            rate = price
            if "long_prompt_tokens" in price and ("request_tokens" in step or step["requests"] == 1) and fresh + cached + writes > price["long_prompt_tokens"]:
                rate = price["long"]
            total += fresh * rate["input"] + cached * rate["cached_input"] + writes * rate.get("cache_write", rate["input"]) + request["output_tokens"] * rate["output"]
    return total / 1e6


def _vision_usage(run_dir: Path, prices: dict[str, Any]) -> dict[str, Any] | None:
    path = _control(run_dir) / "vision-usage.jsonl"
    if not path.is_file():
        return None
    attempts = _jsonl(path)
    requests = [item for item in attempts if item.get("outcome") not in ("queue_expired", "connect_failed")]
    counted = []
    for request in requests:
        rate = prices.get(request["model"].removeprefix("local/"))
        if rate and request["input_tokens"] is not None and request["output_tokens"] is not None:
            cached = request["cached_tokens"]
            usage = {**request, "input_tokens": request["input_tokens"] - cached, "cached_input_tokens": cached, "requests": 1}
            counted.append(_cost([usage], rate))
    return {"requests": len(requests), "not_sent": len(attempts) - len(requests), "unpriced": len(requests) - len(counted), "priced_usd": round(sum(counted), 8) if counted else None}


def _summary(run_dir: Path) -> tuple[dict[str, Any], list[str], dict[tuple[str, str, str], dict[str, Any]]]:
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    given = compared(meta)
    _check_baseline(meta, given)
    rows = _jsonl(run_dir / "results.jsonl")
    reference = {key: row for key, row in given["reference"].items() if key[0] in meta["batches"]}
    # The corpus may bind a clause which has no independent judgment yet.
    planned = reference.keys() | {(batch, source, rule["id"]) for (batch, source), target in given["targets"].items() if batch in meta["batches"] for rule in target["rules"]}
    # A failed session carries an UNABLE placeholder. It is not a judgment, even if the reference is UNABLE.
    verdicts = {}
    for row in rows:
        if row["kind"] != "verdict" or row.get("unaudited"):
            continue
        key = row["batch"], row["file"], row["clause"]
        if key in verdicts:
            sys.exit("同一批次、原件和条款有多个有效结论，无法计分")
        if key in planned:
            verdicts[key] = row
    prices = json.loads(PRICES.read_text(encoding="utf-8"))["models"]
    price = prices.get(meta["model"].removeprefix("local/"))
    # A reading taken over from another run (--reading-from) was paid for there: it is not this run's time or cost.
    files = [{**row, "steps": [step for step in row["steps"] if not step.get("reused")]} for row in rows if row["kind"] == "file"]
    batches = [{**row, "steps": [step for step in row["steps"] if not step.get("reused")]} for row in rows if row["kind"] == "batch"]
    steps = [step for row in [*files, *batches] for step in row["steps"]]
    steps.extend(step for row in rows if row["kind"] == "failed" for step in row.get("steps", []) if not step.get("reused"))
    table: Counter[tuple[str, str]] = Counter()
    first_agree = final_agree = 0
    differences = []
    for key, expected in sorted(reference.items()):
        verdict = verdicts.get(key, {"status": "无输出", "reason": ""})
        table[(expected["verdict"], verdict["status"])] += 1
        final_agree += verdict["status"] == expected["verdict"]
        first_agree += verdict.get("first_status", verdict["status"]) == expected["verdict"]
        if verdict["status"] != expected["verdict"]:
            differences.append((key, expected, verdict))
    cited = [item for verdict in verdicts.values() for point in verdict.get("points", []) for item in point["evidence"]]
    seen = [item for item in cited if item["verified"] == "seen"]
    by_phase: defaultdict[str, dict[str, float]] = defaultdict(lambda: defaultdict(int))
    for step in steps:
        phase = by_phase[step["phase"]]
        phase["runs"] += 1
        phase["seconds"] += step["seconds"]
        phase["timed_out"] += bool(step["timed_out"])
        phase["requests"] += step["requests"]
        phase["tool_calls"] += step["tool_calls"]
        phase["look_seconds"] += step.get("look_seconds", 0)
        phase["cached"] += step["cached_input_tokens"]
        phase["output"] += step["output_tokens"]
        if price:
            phase["cost_usd"] += _cost([step], price)
    if price:
        for phase in by_phase.values():
            phase["cost_usd"] = round(phase["cost_usd"], 8)
    whole = next((row for row in rows if row["kind"] == "run"), None)
    wall = {key: sum(row["wall"][key] for row in batches) for key in ("total", "prepare", "read", "audit")} if batches else {}
    if whole:
        # Batches run side by side: the run's own clock is the time that passed.
        wall["total"] = whole["seconds"]
    errors = Counter(str(error)[:80] for step in steps if (error := step.get("error") or step.get("recovered_error")))
    missing_usage = sum(step.get("unconfirmed_requests", 0) + sum(not any(request.values()) for request in step.get("request_tokens", ())) for step in steps)
    requests = sum(step["requests"] for step in steps)
    # Whether prompts found their beginning already computed: a session's first request (the shared
    # beginning) and its later ones (its own conversation so far). Missed means under half was cached.
    firsts = [step["first_request"] for step in steps if step.get("first_request")]
    later = [step["later_missed"] for step in steps if step.get("later_missed")]
    cache = {
        "first_requests": len(firsts),
        "first_missed": sum(1 for first in firsts if first["cached"] * 2 < first["input"] + first["cached"]),
        "later_requests": sum(item["of"] for item in later),
        "later_missed": sum(item["requests"] for item in later),
        "later_missed_input": sum(item["input"] for item in later),
    }
    spent = sorted(verdict["seconds"] for verdict in verdicts.values() if "seconds" in verdict)
    # By document type: where the auditor and the reference part ways, a type at a time.
    by_type: dict[str, Counter[str]] = defaultdict(Counter)
    types = {key: target["document_type"] for key, target in given["targets"].items()}
    by_clause: dict[str, Counter[str]] = defaultdict(Counter)
    for key, expected in reference.items():
        verdict = verdicts.get(key, {"status": "无输出"})
        for counts in (by_type[types.get(key[:2], "?")], by_clause[key[2]]):
            counts["rows"] += 1
            counts["agree"] += verdict["status"] == expected["verdict"]
            counts["unaudited"] += verdict["status"] == "无输出"
            counts["pass_ng"] += {verdict["status"], expected["verdict"]} == {"PASS", "NG"}
    per_file = []
    for row in files:
        mine = {key: verdict for key, verdict in verdicts.items() if key[:2] == (row["batch"], row["file"])}
        assigned = sum(key[:2] == (row["batch"], row["file"]) for key in planned)
        agree = sum(1 for key, verdict in mine.items() if reference.get(key, {}).get("verdict") == verdict["status"])
        dollars = round(_cost(row["steps"], price), 6) if price else "—"
        per_file.append(f"| {Path(row['file']).name[:40]} | {row['document_type']} | {assigned} | {len(mine)} | {agree} | {sum(step['seconds'] for step in row['steps'])} | {dollars} |")
    summary = {
        "name": meta["name"],
        "planned": len(planned),
        "without_reference": len(planned - reference.keys()),
        "rows": len(reference),
        "agree": final_agree,
        "agree_first": first_agree,
        "statuses": dict(Counter(verdict["status"] for verdict in verdicts.values())),
        "reference_statuses": dict(Counter(row["verdict"] for row in reference.values())),
        "unaudited": len(planned - verdicts.keys()),
        "disputed": sum(1 for verdict in verdicts.values() if verdict.get("disputed")),
        "challenged": sum(1 for verdict in verdicts.values() if verdict.get("challenged")),
        "challengeable": sum(1 for verdict in verdicts.values() if "challenged" in verdict),
        "changed_after_first": sum(1 for verdict in verdicts.values() if verdict.get("first_status") not in (None, verdict["status"])),
        "refused_submissions": sum(row["refused"] for row in files),
        "looks": sum(row["looks"] for row in files),
        "citations": {
            "text": len(cited) - len(seen),
            "seen": len(seen),
            "seen_transcription_agrees": sum(1 for item in seen if item.get("transcription_agrees")),
            "seen_checked": sum(1 for item in seen if item.get("transcription_agrees") is not None),
        },
        "failed_batches": [row["batch"] for row in rows if row["kind"] == "failed"],
        "session_errors": dict(errors),
        "missing_coding_usage": missing_usage,
        "seconds_per_request": round(sum(step["seconds"] for step in steps) / max(1, requests), 1),
        "wall": wall,
        "prepare": {key: sum(row["prepare"].get(key, 0) for row in batches) for key in ("pages", "pictures", "transcriptions")},
        "notes": sum(row["notes"] for row in batches),
        "clause_seconds": {"median": spent[len(spent) // 2], "max": spent[-1]} if spent else {},
        "cost_usd": round(_cost(steps, price), 8) if price and requests > missing_usage else None,
        "tokens": {key: sum(step.get(key, 0) for step in steps) for key in ("input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens")},
        "cache": cache,
        "phases": {phase: dict(counts) for phase, counts in by_phase.items()},
        "table": {f"{expected}→{got}": count for (expected, got), count in sorted(table.items())},
        "human": given["human"],
        "types": {kind: dict(counts) for kind, counts in sorted(by_type.items())},
        "clauses": {clause: dict(counts) for clause, counts in sorted(by_clause.items())},
    }
    vision = _vision_usage(run_dir, prices)
    summary["vision_usage"] = vision
    reused_vision = None
    if meta.get("reading_from") and (run_dir.parent / str(meta["reading_from"])).is_dir():
        reused_vision = _vision_usage(run_dir.parent / str(meta["reading_from"]), prices)
    if reused_vision is not None:
        summary["reused_vision_usage"] = {"from": meta["reading_from"], **reused_vision}
    vision_label = "未取得视觉转写的独立用量记录。"
    if vision:
        vision_label = f"视觉转写请求 {vision['requests']} 次，其中 {vision['unpriced']} 次用量或单价未知。"
        if vision["not_sent"]:
            vision_label += f"另有 {vision['not_sent']} 次排队过期或连接失败，未发出请求。"
        if vision["priced_usd"] is not None:
            vision_label += f"可计价部分按价格表另计约 {vision['priced_usd']} 美元。"
    if reused_vision:
        reused_cost = f"（约 {reused_vision['priced_usd']} 美元）" if reused_vision["priced_usd"] is not None else ""
        vision_label += f"另复用自 {meta['reading_from']} 的前期视觉转写 {reused_vision['requests']} 次{reused_cost}。"
    hard = meta.get("hard_thinking", meta["thinking"])
    extra = f"（专审与裁决 {hard}）" if hard != meta["thinking"] else ""
    cost_label = f"按公开价约 {summary['cost_usd']} 美元" if summary["cost_usd"] is not None else "费用未知"
    if missing_usage:
        cost_label = f"{missing_usage} 次编码请求无用量回执，费用未知。" + (f"其余部分{cost_label}" if requests > missing_usage else "")
    challenge_label = "开" if meta["challenge"] is True else ("定向" if meta["challenge"] == "auto" else "关")
    lines = [
        f"# {meta['name']}",
        "",
        f"{given['label']}，模型 {meta['model']}，推理强度 {meta['thinking']}{extra}，每条条款审核时限 {meta['seconds']} 秒，"
        f"同时 {meta.get('concurrency', '?')} 个审核代理。"
        f"阅卷{'开' if meta.get('read') else '关'}，质证{challenge_label}。",
        "无独立参考，仅报告覆盖和用量。" if not reference else "对照的是人工判定。" if given["human"] else "对照的是模型判定，一致率仅表示两次判定的差异。",
        "",
        *(
            [
                f"- 耗时：全程 {wall['total']} 秒（准备 {wall['prepare']}，阅卷 {wall['read']}，审核到裁决 {wall['audit']}）；"
                f"一条条款从开审到定论中位 {summary['clause_seconds'].get('median', '?')} 秒，最长 {summary['clause_seconds'].get('max', '?')} 秒",
                f"- 准备：分析 PDF {summary['prepare']['pages']} 页，取出图片 {summary['prepare']['pictures']} 张，预先转写 {summary['prepare']['transcriptions']} 处；案卷 {summary['notes']} 条",
            ]
            if batches and not summary["failed_batches"]
            else [f"- 全程 {wall['total']} 秒。批次未完成，按已保存的回执统计用量。"]
            if whole
            else []
        ),
        f"- 应审 {summary['planned']} 项，已得到结论 {len(verdicts)} 项。无独立参考 {summary['without_reference']} 项，只计覆盖情况。",
        f"- 对照行数：{summary['rows']}；与参考一致：{final_agree}（质证前含专审为 {first_agree}）",
        f"- 结论分布：{'、'.join(f'{STATUS.get(key, key)} {value}' for key, value in summary['statuses'].items())}；"
        f"参考：{'、'.join(f'{STATUS.get(key, key)} {value}' for key, value in summary['reference_statuses'].items())}",
        f"- 无输出：{summary['unaudited']} 条；质证到 {summary['challenged']}/{summary['challengeable']} 条，改变结论 {summary['changed_after_first']} 条，其中交裁决 {summary['disputed']} 条",
        f"- 提交被退回 {summary['refused_submissions']} 次；查看原件 {summary['looks']} 次",
        f"- 模型请求平均 {summary['seconds_per_request']} 秒一次；会话报错 {sum(errors.values())} 次"
        + ("：" + "；".join(f"{text} ×{count}" for text, count in errors.most_common(5)) if errors else ""),
        f"- 证据：逐字核对通过 {summary['citations']['text']} 项，所见类 {summary['citations']['seen']} 项。"
        f"转写与引文相符 {summary['citations']['seen_transcription_agrees']}/{summary['citations']['seen_checked']} 项，不能据此认定原值。",
        f"- 用量为新输入 {summary['tokens']['input_tokens']}、缓存读 {summary['tokens']['cached_input_tokens']}、缓存写 {summary['tokens']['cache_write_tokens']}、输出 {summary['tokens']['output_tokens']}。{cost_label}（不含转写）",  # noqa: E501
        f"- {vision_label}",
        *(
            [
                f"- 缓存：会话首个请求 {cache['first_requests']} 次，没命中 {cache['first_missed']} 次；之后的请求 {cache['later_requests']} 次，没命中 {cache['later_missed']} 次，"
                f"因此重算输入 {cache['later_missed_input']}（不到一半命中算没命中）"
            ]
            if firsts
            else []
        ),
        "",
        "| 步骤 | 次数 | 合计秒 | 其中工具秒 | 超时 | 模型请求 | 工具调用 | 缓存输入 | 输出 | 约美元 |",
        "|---|---|---|---|---|---|---|---|---|---|",
        *(
            f"| {phase} | {counts['runs']} | {counts['seconds']} | {counts['look_seconds']} | {counts['timed_out']} | {counts['requests']} | {counts['tool_calls']} | {counts['cached']} | {counts['output']} | {counts.get('cost_usd', '—')} |"  # noqa: E501
            for phase, counts in by_phase.items()
        ),
        "",
        "| 文件类型 | 对照行数 | 与参考一致 | 通过与不通过相反 | 没有结论 |",
        "|---|---|---|---|---|",
        *(f"| {kind} | {counts['rows']} | {counts['agree']} | {counts['pass_ng']} | {counts['unaudited']} |" for kind, counts in sorted(by_type.items())),
        "",
        "| 条款 | 对照行数 | 与参考一致 | 一致率 | 通过与不通过相反 | 无输出 |",
        "|---|---|---|---|---|---|",
        *(
            f"| {clause} | {counts['rows']} | {counts['agree']} | {counts['agree'] / counts['rows']:.2%} | {counts['pass_ng']} | {counts['unaudited']} |"
            for clause, counts in sorted(by_clause.items())
        ),
        "",
        "| 文件 | 类型 | 条款 | 有结论 | 与参考一致 | 会话秒 | 约美元 |",
        "|---|---|---|---|---|---|---|",
        *per_file,
        "",
        "| 参考 → 本次 | 条数 |",
        "|---|---|",
        *(f"| {STATUS.get(expected, expected)} → {STATUS.get(got, got)} | {count} |" for (expected, got), count in sorted(table.items())),
        "",
        "## 与参考不同的条款",
        "",
    ]
    for (batch, file, clause), expected, verdict in differences:
        trail = f"（质证前 {STATUS.get(verdict['first_status'], verdict['first_status'])}）" if verdict.get("first_status") not in (None, verdict["status"]) else ""
        lines += [
            f"### {clause}《{Path(file).name}》",
            f"- 批次：{batch}",
            f"- 参考 {STATUS.get(expected['verdict'], expected['verdict'])}：{expected['reason']}" + (f"（已知差距：{expected['gap']}）" if expected.get("gap") else ""),
            f"- 本次 {STATUS.get(verdict['status'], verdict['status'])}{trail}：{verdict['reason']}",
            *(f"  - {point['result']}：{point['need']}{'。' + point['why'] if point['why'] else ''}" for point in verdict.get("points", [])),
            "",
        ]
    return summary, lines, verdicts


def report(args: argparse.Namespace) -> None:
    if args.deep:
        meta = json.loads((Path(args.deep) / "meta.json").read_text(encoding="utf-8"))
        inputs = ["assets/uaes/benchmarks/HEAD/*.jsonl", "assets/uaes/rulebook/HEAD/条文/*.json"]
        if meta.get("benchmark") != "HEAD" or not meta.get("commit") or subprocess.run(["git", "diff", "--quiet", meta["commit"], "--", *inputs], cwd=ROOT).returncode:
            sys.exit("深度复核运行未绑定相同的 UAES 条文和基准，不能对照")
    every = []
    for run_dir in map(Path, args.runs):
        summary, lines, verdicts = _summary(run_dir)
        (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
        (run_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        score = f"{summary['agree']}/{summary['rows']} 与参考一致" if summary["rows"] else f"{len(verdicts)}/{summary['planned']} 已审核，无参考"
        cost = f"编码已知用量约 {summary['cost_usd']} 美元" if summary["cost_usd"] is not None else "编码费用未知"
        if vision := summary["vision_usage"]:
            cost += f"，转写已知用量另计约 {vision['priced_usd']} 美元" if vision["priced_usd"] is not None else "，转写费用未知"
        print(f"{summary['name']}：{score}，未审 {summary['unaudited']}，{cost} → {run_dir / 'summary.md'}")
        every.append((summary["name"], verdicts))
    if args.deep:
        deep = {(row["batch"], row["source"], row["clause"]): row["status"] for row in _jsonl(Path(args.deep) / "results.jsonl") if row.get("kind") == "finding"}
        name, verdicts = every[0]
        shared = [key for key in verdicts if key in deep]
        table = Counter((deep[key], verdicts[key]["status"]) for key in shared)
        print(f"与深度复核 {args.deep} 对照（{len(shared)} 行共有）：一致 {sum(count for (a, b), count in table.items() if a == b)}")
        for (a, b), count in sorted(table.items()):
            if a != b:
                print(f"  深度复核 {STATUS.get(a, a)} → 纯代理 {STATUS.get(b, b)}：{count}")
    if len(every) > 1:
        keys = set.intersection(*(set(verdicts) for _name, verdicts in every))
        flips = [key for key in sorted(keys) if len({verdicts[key]["status"] for _name, verdicts in every}) > 1]
        hard = [key for key in flips if {"PASS", "NG"} <= {verdicts[key]["status"] for _name, verdicts in every}]
        print(f"{len(every)} 次运行共有 {len(keys)} 行：结论不一致 {len(flips)} 行，其中通过与不通过互换 {len(hard)} 行")
        for batch, file, clause in flips:
            print(f"  {clause}《{Path(file).name}》：{' / '.join(verdicts[(batch, file, clause)]['status'] for _name, verdicts in every)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("run")
    sub.add_argument("--corpus", choices=("li", "nio"), help="对照客户人工判定表，省略时使用 UAES 基准 HEAD")
    sub.add_argument("--batch", action="append", default=[], help="批次名（基准的 batches.jsonl，或人工判定表的组合ID）；可重复")
    sub.add_argument("--only", action="append", default=[], help="只审这条条款（如 PCE:2）；可重复。同一文件的其他条款不审也不对照")
    sub.add_argument("--rows", help="只审这个文件列出的行：每行一个 JSON 数组 [批次, 原件路径, 条款]；配 --all 时只跑有行的批次")
    sub.add_argument("--reading-from", help="复用同批原件的派生视图与阅卷案卷，配合 --no-read 时只复用视图")
    sub.add_argument("--name")
    sub.add_argument("--seconds", type=int, default=0, help="审一条条款的时限，0 为不限（默认：质量优先于时间）")
    sub.add_argument("--read-seconds", type=int, default=0, help="阅卷一份文件的时限，0 为不限")
    sub.add_argument("--concurrency", type=int, default=12, help="同时工作的审核代理数，所有批次合计")
    sub.add_argument("--batch-concurrency", type=int, default=0, help="同时排上调度台的最大批次数（0 为自动内聚预热）")
    sub.add_argument("--all", action="store_true", help="基准的全部批次")
    sub.add_argument("--resume", action="store_true", help="接着跑同名运行：已有结论的条款不再审")
    sub.add_argument("--repeat", type=int, default=1)
    sub.add_argument("--no-read", action="store_true")
    sub.add_argument("--no-transcribe", action="store_true")
    sub.add_argument("--no-focus", action="store_true")
    sub.add_argument("--challenge", action="store_true", help="强制全量打开质证和裁决")
    sub.add_argument("--no-challenge", action="store_true", help="关闭一切质证（含高风险触发式定向质证）")
    sub.add_argument("--challenge-mode", choices=("off", "auto", "all"), default="auto", help="质证策略：auto 按高风险信号定向触发（默认），all 全量质证，off 关闭")
    sub.add_argument("--image-tag", default="dev")
    sub.add_argument("--build", action="store_true", help="先重建镜像")
    sub.add_argument("--source", action="store_true", help="把工作区的 packages/auditor/src 挂进容器，免重建")
    sub.add_argument("--detach", action="store_true", help="起了就返回，不等它跑完；之后用 status、pause、stop、resume、finish")
    sub.set_defaults(run=run)
    sub = commands.add_parser("runs")
    sub.set_defaults(run=runs)
    for command, act in (("status", status), ("pause", pause), ("stop", stop), ("finish", finish), ("resume", resume)):
        sub = commands.add_parser(command)
        sub.add_argument("name")
        if command == "resume":
            sub.add_argument("--wait", action="store_true", help="等它跑完并出汇总，不立即返回")
            sub.add_argument("--batch", action="append", default=[], help="这次只接着跑这几个批次（可重复）；不给就跑全部")
            sub.add_argument("--concurrency", type=int, help="改用这个并发数接着跑；不给就沿用原来的")
        if command == "status":
            sub.add_argument("--detail", action="store_true", help="另列每个批次的每份文件、每条条款的状态和时间（进度面板用）")
        sub.set_defaults(run=act)
    sub = commands.add_parser("report")
    sub.add_argument("runs", nargs="+")
    sub.add_argument("--deep", help="深度复核基准的一次运行目录，用来对照")
    sub.set_defaults(run=report)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
