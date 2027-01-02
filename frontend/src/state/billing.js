
import { storageGet, storageSet, storageRemove } from './storage.js'

export const TOPUP_POLLS=10
const BASELINE_KEY='treg-topup-before', BASELINE_MAX_AGE_MS=60*60*1000

export default {
// The balance as it was when the payer left for Stripe, so the return can say how much arrived even
// when the webhook beat the browser back.
_keepTopupBaseline(){ if(!this.billing) return;
      storageSet(BASELINE_KEY, JSON.stringify({org:this.activeOrgId, balance_micro:this.billing.balance_micro, at:Date.now()})); },
_takeTopupBaseline(){ const raw=storageGet(BASELINE_KEY); storageRemove(BASELINE_KEY);
      try{ const b=JSON.parse(raw||'null');
        return b && b.org===this.activeOrgId && Date.now()-b.at<BASELINE_MAX_AGE_MS ? b.balance_micro : null; }
      catch(e){ return null; } },
// Stripe sends the payer back to /app?topup=success|cancelled#billing, or ?card=saved|cancelled after
// saving a card (see billing.py). The return proves nothing, credit lands on the webhook, so a
// success says the money is on its way and re-reads the balance a bounded number of times.
async followStripeReturn(ret){ if(!ret || !this.canAdmin) return;
      const before=this._takeTopupBaseline();
      const notes={'topup-cancelled':'Payment cancelled. Nothing was charged.',
        'card-saved':'Card saved. Auto top-up turns on as soon as Stripe confirms it.',
        'card-cancelled':'Card setup cancelled. No card was saved.'};
      if(notes[ret]){ this.billingNote=notes[ret]; return; }
      if(ret!=='topup-success') return;
      this.billingNote='Payment received, adding it to your balance…';
      const live=this.ticket('stripeReturn'), pause=this.topupPollMs ?? 2000;
      let base=before;
      for(let i=0;i<TOPUP_POLLS;i++){
        if(i) await new Promise(r=>setTimeout(r, pause));
        const b=await this.api('/billing').catch(()=>null);
        if(!live()) return;
        if(!b) continue;
        if(base==null){ base=b.balance_micro; continue; }
        if(b.balance_micro>base){ this.billing=b;
          this.billingNote='Added '+this.money(b.balance_micro-base)+' to your balance.'; return; } }
      if(live()) this.billingNote='Payment received. It can take a minute to reach your balance; reload this page if the balance has not changed yet.'; },
money(micro){ const m=Math.round(Number(micro)||0), s=m<0?'-':'', a=Math.abs(m);
      if(a%10000===0) return s+'$'+(a/1e6).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
      return s+'$'+(a/1e6).toFixed(6).replace(/0+$/,''); },
// The top bar's balance, to the cent and never rounded up: "$24.48", not "$24.485672". A glance
    // wants the dollars; the exact figure is on hover and on the Billing tab.
    moneyGlance(micro){ const m=Math.round(Number(micro)||0);
      return m>0 && m<10000 ? '<$0.01' : this.money(Math.trunc(m/10000)*10000); },
// The team's free calls left today, over every tool. A failed or numberless answer shows no count.
async loadFreeCalls(){ if(!this.dailyFree || !this.activeOrgId) return;
      const live=this.ticket('freeCalls');
      const answer=await this.api('/catalog/daily-free').catch(()=>null);
      if(live()) this.freeCalls=answer && answer.left!=null && answer.limit ? answer : null; },
_clearOrgLimits(){
      this.capCfg=null; this.capOrgId=null; this.budgets=[]; this.budgetsState='idle';
      this.budDims=[]; this.budSeen=[]; this.budDim=''; this.budVal=''; this.budDaily=''; this.budErr=''; },
async loadBilling(){ if(!this.canAdmin || !this.activeOrgId){ this.billing=null; this._clearOrgLimits(); return; }
      this.autoOpen=false; this.autoConsent=false; this.autoErr='';
      const live=this.ticket('billing'), org=this.activeOrgId;
      const switched=this.capOrgId!==org;
      if(switched){ this._clearOrgLimits(); this.budgetsState='loading'; }
      const billing=await this.api('/billing').catch(()=>null);
      if(!live()) return;
      this.billing=billing;
      if(this.billing){ this.topupAmount=this.billing.topup.default_usd;
        this.autoAmount=Math.round(this.billing.autotopup.amount_usd);
        this.autoThreshold=Math.round(this.billing.autotopup.threshold_usd);
        this.autoPerHour=this.billing.autotopup.per_hour||5;
        this.autoMonthlyCap=Math.round(this.billing.autotopup.monthly_cap_usd)||'';
        if(this.bhistOrgId!==this.activeOrgId){
          this.bhistFilter='all'; this.bhistPage=0; this.bhistCursors=['']; this.bhistOrgId=this.activeOrgId; }
        this.loadBillingHistory(); }
      // The daily cap lives beside the balance for the user even though it is an org setting.
      const capCfg=await this.api(`/orgs/${org}/settings`).catch(()=>null);
      if(!live()) return;
      // An answer that lands while someone types a limit must not clear it: Save would then store no limit.
      const before=switched ? null : this.capCfg;
      const typedCap=before && this.capUsd!==this.usdField(before.daily_cap_micro||null);
      const typedMemberCap=before && this.memberCapUsd!==this.usdField(before.member_daily_spend_cap_micro);
      this.capCfg=capCfg; this.capOrgId=org;
      if(this.capCfg){ if(!typedCap) this.capUsd=this.usdField(this.capCfg.daily_cap_micro||null);
        if(!typedMemberCap) this.memberCapUsd=this.usdField(this.capCfg.member_daily_spend_cap_micro);
        const k=await this.api(`/orgs/${org}/tag-keys`).catch(()=>null);
        if(!live()) return;
        const seen=(k&&k.seen)||[];
        const declared=this.capCfg.budget_dims||[];
        this.budSeen=seen;
        this.budDims=[...new Set([...declared, ...seen])];
        if(!this.budDims.length) this.budDims=['customer'];
        if(!this.budDims.includes(this.budDim)) this.budDim=this.budDims[0];
        let budgetsOk=true;
        const budgets=await this.api(`/orgs/${org}/budgets`).catch(()=>{ budgetsOk=false; return null; });
        if(!live()) return;
        if(budgetsOk){ this.budgets=budgets; this.budgetsState='ok'; }
        else { this.budgetsState='error'; } } },
defaultFor(dim){ return (this.budgets||[]).find(b=>b.dim===dim && b.is_default) || null; },
overridesFor(dim){ return (this.budgets||[]).filter(b=>b.dim===dim && !b.is_default); },
fmtCap(b){
      const parts=[];
      if(b.daily_cap_micro!=null) parts.push(this.money(b.daily_cap_micro)+'/day');
      if(b.monthly_cap_micro!=null) parts.push(this.money(b.monthly_cap_micro)+'/mo');
      if(b.calls_per_day!=null && b.calls_per_day>=0) parts.push(b.calls_per_day.toLocaleString('en-US')+(b.calls_per_day===1?' call/day':' calls/day'));
      return parts.length ? parts.join(' · ') : 'no limit'; },
// The server's own words when it has any. Every budget refusal is one a builder must be able to
    // act on — "above_platform_ceiling" carries the ceiling, "too_many_budget_dimensions" names the
    // dimensions in use — so the generic fallback is the last resort, never the first.
    _errMsg(e, fallback){ return (e&&e.detail&&e.detail.message) || (e&&typeof e.detail==='string'&&e.detail)
      || (e&&e.message) || fallback; },
// Blank `val` addresses the DIMENSION'S DEFAULT — `PUT /budgets/{dim}`, the route with no value.
    _budgetUrl(dim, val, org=this.activeOrgId){ const base=`/orgs/${org}/budgets/${encodeURIComponent(dim)}`;
      return val ? `${base}/${encodeURIComponent(val)}` : base; },
async _putBudget(dim, val, body, org=this.activeOrgId){
      return this.api(this._budgetUrl(dim, val, org),
        {method:'PUT', headers:{'content-type':'application/json'}, body:JSON.stringify(body)});
    },
async _reloadBudgets(org=this.activeOrgId){
      if(!org || this.activeOrgId!==org) return;
      let ok=true;
      const rows=await this.api(`/orgs/${org}/budgets`).catch(()=>{ ok=false; return null; });
      if(this.activeOrgId!==org) return;
      if(ok){ this.budgets=rows; this.budgetsState='ok'; }
      else { this.budgetsState='error'; } },
async saveBudget(dim){
      const org=this.activeOrgId;
      if(!this.canAdmin || !org || this.capOrgId!==org) return false;
      const target=(dim ?? this.budDim ?? '').trim().toLowerCase();
      const val=this.budVal.trim();
      const daily=this.usdValue(this.budDaily);
      if(!target || daily==null || Number.isNaN(daily)){
        this.budErr='Enter a non-negative dollar amount.';
        return false;
      }
      this.budBusy=true; this.budErr='';
      try{
        await this._putBudget(target, val, {daily_cap_micro: daily}, org);
        if(this.activeOrgId!==org) return false;
        this.budDim=target; this.budVal=''; this.budDaily='';
        await this.loadBilling();   // re-reads settings (a first limit declares the dimension) and budgets
        return true;
      }catch(e){ if(this.activeOrgId===org) this.budErr=this._errMsg(e, 'could not save that limit'); return false; }
      finally{ this.budBusy=false; } },
async removeBudgetDim(dim){
      const org=this.activeOrgId;
      if(!this.canAdmin || !this.capCfg || this.capOrgId!==org || this.budgetsState!=='ok') return;
      this.budBusy=true; this.budErr='';
      try{
        const next=(this.capCfg.budget_dims||[]).filter(d=>d!==dim);
        const updated=await this.api(`/orgs/${org}/settings`,
          {method:'PATCH', headers:{'content-type':'application/json'}, body:JSON.stringify({budget_dims:next})});
        if(this.activeOrgId!==org) return;
        this.capCfg=updated;
        const declared=this.capCfg.budget_dims||[];
        this.budDims=[...new Set([...declared, ...(this.budSeen||[])])];
        if(!this.budDims.length) this.budDims=['customer'];
        if(!this.budDims.includes(this.budDim)) this.budDim=this.budDims[0];
      }catch(e){ if(this.activeOrgId===org) this.budErr=this._errMsg(e, 'could not remove that tag'); }
      finally{ this.budBusy=false; } },
async toggleBlock(b){
      const org=this.activeOrgId;
      if(!this.canAdmin || !org || this.capOrgId!==org) return;
      this.budErr='';
      // A PARTIAL put: only `status` travels, so caps set earlier survive being blocked/unblocked.
      try{ await this._putBudget(b.dim, b.val, {status: b.status==='blocked'?'active':'blocked'}, org);
        await this._reloadBudgets(org);
      }catch(e){ if(this.activeOrgId===org) this.budErr=this._errMsg(e, 'could not change that'); } },
async removeBudget(b){
      const org=this.activeOrgId;
      if(!this.canAdmin || !org || this.capOrgId!==org) return;
      this.budErr='';
      try{ await this.api(this._budgetUrl(b.dim, b.val, org), {method:'DELETE'}); await this._reloadBudgets(org);
      }catch(e){ if(this.activeOrgId===org) this.budErr=this._errMsg(e, 'could not remove that'); } },
// The archive opt-out (archive.md, "Opting out"). `capCfg` is the whole settings document, so the
// reply replaces it.
async setArchive(on){ this.archiveBusy=true; this.archiveErr='';
      try{
        this.capCfg=await this.api(`/orgs/${this.activeOrgId}/settings`,
          {method:'PATCH', headers:{'content-type':'application/json'}, body:JSON.stringify({archive:!!on})});
      }catch(e){ this.archiveErr=this._errMsg(e, 'could not change that'); }
      finally{ this.archiveBusy=false; } },
async setPublicSkills(on){ this.publicSkillsBusy=true; this.publicSkillsErr='';
      try{
        this.capCfg=await this.api(`/orgs/${this.activeOrgId}/settings`,
          {method:'PATCH', headers:{'content-type':'application/json'}, body:JSON.stringify({public_skills:!!on})});
      }catch(e){ this.publicSkillsErr=this._errMsg(e, 'could not change that'); }
      finally{ this.publicSkillsBusy=false; } },
async saveCap(){ this.capBusy=true; this.capErr='';
      try{
        const micro=Math.round(parseFloat(this.capUsd||'0')*1e6);
        this.capCfg=await this.api(`/orgs/${this.activeOrgId}/settings`,
          {method:'PATCH', headers:{'content-type':'application/json'},
           body:JSON.stringify({daily_cap_micro:micro})});
        this.capUsd=this.usdField(this.capCfg.daily_cap_micro||null);
      }catch(e){
        this.capErr=this._errMsg(e, 'could not save that limit');
      }finally{ this.capBusy=false; } },
// A dollar figure on the wire is micro-USD; null (and -1, "no limit") shows as an empty field.
usdField(micro){ return micro==null || micro<0 ? '' : (micro/1e6).toFixed(2); },
// Empty = null; otherwise a whole number of micro-USD, or NaN for anything that is not a dollar amount.
usdValue(text){ const t=String(text??'').trim().replace(/^\$/,''); if(!t) return null;
      const n=Number(t); return Number.isFinite(n) && n>=0 ? Math.round(n*1e6) : NaN; },
async saveMemberCap(){ this.memberCapErr='';
      const t=String(this.memberCapUsd??'').trim();
      if(t && !/^\d+$/.test(t)){ this.memberCapErr='Enter a whole dollar amount, or leave it empty for no limit.'; return; }
      const micro=t ? Number(t)*1e6 : null;
      this.memberCapBusy=true;
      try{
        this.capCfg=await this.api(`/orgs/${this.activeOrgId}/settings`,
          {method:'PATCH', headers:{'content-type':'application/json'},
           body:JSON.stringify({member_daily_spend_cap_micro:micro})});
        this.memberCapUsd=this.usdField(this.capCfg.member_daily_spend_cap_micro);
        this.memberCapOpen=false;
        await this.loadOrgAdmin();
      }catch(e){ this.memberCapErr=this._errMsg(e, 'could not save that limit');
      }finally{ this.memberCapBusy=false; } },
// Top-ups use our credit ledger; subscription invoices come from Stripe and never change balance.
    async loadBillingHistory(){ if(!this.canAdmin || !this.billing){ this.bhist={items:[],credits:[],loading:false,ok:true,invoicesOk:true,nextCursor:null,error:false}; return; }
      this.bhist={...this.bhist,loading:true,error:false}; const live=this.ticket('billingHistory');
      const cursor=this.bhistCursors[this.bhistPage]||'';
      const query=new URLSearchParams({kind:this.bhistFilter,limit:'20',cursor});
      const out=await this.api('/billing/history?'+query).catch(()=>null);
      const credits=cursor?this.bhist.credits:(out&&out.credits)||[];
      if(live()) this.bhist={items:(out&&out.items)||[],credits,loading:false,ok:!out||out.stripe_ok!==false,
        invoicesOk:!out||out.subscription_invoices_ok!==false,nextCursor:out?.next_cursor||null,error:!out}; },
    setBillingHistoryFilter(kind){ if(this.bhistFilter===kind)return;
      this.bhistFilter=kind; this.bhistPage=0; this.bhistCursors=['']; this.loadBillingHistory(); },
    nextBillingHistoryPage(){ if(!this.bhist.nextCursor || this.bhist.loading)return;
      this.bhistCursors[this.bhistPage+1]=this.bhist.nextCursor; this.bhistPage++; this.loadBillingHistory(); },
    previousBillingHistoryPage(){ if(this.bhistPage===0 || this.bhist.loading)return;
      this.bhistPage--; this.loadBillingHistory(); },
async openPortal(){ this.billingBusy=true; this.err='';
      try{ const out=await this.api('/billing/portal',{method:'POST'});
        // Stripe's hosted portal owns card, billing address, tax ID and the full invoice archive. Its
        // return_url comes back to #billing, so the same tab is right here as it is for Checkout.
        window.location.href=out.url; }
      catch(e){ this.err='Could not open the billing portal: '+(e.detail||e.status); this.billingBusy=false; } },
// created_at is naive UTC (the models._now convention), so it needs the Z that isoformat omits —
    // without it the browser reads it as local time and a late-evening top-up shows the wrong day.
    bhistDate(iso){ if(!iso) return '';
      const d=new Date(/(Z|[+-]\d{2}:?\d{2})$/.test(iso) ? iso : iso+'Z');
      return isNaN(d)?'':d.toLocaleDateString(undefined,{year:'numeric',month:'short',day:'numeric'}); },
async addFunds(amount){ this.billingBusy=true; this.topupAmount=amount; this.err='';
      // Named differently from the server's topup_started (same click, two vantage points —
      // a shared name would double-count in trends); this one exists to link session replays.
      this.track('topup_checkout_opened',{amount_usd:amount});
      try{ const out=await this.api('/billing/topup',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({amount_usd:amount,checkout_source:window.TregTracking?.checkoutSource()||'app'})});
        // Stripe's own hosted page does the payment; the balance moves when its webhook lands, never
        // on the return redirect (which a payer could simply type). Same tab, so the return lands here.
        this._keepTopupBaseline(); window.location.href=out.url; }
      catch(e){ this.err='Could not start the payment: '+(e.detail||e.status); this.billingBusy=false; } },
    openTopup(){ this.topupPick=this.billing.topup.default_usd; this.topupOther=null; this.topupErr='';
      // Default ON only for a team with no mandate; a team that already decided is not re-asked.
      this.topupAuto=!(this.billing.autotopup.enabled||this.billing.autotopup.consented_at);
      this.topupOpen=true; },
// "Other" starts one rung above the biggest card, not blank: the card row ends at $200, so the
    // amount a payer reaches for here is larger than that, and a prefilled number is one keystroke
    // away from theirs. Only on first pick - a value they typed survives re-selecting the card.
    pickOther(){ if(this.topupPick!=='other'&&!this.topupOther){ const top=Math.max(...this.billing.topup.presets); this.topupOther=Math.min(this.billing.topup.max_usd, top>=200?500:top*2); } this.topupPick='other'; },
tierBonus(usd){ const t=this.billing&&this.billing.topup.bonus_tiers; if(!t||!usd) return 0;
      // Keys arrive as strings from JSON; the highest floor at or below the amount applies.
      let pct=0; Object.keys(t).map(Number).sort((a,b)=>a-b).forEach(k=>{ if(usd>=k) pct=t[k]; });
      return Math.floor(usd*1e6*pct/100); },
// The cheapest tier above `usd` that earns a bigger bonus, as {usd, pct}; null at the top tier.
    nextBonusTier(usd){ const t=this.billing&&this.billing.topup.bonus_tiers; if(!t) return null;
      const floors=Object.keys(t).map(Number).sort((a,b)=>a-b);
      let pct=0; floors.forEach(k=>{ if((usd||0)>=k) pct=t[k]; });
      const k=floors.find(k=>k>(usd||0)&&t[k]>pct);
      return k===undefined?null:{usd:k, pct:t[k]}; },
// The cap goes to the server only when the user changed it: re-sending the loaded value would store
// a value the team never chose. An emptied field means no limit (0).
_autoCapChange(){ const v=this.autoMonthlyCap, loaded=Math.round(this.billing?.autotopup?.monthly_cap_usd);
      if(v==='' || v==null) return loaded ? 0 : null;
      return v===loaded ? null : v; },
async payTopup(){ const usd=this.topupUsd; if(!this.topupValid) return;
      // The mandate decision below reads this team's auto top-up state; billing from another team
      // (a switch whose loadBilling has not answered yet) must never decide it.
      const org=this.activeOrgId;
      if(!this.billing || this.billing.org_id!==org){ this.topupErr='This team\'s billing is still loading - try again in a moment.'; return; }
      this.billingBusy=true; this.topupErr=''; this.topupAmount=usd;
      this.track('topup_checkout_opened',{amount_usd:usd, auto_opt_in:this.topupAuto, bonus_micro:this.topupBonusMicro});
      try{
        const fresh=!(this.billing.autotopup.enabled||this.billing.autotopup.consented_at);
        if(fresh&&this.topupAuto){
          // Consent first, Checkout second: the mandate has to exist before the card that will be
          // charged under it. The server stores the numbers and marks it "no_card"; Checkout's
          // saved card then arms it from the setup webhook. A failure here stops the payment too -
          // paying without the auto top-up the user just agreed to would be a silent downgrade.
          const armed=await this.api('/billing/autotopup',{method:'POST',headers:{'content-type':'application/json'},
            body:JSON.stringify({enabled:true, consent:true, amount_usd:this.autoAmount, threshold_usd:this.autoThreshold, per_hour:this.autoPerHour, monthly_cap_usd:this._autoCapChange(), setup_url:false})});
          if(this.activeOrgId===org) this.billing=armed;
        }
        // The request below carries the ACTIVE team; after a switch it would buy credit for the
        // other team, so the payment stops here instead.
        if(this.activeOrgId!==org) throw {detail:'the active team changed'};
        const out=await this.api('/billing/topup',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({amount_usd:usd,checkout_source:window.TregTracking?.checkoutSource()||'app'})});
        this._keepTopupBaseline(); window.location.href=out.url; }
      catch(e){ this.topupErr='Could not start the payment: '+(e.detail||e.status); this.billingBusy=false; } },
// The toggle itself never arms auto top-up - it can only DISARM (off is safe) or open the
    // settings panel; arming still goes through the consent checkbox + confirm button below.
    autoToggled(){ if(this.billing.autotopup.enabled){ this.autoOpen=false; this.setAuto(false); return; }
      this.autoOpen=!this.autoOpen; this.autoErr=''; if(!this.autoOpen) this.autoConsent=false; },
async setAuto(on){ if(on&&this.autoAmountErr) return;
      this.billingBusy=true; this.err=''; this.autoErr='';
      try{ const out=await this.api('/billing/autotopup',{method:'POST',headers:{'content-type':'application/json'},
             body:JSON.stringify({enabled:on, consent:on, amount_usd:on?this.autoAmount:null, threshold_usd:on?this.autoThreshold:null, per_hour:on?this.autoPerHour:null, monthly_cap_usd:on?this._autoCapChange():null})});
        // No card yet: consent is stored, and Stripe's hosted card page finishes the job. Auto top-up
        // arms itself from the setup_intent.succeeded webhook, so there's nothing more to click here.
        if(out.setup_url){ window.location.href=out.setup_url; return; }
        this.billing=out; this.autoConsent=false; this.autoOpen=false; }
      catch(e){ const said='Auto top-up change failed: '+(e.detail||e.status);
        if(on) this.autoErr=said; else this.err=said; }
      this.billingBusy=false; }
}
