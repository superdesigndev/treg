import * as TregAgentSetup from '../agent-setup/data'

export default {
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
tryExamples(){ return TregAgentSetup.examples; },
tryOauth(){ return TregAgentSetup.listedOauthGroups(this.providers); }
}
