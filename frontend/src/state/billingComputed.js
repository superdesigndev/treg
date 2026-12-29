export default {
dailyFree(){ return !!this.meta.daily_free && this.signupCredit!=='withheld'; },
// The account got no signup credit and the team in view has nothing to spend. Read from the balance
// the page already loads, so a top-up or a funded team ends it; unknown (no balance read) is false.
signupCreditHeld(){ return this.signupCredit==='withheld' && !!this.billing && this.billing.org_id===this.activeOrgId && !(this.billing.balance_micro>0); },
// Almost no credit is left, a card is saved and auto top-up is off by the team's own choice: a
// `disabled_reason` has its own message on the Billing tab.
balanceRefused(){ const b=this.billing; return !!this.canAdmin && !!b && b.org_id===this.activeOrgId && !!b.configured && !!b.card_on_file && !b.autotopup.enabled && !b.autotopup.disabled_reason && b.refused_banner_below_micro>0 && b.balance_micro<b.refused_banner_below_micro; },
topupUsd(){ if(!this.billing) return 0; if(this.topupPick==='other'){ const v=Number(this.topupOther); return Number.isInteger(v)&&v>0?v:0; } return this.topupPick; },
topupValid(){ if(!this.billing||!this.topupUsd) return false; const t=this.billing.topup; return this.topupUsd>=t.min_usd&&this.topupUsd<=t.max_usd; },
topupBonusMicro(){ return this.tierBonus(this.topupUsd)+this.refPresetBonus(this.topupUsd); },
autoAmountErr(){ const min=this.billing&&this.billing.topup.min_usd; return min&&!(this.autoAmount>=min)?'The smallest refill is $'+min+'.':''; },
maxBonusPct(){ const t=this.billing&&this.billing.topup.bonus_tiers; return t?Math.max(0,...Object.values(t)):0; }
}
