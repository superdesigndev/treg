// Every daily limit resets at 00:00 UTC; the viewer also sees that moment in their own time.
export function resetNote(now = new Date()): string {
  const next = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1))
  if (now.getTimezoneOffset() === 0) return 'Resets at 00:00 UTC.'
  return 'Resets at 00:00 UTC (' + next.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) + ' your time).'
}
