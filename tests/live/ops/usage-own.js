// The operator's own /usage page for the /ops live acceptance (O1: free points as the enterprise's own page states
// them). Loaded into a second tab by the snippet `run.py snippet --step usage` prints, once that tab has opened /usage.
// It keeps the page's free points (used / total), whether the page is the current edition, the methods of the requests
// it sees from then on, and local times; `__opsLiveUsageDump()` gives the result to the runner.
(() => {
  if (window.__opsLiveUsage) return 'loaded'
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
  const text = node => (node?.textContent || '').trim()
  const busyLabels = ['正在读取企业用量…', '以下是上次已读汇总，尚未确认当前状态。']
  const live = {status: 'running', methods: {}, hidden: document.hidden ? 1 : 0}
  window.__opsLiveUsage = live
  document.addEventListener('visibilitychange', () => {if (document.hidden) live.hidden += 1})
  const count = method => {live.methods[method] = (live.methods[method] || 0) + 1}
  const fetchOriginal = window.fetch
  window.fetch = function (input, init) {
    count(String(init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase())
    return fetchOriginal.apply(this, arguments)
  }
  const openOriginal = XMLHttpRequest.prototype.open
  XMLHttpRequest.prototype.open = function (method) {count(String(method).toUpperCase()); return openOriginal.apply(this, arguments)}
  if (navigator.sendBeacon) {const beacon = navigator.sendBeacon.bind(navigator); navigator.sendBeacon = (...args) => {count('BEACON'); return beacon(...args)}}

  live.done = (async () => {
    live.edition = /(?:^|; )ppap_edition=current(?:;|$)/.test(document.cookie)
    const end = Date.now() + 31000
    for (;;) {
      const summary = document.querySelector('section[aria-label="自然月用量汇总"]')
      const busy = [...document.querySelectorAll('[role=status]')].some(node => busyLabels.some(label => text(node).startsWith(label) || node.getAttribute('aria-label') === label))
      const failed = [...document.querySelectorAll('[role=alert]')].some(node => text(node).startsWith('用量读取未完成'))
      if ((summary && !busy) || failed || Date.now() > end) {
        live.terminalAt = Date.now()
        live.opened = Math.round(performance.timeOrigin)
        live.current = Boolean(summary)
        live.terminal = Boolean(summary) && !busy && !failed
        // 「U / T」, either side a dash when the page does not know it.
        const value = text(summary?.querySelector('[role=group][aria-label="免费额度"] p + p'))
        const match = /^([\d,]+|—) \/ ([\d,]+|—)/.exec(value)
        const read = side => (side === '—' ? null : Number(side.replace(/,/g, '')))
        live.free = match ? {used: read(match[1]), total: read(match[2])} : null
        live.status = 'done'
        return live.status
      }
      await sleep(40)
    }
  })()

  window.__opsLiveUsageDump = async () => {
    await live.done
    const {status, edition, current, terminal, opened, terminalAt, free, methods, hidden} = live
    const result = JSON.stringify({status, edition, current, terminal, opened, terminalAt, free, methods, hidden})
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(result))
    return JSON.stringify({pad: '.'.repeat(120000), sha256: [...new Uint8Array(digest)].map(value => value.toString(16).padStart(2, '0')).join(''), text: result})
  }
  return 'started'
})()
