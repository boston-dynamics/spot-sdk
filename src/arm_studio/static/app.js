// arm_studio browser UI: state polling, control, target + constraint, actions, jog,
// scan, hand camera. Server is authoritative for every gate; the UI mirrors them.
import { api, fetchScan, getToken, setToken } from './api.js';
import { autoSidewaysAngle, hoverAndFinal, orientationQuat, qAxes, reachProblem,
         odomToBodyRel, walkProblem } from './orient.js';
import { Scene3D } from './scene3d.js';
import { initTasks } from './tasks.js';

const $ = id => document.getElementById(id);
const STATE_MS = 200;        // 5 Hz
const SCAN_AUTO_MS = 2000;
const HANDCAM_MS = 500;      // 2 Hz
const JOG_DEG = 5;

let demoMap = null;     // demo map {loaded, localized, named, waypoints} from the server
let st = null;               // last /api/state
const DRAFT_FWD_M = 0.7, DRAFT_H_M = 0.5;   // where "Marker" puts a new marker (body-relative)

let target = null;           // committed [x, y, z] odom, or null
let draft = null;            // marker being dragged (not yet committed), or null
let preview = null;          // {p, q, hover, final, problem, angle, draft}
let goal = null;             // walk goal {x, y, yaw} in odom, or null
let object = null;           // ghost object {center, size [fwd, left, up], yaw}, or null

const scene = new Scene3D($('view3d'), {
  onPick: p => setDraft(p),
  onDraftMove: p => { draft = p; fillInputs(p); updatePreview(); },
  onGoal: g => { goal = g; updateGoal(); },
  onObjectPick: p => {           // clicked the object's top in the scan
    const size = objSize();
    setObject({ center: [p[0], p[1], p[2] - size[2] / 2], size, yaw: st ? st.odom_T_body.yaw : 0 });
  },
  onObjectMove: c => { if (object) { object.center = c; updateObject(); } },
});

function setMsg(id, text, cls) {
  const e = $(id);
  e.textContent = text || '';
  e.className = `msg ${cls || ''}`;
}

// --- gating ------------------------------------------------------------------------

const youControl = () => !!(st && st.you_control && getToken());

function controlBlock() {
  if (!st) return 'no robot state';
  if (!youControl()) return st.mode === 'control' ? 'controlled by another tab' : 'Observe mode — take control first';
  if (st.estopped) return 'robot is e-stopped';
  if (st.motion && st.motion.state === 'running') return `motion "${st.motion.name}" is running`;
  return null;
}

function bodyBlock() {
  return controlBlock() || (!st.powered_on ? 'motors are off — Power on first' : null);
}

function armBlock() {
  return bodyBlock() || (st.sitting ? 'robot is sitting — stand first' : null);
}

// --- target / constraint preview ------------------------------------------------

function constraintUI() {
  const mode = document.querySelector('input[name=mode]:checked').value;
  const auto = mode === 'sideways' && $('c-auto').checked;
  return { mode, auto, angle: parseFloat($('c-angle').value) || 0 };
}

function params() {
  return {
    clearance_m: parseFloat($('c-clearance').value) || 0,
    object_offset_m: parseFloat($('c-offset').value) || 0,
    contact_n: parseFloat($('c-contact-n').value) || 8,
  };
}

function fillInputs(p) {
  if (p && st) {
    $('tgt-x').value = p[0].toFixed(3);
    $('tgt-y').value = p[1].toFixed(3);
    $('tgt-h').value = (p[2] - st.ground_z_odom).toFixed(3);
  } else if (!p) {
    ['tgt-x', 'tgt-y', 'tgt-h'].forEach(id => { $(id).value = ''; });
  }
}

// Committed target (From hand, task load, Commit, Clear). Drops any marker.
function setTarget(p) {
  target = p ? p.slice() : null;
  draft = null;
  scene.setDraft(null);
  fillInputs(target);
  setMsg('act-msg', '');
  updatePreview();
}

// Draggable marker: not used for Move until committed.
function setDraft(p) {
  draft = p ? p.slice() : null;
  scene.setDraft(draft, st ? st.odom_T_body.yaw : 0);
  fillInputs(draft || target);
  setMsg('act-msg', draft ? 'drag the marker arrows, then Commit' : '');
  updatePreview();
}

function newMarkerPoint() {
  if (target) return target;
  const b = st.odom_T_body;
  return [b.x + DRAFT_FWD_M * Math.cos(b.yaw), b.y + DRAFT_FWD_M * Math.sin(b.yaw), st.ground_z_odom + DRAFT_H_M];
}

function targetFromInputs() {
  const x = parseFloat($('tgt-x').value), y = parseFloat($('tgt-y').value);
  const h = parseFloat($('tgt-h').value);
  if (!st || [x, y, h].some(Number.isNaN)) return;
  const p = [x, y, st.ground_z_odom + h];
  if (draft) { draft = p; scene.setDraft(draft); } else target = p;
  updatePreview();
}

function updatePreview() {
  const c = constraintUI();
  $('c-auto-label').hidden = c.mode !== 'sideways';
  $('c-angle').disabled = c.auto;
  $('btn-target-commit').hidden = $('btn-target-cancel').hidden = !draft;
  $('btn-target-marker').hidden = !!draft;
  const p = draft || target;
  if (!p || !st) {
    preview = null;
    scene.setTarget(null);
    $('tgt-rel').textContent = 'no target — Marker, or click the cloud / hand camera';
    setMsg('reach-msg', '');
    updateButtons();
    return;
  }
  const body = st.odom_T_body;
  const angle = c.auto ? autoSidewaysAngle(p, body) : c.angle;
  if (c.auto) $('c-angle').value = angle.toFixed(1);
  const q = orientationQuat(c.mode, angle, body.yaw);
  const pr = params();
  const hf = hoverAndFinal(p, q, pr.clearance_m, pr.object_offset_m);
  const problem = reachProblem(p, body, st.ground_z_odom);
  preview = { p, q, hover: hf.hover, final: hf.final, problem, angle, draft: !!draft };
  scene.setTarget(preview);
  const rel = odomToBodyRel(p, body, st.ground_z_odom);
  $('tgt-rel').textContent = `${draft ? 'marker (not committed)  ' : ''}fwd ${rel.forward_m.toFixed(2)}  left ${rel.left_m.toFixed(2)}  ` +
    `h ${rel.height_m.toFixed(2)} m  (hover h ${(hf.hover[2] - st.ground_z_odom).toFixed(2)})`;
  setMsg('reach-msg', problem ? `Out of reach: ${problem}` : '', problem ? 'err' : '');
  updateButtons();
}

// --- ghost object -------------------------------------------------------------------

function objSize() {
  const cm = id => Math.min(100, Math.max(1, parseFloat($(id).value) || 1)) / 100;
  return [cm('obj-d'), cm('obj-w'), cm('obj-h')];
}

function setObject(o) {
  object = o;
  scene.setObject(object);
  setMsg('obj-msg', '');
  updateObject();
}

function updateObject() {
  const why = !object ? 'no object' : (st ? walkBlock() : 'no robot state');
  $('btn-obj-pick').disabled = !!why;
  $('btn-obj-pick').title = why || "Spot's own grasp, aimed at the box";
  $('btn-obj-target').disabled = !object;
  if (!object || !st) {
    if (!object) $('obj-rel').textContent = 'no object — On scan or In front, then drag its arrows';
    return;
  }
  const c = object.center, top = c[2] + object.size[2] / 2;
  const r = odomToBodyRel([c[0], c[1], top], st.odom_T_body, st.ground_z_odom);
  $('obj-rel').textContent = `fwd ${r.forward_m.toFixed(2)}  left ${r.left_m.toFixed(2)}  ` +
    `top h ${r.height_m.toFixed(2)} m`;
}

$('btn-obj-scan').addEventListener('click', () => {
  scene.armObjectPick(!scene.objectArmed);
  setMsg('obj-msg', scene.objectArmed ? 'click the top of the object in the scan' : '');
});
$('btn-obj-front').addEventListener('click', () => {
  if (!st) return;
  const b = st.odom_T_body, size = objSize();
  setObject({ center: [b.x + 0.8 * Math.cos(b.yaw), b.y + 0.8 * Math.sin(b.yaw),
                       st.ground_z_odom + size[2] / 2], size, yaw: b.yaw });
});
$('btn-obj-clear').addEventListener('click', () => { scene.armObjectPick(false); setObject(null); });
['obj-d', 'obj-w', 'obj-h'].forEach(id => $(id).addEventListener('change', () => {
  if (!object) return;
  const top = object.center[2] + object.size[2] / 2;      // keep the top where it is
  object.size = objSize();
  object.center = [object.center[0], object.center[1], top - object.size[2] / 2];
  scene.setObject(object);
  updateObject();
}));
$('btn-obj-pick').addEventListener('click', async () => {
  if (!object) return;
  const r = await api('POST', '/api/pick/box', { center: object.center, size: object.size,
                                                 mode: gripMode() });
  setMsg('obj-msg', r.ok ? 'picking… STOP / Space cancels' : r.detail, r.ok ? 'ok' : 'err');
  pollState();
});
$('btn-obj-target').addEventListener('click', () => {
  if (!object) return;
  const c = object.center;
  setTarget([c[0], c[1], c[2] + object.size[2] / 2]);
  setMsg('act-msg', 'target = top of the object box', 'ok');
});

// --- walk goal ----------------------------------------------------------------------

function goalProblem() {
  return goal && st ? walkProblem(goal, st.odom_T_body) : null;
}

function walkBlock() {
  return bodyBlock() || (st.sitting ? 'robot is sitting — stand first' : null);
}

function updateGoal() {
  $('btn-go').hidden = $('btn-goal-cancel').hidden = !goal && !scene.goalArmed;
  $('btn-go').hidden = !goal;
  $('btn-goal').classList.toggle('active', scene.goalArmed);
  scene.setGoal(goal);
  if (scene.goalArmed) { setMsg('goal-info', 'press on the floor, drag to aim, release'); return; }
  if (!goal || !st) { if (!scene.goalArmed) setMsg('goal-info', ''); return; }
  const r = odomToBodyRel([goal.x, goal.y, 0], st.odom_T_body, 0);
  let turn = (goal.yaw - st.odom_T_body.yaw) * 180 / Math.PI;
  turn = ((turn + 540) % 360) - 180;
  const problem = goalProblem();
  setMsg('goal-info', `fwd ${r.forward_m.toFixed(2)}  left ${r.left_m.toFixed(2)}  turn ${turn.toFixed(0)}°` +
    (problem ? ` — ${problem}` : ''), problem ? 'err' : '');
  const why = st ? (walkBlock() || problem) : 'no robot state';
  $('btn-go').disabled = !!why;
  $('btn-go').title = why || 'walk to the goal (STOP / Space halts)';
}

function clearGoal() {
  goal = null;
  scene.armGoal(false);
  updateGoal();
}

$('btn-goal').addEventListener('click', () => {
  goal = null;
  scene.armGoal(!scene.goalArmed);
  updateGoal();
});
$('btn-goal-cancel').addEventListener('click', clearGoal);
$('btn-go').addEventListener('click', async () => {
  if (!goal || goalProblem()) return;
  const r = await api('POST', '/api/body/walk', goal);
  setMsg('goal-info', r.ok ? 'walking… (STOP / Space halts)' : r.detail, r.ok ? 'ok' : 'err');
  if (r.ok) { goal = null; scene.setGoal(null); $('btn-go').hidden = $('btn-goal-cancel').hidden = true; }
  pollState();
});

// --- rendering ----------------------------------------------------------------------

function dot(id, cls) { $(id).className = `dot ${cls}`; }

function renderState() {
  const mine = youControl();
  const pill = $('mode-pill');
  pill.textContent = st.mode === 'control' ? (mine ? 'Control ●' : 'Control (other tab) ●') : 'Observe ●';
  pill.className = `pill ${st.mode === 'control' ? (mine ? 'control' : 'other') : ''}`;
  $('btn-take').hidden = mine;
  $('btn-release').hidden = !mine;
  $('own-estop-label').hidden = mine || st.own_estop;
  dot('ind-power', st.powered_on ? 'on' : 'off');
  dot('ind-estop', st.estopped ? 'bad' : 'on');
  $('ind-estop').title = (st.estop_states || []).map(e => `${e.name}: ${e.estopped ? 'ESTOPPED' : 'ok'}`).join('\n');
  $('ind-battery').textContent = st.battery_pct == null ? '–' : `${Math.round(st.battery_pct)}%`;
  $('ind-lease').textContent = st.lease_owner || '–';
  const m = st.motion || {};
  let ms = m.state === 'running' ? `${m.name} running${m.detail ? `: ${m.detail.replace(/_/g, ' ')}` : ''}`
    : (m.name ? `${m.name} ${m.state}` : 'idle');
  if (m.state === 'failed' && m.result && m.result.reason) ms += `: ${m.result.reason}`;
  $('ind-motion').textContent = ms;

  $('banner-estop').hidden = !st.own_estop;
  // Settle / Hard cut work whenever this app is the e-stop, with or without control
  // (after Release or a lost lease it may be the only e-stop). Allow needs control.
  $('btn-estop-settle').disabled = $('btn-estop-cut').disabled = !st.own_estop;
  const cutNow = st.estop_cut || st.estopped;
  const allowWhy = !st.own_estop ? 'app is not the e-stop'
    : (!mine ? 'take control first' : (cutNow ? null : 'only after a cut'));
  $('btn-estop-allow').disabled = !!allowWhy;
  $('btn-estop-allow').title = allowWhy || 'Release the e-stop after a cut';
  $('banner-lease').hidden = !st.banner;
  $('banner-lease').textContent = st.banner || '';
  $('banner-readonly').hidden = !(st.mode === 'control' && !mine);

  const h = st.hand;
  $('live-height').textContent = `${h.height_m.toFixed(2)} m`;
  $('live-fwdleft').textContent = `${h.forward_m.toFixed(2)} / ${h.left_m.toFixed(2)} m`;
  $('live-orient').textContent = h.orientation === 'other' ? 'other' : `${h.orientation} ${h.angle_deg.toFixed(0)}°`;
  $('live-grip').textContent = `${Math.round(st.gripper_open_pct)}% open`;
  $('live-force').textContent = `${st.force.delta.toFixed(1)} N`;
  $('live-holding').textContent = st.holding ? 'yes' : 'no';
  const bh = st.body_height == null ? '' : `height ${st.body_height.toFixed(2)}`;
  $('live-body').textContent = `${st.sitting ? 'sitting' : 'standing'} ${bh}`;
}

function updateButtons() {
  const ctl = controlBlock(), body = st ? bodyBlock() : 'no robot state', armB = st ? armBlock() : 'no robot state';
  document.querySelectorAll('button.arm').forEach(b => { b.disabled = !!armB; b.title = armB || ''; });
  $('btn-power').disabled = !!ctl || (st && st.powered_on);
  ['btn-stand', 'btn-crouch', 'btn-sit'].forEach(id => { $(id).disabled = !!body; });
  const moveWhy = armB || (!preview ? 'no target' : preview.draft ? 'Commit the marker first' : preview.problem);
  $('btn-move').disabled = !!moveWhy;
  $('btn-move').title = moveWhy || 'move to the hover pose above/before the target';
  setMsg('arm-why', armB ? `Arm disabled: ${armB}` : '');
  $('btn-take').disabled = !st;
  $('btn-demo-map').disabled = !!ctl;
  $('btn-demo-map').title = ctl || 'Upload the map to Spot and localize on the tag in view';
  const demoWhy = !st ? 'no robot state' : walkBlock() ||
    (!demoMap || !demoMap.localized ? 'Load map first' : null);
  $('btn-demo-teach').disabled = !!demoWhy || !!(st && st.holding);
  $('btn-demo-teach').title = demoWhy || (st && st.holding ? 'empty the gripper first'
    : 'Gripper empty: GraphNav to the box waypoint, look at the box, measure it, save it');
  $('btn-demo-run').disabled = !!demoWhy;
  $('btn-demo-run').title = demoWhy || 'Pick the cup, GraphNav to the box, place, come back. STOP / Space stops it';
}

// --- log window -----------------------------------------------------------------------

const LOG_KEEP = 200;
let logLast = 0;
let logBusy = false;

async function pullLog(last) {
  if (logBusy || last <= logLast) return;
  logBusy = true;
  try {
    const r = await api('GET', `/api/log?after=${logLast}`);
    if (!r.ok) return;
    const box = $('log-lines');
    const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 4;
    for (const e of r.data.events) {
      const row = document.createElement('div');
      const t = document.createElement('span');
      t.className = 't';
      t.textContent = new Date(e.t * 1000).toLocaleTimeString([], { hour12: false });
      const msg = document.createElement('span');
      msg.className = e.level;
      msg.textContent = e.text;
      row.append(t, msg);
      box.append(row);
      logLast = Math.max(logLast, e.id);
    }
    while (box.childElementCount > LOG_KEEP) box.firstElementChild.remove();
    if (atBottom) box.scrollTop = box.scrollHeight;
  } finally {
    logBusy = false;
  }
}

$('btn-log-toggle').addEventListener('click', () => {
  const c = $('logbox').classList.toggle('collapsed');
  $('btn-log-toggle').textContent = c ? '+' : '–';
});

// --- polling ------------------------------------------------------------------------

let tasksPanel = null;

async function pollState() {
  const sent = getToken();
  const r = await api('GET', '/api/state');
  if (r.ok) {
    st = r.data;
    $('banner-conn').hidden = true;
    // Token rotated by a force take elsewhere, or control dropped: forget it. Only if
    // this poll carried the current token (a poll racing a fresh take must not clear it).
    if (sent && getToken() === sent && !st.you_control) setToken(null);
    scene.setState(st);
    renderState();
    if (target || draft) updatePreview(); else updateButtons();
    if (goal) updateGoal();
    updateObject();
    if (tasksPanel) tasksPanel.onState();
    if (st.log_last != null) pullLog(st.log_last);
  } else {
    $('banner-conn').hidden = false;
    $('banner-conn').textContent = `state: ${r.detail}`;
  }
}

async function stateLoop() {
  const t0 = performance.now();
  await pollState();
  setTimeout(stateLoop, Math.max(0, STATE_MS - (performance.now() - t0)));
}

// --- control ------------------------------------------------------------------------

async function take(force) {
  $('take-confirm').hidden = true;
  const r = await api('POST', '/api/control/take', { own_estop: $('own-estop').checked, force });
  if (r.ok) {
    setToken(r.data.token);
    setMsg('header-msg', '');
  } else if (r.status === 409 && /another tab/.test(r.detail) && !force) {
    $('take-confirm').hidden = false;
  } else {
    setMsg('header-msg', r.detail, 'err');
  }
  pollState();
}

async function release() {
  const r = await api('POST', '/api/control/release');
  if (!r.ok) setMsg('header-msg', r.detail, 'err');
  setToken(null);
  pollState();
}

async function stop() {
  const r = await api('POST', '/api/stop');
  setMsg('header-msg', r.ok ? (r.data.note || 'stop sent') : `stop: ${r.detail}`, r.ok && !r.data.note ? 'ok' : 'err');
  pollState();
}

$('btn-take').addEventListener('click', () => take(false));
$('btn-take-force').addEventListener('click', () => take(true));
$('btn-take-cancel').addEventListener('click', () => { $('take-confirm').hidden = true; });
$('btn-release').addEventListener('click', release);
$('btn-stop').addEventListener('click', stop);

async function estop(action, okText) {
  const r = await api('POST', `/api/estop/${action}`);
  setMsg('estop-msg', r.ok ? okText : r.detail, r.ok ? 'ok' : 'err');
  pollState();
}
$('btn-estop-settle').addEventListener('click', () => estop('settle', 'settle then cut sent'));
$('btn-estop-cut').addEventListener('click', () => estop('cut', 'power cut'));
$('btn-estop-allow').addEventListener('click', () => estop('allow', 'e-stop released'));

// --- actions -----------------------------------------------------------------------

async function act(path, body, okText) {
  const r = await api('POST', path, body);
  setMsg('act-msg', r.ok ? okText : r.detail, r.ok ? 'ok' : 'err');
  pollState();
  return r;
}

$('btn-move').addEventListener('click', () => {
  if (!preview || preview.problem || preview.draft) return;
  const c = constraintUI(), pr = params();
  act('/api/arm/move', {
    target: preview.p,
    constraint: { mode: c.mode, angle_deg: c.auto ? null : c.angle },
    clearance_m: pr.clearance_m, object_offset_m: pr.object_offset_m,
  }, 'move started (ends at hover)');
});
$('btn-contact').addEventListener('click', () => act('/api/arm/contact', {
  max_travel_m: parseFloat($('c-travel').value) || 0.15, contact_n: params().contact_n,
}, 'contact started'));
$('btn-open').addEventListener('click', () => act('/api/gripper', { open: true }, 'gripper open'));
$('btn-close').addEventListener('click', () => act('/api/gripper', { open: false }, 'gripper closed'));
$('btn-stow').addEventListener('click', () => act('/api/arm/stow', undefined, 'stow started'));
$('btn-ready').addEventListener('click', () => act('/api/arm/ready', undefined, 'ready started'));

// Look down: hand camera aimed at the floor ahead; show it in pick mode.
async function lookDown() {
  const r = await act('/api/arm/look_down', undefined, 'looking down');
  if (!r.ok) return;
  $('cam-name').value = 'hand';
  document.querySelector('input[name=cam-click][value=pick]').checked = true;
  $('handcam').open = true;
  camUI();
  nextFrame();
}
$('btn-look-down').addEventListener('click', lookDown);
$('btn-cam-look-down').addEventListener('click', lookDown);
$('btn-power').addEventListener('click', () => act('/api/power_on', undefined, 'powering on'));
$('btn-stand').addEventListener('click', () => act('/api/body/stand', { height: 0 }, 'standing'));
$('btn-crouch').addEventListener('click', () => act('/api/body/stand', { height: -0.15 }, 'crouching'));
$('btn-sit').addEventListener('click', () => act('/api/body/sit', undefined, 'sitting'));

// --- jog ------------------------------------------------------------------------------

let jogBusy = false;
async function jog(axis, sign) {
  if (jogBusy || armBlock()) return;
  const step = parseFloat($('jog-step').value);
  const body = { dx: 0, dy: 0, dz: 0, dangle_deg: 0 };
  body[axis] = sign * (axis === 'dangle_deg' ? JOG_DEG : step);
  jogBusy = true;
  try { await act('/api/arm/jog', body, `jog ${axis} ${body[axis] > 0 ? '+' : ''}${body[axis]}`); }
  finally { jogBusy = false; }
}

document.querySelectorAll('.jogb').forEach(b => {
  const [axis, sign] = b.dataset.jog.split(':');
  b.addEventListener('click', () => jog(axis, Number(sign)));
});

const KEYS = { w: ['dx', 1], s: ['dx', -1], a: ['dy', 1], d: ['dy', -1],
               r: ['dz', 1], f: ['dz', -1], q: ['dangle_deg', -1], e: ['dangle_deg', 1] };

function typingIn(t) {
  return t && (t.tagName === 'TEXTAREA' || (t.tagName === 'INPUT' && t.type === 'text'));
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && (goal || scene.goalArmed)) { clearGoal(); return; }
  if (e.code === 'Space') {
    if (typingIn(e.target)) return;           // let names contain spaces
    e.preventDefault();                       // don't "click" a focused button
    if (!e.repeat) stop();                    // one STOP per press, not per auto-repeat
    return;
  }
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const t = e.target;
  if (t && (t.tagName === 'INPUT' || t.tagName === 'SELECT' || t.tagName === 'TEXTAREA')) return;
  const k = KEYS[e.key.toLowerCase()];
  if (!k) return;
  e.preventDefault();
  if (e.repeat || !youControl()) return;     // one jog per key press; holding does not stream
  jog(k[0], k[1]);
});
document.addEventListener('keyup', e => { if (e.code === 'Space' && !typingIn(e.target)) e.preventDefault(); });

// --- target UI ----------------------------------------------------------------------

['tgt-x', 'tgt-y', 'tgt-h'].forEach(id => $(id).addEventListener('change', targetFromInputs));
document.querySelectorAll('input[name=mode]').forEach(r => r.addEventListener('change', updatePreview));
['c-angle', 'c-auto', 'c-clearance', 'c-offset'].forEach(id => $(id).addEventListener('input', updatePreview));
$('btn-target-clear').addEventListener('click', () => setTarget(null));
$('btn-target-marker').addEventListener('click', () => { if (st) setDraft(newMarkerPoint()); });
$('btn-target-commit').addEventListener('click', () => {
  if (!draft) return;
  setTarget(draft);
  setMsg('act-msg', 'target committed', 'ok');
});
$('btn-target-cancel').addEventListener('click', () => setDraft(null));

// Same as capture: hand position pushed forward along the gripper axis by object_offset.
$('btn-target-hand').addEventListener('click', () => {
  if (!st) return;
  const h = st.hand.odom, a = qAxes({ w: h.qw, x: h.qx, y: h.qy, z: h.qz }).x;
  const off = params().object_offset_m;
  if (st.hand.orientation !== 'other') {
    setMode(st.hand.orientation, st.hand.angle_deg, false);
  }
  setTarget([h.x + a[0] * off, h.y + a[1] * off, h.z + a[2] * off]);
  if (st.hand.orientation === 'other') setMsg('act-msg', 'hand orientation is "other"; kept the current constraint');
});

function setMode(mode, angle, auto) {
  document.querySelector(`input[name=mode][value=${mode}]`).checked = true;
  $('c-auto').checked = !!auto;
  $('c-angle').value = Number(angle).toFixed(1);
}

// --- scan -----------------------------------------------------------------------------

let scanBusy = false;
async function refreshScan() {
  if (scanBusy) return;
  const sources = [...document.querySelectorAll('.scan-src:checked')].map(c => c.value);
  if (!sources.length) { $('scan-info').textContent = 'pick a source'; return; }
  scanBusy = true;
  $('btn-scan').disabled = true;
  try {
    const r = await fetchScan(sources);
    if (r.error) { $('scan-info').textContent = `scan failed: ${r.error}`; return; }
    scene.setPoints(r.points);
    const counts = Object.entries(r.counts).map(([k, v]) => `${k} ${v}`).join(' · ');
    const errs = Object.entries(r.errors).map(([k, v]) => `${k}: ${v}`).join('; ');
    $('scan-info').textContent = `${r.points.length / 3} pts (${counts})${errs ? ` — errors: ${errs}` : ''}`;
  } finally {
    scanBusy = false;
    $('btn-scan').disabled = false;
  }
}

$('btn-scan').addEventListener('click', refreshScan);
let scanTimer = null;
$('scan-auto').addEventListener('change', e => {
  clearInterval(scanTimer);
  scanTimer = e.target.checked ? setInterval(refreshScan, SCAN_AUTO_MS) : null;
  if (e.target.checked) refreshScan();
});

// --- cameras ---------------------------------------------------------------------------
// Every camera is shown live (or only the active one with "all cameras" off). The active
// camera (the select, or click a view) is the one clicks, Detect and Auto pick use; it
// alone freezes on a detection.

const panes = [...document.querySelectorAll('#cam-grid .cam-wrap')].map(el => ({
  el, cam: el.dataset.cam, img: el.querySelector('img'), timer: null, err: false }));
const activeCam = () => $('cam-name').value;
const activePane = () => panes.find(p => p.cam === activeCam());
let img = null;         // the active camera's <img> (set by camUI)
let frozen = null;      // last /api/detect result while the view is frozen on it
let pickedBox = null;   // detection being picked (highlighted)

function paneFrame(p) {
  clearTimeout(p.timer);
  if (!$('handcam').open) return;
  const active = p.cam === activeCam();
  if (active && (frozen || liveDet)) return;            // detection drives the active view
  if (!active && !$('cam-all').checked) return;
  p.img.src = `/api/camera/${p.cam}?t=${Date.now()}`;
}
function nextFrame() { panes.forEach(paneFrame); }
let camErr = false;   // only an image error is cleared by the next good frame
panes.forEach(p => {
  p.img.addEventListener('load', () => {
    p.err = false;
    p.el.classList.remove('failed');
    if (p.img === img) {
      if (camErr) { setMsg('handcam-msg', ''); camErr = false; }
      drawDetections();
      if (frozen) return;
    }
    p.timer = setTimeout(() => paneFrame(p), HANDCAM_MS);
  });
  p.img.addEventListener('error', () => {
    p.el.classList.add('failed');
    if (p.img === img) { camErr = true; setMsg('handcam-msg', `${p.cam} image failed`, 'err'); }
    p.timer = setTimeout(() => paneFrame(p), HANDCAM_MS * 4);
  });
  // A click on another camera makes it the active one (no pick / marker from that click).
  p.el.addEventListener('click', e => {
    if (p.cam === activeCam()) return;
    e.stopPropagation();
    $('cam-name').value = p.cam;
    $('cam-name').dispatchEvent(new Event('change'));
  }, true);
});
$('handcam').addEventListener('toggle', nextFrame);
$('cam-all').addEventListener('change', () => {
  $('cam-grid').classList.toggle('all', $('cam-all').checked);
  nextFrame();
});
// Gripper choice for picks (two synced selects: camera row and Object panel).
const gripMode = () => { const v = document.querySelector('.grip-mode').value; return v === 'any' ? null : v; };
document.querySelectorAll('.grip-mode').forEach(sel => sel.addEventListener('change', () => {
  document.querySelectorAll('.grip-mode').forEach(o => { o.value = sel.value; });
}));

const camClick = () => document.querySelector('input[name=cam-click]:checked').value;
function camUI() {
  const cam = $('cam-name').value;
  const ap = activePane();
  panes.forEach(p => p.el.classList.toggle('active', p === ap));
  if (img !== ap.img) {
    img = ap.img;
    ap.el.appendChild($('det-canvas'));           // boxes overlay the active camera
  }
  // Only the hand camera has matching depth for a 3D marker; body cameras can only pick.
  if (cam !== 'hand') document.querySelector('input[name=cam-click][value=pick]').checked = true;
  document.querySelector('input[name=cam-click][value=marker]').disabled = cam !== 'hand';
  const pick = camClick() === 'pick';
  $('handcam').classList.toggle('pick', pick);
  $('cam-hint').textContent = pick ? '(click object = Spot grasps it)' : '(click image = place marker)';
}
$('cam-name').addEventListener('change', () => {
  const wasLive = liveDet;
  goLive();
  camUI();
  if (wasLive) startLiveDetect();      // keep live detect on the new camera
});
document.querySelectorAll('input[name=cam-click]').forEach(r => r.addEventListener('change', camUI));
camUI();

panes.forEach(p => p.img.addEventListener('click', async e => {
  if (p.img !== img || !img.naturalWidth) return;
  const rect = img.getBoundingClientRect();
  const u = (e.clientX - rect.left) / rect.width * img.naturalWidth;
  const v = (e.clientY - rect.top) / rect.height * img.naturalHeight;
  if (frozen) {
    const hit = boxAt(u, v);
    if (hit) { pickDetection(hit); return; }
  }
  if (camClick() === 'pick') {
    const why = st ? walkBlock() : 'no robot state';
    if (why) { setMsg('handcam-msg', `Pick disabled: ${why}`, 'err'); return; }
    const camera = $('cam-name').value;
    const r = await api('POST', '/api/pick/pixel', { camera, u, v, mode: gripMode(),
                                                     shot_id: frozen ? frozen.shot_id : null });
    setMsg('handcam-msg', r.ok ? `picking at ${camera} (${u.toFixed(0)}, ${v.toFixed(0)})… STOP / Space cancels`
      : r.detail, r.ok ? 'ok' : 'err');
    pollState();
    return;
  }
  const r = await api('POST', '/api/target/from_pixel', { u, v });
  if (!r.ok) { setMsg('handcam-msg', r.detail, 'err'); return; }
  setMsg('handcam-msg', `marker from pixel (${u.toFixed(0)}, ${v.toFixed(0)})`, 'ok');
  setDraft(r.data.p_odom);
}));

// --- detection (YOLO on this machine) ------------------------------------------------------

const BOX_COLORS = ['#68d391', '#63b3ed', '#f687b3', '#f6e05e', '#b794f4', '#4fd1c5'];
const minConf = () => parseFloat($('det-min').value);
const shownDets = () => (frozen ? frozen.detections.filter(d => d.conf >= minConf() || d === pickedBox) : []);

function boxAt(u, v) {
  const inside = shownDets().filter(d => u >= d.box[0] && u <= d.box[2] && v >= d.box[1] && v <= d.box[3]);
  const area = d => (d.box[2] - d.box[0]) * (d.box[3] - d.box[1]);
  return inside.sort((a, b) => area(a) - area(b))[0] || null;    // smallest box under the click
}

function drawDetections() {
  const c = $('det-canvas');
  c.width = img.clientWidth;
  c.height = img.clientHeight;
  const g = c.getContext('2d');
  g.clearRect(0, 0, c.width, c.height);
  if (!frozen || !img.naturalWidth) return;
  const s = img.clientWidth / img.naturalWidth;
  g.font = '12px ui-monospace, monospace';
  g.lineWidth = 2;
  shownDets().forEach((d, i) => {
    const [x1, y1, x2, y2] = d.box.map(v => v * s);
    const col = d === pickedBox ? '#ed8936' : BOX_COLORS[i % BOX_COLORS.length];
    g.strokeStyle = col;
    g.lineWidth = d === pickedBox ? 4 : 2;
    g.strokeRect(x1, y1, x2 - x1, y2 - y1);
    const label = `${d.name} ${d.conf.toFixed(2)}`;
    const w = g.measureText(label).width + 6;
    g.fillStyle = col;
    g.fillRect(x1, Math.max(0, y1 - 16), w, 16);
    g.fillStyle = '#000';
    g.fillText(label, x1 + 3, Math.max(12, y1 - 4));
  });
}

function showDetections(res, picked, live = false) {
  frozen = res;
  pickedBox = picked ? (res.detections.find(d => d.box.join() === picked.box.join()) || null) : null;
  clearTimeout(activePane().timer);
  img.src = res.image;
  $('btn-live').hidden = live;
  fillClassSelect(res.detections.map(d => d.name));
  renderDetList();
  if (!live) {
    setMsg('handcam-msg', `${res.detections.length} object(s) in ${res.ms} ms — click a box to pick it, Live to resume`,
      res.detections.length ? 'ok' : '');
  }
}

// Live detect: fetch + detect + show, back to back (the robot's frame rate is the limit).
let liveDet = false;
let liveRun = 0;           // bumps to end an older loop
let liveFrames = [];       // timestamps for the fps readout

function imgLoaded() {
  return new Promise(res => {
    if (img.complete && img.naturalWidth) { res(); return; }
    img.addEventListener('load', res, { once: true });
    img.addEventListener('error', res, { once: true });
  });
}

async function liveDetectLoop(run) {
  while (liveDet && run === liveRun && $('handcam').open) {
    const r = await api('POST', '/api/detect', { camera: $('cam-name').value, live: true });
    if (run !== liveRun || !liveDet) return;
    if (!r.ok) { setMsg('handcam-msg', r.detail, 'err'); stopLiveDetect(); return; }
    const keep = pickedBox;
    showDetections(r.data, keep, true);
    await imgLoaded();
    const now = performance.now();
    liveFrames = liveFrames.filter(t => now - t < 2000).concat(now);
    const fps = liveFrames.length / 2;
    setMsg('handcam-msg', `live detect ${fps.toFixed(1)} fps — ` +
      `${r.data.detections.filter(d => d.conf >= minConf()).length} shown / ${r.data.detections.length} detected` +
      ' — click a box to pick it', 'ok');
  }
}

function startLiveDetect() {
  liveDet = true;
  liveRun += 1;
  $('det-live').checked = true;
  $('handcam').open = true;
  clearTimeout(activePane().timer);
  liveDetectLoop(liveRun);
}

function stopLiveDetect() {
  liveDet = false;
  liveRun += 1;
  $('det-live').checked = false;
}

$('det-live').addEventListener('change', e => { if (e.target.checked) startLiveDetect(); else goLive(); });

// Every detection with its confidence; ones under "min conf" are dimmed (still pickable).
function renderDetList() {
  const list = $('det-list');
  list.innerHTML = '';
  if (!frozen) return;
  const n = frozen.detections.filter(d => d.conf >= minConf()).length;
  const head = document.createElement('span');
  head.className = 'det-count';
  head.textContent = `${n} shown / ${frozen.detections.length} detected:`;
  list.append(head);
  frozen.detections.forEach(d => {
    const b = document.createElement('button');
    b.className = 'small' + (d === pickedBox ? ' best' : '') + (d.conf < minConf() ? ' below' : '');
    b.textContent = `${d.name} ${d.conf.toFixed(2)}`;
    b.title = `Pick this ${d.name}`;
    b.addEventListener('click', () => pickDetection(d));
    list.append(b);
  });
}

$('det-min').addEventListener('input', () => {
  $('det-min-val').textContent = minConf().toFixed(2);
  drawDetections();
  renderDetList();
});

// Auto pick class choices: the "look for" list plus anything detected.
function fillClassSelect(extra) {
  const sel = $('det-class'), keep = sel.value;
  const names = new Set([...sel.options].map(o => o.value).filter(Boolean).concat(extra));
  sel.innerHTML = '<option value="">any object</option>' +
    [...names].sort().map(n => `<option value="${n}">${n}</option>`).join('');
  sel.value = names.has(keep) ? keep : '';
}

async function loadClasses() {
  const r = await api('GET', '/api/detect/classes');
  if (r.ok) { $('det-classes').value = r.data.classes.join(', '); fillClassSelect(r.data.classes); }
}
async function setClasses() {
  const r = await api('PUT', '/api/detect/classes', { classes: $('det-classes').value });
  if (!r.ok) { setMsg('handcam-msg', r.detail, 'err'); return; }
  $('det-classes').value = r.data.classes.join(', ');
  $('det-class').innerHTML = '<option value="">any object</option>';
  fillClassSelect(r.data.classes);
  setMsg('handcam-msg', r.data.open_vocab ? `looking for: ${r.data.classes.join(', ')}`
    : `model ${r.data.model} has fixed classes; the list is ignored`, r.data.open_vocab ? 'ok' : '');
}
$('btn-det-classes').addEventListener('click', setClasses);
$('det-classes').addEventListener('keydown', e => { if (e.key === 'Enter') setClasses(); });
loadClasses();

function goLive() {
  stopLiveDetect();
  frozen = null;
  pickedBox = null;
  $('btn-live').hidden = true;
  $('det-list').innerHTML = '';
  drawDetections();
  nextFrame();
}

async function pickDetection(d) {
  const why = st ? walkBlock() : 'no robot state';
  if (why) { setMsg('handcam-msg', `Pick disabled: ${why}`, 'err'); return; }
  const u = (d.box[0] + d.box[2]) / 2, v = (d.box[1] + d.box[3]) / 2;
  const r = await api('POST', '/api/pick/pixel', { camera: frozen.camera, u, v, mode: gripMode(),
                                                   shot_id: frozen.shot_id });
  if (r.ok) { pickedBox = d; drawDetections(); }
  setMsg('handcam-msg', r.ok ? `picking ${d.name}… STOP / Space cancels` : r.detail, r.ok ? 'ok' : 'err');
  pollState();
}

$('btn-detect').addEventListener('click', async () => {
  stopLiveDetect();
  $('handcam').open = true;
  setMsg('handcam-msg', 'detecting…');
  const r = await api('POST', '/api/detect', { camera: $('cam-name').value });
  if (!r.ok) { setMsg('handcam-msg', r.detail, 'err'); return; }
  showDetections(r.data, null);
});
$('btn-live').addEventListener('click', goLive);
$('btn-auto-pick').addEventListener('click', async () => {
  const why = st ? walkBlock() : 'no robot state';
  if (why) { setMsg('handcam-msg', `Auto pick disabled: ${why}`, 'err'); return; }
  $('handcam').open = true;
  const r = await api('POST', '/api/pick/auto', { camera: $('cam-name').value,
    name: $('det-class').value || null, mode: gripMode(), min_conf: minConf() });
  setMsg('handcam-msg', r.ok ? 'auto pick: look down, detect, grasp… STOP / Space cancels' : r.detail,
    r.ok ? 'ok' : 'err');
  pollState();
  if (!r.ok) return;
  const m = await motionEnd();
  setMsg('handcam-msg', m.state === 'done' ? `picked ${m.result.picked.name}`
    : `auto pick ${m.state}: ${(m.result && m.result.reason) || ''}`, m.state === 'done' ? 'ok' : 'err');
});
// Resolves with the motion status once the running motion has ended.
async function motionEnd() {
  for (;;) {
    await new Promise(res => setTimeout(res, 700));
    const s = await api('GET', '/api/state');
    if (s.ok && s.data.motion.state !== 'running') return s.data.motion;
  }
}
window.addEventListener('resize', drawDetections);

// --- demo: pick the cup, GraphNav to the box, place, come back ------------------------

function showDemoMap(m) {
  demoMap = m;
  const named = m && m.named.length ? ` — waypoints: ${m.named.join(', ')}` : '';
  setMsg('demo-map-status', !m || !m.loaded ? 'no map on the robot'
    : `${m.waypoints} waypoints, ${m.localized ? 'localized' : 'NOT localized'}${named}`);
  updateButtons();
}
function showDemoBox(b) {
  setMsg('demo-box-status', b ? `taught: top ${b.height_m.toFixed(2)} m high (${b.taught_at})`
    : 'not taught — runs detect the box with the front cameras');
}
async function loadDemo() {
  const r = await api('GET', '/api/demo');
  if (!r.ok) { setMsg('demo-map-status', r.detail, 'err'); return; }
  if (!$('demo-map').value) $('demo-map').value = r.data.map_dir;
  showDemoMap(r.data.map);
  showDemoBox(r.data.box);
}
// Refresh the taught box once a teach run ends.
let teachWatch = null;
$('btn-demo-teach').addEventListener('click', async () => {
  const r = await api('POST', '/api/demo/teach_box');
  setMsg('demo-msg', r.ok ? 'teaching the box — watch the Log; STOP / Space stops it' : r.detail,
    r.ok ? 'ok' : 'err');
  pollState();
  if (!r.ok) return;
  clearInterval(teachWatch);
  teachWatch = setInterval(async () => {
    const s = await api('GET', '/api/state');
    if (!s.ok || (s.data.motion && s.data.motion.state === 'running')) return;
    clearInterval(teachWatch);
    const m = s.data.motion || {};
    setMsg('demo-msg', m.state === 'done' ? 'box taught' : `teach ${m.state}: ${(m.result && m.result.reason) || ''}`,
      m.state === 'done' ? 'ok' : 'err');
    loadDemo();
  }, 1000);
});
$('btn-demo-map').addEventListener('click', async () => {
  setMsg('demo-msg', 'uploading the map and localizing…');
  const r = await api('POST', '/api/demo/load_map', { dir: $('demo-map').value || null });
  if (!r.ok) { setMsg('demo-msg', r.detail, 'err'); return; }
  setMsg('demo-msg', 'map loaded, Spot localized', 'ok');
  showDemoMap(r.data.map);
  loadDemo();
});
$('btn-demo-run').addEventListener('click', async () => {
  const place = document.querySelector('input[name=demo-place]:checked').value;
  const r = await api('POST', '/api/demo/run', {
    place, return_to_start: $('demo-return').checked,
    min_conf: Math.max(0.05, minConf()),
  });
  setMsg('demo-msg', r.ok ? 'demo running — watch the Log; STOP / Space stops it' : r.detail,
    r.ok ? 'ok' : 'err');
  pollState();
});
loadDemo();

// --- tasks -----------------------------------------------------------------------------

tasksPanel = initTasks({
  getState: () => st,
  armBlock: () => (st ? armBlock() : 'no robot state'),
  params,
  refreshMotion: pollState,
  loadTarget(p, t) {
    setMode(t.constraint.mode, t.constraint.angle_deg, false);
    $('c-clearance').value = t.clearance_m;
    $('c-offset').value = t.object_offset_m;
    $('c-contact-n').value = t.contact_n;
    setTarget(p);
    setMsg('act-msg', `loaded "${t.name}" as target`, 'ok');
  },
});

stateLoop();
refreshScan();
nextFrame();       // Cameras panel starts open
