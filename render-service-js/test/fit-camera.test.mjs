import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import * as THREE from 'three';
import { encodeDuelMesh } from '../src/duel-mesh.js';

const fitter = fileURLToPath(new URL('../native/fit-camera', import.meta.url));

function reference(vertical = false) {
  const rgb = Buffer.alloc(96 * 96 * 3, 255);
  for (let y = 0; y < 96; y++) {
    for (let x = 0; x < 96; x++) {
      if (Math.abs(x - 48) < (vertical ? 15 : 40) && Math.abs(y - 48) < (vertical ? 40 : 15)) {
        const offset = (y * 96 + x) * 3;
        rgb.fill(0, offset + 1, offset + 3);
      }
    }
  }
  return rgb;
}

function run(rgb, mesh) {
  return spawnSync(fitter, { input: Buffer.concat([rgb, mesh]), encoding: 'utf8' });
}

function fit(scene, vertical) {
  const { status, stderr, stdout } = run(reference(vertical), encodeDuelMesh(scene));
  assert.equal(status, 0, stderr);
  return JSON.parse(stdout);
}

test('the fitted camera rotates the same red box to match the reference', () => {
  const scene = new THREE.Mesh(new THREE.BoxGeometry(0.8, 0.3, 0.04), new THREE.MeshBasicMaterial({ color: 0xff0000 }));
  const horizontal = fit(scene, false);
  const vertical = fit(scene, true);
  assert.deepEqual(horizontal, { az: 0, el: 20, roll: 0, distance: 4.2 });
  assert.equal(Math.abs(vertical.roll), 90);
  assert.deepEqual(fit(scene, true), vertical);
});

test('instance color survives disabled vertex RGB and alpha', () => {
  const geometry = new THREE.BoxGeometry(0.8, 0.3, 0.04);
  const material = new THREE.MeshBasicMaterial({ alphaTest: 0.5 });
  const scene = new THREE.InstancedMesh(geometry, material, 1);
  scene.setColorAt(0, new THREE.Color(0xff0000));
  const red = fit(new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({ color: 0xff0000 })));
  const count = geometry.attributes.position.count;

  geometry.setAttribute('color', new THREE.Float32BufferAttribute(new Float32Array(count * 3), 3));
  assert.deepEqual(fit(scene), red);
  material.vertexColors = true;
  assert.notDeepEqual(fit(scene), red);

  const rgba = new THREE.Float32BufferAttribute(new Float32Array(count * 4).fill(1), 4);
  for (let i = 0; i < count; i++) rgba.setW(i, 0);
  geometry.setAttribute('color', rgba);
  material.vertexColors = false;
  assert.deepEqual(fit(scene), red);
  material.vertexColors = true;
  assert.deepEqual(fit(scene), { az: 0, el: 14, roll: 0, distance: 4.536 });
});

for (const source of ['vertex', 'map']) {
  test(`opaque camera fitting ignores ${source} alpha unless it cuts out the surface`, () => {
    function cube(alpha, options) {
      const geometry = new THREE.BoxGeometry(0.65, 0.65, 0.65);
      const rgba = new THREE.Float32BufferAttribute(new Float32Array(geometry.attributes.position.count * 4), 4);
      for (let i = 0; i < rgba.count; i++) {
        const red = i < 4 ? 1 : 0;
        rgba.setXYZW(i, red, 0, 1 - red, source === 'vertex' ? alpha : 1);
      }
      geometry.setAttribute('color', rgba);
      const map = source === 'map' ? new THREE.DataTexture(new Uint8Array([255, 255, 255, alpha * 255]), 1, 1) : null;
      return new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({ vertexColors: true, map, ...options }));
    }

    const opaque = fit(cube(1));
    const empty = fit(new THREE.Group());
    assert.deepEqual(fit(cube(0, { alphaTest: 0.5 })), empty);
    assert.deepEqual(fit(cube(0.6, { opacity: 0.75, alphaTest: 0.5 })), empty);
    assert.notDeepEqual(fit(cube(0.6, { transparent: true })), fit(cube(1, { transparent: true })));
    assert.deepEqual(fit(cube(0)), opaque);
    assert.deepEqual(fit(cube(0.6, { alphaTest: 0.5 })), opaque);
    assert.deepEqual(fit(cube(1, { alphaTest: 1 })), opaque);
  });
}

test('transparent and cutout shells leave the fitted camera unchanged', () => {
  const scene = new THREE.Group();
  const red = new THREE.MeshBasicMaterial({ color: 0xff0000 });
  const blue = new THREE.MeshBasicMaterial({ color: 0x0000ff });
  scene.add(new THREE.Mesh(new THREE.BoxGeometry(0.52, 0.52, 0.52), [red, blue, blue, blue, blue, blue]));
  const expected = fit(scene);

  const map = new THREE.DataTexture(new Uint8Array([255, 255, 255, 0]), 1, 1);
  const atlas = new THREE.DataTexture(new Uint8Array([255, 0, 0, 0, 255, 255, 255, 255]), 2, 1);
  atlas.repeat.x = 0.25; // Only the first texel is used.
  const mask = new THREE.DataTexture(new Uint8Array([255, 0, 255, 255]), 1, 1);
  const shell = new THREE.Mesh(new THREE.SphereGeometry(0.49, 32, 16));
  scene.add(shell);
  for (const options of [
    { map, transparent: true, depthWrite: false },
    { map, alphaTest: 0.5 },
    { opacity: 0.25, alphaTest: 0.5 },
    { map: atlas, transparent: true, depthWrite: false },
    { alphaMap: mask, alphaTest: 0.5 },
  ]) {
    shell.material = new THREE.MeshBasicMaterial(options);
    assert.deepEqual(fit(scene), expected);
  }
  mask.image.data[1] = 255; // Three.js reads the green channel of alphaMap.
  assert.notDeepEqual(fit(scene), expected);
});

test('scenes with no triangle area use the upright camera prior', () => {
  const points = new THREE.Points(new THREE.BufferGeometry().setFromPoints([new THREE.Vector3()]));
  const prior = { az: 0, el: 14, roll: 0, distance: 4.536 };
  assert.deepEqual(fit(points), prior);
  assert.deepEqual(fit(new THREE.Mesh(new THREE.PlaneGeometry(0, 0))), prior);
});

test('a non-finite UV on a flat axis preserves the other texture coordinate', () => {
  const geometry = new THREE.PlaneGeometry(0.8, 0.3);
  const uv = geometry.attributes.uv;
  for (let i = 0; i < uv.count; i++) uv.setXY(i, 0.75, 0);
  const map = new THREE.DataTexture(new Uint8Array([0, 0, 0, 0, 255, 0, 0, 255]), 2, 1);
  const scene = new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({ map, alphaTest: 0.5 }));
  const expected = fit(scene, true);
  assert.equal(Math.abs(expected.roll), 90);

  for (let i = 0; i < uv.count; i++) uv.setY(i, NaN);
  assert.deepEqual(fit(scene, true), expected);
});

test('non-finite triangles keep their sample slots without projecting invalid coordinates', () => {
  const scene = new THREE.Group();
  scene.add(new THREE.Mesh(new THREE.BoxGeometry(0.8, 0.3, 0.04), new THREE.MeshBasicMaterial({ color: 0xff0000 })));
  const invalid = new THREE.PlaneGeometry(0.1, 0.1);
  invalid.attributes.position.setX(0, NaN);
  invalid.attributes.uv.setX(0, NaN);
  const map = new THREE.DataTexture(new Uint8Array([0, 0, 255, 255]), 1, 1);
  scene.add(new THREE.Mesh(invalid, new THREE.MeshBasicMaterial({ map })));
  assert.equal(Math.abs(fit(scene, true).roll), 90);
});

test('indices outside the draw range do not affect camera fitting', () => {
  const geometry = new THREE.PlaneGeometry(0.8, 0.3);
  const scene = new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({ color: 0xff0000 }));
  const expected = fit(scene, true);
  geometry.setIndex([999, 999, 999, ...geometry.index.array, 999, 999, 999]);
  geometry.setDrawRange(3, 6);
  assert.deepEqual(fit(scene, true), expected);
});

test('truncated geometry and out-of-range indices fail without producing a camera', () => {
  const scene = new THREE.Mesh(new THREE.PlaneGeometry(0.5, 0.5));
  const truncated = encodeDuelMesh(scene).subarray(0, -1);
  scene.geometry.index.setX(0, 1000);
  for (const mesh of [truncated, encodeDuelMesh(scene)]) {
    const { status, stdout } = run(reference(), mesh);
    assert.equal(status, 1);
    assert.equal(stdout, '');
  }
});
