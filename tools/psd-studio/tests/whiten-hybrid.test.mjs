/**
 * task-53：导出浏览「混合（实验）」涂白（whiten-hybrid*.mjs / whiten-hybrid-cache-cli.mjs）单测。
 *  - hybrid 路径：闭合泡 B、页边开口泡 B-edge、非气泡平底字 N、长竖破折号 B+ rescue、深底/彩色 skip
 *  - 每框独立 layer / overlay / manifest boxes 字段；缓存 key 独立于 Safe；损坏 → miss
 *  - CLI：与 whiten-cache-cli.mjs 同输入/输出契约；page → status 命中；autoWhiten=false → none
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { PNG } from 'pngjs';
import { runHybridPage, HYBRID_VERSION, HYBRID_DEFAULTS, collectHybridTargets, normalizeHybridRange } from '../lib/whiten-hybrid.mjs';
import * as Ink from '../lib/whiten-hybrid-ink.mjs';
import * as Contour from '../lib/whiten-hybrid-contour.mjs';
import {
  HYBRID_CACHE_VERSION, buildHybridCachePlan, buildHybridCacheSignature, hybridCacheKeyFromSignature,
  lookupHybridCache, writeHybridCacheEntry, readHybridCacheEntry, findCachedHybridEntriesForFile,
  listHybridCacheEntries, clearHybridCache,
} from '../lib/whiten-hybrid-cache.mjs';
import { buildWhitenCachePlan } from '../lib/whiten-cache.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const STUDIO = path.resolve(HERE, '..');

function tmpDir(tag = 'hybrid') { return fs.mkdtempSync(path.join(os.tmpdir(), `psd-whiten-${tag}-`)); }
function fill(data, W, x0, y0, x1, y1, rgb) {
  for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) { const o = (y * W + x) * 4; data[o] = rgb[0]; data[o + 1] = rgb[1]; data[o + 2] = rgb[2]; data[o + 3] = 255; }
}
function blank(W, H, rgb = [255, 255, 255]) {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) { data[i * 4] = rgb[0]; data[i * 4 + 1] = rgb[1]; data[i * 4 + 2] = rgb[2]; data[i * 4 + 3] = 255; }
  return { width: W, height: H, data };
}
function label({ i = 1, poly, group = '框内', positionType = 1, content = 'テスト', slid = `s_${i}`, rank = i - 1 } = {}) {
  const xs = poly.filter((_, k) => k % 2 === 0), ys = poly.filter((_, k) => k % 2 === 1);
  return { i, pos: i, x: (Math.min(...xs) + Math.max(...xs)) / 2, y: (Math.min(...ys) + Math.max(...ys)) / 2, group, contents: content,
    font: { i, poly, box: [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)], slid, rank, position_type: positionType } };
}
function closedBubbleImage({ extraBar = false } = {}) {
  const W = 900, H = 700, data = blank(W, H).data;
  // 气泡面积约 47k / 630k = 7.5% 页（≤ B 的 12% 上限；合成页比真实页小，故缩小气泡）
  const CX = 450, CY = 350, RX = 150, RY = 100, TH = 6;
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const d1 = Math.sqrt(((x - CX) / RX) ** 2 + ((y - CY) / RY) ** 2);
    const d2 = Math.sqrt(((x - CX) / (RX - TH)) ** 2 + ((y - CY) / (RY - TH)) ** 2);
    if (d1 <= 1 && d2 >= 1) fill(data, W, x, y, x + 1, y + 1, [0, 0, 0]);
  }
  const glyphs = [[410, 310, 26, 34], [410, 350, 26, 10], [410, 366, 26, 10], [450, 310, 26, 34], [450, 350, 26, 10], [450, 366, 26, 10]];
  for (const [gx, gy, gw, gh] of glyphs) fill(data, W, gx, gy, gx + gw, gy + gh, [0, 0, 0]);
  if (extraBar) fill(data, W, 500, 300, 514, 430, [0, 0, 0]); // 14×130=1820px 实心长竖条（>1400, fill=1；距字形 24px）
  // ROI 完全落在气泡内部（不含描边，避免 coverage 把描边算进分母）
  return { image: { width: W, height: H, data }, poly: [0.42, 0.40, 0.58, 0.40, 0.58, 0.62, 0.42, 0.62] };
}
function edgeBubbleImage() {
  // 480×400 白页 + 左缘裁切的气泡（左半被页边裁掉）→ B 的 touch-border 失败，B-edge 接管。
  const W = 480, H = 400, data = blank(W, H).data;
  const CX = 80, CY = 200, RX = 100, RY = 120, TH = 6;
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const d1 = Math.sqrt(((x - CX) / RX) ** 2 + ((y - CY) / RY) ** 2);
    const d2 = Math.sqrt(((x - CX) / (RX - TH)) ** 2 + ((y - CY) / (RY - TH)) ** 2);
    if (d1 <= 1 && d2 >= 1) fill(data, W, x, y, x + 1, y + 1, [0, 0, 0]);
  }
  const glyphs = [[55, 170, 20, 24], [55, 198, 20, 8], [83, 170, 20, 24], [83, 198, 20, 8]];
  for (const [gx, gy, gw, gh] of glyphs) fill(data, W, gx, gy, gx + gw, gy + gh, [0, 0, 0]);
  return { image: { width: W, height: H, data }, poly: [0.10, 0.40, 0.34, 0.40, 0.34, 0.60, 0.10, 0.60] };
}
function titleImage() {
  const W = 600, H = 300, data = blank(W, H).data;
  // 每个字形块 <600px（N 规则：大实心块 area>600&fill>0.88 拒绝；真实粗体字有洞/非实心）
  for (const [x, y, w, h] of [[250, 130, 20, 20], [275, 130, 20, 20], [300, 130, 20, 20], [325, 130, 10, 20]]) fill(data, W, x, y, x + w, y + h, [0, 0, 0]);
  return { image: { width: W, height: H, data }, poly: [0.36, 0.34, 0.64, 0.34, 0.64, 0.58, 0.36, 0.58] };
}

test('targets/range：hybrid 默认全部组；range 过滤与去重；range 归一化排序', () => {
  const poly = [0.1, 0.1, 0.3, 0.1, 0.3, 0.3, 0.1, 0.3];
  const labels = [label({ i: 1, poly, group: '框内' }), label({ i: 2, poly, group: '框外', positionType: 2 }), { ...label({ i: 1, poly, group: '框内' }), contents: 'dup' }];
  const all = collectHybridTargets({ labels, width: 600, height: 400 });
  assert.deepEqual(all.range, ['框内', '框外']);
  assert.equal(all.targets.length, 2);
  assert.equal(all.targets[1].position_type, 2);
  assert.equal(all.targets[1].slid, 's_2');
  const onlyInner = collectHybridTargets({ labels, width: 600, height: 400, rangeGroups: '框内' });
  assert.equal(onlyInner.targets.length, 1);
  assert.deepEqual(normalizeHybridRange(['框外', '框内', '框内'], labels), ['框内', '框外']);
});

test('闭合气泡 → hybrid-b；每框独立 layer；manifest boxes 字段齐；overlay alpha=mask', () => {
  const { image, poly } = closedBubbleImage();
  const labels = [label({ i: 1, poly })];
  const res = runHybridPage({ image, labels });
  assert.equal(res.layers.length, 1);
  const l = res.layers[0];
  assert.equal(l.algorithm, 'hybrid-b');
  assert.equal(l.hybridKind, 'b');
  assert.equal(l.fallback, null);
  assert.equal(l.fillMode, 'solid');
  assert.equal(l.fill, '#ffffff');
  assert.ok(l.maskPx > 500 && l.coverage >= 0.85, `mask=${l.maskPx} cov=${l.coverage}`);
  // coverage 语义：ROI 内暗墨 inkRemoved/inkBefore
  assert.ok(l.inkRemovedPx <= l.inkPx && l.coverage > 0.9);
  const dir = tmpDir('bubble');
  const plan = buildHybridCachePlan({ image: { sha256: 'a'.repeat(64), width: 900, height: 700 }, labels, effPpi: 72 });
  const manifest = writeHybridCacheEntry({ cacheRoot: dir, plan, imageSha256: 'a'.repeat(64), image, result: res, projectId: 'p1', fileId: 'f1', durationMs: 5 });
  assert.equal(manifest.cacheVersion, HYBRID_CACHE_VERSION);
  assert.equal(manifest.algorithmVersion, HYBRID_VERSION);
  assert.equal(manifest.previewAlgorithm, 'hybrid');
  assert.equal(manifest.partial, false);
  assert.equal(manifest.layersCount, 1);
  assert.equal(manifest.boxes.length, 1);
  const b = manifest.boxes[0];
  for (const k of ['index', 'slid', 'rank', 'position_type', 'group', 'label_key', 'algorithm', 'fallback', 'coverage', 'maskPx', 'bbox', 'warnings', 'reason', 'fill', 'layer', 'experimentKind', 'hybridKind', 'previewAlgorithm']) assert.ok(k in b, k);
  assert.equal(b.algorithm, 'hybrid-b');
  assert.equal(b.slid, 's_1');
  assert.equal(b.bbox.x1 > b.bbox.x0 && b.bbox.y1 > b.bbox.y0, true);
  assert.equal(b.layer, manifest.layers[0].path);
  assert.equal(b.experimentKind, 'hybrid-b');
  assert.ok(fs.existsSync(path.join(dir, plan.key, 'overlay.png')));
  assert.ok(fs.existsSync(path.join(dir, plan.key, manifest.layers[0].path)));
  const ov = PNG.sync.read(fs.readFileSync(path.join(dir, plan.key, 'overlay.png')));
  let opaque = 0; for (let i = 0; i < 900 * 700; i++) if (ov.data[i * 4 + 3] > 0) opaque++;
  assert.ok(opaque >= l.maskPx && opaque < 900 * 700);
  // 缓存命中 / 损坏 → miss / 列表
  assert.equal(lookupHybridCache(dir, plan).hit, true);
  assert.equal(readHybridCacheEntry(dir, plan.key).key, plan.key);
  assert.equal(findCachedHybridEntriesForFile(dir, 'p1', 'f1').length, 1);
  assert.equal(clearHybridCache(dir, { projectId: 'p1', fileId: 'f1' }).cleared, 1);
  assert.equal(lookupHybridCache(dir, plan).hit, false);
  fs.rmSync(dir, { recursive: true, force: true });
});

// ---------------------------------------------------------------------------
// Round19：A+ 抗描边 / B+ 误涂守卫 / 重复层去重
// ---------------------------------------------------------------------------

test('Round19 A+ 抗描边：软 AA 残边被吸收、纯白背景不越界、非均匀网点背景 skip', () => {
  const W = 400, H = 300; const data = blank(W, H, [255, 255, 255]).data;
  const core = [];
  for (let y = 100; y < 160; y++) for (let x = 210; x < 218; x++) core.push([x, y]);
  for (let y = 100; y < 108; y++) for (let x = 185; x < 245; x++) core.push([x, y]);
  const coreSet = new Set(core.map(([x, y]) => y * W + x));
  for (const [x, y] of core) fill(data, W, x, y, x + 1, y + 1, [20, 20, 20]);
  // 1–2px 软 AA 环（L=248，对白底 dL=7：旧 aaContrast=9 吸收不到，新 v3 可吸收）
  const ring = [];
  for (const [x, y] of core) for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) {
    const nx = x + dx, ny = y + dy; if (nx < 0 || ny < 0 || nx >= W || ny >= H) continue;
    const i = ny * W + nx; if (coreSet.has(i)) continue;
    if (data[i * 4] === 255) { data[i * 4] = 248; data[i * 4 + 1] = 248; data[i * 4 + 2] = 248; ring.push(i); }
  }
  const image = { width: W, height: H, data };
  const roi = Ink.buildRoi([0.45, 0.25, 0.65, 0.25, 0.65, 0.65, 0.45, 0.65], W, H);
  const run = (opts) => { Ink.setInkParams(opts); return Ink.inktrace(image, roi, Ink.getInkParams()); };
  const oldR = run({ scope: 'roi', aaMaxDist: 2, aaContrast: 9, aaMinDlum: 4 });
  const newR = run({ scope: 'roi' });
  assert.equal(oldR.result.status, 'ok');
  assert.equal(newR.result.status, 'ok');
  const remain = (r) => { let n = 0; for (const i of ring) { const o = i * 4; const L = 0.299 * r.out[o] + 0.587 * r.out[o + 1] + 0.114 * r.out[o + 2]; if (L <= 252) n++; } return n; };
  const oldRemain = remain(oldR), newRemain = remain(newR);
  assert.ok(oldRemain > ring.length * 0.8, `旧参数应残留 AA 环（${oldRemain}/${ring.length}）`);
  assert.ok(newRemain <= ring.length * 0.05, `新参数应吸收 AA 环（${newRemain}/${ring.length}）`);
  // 不越界：纯白背景不被改写（dL=0 不进 mask）
  let changedWhite = 0;
  for (let i = 0; i < W * H; i++) if (image.data[i * 4] === 255 && newR.out[i * 4] !== 255) changedWhite++;
  assert.equal(changedWhite, 0, 'A+ 生长不应吃纯白背景');
  // 非均匀背景（网点）：A+ 保守 skip（避免 0014 #3 类白斑）
  const W2 = 320, H2 = 240; const d2 = blank(W2, H2, [255, 255, 255]).data;
  for (let y = 60; y < 180; y += 7) for (let x = 60; x < 260; x += 7) fill(d2, W2, x, y, x + 3, y + 3, [90, 90, 90]);
  for (let y = 100; y < 140; y++) for (let x = 140; x < 170; x++) fill(d2, W2, x, y, x + 1, y + 1, [10, 10, 10]);
  const roi2 = Ink.buildRoi([0.2, 0.3, 0.9, 0.3, 0.9, 0.75, 0.2, 0.75], W2, H2);
  Ink.setInkParams({ scope: 'roi' });
  const r2 = Ink.inktrace({ width: W2, height: H2, data: d2 }, roi2, Ink.getInkParams());
  assert.notEqual(r2.result.status, 'ok');
  assert.match(r2.result.reason, /背景不均匀/);
});

test('Round19 B+ 字形洞限文本框：泡内小装饰（ROI 外，<1400px）不再被当字形洞填掉', () => {
  const W = 900, H = 700; const data = blank(W, H, [255, 255, 255]).data;
  const CX = 450, CY = 350, RX = 170, RY = 120, TH = 6;
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const d1 = Math.sqrt(((x - CX) / RX) ** 2 + ((y - CY) / RY) ** 2);
    const d2 = Math.sqrt(((x - CX) / (RX - TH)) ** 2 + ((y - CY) / (RY - TH)) ** 2);
    if (d1 <= 1 && d2 >= 1) fill(data, W, x, y, x + 1, y + 1, [0, 0, 0]);
  }
  // 文本（ROI 内）
  for (const [x0, y0, x1, y1] of [[430, 300, 438, 360], [450, 300, 458, 360], [420, 300, 450, 308], [470, 300, 478, 360], [488, 300, 496, 360], [470, 328, 496, 336]]) fill(data, W, x0, y0, x1, y1, [0, 0, 0]);
  // 泡内装饰 24×24=576px（ROI 外；旧规则 area<1400 会当字形洞填掉）
  fill(data, W, 560, 320, 584, 344, [0, 0, 0]);
  const image = { width: W, height: H, data };
  Contour.setContourParams({ strokeRescue: 1, edgeEnabled: 1 });
  const page = Contour.makePageFromImage(image, {});
  const poly = [0.42, 0.40, 0.58, 0.40, 0.58, 0.60, 0.42, 0.60];
  const roi = Contour.buildRoi(W, H, poly, 0);
  const ch = Contour.chooseDomain(page, roi, '');
  assert.equal(ch.ok, true, `B 闭合域应成立：${ch.reason || ''}`);
  page.cache.bgByBarrier.set(ch.barrierKey, { bg: ch.bg, bgLum: ch.bgLum });
  const count = (g, x0, y0, x1, y1) => { let n = 0; for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) if (g.mask[y * W + x]) n++; return n; };
  const gOld = Contour.buildGroup(page, ch.barrierKey, ch.compId);
  assert.ok(count(gOld, 560, 320, 584, 344) > 400, '旧行为会把 ROI 外小装饰当字形洞填掉');
  const gNew = Contour.buildGroup(page, ch.barrierKey, ch.compId, { roiBoxes: [roi.bbox], roiPad: 12 });
  assert.equal(count(gNew, 560, 320, 584, 344), 0, 'ROI 外装饰必须保留');
  assert.ok((gNew.stats.outsideGlyphs || 0) >= 1);
});

test('Round19 B+ coverage 守卫：画面暗块占比高（p11 类）→ 不接受 B+，不整片误涂', () => {
  const W = 1400, H = 1000; const data = blank(W, H, [255, 255, 255]).data;
  // 白色地面被黑框围住（闭合域）
  fill(data, W, 350, 250, 750, 258, [0, 0, 0]); fill(data, W, 350, 542, 750, 550, [0, 0, 0]);
  fill(data, W, 350, 250, 358, 550, [0, 0, 0]); fill(data, W, 742, 250, 750, 550, [0, 0, 0]);
  // 画面暗块 100×80=8000（ROI 内；structural，不应被涂）
  fill(data, W, 450, 330, 550, 410, [0, 0, 0]);
  // ROI 内少量文字墨
  for (const [x0, y0, x1, y1] of [[600, 330, 608, 380], [620, 330, 628, 380], [600, 342, 628, 350], [640, 340, 680, 348]]) fill(data, W, x0, y0, x1, y1, [0, 0, 0]);
  const poly = [0.30, 0.30, 0.50, 0.30, 0.50, 0.50, 0.30, 0.50];
  const res = runHybridPage({ image: { width: W, height: H, data }, labels: [label({ i: 1, poly, positionType: 1 })] });
  assert.ok(!res.layers.some((l) => l.algorithm === 'hybrid-b'), 'B+ 不应接受（ROI 暗墨覆盖不足/结构暗块）');
  assert.match(res.skipped[0]?.reason || '', /guard: low-coverage|roi-ratio|structural-dark/);
});

test('R28 B+ 覆盖率 0.5–0.8 守卫：整泡 mask 漏掉部分 ROI 墨迹 → 回退 A+ 只擦文字', () => {
  const { image } = closedBubbleImage();
  // ROI 向下扩到气泡外，并放一块 ROI 内的结构暗块：B+ 整泡 mask 覆盖不到它，coverage 约 0.70。
  const extPoly = [0.42, 0.40, 0.58, 0.40, 0.58, 0.68, 0.42, 0.68];
  fill(image.data, 900, 420, 452, 450, 474, [0, 0, 0]);
  const labels = [label({ i: 1, poly: extPoly })];
  // 旧阈值（0.5）会接受 B+，留下未覆盖的 ROI 墨迹
  const oldRes = runHybridPage({ image, labels, options: { bGuards: { minCoverage: 0.5, minCoverageLoose: 0.6 } } });
  assert.equal(oldRes.layers[0]?.algorithm, 'hybrid-b', '旧阈值下应为 B+（用于对比）');
  // R28 默认阈值 0.8 → B+ 拒绝 → A+ 只擦字形
  const res = runHybridPage({ image, labels });
  assert.equal(res.layers.length, 1, JSON.stringify(res.skipped));
  assert.equal(res.layers[0].algorithm, 'hybrid-a');
  assert.equal(res.layers[0].fallback, 'inktrace');
  assert.equal(HYBRID_DEFAULTS.bGuards.minCoverage, 0.8);
});

test('Round19 同页重复层去重：同一物理框的重复目标只产生一层并写 warning', () => {
  const { image, poly } = closedBubbleImage();
  const labels = [label({ i: 1, poly }), label({ i: 2, poly })];
  const res = runHybridPage({ image, labels });
  const bLayers = res.layers.filter((l) => l.algorithm === 'hybrid-b');
  assert.equal(bLayers.length, 1, '重复目标应去重为 1 层');
  assert.ok(res.warnings.some((w) => /去重/.test(w)));
});

test('页边开口/裁切气泡 → B-edge（hybrid-b, fallback=edge）接管', () => {
  const { image, poly } = edgeBubbleImage();
  const labels = [label({ i: 1, poly })];
  const res = runHybridPage({ image, labels });
  assert.equal(res.layers.length, 1, JSON.stringify(res.skipped));
  const l = res.layers[0];
  assert.equal(l.algorithm, 'hybrid-b');
  assert.equal(l.fallback, 'edge');
  assert.equal(l.reason, 'edge-recovery');
  assert.ok(l.maskPx > 500);
  assert.ok(l.coverage >= 0.85, `cov=${l.coverage}`);
});

test('非气泡平底白字（type=2）→ N；画面上/深底/彩色页 → skip/守卫', () => {
  const { image, poly } = titleImage();
  const labels = [label({ i: 1, poly, group: '框外', positionType: 2 })];
  const res = runHybridPage({ image, labels });
  assert.equal(res.layers.length, 1, JSON.stringify(res.skipped));
  const l = res.layers[0];
  assert.equal(l.algorithm, 'hybrid-n');
  assert.equal(l.fallback, 'non-bubble');
  assert.equal(l.fillMode, 'solid');
  assert.ok(l.maskPx > 100 && l.coverage >= 0.95);

  // 深底白字（type=2）→ 全部 skip；N 拒绝低亮度
  const dark = blank(600, 300, [10, 10, 10]);
  fill(dark.data, 600, 250, 120, 280, 156, [255, 255, 255]);
  const darkRes = runHybridPage({ image: dark, labels: [label({ i: 1, poly, group: '框外', positionType: 2 })] });
  assert.equal(darkRes.layers.length, 0);
  assert.equal(darkRes.partial, true);
  assert.match(darkRes.skipped[0].reason, /B\+: position_type=2/);
  assert.match(darkRes.skipped[0].reason, /A\+:/);

  // 彩色页 → 整页颜色守卫（即使有气泡也不处理）
  const colour = closedBubbleImage();
  for (let i = 0; i < 900 * 700; i++) { const o = i * 4; if (colour.image.data[o] === 255 && colour.image.data[o + 1] === 255) { colour.image.data[o] = 250; colour.image.data[o + 1] = 220; colour.image.data[o + 2] = 90; } }
  const colRes = runHybridPage({ image: colour.image, labels: [label({ i: 1, poly: colour.poly })] });
  assert.equal(colRes.layers.length, 0);
  assert.equal(colRes.pageColorBlocked, true);
  assert.ok(colRes.warnings.some((w) => w.includes('colour page guard')));
  assert.equal(colRes.skipped[0].reason.includes('colour page guard'), true);
  const dir = tmpDir('colour');
  const plan = buildHybridCachePlan({ image: { sha256: 'b'.repeat(64), width: 900, height: 700 }, labels: [label({ i: 1, poly: colour.poly })], effPpi: 72 });
  const man = writeHybridCacheEntry({ cacheRoot: dir, plan, imageSha256: 'b'.repeat(64), image: colour.image, result: colRes });
  assert.equal(man.partial, true);
  assert.equal(man.layersCount, 0);
  assert.equal(man.boxes[0].algorithm, 'skip');
  assert.equal(man.boxes[0].experimentKind, 'hybrid-skip');
  fs.rmSync(dir, { recursive: true, force: true });
});

test('长竖破折号（实心长条，area>1400）→ B+ stroke rescue 清掉（闭合泡）', () => {
  const { image, poly } = closedBubbleImage({ extraBar: true });
  const labels = [label({ i: 1, poly })];
  const res = runHybridPage({ image, labels });
  assert.equal(res.layers.length, 1, JSON.stringify(res.skipped));
  const l = res.layers[0];
  assert.equal(l.algorithm, 'hybrid-b');
  // 长条中心 (506, 370) 必须被 layer 覆盖（被救为 glyph 并擦除）
  const lx = 506 - l.left, ly = 370 - l.top;
  assert.ok(lx >= 0 && ly >= 0 && lx < l.imageData.width && ly < l.imageData.height);
  const o = (ly * l.imageData.width + lx) * 4;
  assert.equal(l.imageData.data[o + 3], 255, '长竖条中心应被涂白层覆盖');
});

test('key：hybrid 独立于 Safe；稳定；敏感 image/vertices/range/effPpi；signature 带 previewAlgorithm', () => {
  const { image, poly } = closedBubbleImage();
  const labels = [label({ i: 1, poly })];
  const imageMeta = { sha256: 'c'.repeat(64), width: 900, height: 700 };
  const p1 = buildHybridCachePlan({ image: imageMeta, labels, effPpi: 72 });
  const p2 = buildHybridCachePlan({ image: imageMeta, labels, effPpi: 72 });
  assert.equal(p1.key, p2.key);
  assert.equal(p1.key, hybridCacheKeyFromSignature(p1.signature));
  assert.equal(p1.signature.previewAlgorithm, 'hybrid');
  assert.equal(p1.signature.cacheVersion, HYBRID_CACHE_VERSION);
  assert.equal(p1.signature.algorithmVersion, HYBRID_VERSION);
  assert.equal(p1.key.length, 64);
  const safe = buildWhitenCachePlan({ image: imageMeta, labels, whiten: { algorithm: 'bubble', fill: 'bubble', tolerance: 16, contract: 2, seedPad: 4, range: '框内' }, effPpi: 72 });
  assert.notEqual(p1.key, safe.key);
  assert.notEqual(buildHybridCacheSignature({ image: { ...imageMeta, sha256: 'd'.repeat(64) }, labels }).image.sha256, p1.signature.image.sha256);
  assert.notEqual(buildHybridCachePlan({ image: imageMeta, labels, effPpi: 144 }).key, p1.key);
  assert.notEqual(buildHybridCachePlan({ image: imageMeta, labels, effPpi: 72, rangeGroups: '框外' }).key, p1.key);
  const moved = [label({ i: 1, poly: poly.map((v, k) => (k % 2 === 0 ? v + 0.01 : v)) })];
  assert.notEqual(buildHybridCachePlan({ image: imageMeta, labels: moved, effPpi: 72 }).key, p1.key);
  // 译文/字体/方向不影响 key
  const withText = [{ ...labels[0], contents: '別訳', font: { ...labels[0].font, dir: 'vertical' } }];
  assert.equal(buildHybridCachePlan({ image: imageMeta, labels: withText, effPpi: 72 }).key, p1.key);
});

test('CLI：page/status 同契约；独立 key；autoWhiten=false → none；缓存命中', () => {
  const { image, poly } = closedBubbleImage();
  const dir = tmpDir('cli');
  const png = path.join(dir, 'page.png');
  const p = new PNG({ width: image.width, height: image.height });
  p.data = Buffer.from(image.data.buffer, image.data.byteOffset, image.data.length);
  fs.writeFileSync(png, PNG.sync.write(p));
  const input = {
    projectId: 'p_cli', fileId: 'f_cli', effPpi: 72, autoWhiten: true,
    image: { path: png, width: 900, height: 700, name: 'page.png' },
    labels: [label({ i: 1, poly })],
    whiten: { previewAlgorithm: 'hybrid', range: ['框内'] },
  };
  const inp = path.join(dir, 'input.json');
  fs.writeFileSync(inp, JSON.stringify(input));
  const cache = path.join(dir, 'cache');
  const run = (args) => {
    const proc = spawnSync(process.execPath, [path.join(STUDIO, 'whiten-hybrid-cache-cli.mjs'), ...args, '--json'], { cwd: STUDIO, encoding: 'utf8', maxBuffer: 16 * 1024 * 1024 });
    assert.equal(proc.status, 0, proc.stderr || proc.stdout);
    return JSON.parse((proc.stdout || '').trim().split('\n').pop());
  };
  const page = run(['--mode', 'page', '--input', inp, '--cache-dir', cache]);
  assert.equal(page.ok, true);
  assert.equal(page.status, 'ready');
  assert.equal(page.cacheHit, false);
  assert.equal(page.previewAlgorithm, 'hybrid');
  assert.equal(page.layersCount, 1);
  assert.equal(page.boxes[0].algorithm, 'hybrid-b');
  assert.ok(page.overlayPath && fs.existsSync(page.overlayPath));
  const hit = run(['--mode', 'page', '--input', inp, '--cache-dir', cache]);
  assert.equal(hit.cacheHit, true);
  assert.equal(hit.key, page.key);
  const st = run(['--mode', 'status', '--input', inp, '--cache-dir', cache]);
  assert.equal(st.status, 'ready');
  assert.equal(st.cacheHit, true);
  assert.equal(st.key, page.key);
  const staleInput = { ...input, whiten: { previewAlgorithm: 'hybrid', range: ['框外'] } };
  const staleInp = path.join(dir, 'input-stale.json');
  fs.writeFileSync(staleInp, JSON.stringify(staleInput));
  const stStale = run(['--mode', 'status', '--input', staleInp, '--cache-dir', cache]);
  assert.equal(stStale.status, 'stale');
  assert.equal(stStale.cacheHit, false);
  assert.equal(stStale.latestKey, page.key);
  fs.writeFileSync(inp, JSON.stringify({ ...input, autoWhiten: false }));
  const off = run(['--mode', 'page', '--input', inp, '--cache-dir', cache]);
  assert.equal(off.enabled, false);
  assert.equal(off.status, 'none');
  assert.equal(off.key, null);
  fs.rmSync(dir, { recursive: true, force: true });
});
