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
  batches?: Batch[]
  /** Once finished: rows compared with the reference, and how many agree. */
  rows?: number
  agree?: number
  /** When the container now at work started (null when none is), and when this was read. */
  since?: number | null
  now?: number
  detail?: BatchDetail[]
}

/**
 * What the pane draws: the last status read, the command under way, the last command that failed, and the batches the
 * person opened or closed by hand (the rest follow whether they are under way).
 */
export type View = {
  status: Status | null
  busy: string
  error: string
  /** The last refresh that failed; cleared by the next that works. */
  trouble: string
  toggled: Record<string, boolean>
}

declare module 'claude-code' {
  interface PluginState {
    'pure-audit': { view: Shaped<View> }
  }
}
