/* The treg mark in its light cut, as an object: a clear jade glass tile with the two squares of the logo cut through it
   (geometry from assets/logos/treg.svg, 512 units = 2.6 m), standing on a stack of jade glass plates that reach a
   little past the tile, so the glass shows as a rim from the front and as layers from the side. Group and mesh names
   follow treg's gateway model so the same viewer and opening drive it. */
export function createGateway(T){
 const root=new T.Group();root.name='Treg logo tile, cut-out on rings';
 const materials={
  metal:new T.MeshPhysicalMaterial({name:'Glazed white porcelain',color:0xfafaf8,metalness:.3,roughness:.23,clearcoat:1,clearcoatRoughness:.16,transmission:0,ior:1.5,envMapIntensity:.85}),
  chrome:new T.MeshStandardMaterial({name:'Polished edge silver',color:0xf0f2f1,metalness:1,roughness:.12}),
  glass:new T.MeshPhysicalMaterial({name:'Smoke jade glass',color:0x8bbeb0,metalness:0,roughness:.055,transmission:.94,thickness:.16,ior:1.48,attenuationColor:new T.Color(0x1d6250),attenuationDistance:.55,envMapIntensity:1.15,clearcoat:1}),
  face:new T.MeshPhysicalMaterial({name:'Clear jade face',color:0xb9e8d7,metalness:0,roughness:.06,transmission:.96,thickness:.3,ior:1.48,attenuationColor:new T.Color(0x2f8f72),attenuationDistance:.7,envMapIntensity:1.2,clearcoat:1}),
  light:new T.MeshStandardMaterial({name:'Mint light inlay',color:0x8ee8c8,emissive:0x45c597,emissiveIntensity:1.6,metalness:.15,roughness:.23})
 };
 const K=2.6/512,W=2.6,R=112*K,S=140.5*K,SR=20*K,C=74.75*K,G=W+.16,GR=R+.08;
 function rounded(w,r,cx=0,cy=0){const p=new T.Shape(),x=cx-w/2,y=cy-w/2;p.moveTo(x+r,y);p.lineTo(x+w-r,y);p.quadraticCurveTo(x+w,y,x+w,y+r);p.lineTo(x+w,y+w-r);p.quadraticCurveTo(x+w,y+w,x+w-r,y+w);p.lineTo(x+r,y+w);p.quadraticCurveTo(x,y+w,x,y+w-r);p.lineTo(x,y+r);p.quadraticCurveTo(x,y,x+r,y);return p;}
 function slab(shape,depth,bevel){const g=new T.ExtrudeGeometry(shape,{depth,bevelEnabled:true,bevelSegments:8,steps:1,bevelSize:bevel,bevelThickness:bevel,curveSegments:32});g.translate(0,0,-depth/2);return g;}
 function add(name,geometry,material,z,parent=root){const m=new T.Mesh(geometry,material);m.name=name;m.position.z=z;m.userData.baseZ=z;parent.add(m);return m;}
 const front=new T.Group();front.name='01 Front logo face';front.position.z=.45;front.userData.baseZ=.45;root.add(front);
 // The two squares of the logo are cut through the front tile only: glass bonded onto a white core. Cutting each layer
 // separately made the back holes slide out from behind the front ones whenever the tile tilts or the layers lift.
 // Bevels close a hole by their size, so holes are drawn that much larger.
 function cut(shape,b){for(const side of [-1,1])shape.holes.push(rounded(S+2*b,SR+b,side*C,-side*C));return shape;}
 add('Glass logo face',slab(cut(rounded(W-.06,R-.03),.03),.13,.03),materials.face,0,front);
 add('White porcelain core',slab(cut(rounded(W-.03,R-.015),.015),.1,.015),materials.metal,-.16,front);
 // behind it the glass is rings, wide open in the middle, so the page shows through the cut-outs at any angle
 const pane=rounded(G-.024,GR-.012);pane.holes.push(rounded(W-.24,R-.1));
 const plate=slab(pane,.085,.012),ring=rounded(G+.03,GR+.015);ring.holes.push(rounded(G-.04,GR-.02));
 const trim=slab(ring,.014,.004);
 for(let i=0;i<5;i++){
  const layer=new T.Group();layer.name=`Glass cassette ${i+1}`;layer.position.z=.22-i*.15;layer.userData.baseZ=layer.position.z;root.add(layer);
  add('Jade optical frame',plate,materials.glass,0,layer);
  add('Polished outer rim',trim,materials.chrome,.036,layer);
  for(const side of [-1,1]){const l=new T.Mesh(new T.BoxGeometry(.035,.022,.07),materials.light);l.position.set(side*(G/2+.004),-.02,.03);layer.add(l);}
 }
 root.userData={description:'treg mark, light cut: glass face with the two squares cut through, a white core behind the glass and five jade glass rings.',units:'metres'};
 return {root,materials};
}
