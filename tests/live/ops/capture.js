// The page side of the /ops live acceptance (apps/web/README.md「运营后台验收」O1, O1b), loaded into the operator's
// signed-in /ops tab by the snippet `run.py snippet` prints. It reads only what the page shows and keeps names, keys
// and file names inside the page: results hold HMACs, numbers, booleans and local times (Date.now()).
// Stages, in order: 'overview' right after the reload, 'own', 'foreign'. `await __opsLive.run(stage, plan)` works for
// one tool call at most and returns 'paused' between two enterprises; call it again until 'done' or 'failed'. Every
// call ends with /ops in the address bar, so no enterprise key or initiator name is echoed by the browser tool.
(() => {
  if (window.__opsLive) return 'loaded'
  const LABELS = {charged: '已扣费', pending: '待扣费', processing: '扣费处理中', unknown: '待确认', trial: '免费额度已扣'}
  const FILTERS = ['view', 'q', 'sort', 'order', 'page', 'initiator', 'settlement', 'channel']
  // An opening is waited for 31 s at most (the Story allows 30). A call works 38 s at most and starts an opening only
  // when the opening and what follows it still fit; a guard ends the call at 41 s, before the tool gives up at 45 s.
  const LIMIT = 30000, PATIENCE = 31000, CALL = 38000, GUARD = 41000
  const ORIGIN = Math.round(performance.timeOrigin)
  const live = {methods: {}, results: {}, status: {}, progress: {}, plain: new Map(), own: null, ownMac: null, hidden: document.hidden ? 1 : 0, opened: [], busy: false}
  window.__opsLive = live
  let aborted = false
  // A tab in the background is throttled; every time this one goes there is counted and marks the openings it touched.
  document.addEventListener('visibilitychange', () => {if (document.hidden) live.hidden += 1})

  // Every request the page sends from now on, counted by method only.
  const count = method => {live.methods[method] = (live.methods[method] || 0) + 1}
  const fetchOriginal = window.fetch
  window.fetch = function (input, init) {
    count(String(init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase())
    return fetchOriginal.apply(this, arguments)
  }
  const openOriginal = XMLHttpRequest.prototype.open
  XMLHttpRequest.prototype.open = function (method) {count(String(method).toUpperCase()); return openOriginal.apply(this, arguments)}
  if (navigator.sendBeacon) {const beacon = navigator.sendBeacon.bind(navigator); navigator.sendBeacon = (...args) => {count('BEACON'); return beacon(...args)}}
  performance.setResourceTimingBufferSize(10000)

  const bytes = new Uint8Array(String(window.__opsLiveKey).match(/../g).map(pair => parseInt(pair, 16)))
  delete window.__opsLiveKey
  const keyPromise = crypto.subtle.importKey('raw', bytes, {name: 'HMAC', hash: 'SHA-256'}, false, ['sign'])
  async function mac(text) {
    const signature = await crypto.subtle.sign('HMAC', await keyPromise, new TextEncoder().encode(text))
    return [...new Uint8Array(signature)].slice(0, 8).map(value => value.toString(16).padStart(2, '0')).join('')
  }
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
  async function until(test, ms = PATIENCE) {
    const end = Date.now() + ms
    for (;;) {const value = test(); if (value) return value; if (aborted || Date.now() > end) return null; await sleep(40)}
  }
  const num = text => Number(String(text).replace(/,/g, ''))
  const text = node => (node?.textContent || '').trim()
  const alertTitled = (root, title) => [...root.querySelectorAll('[role=alert]')].some(node => text(node).startsWith(title))
  function amount(cell) {
    const value = text(cell)
    if (value === '0') return {points: 0, count: 0}
    const points = /([\d,]+) 点/.exec(value), many = /([\d,]+) [份条]/.exec(value)
    return {points: points ? num(points[1]) : null, count: many ? num(many[1]) : null}
  }
  function go(url) {history.pushState(null, '', url); window.dispatchEvent(new PopStateEvent('popstate'))}
  const fail = code => {throw Object.assign(new Error(code), {code})}

  async function nextPage(nav) {
    const next = nav?.querySelector('button[aria-label="下一页"]')
    if (!next || next.disabled) return false
    const current = nav.querySelector('[aria-current=page]')?.textContent
    next.click()
    if (!await until(() => nav.isConnected && nav.querySelector('[aria-current=page]')?.textContent !== current, 5000)) fail('pager_stuck')
    await sleep(60)
    return true
  }

  // Who signed in: the page's own identity read, so the operator's enterprise does not come from /ops.
  live.ready = (async () => {
    const runtime = await (await window.fetch('/ops/runtime-config.json')).json()
    const response = await window.fetch(String(runtime.api_url).replace(/\/$/, '') + '/me', {credentials: 'include'})
    const me = await response.json()
    live.own = me?.identity?.tenant_key || null
    live.ownMac = live.own ? await mac(live.own) : null
    return live.ownMac
  })()

  async function overview() {
    const checks = {width: innerWidth >= 1280, unfiltered: FILTERS.every(name => !new URLSearchParams(location.search).has(name)), path: location.pathname === '/ops'}
    const section = () => document.querySelector('section[aria-labelledby=ops-usage-title]')
    const done = () => {
      const root = section()
      return root && root.querySelector('table[aria-label="各企业用量"] tbody tr') && !root.querySelector('[role=status][aria-label="正在读取各企业用量…"]') ? root : null
    }
    const already = Boolean(done())
    const root = await until(done)
    const terminalAt = Date.now()
    if (!root) return {checks, terminal: false}
    const result = {checks, terminal: !alertTitled(root, '用量读取未完成'), opened: ORIGIN, terminalAt, observedLate: already && terminalAt - performance.timeOrigin > LIMIT, hidden: live.hidden > 0}
    result.legacyUnreadable = alertTitled(root, '旧版记录暂时读不到')
    result.columnLegacy = [...root.querySelectorAll('table[aria-label="各企业用量"] thead th')].some(th => text(th) === '旧版付费')
    const tab = [...root.querySelectorAll('[aria-label="企业范围"] [role=tab]')].find(node => text(node).startsWith('全部企业'))
    result.labelTotal = tab ? num(text(tab).replace('全部企业', '')) : null
    const rows = [], keys = [], visible = []
    for (;;) {
      for (const row of root.querySelectorAll('table[aria-label="各企业用量"] tbody tr')) {
        const link = row.querySelector('td[data-lead] a[href^="/ops/"]')
        const key = decodeURIComponent(link.getAttribute('href').slice(5)), name = text(link)
        const cell = label => row.querySelector(`td[data-label="${label}"]`)
        const unknownCell = cell(LABELS.unknown), freeText = text(cell('免费额度 已用 / 总额')), channelText = text(cell('入口')), legacyText = text(cell('旧版付费'))
        const free = /([\d,]+) \/ ([\d,]+)/.exec(freeText), meego = /飞书项目 ([\d,]+) 点/.exec(channelText), other = /飞书应用 ([\d,]+) 点/.exec(channelText)
        const unattributed = /另 ([\d,]+) 点未对应到文件/.exec(text(unknownCell))
        const states = {}
        for (const state of ['charged', 'pending', 'processing', 'unknown']) {
          const target = cell(LABELS[state]).cloneNode(true)
          target.querySelectorAll('span.text-warning:not(:first-child)').forEach(node => {if (/未对应到文件/.test(text(node))) node.remove()})
          states[state] = amount(target)
        }
        const enterprise = await mac(key)
        live.plain.set(enterprise, key)
        keys.push(key); visible.push(row.innerText)
        rows.push({
          enterprise, name: await mac(name), unnamed: name === '未取得名称', current: !/没用过新版/.test(text(row.querySelector('td[data-lead]'))), states,
          unattributed: unattributed ? num(unattributed[1]) : 0,
          free: free ? {used: num(free[1]), total: num(free[2])} : freeText,
          channels: meego || other ? {meego: meego ? num(meego[1]) : 0, other: other ? num(other[1]) : 0} : channelText,
          legacy: legacyText === '暂时读不到' ? 'unreadable' : amount(cell('旧版付费')),
        })
      }
      if (!await nextPage(root.querySelector('nav[aria-label="分页"]'))) break
    }
    // The name position never shows a Feishu key: no row's visible text holds any listed enterprise's key.
    result.keyShown = visible.filter(value => keys.some(key => value.includes(key))).length
    result.rows = rows
    return result
  }

  async function detail(enterprise, {legacy = false, initiator = null} = {}) {
    const key = live.plain.get(enterprise) || (enterprise === live.ownMac ? live.own : null)
    if (!key) return {enterprise, terminal: false, missing: 'not_listed'}
    const path = '/ops/usage/' + encodeURIComponent(key)
    const skeleton = () => document.querySelector('[role=status][aria-label="正在读取企业用量…"]')
    let sawSkeleton = false
    const watch = new MutationObserver(() => {if (skeleton()) sawSkeleton = true})
    watch.observe(document.body, {childList: true, subtree: true})
    const since = performance.now(), requested = Date.now(), hiddenBefore = live.hidden, hiddenAtStart = document.hidden
    live.opened.push(path)
    go('/ops/' + encodeURIComponent(key))
    const answered = () => performance.getEntriesByType('resource').some(entry => entry.startTime >= since && entry.responseEnd > 0 && new URL(entry.name).pathname.endsWith(path))
    const root = await until(() => {
      const section = document.querySelector('section[aria-labelledby=ops-tenant-title]')
      return sawSkeleton && answered() && !skeleton() && section ? section : null
    })
    watch.disconnect()
    const terminalAt = Date.now()
    const result = {enterprise, requested, terminalAt, hidden: hiddenAtStart || document.hidden || live.hidden > hiddenBefore}
    if (!root) return {...result, terminal: false}
    const title = text(root.querySelector('#ops-tenant-title'))
    // No record in the new version (the API answers 404): the page says so, with or without the legacy records readable.
    const paragraphs = [...root.querySelectorAll('p')].map(text)
    const absent = paragraphs.includes('这家企业在新版和旧版都还没有用量记录。')
    const newMissing = paragraphs.some(line => line.startsWith('新版没有这家企业的用量记录，旧版记录暂时读不到'))
    if (absent || newMissing) {
      result.terminal = !alertTitled(root, '用量读取未完成')
      result.absent = absent
      result.newMissing = newMissing
      result.name = await mac(title)
      result.unnamed = title === '未取得名称'
      result.keyShown = title.includes(key)
      return result
    }
    const legacySection = root.querySelector('section[aria-labelledby=ops-legacy]')
    const legacyUnreadable = legacySection ? alertTitled(legacySection, '旧版记录暂时读不到') : null
    result.terminal = !alertTitled(root, '用量读取未完成') && !['没有这家企业的用量记录', '暂时无法确认这家企业的用量', '企业用量'].includes(title) && Boolean(legacySection) && (legacyUnreadable || Boolean(legacySection.querySelector('dl')))
    if (!result.terminal) return result
    result.name = await mac(title)
    result.unnamed = title === '未取得名称'
    result.keyShown = title.includes(key)
    const asOf = /入口：飞书项目 ([\d,]+) 点，飞书应用 ([\d,]+) 点/.exec(text([...root.querySelectorAll('p')].find(node => text(node).startsWith('全部历史'))))
    result.channels = asOf ? {meego: num(asOf[1]), other: num(asOf[2])} : null
    result.current = Boolean(root.querySelector(`[role=group][aria-label="${LABELS.charged}"]`))
    result.states = {}
    for (const [state, label] of Object.entries(LABELS)) {
      const group = root.querySelector(`[role=group][aria-label="${label}"]`)
      result.states[state] = group ? amount(group.querySelector('p + p')) : null
    }
    const freeGroup = root.querySelector('[role=group][aria-label="免费额度 已用 / 总额"]') || root.querySelector('[role=group][aria-label="免费额度"]')
    const freeMatch = freeGroup && /([\d,]+) \/ ([\d,]+)/.exec(text(freeGroup.querySelector('p + p')))
    result.free = freeMatch ? {used: num(freeMatch[1]), total: num(freeMatch[2])} : freeGroup ? text(freeGroup.querySelector('p + p')) : null
    const trialNote = freeGroup && /含旧版试用 ([\d,]+) 点/.exec(text(freeGroup))
    result.freeNote = freeGroup ? {used_up: /已用完/.test(text(freeGroup)), trial: trialNote ? num(trialNote[1]) : 0} : null
    const unattributed = [...root.querySelectorAll('[role=alert]')].map(node => /另有 ([\d,]+) 点历史费用待确认/.exec(text(node))).find(Boolean)
    result.unattributed = unattributed ? num(unattributed[1]) : 0
    result.people = []
    for (const row of root.querySelectorAll('table[aria-label="按发起人的用量"] tbody tr')) {
      const label = row.querySelector('td[data-lead] button span')
      const name = label?.firstChild?.nodeType === Node.TEXT_NODE ? label.firstChild.textContent : text(label)
      const states = {}
      for (const [state, stateLabel] of Object.entries(LABELS)) states[state] = amount(row.querySelector(`td[data-label="${stateLabel}"]`)).points
      result.people.push({name: await mac(name), unnamed: name === '发起人信息不可用', count: num(text(row.querySelector('td[data-label="份数"]'))), points: amount(row.querySelector('td[data-label="合计"]')).points, states})
    }
    result.legacyUnreadable = legacyUnreadable
    if (!legacyUnreadable) {
      const entries = [...legacySection.querySelectorAll('dl > div')]
      const paid = entries.find(node => text(node.querySelector('dt')) === '旧版付费'), trial = entries.find(node => text(node.querySelector('dt')) === '旧版试用')
      result.legacy = {heading: text(legacySection.querySelector('h2')) === '旧版 PPAP', paid: amount(paid?.querySelector('dd')), trial: amount(trial?.querySelector('dd')).points, counted: /已计入上方免费额度已用/.test(text(trial)), capped: /已用不超过总额/.test(text(trial))}
    }
    if (legacy) result.legacyRows = await legacyRows(legacySection)
    if (initiator) result.files = await files(root, initiator)
    return result
  }

  async function legacyRows(section) {
    const trigger = section && [...section.querySelectorAll('button')].find(node => text(node).startsWith('展开旧版付费记录'))
    if (!trigger) return {expanded: false}
    trigger.click()
    if (!await until(() => trigger.getAttribute('data-state') === 'open' && section.querySelector('table[aria-label="旧版付费记录"]'), 5000)) return {expanded: false}
    const table = section.querySelector('table[aria-label="旧版付费记录"]')
    const heads = [...table.querySelectorAll('thead th')].map(text)
    const rows = []
    for (;;) {
      for (const row of table.querySelectorAll('tbody tr')) {
        const [time, points] = [...row.querySelectorAll('td')].map(text)
        rows.push([/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(time) ? time : null, points === '—' ? null : num(points)])
      }
      if (!await nextPage(section.querySelector('nav[aria-label="分页"]'))) break
    }
    return {expanded: true, heads, rows}
  }

  async function files(root, initiator) {
    const buttons = []
    for (const button of root.querySelectorAll('table[aria-label="按发起人的用量"] td[data-lead] button')) {
      const label = button.querySelector('span'), name = label?.firstChild?.nodeType === Node.TEXT_NODE ? label.firstChild.textContent : text(label)
      if (await mac(name) === initiator) buttons.push(button)
    }
    const result = {rowsForName: buttons.length}
    if (buttons.length !== 1) return result
    buttons[0].click()
    const section = root.querySelector('section[aria-labelledby=ops-files]')
    const chosen = await until(() => {
      const pressed = [...root.querySelectorAll('table[aria-label="按发起人的用量"] button[aria-pressed]')]
      const table = section.querySelector('table[aria-label="逐份文件用量"]')
      return buttons[0].getAttribute('aria-pressed') === 'true' && pressed.filter(node => node.getAttribute('aria-pressed') === 'true').length === 1
        && section.querySelector('button[aria-label^="发起人："]') && table && ![...table.querySelectorAll('thead th')].some(th => text(th) === '发起人') ? table : null
    }, 5000)
    result.chosen = Boolean(chosen)
    if (!chosen) return result
    const listed = {count: 0, points: 0, states: Object.fromEntries(Object.keys(LABELS).map(state => [state, 0])), channels: {meego: 0, other: 0}, complete: 0}
    const byLabel = Object.fromEntries(Object.entries(LABELS).map(([state, label]) => [label, state]))
    for (;;) {
      for (const row of section.querySelectorAll('table[aria-label="逐份文件用量"] tbody tr')) {
        const time = text(row.querySelector('td[data-label="时间"] time'))
        const lead = row.querySelector('td[data-lead]').cloneNode(true); lead.querySelectorAll('p').forEach(node => node.remove())
        const channel = text(row.querySelector('td[data-label="入口"]')), state = byLabel[text(row.querySelector('td[data-label="扣费状态"] > :first-child'))]
        const points = num(text(row.querySelector('td[data-label="扣费点数"] p')))
        listed.count += 1
        listed.points += points
        if (state) listed.states[state] += 1
        if (channel === '飞书项目') listed.channels.meego += 1
        else if (channel === '飞书应用') listed.channels.other += 1
        if (time && text(lead) && (channel === '飞书项目' || channel === '飞书应用') && state && Number.isFinite(points)) listed.complete += 1
      }
      if (!await nextPage(section.querySelector('nav[aria-label="分页"]'))) break
    }
    return {...result, ...listed}
  }

  // What each stage opens: the overview and every other enterprise; the operator's own; the chosen other enterprise.
  async function begin(name, plan) {
    if (name === 'overview') {
      const view = await overview()
      const skip = new Set([live.ownMac, plan.foreign].filter(Boolean))
      const queue = view.terminal ? view.rows.filter(row => !skip.has(row.enterprise)).map(row => ({enterprise: row.enterprise, options: {legacy: row.enterprise === plan.legacy}})) : []
      return {view, queue, details: []}
    }
    if (name === 'own') return {queue: [{enterprise: live.ownMac, options: {legacy: live.ownMac === plan.legacy}}], details: []}
    if (name === 'foreign') return {queue: plan.foreign ? [{enterprise: plan.foreign, options: {legacy: plan.foreign === plan.legacy, initiator: plan.initiator}}] : [], details: []}
    fail('unknown_stage')
  }
  // Room an opening needs inside one call: the opening itself, and expanding legacy records or an initiator's files.
  const room = options => PATIENCE + (options.legacy ? 5000 : 0) + (options.initiator ? 7000 : 0)
  function finish(name, progress) {
    if (name === 'overview') return {...progress.view, details: progress.details, origin: ORIGIN}
    return {detail: progress.details[0] || null, origin: ORIGIN}
  }

  live.run = async (name, plan) => {
    if (live.status[name] === 'done' || live.status[name] === 'failed') return live.status[name]
    if (live.busy) return 'busy'
    live.busy = true
    aborted = false
    const started = Date.now()
    const guard = setTimeout(() => {aborted = true; history.replaceState(null, '', '/ops')}, GUARD)
    try {
      await live.ready
      if (!live.progress[name]) {
        live.status[name] = 'running'
        live.progress[name] = await begin(name, plan)
      }
      const progress = live.progress[name]
      // An opening starts only when it still fits in this call, except the first one of a call that has just begun
      // (otherwise it would never start). The guard stops anything that overruns; the stage then fails.
      for (let first = true; progress.queue.length && !aborted; first = false) {
        const elapsed = Date.now() - started
        if (!(first && elapsed < 2000) && elapsed + room(progress.queue[0].options) > CALL) break
        const item = progress.queue.shift()
        progress.details.push(await detail(item.enterprise, item.options))
      }
      if (aborted) fail('call_budget')
      if (progress.queue.length) live.status[name] = 'paused'
      else {
        live.results[name] = finish(name, progress)
        live.status[name] = 'done'
      }
    } catch (error) {
      live.results[name] = {error: error?.code || error?.name || 'error', origin: ORIGIN}
      live.status[name] = 'failed'
    } finally {
      clearTimeout(guard)
      history.replaceState(null, '', '/ops')
      live.busy = false
    }
    return live.status[name]
  }
  /** A stage's result for the runner: the exact text and its SHA-256, padded so the browser tool keeps the answer in a
   * file instead of the conversation (`run.py take` reads that file). */
  live.dump = async name => {
    const text = JSON.stringify(name === 'page-state' ? live.state() : live.results[name] ?? null)
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
    return JSON.stringify({pad: '.'.repeat(120000), sha256: [...new Uint8Array(digest)].map(value => value.toString(16).padStart(2, '0')).join(''), text})
  }
  live.state = () => {
    const entries = performance.getEntriesByType('resource')
    const reads = path => entries.filter(entry => new URL(entry.name).pathname.endsWith(path)).length
    return {
      status: live.status, methods: live.methods, ownMac: live.ownMac, origin: ORIGIN, hidden: live.hidden,
      overviewReads: reads('/ops/usage'),
      detailReads: {opened: live.opened.length, once: live.opened.filter(path => reads(path) === 1).length},
    }
  }
  return 'loaded'
})()
