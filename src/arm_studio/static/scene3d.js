// three.js view in the odom frame (z up): point cloud coloured by height above
// ground, Spot body box, hand axes, ghost gripper at the target, reach circle.
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { MAX_REACH_M } from './orient.js';

const BODY_SIZE = [1.1, 0.5, 0.2];      // Spot body box (x, y, z) in metres
const COLOR_SPAN_M = 1.5;               // height above ground mapped blue -> red
const DRAG_PX = 4;                      // pointer travel that counts as an orbit drag, not a click

function setPose(obj, x, y, z, q) {
  obj.position.set(x, y, z);
  if (q) obj.quaternion.set(q.x, q.y, q.z, q.w);
}

export class Scene3D {
  constructor(container, { onPick } = {}) {
    this.container = container;
    this.onPick = onPick;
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

    this._resizeObserver = new ResizeObserver(() => this._resize());
    this._resizeObserver.observe(container);
    this._resize();

    this.raycaster = new THREE.Raycaster();
    this.raycaster.params.Points.threshold = 0.03;
    const el = this.renderer.domElement;
    el.addEventListener('pointerdown', e => { this._down = [e.clientX, e.clientY]; });
    el.addEventListener('click', e => this._onClick(e));
    this._tick();
  }

  _build() {
    // Ground grid (moved to ground_z_odom on each state update).
    this.grid = new THREE.GridHelper(12, 24, 0x444444, 0x2a2a2a);
    this.grid.rotateX(Math.PI / 2);
    this.scene.add(this.grid);

    // Body: translucent box + a nose marker at the front.
    this.body = new THREE.Group();
    const box = new THREE.Mesh(new THREE.BoxGeometry(...BODY_SIZE),
      new THREE.MeshBasicMaterial({ color: 0xf6e05e, transparent: true, opacity: 0.35 }));
    const edges = new THREE.LineSegments(new THREE.EdgesGeometry(box.geometry),
      new THREE.LineBasicMaterial({ color: 0xf6e05e }));
    const nose = new THREE.Mesh(new THREE.BoxGeometry(0.08, 0.3, 0.12),
      new THREE.MeshBasicMaterial({ color: 0xed8936 }));
    nose.position.set(BODY_SIZE[0] / 2, 0, 0);
    this.body.add(box, edges, nose);
    this.body.visible = false;
    this.scene.add(this.body);

    // Reach circle on the ground around the body.
    const pts = [];
    for (let i = 0; i < 96; i++) {
      const a = (i / 96) * Math.PI * 2;
      pts.push(new THREE.Vector3(MAX_REACH_M * Math.cos(a), MAX_REACH_M * Math.sin(a), 0));
    }
    this.reach = new THREE.LineLoop(new THREE.BufferGeometry().setFromPoints(pts),
      new THREE.LineBasicMaterial({ color: 0x63b3ed, transparent: true, opacity: 0.7 }));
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
    this.reach.position.set(b.x, b.y, this.groundZ + 0.005);
    this.reach.visible = true;
    const h = st.hand.odom;
    setPose(this.hand, h.x, h.y, h.z, h);
    this.hand.visible = true;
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

  // preview: null, or {p, q, hover, final, problem}.
  setTarget(preview) {
    const on = !!preview;
    this.targetMarker.visible = this.ghost.visible = this.hover.visible = this.hoverLine.visible = on;
    if (!on) return;
    const { p, q, hover, final, problem } = preview;
    this.targetMarker.position.set(p[0], p[1], p[2]);
    setPose(this.ghost, final[0], final[1], final[2], q);
    const color = problem ? 0xfc8181 : 0x68d391;
    this.ghostMat.color.set(color);
    this.ghostLineMat.color.set(color);
    this.hover.position.set(hover[0], hover[1], hover[2]);
    this.hoverLine.geometry.setFromPoints([new THREE.Vector3(...hover), new THREE.Vector3(...final)]);
    this.hoverLine.computeLineDistances();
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
    if (this._down && Math.hypot(e.clientX - this._down[0], e.clientY - this._down[1]) > DRAG_PX) return;
    if (!this.points || !this.onPick) return;
    const rect = this.renderer.domElement.getBoundingClientRect();
    const ndc = new THREE.Vector2(((e.clientX - rect.left) / rect.width) * 2 - 1,
                                  -(((e.clientY - rect.top) / rect.height) * 2 - 1));
    this.raycaster.setFromCamera(ndc, this.camera);
    const hit = this.raycaster.intersectObject(this.points)[0];   // sorted: nearest to camera first
    if (!hit) return;
    const a = this.points.geometry.attributes.position.array, i = hit.index * 3;
    this.onPick([a[i], a[i + 1], a[i + 2]]);
  }
}
