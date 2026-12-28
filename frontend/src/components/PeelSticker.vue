<script>
const REST = [-27, -20], HOVER = [-46, -32], SHEET = 1600
const calm = () => matchMedia('(prefers-reduced-motion: reduce)').matches

function clip(W, H, mx, my, nx, ny) {
  const box = [[-2, -2], [W + 2, -2], [W + 2, H + 2], [-2, H + 2]], out = []
  const side = ([x, y]) => (x - mx) * nx + (y - my) * ny
  box.forEach((a, i) => {
    const b = box[(i + 1) % 4], fa = side(a), fb = side(b)
    if (fa >= 0) out.push(a)
    if (fa * fb < 0) { const t = fa / (fa - fb); out.push([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]) }
  })
  return out.length ? `polygon(${out.map(([x, y]) => `${x}px ${y}px`)})` : 'inset(100%)'
}

export default {
  props: { label: { type: String, required: true } },
  emits: ['peeled'],
  data: () => ({ peeled: false }),
  created() { this.d = [0, 0]; this.v = [0, 0]; this.goal = REST; this.drag = null; this.raf = 0; this.leaving = false },
  mounted() {
    this.draw()
    this.to(HOVER)
    this.settle = setTimeout(() => this.rest(), 900)
  },
  beforeUnmount() { cancelAnimationFrame(this.raf); clearTimeout(this.settle) },
  methods: {
    draw() {
      const { face, back, shade, cast } = this.$refs, W = this.$el.clientWidth, H = this.$el.clientHeight
      const [x, y] = this.d, L = Math.hypot(x, y) || 1, nx = -x / L, ny = -y / L, mx = W + x / 2, my = H + y / 2
      const k = 2 * (mx * nx + my * ny)
      face.style.clipPath = clip(W, H, mx, my, -nx, -ny)
      back.style.clipPath = clip(W, H, mx, my, nx, ny)
      back.style.transform = `matrix(${1 - 2 * nx * nx},${-2 * nx * ny},${-2 * nx * ny},${1 - 2 * ny * ny},${k * nx},${k * ny})`
      shade.style.transform = cast.style.transform = `translate(${mx}px,${my - SHEET / 2}px) rotate(${Math.atan2(ny, nx)}rad)`
    },
    to(goal) {
      this.goal = goal
      if (calm()) { this.d = [...goal]; this.draw() }
      else if (!this.raf) this.raf = requestAnimationFrame(this.spring)
    },
    spring() {
      let moving = false
      for (const i of [0, 1]) {
        this.v[i] = (this.v[i] + (this.goal[i] - this.d[i]) * .13) * .74
        this.d[i] += this.v[i]
        if (Math.abs(this.v[i]) + Math.abs(this.goal[i] - this.d[i]) > .05) moving = true
      }
      this.draw()
      this.raf = moving ? requestAnimationFrame(this.spring) : 0
    },
    rest() { if (!this.drag && !this.leaving) this.to(REST) },
    hover() { if (!this.drag && !this.leaving) this.to(HOVER) },
    reach(x, y) {
      const W = this.$el.clientWidth, H = this.$el.clientHeight
      let px = W + Math.min(-6, x), py = H + y
      for (const [oy, r] of [[H, W], [0, Math.hypot(W, H)]]) {
        const l = Math.hypot(px, py - oy)
        if (l > r) { px *= r / l; py = oy + (py - oy) * r / l }
      }
      return [px - W, py - H]
    },
    grab(e) {
      if (this.leaving || e.button) return
      e.currentTarget.setPointerCapture(e.pointerId)
      this.drag = { x: e.clientX - this.d[0], y: e.clientY - this.d[1], fromX: e.clientX, fromY: e.clientY }
      this.moved = false
    },
    pull(e) {
      if (!this.drag) return
      if (Math.hypot(e.clientX - this.drag.fromX, e.clientY - this.drag.fromY) > 4) this.moved = true
      if (this.moved) this.to(this.reach(e.clientX - this.drag.x, e.clientY - this.drag.y))
    },
    release() {
      if (!this.drag) return
      this.drag = null
      if (this.moved && this.goal[0] < -this.$el.clientWidth * .5) this.peel()
      else this.rest()
    },
    // A captured drag also ends in a click event.
    press() { if (this.moved) this.moved = false; else this.peel() },
    peel() {
      if (this.leaving) return
      this.leaving = true
      cancelAnimationFrame(this.raf); clearTimeout(this.settle)
      if (calm()) return this.done()
      const from = [...this.d], W = this.$el.clientWidth, start = performance.now(), ms = 380 + 240 * (1 + from[0] / W)
      const step = now => {
        const k = Math.min(1, Math.max(0, (now - start) / ms)), e = k * k * (3 - 2 * k)
        this.d = [from[0] + (-2.05 * W - from[0]) * e, from[1] + (-34 - from[1]) * e]
        this.draw()
        this.$refs.flap.style.opacity = Math.min(1, (1 - k) / .4)
        if (k < 1) this.raf = requestAnimationFrame(step); else this.done()
      }
      this.raf = requestAnimationFrame(step)
    },
    async done() {
      const focused = document.activeElement === this.$refs.handle
      this.peeled = true
      this.$emit('peeled')
      await this.$nextTick()
      if (focused) this.$refs.under.focus({ preventScroll: true })
    },
  },
}
</script>

<template>
  <div class="peel">
    <div ref="under" class="peel-under" tabindex="-1" :inert="!peeled"><slot name="under"/></div>
    <template v-if="!peeled">
      <div class="peel-cast"><i ref="cast"></i></div>
      <div class="peel-lift"><div ref="face" class="peel-face"><slot/></div></div>
      <div ref="flap" class="peel-flap"><div ref="back" class="peel-back"><i ref="shade"></i></div></div>
      <button ref="handle" type="button" class="peel-handle" :aria-label="label" @pointerenter="hover" @pointerleave="rest" @focus="hover" @blur="rest" @pointerdown="grab" @pointermove="pull" @pointerup="release" @pointercancel="release" @click="press"></button>
    </template>
  </div>
</template>
