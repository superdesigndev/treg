import { watch } from 'vue'
import { TIKTOK_PUBLISH } from '../tiktokPost'
import { ConsoleCall } from './consoleCall'
import { managedHeader, snapshot } from './consoleRequest'

function accessTicket(vm) {
  const endpoint=vm.epTry, method=vm.epTryAuthMethod, org=vm.activeOrgId, generation=vm.orgSequence;
  const ticket=vm.elements.epAccess={};
  return ()=>vm.elements.epAccess===ticket && vm.epTry===endpoint && vm.epTryAuthMethod===method
    && vm.activeOrgId===org && vm.orgSequence===generation;
}

function releaseCall(vm, outcome) {
  vm.elements.epInputs?.();
  vm.elements.epInputs=null;
  vm.elements.epCall?.finish(outcome);
  vm.elements.epCall=null;
}

function discard(vm, outcome) {
  vm.elements.epAttempt?.abort();
  vm.elements.epAttempt=null;
  vm.epTryBusy=false;
  releaseCall(vm,outcome);
}

function clearResult(vm) {
  if(vm.epTryAudioUrl) URL.revokeObjectURL(vm.epTryAudioUrl);
  vm.epTryAudioUrl=''; vm.epTryResp=''; vm.epTryStatus=null; vm.epTryMs=null;
  vm.epTryCost=null; vm.epTryEmpty=false; vm.epTryRecovery=null; vm.epTryConfirm=false; vm.epTryReceipt={};
}

function showResult(vm, call, result) {
  vm.epTryStatus=result.status;
  vm.epTryEmpty=!!result.empty;
  vm.epTryCost=call.pending?null:call.cost;
  vm.epTryReceipt={replay:call.replay, recovered:call.recovered, pending:call.pending, reserved:call.reserved,
    note:result.answer!=null?result.notice:'', download:result.download};
  vm.epTryRecovery=result.answer==null?{message:result.notice, retry:result.uncertain,
    check:result.uncertain && !!call.id, billed:call.onTregKey}:null;
  if(result.answer instanceof Blob){
    const blob=result.answer, type=blob.type.split(';')[0], audio=type.startsWith('audio/');
    vm.epTryReceipt.audio=audio;
    vm.epTryAudioUrl=URL.createObjectURL(blob);
    vm.epTryAudioName=audio?'speech.'+({'audio/mpeg':'mp3','audio/wav':'wav','audio/opus':'opus'}[type]||'audio'):'answer';
    vm.epTryResp=(audio?'Audio':'File')+' ready ('+vm.fmtBytes(blob.size)+')';
  }else vm.epTryResp=result.answer||'';
}

export default {
    openEpTry(e){
      this.closeEpTry();
      this.epTry=e; this.epTryTab=this.isTikTokPost(e)?'manual':'agent';
      this.epTryAccess=null; this.epTryAccessByMethod={}; this.epTryBusy=false;
      this.epTryAuthMethod=e.authorization_method||((e.authorization_methods||[])[0])||'';
      const secs=this.paramSections(e);
      const tr=e.test_request||{};  // the live-verified request — the best possible prefill
      const trq={...(tr.queryParams||{}), ...(tr.pathParams||{}), ...Object.fromEntries(Object.entries(tr.headers||{}).filter(([name])=>!managedHeader(name)))};
      const qp=[];  // query + path params (path placeholders are consumed from query server-side)
      for(const s of secs) if(s.key!=='body') for(const p of s.rows) if(s.key!=='headers'||!managedHeader(p.name))
        qp.push({name:p.name, required:!!p.required, authorization_methods:p.authorization_methods||[],
                 location:s.key==='headers'?'header':s.key,
                 value: trq[p.name]!=null ? this.fmtExample(trq[p.name])
                        : (p.example!=null ? this.fmtExample(p.example) : '')});
      // test_request may carry params the input spec doesn't list — keep them, they made the call work
      for(const [k,v] of Object.entries(trq)) if(!qp.some(p=>p.name===k)) qp.push({name:k, required:false, location:'query', value:this.fmtExample(v)});
      this.epTryParams=qp;
      const bodySec=secs.find(s=>s.key==='body');
      this.epTryBodyType=(bodySec&&bodySec.type)||'json'; this.epTryMultipart=[]; this.epTryFiles={};
      if(this.epTryBodyType==='multipart' && bodySec){
        // A file part is one the verified request sent as a file (`test_request.files`).
        this.epTryMultipart=bodySec.rows.map(p=>({name:p.name,type:p.type||'string',required:!!p.required,file:!!(tr.files||{})[p.name],
          value:tr.body&&tr.body[p.name]!=null?this.fmtExample(tr.body[p.name]):(p.example!=null?this.fmtExample(p.example):'')}));
      }
      let body='';
      if((e.method||'GET')!=='GET' && this.epTryBodyType!=='multipart'){
        if(tr.body!=null){ body=JSON.stringify(tr.body,null,2); }  // verbatim — array-vs-object is ground truth here
        else{
          if(bodySec){ const o={}; for(const p of bodySec.rows) if(p.example!=null||p.required) o[p.name]=p.example!=null?p.example:null;
            body=JSON.stringify(o,null,2); }
        }
      }
      this.epTryBody=body;
      if(e.provider==='fishaudio') this.loadFishVoices(); else this.fishVoices=[];
      // Voice listing has a first-party unified read. The raw /call endpoint stays a faithful Fish
      // relay, while this action selects BYOK or organization-owned platform resources server-side.
      if(e.id==='fishaudio.voices.list') this.epTryAccess={tier:'platform',detail:'Uses your connected Fish Audio account when present; otherwise lists voices owned by this treg team. No BYOK key is required for team voices.'};
      else this.loadEpTryAccessPolicy();
    },
// TikTok's direct post opens straight on its post screen: no tabs, no endpoint id, no JSON.
isTikTokPost(e){ return !!e && e.id===TIKTOK_PUBLISH; },
epTryParamAllowed(p){ return !p.authorization_methods || !p.authorization_methods.length
      || p.authorization_methods.includes(this.epTryAuthMethod); },
async loadEpTryAccessPolicy(){
      const e=this.epTry; if(!e) return;
      const methods=this.epTryAuthMethods;
      if(!methods.length){ this.loadEpTryAccess(); return; }
      const live=accessTicket(this);
      const rows=await Promise.all(methods.map(async m=>{
        try{ return [m, await this.api('/catalog/endpoints/'+e.id+'/access?authorization_method='+encodeURIComponent(m))]; }
        catch(_){ return [m, null]; }
      }));
      if(!live()) return;
      this.epTryAccessByMethod=Object.fromEntries(rows);
      if(!this.epTryBusy && !this.elements.epCall){
        const connected=this.epTryConnectedMethods;
        if(connected.length===1) this.epTryAuthMethod=connected[0];
        else this.epTryAuthMethod=e.authorization_method||methods[0]||'';
      }
      this.epTryAccess=this.epTryAccessByMethod[this.epTryAuthMethod]||null;
    },
loadEpTryAccess(){
      if(!this.epTry) return;
      const live=accessTicket(this);
      if(this.epTryAccessByMethod[this.epTryAuthMethod]){
        this.epTryAccess=this.epTryAccessByMethod[this.epTryAuthMethod]; return;
      }
      const q=this.epTryAuthMethod?'?authorization_method='+encodeURIComponent(this.epTryAuthMethod):'';
      this.epTryAccess=null;
      this.api('/catalog/endpoints/'+this.epTry.id+'/access'+q).then(a=>{
        if(!live()) return;
        this.epTryAccess=a;
        if(this.epTryAuthMethod) this.epTryAccessByMethod={...this.epTryAccessByMethod,[this.epTryAuthMethod]:a};
      }).catch(()=>{});
    },
closeEpTry(){
      discard(this, 'closed');
      clearResult(this);
      this.elements.epAccess=null;
      this.epTry=null; this.epTryFirst=false;
      this.epTryFiles={}; this.epTryMultipart=[]; this.epTryParams=[]; this.epTryBody='';
    },
stopEpTry(){
      if(this.epTryRecovery?.waiting) this.elements.epAttempt?.abort('stopped');
    },
async runEpTry(action='run'){
      const e=this.epTry, first=this.epTryFirst;
      if(!e || this.epTryBusy || this.isTikTokPost(e)) return;
      const resume=action==='retry'||action==='check';
      if(resume && (!this.elements.epCall || !this.epTryRecovery?.[action])) return;
      if(!resume && this.epTryRecovery && !(action==='new' && this.epTryConfirm)) return;
      if(!resume) discard(this,'new');
      this.epTryBusy=true;
      clearResult(this);
      const controller=new AbortController(), org=this.activeOrgId, generation=this.orgSequence;
      this.elements.epAttempt=controller;
      const live=()=>this.elements.epAttempt===controller && this.epTry===e
        && this.activeOrgId===org && this.orgSequence===generation;
      const t0=performance.now();
      try{
        if(e.id==='fishaudio.voices.list'){
          const r=await fetch('/orgs/'+org+'/provider-resources?provider=fishaudio&kind=voice',
            {credentials:'include',headers:this.headers(),signal:controller.signal});
          if(!live()) return;
          const text=await r.text();
          if(!live()) return;
          this.epTryStatus=r.status;
          if(!r.ok) throw new Error(text||('HTTP '+r.status));
          const payload=text?JSON.parse(text):[]; this.epTryResp=JSON.stringify(payload,null,2);
          this.fishVoices=this.fishVoiceRows(payload);
          this.fishVoicesSource=r.headers.get('X-Treg-Resource-Source')||'platform';
          this.fishVoiceNote=this.fishVoicesSource==='byok'
            ?'These voices come from your connected Fish Audio account.'
            :'These voices belong only to this treg team.';
          return;
        }
        if(!resume){
          this.elements.epInputs=watch(()=>[this.epTryParams,this.epTryAuthMethod,this.epTryBody,
            this.epTryBodyType,this.epTryMultipart,this.epTryFiles,e.id,e.method,this.activeOrgId,this.orgSequence],()=>{
            if(this.activeOrgId!==org || this.orgSequence!==generation){ this.closeEpTry(); return; }
            discard(this,'changed');
            clearResult(this);
            this.epTryRecovery={message:'Inputs changed. Check Activity before starting a new call.'};
          },{deep:true,flush:'sync'});
          const request=await snapshot(this);
          if(!live()) return;
          this.elements.epCall=new ConsoleCall(request,(name,props)=>this.track(name,props));
        }
        const call=this.elements.epCall;
        const result=await call.execute(action==='check'?'check':'send',controller,()=>{
          if(live()) this.epTryRecovery={waiting:true};
        });
        if(!live()) return;
        showResult(this,call,result);
        if(!result.uncertain){
          if(first && result.status>=200 && result.status<300 && !this.startWatching) this.pollFirstCall();
          this.loadBilling();
          releaseCall(this,result.answer==null?'unavailable':result.status>=400?'failed':'recovered');
        }
      }catch(err){
        if(!live()) return;
        const call=this.elements.epCall;
        if(call && controller.signal.aborted){
          const timeout=controller.signal.reason==='timeout';
          showResult(this,call,call.interrupted(timeout
            ? 'Waiting timed out. The call may still finish. Check Activity or check again later.'
            : 'Stopped waiting. This does not cancel the original call.'));
          call.finish(controller.signal.reason);
          if(!this.epTryRecovery.retry) releaseCall(this,'unavailable');
        }else{
          this.epTryResp=e.id==='fishaudio.voices.list'?'Request failed: '+err:'Could not prepare this request.';
          this.epTryStatus=0;
          releaseCall(this,'failed');
        }
      }finally{
        if(live()){
          this.epTryMs=Math.round(performance.now()-t0);
          this.epTryBusy=false;
          this.elements.epAttempt=null;
          if(first) this.track('onboarding_first_call_run',{status:this.epTryStatus});
        }
      }
    },
async runTry(){ this.trying=true; const t0=performance.now();
      try{ const opts={method:this.tryMethod, credentials:'include', headers:{...this.headers()}};
        if(this.tryMethod!=='GET' && (this.tryBody||'').trim()){ opts.body=this.tryBody; opts.headers['content-type']='application/json'; }  // send the body for POST/PUT/DELETE
        const r=await fetch(`/call/${this.tryTool.name}/${this.tryPath}`,opts);
        this.tryStatus=r.status; this.tryMs=Math.round(performance.now()-t0); const txt=await r.text();
        if(!txt){ this.tryResp='(empty response body - status '+r.status+')'; }  // e.g. a 404 with no body left the box blank
        else { try{ this.tryResp=JSON.stringify(JSON.parse(txt),null,2); }catch(_){ this.tryResp=txt.slice(0,4000); } }
      }catch(e){ this.tryResp='Request failed: '+e; this.tryStatus=0; this.tryMs=Math.round(performance.now()-t0); } finally{ this.trying=false; } }
}
