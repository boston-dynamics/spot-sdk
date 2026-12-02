// Pure target math, mirrored from utils/arm.py and arm_studio/tasks.py.
// Quaternions are {w, x, y, z} (Hamilton product, same as bosdyn math_helpers.Quat).
// No DOM / three.js here so it can be tested with plain node.

export const MAX_REACH_M = 0.98;                 // utils/arm.py: sphere around the arm base
export const SHOULDER_IN_BODY_M = [0.29, 0, 0.19];  // utils/arm.py SHOULDER_IN_BODY_M
export const MAX_WALK_M = 3.0;                      // utils/walk.py MAX_WALK_M

// walk.walk_problem: null if the walk goal is acceptable, else the reason.
export function walkProblem(g, body) {
  const d = Math.hypot(g.x - body.x, g.y - body.y);
  return d > MAX_WALK_M ? `goal is ${d.toFixed(2)} m away; max walk is ${MAX_WALK_M.toFixed(1)} m` : null;
}
export const MIN_HAND_ABOVE_GROUND_M = 0.03;
export const SHOULDER_X_M = 0.29;   // server.SHOULDER_X_M (sideways auto heading)

const D2R = Math.PI / 180;

export function qmul(a, b) {
  return {
    w: a.w * b.w - a.x * b.x - a.y * b.y - a.z * b.z,
    x: a.w * b.x + a.x * b.w + a.y * b.z - a.z * b.y,
    y: a.w * b.y - a.x * b.z + a.y * b.w + a.z * b.x,
    z: a.w * b.z + a.x * b.y - a.y * b.x + a.z * b.w,
  };
}
export const qYaw = a => ({ w: Math.cos(a / 2), x: 0, y: 0, z: Math.sin(a / 2) });
export const qPitch = a => ({ w: Math.cos(a / 2), x: 0, y: Math.sin(a / 2), z: 0 });
export const qRoll = a => ({ w: Math.cos(a / 2), x: Math.sin(a / 2), y: 0, z: 0 });

// Columns of the rotation matrix: the rotated x, y, z axes.
export function qAxes(q) {
  const { w, x, y, z } = q;
  return {
    x: [1 - 2 * (y * y + z * z), 2 * (x * y + w * z), 2 * (x * z - w * y)],
    y: [2 * (x * y - w * z), 1 - 2 * (x * x + z * z), 2 * (y * z + w * x)],
    z: [2 * (x * z + w * y), 2 * (y * z - w * x), 1 - 2 * (x * x + y * y)],
  };
}

export const wrapDeg = a => ((((a + 180) % 360) + 360) % 360) - 180;

// arm.orientation_quat: top_down = yaw·pitch(+90°)·roll(+90°); sideways = yaw.
export function orientationQuat(mode, angleDeg, bodyYaw) {
  const yaw = qYaw(bodyYaw + angleDeg * D2R);
  if (mode === 'top_down') return qmul(qmul(yaw, qPitch(Math.PI / 2)), qRoll(Math.PI / 2));
  if (mode === 'sideways') return yaw;
  throw new Error(`unknown mode ${mode}`);
}

// server.resolve_constraint for sideways with angle "auto": heading shoulder -> target.
export function autoSidewaysAngle(p, body) {
  const sx = body.x + SHOULDER_X_M * Math.cos(body.yaw);
  const sy = body.y + SHOULDER_X_M * Math.sin(body.yaw);
  return wrapDeg((Math.atan2(p[1] - sy, p[0] - sx) - body.yaw) / D2R);
}

// arm.hover_and_final: final = p - axis*offset; hover = final - axis*clearance.
export function hoverAndFinal(p, q, clearanceM, objectOffsetM) {
  const a = qAxes(q).x;
  const final = p.map((v, i) => v - a[i] * objectOffsetM);
  const hover = final.map((v, i) => v - a[i] * clearanceM);
  return { hover, final };
}

// arm.shoulder_odom: arm base in odom (body yaw only).
export function shoulderOdom(body) {
  const [sx, sy, sz] = SHOULDER_IN_BODY_M, c = Math.cos(body.yaw), s = Math.sin(body.yaw);
  return [body.x + c * sx - s * sy, body.y + s * sx + c * sy, body.z + sz];
}

// arm.reach_problem: null if reachable, else the reason (same wording as the server).
export function reachProblem(p, body, groundZ) {
  const h = p[2] - groundZ;
  if (h < MIN_HAND_ABOVE_GROUND_M) {
    return `target is ${h.toFixed(2)} m above ground; hand must stay at least ` +
      `${MIN_HAND_ABOVE_GROUND_M.toFixed(2)} m above the ground`;
  }
  const s = shoulderOdom(body);
  const dist = Math.hypot(p[0] - s[0], p[1] - s[1], p[2] - s[2]);
  if (dist > MAX_REACH_M) {
    return `target is ${dist.toFixed(2)} m from the arm base; ` +
      `max reach is ${MAX_REACH_M.toFixed(2)} m`;
  }
  return null;
}

// tasks.to_odom: flat_body = body position with yaw only.
export function bodyRelToOdom(t, body, groundZ) {
  const c = Math.cos(body.yaw), s = Math.sin(body.yaw);
  return [body.x + c * t.forward_m - s * t.left_m,
          body.y + s * t.forward_m + c * t.left_m,
          groundZ + t.height_m];
}

// tasks.from_odom (inverse of bodyRelToOdom).
export function odomToBodyRel(p, body, groundZ) {
  const c = Math.cos(body.yaw), s = Math.sin(body.yaw);
  const dx = p[0] - body.x, dy = p[1] - body.y;
  return { forward_m: c * dx + s * dy, left_m: -s * dx + c * dy, height_m: p[2] - groundZ };
}
