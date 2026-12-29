#!/usr/bin/env node
/**
 * 涂白预计算/状态 CLI（export-browser 后端，task-313）。
 *
 * 用法：
 *   node whiten-cache-cli.mjs --mode page|status --input <input.json> --cache-dir <dir> [--force] [--json]
 * 输入 input.json：
 *   {
 *     projectId, fileId, effPpi,
 *     image: {path, sha256?, width, height, name?},
 *     labels: [{i, pos?, x, y, group, contents?, font: {poly?, box?, dir?, slid?, rank?, position_type?}}],
 *     whiten: {algorithm, fill, tolerance, contract, seedPad, range, solidBg?, experimental?, textureAuto?, autoOutside?}  // 或 rangeGroups
 *     // R25：textureAuto 缺省 true（网点/半透明框 S1 自动修复）；experimental 仅 pattern-bubble 整泡白填（缺省 false）
 *     // R25 追加：autoOutside 缺省 auto（null；解析为 solidBg || textureAuto），true/false 显式开关框外自动注记
 *   }
 * 输出 JSON：{ok, status:'ready'|'none'|'stale', key, cacheHit, manifest?, overlayPath?, layersCount,
 *            warnings, boxes, skipped, partial, latestKey?}。损坏缓存=miss；写缓存原子 rename。
 * 只读输入图片 + 写 cacheDir（不写项目数据）。
 */
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { decodeImageBuffer } from './lib/image.mjs';
import { runPageWhiten } from './lib/whiten.mjs';
import {
  buildWhitenCachePlan,
  lookupWhitenCache,
  loadWhitenCacheForExport,
  writeWhitenCacheEntry,
  findCachedEntriesForFile,
  normalizeWhitenSettings,
} from './lib/whiten-cache.mjs';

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
  console.log(JSON.stringify({ ok: false, code, error: message }));
  process.exit(1);
}

function summaryFrom(args) {
  const base = {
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
    ...(args.latestKey ? { latestKey: args.latestKey } : {}),
    ...(args.durationMs !== undefined ? { durationMs: args.durationMs } : {}),
    ...(args.effPpi !== undefined ? { effPpi: args.effPpi } : {}),
  };
  return base;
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
  const whiten = normalizeWhitenSettings({
    algorithm: whitenRaw.algorithm,
    fill: whitenRaw.fill,
    // R19：纯色底涂白（D1 黑底/暗底擦字回填）；调用方默认 true，旧 payload 缺省也按 true。
    solidBg: whitenRaw.solidBg !== undefined
      ? whitenRaw.solidBg
      : (whitenRaw.whitenSolidBg !== undefined
        ? whitenRaw.whitenSolidBg
        : (input.solidBg !== undefined ? input.solidBg : whitenRaw.solid_bg)),
    experimental: whitenRaw.experimental !== undefined ? whitenRaw.experimental : (input.experimental !== undefined ? input.experimental : whitenRaw.whitenExperimental),
    // R25：网点/半透明框自动修复（S1；调用方默认 true）；兼容 whitenTextureAuto / whiten_texture_auto 与顶层字段。
    textureAuto: whitenRaw.textureAuto !== undefined
      ? whitenRaw.textureAuto
      : (whitenRaw.whitenTextureAuto !== undefined
        ? whitenRaw.whitenTextureAuto
        : (whitenRaw.whiten_texture_auto !== undefined
          ? whitenRaw.whiten_texture_auto
          : (input.textureAuto !== undefined
            ? input.textureAuto
            : (input.whitenTextureAuto !== undefined ? input.whitenTextureAuto : undefined)))),
    // R25 追加：框外自动注记（D1/平涂/S1；默认 null=auto → solidBg || textureAuto）。显式 true/false 透传给引擎。
    autoOutside: whitenRaw.autoOutside !== undefined
      ? whitenRaw.autoOutside
      : (whitenRaw.whitenAutoOutside !== undefined
        ? whitenRaw.whitenAutoOutside
        : (whitenRaw.whiten_auto_outside !== undefined
          ? whitenRaw.whiten_auto_outside
          : (whitenRaw.auto_outside !== undefined
            ? whitenRaw.auto_outside
            : (input.autoOutside !== undefined
              ? input.autoOutside
              : (input.whitenAutoOutside !== undefined ? input.whitenAutoOutside : undefined))))),
    tolerance: whitenRaw.tolerance,
    contract: whitenRaw.contract,
    seedPad: whitenRaw.seedPad ?? whitenRaw.seedPadPx,
    rangeGroups: whitenRaw.rangeGroups ?? whitenRaw.range,
  });
  const autoWhiten = input.autoWhiten === undefined ? true : !!input.autoWhiten;
  const cacheRoot = path.resolve(argv.cacheDir);

  if (!autoWhiten) {
    console.log(JSON.stringify(summaryFrom({ enabled: false, status: 'none', key: null, cacheHit: false, warnings: [], effPpi })));
    return;
  }
  let image;
  try { image = decodeImageBuffer(rawBytes, imageMeta.name || path.basename(imagePath)); } catch (e) { fail('IMAGE_DECODE', e.message); return; }
  if (!image || !image.width || !image.height) fail('IMAGE_DECODE', '图片解码为空');
  const plan = buildWhitenCachePlan({
    image: { sha256: realSha, width: image.width, height: image.height },
    labels,
    whiten,
    effPpi,
  });
  const ready = lookupWhitenCache(cacheRoot, plan, { verifyFiles: true });
  if (argv.mode === 'status') {
    if (ready.hit) {
      const manifest = { ...ready.manifest, status: 'ready' };
      console.log(JSON.stringify(summaryFrom({
        enabled: true, status: 'ready', key: plan.key, cacheHit: true, manifest,
        overlayPath: ready.manifest.overlay?.path ? path.join(cacheRoot, plan.key, ready.manifest.overlay.path) : null, effPpi,
      })));
      return;
    }
    const existing = findCachedEntriesForFile(cacheRoot, projectId, fileId);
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
      overlayPath: ready.manifest.overlay?.path ? path.join(cacheRoot, plan.key, ready.manifest.overlay.path) : null, effPpi,
    })));
    return;
  }
  const t0 = Date.now();
  const contractPx = Math.max(0, Math.round(Number(whiten.contract || 0) * effPpi / 72));
  let result;
  try {
    result = runPageWhiten({
      image,
      labels,
      rangeGroups: whiten.range,
      options: {
        algorithm: whiten.algorithm,
        fill: whiten.fill,
        solidBg: whiten.solidBg,
        experimental: whiten.experimental,
        // R25：textureAuto=true → S1 独立于 experimental 生效（experimental 仅 pattern-bubble）
        textureAuto: whiten.textureAuto,
        // R25 追加：框外自动注记（null=auto 由引擎按 solidBg||textureAuto 解析）
        autoOutside: whiten.autoOutside,
        tolerance: whiten.tolerance,
        contractPx,
        seedPadPx: whiten.seedPad,
      },
    });
  } catch (e) {
    fail('WHITEN_FAILED', e && e.message ? e.message : String(e));
    return;
  }
  const durationMs = Date.now() - t0;
  let manifest;
  try {
    manifest = writeWhitenCacheEntry({
      cacheRoot, plan, imageSha256: realSha, image, result, projectId, fileId, durationMs,
    });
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
