// Times as people in China read them. PPAP sends UTC; the calendar day is Beijing's.

function parts(iso: string, withTime: boolean): (type: string) => string {
  const options: Intl.DateTimeFormatOptions = { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' };
  const found = new Intl.DateTimeFormat('en', withTime ? { ...options, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' } : options).formatToParts(new Date(iso));
  return type => found.find(row => row.type === type)?.value ?? '';
}

/** 2026-12-10: the day in Beijing time. */
export function beijingDay(iso: string): string {
  const part = parts(iso, false);
  return `${part('year')}-${part('month')}-${part('day')}`;
}

/** 2026-12-10 08:30: the minute in Beijing time. */
export function beijingMinute(iso: string): string {
  const part = parts(iso, true);
  return `${part('year')}-${part('month')}-${part('day')} ${part('hour')}:${part('minute')}`;
}
