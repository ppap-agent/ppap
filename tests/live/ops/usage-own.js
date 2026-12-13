// The operator's own /usage page for the /ops live acceptance (O1: free points as the enterprise's own page states
// them). Run in a second tab right after it opens; it returns two numbers, whether the page is the current edition,
// and local times. Read the result from window.__opsLiveUsage.
(() => {
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
  const text = node => (node?.textContent || '').trim()
  const statuses = ['正在读取企业用量…', '以下是上次已读汇总，尚未确认当前状态。']
  window.__opsLiveUsage = {status: 'running'}
  ;(async () => {
    const edition = /(?:^|; )ppap_edition=current(?:;|$)/.test(document.cookie)
    const end = Date.now() + 90000
    let summary = null
    for (;;) {
      summary = document.querySelector('section[aria-label="自然月用量汇总"]')
      const busy = [...document.querySelectorAll('[role=status]')].some(node => statuses.some(value => text(node).startsWith(value) || node.getAttribute('aria-label') === value))
      const failed = [...document.querySelectorAll('[role=alert]')].some(node => text(node).startsWith('用量读取未完成'))
      if ((summary && !busy) || failed || Date.now() > end) {
        const terminalAt = Date.now()
        const group = summary?.querySelector('[role=group][aria-label="免费额度"]')
        const value = /([\d,]+) \/ ([\d,]+)/.exec(text(group?.querySelector('p + p')))
        window.__opsLiveUsage = {
          status: 'done', edition, current: Boolean(summary), terminal: Boolean(summary) && !busy && !failed,
          opened: Math.round(performance.timeOrigin), terminalAt,
          free: value ? {used: Number(value[1].replace(/,/g, '')), total: Number(value[2].replace(/,/g, ''))} : null,
          requests: performance.getEntriesByType('resource').filter(entry => entry.initiatorType === 'fetch' || entry.initiatorType === 'xmlhttprequest').length,
        }
        return
      }
      await sleep(40)
    }
  })()
  window.__opsLiveUsageDump = async () => {
    const text = JSON.stringify(window.__opsLiveUsage)
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
    return {sha256: [...new Uint8Array(digest)].map(value => value.toString(16).padStart(2, '0')).join(''), text}
  }
  return 'started'
})()
