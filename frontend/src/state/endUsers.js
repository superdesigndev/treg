// The team's end users: its own customers, who connected accounts through the team's connect links
// and act through `X-Treg-End-User`. Read and removed here; links are made by the team's backend.
const enc = encodeURIComponent

export default {
// The filters are the server's (search, platform, needs attention): a page of 50 cannot be filtered
// in the browser without hiding the customers on later pages. A newer request wins over a slower one.
async loadEndUsers(more){ if(!this.authed) return;
      const eu=this.endUsers, seq=(this._endUsersSeq=(this._endUsersSeq||0)+1);
      const params=new URLSearchParams({limit:'50'});
      if(eu.q.trim()) params.set('q', eu.q.trim());
      if(eu.provider) params.set('provider', eu.provider);
      if(eu.attention) params.set('attention', 'true');
      if(more && eu.next) params.set('after', eu.next);
      eu.loading=true; eu.err='';
      try{
        const out=await this.api('/end-users?'+params.toString());
        if(seq!==this._endUsersSeq) return;
        eu.list=more ? [...eu.list, ...out.end_users] : out.end_users;
        if(!more) eu.open={};  // expanded rows are re-read on demand, never kept from an older list
        eu.next=out.next; eu.total=out.total; eu.loaded=true;
      }catch(e){ if(seq===this._endUsersSeq) eu.err='Could not load your customers: '+(e.detail||e.status); }
      finally{ if(seq===this._endUsersSeq) eu.loading=false; } },
// A team switch: the previous team's customers, open rows and armed removes must not stay on screen
// (an id like cust_42 may exist in both teams), and its late answers are dropped.
resetEndUsers(){ clearTimeout(this._endUsersTimer);
      this._endUsersSeq=(this._endUsersSeq||0)+1; this._endUsersTeam=(this._endUsersTeam||0)+1;
      Object.assign(this.endUsers, {list:[], next:null, total:0, loading:false, loaded:false, err:'', open:{}, confirm:null});
      if(this.view==='customers') this.loadEndUsers(); },
// Typing waits for a pause before asking the server again.
filterEndUsers(){ clearTimeout(this._endUsersTimer); this._endUsersTimer=setTimeout(()=>this.loadEndUsers(), 250); },
async toggleEndUser(id){ const eu=this.endUsers;
      if(eu.open[id]){ const { [id]:_, ...rest }=eu.open; eu.open=rest; return; }
      const team=this._endUsersTeam;
      try{ const out=await this.api('/end-users/'+enc(id)); if(team!==this._endUsersTeam) return;
        eu.open={...eu.open, [id]:out.connections}; }
      catch(e){ if(team===this._endUsersTeam) eu.err='Could not load '+id+': '+(e.detail||e.status); } },
// Two clicks, as every other delete on the dashboard: the first arms, the second removes.
async removeEndUser(id){ const eu=this.endUsers;
      if(eu.confirm!==id){ eu.confirm=id; return; } eu.confirm=null; eu.err='';
      const team=this._endUsersTeam;
      try{ await this.api('/end-users/'+enc(id),{method:'DELETE'}); if(team!==this._endUsersTeam) return;
        eu.list=eu.list.filter(e=>e.end_user!==id); eu.total=Math.max(0, eu.total-1);
        const { [id]:_, ...rest }=eu.open; eu.open=rest; }
      catch(e){ if(team===this._endUsersTeam) eu.err='Remove failed: '+(e.detail||e.status); } },
async removeEndUserConnection(id, provider){ const eu=this.endUsers, key=id+'/'+provider;
      if(eu.confirm!==key){ eu.confirm=key; return; } eu.confirm=null; eu.err='';
      const team=this._endUsersTeam;
      try{ await this.api('/end-users/'+enc(id)+'/connections/'+enc(provider),{method:'DELETE'}); if(team!==this._endUsersTeam) return;
        eu.open={...eu.open, [id]:(eu.open[id]||[]).filter(c=>c.provider!==provider)};
        eu.list=eu.list.map(e=>e.end_user===id ? {...e, providers:e.providers.filter(p=>p!==provider)} : e); }
      catch(e){ if(team===this._endUsersTeam) eu.err='Remove failed: '+(e.detail||e.status); } },
endUserStatus(c){
      if(c.needs_reconnect || c.expiry_state==='expired') return 'Needs reconnect';
      if(c.status==='invalid') return 'Not working';
      if(c.status==='setup_required') return 'Needs setup';  // e.g. no Page chosen yet
      return 'Connected'; }
}
