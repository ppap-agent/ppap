"""Runner of the /ops live acceptance O13 (apps/web/README.md「运营后台验收」): the operator checks the saved platform
models on 配置页「模型」 once. The enterprise's own model is checked inside O9 (tenant_model.py), with this file's
snippets and judgement. Not part of CI; the owner approves the run. The check calls each model once and charges no
points; it writes nothing, so there is nothing to clean up after it (出错收尾).

The operator's sign-in stays in the browser. This runner reads the cluster only to see which build runs (`get`) and
never enters a container: the comparison before and after the check is the page's own reads of the back office. What
the page shows and its reads come back through the browser tool's answer, which is padded so the tool keeps it in a
file, and are kept in DIR (0700, files 0600) until `verdict` judges them and deletes them.

    model_check.py init --run DIR --commit TESTED    # DIR new; TESTED deployed; this folder committed; the Story's
                                                      # contract tests on TESTED
    (browser, the operator signed in, window 1440x900) open https://ppap.icoastline.com/ops/config (its 「模型」 tab)
    model_check.py snippet --run DIR --step given    # run it with the browser tool's javascript call: it starts the
                                                      # page's request recorder, then reads (again until taken, in the
                                                      # same page)
    model_check.py take --run DIR --name given FILE  # says whether the Given holds: "click" or "do not click"
    model_check.py snippet --run DIR --step click    # given once, only after a held Given: in the page `given` ran
                                                      # in, it reads the revision and the change log, then clicks
                                                      # 「检查平台模型」 once
    model_check.py snippet --run DIR --step result   # waits at most 30 seconds for the result; run it again (a read)
                                                      # while its answer is not ready
    model_check.py take --run DIR --name result FILE
    model_check.py verdict --run DIR                  # once: O13's verdict and the evidence to record
    model_check.py clean --run DIR

The page is not reloaded between `given` and `result`: from `given` on, every request the page sends is recorded with
its method (what it sent before `given` is not this run's), and the click and its result are seen in that one page. A
check whose result does not show is 没证明 and is never clicked again. Each verdict item is true (consistent), false
(inconsistent) or null (unread, or 没证明 for a reason outside the check); O13 is proven only when every item is true.
Printed evidence is counts, booleans, whether revisions agree and seconds only.
Run it from the repository root with `uv run --no-sync python tests/live/ops/model_check.py`.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config as o3
import run as o1

TEST_FILES = ("apps/api/tests/test_ops_config.py",)
# The Story's 前提, each by the tests that prove it.
CONTRACT_TESTS = (
    # 检查只给运营人员本人的网页登录（同 O2）; not a signing moment.
    "apps/api/tests/test_ops_config.py::test_every_config_route_is_for_an_operators_own_web_sign_in",
    # 平台查当前修订、企业查已保存的自带模型（没有时说没有）; four uses once each; nothing written; no plaintext.
    "apps/api/tests/test_ops_config.py::test_a_model_check_reports_each_use_and_changes_nothing",
    # 模型服务的报错回显了密钥片段时，答复和日志里也没有明文: a refusal is reported by its status only.
    "apps/api/tests/test_ops_config.py::test_a_model_check_reports_a_providers_refusal_by_its_status_only",
    # 保存平台模型、企业自带模型都不调用模型.
    "apps/api/tests/test_ops_config.py::test_saving_models_calls_no_model",
)
USES = {"text": "文本", "structured": "结构化输出", "vision": "识图", "coding": "深度模式"}
USES_BY_LABEL = {label: use for use, label in USES.items()}
# A failed use's reason as the page words it, by how its text begins (the rest of the wording is the page's own).
REASON_STARTS = (("超时", "timeout"), ("模型服务拒绝", "provider_status"), ("回答不合要求", "invalid_output"), ("连不上", "request_failed"), ("没有可用的", "unconfigured"))
# 3 分钟内: from the click to the result on the page.
LIMIT_MS = 180_000
# The server's clock against the browser's: a check time this much before the click still counts as after it.
SKEW_SECONDS = 5.0
BEIJING = timezone(timedelta(hours=8))
# 当前修订里平台的文本、识图模型都已设置: endpoint, model and key of each.
REQUIRED = tuple(f"PPAP_MODEL_{use}_{part}" for use in ("TEXT", "VISION") for part in ("BASE_URL", "MODEL", "API_KEY"))
PLATFORM = {"scope": 'section[aria-label="平台模型"]', "button": "检查平台模型", "result": 'section[aria-label="平台模型的检查结果"]', "check": "^/ops/config/model-check$"}
# Paths only a change or a check calls: seen among the page's requests (beyond the one check), the browser wrote.
WRITE_ONLY = re.compile(r"/ops/config/(plugins|revert)|/ops/meego-spaces/disable|/ops/tenant-models/.+|/ops/config/model-check")
NAMES = ("given", "result")

# ---- the snippets, shared with O9 ------------------------------------------------------------------------------------

# Reads with the page's own fetch as it was before any wrapping, and the back office's paths as kept: no query, an
# enterprise key in the path written {own} (the signed-in person's enterprise) or {other}. `install` starts the
# recorder once per page: the resource timing buffer made large enough to keep every request from then on (whether it
# had filled before is noted), every fetch and XMLHttpRequest the page sends from then on with its method (the check
# request's answer kept), and a MutationObserver noting when the result or a failure shows after the click (it is not
# slowed as timers are while the pane is hidden).
_BASE = r"""
  const pad = value => JSON.stringify(value) + ' '.repeat(120000)
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
  const scope = () => document.querySelector(__SCOPE__)
  const result = () => document.querySelector(__RESULT__)
  const button = () => [...(scope()?.querySelectorAll('button') || [])].find(node => node.innerText.trim() === __BUTTON__ || node.innerText.trim() === '正在检查…')
  const failure = () => [...(scope()?.querySelectorAll('[aria-live="polite"] [role=alert]') || [])].map(node => node.innerText.trim()).join('\n')
  const busy = () => document.querySelector('main [role=status][aria-label^="正在读取"]')
  const check = new RegExp(__CHECK__)
  const base = async (fetcher) => String((await fetcher('/ops/runtime-config.json', {cache: 'no-store'}).then(r => r.json(), () => ({}))).api_url || '').replace(/\/$/, '')
  const reader = (fetcher, api) => async path => {
    try {const response = await fetcher(api + path, {credentials: 'include', cache: 'no-store'}); return {status: response.status, body: await response.text()}}
    catch (error) {return {status: 0, body: ''}}
  }
  const keyed = (api, own) => url => {
    const full = new URL(String(url), location.href).href, root = api ? new URL(api, location.href).href.replace(/\/$/, '') : ''
    const plain = root && full.startsWith(root + '/') ? full.slice(root.length) : new URL(full).pathname
    return plain.split(/[?#]/)[0].replace(/^\/ops\/(tenants|tenant-models)\/([^/]+)/, (_, kind, key) => `/ops/${kind}/${decodeURIComponent(key) === own ? '{own}' : '{other}'}`)
  }
  const ownOf = answer => {try {return answer.status === 200 ? JSON.parse(answer.body)?.identity?.tenant_key || '' : ''} catch (error) {return ''}}
  // The back office's requests in the resource timing since `from` (a performance time), by path as kept.
  const timed = (where, from) => {
    const counts = {}
    for (const entry of performance.getEntriesByType('resource')) {
      if (!['fetch', 'xmlhttprequest'].includes(entry.initiatorType) || entry.startTime < from) continue
      const path = where(entry.name)
      if (/^\/ops\//.test(path) && !/runtime-config\.json$/.test(path)) counts[path] = (counts[path] || 0) + 1
    }
    return counts
  }
  const install = (original, api, where) => {
    if (window.__opsModelCheck) return window.__opsModelCheck
    // The browser keeps 250 entries unless told otherwise; at 250 some may have been dropped already.
    const kept = performance.getEntriesByType('resource').length
    const state = window.__opsModelCheck = {installed_at: Date.now() / 1000, t_install: performance.now(), full_before: kept >= 250, full_event: false,
      clicked: false, why: null, final: null, at: null, t_click: null, shown_ms: null, failed_ms: null, busy_seen: false, checks_before_click: null,
      full_at_click: null, requests: [], original, api, where}
    performance.addEventListener('resourcetimingbufferfull', () => {state.full_event = true})
    performance.setResourceTimingBufferSize(100000)
    window.fetch = function (input, init) {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      const method = String(init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase()
      const entry = {method, path: where(url), t: performance.now(), status: null}
      state.requests.push(entry)
      return original(input, init).then(async response => {
        entry.status = response.status
        entry.t_end = performance.now()
        if (method !== 'GET' && check.test(entry.path)) entry.body = await response.clone().text().catch(() => null)
        return response
      }, error => {entry.status = 0; throw error})
    }
    const open = XMLHttpRequest.prototype.open
    XMLHttpRequest.prototype.open = function (method, url, ...rest) {
      state.requests.push({method: String(method).toUpperCase(), path: where(url), t: performance.now(), status: null, xhr: true})
      return open.call(this, method, url, ...rest)
    }
    state.watch = () => {
      if (state.t_click === null) return
      const now = Math.round(performance.now() - state.t_click)
      if (button()?.innerText.trim() === '正在检查…') state.busy_seen = true
      if (state.shown_ms === null && result()) state.shown_ms = now
      if (state.failed_ms === null && failure()) state.failed_ms = now
      if (!state.final) state.final = state.shown_ms !== null ? 'shown' : state.failed_ms !== null ? 'failed' : now > __LIMIT__ ? 'timeout' : null
    }
    new MutationObserver(state.watch).observe(document.documentElement, {subtree: true, childList: true, characterData: true, attributes: true})
    return state
  }
"""

# Before the click (O13's Given): starts the recorder, then where the page is, whether it has finished reading, whether
# a result or the button shows, and the page's reads named. Run again in the same page, it keeps the recorder it started.
_GIVEN = (
    r"""(await (async () => {"""
    + _BASE
    + r"""
  const original = window.__opsModelCheck?.original || window.fetch.bind(window), api = await base(original), read = reader(original, api)
  const me = await read('/me'), state = install(original, api, keyed(api, ownOf(me)))
  const end = Date.now() + 31000
  while (!(scope() && !busy() && (button() || result())) && Date.now() < end) await sleep(500)
  const ready = !!scope() && !busy()
  const answers = [me, ...await Promise.all(__READS__.map(read))]
  return pad({kind: 'model-check-given', path: location.pathname, search: location.search, ready, result_shown: !!result(), button: !!button(),
    me: answers[0], read: answers[1] || null, reads: answers.slice(2), installed_at: state.installed_at, full_before: state.full_before, captured_at: Date.now() / 1000})
})())"""
)

# The click, once per page: the reads before it, the recorder (O13: the one `given` started in this page; O9: started
# here), how many check requests the page made before (from the resource timing since it loaded; not known once the
# buffer had filled), then one click of the button. A timer gives up 3 minutes after the click when nothing showed. It
# answers at once; `result` waits for the outcome.
_CLICK = (
    r"""(await (async () => {"""
    + _BASE
    + r"""
  if (window.__opsModelCheck?.clicked) return {clicked: false, why: 'clicked_already'}
  if (__NEED_GIVEN__ && !window.__opsModelCheck) return {clicked: false, why: 'no_given_in_this_page'}
  const original = window.__opsModelCheck?.original || window.fetch.bind(window), api = await base(original), read = reader(original, api)
  const me = await read('/me'), state = install(original, api, keyed(api, ownOf(me)))
  state.before = await Promise.all(__BEFORE__.map(read))
  state.before_at = Date.now() / 1000
  const target = button()
  const why = !/^\/ops\//.test(location.pathname) ? 'wrong_page' : result() ? 'result_shown' : !target || target.disabled || target.innerText.trim() !== __BUTTON__ ? 'no_button' : null
  if (why) {state.why = why; state.final = 'not_clicked'; return {clicked: false, why}}
  state.checks_before_click = Object.entries(timed(state.where, 0)).reduce((sum, [path, count]) => sum + (check.test(path) ? count : 0), 0)
  state.full_at_click = state.full_before || state.full_event
  state.clicked = true
  state.at = Date.now() / 1000
  state.t_click = performance.now()
  const timer = setInterval(() => {state.watch(); if (state.final) clearInterval(timer)}, 1000)
  target.click()
  return {clicked: true}
})())"""
)

# The outcome of that click: waits at most 30 seconds for it, then hands back what the result shows (its line, the
# check time, each use's term and value), every request the recorder saw (its time from the click: negative before it),
# the reads before the click and after the result, and the resource timing since the recorder started. Not ready while
# the check is still running.
_RESULT = (
    r"""(await (async () => {"""
    + _BASE
    + r"""
  const state = window.__opsModelCheck
  if (!state || !state.clicked && !state.final)
    return pad({kind: 'model-check', path: location.pathname, search: location.search, ready: true, state: 'not_clicked', why: 'not_in_this_page', captured_at: Date.now() / 1000})
  const end = Date.now() + 30000
  while (!state.final && Date.now() < end) {state.watch(); if (!state.final) await sleep(500)}
  const read = reader(state.original, state.api)
  const section = result(), stamp = section?.querySelector('p time')
  const pairs = [...(section?.querySelectorAll('dl > dt') || [])].map(term => [term.innerText.trim(), (term.nextElementSibling?.innerText || '').replace(/\s+/g, ' ').trim(),
    [...(term.nextElementSibling?.querySelectorAll('[data-slot=badge]') || [])].map(badge => badge.innerText.trim())])
  const after = state.final ? await Promise.all(['/me', ...__AFTER__].map(read)) : []
  const from = t => state.t_click === null || t == null ? null : Math.round(t - state.t_click)
  const requests = state.requests.map(({t, t_end, ...entry}) => ({...entry, at_ms: from(t), ended_ms: from(t_end)}))
  return pad({kind: 'model-check', path: location.pathname, search: location.search, ready: !!state.final, state: state.final, why: state.why,
    installed_at: state.installed_at, clicked_at: state.at, before_at: state.before_at, shown_ms: state.shown_ms, failed_ms: state.failed_ms, busy_seen: state.busy_seen,
    checks_before_click: state.checks_before_click, full_at_click: state.full_at_click,
    failure: failure(), line: (section?.querySelector('p')?.innerText || '').replace(/\s+/g, ' ').trim(), time: stamp?.getAttribute('datetime') || null,
    time_text: (stamp?.innerText || '').trim(), pairs, text: scope()?.innerText || '', requests, before: state.before || [],
    me: after[0] || null, read: after[1] || null, reads: after.slice(2), since_install: timed(state.where, state.t_install), captured_at: Date.now() / 1000})
})())"""
)


def _fill(template: str, place: dict, need_given: bool = False, **lists: tuple[str, ...]) -> str:
    out = template
    for name, value in (("SCOPE", place["scope"]), ("RESULT", place["result"]), ("BUTTON", place["button"]), ("CHECK", place["check"])):
        out = out.replace(f"__{name}__", json.dumps(value, ensure_ascii=False))
    for name, value in lists.items():
        out = out.replace(f"__{name.upper()}__", json.dumps(list(value)))
    return out.replace("__LIMIT__", str(LIMIT_MS)).replace("__NEED_GIVEN__", "true" if need_given else "false")


def given_snippet(place: dict, reads: tuple[str, ...]) -> str:
    return _fill(_GIVEN, place, reads=reads)


def click_snippet(place: dict, before: tuple[str, ...], need_given: bool = False) -> str:
    """The click; with `need_given` only in the page where `given_snippet` started the recorder."""
    return _fill(_CLICK, place, need_given, before=before)


def result_snippet(place: dict, after: tuple[str, ...]) -> str:
    return _fill(_RESULT, place, after=after)


# ---- judging a check, shared with O9 ---------------------------------------------------------------------------------


def _minute(moment: datetime) -> str:
    """A time as the back office shows it: Beijing time, to the minute."""
    return moment.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M")


def _when(value) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else None


def check_requests(capture: dict, check: str) -> list[dict]:
    """The check requests the page sent after the click (anything but a read to the check's path)."""
    return [row for row in capture.get("requests") or [] if row["method"] != "GET" and re.fullmatch(check.strip("^$"), row["path"])]


def answer_of(capture: dict | None, check: str) -> dict | None:
    """The answer of the one check request this click sent: None unless there was exactly one and it answered 200 with
    four uses."""
    if not capture:
        return None
    sent = check_requests(capture, check)
    if len(sent) != 1 or sent[0]["status"] != 200:
        return None
    try:
        body = json.loads(sent[0].get("body") or "")
    except ValueError:
        return None
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list) or sorted(str(item.get("use")) for item in items if isinstance(item, dict)) != sorted(USES):
        return None
    return body


def _shown_use(value: str, badges: list[str]) -> bool | None:
    """One use as the page shows it: True 「通过」, False 「失败」 with a reason (any words: the reason's wording is the
    page's, not compared), None when it is neither."""
    if badges == ["通过"] and value == "通过":
        return True
    if badges == ["失败"] and value.startswith("失败") and value.removeprefix("失败").strip():
        return False
    return None


def _shown_reason(value: str) -> tuple[str | None, int | None]:
    """A failed use's reason as the page shows it: its kind by how the text begins (None when no kind begins it), and
    for a refusal the status code it names (None when it names none)."""
    rest = value.removeprefix("失败").strip()
    kind = next((name for start, name in REASON_STARTS if rest.startswith(start)), None)
    status = re.match(r"模型服务拒绝（状态码 (\d+)）", rest) if kind == "provider_status" else None
    return kind, int(status.group(1)) if status else None


def _same_reason(value: str, item: dict) -> bool:
    """A failed use: the page's reason is of the kind the answer gives, and a refusal names the answer's status."""
    kind, status = _shown_reason(value)
    return kind is not None and kind == item.get("reason") and (kind != "provider_status" or status == item.get("status"))


def uses_shown(capture: dict | None) -> dict[str, bool | None] | None:
    """Each use the result shows, by use; None when the four are not each shown once."""
    if not capture or capture.get("state") != "shown":
        return None
    labels = USES_BY_LABEL
    pairs = capture.get("pairs") or []
    terms = [term for term, _, _ in pairs]
    if sorted(terms) != sorted(USES.values()):
        return None
    return {labels[term]: _shown_use(value, badges) for term, value, badges in pairs}


def outcomes(capture: dict | None, check: str) -> dict[str, bool] | None:
    """Whether each use passed: by the answer, else by what the page shows; None when neither was read."""
    answer = answer_of(capture, check)
    if answer:
        return {item["use"]: item.get("ok") is True for item in answer["items"]}
    shown = uses_shown(capture)
    if shown and all(value is not None for value in shown.values()):
        return {use: bool(value) for use, value in shown.items()}
    return None


def judge(capture: dict | None, check: str, names: str) -> dict:
    """The check as O13's Then words it, on a result taken with `result_snippet`. `names` is how the result line names
    what was checked, from the answer: "revision" (修订 N) or "setting" (the saved time of the setting). Null when the
    check was not clicked here (没证明); false when it was clicked and gave no result in time, or did not give what the
    Story asks."""
    keys = ("result_shown_within_3_minutes", "four_uses_shown", "each_passed_or_failed_with_reason", "one_check_request", "no_check_before_click", "page_as_answer", "checked_after_click")
    if not capture or capture.get("state") == "not_clicked":
        # No button where the Story puts one is the page's failure; anything else kept the click from happening.
        missing = bool(capture) and capture.get("why") == "no_button"
        return dict.fromkeys(keys, False if missing else None)
    shown = uses_shown(capture)
    answer = answer_of(capture, check)
    sent = check_requests(capture, check)
    items: dict = {}
    # 3 分钟内页面逐项显示: from the click to the result; a failure notice or nothing in time is no result.
    items["result_shown_within_3_minutes"] = capture.get("state") == "shown" and capture.get("shown_ms") is not None and capture["shown_ms"] <= LIMIT_MS
    items["four_uses_shown"] = shown is not None
    # 每项是「通过」，或「失败」加原因.
    items["each_passed_or_failed_with_reason"] = shown is not None and all(value is not None for value in shown.values())
    # 这次点击发出的那一个检查请求: of the check requests the recorder saw, one, sent after the click, answered.
    items["one_check_request"] = len(sent) == 1 and sent[0].get("at_ms") is not None and sent[0]["at_ms"] >= 0 and answer is not None
    # No other check before the click, since the page loaded (resource timing): unknown once its buffer had filled.
    before = capture.get("checks_before_click")
    items["no_check_before_click"] = None if capture.get("full_at_click") is not False or before is None else before == 0
    page_same = False
    if answer and shown and all(value is not None for value in shown.values()):
        by_use = {item["use"]: item for item in answer["items"]}
        values = {USES_BY_LABEL[term]: value for term, value, _ in capture.get("pairs") or []}
        # Passed or failed as the answer says; a failure's reason of the answer's kind (by how it begins, not word for
        # word), a refusal naming the answer's status code.
        same_uses = all(shown[use] == (item.get("ok") is True) and (item.get("ok") is True or _same_reason(values[use], item)) for use, item in by_use.items())
        checked, stamp = _when(answer.get("checked_at")), _when(capture.get("time"))
        same_time = checked is not None and stamp is not None and checked == stamp and capture.get("time_text") == _minute(checked)
        line = capture.get("line") or ""
        if names == "revision":
            what = f"修订 {answer.get('revision')}（" in line
        else:
            saved = _when(answer.get("updated_at"))
            what = saved is not None and f"{_minute(saved)} 保存的设置" in line
        page_same = same_uses and same_time and what and "检查于" in line
    items["page_as_answer"] = page_same
    checked = _when((answer or {}).get("checked_at"))
    clicked = capture.get("clicked_at")
    items["checked_after_click"] = checked is not None and clicked is not None and checked.timestamp() >= clicked - SKEW_SECONDS
    return items


def only_reads(capture: dict | None, check: str) -> bool | None:
    """反面证据: from `given` (when the recorder started; what the page sent before is not this run's) to the result, the
    page sent reads only besides the one check: every request the recorder saw was a GET but that one, and the resource
    timing since then shows no path only a change or a check calls, but the check's once."""
    if not capture or capture.get("state") == "not_clicked":
        return None
    sent = [row for row in capture.get("requests") or [] if row["method"] != "GET"]
    pattern = re.compile(check.strip("^$"))
    timed = {path: count for path, count in (capture.get("since_install") or {}).items() if WRITE_ONLY.fullmatch(path)}
    return len(sent) <= 1 and all(pattern.fullmatch(row["path"]) for row in sent) and all(pattern.fullmatch(path) and count <= 1 for path, count in timed.items())


def evidence_of(capture: dict | None, check: str) -> dict:
    """Counts only: the uses shown, passed, failed by reason, and the seconds from the click to the result."""
    shown = uses_shown(capture) or {}
    failed: dict[str, int] = {}
    answer = answer_of(capture, check)
    for item in (answer or {}).get("items", []):
        if item.get("ok") is not True:
            failed[str(item.get("reason"))] = failed.get(str(item.get("reason")), 0) + 1
    return {
        "state": (capture or {}).get("state"),
        "uses_shown": len(shown),
        "passed": sum(value is True for value in shown.values()),
        "failed_by_reason": failed,
        "seconds": round(capture["shown_ms"] / 1000, 1) if capture and capture.get("shown_ms") is not None else None,
        "check_requests": len(check_requests(capture or {}, check)),
    }


# ---- the O13 run -----------------------------------------------------------------------------------------------------

READS = ("/ops/config", "/ops/changes")


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1))
    path.chmod(0o600)


def _read(run: Path, name: str):
    path = run / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _scripts_changed() -> bool:
    """Anything in tests/live/ops not as committed, untracked files included."""
    return bool(o3._git("status", "--porcelain", "--", "tests/live/ops").strip())


def _deployed(identity: dict) -> bool:
    return all(identity.get(key) is True for key in ("version_matches", "manifest_build_matches", "pods_match"))


def init(run: Path, commit: str) -> None:
    if _scripts_changed():
        sys.exit("commit tests/live/ops first (untracked files too): the run uses it as committed")
    script = o3._git("rev-parse", "HEAD:tests/live/ops").strip()
    run.mkdir(mode=0o700, parents=True, exist_ok=False)
    identity = o3._identity(commit)
    o1.TEST_FILES, o1.CONTRACT_TESTS = TEST_FILES, CONTRACT_TESTS
    contracts = o1._contract_tests(run, commit, commit)
    _write(run / "run.json", {"commit": commit, "script": script, "identity": identity, "contract_tests_pass": contracts["contract_tests_pass"]})
    shown = {**{key: identity[key] for key in ("version_matches", "manifest_build_matches", "pods_match")}, "contract_tests_pass": contracts["contract_tests_pass"]}
    print(json.dumps(shown, sort_keys=True))
    print("may start" if all(shown.values()) else "do not start")


def _parsed(answer: dict | None):
    try:
        return json.loads(answer["body"]) if answer and answer.get("status") == 200 else None
    except ValueError:
        return None


def _person(page: dict | None) -> tuple | None:
    """Who the page is signed in as, by its own read of /me: (enterprise, person); None when not read."""
    identity = (_parsed((page or {}).get("me")) or {}).get("identity") or {}
    return (identity["tenant_key"], identity["subject"]) if identity.get("tenant_key") and identity.get("subject") else None


def _given(meta: dict, page: dict) -> dict:
    """O13's Given, on the page before the click: the release and the contract tests, the operator's own web sign-in, the
    current revision's platform text and vision models set, and no result shown."""
    config = _parsed(page.get("read"))
    items = {(row["name"]): row for row in (config or {}).get("items", [])}
    return {
        "contract_tests_pass": meta["contract_tests_pass"] is True,
        "started_on_tested_release": _deployed(meta["identity"]),
        # 运营人员本人已用网页登录: /me names a person of an enterprise (the own enterprise is the one the page's sign-in
        # belongs to, as in tenant_model.py and entries.py), and the back office answers them (it refuses anyone else).
        "operator_of_own_enterprise": _person(page) is not None and config is not None,
        "text_and_vision_set": None if config is None else bool(config.get("revision")) and all((items.get(name) or {}).get("set") is True for name in REQUIRED),
        "no_result_shown": page.get("result_shown") is False,
    }


def _unchanged(before: list[dict], after: list[dict], operator: str | None) -> bool | None:
    """The same entries (by id) before and after: True. Otherwise false when a new one is by the operator, else null."""
    ids = [str(entry.get("id")) for entry in before]
    if ids == [str(entry.get("id")) for entry in after]:
        return True
    new = [entry for entry in after if str(entry.get("id")) not in ids]
    return False if operator and any(entry.get("author") == operator for entry in new) else None


def _verdict_of(items: dict) -> str:
    if all(value is True for value in items.values()):
        return "PROVEN"
    return "INCONSISTENT" if any(value is False for value in items.values()) else "UNREAD"


def snippet(run: Path, step: str) -> None:
    if not _read(run, "run"):
        sys.exit("no run: `init` first")
    if step == "given":
        print(given_snippet(PLATFORM, READS))
        return
    if step == "result":
        print(result_snippet(PLATFORM, READS))
        return
    # The click: given once, and only after a held Given (出错收尾: never a second click).
    given = _read(run, "verdict-given")
    if not given or given["verdict"] != "PROVEN":
        sys.exit("take given first, with a held Given: otherwise the check is not clicked")
    if (run / "click.json").exists():
        sys.exit("the click was given once already: a check is never clicked twice")
    _write(run / "click.json", {"given_at": time.time()})
    print(click_snippet(PLATFORM, READS, need_given=True))


def _on_page(data: dict) -> bool:
    return data.get("path") == "/ops/config" and data.get("search") in ("", "?tab=models")


def take(run: Path, name: str, answer: Path) -> None:
    """Keep one snippet's answer once; the browser tool's answer file goes whether it is kept or not."""
    try:
        raw = answer.read_text()
    finally:
        answer.unlink(missing_ok=True)
    if name not in NAMES:
        sys.exit(f"unknown name: one of {', '.join(NAMES)}")
    meta = _read(run, "run")
    if not meta:
        sys.exit("no run: `init` first")
    if (run / f"{name}.json").exists():
        sys.exit(f"{name} is taken once")
    if name == "result" and not (run / "click.json").exists():
        sys.exit("the click comes first")
    try:
        content = json.loads(raw)
        text = content[0]["text"] if isinstance(content, list) else raw
        value, _ = json.JSONDecoder().raw_decode(text.strip())
        data = json.loads(value) if isinstance(value, str) else value
    except (ValueError, KeyError, IndexError, TypeError):
        sys.exit("the answer is not the snippet's JSON")
    kind = "model-check-given" if name == "given" else "model-check"
    if not isinstance(data, dict) or data.get("kind") != kind:
        sys.exit(f"the answer is not of the {name} snippet: run it again")
    if not _on_page(data) and not (name == "result" and data.get("state") == "not_clicked"):
        sys.exit("the snapshot is not of 配置页「模型」: open it and run the snippet again")
    if data.get("ready") is not True:
        sys.exit("not ready (the page was still reading, or the check is still running): run the snippet again (a read only)")
    _write(run / f"{name}.json", data)
    if name == "given":
        items = _given(meta, data)
        verdict = _verdict_of(items)
        _write(run / "verdict-given.json", {"items": items, "verdict": verdict})
        print(json.dumps({**items, "next": "click" if verdict == "PROVEN" else "do not click: O13 没证明（前提不成立或没读到）"}, ensure_ascii=False))
        return
    found = evidence_of(data, PLATFORM["check"])
    print(json.dumps({"kept": name, "state": found["state"], "uses_shown": found["uses_shown"], "passed": found["passed"], "seconds": found["seconds"]}))


def verdict(run: Path) -> None:
    meta = _read(run, "run")
    if not meta:
        sys.exit("no run: `init` first")
    if (run / "verdict.json").exists():
        sys.exit("the verdict is given once")
    given_page, capture, held = _read(run, "given"), _read(run, "result"), _read(run, "verdict-given")
    if not given_page or not held:
        sys.exit("take given first")
    if held["verdict"] == "PROVEN" and (run / "click.json").exists() and not capture:
        sys.exit("take result first")
    check = PLATFORM["check"]
    items: dict = dict(held["items"])
    if capture:
        items |= judge(capture, check, "revision")
        answer = answer_of(capture, check)
        before = [_parsed(read) for read in capture.get("before") or []]
        after = [_parsed(read) for read in [capture.get("read"), *(capture.get("reads") or [])]]
        read = capture.get("state") != "not_clicked" and len(before) == 2 and len(after) == 2 and None not in before and None not in after
        revisions = [str((body.get("revision") or {}).get("id")) for body in (before[0], after[0])] if read else []
        name = (_parsed(given_page.get("me")) or {}).get("display_name")
        # 答复里的修订号等于检查时的当前修订: the revision before and after the check, when they agree.
        items["answer_revision_is_current"] = None if not read or answer is None or len(set(revisions)) != 1 else str(answer.get("revision")) == revisions[0]
        # 检查前后当前修订号不变、修改记录的条数不变: a new revision or entry by someone else is their doing (没证明); by the
        # operator (by the name the change log shows), the run's.
        items["revision_unchanged"] = _unchanged([before[0].get("revision") or {}], [after[0].get("revision") or {}], name) if read else None
        items["changes_unchanged"] = _unchanged(before[1].get("entries") or [], after[1].get("entries") or [], name) if read else None
        items["browser_only_read"] = only_reads(capture, check)
        # The same person signed in from the Given to the result.
        items["same_operator"] = None if None in (_person(capture), _person(given_page)) else _person(capture) == _person(given_page)
    else:
        # The Given did not hold, so nothing was clicked: the Then is unread.
        items["then_read"] = None
    # 版本: the tested commit still deployed at the end (changed: 没证明), and this runner as `init` found it.
    items["tested_deployed_at_end"] = True if _deployed(o3._identity(meta["commit"])) else None
    items["same_script"] = True if o3._git("rev-parse", "HEAD:tests/live/ops").strip() == meta["script"] and not _scripts_changed() else None
    outcome = _verdict_of(items)
    evidence = {
        "tested": meta["commit"],
        **evidence_of(capture, check),
        "unread": sorted(name for name, value in items.items() if value is None),
        "inconsistent": sorted(name for name, value in items.items() if value is False),
        "items": items,
    }
    _write(run / "verdict.json", {**evidence, "outcome": outcome, "at": time.time()})
    # 判完即删: the page answers go once judged.
    for name in NAMES:
        (run / f"{name}.json").unlink(missing_ok=True)
    print(json.dumps(evidence, sort_keys=True, ensure_ascii=False))
    if held["verdict"] != "PROVEN":
        print("O13: 没证明：前提不成立或没读到，没有点检查")
    else:
        print({"PROVEN": "O13: 证明了", "INCONSISTENT": "O13: 没证明：不一致", "UNREAD": "O13: 没证明：没读到或没做"}[outcome])


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "snippet", "take", "verdict", "clean"):
        command = sub.add_parser(name)
        command.add_argument("--run", type=Path, required=True)
        if name == "init":
            command.add_argument("--commit", required=True)
        if name == "snippet":
            command.add_argument("--step", required=True, choices=("given", "click", "result"))
        if name == "take":
            command.add_argument("--name", required=True, choices=NAMES)
            command.add_argument("answer", type=Path)
    args = parser.parse_args()
    run = args.run.resolve()
    if args.command == "init":
        if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
            sys.exit("give the full 40-character commit")
        init(run, args.commit)
    elif args.command == "snippet":
        snippet(run, args.step)
    elif args.command == "take":
        take(run, args.name, args.answer)
    elif args.command == "verdict":
        verdict(run)
    else:
        shutil.rmtree(run)
        print("cleaned")


if __name__ == "__main__":
    main()
