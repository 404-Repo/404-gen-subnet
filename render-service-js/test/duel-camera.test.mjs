import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { duelCameras } from '../src/duel-camera.js';
import { renderPool } from '../src/render-pool.js';
import { server } from '../src/server.js';
import { validationPool } from '../src/validation-pool.js';

const source = `export default function(THREE) {
  return new THREE.Mesh(new THREE.BoxGeometry(0.6, 0.3, 0.2), new THREE.MeshStandardMaterial());
}`;
const reference = Buffer.alloc(96 * 96 * 3, 255).toString('base64');

function near(actual, expected) {
  assert.ok(Math.abs(actual - expected) < 1e-10, `${actual} != ${expected}`);
}

test('the fitted basis rotates the orbit while the fixed front stays upright', () => {
  const views = duelCameras({ az: 90, el: 0, roll: 90, distance: 3 });
  assert.equal(views.length, 6);
  near(views[0].z[0], 1);
  near(views[0].up[2], 1);
  near(views[0].fov, 2 * Math.asin(1 / 3) * 1.02 * 180 / Math.PI);
  near(views[1].z[2], 1);
  near(views[1].up[1], 1);
  const orbit = [[-67, 12], [105, -26], [166, 24], [-24, 67]];
  for (const [i, [az, el]] of orbit.entries()) {
    const view = views[i + 2];
    const a = az * Math.PI / 180, e = el * Math.PI / 180;
    near(view.z[0], Math.cos(a) * Math.cos(e));
    near(view.z[1], Math.sin(a) * Math.cos(e));
    near(view.z[2], Math.sin(e));
    near(view.up[2], Math.cos(e));
    assert.equal(view.radius, 4);
  }
});

before(async () => {
  await validationPool.init();
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
});

after(async () => {
  await new Promise(resolve => server.close(resolve));
  await validationPool.shutdown();
});

async function request(body, final = true) {
  return fetch(`http://127.0.0.1:${server.address().port}/render/duel?img_size=8&lighting=studio`, {
    method: 'POST',
    headers: final ? { 'X-Render-Purpose': 'final' } : {},
    body: JSON.stringify(body),
  });
}

test('final render validates the source and fits all six neutral views before browser rendering', async t => {
  const draw = t.mock.method(renderPool, 'renderViews', async (_, options) =>
    options.cameras.map((_, i) => Buffer.from([i])));
  const response = await request({ source, reference });
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.count, 6);
  assert.equal(result.img_size, 360);
  assert.deepEqual(result.images, [0, 1, 2, 3, 4, 5].map(i => Buffer.from([i]).toString('base64')));
  assert.equal(draw.mock.callCount(), 1);
  const [submitted, params] = draw.mock.calls[0].arguments;
  assert.equal(submitted, source);
  assert.equal(params.lighting, 'neutral');
  assert.equal(params.imgSize, 360);
  assert.equal(params.cameras.length, 6);
  assert.equal(params.cameras[1].z[2], 1);
  assert.equal(params.cameras[1].radius, 4);
});

test('final render skips undrawn materials on both individual meshes and groups', async t => {
  const draw = t.mock.method(renderPool, 'renderViews', async (_, options) =>
    options.cameras.map((_, i) => Buffer.from([i])));
  const scene = `export default function(THREE) {
    const root = new THREE.Group();
    const geometry = new THREE.BoxGeometry(0.6, 0.3, 0.2);
    const visible = new THREE.MeshBasicMaterial();
    root.add(new THREE.Mesh(geometry, [visible, 22]));
    root.add(new THREE.Mesh(geometry, 22));
    return root;
  }`;
  const response = await request({ source: scene, reference });
  assert.equal(response.status, 200, await response.text());
  assert.equal(draw.mock.calls[0].arguments[1].cameras.length, 6);
});

test('preview calls, bad references and rejected scenes do not reach browser rendering', async t => {
  const draw = t.mock.method(renderPool, 'renderViews', async () => []);
  for (const response of [
    await request({ source, reference }, false),
    await request({ source, reference: 'AAA=' }),
    await request({ source: source.replace('0.6', '2.0'), reference }),
  ]) {
    assert.equal(response.status, 422);
    await response.json();
  }
  assert.equal(draw.mock.callCount(), 0);
});
