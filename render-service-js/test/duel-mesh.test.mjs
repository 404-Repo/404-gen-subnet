import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { staticValidate } from '../src/validator/index.js';
import { ValidationUnavailableError, validationPool } from '../src/validation-pool.js';

before(async () => { await validationPool.init(); });
after(async () => { await validationPool.shutdown(); });

async function validate(body, collectMesh = true) {
  const parsed = staticValidate(`export default function(THREE) { ${body} }`);
  assert.equal(parsed.passed, true, JSON.stringify(parsed.failures));
  return validationPool.validate(parsed.transformed, { collectMesh });
}

const TRIANGLE = `
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.Float32BufferAttribute([
    0, 0, 0, 0.125, 0, 0, 0, 0.125, 0,
  ], 3));
  geometry.setIndex([0, 1, 2]);
`;

test('final validation transfers the fitter mesh with texture, draw range and world transforms', async () => {
  const source = `
    ${TRIANGLE}
    const texture = new THREE.DataTexture(new Uint8Array([5, 6, 7, 255]), 1, 1);
    const material = new THREE.MeshStandardMaterial({ color: 0xff0000, map: texture });
    const mesh = new THREE.InstancedMesh(geometry, material, 2);
    mesh.setMatrixAt(1, new THREE.Matrix4().makeTranslation(0.25, 0, 0));
    mesh.setColorAt(1, new THREE.Color(0, 1, 0));
    const group = new THREE.Group();
    group.position.y = -0.125;
    group.add(mesh);
    return group;
  `;
  const preview = await validate(source, false);
  assert.equal(preview.passed, true);
  assert.equal(preview.mesh, undefined);
  const { mesh, ...report } = await validate(source);
  assert.deepEqual(report, preview);
  assert.ok(mesh instanceof Uint8Array);
  const words = new Uint32Array(mesh.buffer);
  const floats = new Float32Array(mesh.buffer);
  assert.deepEqual([...words.slice(0, 5)], [131305, 1, 1, 1, 0]);
  assert.deepEqual([...floats.slice(5, 19)], [1, 0, 0, 0, 0, 0, -1, 1, 1, 0, 0, 0, 0, 0]);
  assert.deepEqual([...words.slice(19, 26)], [1, 1, 4, 0, 1, 1, 0]);
  assert.deepEqual([...mesh.slice(140, 144)], [5, 6, 7, 255]);
  assert.deepEqual([...words.slice(36, 40)], [3, 3, 2, 1]);
  assert.deepEqual([...floats.slice(45, 50)], [0.125, 0, 0, 0, 0]);
  assert.deepEqual([...mesh.slice(220, 228)], [128, 128, 128, 0, 255, 255, 255, 255]);
  assert.deepEqual([...words.slice(61, 64)], [0, 1, 2]);
  assert.deepEqual([...floats.slice(95, 102)], [0.25, -0.125, 0, 1, 0, 1, 0]);
  assert.deepEqual([...words.slice(102)], [0, 3, 0]);
});

test('a box with five materials omits the unassigned sixth face from the fitter mesh', async () => {
  const box = `
    const geometry = new THREE.BoxGeometry(0.4, 0.4, 0.4);
    const m = new THREE.MeshStandardMaterial();
    const mesh = new THREE.Mesh(geometry, [m, m, m, m, m]);
  `;
  const partial = await validate(`${box} return mesh;`);
  const explicit = await validate(`${box} geometry.groups.pop(); return mesh;`);
  assert.equal(partial.passed, true);
  assert.deepEqual(partial.mesh, explicit.mesh);
});

test('only meshes on the camera layer contribute, even with a parent on another layer', async () => {
  const scene = `
    ${TRIANGLE}
    const child = new THREE.Mesh(geometry);
    child.layers.enable(1);
    const parent = new THREE.Mesh(geometry);
    parent.layers.set(1);
    parent.add(child);
  `;
  const nested = await validate(`${scene} return parent;`);
  const child = await validate(`${scene} return child;`);
  assert.equal(nested.passed, true);
  assert.deepEqual(nested.mesh, child.mesh);
});

test('byte, float and half-float maps encode the same clamped RGBA values', async () => {
  async function encode(data, type) {
    const result = await validate(`
      ${TRIANGLE}
      const map = new THREE.DataTexture(${data}, 1, 1, THREE.RGBAFormat, THREE.${type});
      return new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({ map, alphaTest: 0.5 }));
    `);
    assert.equal(result.passed, true);
    return result.mesh;
  }
  const bytes = await encode('new Uint8Array([255, 0, 128, 255])', 'UnsignedByteType');
  // Half-float bit patterns for 2, -1, 0.5 and 1.
  const half = await encode('new Uint16Array([0x4000, 0xbc00, 0x3800, 0x3c00])', 'HalfFloatType');
  assert.deepEqual(half, bytes);
  assert.deepEqual(await encode('new Float32Array([2, -1, 0.5, 1])', 'FloatType'), bytes);
});

test('a scene containing only points reports zero triangles to the fitter', async () => {
  const { mesh, passed } = await validate(`${TRIANGLE} return new THREE.Points(geometry);`);
  assert.equal(passed, true);
  assert.deepEqual([...new Uint32Array(mesh.buffer)], [131305, 0, 0, 0, 1]);
});

test('mesh collection starts only after the scene has passed validation', async () => {
  const result = await validate('return new THREE.Mesh(new THREE.BoxGeometry(2, 2, 2));');
  assert.equal(result.passed, false);
  assert.equal(result.failures[0].rule, 'BOUNDING_BOX_OUT_OF_RANGE');
  assert.equal(result.mesh, undefined);
});

test('a failure while extracting an accepted scene is a service error', async () => {
  const source = `
    ${TRIANGLE}
    const mesh = new THREE.Mesh(geometry);
    mesh.traverseVisible = function() { throw new Error('test extraction failure'); };
    return mesh;
  `;
  assert.equal((await validate(source, false)).passed, true);
  await assert.rejects(validate(source), ValidationUnavailableError);
});
