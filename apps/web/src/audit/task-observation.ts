import {useEffect, useRef, useState} from 'react'
import type {components} from '../generated/openapi'
import {shareUnresolved} from './share-actions'
import {appendStep, NO_STEPS, type LiveSteps} from './live-steps'
import type {TaskEvents} from './task-events'

type Task = components['schemas']['AuditTask']

/** A finished task's package report being made: made after the task ended (an older round's, or regenerated), it never
 * changes the task's state, so the task is read until the report is done. */
const makingPackageReport = (task: Task) => task.state === 'completed' && ['pending', 'generating'].includes(task.package_report?.state ?? '')

/** Reads the page starts itself (timers, focus and reconnection to the network) for a finished task while its package report
 * is made. A report that stays queued stops them there; the server's notices are still read, and so is the page's own read. */
const PACKAGE_REPORT_READS = 40

/** Unknown external commands are reconciled through their original request, not a task refresh. */
export function canObserveTask(task: Task | null): boolean {
  return Boolean(task && (['matching', 'reviewing'].includes(task.state) || makingPackageReport(task)) && task.acceptance?.state !== 'pending' && !task.files.some(row => row.audit?.report.generation_request?.state === 'pending') && task.package_report?.generation_request?.state !== 'pending' && task.report_package?.receipt.state !== 'pending' && !shareUnresolved(task.report_share))
}

/** How many reads observing the task may start by itself: a running task is read until it ends, a finished one a bounded
 * number. */
export function observationReads(task: Task | null): number {
  return task && makingPackageReport(task) ? PACKAGE_REPORT_READS : Infinity
}

/** How the page learns about task changes: pushed notices, or reading on a timer. Idle: the page reads only when asked. */
export type ObservationMode = 'live' | 'polling' | 'idle'

// A connected stream can silently lose its final notice.
const LIVE_CHECK_MS = 30_000

/** One read at a time. Notices accelerate reconciliation but never establish progress. `reads` bounds only the reads the
 * page starts itself; a server notice (ready or change) is read whatever is left, and stays owed until a read answers it.
 * `automatic`: the page will read again without being asked. */
export function useTaskObservation(taskId: string | undefined, enabled: boolean, read: () => Promise<boolean | null>, events?: TaskEvents['task'], reads = Infinity): {mode: ObservationMode; automatic: boolean; steps: LiveSteps} {
  const latest = useRef({taskId, enabled, read})
  latest.current = {taskId, enabled, read}
  const [mode, setMode] = useState<ObservationMode>('idle')
  const [steps, setSteps] = useState<LiveSteps>(NO_STEPS)
  // Steps belong to the task on screen; another task starts from none.
  useEffect(() => setSteps(NO_STEPS), [taskId])
  useEffect(() => {
    if (!enabled || !taskId) {setMode('idle'); return}
    let alive = true, reading = false, again = false, owed = false, delay = 3000, retryAt = 0, polling = !events, left = reads
    let timer: ReturnType<typeof setTimeout> | undefined
    // Without notices, a page out of reads of its own has stopped.
    const show = () => {if (alive) setMode(!polling ? 'live' : left > 0 || owed ? 'polling' : 'idle')}
    show()
    function schedule(after = polling ? delay : LIVE_CHECK_MS) {
      clearTimeout(timer)
      if (alive && !document.hidden && (left > 0 || owed)) timer = setTimeout(() => void refresh(), after)
    }
    async function refresh(notice = false) {
      if (notice) owed = true
      if (!alive || latest.current.taskId !== taskId || !latest.current.enabled || document.hidden || !owed && left <= 0) return
      // Timers and focus never queue a read; only a change notice during a read reads once more.
      if (reading) {if (notice) again = true; return}
      if (performance.now() < retryAt) {schedule(retryAt - performance.now()); return}
      clearTimeout(timer); reading = true
      // A read answering a notice is not one of the page's own.
      const answering = owed
      owed = false
      if (!answering) left--
      const started = performance.now()
      let result: boolean | null = false
      try {result = await latest.current.read()}
      catch {result = false}
      finally {
        reading = false
        if (result !== true) owed ||= answering
        if (result === false) {delay = Math.min(delay * 2, 30000); retryAt = performance.now() + delay}
        else if (result === true) {delay = 3000; retryAt = 0}
        show()
        // A notice during the read means the read may already be stale.
        if (again) {again = false; void refresh(true)}
        else if (result === false || polling) schedule(delay)
        else schedule(Math.max(0, LIVE_CHECK_MS - (performance.now() - started)))
      }
    }
    const unsubscribe = events?.(taskId, {
      onReady: () => void refresh(true),
      onChange: () => void refresh(true),
      onUnavailable: () => {if (!alive || polling) return; polling = true; show(); schedule()},
      onActivity: step => {if (alive) setSteps(previous => appendStep(previous, step))},
    })
    schedule()
    function wake() {if (document.hidden) clearTimeout(timer); else void refresh()}
    window.addEventListener('focus', wake)
    window.addEventListener('online', wake)
    document.addEventListener('visibilitychange', wake)
    return () => {
      alive = false; clearTimeout(timer); unsubscribe?.()
      window.removeEventListener('focus', wake)
      window.removeEventListener('online', wake)
      document.removeEventListener('visibilitychange', wake)
    }
  }, [taskId, enabled, events, reads])
  return {mode, automatic: mode !== 'idle', steps}
}
