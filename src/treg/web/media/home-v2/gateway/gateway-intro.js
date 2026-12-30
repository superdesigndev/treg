/* Opening for the 3D gateway, adapted from treg.to's landing (treg repo, src/treg/web/media/landing/gateway-intro.js):
   the model fades in alone at the middle of the screen with its glass layers fanned out, grows, then docks into its
   place in the picture. This page reveals the rest of its hero itself, through onReveal. */
const clamp=v=>Math.max(0,Math.min(1,v));
const smooth=v=>{const t=clamp(v);return t*t*(3-2*t);};
export function introPose(time,index=0){
 // One shared, eased Bezier timeline: grow while travelling, then settle.
 const t=smooth(time/3.6),u=1-t;
 const dock=3*u*u*t*.05+3*u*t*t*.92+t*t*t;
 const scale=.3*u*u*u+3*1.3*u*u*t+3*1.12*u*t*t+t*t*t;
 const settle=1-smooth((time-.35-index*.075)/1.8);
 const pulse=clamp((time-1.2-(5-index)*.13)/.7);
 return {yaw:.36*(1-t),pitch:-.13*(1-t),
  spread:.65*(1-smooth((time-.45)/2.05)),lift:(.19+index*.035)*settle,
  glow:Math.sin(pulse*Math.PI)**2,scale,dock};
}
export function createIntro(host,root,layers,onReveal){
 const html=document.documentElement;
 if(!html.classList.contains('opening-stage')||scrollY>innerHeight*.35){window.tregOpening?.release();return null;}
 let elapsed=0,active=true,revealed=false;
 // The host sits inside a scaled drawing, so the travel is measured on screen and divided by that scale.
 const rect=host.getBoundingClientRect(),k=rect.width/host.offsetWidth||1;
 const dx=(innerWidth*.5-(rect.left+rect.width*.5))/k,dy=(innerHeight*.45-(rect.top+rect.height*.5))/k;
 host.style.opacity='0';host.dataset.intro='running';
 function reveal(){if(revealed)return;revealed=true;onReveal?.();}
 function stop(){
  if(!active)return;active=false;
  host.style.translate='';host.style.opacity='';root.scale.setScalar(1);host.dataset.intro='complete';
  window.removeEventListener('treg:skip-opening',stop);window.removeEventListener('resize',stop);
  reveal();window.tregOpening?.release();
 }
 function update(dt,enabled){
  if(!active)return false;
  if(!enabled||scrollY>innerHeight*.35){stop();return false;}
  elapsed+=dt;if(elapsed>=3.9){stop();return false;}
  host.style.opacity=String(smooth(elapsed/1.2));
  if(elapsed>=2.15)reveal();
  return true;
 }
 function apply(){
  if(!active)return;
  const pose=introPose(elapsed);root.scale.setScalar(pose.scale);
  host.style.translate=`${dx*(1-pose.dock)}px ${dy*(1-pose.dock)}px`;
  root.rotation.y+=pose.yaw;root.rotation.x+=pose.pitch;
  for(const part of root.children)part.position.z+=part.userData.baseZ*pose.spread;
  layers.forEach((layer,i)=>{const p=introPose(elapsed,i);layer.group.position.y+=p.lift;
   layer.group.traverse(o=>{if(o.isMesh)o.material.emissiveIntensity+=p.glow*(o.name==='Jade optical frame'?.7:2.4);});
  });
 }
 window.addEventListener('treg:skip-opening',stop);window.addEventListener('resize',stop);
 return {update,apply,stop};
}
