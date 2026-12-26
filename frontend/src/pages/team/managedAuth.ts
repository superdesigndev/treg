// A limit per UTC day as the form edits it. On the wire: null = the team's limit, -1 = no limit.
export type Limit = { mode: 'team' | 'none' | 'own', value: string }

export const limitOf = (wire: number | null | undefined, unit: number): Limit =>
  wire == null ? { mode: 'team', value: '' } : wire < 0 ? { mode: 'none', value: '' } : { mode: 'own', value: String(wire / unit) }

// An empty field is null; anything that is not a number from 0 up (whole, when `unit` is 1) is NaN.
export function amountOf(text: unknown, unit: number): number | null {
  const t = String(text ?? '').trim()
  if (!t) return null
  const n = Number(t)
  return Number.isFinite(n) && n >= 0 && (unit > 1 || Number.isInteger(n)) ? Math.round(n * unit) : NaN
}

export function wireOf(limit: Limit, unit: number): number | null {
  if (limit.mode !== 'own') return limit.mode === 'none' ? -1 : null
  return amountOf(limit.value, unit) ?? NaN
}

export const hostsOf = (text: string): string[] => text.split(/[\s,]+/).filter(Boolean)
