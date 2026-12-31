<script>
import { useDashboard } from '../state/context'
export default { setup: useDashboard }
</script>

<template>

<div v-if="!helpMode" class="pl guides">
  <header class="pl-hero">
    <h1>Tutorials</h1>
    <p class="pl-lede">Follow a guide in the dashboard or work through the commands in your terminal.</p>
  </header>
  <div class="guide-list">
    <button class="pl-card" @click="helpMode='cli'">
      <strong>CLI tutorial</strong><span>Install the CLI, connect your agent and make a call.</span>
      <small>{{tutSteps.length}} steps</small>
    </button>
    <button class="pl-card" @click="helpMode='dashboard'; tourI=0">
      <strong>Dashboard tour</strong><span>Explore the dashboard one screenshot at a time.</span>
      <small>{{tourSteps.length}} steps</small>
    </button>
    <button class="pl-card" @click="helpMode='import-shell'; xtut.i=0">
      <strong>Import &amp; shell</strong><span>Turn local CLIs into team tools and run them in a sandbox.</span>
      <small>{{(tutData.importShell||[]).length}} steps</small>
    </button>
    <button class="pl-card" @click="helpMode='access'; xtut.i=0">
      <strong>Team access control</strong><span>Choose which tools each member can use and who can run CLIs locally.</span>
      <small>{{(tutData.access||[]).length}} steps</small>
    </button>
  </div>
  <p v-if="onboarded" class="sub">Tried the demo? <a href="#" @click.prevent="resetDemo">Remove demo teammates</a></p>
</div>
          <!-- CLI tutorial -->
          <template v-else-if="helpMode==='cli'">
          <div class="tut-head">
            <div><a href="#" @click.prevent="helpMode=null" class="sub" style="display:inline-block;margin-bottom:3px">← Tutorials</a><h1 style="margin:0">CLI tutorial</h1></div>
            <div class="tut-actions">
              <button class="btn sm" :class="{primary:tut.panel==='concepts'}" @click="tut.panel = tut.panel==='concepts'?null:'concepts'">Concepts</button>
              <button class="btn sm" :class="{primary:tut.panel==='roles'}" @click="tut.panel = tut.panel==='roles'?null:'roles'">Roles</button>
              <button class="btn sm" :class="{primary:tut.panel==='auth'}" @click="tut.panel = tut.panel==='auth'?null:'auth'">Auth shapes</button>
              <button class="btn sm" :class="{primary:tut.panel==='skills'}" @click="tut.panel = tut.panel==='skills'?null:'skills'">Skills</button>
            </div>
          </div>
          <div v-if="tut.panel==='concepts'" class="tut-cards">
            <div class="card" v-for="c in tutData.concepts" :key="c.h"><h4 v-html="c.h"></h4><p v-html="c.p"></p></div>
          </div>
          <div v-if="tut.panel==='auth'" class="tut-cards wide">
            <div class="card" v-for="c in (tutData.auth||[])" :key="c.h"><h4 v-html="c.h"></h4><p v-html="c.p"></p></div>
          </div>
          <div v-if="tut.panel==='skills'" class="tut-cards wide">
            <div class="card" v-for="c in (tutData.skills||[])" :key="c.h"><h4 v-html="c.h"></h4><p v-html="c.p"></p></div>
          </div>
          <table v-if="tut.panel==='roles'" style="max-width:640px;margin:12px 0">
            <tr><th>Action</th><th v-for="c in tutData.roles.cols" :key="c">{{c}}</th></tr>
            <tr v-for="r in tutData.roles.rows" :key="r[0]"><td>{{r[0]}}</td><td v-for="(v,i) in r[1]" :key="i" :style="{color:v?'var(--green)':'var(--red)'}">{{v?'✔':'✘'}}</td></tr>
          </table>
          <div class="tut-body" v-if="tutStep">
            <nav class="tut-nav">
              <template v-for="(s,i) in tutSteps" :key="i">
                <div v-if="i===0 || s.part!==tutSteps[i-1].part" class="tut-part">{{s.part}}</div>
                <button class="tut-step" :class="{active:i===tut.i}" @click="tutGo(i)"><span class="n">{{String(i+1).padStart(2,'0')}}</span>{{s.title}}</button>
              </template>
            </nav>
            <div class="tut-main">
              <div class="crumbs">{{tutStep.part}}</div>
              <h2>{{tutStep.title}}</h2>
              <span class="persona" :class="tutStep.who">{{personaLabel(tutStep.who)}}</span>
              <div class="explain" v-html="tutStep.explain"></div>
              <div class="tut-label">Command <button class="copy" @click="tutCopy(tutStep.cmd)">{{tutCopied?'✓ copied':'copy'}}</button></div>
              <pre class="term cmd" v-html="tutHL(tutStep.cmd,'cmd')"></pre>
              <div class="tut-label">Expected result</div>
              <pre class="term out" v-html="tutHL(tutStep.out,'out')"></pre>
              <div class="tut-notice"><b>What to notice:</b> <span v-html="tutStep.notice"></span></div>
              <div class="tut-foot">
                <button class="btn sm" :disabled="tut.i===0" @click="tutGo(tut.i-1)">← Prev</button>
                <span class="pos">Step {{tut.i+1}} of {{tutSteps.length}}</span>
                <button class="btn sm" :disabled="tut.i===tutSteps.length-1" @click="tutGo(tut.i+1)">Next →</button>
              </div>
            </div>
          </div>
          </template>
          <!-- Focused tutorials (Import & shell · Team access control) - same stepper, own step arrays -->
          <template v-else-if="helpMode==='import-shell' || helpMode==='access'">
          <div class="tut-head">
            <div><a href="#" @click.prevent="helpMode=null" class="sub" style="display:inline-block;margin-bottom:3px">← Tutorials</a><h1 style="margin:0">{{xtutTitle}}</h1></div>
          </div>
          <div class="tut-body" v-if="xtutStep">
            <nav class="tut-nav">
              <template v-for="(s,i) in xtutSteps" :key="i">
                <div v-if="i===0 || s.part!==xtutSteps[i-1].part" class="tut-part">{{s.part}}</div>
                <button class="tut-step" :class="{active:i===xtut.i}" @click="xtutGo(i)"><span class="n">{{String(i+1).padStart(2,'0')}}</span>{{s.title}}</button>
              </template>
            </nav>
            <div class="tut-main">
              <div class="crumbs">{{xtutStep.part}}</div>
              <h2>{{xtutStep.title}}</h2>
              <span class="persona" :class="xtutStep.who">{{personaLabel(xtutStep.who)}}</span>
              <div class="explain" v-html="xtutStep.explain"></div>
              <div class="tut-label">Command <button class="copy" @click="tutCopy(xtutStep.cmd)">{{tutCopied?'✓ copied':'copy'}}</button></div>
              <pre class="term cmd" v-html="tutHL(xtutStep.cmd,'cmd')"></pre>
              <div class="tut-label">Expected result</div>
              <pre class="term out" v-html="tutHL(xtutStep.out,'out')"></pre>
              <div class="tut-notice"><b>What to notice:</b> <span v-html="xtutStep.notice"></span></div>
              <div class="tut-foot">
                <button class="btn sm" :disabled="xtut.i===0" @click="xtutGo(xtut.i-1)">← Prev</button>
                <span class="pos">Step {{xtut.i+1}} of {{xtutSteps.length}}</span>
                <button class="btn sm" :disabled="xtut.i===xtutSteps.length-1" @click="xtutGo(xtut.i+1)">Next →</button>
              </div>
            </div>
          </div>
          </template>
          <!-- Dashboard tour -->
          <template v-else-if="helpMode==='dashboard'">
            <div class="tut-head"><div><a href="#" @click.prevent="helpMode=null" class="sub" style="display:inline-block;margin-bottom:3px">← Tutorials</a><h1 style="margin:0">Dashboard tour</h1></div></div>
            <div class="tut-body" v-if="tourStep">
              <nav class="tut-nav">
                <template v-for="(s,i) in tourSteps" :key="i">
                  <div v-if="i===0 || s.part!==tourSteps[i-1].part" class="tut-part">{{s.part}}</div>
                  <button class="tut-step" :class="{active:i===tourI}" @click="tourI=i"><span class="n">{{String(i+1).padStart(2,'0')}}</span>{{s.title}}</button>
                </template>
              </nav>
              <div class="tut-main">
                <div class="crumbs">{{tourStep.part}}</div>
                <h2>{{tourStep.title}}</h2>
                <span class="persona" :class="tourStep.who">{{personaTour(tourStep.who)}}</span>
                <div class="explain" v-html="tourStep.explain"></div>
                <div class="tour-mat" :style="{background:tourMatColor(tourStep.part)}"><img :src="'/dashboard-tour/img/'+tourStep.img" :alt="tourStep.title"/></div>
                <div class="tut-notice"><b>What to notice:</b> <span v-html="tourStep.notice"></span></div>
                <div class="tut-foot">
                  <button class="btn sm" :disabled="tourI===0" @click="tourI--">← Prev</button>
                  <span class="pos">Step {{tourI+1}} of {{tourSteps.length}}</span>
                  <button class="btn sm" :disabled="tourI===tourSteps.length-1" @click="tourI++">Next →</button>
                </div>
              </div>
            </div>
          </template>

</template>

<style scoped>
.guides { max-width:900px; }
.guides .pl-hero { padding-bottom:26px; }
.guide-list { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr)); gap:14px; margin-bottom:22px; }
.guide-list button { padding:22px; gap:8px; }
.guide-list strong { font-size:16px; font-weight:600; }
.guide-list span { color:var(--muted); }
.guide-list small { margin-top:auto; padding-top:12px; font:12px var(--mono); }
</style>
