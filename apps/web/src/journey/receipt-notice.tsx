// A signing action leaves the person a receipt (#361): a quiet notice names it and links to it, until they close it or
// open it. A proposal completed from a client shows its receipt in the proposal instead (`IntentBanner`).
import {useEffect, useState} from 'react'
import {receiptIssued, request} from '../api'
import {openInPlace, receiptsAddress} from '../audit/routes'
import type {Receipt} from '../audit/receipts-contract'
import {iconReceipt, iconXmark} from '../components/icons'
import {Button} from '../components/ui/button'
import {Icon} from '../components/ui/icon'

export function ReceiptNotice() {
  const [shown, setShown] = useState<{id: string; number: string | null} | null>(null)
  useEffect(() => {
    const issued = (event: Event) => {
      const id = (event as CustomEvent<string>).detail
      setShown({id, number: null})
      // The number is read from the receipt itself; until then (or if it cannot be read) the link still opens it.
      void request<Receipt>(`/receipts/${encodeURIComponent(id)}`).then(found => {
        setShown(current => current?.id === id ? {id, number: found.number} : current)
      }, () => undefined)
    }
    window.addEventListener(receiptIssued, issued)
    return () => window.removeEventListener(receiptIssued, issued)
  }, [])
  if (!shown) return null
  return <div role="status" className="flex items-center justify-end gap-2 border-t bg-card px-4 pt-1 pb-safe-1 text-sm">
    <Icon icon={iconReceipt} aria-hidden="true" className="size-4 shrink-0 text-muted-foreground"/>
    <span className="min-w-0 wrap-anywhere">已生成回执{shown.number && <span className="ml-1 inline-block tabular-nums">{shown.number}</span>}</span>
    <a href={receiptsAddress(shown.id)} className="flex shrink-0 items-center text-primary underline-offset-4 hover:underline pointer-coarse:min-h-11" onClick={event => {openInPlace(event); setShown(null)}}>查看回执</a>
    <Button variant="quiet" size="icon" aria-label="关闭回执提示" onClick={() => setShown(null)}><Icon icon={iconXmark}/></Button>
  </div>
}
