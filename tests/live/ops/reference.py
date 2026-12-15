"""The reference for the /ops live acceptance (apps/web/README.md「运营后台验收」O1, O1b), run inside one API container.

`run.py` sends this file on stdin to `python -I -B -` with a first line `CONFIG = {...}` and stores what it prints.
It reads only: one read-only transaction of its own, the read the enterprise's own `/usage` route makes, and legacy
usage pages. It does not use the operators' read or route. Enterprises and initiators leave only as HMACs.
"""

import hashlib
import hmac
import json
import os
import resource
import signal
import sys
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

UNNAMED = "发起人信息不可用"
STATES = ("charged", "pending", "processing", "unknown", "trial")
LEGACY_PAGES, LEGACY_PAGE_SIZE = 100, 100
SHANGHAI = ZoneInfo("Asia/Shanghai")
# The runner stops waiting after 900 s; the container ends this run before that, so no transaction outlives it.
DEADLINE_SECONDS, STATEMENT_MS = 780, 120000
# Memory: this run starts only with 256 MiB free in the container, keeps 128 MiB of that for the service, and ends
# itself when its resident memory passes the rest (a limit on virtual memory would refuse loading the product code).
# The container itself must also keep 64 MiB: a full container may be restarted as a whole (memory.oom.group).
HEADROOM, SPARE, UNLIMITED, FLOOR = 256 * 2**20, 128 * 2**20, 2**30, 64 * 2**20


def _headroom() -> int:
    """The container's memory limit less what it uses now (cgroup v2, else v1); an unlimited container counts 1 GiB."""
    for current, limit in (("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"), ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        if os.path.exists(current):
            with open(current) as used_file, open(limit) as limit_file:
                used, cap = int(used_file.read()), limit_file.read().strip()
            return (UNLIMITED if cap == "max" or int(cap) >= 2**60 else int(cap)) - used
    raise OSError("no memory accounting")


def _resident() -> int:
    with open("/proc/self/statm") as handle:
        return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")


def _watch(cap: int) -> None:
    """End this run as soon as its resident memory passes `cap` or the container has less than FLOOR left; the kernel
    would also kill it first (oom_score_adj)."""

    def loop() -> None:
        while True:
            if _resident() > cap or _headroom() < FLOOR:
                sys.stdout.write(json.dumps({"ok": False, "stage": "memory", "error": "over_cap"}))
                sys.stdout.flush()
                os._exit(0)
            time.sleep(0.05)

    threading.Thread(target=loop, daemon=True).start()


def _states() -> dict:
    return {state: {"count": 0, "points": 0} for state in STATES}


def _legacy(settings, item: str) -> dict:
    """Every legacy paid record of this usage item, read page by page from inside the cluster."""
    import httpx

    url = settings.legacy_usage_search_url.strip()
    if not url or not item:
        return {"error": "not_configured"}
    rows: list[dict] = []
    with httpx.Client(timeout=10) as http:
        for page in range(1, LEGACY_PAGES + 1):
            response = http.post(url, json={"ai_item_id": item, "page_no": page, "page_size": LEGACY_PAGE_SIZE})
            body = response.json()
            data = body.get("data") if isinstance(body, dict) else None
            if response.status_code != 200 or body.get("code") != 0 or not isinstance(data, dict) or not isinstance(data.get("list"), list):
                return {"error": "legacy_refused"}
            rows.extend(row for row in data["list"] if isinstance(row, dict))
            if not data.get("has_more") or not data["list"]:
                return {"rows": rows}
    return {"error": "too_many_pages"}


def _legacy_row(row: dict) -> tuple[str | None, int | None, str | None]:
    """(tenant key, points or None when not a whole number, operation minute in Beijing time or None)."""
    amount = row.get("usage_amount")
    credit = amount.get("credit") if isinstance(amount, dict) else None
    points = credit if isinstance(credit, int) and not isinstance(credit, bool) and credit >= 0 else None
    minute = None
    try:
        details = json.loads(row.get("details") or "{}")
        minute = datetime.strptime(str(details.get("OpenApp_OperationTime")), "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, AttributeError):
        pass
    key = row.get("tenant_key")
    return (key if isinstance(key, str) and key else None, points, minute)


def run(config: dict) -> dict:
    stage = "setup"
    try:
        signal.alarm(DEADLINE_SECONDS)
        with open("/proc/self/oom_score_adj", "w") as handle:
            handle.write("1000")
        stage = "headroom"
        free = _headroom()
        if free < HEADROOM:
            return {"ok": False, "stage": stage, "error": "too_little_memory"}
        _watch(free - SPARE)
        stage = "setup"
        os.environ["PGOPTIONS"] = f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_MS}"
        key = bytes.fromhex(config["key"])

        def mac(text: str) -> str:
            return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()[:16]

        stage = "settings"
        from product import runtime_config as rc
        from product.composition import build_product_store
        from product.identity import Principal
        from product.settings import Settings

        # The configuration in effect: the current revision over the deployment's environment. The free points it is
        # compared on are read from the revision as stored (read-only), not through the product's configuration loading.
        rc.Runtime(service=None, role="api").prime(wait_seconds=30)
        settings = Settings()
        store = build_product_store(settings, role="api")
        item = settings.feishu_ai_item_id.strip()
        mode = config["mode"]

        stage = "legacy"
        legacy = _legacy(settings, item) if config.get("legacy") else None

        stage = "database"
        with store._conn() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if conn.execute("SHOW default_transaction_read_only").fetchone()[0] != "on":
                return {"ok": False, "stage": stage, "error": "not_read_only"}
            # The free points as the revision stores them, not as the product's configuration loading gives them.
            found = conn.execute("SELECT config_values FROM product.config_revisions ORDER BY id DESC LIMIT 1").fetchone()
            stored = (found[0] if found else None) or {}
            shared = str(stored.get("FEISHU_FREE_TRIAL_QUOTA_POINTS") or "").strip()
            settings.feishu_free_trial_quota_points = int(shared) if shared else Settings.model_fields["feishu_free_trial_quota_points"].default
            settings.feishu_trial_quota_overrides = {str(k).strip(): int(v) for k, v in json.loads(stored.get("FEISHU_TRIAL_QUOTA_OVERRIDES") or "{}").items()}
            tenants = {str(row[1]): str(row[0]) for row in conn.execute("SELECT id, external_key FROM product.tenants WHERE provider = 'feishu'")}
            used = {str(row[0]) for row in conn.execute("SELECT DISTINCT tenant_id FROM product.usage_events")}
            baselines = (
                {str(row[0]): int(row[1]) for row in conn.execute("SELECT tenant_key, consumed_points FROM product.trial_cutover_baselines WHERE provider = 'feishu' AND ai_item_id = %s", (item,))}
                if item
                else {}
            )
            totals: dict[str, int] = {}
            via_meego: dict[str, int] = {}
            for tenant_id, total, meego in conn.execute(
                """SELECT u.tenant_id, SUM(u.consumed_points), COALESCE(SUM(u.consumed_points) FILTER (WHERE m.round_id IS NOT NULL), 0)
                   FROM product.usage_events u
                   LEFT JOIN (SELECT DISTINCT tenant_id, round_id FROM product.meego_submissions
                              WHERE state = 'accepted' AND round_id IS NOT NULL) m ON m.tenant_id = u.tenant_id AND m.round_id = u.round_id
                   GROUP BY u.tenant_id"""
            ):
                totals[str(tenant_id)], via_meego[str(tenant_id)] = int(total), int(meego)
            meego_rounds: dict[str, set[str]] = {}
            for tenant_id, round_id in conn.execute("SELECT tenant_id, round_id FROM product.meego_submissions WHERE state = 'accepted' AND round_id IS NOT NULL"):
                meego_rounds.setdefault(str(tenant_id), set()).add(str(round_id))
            # Enterprises with a setting: admitted or with own free points in the current revision, an own model, or a
            # serving Feishu Project space. Read as stored, without the product's configuration loading.
            found = conn.execute("SELECT config_values FROM product.config_revisions ORDER BY id DESC LIMIT 1").fetchone()
            values = (found[0] if found else None) or {}
            configured = {part.strip() for part in str(values.get("PPAP_CURRENT_TENANT_ALLOWLIST") or "").split(",") if part.strip()}
            configured |= {str(key) for key in json.loads(values.get("FEISHU_TRIAL_QUOTA_OVERRIDES") or "{}")}
            configured |= {str(row[0]) for row in conn.execute("SELECT t.external_key FROM product.tenant_model_credentials c JOIN product.tenants t ON t.id = c.tenant_id")}
            configured |= {str(row[0]) for row in conn.execute("SELECT ppap_tenant_key FROM product.meego_spaces WHERE disabled_at IS NULL")}
            users: dict[tuple[str, str, str], set[str]] = {}
            for tenant_id, round_id, version_id, user_id in conn.execute(
                "SELECT DISTINCT tenant_id, round_id, file_version_id, user_id FROM product.usage_events WHERE round_id IS NOT NULL AND file_version_id IS NOT NULL"
            ):
                users.setdefault((str(tenant_id), str(round_id), str(version_id)), set()).add(str(user_id))

        legacy_by_key: dict[str, dict] = {}
        legacy_rows: dict[str, list] = {}
        if legacy is not None and "rows" in legacy:
            for row in legacy["rows"]:
                tenant_key, points, minute = _legacy_row(row)
                if tenant_key is None:
                    continue
                entry = legacy_by_key.setdefault(tenant_key, {"count": 0, "points": 0, "points_known": True})
                entry["count"] += 1
                if points is None:
                    entry["points_known"] = False
                else:
                    entry["points"] += points
                legacy_rows.setdefault(tenant_key, []).append([minute, points])

        stage = "usage"

        def own_page(tenant_key: str) -> dict:
            """What the enterprise's own `/usage` route reads, with the identity of its web session."""
            tenant_id = tenants[tenant_key]
            principal = Principal(user_id="", tenant_id=tenant_id, provider="feishu", app_id=settings.feishu_app_id, tenant_key=tenant_key, subject="", membership="member")
            page = store.list_audit_usage(principal, {"range": "all", "search": "", "settlement": "", "page": 1, "page_size": 10}, every_entry=True)
            states = _states()
            for entry in page["entries"]:
                states[entry["settlement"]["state"]]["count"] += 1
                states[entry["settlement"]["state"]]["points"] += entry["points"]
            total, remaining = page["summary"]["free_total"]["value"], page["summary"]["free_remaining"]["value"]
            figures = {
                "current": True,
                "states": states,
                "free": None if total is None or remaining is None else {"total": total, "used": total - remaining},
                "unattributed": page["unattributed"]["points"],
                "channels": {"meego": via_meego.get(tenant_id, 0), "other": totals.get(tenant_id, 0) - via_meego.get(tenant_id, 0)},
                "trial_baseline": baselines.get(tenant_key, 0),
            }
            people: dict[str, dict] = {}
            rounds = meego_rounds.get(tenant_id, set())
            for entry in page["entries"]:
                person = people.setdefault(entry["initiator"], {"count": 0, "points": 0, "states": _states(), "channels": {"meego": 0, "other": 0}, "users": set()})
                person["count"] += 1
                person["points"] += entry["points"]
                person["states"][entry["settlement"]["state"]]["count"] += 1
                person["states"][entry["settlement"]["state"]]["points"] += entry["points"]
                round_id, version_id = str(entry["reference"]["round_id"]), str(entry["reference"]["file_version_id"])
                person["channels"]["meego" if round_id in rounds else "other"] += 1
                person["users"] |= users.get((tenant_id, round_id, version_id), set())
            return {"figures": figures, "people": people}

        def never_signed_in(tenant_key: str) -> dict:
            total = settings.trial_quota_points(tenant_key) if item else None
            baseline = baselines.get(tenant_key, 0)
            return {
                "current": False,
                "states": _states(),
                "free": None if total is None else {"total": total, "used": min(total, max(0, baseline))},
                "unattributed": 0,
                "channels": {"meego": 0, "other": 0},
                "trial_baseline": baseline,
            }

        def figures_of(tenant_key: str) -> dict:
            return own_page(tenant_key)["figures"] if tenant_key in tenants else never_signed_in(tenant_key)

        def people_out(people: dict) -> dict:
            return {
                mac(name): {"count": p["count"], "points": p["points"], "states": p["states"], "channels": p["channels"], "users": len(p["users"]), "unnamed": name == UNNAMED}
                for name, p in people.items()
            }

        by_mac = {mac(tenant_key): tenant_key for tenant_key in tenants}
        result: dict = {"ok": True, "mode": mode}

        if mode in ("A", "B"):
            if legacy is None or "error" in legacy:
                return {"ok": False, "stage": "legacy", "error": (legacy or {}).get("error", "not_read")}
            keys = {tenant_key for tenant_key, tenant_id in tenants.items() if tenant_id in used} | set(baselines) | set(legacy_by_key) | configured
            enterprises = {}
            pages = {}
            for tenant_key in sorted(keys):
                if tenant_key in tenants:
                    pages[tenant_key] = own_page(tenant_key)
                    figures = pages[tenant_key]["figures"]
                else:
                    figures = never_signed_in(tenant_key)
                enterprises[mac(tenant_key)] = {**figures, "legacy": legacy_by_key.get(tenant_key, {"count": 0, "points": 0, "points_known": True})}
            result["enterprises"] = enterprises
            result["unassigned_legacy"] = sum(1 for row in legacy["rows"] if _legacy_row(row)[0] is None)
            result["legacy_without_time"] = sum(1 for row in legacy["rows"] if _legacy_row(row)[2] is None)

            def qualifies(tenant_key: str, name_mac: str | None = None) -> list[str]:
                """The initiators of this enterprise that may be the one chosen: named, and one person by that name."""
                page = pages.get(tenant_key)
                if not page or mac(tenant_key) == config["own"]:
                    return []
                names = [name for name, person in page["people"].items() if name != UNNAMED and len(person["users"]) == 1]
                return [name for name in names if name_mac is None or mac(name) == name_mac]

            pick = config.get("pick")
            if mode == "A":
                candidates = sorted((mac(tenant_key), tenant_key) for tenant_key in pages if qualifies(tenant_key))
                foreign = None
                if candidates:
                    chosen_mac, chosen = candidates[0]
                    people = pages[chosen]["people"]
                    name = sorted(qualifies(chosen), key=lambda value: (-people[value]["count"], mac(value)))[0]
                    foreign = {"enterprise": chosen_mac, "initiator": mac(name)}
                with_legacy = sorted(mac(tenant_key) for tenant_key, entry in legacy_by_key.items() if entry["count"] > 0)
                pick = {"foreign": foreign, "legacy": with_legacy[0] if with_legacy else None}
                result["pick"] = pick
                result["foreign_candidates"] = len(candidates)
            else:
                foreign = pick.get("foreign")
                result["pick_holds"] = {
                    "foreign": foreign is None or bool(qualifies(by_mac.get(foreign["enterprise"], ""), foreign["initiator"])),
                    "legacy": pick.get("legacy") is None or any(mac(k) == pick["legacy"] and v["count"] > 0 for k, v in legacy_by_key.items()),
                }
            if pick.get("legacy"):
                chosen = next((tenant_key for tenant_key in legacy_by_key if mac(tenant_key) == pick["legacy"]), None)
                result["legacy_rows"] = legacy_rows.get(chosen, []) if chosen else None
            return result

        if mode in ("C", "D"):
            tenant_key = by_mac.get(config["own"])
            if tenant_key is None:
                return {"ok": False, "stage": stage, "error": "own_not_found"}
            page = own_page(tenant_key)
            return {**result, "enterprise": config["own"], "figures": page["figures"], "people": people_out(page["people"])}

        if mode in ("E", "F"):
            foreign = config["pick"]["foreign"]
            tenant_key = by_mac.get(foreign["enterprise"])
            if tenant_key is None:
                return {"ok": False, "stage": stage, "error": "foreign_not_found"}
            page = own_page(tenant_key)
            people = people_out(page["people"])
            chosen = people.get(foreign["initiator"])
            holds = chosen is not None and chosen["users"] == 1 and not chosen["unnamed"]
            return {**result, "enterprise": foreign["enterprise"], "figures": page["figures"], "people": people, "pick_holds": holds}

        return {"ok": False, "stage": "mode", "error": "unknown_mode"}
    except Exception as exc:  # noqa: BLE001 - only the stage and the kind of failure may leave the container
        return {"ok": False, "stage": stage, "error": type(exc).__name__}


if __name__ == "__main__":
    answer = run(CONFIG)  # noqa: F821 - the runner's first line
    answer["peak_rss_mib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    try:
        with open("/sys/fs/cgroup/memory.oom.group") as handle:
            answer["oom_group"] = handle.read().strip()
    except OSError:
        answer["oom_group"] = None
    sys.stdout.write(json.dumps(answer, ensure_ascii=False, sort_keys=True))
