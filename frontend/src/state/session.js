import { recoveryTarget } from './navigation.js'
import { storageSet, storageRemove, sessionSet, sessionRemove } from './storage.js'
import { requestJson, withReportRetry } from '../api'
import { LS } from './constants.js'
import { parseToolAccess, unchosenToolAccess } from '../toolAccess'

export default {
servedOn(tier){ return ({anonymous:'public provider route (no key)',platform:'treg key',credential:'your key',tool:'your registered tool','platform-overflow':'treg overflow'})[tier]||tier; },
headers(tok){
      const h={'ngrok-skip-browser-warning':'1'};
      if(tok){ h['X-Treg-Token']=tok; }                          // explicit (token login validation)
      else if(this.sessionMode){ const a=this.activeOrg; if(a) h['X-Treg-Org']=a.slug; }  // cookie carries identity
      else if(this.token){ h['X-Treg-Token']=this.token; }       // token mode
      return h; },
async api(path, opts={}){
      return requestJson(path, opts, this.headers(), () => {
        this.sessionMode=false; location.reload();
      }, () => this.sessionMode);
    },
// The heavy dashboard reports (usage, spend by tag, observed agents) share a small server-side gate.
reportApi(path){ return withReportRetry(() => this.api(path)); },
save(){ storageSet(LS, JSON.stringify(this.cfg)); },
connected(slug){ return this.sessionMode || !!this.cfg.orgs[slug]; },
async toggleReviewOffers(){
      try{ this.reviewOffers=(await this.api('/me/review-offers',{method:'PUT',headers:{'content-type':'application/json'},body:JSON.stringify({enabled:!this.reviewOffers})})).review_offers; }
      catch(e){ this.err='Review offers were not changed: '+(e.detail||e.status); } },
toggleTheme(){ this.theme=this.theme==='dark'?'light':'dark'; document.documentElement.dataset.theme=this.theme; storageSet('treg-theme',this.theme); },
_stashNext(){
      const path=location.pathname;
      const next=this.routeFromPath(path)||this.mkFromPath(path) ? path : recoveryTarget(path+location.hash);
      if(next) sessionSet('treg-next',next);
    },
ssoGo(slug){ this._stashNext(); location.href='/auth/sso/'+encodeURIComponent(slug)+'/start'; },
githubLogin(){ this._stashNext(); location.href='/auth/github'; },
googleLogin(){ this._stashNext(); location.href='/auth/google'; },
openSignin(){ this.demo.signin=true; },
async emailStart(){ if(this.busy) return; const e=(this.emailInput||'').trim(); if(!e){ this.loginErr='Enter your email address.'; return; } this.busy=true; this.loginErr=''; this.resendNote='';
      const captcha_token=window.tregCaptcha ? await window.tregCaptcha.token('email_start') : '';  // /captcha.js
      try{ const r=await this.api('/auth/email/start',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({email:e,captcha_token})});
        this.emailStage=true; this.devCode=r.dev_code||''; this.codeInput=''; this.resendCountdown(); }
      catch(err){ this.loginErr = (err.status===400||err.status===429) && err.detail ? err.detail : 'Could not send a code - try again.'; }
      finally{ this.busy=false; } },
async emailResend(){ if(this.busy||this.resendWait) return; this.resending=true; await this.emailStart(); this.resending=false;
      if(this.loginErr) return;
      this.resendNote='New code sent to '+this.emailInput.trim()+'. Check spam too. Only the newest code works.'; },
resendCountdown(){ const until=Date.now()+30000; clearInterval(this.resendTimer);
      const tick=()=>{ this.resendWait=Math.max(0,Math.ceil((until-Date.now())/1000)); if(!this.resendWait) clearInterval(this.resendTimer); };
      this.resendTimer=window.setInterval(tick,500); tick(); },
async emailVerify(){ const code=(this.codeInput||'').trim(); if(!code) return; this.busy=true; this.loginErr='';
      try{ await this.api('/auth/email/verify',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({email:this.emailInput.trim(),code})});
        location.reload(); }  // verify sets the session cookie → reload lands in session mode (like GitHub)
      catch(err){ this.loginErr = err.status===401?'Wrong or expired code.':'Sign-in failed.'; } finally{ this.busy=false; } },
async acceptInvite(inv){ try{ await this.api('/invites/'+inv.id+'/accept',{method:'POST'});
        this.pendingInvites=this.pendingInvites.filter(i=>i.id!==inv.id); await this.loadAll(); }
      catch(e){ this.err='Accept failed: '+(e.detail||e.status); } },
async logout(){
      if(this.epTry) this.closeEpTry();
      if(this.sessionMode){ let ok=false;
        try{ ok=(await fetch('/auth/logout',{method:'POST',credentials:'include'})).ok; }catch(e){}
        if(!ok){ this.err='Sign-out failed - you are still signed in. Try again.'; return; } }
      this.clearDefaultToken(); this.clearCredentialIssues(); window.TregTracking?.identify('',''); try{ if(window.Intercom) window.Intercom('shutdown'); }catch(e){}  // drop the Intercom cookie so the next user on this machine can't read these conversations
      sessionRemove('treg-next'); sessionRemove('treg-pending-sso');
      if(this.sessionMode) storageRemove('treg-active');
      else { this.cfg={active:null,orgs:{}}; this.save(); }
      location.replace('/'); },
async addToken(tok, isAdd){ tok=(tok||'').trim(); if(!tok) return; this.busy=true; this.loginErr='';
      try{ const orgs=await this.api('/orgs',{headers:this.headers(tok)}); const active=orgs.find(o=>o.active)||orgs[0];
        if(!active){ this.loginErr='Token has no org.'; return; }
        this.cfg.orgs[active.slug]={token:tok, role:active.role, name:active.name, org_id:active.org_id};
        this.cfg.active=active.slug; this.save(); this.tokenInput=''; this.addOrg=false; await this.loadAll();
        if(!isAdd){
          this.demo.signin=false;
          if(recoveryTarget(location.pathname+location.hash)) this.go(this.viewFromHash(),true);
        }
      }catch(e){ this.loginErr = e.status===401?'Invalid token.':('Error: '+(e.detail||e.status)); }
      finally{ this.busy=false; } },
resetOrgCredentials(previous){
      this.orgSequence++;
      this.parkCredentialIssue(previous);
      this.clearDefaultToken();
      this.apiKeys=[]; this.apiKeySpend=null;
      this.keyMenu=null; this.keyConfirm=null; this.editKey=null; this.editKeyName='';
      this.keyBusy=false; this.keyErr=''; this.keyMsg=null;
      if(this.activeOrg?.slug===this.activeSlugNow){
        this.keyMsg=this.keyNotices[this.activeOrgId]||null;
        delete this.keyNotices[this.activeOrgId];
      }
      this.snipAgent=null; this.confirmAgent=null; this.agentBusy=false; this.agentErr='';
      this.agents=[]; this.observedAgents=[]; this.orgMembers=[]; this.orgMembersLoaded=false;
      this.editAccess=null; this.accessMember=null; this.accessBusy=false; this.promotePending=null; this.promoteHint=''; this.showAddAgent=false; this.showInvite=false;
      this.accessDraft=null; this.agentAccess=unchosenToolAccess([]); this.inviteAccess=parseToolAccess(null, []);  // drafts name the previous team's tools
      this.resetActivity();
    },
switchOrg(o){ this.orgMenu=false;
      if(!this.connected(o.slug)){ this.addOrg=true; return; }
      // The previous team's balance, limits and auto top-up settings must not be shown, or acted on,
      // while the new team's load: they arrive with loadBilling.
      this.billing=null; this.freeCalls=null; this.billingNote=''; this.topupOpen=false;
      this.capCfg=null; this.capOrgId=null; this.budgets=[]; this.budgetsState='idle';
      this.budDims=[]; this.budSeen=[]; this.budDim=''; this.budVal=''; this.budDaily=''; this.budErr='';
      if(this.sessionMode){ this.activeSlug=o.slug; storageSet('treg-active',o.slug); }
      else { this.cfg.active=o.slug; this.save(); }
      this.resetEndUsers();
      this.loadAll(); this.intercomUpdate(); },
// Every await re-checks the ticket: a team switch starts a newer loadAll, and the previous team's
// late answers are dropped instead of overwriting the new team's (see tickets.js).
async loadAll(){ const live=this.ticket('all', false); this.err=''; this.loading=true;
      const openedOn=this.view;  // a view opened mid-load already loaded itself for this team
      try{
        // /invites/mine needs no team, so it runs alongside /orgs; the bearer runs alongside the
        // team's data once the active team is known. The boot waits on one round trip per step.
        const invites=this.sessionMode ? this.api('/invites/mine').catch(()=>[]) : null;
        const orgs=await this.api('/orgs'); if(!live()) return;
        this.myOrgs=orgs;
        if(!this.sessionMode && !this.me){ const who=await this.api('/auth/me').catch(()=>null); if(!live()) return; if(who){ this.me=who.email; this.signupCredit=who.signup_credit||''; this.meAvatar=who.avatar_url||null; this.reviewOffers=who.review_offers!==false; this.uploadsOn=!!who.uploads; } }  // token mode: learn our own email (isPersonal / join-by-code)
        if(this.sessionMode && (!this.activeSlug || !this.myOrgs.some(o=>o.slug===this.activeSlug)) && this.myOrgs.length){
          // Land on the org that actually has tools (most first). Tie / all-empty -> prefer a TEAM over
          // the personal org.
          const byTools=[...this.myOrgs].sort((a,b)=> (b.tool_count||0)-(a.tool_count||0)
            || ((this.isPersonal(a)?1:0)-(this.isPersonal(b)?1:0)) );
          this.activeSlug=byTools[0].slug; storageSet('treg-active',this.activeSlug);
        }
        this.probeHub();   // the Hub entry follows the active team (TREG_HUB_TEAMS), so it asks once that team is settled; not awaited
        this.loadFreeCalls();   // not awaited
        this.refreshPlatformOffers();   // a shelf on screen shows this team's daily free calls; not awaited
        // Re-mint the bearer whenever the ACTIVE org changes: the token bakes the org slug in
        // (so it works as a bare MCP Authorization bearer), and a stale one would name the old team.
        // Signed derivation — cheap; the selected Default row contributes its team-local generation.
        const token=this.myOrgs.length && (this.myToken===null || this._myTokenOrg!==this.activeSlugNow) ? this.loadDefaultToken() : null;
        if(invites){ const pending=await invites; if(!live()) return; this.pendingInvites=pending; }  // BEFORE the no-orgs early return: an invited user has 0 orgs but DOES have a pending invite - maybeOnboard needs it to offer joining instead of forcing create-team
        if(!this.myOrgs.length){ await token; if(!live()) return; this.tools=[]; this.bundles=[]; this.health={}; return; }  // brand-new user: no team yet → maybeOnboard's autoTeam makes the first one; skip org-scoped fetches (they'd 400). finally{} clears loading.
        this.loadConnections();  // fire-and-forget: connections must never block the tools view
        const [tools, health, bundles]=await Promise.all([this.api('/tools'), this.api('/health').catch(()=>[]), this.api('/bundles').catch(()=>[]), token]);
        if(!live()) return;
        this.tools=tools; this.bundles=bundles||[]; this.health={}; (health||[]).forEach(h=>this.health[h.secret_id]=h.status);
        this.loadBilling();  // fire-and-forget, self-guards on canAdmin — feeds the sidebar balance card on every load/switch
        if(this.view==='orgs' && openedOn==='orgs'){ this.loadOrgAdmin(); this.loadMyUsage(); }  // refresh team panel after a switch
        // Activity is one view with two tabs now, so a team switch has to refresh whichever is open
        // — both are org-scoped and would otherwise keep showing the previous team's numbers.
        if(this.view==='activity' && openedOn==='activity'){ this.loadCalls(); if(this.actTab==='usage') this.loadUsage(); }
        if(this.view==='secrets' && openedOn==='secrets') this.loadSecrets();  // …and the Secrets view
        if(this.view==='resources' && openedOn==='resources') this.loadTeamResources();
      }catch(e){ if(live()) this.err='Failed to load: '+(e.detail||e.status); }
      finally{ if(live()) this.loading=false; } }
}
