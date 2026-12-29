import * as TregAgentSetup from '../agent-setup/data'

export default {
welcomeCreditMicro(){ return Math.min(this.billing?.balance_micro||0, this.welcome.campaignMicro||this.meta.promo_grant_micro||0); },
// Getting started: the agent picker and the per-agent setup line
    welcomeAgents(){ return TregAgentSetup.agents; },
welcomeMoreAgents(){ return TregAgentSetup.moreAgents; },
// null until the first read answers for this team: waiting -> connected -> first (call made)
    startStage(){ const p=this.startProgress; if(!p || p.org_id!==this.activeOrgId) return null;
      return p.first_call ? 'first' : (p.connected ? 'connected' : 'waiting'); },
welcomeAgent(){ return this.welcomeAgents.concat(this.welcomeMoreAgents).find(a=>a.id===this.welcome.agent) || this.welcomeAgents[0]; },
welcomeIsMore(){ return this.welcomeMoreAgents.some(a=>a.id===this.welcome.agent); },
welcomeSetupCmd(){ return this.buildAgentPrompt('agent', true); },
welcomeKey(){ return this.activeSlugNow && this._myTokenOrg===this.activeSlugNow ? (this.myToken||'') : ''; },
welcomeSetupFull(){ return TregAgentSetup.setupText(this.welcomeSetupCmd, this.welcomeKey && this.activeSlugNow, this.welcomeKey); },
welcomeSetupMasked(){ return TregAgentSetup.setupText(this.welcomeSetupCmd, this.welcomeKey && this.activeSlugNow, this.welcomeKey, !this.startTokenShow); },
welcomeSetupCopy(){ return this.welcomeAgent.directiveSetup ? TregAgentSetup.directiveSetupText(this.proxy||location.origin, this.activeSlugNow, this.welcomeKey) : this.welcomeSetupFull; },
welcomeSetupShown(){ return this.welcomeAgent.directiveSetup ? TregAgentSetup.directiveSetupText(this.proxy||location.origin, this.activeSlugNow, this.welcomeKey, !this.startTokenShow) : this.welcomeSetupMasked; },
// The example's price before it runs: the catalog's until this team's access answers, then the
// server's own estimate. Null when treg's key does not serve it, so the team's credit is not spent.
firstCallPriceMicro(){ if(!this.epTryFirst || !this.epTry) return null;
      const access=this.epTryAccess, usd=(this.epTry.cost||{}).usd;
      if(access) return access.tier==='platform' && access.estimated_cost_micro!=null ? access.estimated_cost_micro : null;
      return usd==null ? null : Math.round(usd*1e6); },
firstCallShort(){ const b=this.billing;
      return this.firstCallPriceMicro!=null && !!b && b.org_id===this.activeOrgId
        && !(b.autotopup&&b.autotopup.enabled) && b.balance_micro<this.firstCallPriceMicro; },
// treg's own refusal of the example: its code and its words, empty for an answer that carries neither.
firstCallRefusal(){ let d; try{ d=JSON.parse(this.epTryResp).detail; }catch(_){}
      return typeof d==='string' ? {error:'', reason:d}
        : {error:(d&&d.error)||'', reason:d&&typeof d.message==='string' ? d.message : ''}; },
tryExamples(){ return TregAgentSetup.examples; },
tryOauth(){ return TregAgentSetup.listedOauthGroups(this.providers); }
}
