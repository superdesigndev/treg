import type { Directive } from 'vue'

function reveal(row: HTMLElement) {
  const current = row.querySelector<HTMLElement>('[aria-current="page"]')
  if (!current || row.scrollWidth <= row.clientWidth) return
  const bounds = row.getBoundingClientRect()
  const item = current.getBoundingClientRect()
  const inset = parseFloat(getComputedStyle(row).paddingInlineStart)
  if (item.left < bounds.left + inset || item.right > bounds.right - inset) {
    row.scrollLeft += (item.left + item.right - bounds.left - bounds.right) / 2
  }
}

const cleanup = new WeakMap<HTMLElement, () => void>()

export const vRevealCurrent: Directive<HTMLElement> = {
  mounted(row) {
    const resize = new ResizeObserver(() => reveal(row))
    const tabs = new MutationObserver(() => reveal(row))
    resize.observe(row)
    tabs.observe(row, { subtree: true, childList: true, attributeFilter: ['aria-current'] })
    cleanup.set(row, () => {
      resize.disconnect()
      tabs.disconnect()
    })
  },
  unmounted(row) {
    cleanup.get(row)?.()
    cleanup.delete(row)
  },
}
