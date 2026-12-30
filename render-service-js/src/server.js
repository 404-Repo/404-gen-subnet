/**
 * Rendering service — renders Three.js JS submissions to multi-view images.
 *
 * Three-stage pipeline per request:
 *   Stage 1: Static analysis (parse + AST rules)
 *   Stage 2: Execution + post-validation (worker_thread pool)
 *   Stage 3: Render (Chromium BrowserContext pool)
 *
 * Endpoints:
 *     POST /render         → list of individual view images (PNG)
 *     POST /render/grid    → single composite grid image (PNG)
 *     POST /render/duel    → six fitted and fixed views for final saving
 *     GET  /health         → {"status": "ok"}
 *     GET  /ping           → 200 if ready, 204 if initializing
 */

import http from 'node:http';
import { URL, pathToFileURL } from 'node:url';

import { startStaticServer } from './static-server.js';
import { ensureBrowser } from './browser.js';
import { renderViews, renderGrid } from './renderer.js';
import { RenderTimeoutError } from './render-pool.js';
import { fitDuelCameras } from './duel-camera.js';
import { renderTimeoutMs } from './render-limits.js';
import { staticValidate } from './validator/index.js';
import { validationPool, ValidationUnavailableError } from './validation-pool.js';
import { boundValidationError } from './validation-report.js';

const PORT = parseInt(process.env.PORT || '80', 10);

// Every lighting mode the renderer implements. Anything else is a client bug.
const LIGHTING_MODES = new Set(['follow', 'studio', 'neutral']);

// Use the same 422 status for invalid render options and rejected scenes.
class InvalidRequestError extends Error {}

let ready = false;

function parseQuery(urlStr, isFinal) {
  const url = new URL(urlStr, 'http://localhost');
  const params = { timeoutMs: renderTimeoutMs(isFinal) };

  const thetas = url.searchParams.get('thetas');
  if (thetas) params.thetas = thetas.split(',').map(Number);

  const phis = url.searchParams.get('phis');
  if (phis) {
    const parts = phis.split(',').map(Number);
    params.phis = parts.length === 1 ? parts[0] : parts;
  }

  const imgSize = url.searchParams.get('img_size');
  if (imgSize) params.imgSize = parseInt(imgSize, 10);

  const camRadius = url.searchParams.get('cam_radius');
  if (camRadius) params.camRadius = parseFloat(camRadius);

  const camFovDeg = url.searchParams.get('cam_fov_deg');
  if (camFovDeg) params.camFovDeg = parseFloat(camFovDeg);

  const gap = url.searchParams.get('gap');
  if (gap) params.gap = parseInt(gap, 10);

  const bgColor = url.searchParams.get('bg_color');
  if (bgColor) params.bgColor = bgColor;

  // Reject unknown lighting modes instead of silently falling back to the
  // default. Before this check an unrecognized value (a typo, or a client
  // asking for a mode the deployed image predates) quietly rendered `studio`
  // — the mode that crushes dark and metallic surfaces to black. A migration
  // that flips clients to a new mode ahead of the service would have degraded
  // every render with no error anywhere. Failing loudly makes the ordering
  // mistake obvious in one request rather than one dataset later.
  const lighting = url.searchParams.get('lighting');
  if (lighting !== null) {
    if (!LIGHTING_MODES.has(lighting)) {
      throw new InvalidRequestError(
        `unknown lighting '${lighting}'; expected one of: ${[...LIGHTING_MODES].join(', ')}`,
      );
    }
    params.lighting = lighting;
  }

  return params;
}

async function readBody(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return Buffer.concat(chunks).toString('utf-8');
}

async function getSource(json) {
  if (json.source) return json.source;
  if (json.url) {
    const resp = await fetch(json.url, { signal: AbortSignal.timeout(30_000) });
    if (!resp.ok) throw new Error(`Failed to fetch source: ${resp.status}`);
    return resp.text();
  }
  throw new Error('Provide "source" or "url" in the JSON body');
}

function sendJson(res, status, data) {
  res.writeHead(status, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify(data));
}

function sendPng(res, buf) {
  res.writeHead(200, {
    'Content-Type': 'image/png',
    'Content-Length': buf.length,
  });
  res.end(buf);
}

function sendError(res, status, message) {
  sendJson(res, status, { error: message });
}

function sendValidationError(res, error, result) {
  sendJson(res, 422, boundValidationError(error, result));
}

async function handleRender(req, res, duel = false) {
  const t0 = performance.now();
  const body = JSON.parse(await readBody(req));
  let reference;
  if (duel) {
    if (req.headers['x-render-purpose'] !== 'final' || typeof body.source !== 'string' || !body.source) {
      throw new InvalidRequestError('Duel renders require a final submission');
    }
    reference = Buffer.from(typeof body.reference === 'string' ? body.reference : '', 'base64');
    if (reference.length !== 96 * 96 * 3 || reference.toString('base64') !== body.reference) {
      throw new InvalidRequestError('Expected a base64-encoded 96x96 RGB reference');
    }
  }
  const source = await getSource(body);

  const tStatic = performance.now();
  const staticResult = staticValidate(source);
  const staticMs = (performance.now() - tStatic).toFixed(1);
  if (!staticResult.passed) {
    console.log(`[render] static analysis failed (${staticMs}ms)`);
    sendValidationError(res, 'validation_failed', staticResult);
    return;
  }

  const tExec = performance.now();
  const execResult = await validationPool.validate(staticResult.transformed, { collectMesh: duel });
  const execMs = (performance.now() - tExec).toFixed(1);
  if (!execResult.passed) {
    console.log(`[render] post-validation failed (${execMs}ms)`);
    sendValidationError(res, 'post_validation_failed', execResult);
    return;
  }

  const options = duel
    ? {
      cameras: await fitDuelCameras(reference, execResult.mesh, renderTimeoutMs(true)),
      lighting: 'neutral',
      imgSize: 360,
      timeoutMs: renderTimeoutMs(true),
    }
    : parseQuery(req.url, req.headers['x-render-purpose'] === 'final');
  const tRender = performance.now();
  const images = await renderViews(source, options, () => res.destroyed);
  const renderMs = (performance.now() - tRender).toFixed(1);
  const totalMs = (performance.now() - t0).toFixed(1);
  console.log(`[render] ${images.length} views — static ${staticMs}ms, exec ${execMs}ms, render ${renderMs}ms, total ${totalMs}ms`);

  if (images.length === 1) {
    sendPng(res, images[0]);
    return;
  }

  const encoded = images.map((buf) => buf.toString('base64'));
  sendJson(res, 200, {
    images: encoded,
    count: encoded.length,
    img_size: options.imgSize || 518,
  });
}

async function handleRenderGrid(req, res) {
  const t0 = performance.now();
  const source = await getSource(JSON.parse(await readBody(req)));

  const tStatic = performance.now();
  const staticResult = staticValidate(source);
  const staticMs = (performance.now() - tStatic).toFixed(1);
  if (!staticResult.passed) {
    console.log(`[render/grid] static analysis failed (${staticMs}ms)`);
    sendValidationError(res, 'validation_failed', staticResult);
    return;
  }

  const tExec = performance.now();
  const execResult = await validationPool.validate(staticResult.transformed);
  const execMs = (performance.now() - tExec).toFixed(1);
  if (!execResult.passed) {
    console.log(`[render/grid] post-validation failed (${execMs}ms)`);
    sendValidationError(res, 'post_validation_failed', execResult);
    return;
  }

  const options = parseQuery(req.url, req.headers['x-render-purpose'] === 'final');
  const tRender = performance.now();
  const gridBuf = await renderGrid(source, options, () => res.destroyed);
  const renderMs = (performance.now() - tRender).toFixed(1);
  const totalMs = (performance.now() - t0).toFixed(1);
  console.log(`[render/grid] static ${staticMs}ms, exec ${execMs}ms, render ${renderMs}ms, total ${totalMs}ms`);

  sendPng(res, gridBuf);
}

export const server = http.createServer(async (req, res) => {
  try {
    const pathname = new URL(req.url, 'http://localhost').pathname;

    if (req.method === 'GET' && pathname === '/health') {
      sendJson(res, 200, { status: 'ok' });
      return;
    }

    if (req.method === 'GET' && pathname === '/ping') {
      res.writeHead(ready ? 200 : 204);
      res.end();
      return;
    }

    if (req.method === 'POST' && (pathname === '/render' || pathname === '/render/duel')) {
      await handleRender(req, res, pathname === '/render/duel');
      return;
    }

    if (req.method === 'POST' && pathname === '/render/grid') {
      await handleRenderGrid(req, res);
      return;
    }

    sendError(res, 404, 'not found');
  } catch (err) {
    if (res.destroyed) return;
    if (err instanceof RenderTimeoutError) {
      sendJson(res, 504, { error: 'render_timeout', timeout_ms: err.timeoutMs });
      return;
    }
    if (err instanceof ValidationUnavailableError) {
      sendError(res, 503, 'validation_unavailable');
      return;
    }
    if (err instanceof InvalidRequestError) {
      console.log(`[request] invalid request: ${err.message}`);
      sendError(res, 422, err.message);
      return;
    }
    console.error('Request error:', err);
    sendError(res, 500, err.message || 'internal server error');
  }
});

export async function main() {
  console.log('Starting static file server...');
  await startStaticServer();

  server.listen(PORT, '0.0.0.0', () => {
    console.log(`Render service listening on port ${PORT}`);
  });

  console.log('Initializing validation pool...');
  await validationPool.init();

  console.log('Launching browser...');
  await ensureBrowser();

  ready = true;
  console.log('Browser ready, service is fully operational');
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main().catch((err) => {
    console.error('Fatal startup error:', err);
    process.exit(1);
  });
}
