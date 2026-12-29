#!/usr/bin/env node
/**
 * 混合（Hybrid）涂白预计算/状态 CLI（export-browser 预览，task-53）。
 * 与 whiten-cache-cli.mjs 相同输入/输出契约与参数：
 *   node whiten-hybrid-cache-cli.mjs --mode page|status --input <input.json> --cache-dir <dir> [--force] [--json]
 * 输入 input.json：
 *   {
 *     projectId, fileId, effPpi, autoWhiten?,
 *     image: {path, sha256?, width?, height?, name?},
 *     labels: [{i, pos?, x?, y?, group, contents?, font: {poly?, box?, dir?, slid?, rank?, position_type?}}],
 *     whiten: {range? | rangeGroups?}   // hybrid 默认处理全部 labels（框内+框外）；见 whiten-hybrid.mjs
 *   }
 * 输出 JSON：{ok, enabled, status:'ready'|'none'|'stale', key, cacheHit, hit, manifest?, overlayPath?,
 *            layersCount, boxes, skipped, warnings, partial, previewAlgorithm:'hybrid', latestKey?, durationMs?, effPpi?}
 * 只读输入图片 + 写 cacheDir（不写项目数据）。缓存 key/版本与 Safe 完全隔离（whiten-hybrid-v1 / whiten-hybrid-cache-v1）。
 */
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { decodeImageBuffer } from './lib/image.mjs';
import { runHybridPage, HYBRID_VERSION, HYBRID_PREVIEW } from './lib/whiten-hybrid.mjs';
import {
  buildHybridCachePlan,
  lookupHybridCache,
  writeHybridCacheEntry,
  findCachedHybridEntriesForFile,
} from './lib/whiten-hybrid-cache.mjs';

function parseArgs(argv) {
  const out = { mode: 'status', input: '', cacheDir: '', force: false, json: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--mode') out.mode = argv[++i];
    else if (a === '--input') out.input = argv[++i];
    else if (a === '--cache-dir') out.cacheDir = argv[++i];
    else if (a === '--force') out.force = true;
    else if (a === '--json') out.json = true;
    else throw new Error(`未知参数：${a}`);
  }
  return out;
}

function fail(code, message) {
  console.log(JSON.stringify({ ok: false, code, error: message, previewAlgorithm: HYBRID_PREVIEW }));
  process.exit(1);
}

function summaryFrom(args) {
  return {
    ok: true,
    enabled: args.enabled,
    key: args.key || null,
    status: args.status || 'none',
    cacheHit: !!args.cacheHit,
    hit: !!args.cacheHit,
    manifest: args.manifest || null,
    overlayPath: args.overlayPath || null,
    layersCount: args.manifest ? (args.manifest.layers || []).length : 0,
    boxes: args.manifest ? (args.manifest.boxes || []) : [],
    skipped: args.manifest ? (args.manifest.skipped || []) : [],
    warnings: args.manifest ? (args.manifest.warnings || []) : (args.warnings || []),
    partial: args.manifest ? !!args.manifest.partial : false,
    previewAlgorithm: HYBRID_PREVIEW,
    algorithmVersion: HYBRID_VERSION,
    ...(args.latestKey ? { latestKey: args.latestKey } : {}),
    ...(args.durationMs !== undefined ? { durationMs: args.durationMs } : {}),
    ...(args.effPpi !== undefined ? { effPpi: args.effPpi } : {}),
  };
}

function main() {
  let argv;
  try { argv = parseArgs(process.argv.slice(2)); } catch (e) { fail('ARGS', e.message); return; }
  if (!argv.input) fail('ARGS', '缺少 --input <input.json>');
  if (!argv.cacheDir) fail('ARGS', '缺少 --cache-dir <dir>');
  if (!['page', 'status'].includes(argv.mode)) fail('ARGS', `--mode 只支持 page|status：${argv.mode}`);
  let input;
  try { input = JSON.parse(fs.readFileSync(argv.input, 'utf8')); } catch (e) { fail('INPUT', `读取输入失败：${e.message}`); return; }
  const projectId = input.projectId ?? input.project_id ?? null;
  const fileId = input.fileId ?? input.file_id ?? null;
  const imageMeta = input.image || {};
  const imagePath = imageMeta.path;
  if (!imagePath || !fs.existsSync(imagePath)) fail('IMAGE', `找不到输入图片：${imagePath}`);
  const rawBytes = fs.readFileSync(imagePath);
  const realSha = crypto.createHash('sha256').update(rawBytes).digest('hex');
  if (imageMeta.sha256 && String(imageMeta.sha256).toLowerCase() !== realSha) {
    fail('IMAGE_SHA_MISMATCH', `图片 sha256 不一致（输入 ${imageMeta.sha256}，实际 ${realSha}）`);
  }
  const labels = Array.isArray(input.labels) ? input.labels : [];
  const effPpiRaw = Number(input.effPpi ?? imageMeta.effPpi ?? 0);
  const effPpi = Number.isFinite(effPpiRaw) && effPpiRaw > 0 ? effPpiRaw : 72;
  const whitenRaw = input.whiten || {};
  const rangeRaw = whitenRaw.rangeGroups ?? whitenRaw.range ?? input.rangeGroups ?? input.range;
  const autoWhiten = input.autoWhiten === undefined ? true : !!input.autoWhiten;
  const cacheRoot = path.resolve(argv.cacheDir);

  if (!autoWhiten) {
    console.log(JSON.stringify(summaryFrom({ enabled: false, status: 'none', key: null, cacheHit: false, warnings: [], effPpi })));
    return;
  }
  let image;
  try { image = decodeImageBuffer(rawBytes, imageMeta.name || path.basename(imagePath)); } catch (e) { fail('IMAGE_DECODE', e.message); return; }
  if (!image || !image.width || !image.height) fail('IMAGE_DECODE', '图片解码为空');
  const plan = buildHybridCachePlan({
    image: { sha256: realSha, width: image.width, height: image.height },
    labels,
    rangeGroups: rangeRaw,
    effPpi,
  });
  const ready = lookupHybridCache(cacheRoot, plan, { verifyFiles: true });
  if (argv.mode === 'status') {
    if (ready.hit) {
      const manifest = { ...ready.manifest, status: 'ready' };
      console.log(JSON.stringify(summaryFrom({
        enabled: true, status: 'ready', key: plan.key, cacheHit: true, manifest,
        overlayPath: path.join(cacheRoot, plan.key, ready.manifest.overlay?.path || 'overlay.png'), effPpi,
      })));
      return;
    }
    const existing = findCachedHybridEntriesForFile(cacheRoot, projectId, fileId);
    if (existing.length > 0) {
      const latest = existing[0];
      const manifest = { ...latest, status: 'ready' };
      console.log(JSON.stringify(summaryFrom({
        enabled: true, status: 'stale', key: plan.key, cacheHit: false, latestKey: latest.key, manifest,
        overlayPath: latest.overlay?.path ? path.join(cacheRoot, latest.key, latest.overlay.path) : null, effPpi,
      })));
      return;
    }
    console.log(JSON.stringify(summaryFrom({ enabled: true, status: 'none', key: plan.key, cacheHit: false, overlayPath: null, effPpi })));
    return;
  }

  // mode === 'page'
  if (ready.hit && !argv.force) {
    const manifest = { ...ready.manifest, status: 'ready' };
    console.log(JSON.stringify(summaryFrom({
      enabled: true, status: 'ready', key: plan.key, cacheHit: true, manifest,
      overlayPath: path.join(cacheRoot, plan.key, ready.manifest.overlay?.path || 'overlay.png'), effPpi,
    })));
    return;
  }
  const t0 = Date.now();
  let result;
  try {
    result = runHybridPage({ image, labels, rangeGroups: rangeRaw });
  } catch (e) {
    fail('WHITEN_FAILED', e && e.message ? e.message : String(e));
    return;
  }
  const durationMs = Date.now() - t0;
  let manifest;
  try {
    manifest = writeHybridCacheEntry({ cacheRoot, plan, imageSha256: realSha, image, result, projectId, fileId, durationMs });
  } catch (e) {
    fail('CACHE_WRITE_FAILED', e && e.message ? e.message : String(e));
    return;
  }
  console.log(JSON.stringify(summaryFrom({
    enabled: true, status: 'ready', key: plan.key, cacheHit: false,
    manifest: { ...manifest, status: 'ready' },
    overlayPath: path.join(cacheRoot, plan.key, 'overlay.png'),
    effPpi, durationMs,
  })));
}

try { main(); } catch (e) {
  fail('UNEXPECTED', e && e.message ? e.message : String(e));
}
