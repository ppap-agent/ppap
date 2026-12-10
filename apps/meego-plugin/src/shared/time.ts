// Times as people in China read them. PPAP sends UTC; the calendar day is Beijing's.

/** 2026-12-10: the day in Beijing time. */
export function beijingDay(iso: string): string {
  const parts = new Intl.DateTimeFormat('en', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(new Date(iso));
  const part = (type: string) => parts.find(row => row.type === type)?.value ?? '';
  return `${part('year')}-${part('month')}-${part('day')}`;
}
