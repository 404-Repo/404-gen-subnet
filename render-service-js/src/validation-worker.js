/**
 * Validation worker thread.
 *
 * Runs in a worker_thread with resourceLimits for V8-level heap enforcement.
 * Loads Three.js once on startup (warm), then processes validation requests:
 *   1. Compile miner source via new Function() (no ESM module cache)
 *   2. Execute generate(THREE) with runtime guards
 *   3. Run post-validation checks on the returned root
 *   4. Post structured result back to parent
 *
 * Source is compiled with `new Function()` instead of `import()` to avoid
 * leaking entries in Node's ESM module cache. The server transforms the
 * source using exact AST byte offsets (export default → return) before
 * sending it here, so the worker compiles it directly under strict mode.
 *
 * Because there is no ESM loader involvement, ALL runtime traps (including
 * Function and eval) are installed in a single phase before any miner code
 * executes — no two-phase dance needed.
 */

import { parentPort } from 'node:worker_threads';
import * as THREE from 'three';
import { postValidate } from './post-validate.js';
import { encodeDuelMesh } from './duel-mesh.js';
import { createSafeThree } from './safeThree.js';
import { boundValidationResult } from './validation-report.js';
import { protectValidationRealm } from './validation-realm.js';

function postResult(message) {
  parentPort.postMessage({ ...message, result: boundValidationResult(message.result) });
}

// One Proxy instance per worker — shared across all requests. The Proxy is
// stateless and its backing object only holds references to allowlisted
// THREE members (no per-request data), so reuse is safe and avoids paying
// Proxy-construction cost on every validation.
const SAFE_THREE = createSafeThree(THREE);

const SafeFunction = Function;

const TRAPPED_GLOBALS = [
  'setTimeout', 'setInterval', 'setImmediate', 'queueMicrotask',
  'fetch', 'XMLHttpRequest', 'WebSocket',
  'crypto',
  'Date', 'performance',
  'eval', 'Function',
  'process', 'global',
  'WeakRef', 'FinalizationRegistry',
  'SharedArrayBuffer', 'Atomics',
];

const CODEGEN_PROTOTYPES = [
  SafeFunction.prototype,
  Object.getPrototypeOf(function*(){}),
  Object.getPrototypeOf(async function(){}),
  Object.getPrototypeOf(async function*(){}),
];

function trapViolation(name) {
  throw new Error(`Runtime violation: ${name} is forbidden`);
}

const resetRandom = protectValidationRealm(THREE, CODEGEN_PROTOTYPES, TRAPPED_GLOBALS);

parentPort.on('message', async (msg) => {
  if (msg.type !== 'validate') return;

  const { source, requestId } = msg;

  const savedGlobals = new Map();

  try {
    resetRandom();

    for (const name of TRAPPED_GLOBALS) {
      if (!(name in globalThis)) continue;
      savedGlobals.set(name, Object.getOwnPropertyDescriptor(globalThis, name));
      try {
        Object.defineProperty(globalThis, name, {
          get() { trapViolation(name); },
          configurable: true,
        });
      } catch {
        try { globalThis[name] = undefined; } catch {}
      }
    }

    const body = `'use strict';\n${source}`;
    let factory;
    try {
      factory = new SafeFunction(body);
    } catch (err) {
      postResult({
        type: 'result',
        requestId,
        result: {
          passed: false,
          failures: [{
            stage: 'execution',
            rule: 'EXECUTION_THREW',
            detail: `compilation failed: ${err.message}`,
          }],
          metrics: null,
        },
      });
      return;
    }

    const generate = factory();

    if (typeof generate !== 'function') {
      postResult({
        type: 'result',
        requestId,
        result: {
          passed: false,
          failures: [{
            stage: 'execution',
            rule: 'INVALID_RETURN_TYPE',
            detail: 'default export is not a function',
          }],
          metrics: null,
        },
      });
      return;
    }

    // Hand the miner a capability-filtered view of THREE. This is the
    // runtime security boundary: no matter how miner code routes this
    // binding, every `X.ShaderMaterial`-style access must come back through
    // the Proxy's get trap and is either allowed or rejected here. Static
    // analysis remains as a pre-flight ergonomic check.
    const root = generate(SAFE_THREE);

    if (root instanceof Promise) {
      postResult({
        type: 'result',
        requestId,
        result: {
          passed: false,
          failures: [{
            stage: 'execution',
            rule: 'ASYNC_NOT_ALLOWED',
            detail: 'generate() returned a Promise',
          }],
          metrics: null,
        },
      });
      return;
    }

    const result = postValidate(THREE, root);
    if (msg.collectMesh && result.passed) {
      parentPort.postMessage({ type: 'collecting-mesh', requestId });
      const mesh = encodeDuelMesh(root);
      parentPort.postMessage({
        type: 'result', requestId, result: { ...boundValidationResult(result), mesh },
      }, [mesh.buffer]);
      return;
    }
    postResult({ type: 'result', requestId, result });
  } catch (err) {
    let detail;
    try {
      detail = typeof err?.message === 'string' ? err.message : String(err);
    } catch {
      detail = 'thrown value could not be inspected';
    }
    const rule = detail.includes('Runtime violation') ? 'RUNTIME_VIOLATION' : 'EXECUTION_THREW';
    postResult({
      type: 'result',
      requestId,
      result: {
        passed: false,
        failures: [{
          stage: 'execution',
          rule,
          detail,
        }],
        metrics: null,
      },
    });
  } finally {
    for (const [name, desc] of savedGlobals) {
      try { Object.defineProperty(globalThis, name, desc); }
      catch { try { globalThis[name] = desc?.value; } catch {} }
    }
  }
});

parentPort.postMessage({ type: 'ready' });
