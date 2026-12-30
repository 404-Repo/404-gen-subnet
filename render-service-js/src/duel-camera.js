/** Fit a camera to the official target, then orbit in the fitted model's frame. */
import { execFile } from 'node:child_process';
import { pipeline } from 'node:stream/promises';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

import { RenderTimeoutError } from './render-pool.js';

const run = promisify(execFile);
const executable = fileURLToPath(new URL('../native/fit-camera', import.meta.url));
const radians = Math.PI / 180;

function basis(az, el, roll = 0) {
  const a = az * radians, e = el * radians, r = roll * radians;
  const { sin, cos } = Math;
  const x = [cos(a), 0, -sin(a)];
  const y = [-sin(a) * sin(e), cos(e), -cos(a) * sin(e)];
  return [
    x.map((v, i) => v * cos(r) + y[i] * sin(r)),
    y.map((v, i) => v * cos(r) - x[i] * sin(r)),
    [sin(a) * cos(e), sin(e), cos(a) * cos(e)],
  ];
}

export function duelCameras({ az, el, roll, distance }) {
  if (![az, el, roll, distance].every(Number.isFinite) || distance <= 1) {
    throw new Error('Invalid camera fit');
  }
  const [x, y, z] = basis(az, el, roll);
  const rotate = v => x.map((u, i) => u * v[0] + y[i] * v[1] + z[i] * v[2]);

  function camera(azimuth, elevation, radius = 4, fixed = false) {
    const [, up, direction] = basis(azimuth, elevation);
    return {
      up: fixed ? up : rotate(up),
      z: fixed ? direction : rotate(direction),
      radius,
      fov: 2 * Math.asin(1 / radius) * 1.02 / radians,
    };
  }

  // Row-major order in view.webp. The front view retains the submitted orientation.
  return [
    camera(0, 0, distance), camera(0, 0, 4, true), camera(-67, 12),
    camera(105, -26), camera(166, 24), camera(-24, 67),
  ];
}

export async function fitDuelCameras(reference, mesh, timeoutMs) {
  const result = run(executable, [], { timeout: timeoutMs, killSignal: 'SIGKILL' });
  try {
    const [{ stdout }] = await Promise.all([result, pipeline([reference, mesh], result.child.stdin)]);
    return duelCameras(JSON.parse(stdout));
  } catch (error) {
    if (error.killed) throw new RenderTimeoutError(timeoutMs);
    throw error;
  }
}
