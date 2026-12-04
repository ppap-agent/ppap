/** One batch of the run: how many clauses it is to audit and how many have a verdict. */
export type Batch = {
  batch: string
  total: number
  done: number
  unaudited: number
  closed: boolean
}

/** What `eval.py status` prints. `absent` carries nothing but the name. */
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
}

/** What the pane draws: the last status read, the command under way, the last failure. */
export type View = {
  status: Status | null
  busy: string
  error: string
}

declare module 'claude-code' {
  interface PluginState {
    'pure-audit': { view: Shaped<View> }
  }
}
