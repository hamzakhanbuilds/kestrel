import * as THREE from 'three';
import {RoomEnvironment} from 'three/addons/environments/RoomEnvironment.js';
import {mergeGeometries} from 'three/addons/utils/BufferGeometryUtils.js';

// Everything on screen is a function of the playhead t (0 to 25 s), so the timeline scrubs both ways.
const DUR = 25, $ = id => document.getElementById(id);
const clamp = (x, a = 0, b = 1) => Math.min(b, Math.max(a, x));
const mix = (a, b, t) => a + (b - a) * t;
const ease = t => t * t * (3 - 2 * t);
const hash = n => { const s = Math.sin(n * 127.1 + 311.7) * 43758.5453; return s - Math.floor(s); };
const V = (x, y, z) => new THREE.Vector3(x, y, z);
const still = matchMedia('(prefers-reduced-motion: reduce)').matches;

/* ---------- timeline ---------- */
const TR = {
  py:    [[0,-6],[2.6,0],[22,0],[22.7,.7],[23.3,-.6],[25,-9]],
  flap:  [[0,1],[2.2,1],[3,.3],[21.8,.3],[22.5,1],[23,0]],
  fold:  [[3,0],[4.1,.55],[9.2,.55],[10,0],[12.3,0],[13.1,.2],[14.9,.2],[15.8,0],[22.6,0],[23.4,1]],
  pitch: [[0,.15],[2.6,0],[22,0],[22.7,-.25],[23.5,1.1]],
  dist:  [[0,19],[2.7,18.5],[3.4,18.5],[4.3,7.6],[5.5,7.6],[6.4,8.4],[7.2,8.4],[8.1,13.5],[9.4,13.5],[10.3,16.5],[12.2,16.5],[13.1,17],[14.9,17],[15.9,23],[20.3,23],[21.2,18.5],[25,18.5]],
  az:    [[0,.5],[2.7,0],[3.4,0],[4.3,-.5],[5.6,.35],[6.5,.62],[7.3,.62],[8.2,-.55],[9.4,-.3],[10.3,.18],[12.2,.3],[13.1,-.35],[14.9,.1],[15.9,0],[22,0],[23,-.45],[25,-.45]],
  turn:  [[15.9,0],[20.4,5.76],[21.4,6.2832],[25,6.2832]],
  el:    [[0,.12],[3.4,.04],[4.3,.02],[5.6,.3],[7.2,.3],[8.2,.08],[10.3,.04],[13.1,-.12],[15.9,.14],[21.2,.06],[25,.06]],
  ty:    [[0,-.2],[2.7,-.35],[3.4,-.35],[4.3,1.55],[5.6,1.75],[6.5,1.95],[7.2,1.95],[8.2,-.1],[9.4,-.1],[10.3,.15],[12.2,.15],[13.1,-.85],[14.9,-.85],[15.9,0],[20.4,0],[21.2,-.35],[25,-.35]],
  tx:    [[9.4,0],[10.3,1.9],[12.2,1.9],[13.1,0]],
  tz:    [[3.4,0],[4.3,.5],[7.2,.5],[8.1,0]],
  eye:   [[3.5,0],[4.4,1],[5.3,1],[5.9,0],[15.9,0],[16.9,.8],[19.4,.8],[20.5,0]],
  mind:  [[5.8,0],[6.6,1],[7.2,1],[7.8,0],[15.9,0],[16.9,1],[19.4,1],[20.5,0]],
  shell: [[7.4,0],[8.2,1],[9.1,1],[9.9,0],[15.9,0],[16.9,.7],[19.4,.7],[20.5,0]],
  core:  [[8,0],[8.7,1],[9.2,1],[9.8,0],[15.9,0],[16.9,.8],[19.4,.8],[20.5,0]],
  apart: [[10.1,0],[11,1],[11.9,1],[12.6,0]],
  talon: [[12.9,0],[13.8,1],[14.8,1],[15.5,0]],
  expl:  [[15.9,0],[17.3,1],[19.2,1],[20.6,0]],
};
const sample = (k, t) => {
  if (t <= k[0][0]) return k[0][1];
  for (let i = 1; i < k.length; i++) if (t <= k[i][0]) {
    const a = k[i - 1], b = k[i];
    return b[0] === a[0] ? b[1] : mix(a[1], b[1], ease((t - a[0]) / (b[0] - a[0])));
  }
  return k[k.length - 1][1];
};
const SECT = [
  {t:0,    m:'CLIMBING',   s:'FINDING A PLACE TO WATCH',      st:'CLIMBING',  log:'PAPER · DESK ON',           iso:'HERO', b:'HERO', w:'KESTREL', load:.18},
  {t:2.6,  m:'WATCHING',   s:'HOLDS STILL · LOOKS EVERY 10 MIN', st:'WATCHING', log:'READING PRICES',          iso:'HERO', b:'HERO', w:'HOVER',   load:.2},
  {t:3.3,  m:'THE AI LOOKS', s:'EYES OPEN ON YOUR MARKETS',   st:'LOOKING',   log:'STEP · THE AI LOOKS',       iso:'EYES', b:'EYES', w:'LOOK',    load:.24, sub:0, lab:'eye'},
  {t:5.7,  m:'IT PROPOSES', s:'REASON · ENTRY · STOP · TARGET', st:'PROPOSING', log:'BUY IDEA · BTC/USDT',     iso:'MIND', b:'MIND', w:'PROPOSE', load:.36, sub:1, lab:'mind'},
  {t:7.5,  m:'RISK CHECK', s:'SIZED BY THE ENGINE, OR VETOED', st:'CHECKING',  log:'RISK ENGINE · APPROVED',    iso:'RISK CORE', b:'RISK CORE', w:'CHECK', load:.55, sub:2, lab:'core'},
  {t:9.9,  m:'HARD STOPS', s:'2% A DAY · 1% A TRADE · 3 LOSSES', st:'LIMITS',  log:'LIMITS HOLD',              iso:'WING', b:'WING', w:'STOPS',   load:.8,  sub:3, lab:'wing'},
  {t:12.7, m:'ORDER IN',   s:'PAPER ORDER · STOP AND TARGET SET', st:'ORDERING', log:'PAPER BUY · 64,200',     iso:'TALONS', b:'TALONS', w:'ORDER', load:.48, sub:4, lab:'talon'},
  {t:15.8, m:'NOTHING HIDDEN', s:'EVERY STEP GOES IN THE JOURNAL', st:'JOURNAL', log:'SAVED · REASON AND MODEL', iso:'ALL', w:'JOURNAL', load:.3, sub:5, lab:'all', on:['LABELS']},
  {t:19.3, m:'REASSEMBLY', s:'LESSON KEPT FOR NEXT TIME',     st:'LEARNING',  log:'LESSON · DO NOT CHASE',     iso:'ALL', w:'LEARN', load:.22, sub:5},
  {t:21,   m:'WATCHING',   s:'THE AI CANNOT ARM REAL MONEY',  st:'WATCHING',  log:'A PERSON ARMS LIVE, NOT THE AI', iso:'HERO', b:'HERO', w:'HOVER', load:.18},
  {t:22,   m:'STRIKE',     s:'ONLY INSIDE THE RULES',         st:'STRIKING',  log:'NEXT IDEA',                 iso:'HERO', b:'HERO', w:'STRIKE', load:.4},
];
const secAt = t => { let s = SECT[0]; for (const x of SECT) if (t >= x.t) s = x; return s; };

/* ---------- renderer ---------- */
const canvas = $('gl');
let renderer;
try { renderer = new THREE.WebGLRenderer({canvas, antialias:true, alpha:true, powerPreference:'high-performance'}); }
catch (e) { $('fallback').hidden = false; throw e; }
renderer.setClearColor(0, 0);
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.toneMapping = THREE.NeutralToneMapping;
renderer.toneMappingExposure = 1.05;
renderer.shadowMap.enabled = true;
renderer.shadowMap.type = THREE.PCFSoftShadowMap;
const scene = new THREE.Scene();
const pmrem = new THREE.PMREMGenerator(renderer);
scene.environment = pmrem.fromScene(new RoomEnvironment(), .04).texture;
scene.environmentIntensity = .7;
const camera = new THREE.PerspectiveCamera(26, 1, .1, 140);
const key = new THREE.DirectionalLight(0xfff0d0, 2.6);
key.position.set(5, 11, 8);
key.castShadow = true;
key.shadow.mapSize.set(2048, 2048);
Object.assign(key.shadow.camera, {left:-8, right:8, top:8, bottom:-8, near:1, far:40});
key.shadow.bias = -.0006; key.shadow.normalBias = .02;
scene.add(key, key.target);
const rim = new THREE.DirectionalLight(0xffb347, 1.8); rim.position.set(-7, 3, -6); scene.add(rim);
const fill = new THREE.DirectionalLight(0xfde7bd, .6); fill.position.set(-6, -3, 6); scene.add(fill);

/* ---------- materials ---------- */
const phys = o => new THREE.MeshPhysicalMaterial(o);
const std = o => new THREE.MeshStandardMaterial(o);
const ivory = phys({color:0xf1e3c2, roughness:.36, clearcoat:.7, clearcoatRoughness:.25});
const rufous = phys({color:0xb26a26, roughness:.34, metalness:.55, clearcoat:.5});
const gold = phys({color:0xf0b445, roughness:.26, metalness:.75, clearcoat:.5, emissive:0x8a5200, emissiveIntensity:.18});
const dark = std({color:0x191209, roughness:.36, metalness:.7});
const bronze = std({color:0x9c8257, roughness:.3, metalness:.9});
const slate = phys({color:0x6c6a68, roughness:.34, metalness:.6, clearcoat:.6});
const glass = phys({color:0xffe9bd, roughness:.06, transparent:true, opacity:.2, depthWrite:false, side:THREE.DoubleSide, envMapIntensity:1.5});
glass.onBeforeCompile = s => {
  s.fragmentShader = s.fragmentShader.replace('#include <opaque_fragment>',
    'float fr=pow(1.-abs(dot(normalize(vViewPosition),normal)),2.2);diffuseColor.a=mix(.1,.72,fr);outgoingLight+=vec3(.9,.65,.22)*fr*.35;\n#include <opaque_fragment>');
};
const shadowed = m => { m.castShadow = true; m.receiveShadow = true; return m; };
const mesh = (g, m, parent, x = 0, y = 0, z = 0) => { const o = shadowed(new THREE.Mesh(g, m)); o.position.set(x, y, z); parent.add(o); return o; };
const group = (parent, x = 0, y = 0, z = 0) => { const o = new THREE.Group(); o.position.set(x, y, z); parent.add(o); return o; };
const merge = l => mergeGeometries(l.map(g => g.index ? g.toNonIndexed() : g));
const lathe = (pts, seg = 40) => new THREE.LatheGeometry(pts.map(p => new THREE.Vector2(...p)), seg);
const torus = (r, tube, seg = 56) => new THREE.TorusGeometry(r, tube, 8, seg);
const flat = g => g.rotateX(Math.PI / 2);
const gearShape = (r0, r1, hole, teeth) => {
  const s = new THREE.Shape(), n = teeth * 4;
  for (let i = 0; i <= n; i++) { const a = i / n * Math.PI * 2, r = (i % 4 < 2) ? r1 : r0; i ? s.lineTo(Math.cos(a) * r, Math.sin(a) * r) : s.moveTo(Math.cos(a) * r, Math.sin(a) * r); }
  const h = new THREE.Path(); h.absarc(0, 0, hole, 0, Math.PI * 2, true); s.holes.push(h); return s;
};

const bird = group(scene);
const anchors = {};
const anchor = (name, parent, x = 0, y = 0, z = 0) => { anchors[name] = group(parent, x, y, z); };

/* ---------- body: six shell petals hinged at the hips, around the risk core ---------- */
const body = group(bird); body.rotation.x = .28; body.scale.set(.86, 1, .86);
// radius of the torso by height, hips to shoulders
const PROF = [[.16,-1.35],[.42,-1.12],[.66,-.7],[.79,-.2],[.8,.2],[.68,.62],[.44,.92],[.3,1.04]];
const radiusAt = y => { for (let i = 1; i < PROF.length; i++) if (y <= PROF[i][1]) { const a = PROF[i - 1], b = PROF[i]; return mix(a[0], b[0], (y - a[1]) / (b[1] - a[1])); } return PROF.at(-1)[0]; };
const onBody = (y, phi, off = 0) => V(Math.sin(phi) * (radiusAt(y) + off), y, Math.cos(phi) * (radiusAt(y) + off));
const band = (a, b, y0, y1, off) => new THREE.LatheGeometry(Array.from({length:14}, (_, i) => { const y = mix(y0, y1, i / 13); return new THREE.Vector2(radiusAt(y) + off, y); }), Math.max(2, Math.round((b - a) * 16)), a, b - a);
const petals = [];
const spotG = new THREE.SphereGeometry(.026, 8, 6).scale(.8, 1.5, .5);
for (let i = 0; i < 6; i++) {
  const w = Math.PI / 3, mid = i * w, a = mid - w / 2 + .025, b = mid + w / 2 - .025, hinge = onBody(-1.12, mid);
  const piv = group(body, hinge.x, hinge.y, hinge.z), box = group(piv, -hinge.x, -hinge.y, -hinge.z);
  const front = i === 0 || i === 1 || i === 5, skin = front ? ivory : rufous;
  mesh(band(a, b, -1.12, -.45, .01), skin, box);
  mesh(band(a, a + .12, -.45, .92, .012), skin, box); mesh(band(b - .12, b, -.45, .92, .012), skin, box);
  mesh(band(a, b, .5, .92, .012), skin, box);
  const pane = mesh(band(a + .12, b - .12, -.45, .5, 0), glass, box); pane.castShadow = false; pane.renderOrder = 5;
  mesh(band(a, b, -.47, -.43, .03), gold, box); mesh(band(a, b, .48, .52, .03), gold, box);
  const spots = [];
  for (let r = 0; r < 4; r++) for (let k = 0; k < 4; k++) {
    const y = front ? (r < 2 ? -1 + r * .25 : .6 + (r - 2) * .18) : -1 + r * .14, phi = mix(a + .14, b - .14, (k + (r % 2) * .5) / 3.5);
    const g = spotG.clone().rotateY(phi), p = onBody(y, phi, .03); spots.push(g.translate(p.x, p.y, p.z));
  }
  box.add(new THREE.Mesh(merge(spots), dark));
  petals.push({piv, mid, tan:V(Math.cos(mid), 0, -Math.sin(mid)), rad:V(Math.sin(mid), 0, Math.cos(mid)), home:hinge.clone(), box});
}
anchor('petal', petals[1].box, ...onBody(.1, Math.PI / 3, .05).toArray());
const chassis = group(body);
{
  mesh(new THREE.CylinderGeometry(.09, .09, 2.1, 12), dark, chassis, 0, -.15, -.3);
  for (const y of [-.8, .55]) mesh(flat(torus(radiusAt(y) * .86, .035)), dark, chassis, 0, y, 0);
  mesh(flat(torus(radiusAt(-1.05) * .95, .022)), gold, chassis, 0, -1.05, 0);
  mesh(flat(torus(radiusAt(.8) * .9, .022)), gold, chassis, 0, .8, 0);
}
/* the Risk Engine: a geared pump with seven pistons */
const core = group(body, 0, -.1, 0), coreSpin = group(core), pistons = [];
{
  mesh(lathe([[.001,-.5],[.26,-.5],[.3,-.42],[.3,-.2],[.4,-.16],[.4,-.08],[.27,-.04],[.27,.3],[.32,.34],[.32,.42],[.2,.5],[.001,.52]]), dark, core);
  for (let i = 0; i < 6; i++) mesh(flat(torus(.29, .016, 40)), gold, core, 0, .01 + i * .05, 0);
  mesh(new THREE.ExtrudeGeometry(gearShape(.44, .52, .32, 20), {depth:.06, bevelEnabled:false}).rotateX(Math.PI / 2), gold, coreSpin, 0, -.1, 0);
  for (let i = 0; i < 7; i++) {
    const a = i / 7 * Math.PI * 2, o = group(coreSpin, Math.cos(a) * .38, .08, Math.sin(a) * .38);
    mesh(new THREE.CylinderGeometry(.032, .032, .26, 10), bronze, o); mesh(new THREE.CylinderGeometry(.052, .052, .045, 12), ivory, o, 0, .15, 0); pistons.push(o);
  }
  for (let i = 0; i < 16; i++) { const a = i / 16 * Math.PI * 2, f = mesh(new THREE.BoxGeometry(.11, .18, .012), bronze, coreSpin, Math.cos(a) * .36, -.34, Math.sin(a) * .36); f.rotation.y = -a; }
}
anchor('core', core, .42, .2, .15); anchor('gear', core, -.45, -.1, .15);

/* ---------- head: eyes, moustache stripe, hooked beak, and the trade mind under the crown ---------- */
const head = group(bird, 0, 1.5, .42); head.scale.set(.93, .9, .98);
const skull = group(head), crown = group(head), eyes = [];
{
  const shell = (p0, p1, t0, t1, m, parent) => { const o = mesh(new THREE.SphereGeometry(.56, 40, 24, p0, p1, t0, t1), m, parent); o.material.side = THREE.DoubleSide; return o; };
  shell(0, Math.PI * 2, Math.PI * .28, Math.PI * .72, slate, skull);
  shell(0, Math.PI * 2, 0, Math.PI * .28, slate, crown);
  mesh(flat(torus(.432, .022)), gold, crown, 0, .358, 0);
  mesh(flat(torus(.4, .05)), dark, head, 0, -.46, 0);
  // the face: an ivory cheek and the dark moustache stripe every kestrel has
  for (const s of [-1, 1]) {
    const cheek = mesh(new THREE.SphereGeometry(.27, 28, 18), ivory, skull, s * .24, -.2, .34); cheek.scale.set(.85, .8, .6);
    const stripe = mesh(new THREE.CapsuleGeometry(.055, .34, 6, 12), dark, skull, s * .24, -.2, .52); stripe.rotation.z = -s * .22;
  }
  const beakRoot = group(skull, 0, -.04, .5); beakRoot.scale.setScalar(1.3);
  const hook = new THREE.CatmullRomCurve3([V(0, 0, 0), V(0, -.01, .2), V(0, -.1, .32), V(0, -.25, .33)]);
  const tube = (from, to, m) => {
    const steps = 20, sides = 16, pos = [], idx = [];
    const frames = hook.computeFrenetFrames(steps, false);
    for (let i = 0; i <= steps; i++) {
      const u = mix(from, to, i / steps), c = hook.getPointAt(u), r = .15 * (1 - u) ** .7 + .002, j = Math.round(u * steps);
      for (let k = 0; k <= sides; k++) { const a = k / sides * Math.PI * 2, n = frames.normals[j], bn = frames.binormals[j]; pos.push(c.x + r * (Math.cos(a) * n.x + Math.sin(a) * bn.x), c.y + r * (Math.cos(a) * n.y + Math.sin(a) * bn.y), c.z + r * (Math.cos(a) * n.z + Math.sin(a) * bn.z)); }
    }
    for (let i = 0; i < steps; i++) for (let k = 0; k < sides; k++) { const p = i * (sides + 1) + k; idx.push(p, p + sides + 1, p + 1, p + 1, p + sides + 1, p + sides + 2); }
    const g = new THREE.BufferGeometry(); g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3)); g.setIndex(idx); g.computeVertexNormals();
    const o = mesh(g, m, beakRoot); o.material.side = THREE.DoubleSide;
  };
  tube(0, .55, gold); tube(.55, 1, dark);
  const lensMat = phys({color:0x0b0602, roughness:.04, metalness:.3, clearcoat:1, envMapIntensity:2.4});
  for (const s of [-1, 1]) {
    const eye = group(head, s * .3, .07, .42); eye.rotation.y = s * .48; eye.scale.setScalar(.8);
    const housing = group(eye), ring = group(eye), lens = group(eye), iris = [];
    mesh(new THREE.CylinderGeometry(.19, .22, .22, 32).rotateX(Math.PI / 2), dark, housing);
    mesh(new THREE.ExtrudeGeometry(gearShape(.2, .235, .16, 18), {depth:.045, bevelEnabled:false}), gold, ring);
    mesh(torus(.165, .014, 40), ivory, ring, 0, 0, .055);
    const blade = new THREE.Shape(); blade.moveTo(0, 0); blade.lineTo(.11, -.028); blade.quadraticCurveTo(.165, .055, .066, .12); blade.lineTo(0, 0);
    const bg = new THREE.ExtrudeGeometry(blade, {depth:.006, bevelEnabled:false});
    for (let i = 0; i < 8; i++) { const a = i / 8 * Math.PI * 2, p = mesh(bg, bronze, housing, Math.cos(a) * .14, Math.sin(a) * .14, .115); p.rotation.z = a + 1.9; iris.push(p); }
    mesh(new THREE.CylinderGeometry(.11, .125, .08, 32).rotateX(Math.PI / 2), dark, lens);
    mesh(new THREE.SphereGeometry(.105, 32, 20, 0, Math.PI * 2, 0, Math.PI / 2).rotateX(Math.PI / 2).scale(1, 1, .7), lensMat, lens, 0, 0, .03);
    mesh(torus(.11, .011, 40), gold, lens, 0, 0, .045);
    const glint = new THREE.Mesh(new THREE.SphereGeometry(.018, 10, 8), new THREE.MeshBasicMaterial({color:0xffe2a8})); glint.position.set(.035, .04, .11); lens.add(glint);
    eyes.push({eye, housing, ring, lens, iris, s});
  }
}
anchor('eyeLens', eyes[1].lens, .06, -.02, .1); anchor('eyeIris', eyes[0].housing, -.05, -.08, .14); anchor('eyeRing', eyes[1].ring, .12, .18, .05);
const mind = group(head, 0, .12, 0), orbits = [];
const brainCore = mesh(new THREE.IcosahedronGeometry(.17, 1), new THREE.MeshBasicMaterial({color:0xffc861, wireframe:true}), mind, 0, .06, 0);
mesh(new THREE.IcosahedronGeometry(.08, 0), gold, brainCore);
mesh(new THREE.CylinderGeometry(.34, .34, .05, 32), dark, mind, 0, -.18, 0);
for (let i = 0; i < 12; i++) { const a = i / 12 * Math.PI * 2; mesh(new THREE.BoxGeometry(.07, .05, .07), i % 3 ? bronze : gold, mind, Math.cos(a) * .25, -.13, Math.sin(a) * .25); }
for (let i = 0; i < 3; i++) { const o = group(mind, 0, .06, 0); mesh(torus(.25 + i * .055, .006, 64), gold, o); orbits.push(o); }
anchor('brain', mind, .2, .12, 0); anchor('chip', mind, -.28, -.13, .1);

/* ---------- wings and tail: every feather is an instance, posed by walking the wing bones ---------- */
const featherShape = (x0, x1) => { // the slice of a feather between lengths x0 and x1; length runs down -y from 0 to 1
  const half = u => .5 * Math.sin(Math.PI * clamp(.08 + u * .9)) ** .55 * (1 - .25 * u);
  const s = new THREE.Shape(), n = 10;
  for (let i = 0; i <= n; i++) { const u = mix(x0, x1, i / n); i ? s.lineTo(half(u), -u) : s.moveTo(half(u), -u); }
  for (let i = n; i >= 0; i--) { const u = mix(x0, x1, i / n); s.lineTo(-half(u), -u); }
  return new THREE.ExtrudeGeometry(s, {depth:.022, bevelEnabled:false});
};
const barsG = merge([.3, .47, .64].map(u => new THREE.BoxGeometry(.6, .025, .008).translate(0, -u, .028)));
const F = {vane:featherShape(0, .72), tip:featherShape(.72, 1), quill:new THREE.BoxGeometry(.075, .86, .02).translate(0, -.43, .03), bars:barsG};
const wingSpec = [ // [bone 0-2, count, length from, length to, width, row]
  [0, 7, .85, 1.0, .27, 0], [1, 12, 1.15, 1.25, .24, 0], [2, 11, 1.35, 1.7, .22, 0],
  [0, 6, .5, .55, .25, 1], [1, 11, .62, .66, .22, 1], [2, 8, .66, .75, .2, 1],
  [0, 6, .3, .3, .2, 2], [1, 10, .34, .34, .18, 2], [2, 6, .34, .34, .17, 2],
];
const PER_WING = wingSpec.reduce((n, r) => n + r[1], 0), TAIL = 12, TOTAL = PER_WING * 2 + TAIL;
const inst = (g, m) => { const x = new THREE.InstancedMesh(g, m, TOTAL); x.frustumCulled = false; x.castShadow = x.receiveShadow = true; x.instanceMatrix.setUsage(THREE.DynamicDrawUsage); bird.add(x); return x; };
const P = {vane:inst(F.vane, rufous), tip:inst(F.tip, dark), quill:inst(F.quill, gold), bars:inst(F.bars, dark)};
const BONE = [1.0, 1.15, .9];
const bones = [-1, 1].map(s => ({s, seg:BONE.map((L, i) => {
  const g = group(bird);
  mesh(new THREE.CapsuleGeometry(.105 - i * .018, L * .82, 6, 16).rotateZ(Math.PI / 2), i === 1 ? bronze : dark, g);
  for (const x of [-.3, 0, .3]) mesh(new THREE.TorusGeometry(.115 - i * .018, .018, 8, 24).rotateY(Math.PI / 2), gold, g, x * L, 0, 0);
  mesh(new THREE.SphereGeometry(.13 - i * .02, 18, 14), gold, g, -L / 2 * s, 0, 0);
  return g;
})}));
anchor('wingBone', bones[1].seg[1], 0, .12, .1);
const wingTip = group(bird), wingMid = group(bird), tailMark = group(bird);
anchors.wingTip = wingTip; anchors.wingMid = wingMid; anchors.tail = tailMark;
const _m = new THREE.Matrix4(), _q = new THREE.Quaternion(), _q2 = new THREE.Quaternion(), _p = V(0, 0, 0), _s = V(1, 1, 1);
const Z = V(0, 0, 1), Y = V(0, 1, 0), X = V(1, 0, 0);
function setFeather(i, x, y, z, ang, len, wid, roll) {
  _q.setFromAxisAngle(Z, ang); _q2.setFromAxisAngle(Y, roll); _q.multiply(_q2);
  _m.compose(_p.set(x, y, z), _q, _s.set(wid, len, 1));
  for (const k in P) P[k].setMatrixAt(i, _m);
}
function poseWings(S, t) {
  let i = 0;
  const beat = Math.sin(t * 9) * S.flap, lag = Math.sin(t * 9 - 1.1) * S.flap, breathe = Math.sin(t * 1.4) * .025;
  for (const wing of bones) {
    const s = wing.s, apart = s > 0 ? S.apart : 0, e = S.expl, f = S.fold;
    // bone angles measured from +x, then mirrored for the left wing
    const ang = [
      mix(.55 + beat * .42 + breathe, -1.0, f),
      mix(.12 + lag * .5 + breathe, -1.75, f),
      mix(-.12 + lag * .62, -1.35, f),
    ].map(a => mix(a, .06, apart));
    let jx = .55, jy = .5;
    const joints = BONE.map((L, k) => {
      const a = ang[k], start = [jx, jy], gap = apart * .45 + e * .55;
      jx += Math.cos(a) * (L + gap); jy += Math.sin(a) * (L + gap);
      const bone = wing.seg[k];
      bone.position.set(s * (start[0] + Math.cos(a) * (L / 2 + gap * .5) + e * .25), start[1] + Math.sin(a) * (L / 2 + gap * .5), -.12);
      bone.rotation.z = s > 0 ? a : -a;
      return {start, a, L:L + gap};
    });
    for (const [k, n, l0, l1, wid, row] of wingSpec) {
      const {start, a, L} = joints[k];
      for (let j = 0; j < n; j++, i++) {
        const u = (j + .5) / n, h = hash(i * 3 + 1);
        const bx = start[0] + Math.cos(a) * L * u, by = start[1] + Math.sin(a) * L * u;
        // feathers hang below the bone; the last bone fans them out into fingers
        let dir = a - Math.PI / 2 + (k === 2 ? (row ? .5 * u : u ** 1.6 * 1.45) : .06 * u);
        dir = mix(dir, -Math.PI / 2 - .12, f * .75) + Math.sin(t * 2.2 + i) * .012;
        const len = mix(l0, l1, k === 2 && !row ? Math.sin(u * 2.2) : u) * (1 - f * .12);
        const out = e * (.35 + h * 1.1) + apart * (.55 + row * .5);
        const x = bx + Math.cos(dir) * out, y = by + Math.sin(dir) * out;
        const z = -.2 + row * .09 + (row ? .02 : 0) + j * .0035 + apart * row * .3 + e * (h - .5) * 1.2;
        const wide = k === 2 && !row ? wid * (1 - u * .3) : wid;
        // our feather points down -y, so turn it to the direction, mirrored on the left
        const zr = dir + Math.PI / 2;
        setFeather(i, s * (x + e * .2), y, z, s > 0 ? zr : -zr, len, wide, e * (h - .5) * 1.8);
        if (s > 0 && k === 2 && !row && j === 8) wingTip.position.set(x + Math.cos(dir) * len, y + Math.sin(dir) * len, z);
        if (s > 0 && k === 1 && !row && j === 5) wingMid.position.set(x + Math.cos(dir) * len * .8, y + Math.sin(dir) * len * .8, z);
      }
    }
  }
  // tail: a fan of twelve, spread while hovering
  const spread = mix(.9, .38, S.fold) + S.talon * .45 + Math.sin(t * 2) * .03;
  for (let j = 0; j < TAIL; j++, i++) {
    const u = j / (TAIL - 1) - .5, a = u * spread, e = S.expl, out = e * (.9 + hash(j + 50));
    const x = u * .3 + Math.sin(a) * out, y = -1.05 - Math.cos(a) * out - e * .5 - S.talon * .1, z = -.5 - Math.abs(u) * .1 + j * .004;
    setFeather(i, x, y, z, a, 2.15 - Math.abs(u) * .35, .23, e * (hash(j) - .5) * 1.6);
  }
  tailMark.position.set(0, -2.9 - S.expl * 1.4, -.45);
  for (const k in P) P[k].instanceMatrix.needsUpdate = true;
}

/* ---------- talons: telescoping legs with four closing toes ---------- */
const legs = [-1, 1].map(s => {
  const leg = group(bird, s * .34, -1.0, .28);
  const stages = [[.13,.11,ivory],[.095,.08,dark],[.07,.06,gold]].map(([a, b, m]) => { const g = group(leg); mesh(new THREE.CylinderGeometry(a, b, .34, 24), m, g); mesh(flat(torus(b, .016, 32)), gold, g, 0, -.17, 0); return g; });
  const foot = group(leg), toes = [];
  mesh(new THREE.SphereGeometry(.09, 18, 14), gold, foot);
  for (const yaw of [-.62, 0, .62, Math.PI]) {
    const y = group(foot); y.rotation.y = yaw;
    const toe = group(y);
    const curve = new THREE.CatmullRomCurve3([V(0, 0, 0), V(0, -.04, .17), V(0, -.14, .28)]);
    mesh(new THREE.TubeGeometry(curve, 14, .042, 10), gold, toe);
    mesh(new THREE.ConeGeometry(.038, .17, 10), dark, toe, 0, -.21, .31).rotation.x = Math.PI - .35;
    toes.push(toe);
  }
  return {leg, stages, foot, toes, s};
});
anchor('talon', legs[1].foot, .1, -.1, .25); anchor('leg', legs[0].stages[0], -.12, 0, .08);

/* ---------- labels ---------- */
const LABELS = {
  eye:  [['eyeRing','MARKET EYES','THE MARKETS YOU LIST',17,-7],['eyeLens','PRICE BARS','WHAT THE AI READS',17,6],['eyeIris','EVERY 10 MIN','FREE GEMINI BY DEFAULT',-22,3]],
  mind: [['brain','TRADE MIND','GEMINI, OR CLAUDE',17,-7],['chip','LESSONS','UP TO 5 FROM PAST TRADES',-23,5],['eyeRing','EVERY IDEA','REASON · ENTRY · STOP · TARGET',18,6]],
  core: [['core','RISK ENGINE','SETS THE SIZE, OR VETOES',18,-8],['gear','THE AI CANNOT','CHOOSE SIZE OR CHANGE MODE',-25,-3],['petal','GLASS CHEST','EVERY DECISION IS SHOWN',18,8]],
  wing: [['wingBone','DAY LOSS','2% STOPS NEW TRADES',-4,-12],['wingMid','RISK A TRADE','1% AT MOST · 0.5% DEFAULT',-16,11],['wingTip','3 LOSSES','IN A ROW ENDS THE SESSION',4,10]],
  talon:[['talon','STOP + TARGET','SET WITH THE ORDER',17,-2],['leg','NOT FILLED?','CANCELLED AFTER 15 MIN',-23,-3],['tail','PAPER FIRST','LIVE NEEDS YOUR 2FA CODE',16,7]],
  all:  [['core','RISK ENGINE','VETO',20,-14],['brain','TRADE MIND','PROPOSES',-24,-14],['wingTip','HARD STOPS','LIMITS',10,6],['talon','ORDERS','STOP + TARGET',-24,9]],
};
const tagWrap = $('tags'), leaders = $('leaders'), tagEl = [];
const NS = 'http://www.w3.org/2000/svg';
for (let i = 0; i < 4; i++) {
  const d = document.createElement('div'); d.className = 'tag'; d.style.opacity = 0; tagWrap.append(d);
  const l = document.createElementNS(NS, 'line'), c = document.createElementNS(NS, 'circle'); c.setAttribute('r', 2.6); l.setAttribute('opacity', 0); c.setAttribute('opacity', 0);
  leaders.append(l, c); tagEl.push({d, l, c, key:''});
}

/* ---------- static hud ---------- */
$('plus').innerHTML = '<span>+</span>'.repeat(28);
for (let i = 0; i < 50; i++) $('loadbar').append(document.createElement('i'));
for (let i = 0; i < 10; i++) $('batt').append(document.createElement('i'));
const LIM = [['DAY LOSS · 2%',.22,'22%'],['RISK/TRADE · 1%',.5,'0.5%'],['LOSSES IN A ROW',.33,'1 / 3'],['SURVIVAL BUDGET',.06,'32'],['FREE AI CALLS',.08,'38'],['OPEN TRADES',0,'0']];
const limEls = LIM.map(([n, v, txt]) => { const d = document.createElement('div'); d.className = 'lim'; d.innerHTML = `<span>${n}</span><u><i style="width:${v * 100}%"></i></u><s>${txt}</s>`; $('lims').append(d); return {i:d.querySelector('i'), s:d.querySelector('s')}; });
const SUB = [['MARKET EYES','YOUR MARKETS · PRICE BARS','WATCHING','LOOKING'],['TRADE MIND','GEMINI OR CLAUDE','IDLE','PROPOSING'],['RISK ENGINE','SIZES AND VETOES','ARMED','CHECKING'],['HARD STOPS','DAY · TRADE · LOSSES','HOLDING','SHOWN'],['ORDERS','STOP + TARGET','IDLE','PLACING'],['JOURNAL','REASON · MODEL · LESSON','SAVING','WRITING']];
const subEls = SUB.map((s, i) => { const d = document.createElement('div'); d.className = 'sub'; d.innerHTML = `<span class="n">0${i + 1}</span><span>${s[0]}<i>${s[1]}</i></span><span class="ctag"></span>`; $('subs').append(d); return {d, tag:d.querySelector('.ctag')}; });
const ASM = {HERO:21, EYES:4.5, MIND:6.8, 'RISK CORE':8.8, WING:11.2, TALONS:14}, asmEls = {}, disEls = {};
for (const k in ASM) { const b = document.createElement('button'); b.type = 'button'; b.textContent = k; b.onclick = () => seekTo(ASM[k]); $('asm').append(b); asmEls[k] = b; }
const manual = {};
let lastSec = null;
const flag = k => { if (k in manual) return manual[k]; const s = lastSec || SECT[0]; return k === 'LABELS' ? !!s.lab : k === 'EXPLODED' ? sample(TR.expl, playT) > .5 : k === 'TURNTABLE' ? playT > 15.9 && playT < 21 : (s.on || []).includes(k); };
for (const k of ['LABELS','EXPLODED','TURNTABLE']) { const b = document.createElement('button'); b.type = 'button'; b.textContent = k; b.onclick = () => { manual[k] = !flag(k); redraw(); }; $('dis').append(b); disEls[k] = b; }
SECT.forEach(s => { if (!s.t || s.t === 21 || s.t === 19.3) return; const e = document.createElement('em'); e.style.left = s.t / DUR * 100 + '%'; $('rail').append(e); });

/* ---------- price chart ---------- */
const price = t => 64200 + Math.sin(t * .9) * 210 + Math.sin(t * 2.3 + 1) * 90 + Math.sin(t * .31) * 160;
const chart = $('chart'), cx = chart.getContext('2d');
function drawChart(t) {
  const w = chart.clientWidth, h = chart.clientHeight, dpr = Math.min(devicePixelRatio, 2);
  if (!w) return;
  if (chart.width !== Math.round(w * dpr)) { chart.width = Math.round(w * dpr); chart.height = Math.round(h * dpr); }
  cx.setTransform(dpr, 0, 0, dpr, 0, 0); cx.clearRect(0, 0, w, h);
  const Y_ = v => h - (v - 63100) / 3000 * h;
  const hline = (v, col, label) => { cx.strokeStyle = cx.fillStyle = col; cx.lineWidth = 1; cx.setLineDash([3, 3]); cx.beginPath(); cx.moveTo(0, Y_(v)); cx.lineTo(w, Y_(v)); cx.stroke(); cx.setLineDash([]); cx.font = `${Math.max(8, h * .09)}px "JetBrains Mono"`; cx.fillText(label, 2, Y_(v) - 3); };
  if (t >= 5.7) { hline(65800, '#e9b557', 'TARGET 65,800'); hline(64200, '#f4ead6', 'ENTRY 64,200'); hline(63400, '#e0714a', 'STOP 63,400'); }
  cx.strokeStyle = '#e9b557'; cx.lineWidth = 1.6; cx.beginPath();
  for (let i = 0; i <= 90; i++) { const v = Y_(price(t - (90 - i) / 12)), x = i / 90 * (w - 8); i ? cx.lineTo(x, v) : cx.moveTo(x, v); }
  cx.stroke();
  cx.fillStyle = '#ffe2a8'; cx.beginPath(); cx.arc(w - 8, Y_(price(t)), 3, 0, 7); cx.fill();
}

/* ---------- layout and input ---------- */
let W = 1, H = 1;
const sim = document.querySelector('.sim');
function resize() {
  W = sim.clientWidth; H = sim.clientHeight;
  renderer.setPixelRatio(Math.min(devicePixelRatio, 1.75));
  renderer.setSize(W, H, false);
  camera.aspect = W / H; camera.updateProjectionMatrix();
  leaders.setAttribute('viewBox', `0 0 ${W} ${H}`);
}
let playT = still ? 21.5 : 0, playing = !still, killed = false, orbitX = 0, orbitY = 0, orbitXs = 0, orbitYs = 0, drag = null, scrub = false, wall = 0;
const icon = () => { $('pi').setAttribute('d', playing ? 'M2 1h3v10H2zM7 1h3v10H7z' : 'M3 1l8 5-8 5z'); $('play').setAttribute('aria-label', playing ? 'Pause' : 'Play'); };
const redraw = () => { if (!playing || killed) draw(playT); };
const seekTo = t => { playT = clamp(t, 0, DUR - .001); for (const k in manual) delete manual[k]; redraw(); };
$('play').onclick = () => { if (killed) return; playing = !playing; icon(); };
$('kill').onclick = () => {
  killed = !killed;
  $('kill').setAttribute('aria-pressed', killed);
  $('kill').textContent = killed ? 'RESUME' : 'KILL';
  playing = !killed && !still; icon(); draw(playT);
};
canvas.addEventListener('pointerdown', e => { drag = [e.clientX, e.clientY]; canvas.classList.add('drag'); canvas.setPointerCapture(e.pointerId); });
canvas.addEventListener('pointermove', e => { if (!drag) return; orbitX -= (e.clientX - drag[0]) * .006; orbitY = clamp(orbitY + (e.clientY - drag[1]) * .004, -.9, .9); drag = [e.clientX, e.clientY]; redraw(); });
const endDrag = () => { drag = null; canvas.classList.remove('drag'); };
canvas.addEventListener('pointerup', endDrag); canvas.addEventListener('pointercancel', endDrag);
const rail = $('rail'), railX = e => { const r = rail.getBoundingClientRect(); seekTo((e.clientX - r.left) / r.width * DUR); };
rail.addEventListener('pointerdown', e => { scrub = true; rail.setPointerCapture(e.pointerId); railX(e); });
rail.addEventListener('pointermove', e => { if (scrub) railX(e); });
rail.addEventListener('pointerup', () => scrub = false); rail.addEventListener('pointercancel', () => scrub = false);
rail.addEventListener('keydown', e => { const d = {ArrowLeft:-.5, ArrowRight:.5}[e.key]; if (d) { e.preventDefault(); seekTo(playT + d); } });
addEventListener('keydown', e => { if (e.code === 'Space' && scrollY < H / 2 && !e.target.closest('button,a,video')) { e.preventDefault(); $('play').click(); } });

/* ---------- frame ---------- */
const S = {}, tmp = V(0, 0, 0);
const setTxt = (el, v) => { if (el.textContent !== v) el.textContent = v; };
function apply(t) {
  for (const k in TR) S[k] = sample(TR[k], t);
  const sec = secAt(t);
  if (sec !== lastSec) { lastSec = sec; for (const k in manual) delete manual[k]; enter(sec); }
  if ('EXPLODED' in manual) { S.expl = manual.EXPLODED ? 1 : 0; if (manual.EXPLODED) { S.shell = .7; S.core = .8; S.mind = 1; S.eye = .8; } }
  bird.position.set(0, S.py + Math.sin(t * 1.3) * .045 * (1 - S.expl), 0);
  bird.rotation.set(S.pitch, Math.sin(t * .5) * .05, Math.sin(t * .7) * .018);
  petals.forEach((p, i) => {
    p.piv.quaternion.setFromAxisAngle(p.tan, S.shell * (i === 0 ? 1.75 : 1.05));
    p.piv.position.copy(p.home).addScaledVector(p.rad, S.expl * .9); p.piv.position.y += S.expl * (i % 2 ? .15 : -.1);
  });
  core.position.set(0, -.1 + S.expl * .1, S.core * 1.25 + S.expl * 1.3);
  core.rotation.x = S.core * .75 + S.expl * .5;
  coreSpin.rotation.y = t * 1.6 + S.core * 9;
  pistons.forEach((o, i) => o.position.y = .08 + .05 * Math.sin(t * 7 + i * .9) * (.3 + S.core));
  // the head holds still while the body works, as a hovering kestrel's does
  head.position.set(0, 1.5 + S.expl * .9, .42 + S.expl * .25);
  head.rotation.set(-.04, Math.sin(t * .9) * .09 * (1 - S.eye), 0);
  crown.position.set(0, S.mind * .8, -S.mind * .12); crown.rotation.x = -S.mind * .35;
  mind.position.y = .1 + S.mind * .34; mind.visible = S.mind > .02 || S.expl > .02;
  brainCore.rotation.set(t * .7, t * 1.1, 0);
  orbits.forEach((o, i) => { o.rotation.set(t * (.8 + i * .3) + i, t * (.5 + i * .2), i); o.scale.setScalar(mix(.6, 1.15, S.mind)); });
  eyes.forEach(e => {
    const o = Math.max(S.eye, S.expl);
    e.eye.position.set(e.s * (.3 + S.expl * .55), .07, .42 + S.eye * .2 + S.expl * .3);
    e.ring.position.z = .1 + o * .2; e.ring.rotation.z = o * 3.4 * e.s;
    e.lens.position.z = .13 + o * .4; e.lens.rotation.z = -o * 2 * e.s;
    e.iris.forEach((p, i) => { p.rotation.z = i / 8 * Math.PI * 2 + 1.9 + o * .95; p.position.z = .115 + o * .07; });
  });
  legs.forEach(l => {
    const x = Math.max(S.talon, S.expl * .8), tuck = S.fold * (1 - S.talon);
    l.leg.position.set(l.s * (.34 + S.expl * .6), -1.0 - S.expl * .5 + tuck * .2, .3 + x * .2);
    l.leg.rotation.x = -.18 + tuck * .9 - S.talon * .25;
    l.stages.forEach((g, i) => g.position.y = -.1 - i * (.13 + x * .27));
    l.foot.position.y = -.53 - x * .58;
    l.toes.forEach(toe => toe.rotation.x = -.05 - S.talon * .45 + tuck * .7 + Math.sin(t * 1.7 + l.s) * .04);
  });
  poseWings(S, t);
  bird.updateMatrixWorld(true);
  orbitXs += (orbitX - orbitXs) * (playing ? .12 : 1); orbitYs += (orbitY - orbitYs) * (playing ? .12 : 1);
  const turn = 'TURNTABLE' in manual ? (manual.TURNTABLE ? wall * .5 : 0) : S.turn;
  const az = S.az + turn + orbitXs, el = clamp(S.el + orbitYs, -1.3, 1.3);
  // pull back on narrow screens so the wings still fit; close-ups need less of it
  const narrow = clamp(1.45 / camera.aspect, 1, 2.3), d = S.dist * mix(1, narrow, clamp((S.dist - 6) / 10, .35, 1));
  const tg = tmp.set(S.tx * (camera.aspect < 1 ? .9 : 1), S.ty + (t > 22 ? 0 : S.py * .15), S.tz);
  camera.position.set(tg.x + Math.sin(az) * Math.cos(el) * d, tg.y + Math.sin(el) * d, tg.z + Math.cos(az) * Math.cos(el) * d);
  camera.lookAt(tg);
  camera.updateMatrixWorld();
}
/* motion graphics played once on entering a step: the big word sweeps in and the mode name assembles */
function enter(sec) {
  const word = $('word'), mm = $('mm');
  word.textContent = sec.w;
  mm.textContent = '';
  const letters = [...sec.m].map(c => Object.assign(document.createElement('span'), {textContent:c}));
  mm.append(...letters);
  if (still) return;
  word.animate([{opacity:0, letterSpacing:'.16em'}, {opacity:1, letterSpacing:'-.04em'}], {duration:900, easing:'cubic-bezier(.22,1,.36,1)'});
  letters.forEach((s, i) => s.animate([{opacity:0, transform:'translateY(60%)'}, {opacity:1, transform:'none'}], {duration:420, delay:i * 28, easing:'cubic-bezier(.22,1,.36,1)', fill:'backwards'}));
}
function hud(t) {
  const sec = lastSec, load = clamp(sec.load + Math.sin(t * 3) * .015);
  drawChart(t);
  setTxt($('px'), Math.round(price(t)).toLocaleString('en-US'));
  setTxt($('idea'), t < 5.7 ? 'NO IDEA YET' : t < 12.7 ? 'IDEA: BUY' : 'PAPER BUY IN');
  setTxt($('loadv'), Math.round(load * 100) + '%');
  [...$('loadbar').children].forEach((b, i) => { b.style.background = i / 50 < load ? (i > 35 ? 'var(--warn)' : i > 20 ? 'var(--gold)' : 'var(--ink)') : ''; });
  setTxt($('calls'), (38 + (t > 3.3 ? 1 : 0)) + ' / 500');
  setTxt($('rt'), '00:00:' + String(Math.floor(t)).padStart(2, '0'));
  setTxt($('st'), killed ? 'KILLED' : sec.st);
  if (killed) { setTxt($('word'), 'STOPPED'); setTxt($('mm'), 'KILLED'); setTxt($('ms'), 'NO NEW TRADES · SAMPLE FROZEN'); }
  else { if ($('mm').textContent !== sec.m) enter(sec); setTxt($('word'), sec.w); setTxt($('ms'), sec.s); }
  setTxt($('msg'), killed ? 'KILL PRESSED' : sec.log);
  setTxt($('iso'), 'ISOLATE · ' + sec.iso);
  const inTrade = t >= 12.7;
  setTxt($('open'), inTrade ? '1' : '0'); setTxt($('stop'), inTrade ? '63,400' : 'NONE'); setTxt($('target'), inTrade ? '65,800' : 'NONE');
  setTxt(limEls[5].s, inTrade ? '1' : '0'); limEls[5].i.style.width = inTrade ? '33%' : '0%';
  setTxt($('limtag'), killed ? 'KILLED' : 'ARMED'); $('limtag').classList.toggle('hot', killed);
  const pct = t / DUR * 100; $('fill').style.width = pct + '%'; $('knob').style.left = pct + '%';
  rail.setAttribute('aria-valuenow', Math.floor(t));
  setTxt($('tc'), `00:${String(Math.floor(t)).padStart(2, '0')} / 00:25`);
  subEls.forEach((s, i) => {
    const on = sec.sub === i;
    s.d.classList.toggle('on', on);
    const txt = killed ? 'STOPPED' : on ? SUB[i][3] : SUB[i][2];
    setTxt(s.tag, txt);
    s.tag.className = 'ctag' + (killed ? ' hot' : txt === 'IDLE' ? ' idle' : '');
  });
  for (const k in asmEls) asmEls[k].classList.toggle('on', sec.b === k);
  for (const k in disEls) { const on = flag(k); disEls[k].classList.toggle('on', on); disEls[k].setAttribute('aria-pressed', on); }
  // labels and their leader lines
  const narrow = W < 821;
  const want = flag('LABELS') && !narrow ? (LABELS[sec.lab] || LABELS.all) : [];
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
  let lock = null;
  tagEl.forEach((e, i) => {
    const l = want[i];
    if (!l) { e.d.style.opacity = 0; e.l.setAttribute('opacity', 0); e.c.setAttribute('opacity', 0); return; }
    if (e.key !== l[1] + l[2]) { e.key = l[1] + l[2]; e.d.innerHTML = `<b></b>${l[1]}<i>${l[2]}</i>`; }
    tmp.setFromMatrixPosition(anchors[l[0]].matrixWorld).project(camera);
    const x = (tmp.x + 1) / 2 * W, y = (1 - tmp.y) / 2 * H;
    if (!i) lock = [x, y];
    const lx = clamp(W / 2 + l[3] * rem + (x - W / 2) * .22, 27 * rem, W - 27 * rem), ly = clamp(H / 2 + l[4] * rem * 1.35, 12 * rem, H - 24 * rem);
    const left = l[3] < 0, width = e.d.offsetWidth;
    const tx = left ? Math.max(26.5 * rem, lx - width) : Math.min(lx, W - 26.5 * rem - width);
    e.d.style.transform = `translate(${tx}px,${ly - .5 * rem}px)`; e.d.style.opacity = 1;
    e.l.setAttribute('x1', x); e.l.setAttribute('y1', y); e.l.setAttribute('x2', left ? tx + width + .5 * rem : tx - .5 * rem); e.l.setAttribute('y2', ly); e.l.setAttribute('opacity', .8);
    e.c.setAttribute('cx', x); e.c.setAttribute('cy', y); e.c.setAttribute('opacity', 1);
  });
  const ret = $('reticle');
  ret.style.opacity = lock && sec.lab !== 'all' ? .9 : 0;
  if (lock) ret.style.transform = `translate(${lock[0]}px,${lock[1]}px)`;
}
function draw(t) { apply(t); renderer.render(scene, camera); hud(t); }

let last = performance.now(), visible = true;
new IntersectionObserver(([e]) => visible = e.isIntersecting).observe(sim);
function loop(now) {
  const dt = Math.max(0, Math.min(.05, (now - last) / 1000)); last = now; wall = now / 1000;
  if (playing && !scrub && visible) { playT = (playT + dt) % DUR; draw(playT); }
  requestAnimationFrame(loop);
}
addEventListener('resize', () => { resize(); draw(playT); });
resize(); icon(); draw(playT);
document.fonts.ready.then(() => draw(playT));
requestAnimationFrame(loop);
window.kestrel = {seek:t => { playing = false; icon(); seekTo(t); }};

/* a pulse of light runs along the five steps below */
const flow = document.querySelector('.flow');
if (flow && !still) {
  const dot = Object.assign(document.createElement('li'), {className:'pulse'});
  dot.setAttribute('aria-hidden', 'true'); flow.append(dot);
  dot.animate(matchMedia('(max-width:820px)').matches ? [{top:'0%'}, {top:'90%'}] : [{left:'0%'}, {left:'80%'}], {duration:4200, iterations:Infinity, easing:'ease-in-out'});
}

/* ---------- tutorial video ---------- */
const tut = document.getElementById('tut'), tutplay = document.getElementById('tutplay');
tutplay.hidden = false;
tutplay.addEventListener('click', () => { tut.focus(); tut.play().catch(() => {}); });
tut.addEventListener('play', () => { tutplay.hidden = true; });
