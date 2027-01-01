import { storageGet, storageRemove } from './storage.js'

// The example Getting started offers in the browser: one flat-priced read with its request filled in.
export const FIRST_CALL_TOOL='tikhub.tiktok.user.profile'

// About five minutes of watching per round.
const FIRST_CALL_PAUSE_MS=4000, FIRST_CALL_TRIES=75

function canPollFirstCall(vm){
  return vm.view==='start' && vm.sessionMode && vm.activeOrgId
    && !(vm.startProgress?.org_id===vm.activeOrgId && vm.startProgress.first_call)
}

export default {
maybeOnboard(){  // first-run: a brand-new user with no team yet gets one made for them (autoTeam)
      // An invite LINK landed here (?invite_org= from /auth/invite-signin's POST)? Open the accept
      // modal even for an onboarded user already in teams — a second-team invite must surface too.
      if(this.inviteLinkOrg!==null && this.pendingInvites.length){ this.openInviteChoice(); return; }
      if(this.inviteLinkOrg!==null && !this.pendingInvites.length && this.sessionMode){
        this.orgMsg='That invite was already used or revoked — ask your teammate to re-invite you if you still need access.'; }
      if(this.onboarded || !this.sessionMode) return;
      if(this.myOrgs.some(o=>!this.isPersonal(o))) return;
      // Invited here? Show an ACCEPT-INVITE page (join those teams) instead of forcing them to create a
      // throwaway team of their own (confusing: they'd end up with two). Decline → their own team.
      if(this.pendingInvites.length){ this.openInviteChoice(); return; }
      this.autoTeam(); },
// The first team, named by the server (the work domain's company, else "<name>'s team"): asking for a
// name before the user has seen what treg does cost a step and bought nothing; Team renames it.
async autoTeam(){ if(this.firstTeam.busy) return; this.firstTeam.busy=true; this.firstTeam.err=''; this._welcomeAgentFromRef();
      try{ const o=await this.api('/onboard/team',{method:'POST'});
        this.onboarded=true; await this.loadAll();
        if(!o.created) return;  // another tab made it, or the account already had one
        this.switchOrg({slug:o.org});
        this.analyticsIdentify(); this.intercomUpdate(); this.track('onboarding_team_created',{team:o.org, auto:true});
        // Google Ads `treg Signup (web)`: the browser-side twin of the server outbox row, for Google's
        // cross-device and modeled attribution; secondary in the account, so it never double counts.
        try{ if(typeof window.tregSignupConversion==='function') window.tregSignupConversion(o.org_id||o.org); }catch(e){}
        this.firstTeam.name=o.name;
        this.welcome.campaignMicro=o.campaign_credit_micro||0;
        if(o.signup_credit) this.signupCredit=o.signup_credit;
        this.welcome.step=1; this.welcome.on=true; }  // the team exists: pick your agent → setup line → a first prompt
      catch(e){ this.firstTeam.err='Could not create your team: '+(e.detail||e.status)+'.'; }
      finally{ this.firstTeam.busy=false; } },
welcomeFinish(){ this.track('onboarding_finished',{agent:this.welcome.agent, step:this.welcome.step}); this.welcome.on=false;
      if(this.crustdataDeal){ this.startTokenShow=false; return; }
      // Someone who signed up on the way to a platform (a /search result) stays on it; otherwise
      // Getting started, where the setup line lives.
      if(this.view!=='platform') this.go('start'); },
welcomeTryProvider(service,group){this.track('tryit_oauth_clicked',{service,group,from:'onboarding'});this.welcome.on=false;this.openProvider(service);},
_welcomeAgentFromRef(){  // /grokbot's "Setup treg" CTA → Getting started already has Grok Bot picked; any other ref is ignored
      const r=storageGet('treg-ref'); storageRemove('treg-ref');
      if(r && this.welcomeAgents.concat(this.welcomeMoreAgents).some(a=>a.id===r)) this.welcome.agent=r; },
_restoreAgent(){  // the picked agent survives a reload, so Getting started keeps showing the right setup steps
      const r=storageGet('treg-agent');
      if(r && this.welcomeAgents.concat(this.welcomeMoreAgents).some(a=>a.id===r)) this.welcome.agent=r; },
openInviteChoice(){  // seed the multi-select: ALL pending invites checked by default
      this.inviteErr=''; this.inviteSel={}; this.pendingInvites.forEach(i=>{ this.inviteSel[i.id]=true; });
      this.inviteChoice=true; },
declineInvite(){ this.inviteChoice=false; this.inviteLinkOrg=null;
      if(this.inviteFirstRun){ this.autoTeam(); } },
// first-run: "create my own team instead"; otherwise just close
    async acceptSelectedInvites(){  // accept every checked invite, then drop into the linked (or first) team
      const picked=this.selectedInvites; if(!picked.length) return;
      this.inviteBusy=true; this.inviteErr='';
      const joined=[], failed=[];
      for(const inv of picked){
        try{ const r=await this.api('/invites/'+inv.id+'/accept',{method:'POST'});
          joined.push({inv, r}); this.pendingInvites=this.pendingInvites.filter(i=>i.id!==inv.id); delete this.inviteSel[inv.id]; }
        catch(e){ failed.push(inv.name); }
      }
      try{
        if(!joined.length){  // everything failed → keep the modal open with the error (or fall back on first run)
          this.inviteErr='Could not join '+failed.join(', ')+' — the invite may have been revoked.';
          if(this.inviteFirstRun && !this.pendingInvites.length){ this.inviteChoice=false; this.autoTeam(); }
          return; }
        this.onboarded=true; try{ await this.api('/onboard/skip',{method:'POST'}); }catch(e){}
        await this.loadAll();
        // Enter the team the email link pointed at when it was accepted; otherwise the first accepted.
        const linked=joined.find(j=>j.inv.org_id===this.inviteLinkOrg)||joined[0];
        if(linked.r&&linked.r.org) this.switchOrg({slug:linked.r.org});
        this.inviteChoice=false; this.inviteLinkOrg=null;
        if(this.detail) this.openDetail(this.detail.kind, this.detail.name, true); else this.go('tools');  // accepting while on a shared page = stay on it
        this.orgMsg='You joined '+joined.map(j=>(j.r&&j.r.name)||j.inv.name).join(', ')
          +(failed.length?' (could not join '+failed.join(', ')+')':'')
          +'. Here are the shared tools & skills — call any with no key on your machine.';
      }finally{ this.inviteBusy=false; }
    },
agentIcon(icon){ if(icon.startsWith('/')) return icon;  // bundled under /logos — same mark in both themes
      return 'https://unpkg.com/@lobehub/icons-static-png@latest/'+(this.theme==='dark'?'dark':'light')+'/'+icon+'.png'; },
// For logos that sit ON a .btn.primary: its background is the theme's INVERSE, so the icon
    // variant has to flip too or a dark glyph lands on a dark button.
    agentIconInv(icon){ if(icon.startsWith('/')) return icon;
      return 'https://unpkg.com/@lobehub/icons-static-png@latest/'+(this.theme==='dark'?'light':'dark')+'/'+icon+'.png'; },
async copyStart(text, tag){
      const live=this.ticket('startCopy');
      this.startCopyError=''; this.startCopied='';
      try {
        await navigator.clipboard.writeText(text);
        if(!live()) return;
        this.startCopied=tag;
        setTimeout(()=>{ if(live()) this.startCopied=''; },1400);
      } catch(_) {
        if(!live()) return;
        this.startCopyError='Could not copy. Select the text and copy it manually. For an API key, choose Show key first.';
      }
    },
async openFirstCall(){ if(this.firstCallBusy) return; this.firstCallBusy=true; this.firstCallErr='';
      const org=this.activeOrgId;
      try{ const d=await this.api('/catalog/endpoints/'+FIRST_CALL_TOOL);
        if(this.view!=='start' || this.activeOrgId!==org) return;
        this.openEpTry(d.endpoint||d); this.epTryTab='manual'; this.epTryFirst=true;
        this.track('onboarding_first_call_opened',{from:'start'}); }
      catch(e){ this.firstCallErr=e.status===404 ? 'This server does not offer the example.' : 'The example could not be opened. Try again.'; }
      finally{ this.firstCallBusy=false; } },
// Getting started watches for the team's first sign of life: one GET /orgs/{id}/first-call now, then
// one per pause until a first call shows, bounded, the next pause only after the last read settles.
// Leaving the page or switching teams cancels it; copying the setup line starts a fresh round.
resumeFirstCallPoll(){
      if(document.hidden || this.startWatching || !canPollFirstCall(this)
        || this.elements.firstCallPollBlockedOrg===this.activeOrgId) return;
      this.pollFirstCall(); },
pollFirstCall(){ this.stopFirstCallPoll();
      this.elements.firstCallPollBlockedOrg=null;
      if(!canPollFirstCall(this)) return;
      const orgId=this.activeOrgId;
      const poll={controller:new AbortController(), timer:null};
      this.elements.firstCallPoll=poll; this.startWatching=true;
      const live=()=>this.elements.firstCallPoll===poll && !poll.controller.signal.aborted
        && this.view==='start' && this.activeOrgId===orgId;
      let tries=0;
      const tick=async()=>{
        if(!live()){ if(this.elements.firstCallPoll===poll) this.stopFirstCallPoll(); return; }
        tries++;
        try{
          const s=await this.api('/orgs/'+orgId+'/first-call',{signal:poll.controller.signal, cache:'no-store'});
          if(!live()) return;
          this.startProgress={org_id:orgId, connected:!!s.connected, first_call:s.first_call||null};
          if(s.first_call){ this.stopFirstCallPoll(); return; }
        }catch(e){
          if(!live()) return;
          if([401,403,404].includes(e.status)){
            this.elements.firstCallPollBlockedOrg=orgId;
            this.stopFirstCallPoll(); return;
          }
        }
        if(live() && tries<FIRST_CALL_TRIES) poll.timer=setTimeout(tick,FIRST_CALL_PAUSE_MS);
        else if(this.elements.firstCallPoll===poll) this.stopFirstCallPoll();
      };
      tick(); },
stopFirstCallPoll(){ const poll=this.elements.firstCallPoll; this.elements.firstCallPoll=null; this.startWatching=false;
      if(poll){ clearTimeout(poll.timer); poll.controller.abort(); } }
}
