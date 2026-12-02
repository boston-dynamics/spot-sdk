// Mirror check of static/orient.js against utils/arm.py (expected values printed by Python).
// Run: node src/arm_studio/tests/js/test_orient.mjs   (Node >= 22: .js ES module detection)
import assert from 'assert';
import { orientationQuat, hoverAndFinal, reachProblem, bodyRelToOdom, odomToBodyRel,
         qAxes } from '../../static/orient.js';

const close = (a, b, msg) => a.forEach((v, i) => assert.ok(Math.abs(v - b[i]) < 1e-5,
  `${msg}: ${a} vs ${b}`));
// Quaternion sign is free (q == -q).
const qclose = (q, e, msg) => {
  const a = [q.w, q.x, q.y, q.z];
  const s = Math.sign(a.find(v => Math.abs(v) > 1e-9)) === Math.sign(e.find(v => Math.abs(v) > 1e-9)) ? 1 : -1;
  close(a.map(v => v * s), e, msg);
};

const P = [0.7, 0.1, 0.8];
const cases = [
  ['top_down', 0, 0, [0.5, 0.5, 0.5, -0.5], [0.7, 0.1, 0.95], [0.7, 0.1, 0.85]],
  ['top_down', 30, 0.5, [0.680806, 0.191059, 0.680806, -0.191059], [0.7, 0.1, 0.95], [0.7, 0.1, 0.85]],
  ['sideways', 0, 0, [1, 0, 0, 0], [0.55, 0.1, 0.8], [0.65, 0.1, 0.8]],
  ['sideways', -45, 1.2, [0.97859, 0, 0, 0.205819], [0.562708, 0.039576, 0.8], [0.654236, 0.079859, 0.8]],
  ['top_down', -90, -2.0, [-0.59501, 0.382051, -0.59501, -0.382051], [0.7, 0.1, 0.95], [0.7, 0.1, 0.85]],
];
for (const [mode, ang, yaw, q, hover, final] of cases) {
  const got = orientationQuat(mode, ang, yaw);
  qclose(got, q, `quat ${mode} ${ang} ${yaw}`);
  const hf = hoverAndFinal(P, got, 0.1, 0.05);
  close(hf.hover, hover, 'hover');
  close(hf.final, final, 'final');
}
// top_down at angle 0: gripper +x down, jaws (hand z) along body left/right.
const ax = qAxes(orientationQuat('top_down', 0, 0));
close(ax.x, [0, 0, -1], 'top_down x');
close(ax.z.map(Math.abs), [0, 1, 0], 'top_down z');

const body = { x: 1, y: 2, z: 0.5, yaw: 0.7 };
// Shoulder = (1 + 0.29 cos 0.7, 2 + 0.29 sin 0.7, 0.69); 1.15 m ahead of the body is in reach.
const ahead = d => [1 + d * Math.cos(0.7), 2 + d * Math.sin(0.7), 0.69];
assert.equal(reachProblem(ahead(1.2), body, 0), null);
assert.ok(/max reach is 0.98 m/.test(reachProblem(ahead(1.3), body, 0)));
assert.ok(/above ground/.test(reachProblem([1.5, 2, 0.01], body, 0)));
const rel = { forward_m: 0.75, left_m: -0.2, height_m: 0.74 };
const p = bodyRelToOdom(rel, body, -0.1);
const back = odomToBodyRel(p, body, -0.1);
close([back.forward_m, back.left_m, back.height_m], [0.75, -0.2, 0.74], 'roundtrip');
close([p[2]], [0.64], 'z');
console.log('orient.js: all checks passed');
