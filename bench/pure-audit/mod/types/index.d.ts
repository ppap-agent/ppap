/** One batch of the run: how many clauses it is to audit and how many have a verdict. */
export type Batch = {
  batch: string
  total: number
  done: number
  unaudited: number
  closed: boolean
}

/**
 * One clause of one file. `todo` not begun; `running` begun in the container now at work; `again` cut off in an
 * earlier sitting, audited again; `unaudited` ended without a verdict; `done` with its verdict. Epoch seconds.
 */
export type Cell = {
  id: string
  state: 'todo' | 'running' | 'again' | 'unaudited' | 'done'
  verdict?: string
  start?: number
  end?: number
  /** While running: when its log last grew. */
  touched?: number
}

export type FileDetail = { file: string; type: string; clauses: Cell[] }
export type BatchDetail = { batch: string; files: FileDetail[] }

/** What `eval.py status --detail` prints: where the run stands, and each file and clause. `absent` carries nothing but the name. */
export type Status = {
  name: string
  state: 'absent' | 'running' | 'winding_down' | 'ended' | 'paused' | 'finished'
  total?: number
  done?: number
  unaudited?: number
  seconds?: number
  concurrency?: number
  /** As the run was started; above `concurrency` when it took fewer because the model service strained. */
  concurrency_planned?: number
  concurrency_lowered?: number
  batches?: Batch[]
  /** Once finished: rows compared with the reference, and how many agree. */
  rows?: number
  agree?: number
  /** When the container now at work started (null when none is), and when this was read. */
  since?: number | null
  now?: number
  detail?: BatchDetail[]
}

/** One run as `eval.py runs` lists it: where it stands, what it audits, whether the clauses changed since it began. */
export type RunRow = {
  name: string
  state: Status['state']
  total?: number
  done?: number
  unaudited?: number
  seconds?: number
  concurrency?: number
  rows?: number
  agree?: number
  /** In a few words: scope, revision, options that differ from the default. */
  what: string
  revision: string | null
  /** Every clause of the revision's benchmark, not a chosen part. */
  full: boolean
  /** Begun by another wording of the mainline, or another revision, than a new run would use now. */
  outdated: boolean
  begun: number
  updated: number
}

/** What `eval.py runs` prints: every run, newest first, and what a new full run would audit now. */
export type Runs = {
  runs: RunRow[]
  new: { revision: string; clauses: string; total: number; seconds: number | null } | null
}

/**
 * What the pane draws: every run, the detail of those it shows, the command under way, the last command that
 * failed, the last refresh that failed, the batches opened or closed by hand, the run the person picked ('' follows
 * the newest in flight), whether past runs are listed, and whether a new run waits for its confirmation.
 */
export type View = {
  runs: Runs | null
  statuses: Record<string, Status>
  busy: string
  error: string
  trouble: string
  toggled: Record<string, boolean>
  focus: string
  history: boolean
  confirming: boolean
}

declare module 'claude-code' {
  interface PluginState {
    'pure-audit': { view: Shaped<View> }
  }
}
