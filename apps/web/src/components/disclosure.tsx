import {useId, type ReactNode} from 'react'
import {iconChevronRight} from './icons'
import {Icon} from './ui/icon'
import {Button} from './ui/button'
import {Collapsible, CollapsibleContent, CollapsibleTrigger} from './ui/collapsible'

/** Secondary content behind one labelled button; an optional count describes the button without changing its name. */
export function Disclosure({summary, count, children, className, defaultOpen, open, onOpenChange}: {summary: ReactNode; count?: number; children: ReactNode; className?: string; defaultOpen?: boolean; open?: boolean; onOpenChange?: (open: boolean) => void}) {
  const description = useId()
  return <div className={className}>
    <Collapsible defaultOpen={defaultOpen} open={open} onOpenChange={onOpenChange}>
      <CollapsibleTrigger asChild><Button aria-describedby={count === undefined ? undefined : description} variant="ghost" size="sm" className="group h-auto min-h-8 max-w-full justify-start whitespace-normal text-left"><Icon icon={iconChevronRight} aria-hidden="true" className="transition-transform group-data-[state=open]:rotate-90"/><span className="min-w-0">{summary}</span>{count !== undefined && <span id={description} aria-hidden="true" className="shrink-0 tabular-nums text-muted-foreground">{count} 项</span>}</Button></CollapsibleTrigger>
      {/* Like <details>, closed content stays in the page (hidden), so its state and text survive a collapse. */}
      <CollapsibleContent forceMount className="data-[state=closed]:hidden"><div className="space-y-3 pt-2">{children}</div></CollapsibleContent>
    </Collapsible>
  </div>
}
