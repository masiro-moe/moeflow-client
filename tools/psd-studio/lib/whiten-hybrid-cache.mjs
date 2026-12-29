/**
 * whiten-hybrid-cache.mjs — 导出浏览「混合（实验）」预览的缓存（task-53）。
 *
 * 与 Safe 缓存（lib/whiten-cache.mjs）**完全隔离**：
 *   - 独立版本：HYBRID_CACHE_VERSION / HYBRID_VERSION（whiten-hybrid-v1）；signature 带 previewAlgorithm='hybrid'。
 *   - 独立目录：后端默认放在 `<data_dir>/cache/export_browser/whiten-hybrid/<key>/`；
 *     即使放到同一 cacheRoot，key/版本也不同，Safe 查找不会命中（反之亦然）。
 *   - key = 版本 + previewAlgorithm + 图像 sha256/宽高 + 目标框几何（range 内，去重）+ range + effPpi；
 *     不含 safe 的 algorithm/fill/tolerance/contract/seedPad（hybrid 输出与它们无关），也不含译文/字体/字号/方向。
 *   - 目录结构：`<cacheRoot>/<key>/{manifest.json, overlay.png, layers/NN.png}`；每框独立 layer；
 *     写临时目录后原子 rename；读取校验签名/文件 sha/bytes（损坏=miss）。
 *   - manifest.boxes 字段：index/slid/rank/position_type/group/label_key/algorithm/fallback/experimentKind/hybridKind/
 *     previewAlgorithm/coverage/maskPx/bbox/inkPx/inkRemovedPx/residualInkPx/warnings/reason/fill/fillMode/layer。
 *     skipped 框 algorithm='skip' + experimentKind='hybrid-skip'。
 */
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { PNG } from 'pngjs';
import { stableStringify } from './whiten-cache.mjs';
import { HYBRID_VERSION, HYBRID_PREVIEW, collectHybridTargets, normalizeHybridRange } from './whiten-hybrid.mjs';

export const HYBRID_CACHE_VERSION = 'whiten-hybrid-cache-v1';
export const HYBRID_CACHE_ROOT_REL = path.join('cache', 'export_browser', 'whiten-hybrid');
export const KEY_RE = /^[0-9a-f]{64}$/;

function sha256Hex(buf) { return crypto.createHash('sha256').update(buf).digest('hex'); }

export function buildHybridCacheSignature({ image, labels, rangeGroups, effPpi } = {}) {
  if (!image || !image.sha256) throw new Error('buildHybridCacheSignature: image.sha256 必填');
  const W = Number(image.width) || 0; const H = Number(image.height) || 0;
  if (!(W > 0) || !(H > 0)) throw new Error('buildHybridCacheSignature: image.width/height 必须 > 0');
  const { range, targets } = collectHybridTargets({ labels, width: W, height: H, rangeGroups });
  const boxes = targets.map((t) => {
    const geom = { slid: t.slid, rank: t.rank, position_type: t.position_type, vertices: t.vertices };
    if (t.slid === null || t.slid === '') geom.i = t.index;
    return geom;
  });
  const eff = Number.isFinite(Number(effPpi)) && Number(effPpi) > 0 ? Number(effPpi) : 72;
  return {
    cacheVersion: HYBRID_CACHE_VERSION,
    algorithmVersion: HYBRID_VERSION,
    previewAlgorithm: HYBRID_PREVIEW,
    image: { sha256: String(image.sha256), width: W, height: H },
    boxes,
    range,
    effPpi: eff,
  };
}

export function hybridCacheKeyFromSignature(signature) {
  return sha256Hex(Buffer.from(stableStringify(signature), 'utf8'));
}

export function buildHybridCachePlan({ image, labels, rangeGroups, effPpi } = {}) {
  const signature = buildHybridCacheSignature({ image, labels, rangeGroups, effPpi });
  return { signature, key: hybridCacheKeyFromSignature(signature), range: signature.range, effPpi: signature.effPpi };
}

export function cacheEntryDir(cacheRoot, key) {
  if (!KEY_RE.test(String(key || ''))) throw new Error(`非法 hybrid whiten cache key：${key}`);
  return path.join(cacheRoot, key);
}

function readFileSha(file) { const buf = fs.readFileSync(file); return { bytes: buf.length, sha256: sha256Hex(buf) }; }
function pngBuffer(rgba, width, height) {
  const png = new PNG({ width, height });
  png.data = Buffer.from(rgba.buffer, rgba.byteOffset, rgba.length);
  return PNG.sync.write(png);
}
function overlayFromLayers(image, result) {
  const { width, height } = image;
  const out = new Uint8ClampedArray(width * height * 4);
  // 叠加顺序与 hybrid_poc 的页面合成一致：B/B-edge 先，A+ fallback 后，N 最后（重叠时后者覆盖）。
  const rank = (l) => (l.algorithm === 'hybrid-b' ? 0 : l.algorithm === 'hybrid-a' ? 1 : l.algorithm === 'hybrid-n' ? 2 : 3);
  const ordered = [...(result.layers || [])].sort((a, b) => rank(a) - rank(b));
  for (const layer of ordered) {
    const { imageData, left, top } = layer;
    for (let y = 0; y < imageData.height; y++) for (let x = 0; x < imageData.width; x++) {
      const so = (y * imageData.width + x) * 4;
      if (imageData.data[so + 3] === 0) continue;
      const dx = left + x, dy = top + y;
      if (dx < 0 || dy < 0 || dx >= width || dy >= height) continue;
      const d = (dy * width + dx) * 4;
      out[d] = imageData.data[so]; out[d + 1] = imageData.data[so + 1]; out[d + 2] = imageData.data[so + 2]; out[d + 3] = 255;
    }
  }
  return { width, height, data: out };
}

/** 由 runHybridPage 结果构建 manifest（不写盘）；文件清单/哈希由 writeHybridCacheEntry 落盘。 */
export function buildHybridManifest({
  plan, imageSha256, image, result, projectId = null, fileId = null, durationMs = 0, createdAt = new Date().toISOString(),
} = {}) {
  const { signature, key } = plan;
  const W = image.width, H = image.height;
  const layerByKey = new Map(); for (const l of result.layers || []) layerByKey.set(l.labelKey, l);
  const skipByKey = new Map(); for (const s of result.skipped || []) skipByKey.set(s.labelKey, s);
  const targets = result.targetsList || [];
  const boxes = []; const layers = []; let layerNo = 0; const used = new Set();
  for (const t of targets) {
    const k = t.labelKey;
    const l = layerByKey.get(k); const s = skipByKey.get(k);
    if (l) {
      layerNo++; used.add(k);
      const pathRel = `layers/${String(layerNo).padStart(2, '0')}.png`;
      const png = pngBuffer(l.imageData.data, l.imageData.width, l.imageData.height);
      layers.push({
        index: l.index, group: l.group, label_key: k, algorithm: l.algorithm, fallback: l.fallback || null,
        experimentKind: l.experimentKind || l.algorithm, hybridKind: l.hybridKind || null, previewAlgorithm: HYBRID_PREVIEW,
        fill: l.fillHex, path: pathRel, left: l.left, top: l.top, right: l.right, bottom: l.bottom,
        fillMode: l.fillMode || 'solid',
        width: l.imageData.width, height: l.imageData.height, maskPx: l.maskPx, coverage: l.coverage,
        inkPx: l.inkPx ?? null, inkRemovedPx: l.inkRemovedPx ?? null, residualInkPx: l.residualInkPx ?? null,
        reason: l.reason || null, bytes: png.length, sha256: sha256Hex(png), _png: png,
      });
      boxes.push({
        index: t.index, slid: t.slid, rank: t.rank, position_type: t.position_type, group: t.group, label_key: k,
        algorithm: l.algorithm, fallback: l.fallback || null, experimentKind: l.experimentKind || l.algorithm,
        hybridKind: l.hybridKind || null, previewAlgorithm: HYBRID_PREVIEW,
        coverage: l.coverage, maskPx: l.maskPx, bbox: { x0: l.left, y0: l.top, x1: l.right, y1: l.bottom },
        inkPx: l.inkPx ?? null, inkRemovedPx: l.inkRemovedPx ?? null, residualInkPx: l.residualInkPx ?? null,
        warnings: l.warnings || [], reason: l.reason || null, fill: l.fillHex, fillMode: l.fillMode || 'solid', layer: pathRel,
      });
    } else {
      boxes.push({
        index: t.index, slid: t.slid, rank: t.rank, position_type: t.position_type, group: t.group, label_key: k,
        algorithm: 'skip', fallback: null, experimentKind: 'hybrid-skip', hybridKind: null, previewAlgorithm: HYBRID_PREVIEW,
        coverage: 0, maskPx: 0, bbox: null, inkPx: null, inkRemovedPx: 0, residualInkPx: null,
        warnings: s?.warnings || [], reason: s?.reason || 'skip', fill: null, fillMode: null, layer: null,
      });
    }
  }
  for (const l of result.layers || []) {
    if (used.has(l.labelKey)) continue;
    layerNo++;
    const pathRel = `layers/${String(layerNo).padStart(2, '0')}.png`;
    const png = pngBuffer(l.imageData.data, l.imageData.width, l.imageData.height);
    layers.push({
      index: l.index, group: l.group, label_key: l.labelKey, algorithm: l.algorithm, fallback: l.fallback || null,
      experimentKind: l.experimentKind || l.algorithm, hybridKind: l.hybridKind || null, previewAlgorithm: HYBRID_PREVIEW,
      fill: l.fillHex, path: pathRel, left: l.left, top: l.top, right: l.right, bottom: l.bottom,
      fillMode: l.fillMode || 'solid', width: l.imageData.width, height: l.imageData.height,
      maskPx: l.maskPx, coverage: l.coverage, inkPx: l.inkPx ?? null, inkRemovedPx: l.inkRemovedPx ?? null, residualInkPx: l.residualInkPx ?? null,
      reason: l.reason || null, bytes: png.length, sha256: sha256Hex(png), _png: png,
    });
    boxes.push({
      index: l.index, slid: null, rank: l.rank, position_type: l.position_type, group: l.group, label_key: l.labelKey,
      algorithm: l.algorithm, fallback: l.fallback || null, experimentKind: l.experimentKind || l.algorithm,
      hybridKind: l.hybridKind || null, previewAlgorithm: HYBRID_PREVIEW,
      coverage: l.coverage, maskPx: l.maskPx, bbox: { x0: l.left, y0: l.top, x1: l.right, y1: l.bottom },
      inkPx: l.inkPx ?? null, inkRemovedPx: l.inkRemovedPx ?? null, residualInkPx: l.residualInkPx ?? null,
      warnings: l.warnings || [], reason: l.reason || null, fill: l.fillHex, fillMode: l.fillMode || 'solid', layer: pathRel,
    });
  }
  const ov = overlayFromLayers(image, result);
  const ovPng = pngBuffer(ov.data, W, H);
  const overlay = { path: 'overlay.png', width: W, height: H, bytes: ovPng.length, sha256: sha256Hex(ovPng), _png: ovPng };
  // partial 语义与 Safe/前端一致：有 skip，或接受框走了 fallback（edge / inktrace / non-bubble）。
  const partial = boxes.some((b) => b.algorithm === 'skip' || b.fallback !== null);
  const manifest = {
    cacheVersion: HYBRID_CACHE_VERSION,
    algorithmVersion: HYBRID_VERSION,
    previewAlgorithm: HYBRID_PREVIEW,
    key,
    signature,
    projectId: projectId || null,
    fileId: fileId || null,
    image: { sha256: imageSha256, width: W, height: H },
    effPpi: plan.effPpi,
    whiten: { previewAlgorithm: HYBRID_PREVIEW, algorithm: HYBRID_PREVIEW, range: plan.range },
    pageChroma: result.pageChroma ?? null,
    pageColorBlocked: !!result.pageColorBlocked,
    boxes,
    skipped: result.skipped || [],
    layers,
    overlay,
    targets: targets.length,
    layersCount: layers.length,
    partial,
    warnings: result.warnings || [],
    createdAt,
    durationMs: Math.max(0, Math.round(Number(durationMs) || 0)),
  };
  return manifest;
}

function atomicWriteEntry(cacheRoot, key, manifest, files) {
  const entry = cacheEntryDir(cacheRoot, key);
  fs.mkdirSync(cacheRoot, { recursive: true });
  const tmp = path.join(cacheRoot, `.tmp-${key.slice(0, 12)}-${process.pid}-${Date.now()}`);
  fs.mkdirSync(tmp, { recursive: true });
  for (const f of files) {
    const dest = path.join(tmp, ...f.path.split('/'));
    fs.mkdirSync(path.dirname(dest), { recursive: true });
    fs.writeFileSync(dest, f.data);
  }
  fs.writeFileSync(path.join(tmp, 'manifest.json'), JSON.stringify(manifest, null, 1));
  let old = null;
  if (fs.existsSync(entry)) { old = path.join(cacheRoot, `.old-${key.slice(0, 12)}-${process.pid}-${Date.now()}`); fs.renameSync(entry, old); }
  try { fs.renameSync(tmp, entry); } catch (e) {
    if (old && !fs.existsSync(entry)) { try { fs.renameSync(old, entry); } catch { /* ignore */ } }
    try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
    throw e;
  }
  if (old) { try { fs.rmSync(old, { recursive: true, force: true }); } catch { /* ignore */ } }
  return entry;
}

/** 写缓存（原子）；返回写盘 manifest（去掉 _png 内部字段）。 */
export function writeHybridCacheEntry({ cacheRoot, plan, imageSha256, image, result, projectId = null, fileId = null, durationMs = 0 } = {}) {
  const manifest = buildHybridManifest({ plan, imageSha256, image, result, projectId, fileId, durationMs });
  const files = [{ path: 'overlay.png', data: manifest.overlay._png }, ...manifest.layers.map((l) => ({ path: l.path, data: l._png }))];
  const clean = JSON.parse(JSON.stringify(manifest));
  clean.overlay = { ...manifest.overlay }; delete clean.overlay._png;
  clean.layers = manifest.layers.map((l) => { const c = { ...l }; delete c._png; return c; });
  atomicWriteEntry(cacheRoot, plan.key, clean, files);
  return clean;
}

function verifyManifestFiles(cacheRoot, key, manifest) {
  const dir = cacheEntryDir(cacheRoot, key);
  for (const rel of ['overlay.png', ...(manifest.layers || []).map((l) => l.path)]) {
    const p = path.join(dir, ...String(rel).split('/'));
    if (!fs.existsSync(p)) return false;
  }
  const ov = manifest.overlay || {};
  const ovInfo = readFileSha(path.join(dir, 'overlay.png'));
  if (ov.sha256 && ov.sha256 !== ovInfo.sha256) return false;
  if (Number.isFinite(Number(ov.bytes)) && Number(ov.bytes) !== ovInfo.bytes) return false;
  for (const l of manifest.layers || []) {
    if (!/^layers\/[0-9A-Za-z_.-]+\.png$/.test(String(l.path || ''))) return false;
    const info = readFileSha(path.join(dir, ...String(l.path).split('/')));
    if (l.sha256 && l.sha256 !== info.sha256) return false;
    if (Number.isFinite(Number(l.bytes)) && Number(l.bytes) !== info.bytes) return false;
  }
  return true;
}

/** 读取并校验 manifest；损坏/版本不符/缺文件 → null（miss） */
export function readHybridCacheEntry(cacheRoot, key, { verifyFiles = true } = {}) {
  if (!KEY_RE.test(String(key || '')) || !cacheRoot) return null;
  const dir = cacheEntryDir(cacheRoot, key);
  let manifest;
  try { manifest = JSON.parse(fs.readFileSync(path.join(dir, 'manifest.json'), 'utf8')); } catch { return null; }
  if (!manifest || typeof manifest !== 'object') return null;
  if (manifest.cacheVersion !== HYBRID_CACHE_VERSION || manifest.algorithmVersion !== HYBRID_VERSION || manifest.previewAlgorithm !== HYBRID_PREVIEW) return null;
  if (manifest.key !== key || !manifest.signature || typeof manifest.signature !== 'object') return null;
  try { if (hybridCacheKeyFromSignature(manifest.signature) !== key) return null; } catch { return null; }
  if (!manifest.overlay || manifest.overlay.path !== 'overlay.png' || !Array.isArray(manifest.layers) || !Array.isArray(manifest.boxes)) return null;
  if (verifyFiles && !verifyManifestFiles(cacheRoot, key, manifest)) return null;
  return manifest;
}

export function lookupHybridCache(cacheRoot, plan, { verifyFiles = true } = {}) {
  if (!cacheRoot) return { hit: false, manifest: null, key: plan.key };
  const manifest = readHybridCacheEntry(cacheRoot, plan.key, { verifyFiles });
  if (!manifest) return { hit: false, manifest: null, key: plan.key };
  if (stableStringify(manifest.signature) !== stableStringify(plan.signature)) return { hit: false, manifest: null, key: plan.key };
  return { hit: true, manifest, key: plan.key };
}

export function listHybridCacheEntries(cacheRoot, { validate = false } = {}) {
  if (!cacheRoot || !fs.existsSync(cacheRoot)) return [];
  const out = [];
  let names = [];
  try { names = fs.readdirSync(cacheRoot); } catch { return []; }
  for (const name of names) {
    if (!KEY_RE.test(name) || name.startsWith('.')) continue;
    const m = validate ? readHybridCacheEntry(cacheRoot, name, { verifyFiles: false }) : (() => {
      try { return JSON.parse(fs.readFileSync(path.join(cacheRoot, name, 'manifest.json'), 'utf8')); } catch { return null; }
    })();
    if (m && m.key === name && m.previewAlgorithm === HYBRID_PREVIEW) out.push(m);
  }
  out.sort((a, b) => String(b.createdAt || '').localeCompare(String(a.createdAt || '')));
  return out;
}

export function findCachedHybridEntriesForFile(cacheRoot, projectId, fileId) {
  return listHybridCacheEntries(cacheRoot).filter((m) => m.projectId === projectId && m.fileId === fileId);
}

export function clearHybridCache(cacheRoot, { projectId, fileId, all = false } = {}) {
  const entries = listHybridCacheEntries(cacheRoot); const keys = [];
  for (const m of entries) {
    if (all || (m.projectId === projectId && m.fileId === fileId)) {
      try { fs.rmSync(path.join(cacheRoot, m.key), { recursive: true, force: true }); keys.push(m.key); } catch { /* ignore */ }
    }
  }
  return { cleared: keys.length, keys };
}

export const _internal = { sha256Hex, verifyManifestFiles, normalizeHybridRange };
