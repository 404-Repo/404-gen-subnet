/** Encode the visible geometry of a validated scene for native/fit-camera.cpp.
 * Fields are little-endian uint32/float32 arrays or packed byte arrays, without padding.
 */
import * as THREE from 'three';

const MESH_FORMAT = 131305;
const COMPONENTS = ['getX', 'getY', 'getZ'];

function vertexData({ position, normal, color, uv }) {
  const coordinates = new Float32Array(position.count * 5);
  const attributes = new Uint8Array(position.count * 8);
  for (let i = 0; i < position.count; i++) {
    coordinates[i * 5] = position.getX(i);
    coordinates[i * 5 + 1] = position.getY(i);
    coordinates[i * 5 + 2] = position.getZ(i);
    if (uv) {
      coordinates[i * 5 + 3] = uv.getX(i);
      coordinates[i * 5 + 4] = uv.getY(i);
    }
    // One four-byte normal and one four-byte color. The fitter squares RGB to decode.
    for (let j = 0; j < 3; j++) {
      const component = COMPONENTS[j];
      attributes[i * 8 + j] = normal ? Math.round(normal[component](i) * 127) + 128 : 128;
      const channel = color ? Math.max(0, Math.min(1, color[component](i))) : 1;
      attributes[i * 8 + 4 + j] = Math.round(Math.sqrt(channel) * 255);
    }
    attributes[i * 8 + 7] = color?.itemSize === 4 ? Math.round(color.getW(i) * 255) : 255;
  }
  return [coordinates, attributes];
}

function instanceData(mesh) {
  const count = mesh.isInstancedMesh ? mesh.count : 1;
  const data = new Float32Array(count * 19);
  const matrix = new THREE.Matrix4();
  const color = new THREE.Color();
  for (let i = 0; i < count; i++) {
    let transform = mesh.matrixWorld;
    if (mesh.isInstancedMesh) {
      mesh.getMatrixAt(i, matrix);
      transform = matrix.premultiply(transform);
    }
    if (mesh.instanceColor) mesh.getColorAt(i, color);
    data.set(transform.elements, i * 19);
    color.toArray(data, i * 19 + 16);
  }
  return data;
}

export function encodeDuelMesh(root) {
  const materials = new Map();
  const textures = new Map();
  const objects = [];
  let skipped = 0;

  function textureId(texture) {
    if (!texture?.image?.data) return -1;
    if (textures.has(texture)) return textures.get(texture).id;
    const { width, height, data } = texture.image;
    const channels = data.length / (width * height);
    if (![1, 2, 3, 4].includes(channels)) return -1;
    if (texture.matrixAutoUpdate) texture.updateMatrix();
    const id = textures.size;
    const half = texture.type === THREE.HalfFloatType;
    const pixels = data.BYTES_PER_ELEMENT === 1 ? data : Uint8Array.from(data, value => {
      const channel = half ? THREE.DataUtils.fromHalfFloat(value) : value;
      return Math.round(THREE.MathUtils.clamp(channel, 0, 1) * 255);
    });
    textures.set(texture, {
      id,
      info: new Uint32Array([
        width, height, channels, texture.flipY,
        texture.wrapS === THREE.ClampToEdgeWrapping, texture.wrapT === THREE.ClampToEdgeWrapping,
        texture.colorSpace === THREE.SRGBColorSpace,
      ]),
      matrix: Float32Array.from(texture.matrix.elements),
      pixels,
    });
    return id;
  }

  function materialId(material) {
    if (materials.has(material)) return materials.get(material).id;
    const id = materials.size;
    const color = material.color || new THREE.Color(1, 1, 1);
    const emissive = material.emissive || new THREE.Color(0, 0, 0);
    const intensity = material.emissiveIntensity || 0;
    // Match the OPAQUE shader define in Three.js WebGLPrograms.
    const opaque = material.transparent === false && material.blending === THREE.NormalBlending &&
      material.alphaToCoverage === false;
    materials.set(material, {
      id,
      data: new Float32Array([
        color.r, color.g, color.b, emissive.r * intensity, emissive.g * intensity, emissive.b * intensity,
        textureId(material.alphaMap), opaque ? 1 : 0, material.opacity, material.transmission || 0,
        material.vertexColors ? 1 : 0, textureId(material.map), material.side || 0, material.alphaTest || 0,
      ]),
    });
    return id;
  }

  root.updateMatrixWorld(true);
  root.traverseVisible(mesh => {
    // The render camera uses layer 0. Children have their own layer masks.
    if (!mesh.layers.isEnabled(0)) return;
    if (!mesh.isMesh) {
      if (mesh.isLine || mesh.isPoints || mesh.isSprite) skipped++;
      return;
    }
    const { geometry, material } = mesh;
    const count = geometry.attributes.position?.count;
    if (!count) return;
    const indices = geometry.index ? Uint32Array.from(geometry.index.array) : new Uint32Array(0);
    const length = indices.length || count;
    const { start, count: drawCount } = geometry.drawRange;
    const end = Math.min(length, start + drawCount);
    const groups = [];
    if (Array.isArray(material)) {
      for (const group of geometry.groups) {
        const groupMaterial = material[group.materialIndex];
        if (!groupMaterial?.visible) continue;
        const a = Math.max(start, group.start);
        const b = Math.min(end, group.start + group.count);
        if (b > a) groups.push(a, b, materialId(groupMaterial));
      }
    } else if (material?.visible && end > start) {
      groups.push(start, end, materialId(material));
    }
    if (!groups.length) return;
    const instances = instanceData(mesh);
    objects.push([
      new Uint32Array([count, indices.length, instances.length / 19, groups.length / 3]),
      ...vertexData(geometry.attributes), indices, instances, Uint32Array.from(groups),
    ]);
  });

  const chunks = [new Uint32Array([MESH_FORMAT, objects.length, materials.size, textures.size, skipped])];
  for (const { data } of materials.values()) chunks.push(data);
  for (const { info, matrix, pixels } of textures.values()) chunks.push(info, matrix, pixels);
  for (const object of objects) chunks.push(...object);

  const bytes = new Uint8Array(chunks.reduce((sum, chunk) => sum + chunk.byteLength, 0));
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(new Uint8Array(chunk.buffer, chunk.byteOffset, chunk.byteLength), offset);
    offset += chunk.byteLength;
  }
  return bytes;
}
