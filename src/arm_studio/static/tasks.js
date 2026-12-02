// Task panel: list / save (capture hand pose) / load as target / run / delete.
import { api } from './api.js';
import { bodyRelToOdom, reachProblem } from './orient.js';

const $ = id => document.getElementById(id);

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  Object.assign(e, attrs || {});
  for (const k of kids) e.append(k);
  return e;
}

// ctx: {getState(), armBlock() -> reason|null, params() -> {clearance_m, object_offset_m,
//       contact_n}, loadTarget(p, task), refreshMotion()}
export function initTasks(ctx) {
  let tasks = [];
  let pendingDelete = null;
  const msg = (text, cls) => { $('task-msg').textContent = text || ''; $('task-msg').className = `msg ${cls || ''}`; };

  async function refresh() {
    const r = await api('GET', '/api/tasks');
    if (!r.ok) { msg(`load failed: ${r.detail}`, 'err'); return; }
    tasks = r.data.tasks || [];
    render();
  }

  function taskOdom(t) {
    const st = ctx.getState();
    return st ? bodyRelToOdom(t.target, st.odom_T_body, st.ground_z_odom) : null;
  }

  async function save(overwrite) {
    const name = $('task-name').value.trim();
    if (!name) { msg('enter a task name', 'err'); return; }
    $('task-overwrite').hidden = true;
    const r = await api('POST', '/api/tasks/capture', Object.assign({
      name, action: $('task-action').value, overwrite }, ctx.params()));
    if (r.status === 409 && !overwrite) {
      msg(r.detail);
      $('task-overwrite').hidden = false;
      return;
    }
    if (!r.ok) { msg(r.detail, 'err'); return; }
    msg(r.data.warning ? `saved "${name}" — ${r.data.warning}` : `saved "${name}"`,
        r.data.warning ? '' : 'ok');
    await refresh();
  }

  async function del(name) {
    // Re-read so a concurrent save from another tab is not lost.
    const cur = await api('GET', '/api/tasks');
    if (!cur.ok) { msg(`delete failed: ${cur.detail}`, 'err'); return; }
    const rest = (cur.data.tasks || []).filter(t => t.name !== name);
    const r = await api('PUT', '/api/tasks', { tasks: rest });
    pendingDelete = null;
    if (!r.ok) { msg(`delete failed: ${r.detail}`, 'err'); return; }
    msg(`deleted "${name}"`, 'ok');
    await refresh();
  }

  async function run(t) {
    const r = await api('POST', `/api/tasks/${encodeURIComponent(t.name)}/run`);
    if (!r.ok) { msg(`run "${t.name}": ${r.detail}`, 'err'); return; }
    msg(`running "${t.name}"`, 'ok');
    ctx.refreshMotion();
  }

  function render() {
    const ul = $('task-list');
    ul.replaceChildren();
    if (!tasks.length) { ul.append(el('li', { className: 'muted', textContent: 'no saved tasks' })); return; }
    const block = ctx.armBlock();
    for (const t of tasks) {
      const p = taskOdom(t);
      const st = ctx.getState();
      const reach = p && st ? reachProblem(p, st.odom_T_body, st.ground_z_odom) : null;
      const runWhy = block || reach;
      const c = t.constraint;
      const sum = `${t.action} · fwd ${t.target.forward_m.toFixed(2)} left ${t.target.left_m.toFixed(2)} ` +
        `h ${t.target.height_m.toFixed(2)} · ${c.mode} ${c.angle_deg}°`;
      const load = el('button', { textContent: 'Load as target', disabled: !p,
        onclick: () => ctx.loadTarget(taskOdom(t), t) });
      const runB = el('button', { textContent: 'Run', className: 'primary', disabled: !!runWhy,
        title: runWhy || `run ${t.action}`, onclick: () => run(t) });
      const btns = el('div', { className: 't-btns' }, load, runB);
      if (pendingDelete === t.name) {
        btns.append(el('span', { className: 'confirm' }, 'Delete?',
          el('button', { textContent: 'Yes', className: 'del', onclick: () => del(t.name) }),
          el('button', { textContent: 'No', onclick: () => { pendingDelete = null; render(); } })));
      } else {
        btns.append(el('button', { textContent: 'Delete', className: 'del',
          onclick: () => { pendingDelete = t.name; render(); } }));
      }
      ul.append(el('li', {},
        el('div', { className: 't-head' }, el('span', { className: 't-name', textContent: t.name })),
        el('div', { className: 't-sum', textContent: sum }),
        t.notes ? el('div', { className: 'muted', textContent: t.notes }) : '',
        runWhy ? el('div', { className: 'msg', textContent: `Run: ${runWhy}` }) : '',
        btns));
    }
  }

  $('btn-task-save').addEventListener('click', () => save(false));
  $('task-name').addEventListener('keydown', e => { if (e.key === 'Enter') save(false); });
  $('btn-task-overwrite').addEventListener('click', () => save(true));
  $('btn-task-overwrite-cancel').addEventListener('click', () => { $('task-overwrite').hidden = true; msg(''); });
  refresh();

  // Re-render periodically so Run gating / reach follow the live state (cheap, small list).
  let lastKey = '';
  return {
    refresh,
    onState() {
      const st = ctx.getState();
      const b = st ? st.odom_T_body : null;
      const key = `${ctx.armBlock()}|${b ? [b.x, b.y, b.yaw].map(v => v.toFixed(2)).join(',') : ''}`;
      if (key !== lastKey) { lastKey = key; render(); }
    },
  };
}
