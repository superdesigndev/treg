// The team's end users, who connected accounts through the team's connect links and act through `X-Treg-End-User`. Read and removed here; links are made by the team's backend.
const enc = encodeURIComponent
export const END_USERS_PAGE = 20

export default {
// The filters are the server's (search, platform, needs attention): one page cannot be filtered
// in the browser without hiding the people on later pages. A newer request wins over a slower one.
// The server pages forward only: `cursors` holds where each page seen so far starts, for Previous.
async loadEndUsers(page=0){ if(!this.authed) return;
      const eu=this.endUsers, seq=(this._endUsersSeq=(this._endUsersSeq||0)+1);
      const params=new URLSearchParams({limit:String(END_USERS_PAGE)});
      if(eu.q.trim()) params.set('q', eu.q.trim());
      if(eu.provider) params.set('provider', eu.provider);
      if(eu.attention) params.set('attention', 'true');
      if(page) params.set('after', eu.cursors[page]);
      eu.loading=true; eu.err='';
      try{
        const out=await this.api('/end-users?'+params.toString());
        if(seq!==this._endUsersSeq) return;
        eu.list=out.end_users; eu.page=page; eu.cursors=[...eu.cursors.slice(0, page+1), out.next];
        eu.confirm=null; eu.open={};  // expanded rows are re-read on demand, never kept from an older list
        eu.next=out.next; eu.total=out.total; eu.loaded=true;
      }catch(e){ if(seq===this._endUsersSeq) eu.err='Could not load your end users: '+(e.detail||e.status); }
      finally{ if(seq===this._endUsersSeq) eu.loading=false; } },
// A team switch: the previous team's end users, open rows and the open dialog must not stay on screen
// (an id like cust_42 may exist in both teams), and its late answers are dropped.
resetEndUsers(){ clearTimeout(this._endUsersTimer);
      this._endUsersSeq=(this._endUsersSeq||0)+1; this._endUsersTeam=(this._endUsersTeam||0)+1;
      Object.assign(this.endUsers, {list:[], page:0, cursors:[null], next:null, total:0, loading:false, loaded:false, err:'', open:{}, confirm:null});
      if(this.orgTab!=='auth') return;
      if(!this.endUsersOn) this.orgTab='members';
      else if(this.view==='orgs') this.loadEndUsers(); },
// Typing waits for a pause before asking the server again.
filterEndUsers(){ clearTimeout(this._endUsersTimer); this._endUsersTimer=setTimeout(()=>this.loadEndUsers(), 250); },
async toggleEndUser(id){ const eu=this.endUsers;
      if(eu.open[id]){ const { [id]:_, ...rest }=eu.open; eu.open=rest; return; }
      const team=this._endUsersTeam;
      try{ const out=await this.api('/end-users/'+enc(id)); if(team!==this._endUsersTeam) return;
        eu.open={...eu.open, [id]:out.connections}; }
      catch(e){ if(team===this._endUsersTeam) eu.err='Could not load '+id+': '+(e.detail||e.status); } },
// `confirm` is what the dialog asks about: {user, provider}, with no provider for the whole end user.
confirmEndUserRemoval(){ const c=this.endUsers.confirm; if(!c) return;
      this.endUsers.confirm=null;
      return c.provider ? this.removeEndUserConnection(c.user.end_user, c.provider) : this.removeEndUser(c.user.end_user); },
async removeEndUser(id){ const eu=this.endUsers; eu.err='';
      const team=this._endUsersTeam;
      try{ await this.api('/end-users/'+enc(id),{method:'DELETE'}); if(team!==this._endUsersTeam) return;
        eu.list=eu.list.filter(e=>e.end_user!==id); eu.total=Math.max(0, eu.total-1);
        const { [id]:_, ...rest }=eu.open; eu.open=rest;
        if(!eu.list.length && eu.total) this.loadEndUsers(Math.max(0, eu.page-1)); }
      catch(e){ if(team===this._endUsersTeam) eu.err='Remove failed: '+(e.detail||e.status); } },
async removeEndUserConnection(id, provider){ const eu=this.endUsers; eu.err='';
      const team=this._endUsersTeam;
      try{ await this.api('/end-users/'+enc(id)+'/connections/'+enc(provider),{method:'DELETE'}); if(team!==this._endUsersTeam) return;
        eu.open={...eu.open, [id]:(eu.open[id]||[]).filter(c=>c.provider!==provider)};
        eu.list=eu.list.map(e=>e.end_user===id ? {...e, providers:e.providers.filter(p=>p!==provider)} : e); }
      catch(e){ if(team===this._endUsersTeam) eu.err='Disconnect failed: '+(e.detail||e.status); } },
async saveEndUserLimits(id, limits){ const team=this._endUsersTeam;
      const out=await this.api('/end-users/'+enc(id)+'/limits',
        {method:'PUT', headers:{'content-type':'application/json'}, body:JSON.stringify(limits)});
      if(team===this._endUsersTeam) this.endUsers.list=this.endUsers.list.map(e=>e.end_user===id ? {...e, limits:out.limits} : e); },
endUserStatus(c){
      if(c.needs_reconnect || c.expiry_state==='expired') return 'Needs reconnect';
      if(c.status==='invalid') return 'Not working';
      if(c.status==='setup_required') return 'Needs setup';  // e.g. no Page chosen yet
      return 'Connected'; }
}
