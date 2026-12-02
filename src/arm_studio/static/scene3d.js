// three.js view in the odom frame (z up): point cloud coloured by height above
// ground, Spot body box, hand axes, ghost gripper at the target, reach circle.
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { TransformControls } from 'three/addons/controls/TransformControls.js';
import { MAX_REACH_M, MAX_WALK_M, shoulderOdom } from './orient.js';

// Simple Spot model (metres, body frame: x forward, y left, z up). Legs are bent to the
// live foot positions with two-segment geometry; the arm is drawn shoulder -> elbow -> hand.
const BODY_SIZE = [0.88, 0.24, 0.17];
const HIPS = [[0.298, 0.11], [0.298, -0.11], [-0.298, 0.11], [-0.298, -0.11]];  // FL FR HL HR
const THIGH_M = 0.32, SHIN_M = 0.37, LEG_R = 0.03;
const SHOULDER = [0.29, 0, 0.17];
const UPPER_ARM_M = 0.34, FOREARM_M = 0.41, HAND_BACK_M = 0.19, ARM_R = 0.03;
const SPOT_YELLOW = 0xf6c344, SPOT_DARK = 0x2d2d2d;
const UP = new THREE.Vector3(0, 1, 0);
const COLOR_SPAN_M = 1.5;               // height above ground mapped blue -> red
const DRAG_PX = 4;                      // pointer travel that counts as an orbit drag, not a click
const DRAFT_SNAP_M = 0.01;              // marker drag snaps to 1 cm
const DRAFT_COLOR = 0xf6ad55;           // uncommitted marker / ghost
const OK_COLOR = 0x68d391, BAD_COLOR = 0xfc8181;

// Stretch a unit-height cylinder (along its y axis) between points a and b.
function link(mesh, a, b) {
  const d = new THREE.Vector3().subVectors(b, a);
  const len = d.length();
  mesh.visible = len > 1e-4;
  if (!mesh.visible) return;
  mesh.position.copy(a).addScaledVector(d, 0.5);
  mesh.scale.set(1, len, 1);
  mesh.quaternion.setFromUnitVectors(UP, d.divideScalar(len));
}

// Middle joint of a two-segment chain from a to c (lengths l1, l2), bent towards `bend`.
function midJoint(a, c, l1, l2, bend) {
  const d = new THREE.Vector3().subVectors(c, a);
  const L = Math.min(Math.max(d.length(), 1e-4), l1 + l2 - 1e-4);
  d.normalize();
  const cosA = Math.min(1, Math.max(-1, (l1 * l1 + L * L - l2 * l2) / (2 * l1 * L)));
  const n = bend.clone().addScaledVector(d, -bend.dot(d));
  if (n.lengthSq() < 1e-8) n.set(0, 0, 1).addScaledVector(d, -d.z);
  n.normalize();
  return a.clone().addScaledVector(d, l1 * cosA).addScaledVector(n, l1 * Math.sqrt(1 - cosA * cosA));
}

function setPose(obj, x, y, z, q) {
  obj.position.set(x, y, z);
  // q: an /api/state pose ({qx, qy, qz, qw}) or an orient.js quaternion ({x, y, z, w}).
  if (q && 'qw' in q) obj.quaternion.set(q.qx, q.qy, q.qz, q.qw);
  else if (q) obj.quaternion.set(q.x, q.y, q.z, q.w);
}

export class Scene3D {
  constructor(container, { onPick, onDraftMove, onGoal, onObjectPick, onObjectMove } = {}) {
    this.container = container;
    this.onObjectPick = onObjectPick;
    this.onObjectMove = onObjectMove;
    this.objectArmed = false;
    this.onPick = onPick;
    this.onDraftMove = onDraftMove;
    this.onGoal = onGoal;
    this.goalArmed = false;
    this._goalStart = null;
    this.groundZ = 0;
    this.fitted = false;

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(0x0f1116);
    this.camera = new THREE.PerspectiveCamera(60, 1, 0.02, 200);
    this.camera.up.set(0, 0, 1);
    this.renderer = new THREE.WebGLRenderer({ antialias: true });
    this.renderer.setPixelRatio(window.devicePixelRatio || 1);
    container.appendChild(this.renderer.domElement);
    this.scene.add(new THREE.AmbientLight(0xffffff, 0.9));

    this._build();

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.camera.position.set(-1.8, -2.2, 2.0);
    this.controls.target.set(0.6, 0, 0.4);
    this.controls.update();

    // Draggable marker: arrows along body forward / left / up (local space, yawed to the body).
    this.drag = new TransformControls(this.camera, this.renderer.domElement);
    this.drag.setSpace('local');
    this.drag.setTranslationSnap(DRAFT_SNAP_M);
    this.drag.setSize(1.1);
    this.drag.addEventListener('dragging-changed', e => {
      this.controls.enabled = !e.value;
      if (e.value) this._gizmoDragged = true;
    });
    this.drag.addEventListener('objectChange', () => {
      const q = this.draftMarker.position;
      if (this.onDraftMove) this.onDraftMove([q.x, q.y, q.z]);
    });
    this.scene.add(this.drag);

    // Ghost object box: its own move handle (the marker keeps the first one).
    this.objDrag = new TransformControls(this.camera, this.renderer.domElement);
    this.objDrag.setSpace('local');
    this.objDrag.setTranslationSnap(DRAFT_SNAP_M);
    this.objDrag.setSize(0.9);
    this.objDrag.addEventListener('dragging-changed', e => {
      this.controls.enabled = !e.value;
      if (e.value) this._gizmoDragged = true;
    });
    this.objDrag.addEventListener('objectChange', () => {
      const q = this.objGroup.position;
      if (this.onObjectMove) this.onObjectMove([q.x, q.y, q.z]);
    });
    this.scene.add(this.objDrag);

    this._resizeObserver = new ResizeObserver(() => this._resize());
    this._resizeObserver.observe(container);
    this._resize();

    this.raycaster = new THREE.Raycaster();
    this.raycaster.params.Points.threshold = 0.03;
    const el = this.renderer.domElement;
    el.addEventListener('pointerdown', e => {
      this._down = [e.clientX, e.clientY];
      // Pressing a handle is never a pick.
      this._gizmoDragged = this.drag.axis !== null || this.objDrag.axis !== null;
    });
    el.addEventListener('click', e => this._onClick(e));
    el.addEventListener('pointerdown', e => this._goalDown(e));
    el.addEventListener('pointermove', e => this._goalMove(e));
    el.addEventListener('pointerup', e => this._goalUp(e));
    this._tick();
  }

  _build() {
    // Ground grid (moved to ground_z_odom on each state update).
    this.grid = new THREE.GridHelper(12, 24, 0x444444, 0x2a2a2a);
    this.grid.rotateX(Math.PI / 2);
    this.scene.add(this.grid);

    // Spot: body (with a dark front face so the heading is obvious), legs, arm.
    const yellow = new THREE.MeshLambertMaterial({ color: SPOT_YELLOW });
    const dark = new THREE.MeshLambertMaterial({ color: SPOT_DARK });
    this.body = new THREE.Group();
    const box = new THREE.Mesh(new THREE.BoxGeometry(...BODY_SIZE), yellow);
    const edges = new THREE.LineSegments(new THREE.EdgesGeometry(box.geometry),
      new THREE.LineBasicMaterial({ color: 0x1a1a1a }));
    const face = new THREE.Mesh(new THREE.BoxGeometry(0.06, BODY_SIZE[1] * 0.9, BODY_SIZE[2] * 0.8), dark);
    face.position.set(BODY_SIZE[0] / 2 + 0.02, 0, 0);
    const rear = new THREE.Mesh(new THREE.BoxGeometry(0.04, BODY_SIZE[1] * 0.9, BODY_SIZE[2] * 0.8), dark);
    rear.position.set(-BODY_SIZE[0] / 2 - 0.015, 0, 0);
    this.body.add(box, edges, face, rear);
    this.legs = HIPS.map(([hx, hy]) => {
      const hip = new THREE.Vector3(hx, hy, 0);
      const thigh = new THREE.Mesh(new THREE.CylinderGeometry(LEG_R, LEG_R * 0.8, 1, 10), yellow);
      const shin = new THREE.Mesh(new THREE.CylinderGeometry(LEG_R * 0.7, LEG_R * 0.45, 1, 10), dark);
      const knee = new THREE.Mesh(new THREE.SphereGeometry(LEG_R * 1.05, 10, 8), dark);
      const foot = new THREE.Mesh(new THREE.SphereGeometry(LEG_R * 0.9, 10, 8), dark);
      this.body.add(thigh, shin, knee, foot);
      return { hip, thigh, shin, knee, foot };
    });
    this.body.visible = false;
    this.scene.add(this.body);
    this.scene.add(new THREE.DirectionalLight(0xffffff, 1.2).translateZ(5).translateX(-2));

    this.armGroup = new THREE.Group();
    this.upperArm = new THREE.Mesh(new THREE.CylinderGeometry(ARM_R, ARM_R, 1, 10), dark);
    this.forearm = new THREE.Mesh(new THREE.CylinderGeometry(ARM_R * 0.85, ARM_R * 0.75, 1, 10), dark);
    this.wristLink = new THREE.Mesh(new THREE.CylinderGeometry(ARM_R * 0.7, ARM_R * 0.6, 1, 10), yellow);
    this.elbow = new THREE.Mesh(new THREE.SphereGeometry(ARM_R * 1.2, 10, 8), yellow);
    this.armGroup.add(this.upperArm, this.forearm, this.wristLink, this.elbow);
    this.armGroup.visible = false;
    this.scene.add(this.armGroup);

    // Arm reach (sphere around the arm base): a ring at shoulder height (widest) and a
    // ring on the floor; both unit circles scaled per state update.
    const pts = [];
    for (let i = 0; i < 96; i++) {
      const a = (i / 96) * Math.PI * 2;
      pts.push(new THREE.Vector3(Math.cos(a), Math.sin(a), 0));
    }
    const ring = opacity => new THREE.LineLoop(new THREE.BufferGeometry().setFromPoints(pts),
      new THREE.LineBasicMaterial({ color: 0x63b3ed, transparent: true, opacity }));
    this.reach = new THREE.Group();
    this.reachTop = ring(0.35);
    this.reachFloor = ring(0.8);
    this.reach.add(this.reachTop, this.reachFloor);
    this.reach.visible = false;
    this.scene.add(this.reach);

    // Live hand axes.
    this.hand = new THREE.AxesHelper(0.15);
    this.hand.visible = false;
    this.scene.add(this.hand);

    // Target point (where the object bottom / fingertips should land).
    this.targetMarker = new THREE.Mesh(new THREE.SphereGeometry(0.015, 12, 8),
      new THREE.MeshBasicMaterial({ color: 0xffffff }));
    this.targetMarker.visible = false;
    this.scene.add(this.targetMarker);

    // Uncommitted target the user drags with the move handle.
    this.draftMarker = new THREE.Mesh(new THREE.SphereGeometry(0.03, 16, 12),
      new THREE.MeshBasicMaterial({ color: DRAFT_COLOR, transparent: true, opacity: 0.85 }));
    this.draftMarker.visible = false;
    this.scene.add(this.draftMarker);

    // Ghost gripper at the final hand pose: box behind the hand origin, axis line along
    // gripper +x, a bar along hand z showing the jaw-opening direction.
    this.ghost = new THREE.Group();
    this.ghostMat = new THREE.MeshBasicMaterial({ color: 0x68d391, transparent: true, opacity: 0.45 });
    const gbox = new THREE.Mesh(new THREE.BoxGeometry(0.14, 0.07, 0.06), this.ghostMat);
    gbox.position.set(-0.07, 0, 0);
    this.ghostLineMat = new THREE.LineBasicMaterial({ color: 0x68d391 });
    const axis = new THREE.Line(new THREE.BufferGeometry().setFromPoints(
      [new THREE.Vector3(-0.2, 0, 0), new THREE.Vector3(0.12, 0, 0)]), this.ghostLineMat);
    const jaw = new THREE.Mesh(new THREE.BoxGeometry(0.012, 0.012, 0.12),
      new THREE.MeshBasicMaterial({ color: 0xf687b3 }));
    jaw.position.set(0.02, 0, 0);
    this.ghost.add(gbox, axis, jaw);
    this.ghost.visible = false;
    this.scene.add(this.ghost);

    // Ghost object (to pick): unit box scaled to the object size, axes along the body.
    this.objGroup = new THREE.Group();
    this.objBox = new THREE.Mesh(new THREE.BoxGeometry(1, 1, 1),
      new THREE.MeshBasicMaterial({ color: 0xf687b3, transparent: true, opacity: 0.35, depthWrite: false }));
    this.objBox.add(new THREE.LineSegments(new THREE.EdgesGeometry(this.objBox.geometry),
      new THREE.LineBasicMaterial({ color: 0xf687b3 })));
    this.objGroup.add(this.objBox);
    this.objGroup.visible = false;
    this.scene.add(this.objGroup);

    // Walk goal: see-through body at the goal + heading arrow; walk range ring.
    this.goalGhost = new THREE.Group();
    const gb = new THREE.Mesh(new THREE.BoxGeometry(...BODY_SIZE),
      new THREE.MeshBasicMaterial({ color: 0x90cdf4, transparent: true, opacity: 0.25, depthWrite: false }));
    const ge = new THREE.LineSegments(new THREE.EdgesGeometry(gb.geometry),
      new THREE.LineBasicMaterial({ color: 0x90cdf4 }));
    this.goalArrow = new THREE.ArrowHelper(new THREE.Vector3(1, 0, 0), new THREE.Vector3(0, 0, 0),
      0.8, 0x90cdf4, 0.18, 0.12);
    this.goalGhost.add(gb, ge, this.goalArrow);
    this.goalGhost.visible = false;
    this.scene.add(this.goalGhost);
    const wpts = [];
    for (let i = 0; i < 128; i++) {
      const a = (i / 128) * Math.PI * 2;
      wpts.push(new THREE.Vector3(MAX_WALK_M * Math.cos(a), MAX_WALK_M * Math.sin(a), 0));
    }
    this.walkRing = new THREE.LineLoop(new THREE.BufferGeometry().setFromPoints(wpts),
      new THREE.LineDashedMaterial({ color: 0x90cdf4, dashSize: 0.1, gapSize: 0.08 }));
    this.walkRing.computeLineDistances();
    this.walkRing.visible = false;
    this.scene.add(this.walkRing);

    // Hover point (clearance back along the gripper axis) + line to the final pose.
    this.hover = new THREE.Mesh(new THREE.SphereGeometry(0.02, 12, 8),
      new THREE.MeshBasicMaterial({ color: 0x90cdf4, transparent: true, opacity: 0.4 }));
    this.hover.visible = false;
    this.scene.add(this.hover);
    this.hoverLine = new THREE.Line(new THREE.BufferGeometry().setFromPoints(
      [new THREE.Vector3(), new THREE.Vector3()]),
      new THREE.LineDashedMaterial({ color: 0x90cdf4, dashSize: 0.02, gapSize: 0.015 }));
    this.hoverLine.visible = false;
    this.scene.add(this.hoverLine);
  }

  // st: /api/state JSON.
  setState(st) {
    const b = st.odom_T_body;
    this.groundZ = st.ground_z_odom;
    this.grid.position.set(b.x, b.y, this.groundZ - 0.002);
    setPose(this.body, b.x, b.y, b.z, b);
    this.body.visible = true;
    const sh = shoulderOdom(b);
    this.reachTop.position.set(sh[0], sh[1], sh[2]);
    this.reachTop.scale.setScalar(MAX_REACH_M);
    const dz = sh[2] - this.groundZ;
    const rFloor = Math.sqrt(Math.max(0, MAX_REACH_M * MAX_REACH_M - dz * dz));
    this.reachFloor.position.set(sh[0], sh[1], this.groundZ + 0.005);
    this.reachFloor.scale.setScalar(Math.max(rFloor, 1e-3));
    this.reach.visible = true;
    const h = st.hand.odom;
    setPose(this.hand, h.x, h.y, h.z, h);
    this.hand.visible = true;
    this._updateSpot(st);
    this.bodyPose = b;
    this.walkRing.position.set(b.x, b.y, this.groundZ + 0.01);
    if (!this.fitted) {
      this.fitted = true;
      const c = Math.cos(b.yaw), s = Math.sin(b.yaw);
      const tx = b.x + 0.6 * c, ty = b.y + 0.6 * s, tz = this.groundZ + 0.4;
      this.controls.target.set(tx, ty, tz);
      // Behind and to the right of the robot, looking forward and down.
      this.camera.position.set(tx - 2.4 * c + 1.4 * s, ty - 2.4 * s - 1.4 * c, tz + 1.6);
      this.controls.update();
    }
  }

  _updateSpot(st) {
    const feet = st.feet_body || [];
    const back = new THREE.Vector3(-1, 0, 0);   // Spot's knees point backwards
    this.legs.forEach((leg, i) => {
      const f = feet[i];
      const parts = [leg.thigh, leg.shin, leg.knee, leg.foot];
      if (!f) { parts.forEach(m => { m.visible = false; }); return; }
      const foot = new THREE.Vector3(...f);
      const knee = midJoint(leg.hip, foot, THIGH_M, SHIN_M, back);
      link(leg.thigh, leg.hip, knee);
      link(leg.shin, knee, foot);
      leg.knee.position.copy(knee);
      leg.foot.position.copy(foot);
      parts.forEach(m => { m.visible = true; });
    });
    // Arm in odom: shoulder on the body, wrist behind the hand along the gripper axis.
    this.body.updateMatrixWorld();
    const shoulder = new THREE.Vector3(...SHOULDER).applyMatrix4(this.body.matrixWorld);
    const h = st.hand.odom;
    const hand = new THREE.Vector3(h.x, h.y, h.z);
    const axis = new THREE.Vector3(1, 0, 0).applyQuaternion(new THREE.Quaternion(h.qx, h.qy, h.qz, h.qw));
    const wrist = hand.clone().addScaledVector(axis, -HAND_BACK_M);
    const up = new THREE.Vector3(0, 0, 1);       // elbow bends upwards
    const elbow = midJoint(shoulder, wrist, UPPER_ARM_M, FOREARM_M, up);
    link(this.upperArm, shoulder, elbow);
    link(this.forearm, elbow, wrist);
    link(this.wristLink, wrist, hand);
    this.elbow.position.copy(elbow);
    this.armGroup.visible = true;
  }

  setPoints(arr) {
    if (this.points) {
      this.scene.remove(this.points);
      this.points.geometry.dispose();
      this.points.material.dispose();
      this.points = null;
    }
    if (!arr || !arr.length) return;
    const colors = new Float32Array(arr.length);
    for (let i = 0; i < arr.length; i += 3) {
      const t = Math.min(1, Math.max(0, (arr[i + 2] - this.groundZ) / COLOR_SPAN_M));
      colors[i] = Math.min(1, Math.max(0, 2 * t - 1));       // blue (low) -> green -> red (high)
      colors[i + 1] = Math.max(0, 1 - Math.abs(2 * t - 1));
      colors[i + 2] = Math.min(1, Math.max(0, 1 - 2 * t));
    }
    const geom = new THREE.BufferGeometry();
    geom.setAttribute('position', new THREE.BufferAttribute(arr, 3));
    geom.setAttribute('color', new THREE.BufferAttribute(colors, 3));
    this.points = new THREE.Points(geom, new THREE.PointsMaterial({
      size: 2, vertexColors: true, sizeAttenuation: false }));
    this.scene.add(this.points);
  }

  // p: [x, y, z] odom or null; yaw: body yaw so the handle arrows point forward/left/up.
  setDraft(p, yaw) {
    if (!p) {
      this.drag.detach();
      this.draftMarker.visible = false;
      return;
    }
    if (!this.drag.dragging) this.draftMarker.position.set(p[0], p[1], p[2]);
    if (yaw != null) this.draftMarker.rotation.set(0, 0, yaw);
    this.draftMarker.visible = true;
    if (this.drag.object !== this.draftMarker) this.drag.attach(this.draftMarker);
  }

  // preview: null, or {p, q, hover, final, problem, draft}.
  setTarget(preview) {
    const on = !!preview;
    this.targetMarker.visible = this.ghost.visible = this.hover.visible = this.hoverLine.visible = on;
    if (!on) return;
    const { p, q, hover, final, problem, draft } = preview;
    this.targetMarker.position.set(p[0], p[1], p[2]);
    setPose(this.ghost, final[0], final[1], final[2], q);
    const color = problem ? BAD_COLOR : (draft ? DRAFT_COLOR : OK_COLOR);
    this.ghostMat.color.set(color);
    this.ghostLineMat.color.set(color);
    this.hover.position.set(hover[0], hover[1], hover[2]);
    this.hoverLine.geometry.setFromPoints([new THREE.Vector3(...hover), new THREE.Vector3(...final)]);
    this.hoverLine.computeLineDistances();
  }

  // --- ghost object ----------------------------------------------------------------
  // Next cloud click places the object (its top at the clicked point) instead of the marker.
  armObjectPick(on) {
    this.objectArmed = on;
    this.renderer.domElement.style.cursor = on ? 'crosshair' : '';
  }

  // o: {center: [x, y, z], size: [forward, left, up], yaw} or null.
  setObject(o) {
    if (!o) {
      this.objDrag.detach();
      this.objGroup.visible = false;
      return;
    }
    if (!this.objDrag.dragging) this.objGroup.position.set(...o.center);
    this.objGroup.rotation.set(0, 0, o.yaw);
    this.objBox.scale.set(...o.size);
    this.objGroup.visible = true;
    if (this.objDrag.object !== this.objGroup) this.objDrag.attach(this.objGroup);
  }

  // --- walk goal (press on the floor = position, drag = heading) -----------------
  armGoal(on) {
    this.goalArmed = on;
    this._goalStart = null;
    this.controls.enabled = !on;          // the press-drag sets the goal instead of orbiting
    this.walkRing.visible = on || this.goalGhost.visible;
    this.renderer.domElement.style.cursor = on ? 'crosshair' : '';
  }

  // g: {x, y, yaw} in odom, or null.
  setGoal(g) {
    this.goalGhost.visible = !!g;
    this.walkRing.visible = !!g || this.goalArmed;
    if (!g) return;
    this.goalGhost.position.set(g.x, g.y, this.groundZ + 0.515);
    this.goalGhost.rotation.set(0, 0, g.yaw);
  }

  _floorHit(e) {
    const rect = this.renderer.domElement.getBoundingClientRect();
    const ndc = new THREE.Vector2(((e.clientX - rect.left) / rect.width) * 2 - 1,
                                  -(((e.clientY - rect.top) / rect.height) * 2 - 1));
    this.raycaster.setFromCamera(ndc, this.camera);
    const plane = new THREE.Plane(new THREE.Vector3(0, 0, 1), -this.groundZ);
    return this.raycaster.ray.intersectPlane(plane, new THREE.Vector3());
  }

  _goalDown(e) {
    if (!this.goalArmed || e.button !== 0) return;
    const p = this._floorHit(e);
    if (!p) return;
    this._goalStart = p;
    this._gizmoDragged = true;            // this press is not a cloud pick
    this.renderer.domElement.setPointerCapture(e.pointerId);
    const yaw = this.bodyPose ? this.bodyPose.yaw : 0;
    this._goal = { x: p.x, y: p.y, yaw };
    this.setGoal(this._goal);
  }

  _goalMove(e) {
    if (!this._goalStart) return;
    const p = this._floorHit(e);
    if (!p) return;
    const dx = p.x - this._goalStart.x, dy = p.y - this._goalStart.y;
    if (Math.hypot(dx, dy) < 0.05) return;  // tiny drag: keep the current heading
    this._goal.yaw = Math.atan2(dy, dx);
    this.setGoal(this._goal);
  }

  _goalUp(e) {
    if (!this._goalStart) return;
    this._goalStart = null;
    this.renderer.domElement.releasePointerCapture(e.pointerId);
    this.armGoal(false);
    if (this.onGoal) this.onGoal({ ...this._goal });
  }

  _resize() {
    const w = this.container.clientWidth, h = this.container.clientHeight;
    if (!w || !h) return;
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
  }

  _tick() {
    requestAnimationFrame(() => this._tick());
    this.controls.update();
    this.renderer.render(this.scene, this.camera);
  }

  _onClick(e) {
    if (this._gizmoDragged) return;
    if (this._down && Math.hypot(e.clientX - this._down[0], e.clientY - this._down[1]) > DRAG_PX) return;
    if (!this.points || (!this.onPick && !this.objectArmed)) return;
    const rect = this.renderer.domElement.getBoundingClientRect();
    const ndc = new THREE.Vector2(((e.clientX - rect.left) / rect.width) * 2 - 1,
                                  -(((e.clientY - rect.top) / rect.height) * 2 - 1));
    this.raycaster.setFromCamera(ndc, this.camera);
    const hit = this.raycaster.intersectObject(this.points)[0];   // sorted: nearest to camera first
    if (!hit) return;
    const a = this.points.geometry.attributes.position.array, i = hit.index * 3;
    const p = [a[i], a[i + 1], a[i + 2]];
    if (this.objectArmed) {
      this.armObjectPick(false);
      if (this.onObjectPick) this.onObjectPick(p);
      return;
    }
    this.onPick(p);
  }
}
