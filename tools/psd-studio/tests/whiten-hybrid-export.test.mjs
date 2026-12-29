/**
 * Round23：PSD 导出 hybrid 涂白 = 固定 2 层（整泡 hybrid-b + 仅文字 hybrid-a/n）。
 *
 * 契约：
 *  - whitenAlgorithm='hybrid'（仅 autoWhiten=true 生效）；复用 runHybridPage，处理全部 labels；
 *  - 至少接受 1 框 → 「涂白」组内固定 2 层（bg 之上、文字组之下）：
 *      下层 涂白·整泡（hybrid-b）     = 所有 hybrid-b（含 B-edge）
 *      上层 涂白·仅文字（hybrid-a/n） = 所有 hybrid-a + hybrid-n（A 在前、N 在后）
 *    某类为空仍保留透明空层；全部 skip / 彩色页不建「涂白」组；
 *  - comp = bg → B → A/N（与导出浏览 preview overlay 的 B→A→N 逐像素一致）；
 *  - whitenLayerMode=perBox 不适用（warning + 2 层 singleGroup）；Safe-only 参数不参与 hybrid；不读不写 Safe 缓存。
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { PNG } from 'pngjs';
import {
  buildPagePsd,
  normalizeOptions,
  OptionError,
} from '../lib/psd-builder.mjs';
import {
  runHybridPage,
  mergeHybridLayersForExport,
  HYBRID_EXPORT_LAYER_NAMES,
  HYBRID_VERSION,
} from '../lib/whiten-hybrid.mjs';
import { buildHybridCachePlan, writeHybridCacheEntry } from '../lib/whiten-hybrid-cache.mjs';
import {
  readBack,
  readPsdRaw,
  flattenLayers,
  textLayers,
  tmpDir,
  buildLabelPlus,
  writeTree,
  zipDir,
} from './helpers.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CLI = path.resolve(HERE, '..', 'cli.mjs');
const B_LAYER = '涂白·整泡（hybrid-b）';
const AN_LAYER = '涂白·仅文字（hybrid-a/n）';

// ---------------------------------------------------------------------------
// 合成图/标签工具（与 whiten-hybrid.test.mjs 同源）
// ---------------------------------------------------------------------------
function fill(data, W, x0, y0, x1, y1, rgb) {
  for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) {
    const o = (y * W + x) * 4;
    data[o] = rgb[0]; data[o + 1] = rgb[1]; data[o + 2] = rgb[2]; data[o + 3] = 255;
  }
}
function blank(W, H, rgb = [255, 255, 255]) {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) { data[i * 4] = rgb[0]; data[i * 4 + 1] = rgb[1]; data[i * 4 + 2] = rgb[2]; data[i * 4 + 3] = 255; }
  return { width: W, height: H, data };
}
function ellipse(data, W, H, CX, CY, RX, RY, TH) {
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const d1 = Math.sqrt(((x - CX) / RX) ** 2 + ((y - CY) / RY) ** 2);
    const d2 = Math.sqrt(((x - CX) / (RX - TH)) ** 2 + ((y - CY) / (RY - TH)) ** 2);
    if (d1 <= 1 && d2 >= 1) fill(data, W, x, y, x + 1, y + 1, [0, 0, 0]);
  }
}
function mkLabel({ i, poly, group = '框内', positionType = 1, contents = '测试译文' }) {
  const xs = poly.filter((_, k) => k % 2 === 0);
  const ys = poly.filter((_, k) => k % 2 === 1);
  return {
    i, pos: i,
    x: (Math.min(...xs) + Math.max(...xs)) / 2,
    y: (Math.min(...ys) + Math.max(...ys)) / 2,
    group, contents,
    font: {
      i, poly,
      box: [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)],
      slid: `s_${i}`, rank: i - 1, position_type: positionType,
    },
  };
}
function normPoly(W, H, x0, y0, x1, y1) {
  return [x0 / W, y0 / H, x1 / W, y0 / H, x1 / W, y1 / H, x0 / W, y1 / H];
}

// B-only：闭合泡（900×600，ROI 完全落在泡内；B+ 覆盖整泡）
function bOnlyPage() {
  const W = 900, H = 600, image = blank(W, H);
  ellipse(image.data, W, H, 450, 300, 150, 100, 6);
  for (const [gx, gy, gw, gh] of [[405, 275, 18, 24], [428, 275, 18, 24], [405, 305, 18, 8], [425, 305, 18, 8], [450, 275, 18, 24], [450, 305, 18, 8]]) {
    fill(image.data, W, gx, gy, gx + gw, gy + gh, [0, 0, 0]);
  }
  const labels = [mkLabel({ i: 1, poly: normPoly(W, H, 390, 260, 510, 340), group: '框内', positionType: 1 })];
  return { image, labels };
}

// A-only：闭合泡内 B 的 coverage 不足（ROI 里有一块 40×40 结构暗块）→ B 拒绝 → A+ 只擦字形
function aOnlyPage() {
  const W = 900, H = 600, image = blank(W, H);
  ellipse(image.data, W, H, 300, 210, 160, 110, 6);
  fill(image.data, W, 320, 190, 360, 230, [0, 0, 0]); // A 拒绝的 solid-block（B 也保留），让 B coverage < 0.5
  for (const [gx, gy, gw, gh] of [[240, 180, 20, 14], [265, 180, 20, 14], [240, 200, 20, 14], [265, 200, 20, 14], [240, 225, 20, 6], [265, 225, 20, 6]]) {
    fill(image.data, W, gx, gy, gx + gw, gy + gh, [0, 0, 0]);
  }
  const labels = [mkLabel({ i: 1, poly: normPoly(W, H, 220, 160, 380, 260), group: '框内', positionType: 1 })];
  return { image, labels, aGlyphs: [[240, 180, 20, 14], [265, 180, 20, 14], [240, 200, 20, 14], [265, 200, 20, 14], [240, 225, 20, 6], [265, 225, 20, 6]], aBlock: [320, 190, 360, 230] };
}

// N-only：非气泡平底黑字（type=2 框外）→ N
function nOnlyPage() {
  const W = 600, H = 300, image = blank(W, H);
  for (const [x, y, w, h] of [[250, 130, 20, 20], [275, 130, 20, 20], [300, 130, 20, 20], [325, 130, 10, 20]]) fill(image.data, W, x, y, x + w, y + h, [0, 0, 0]);
  const labels = [mkLabel({ i: 1, poly: [0.36, 0.34, 0.64, 0.34, 0.64, 0.58, 0.36, 0.58], group: '框外', positionType: 2 })];
  return { image, labels };
}

// B + B-edge 同页：左闭合泡 + 右页边裁切泡（两者都是 hybrid-b；后者 fallback=edge）
function bAndEdgePage() {
  const W = 1000, H = 600, image = blank(W, H);
  ellipse(image.data, W, H, 300, 300, 140, 100, 6);
  for (const [gx, gy, gw, gh] of [[255, 280, 18, 24], [278, 280, 18, 24], [255, 308, 18, 8], [275, 308, 18, 8], [300, 280, 18, 24], [300, 308, 18, 8]]) {
    fill(image.data, W, gx, gy, gx + gw, gy + gh, [0, 0, 0]);
  }
  ellipse(image.data, W, H, 1000, 300, 100, 120, 6); // 右缘裁切 → 内部触页边 → B fails touch-border → B-edge
  for (const [gx, gy, gw, gh] of [[930, 285, 16, 20], [950, 285, 16, 20], [930, 310, 16, 6], [948, 310, 16, 6], [930, 330, 16, 20], [950, 330, 16, 20]]) {
    fill(image.data, W, gx, gy, gx + gw, gy + gh, [0, 0, 0]);
  }
  const labels = [
    mkLabel({ i: 1, poly: normPoly(W, H, 240, 260, 360, 340), group: '框内', positionType: 1 }),
    mkLabel({ i: 2, poly: normPoly(W, H, 918, 240, 986, 360), group: '框内', positionType: 1 }),
  ];
  return { image, labels };
}

// B + A + N 同页：左 A 泡（结构暗块导致 B 落选）、中 B 闭合泡、右 N 平底字（type=2 框外），全部白底 → 过页色守卫
function combinedPage() {
  const W = 1800, H = 600, image = blank(W, H);
  // A 区（x 140..460, y 100..320）
  ellipse(image.data, W, H, 300, 210, 160, 110, 6);
  fill(image.data, W, 320, 190, 360, 230, [0, 0, 0]);
  for (const [gx, gy, gw, gh] of [[240, 180, 20, 14], [265, 180, 20, 14], [240, 200, 20, 14], [265, 200, 20, 14], [240, 225, 20, 6], [265, 225, 20, 6]]) {
    fill(image.data, W, gx, gy, gx + gw, gy + gh, [0, 0, 0]);
  }
  // B 区（x 750..1050, y 110..310）
  ellipse(image.data, W, H, 900, 210, 150, 100, 6);
  for (const [gx, gy, gw, gh] of [[855, 185, 18, 24], [878, 185, 18, 24], [855, 215, 18, 8], [875, 215, 18, 8], [900, 185, 18, 24], [900, 215, 18, 8]]) {
    fill(image.data, W, gx, gy, gx + gw, gy + gh, [0, 0, 0]);
  }
  // N 区（x 1450..1535, y 130..150）
  for (const [x, y, w, h] of [[1450, 130, 20, 20], [1475, 130, 20, 20], [1500, 130, 20, 20], [1525, 130, 10, 20]]) fill(image.data, W, x, y, x + w, y + h, [0, 0, 0]);
  const labels = [
    mkLabel({ i: 1, poly: normPoly(W, H, 220, 160, 380, 260), group: '框内', positionType: 1, contents: 'A枠' }),
    mkLabel({ i: 2, poly: normPoly(W, H, 840, 170, 960, 250), group: '框内', positionType: 1, contents: 'B枠' }),
    mkLabel({ i: 3, poly: normPoly(W, H, 1416, 102, 1584, 174), group: '框外', positionType: 2, contents: 'N題' }),
  ];
  return { image, labels };
}

function hybridBuild(image, labels, extra = {}, allLabels = labels, groupOrder = ['框内', '框外']) {
  return buildPagePsd({
    image, labels, allLabels, groupOrder,
    options: { autoWhiten: true, whitenAlgorithm: 'hybrid', rasterText: false, textDirection: 'keep', ...extra },
  });
}

// ---------------------------------------------------------------------------
// 读取 PSD / 与引擎 + 预览 overlay 对账
// ---------------------------------------------------------------------------
function layerToPage(layer, W, H) {
  const out = new Uint8ClampedArray(W * H * 4);
  const { left = 0, top = 0, imageData } = layer || {};
  if (!imageData) return out;
  const { width: lw, height: lh, data: src } = imageData;
  for (let y = 0; y < lh; y++) for (let x = 0; x < lw; x++) {
    const dx = left + x, dy = top + y;
    if (dx < 0 || dy < 0 || dx >= W || dy >= H) continue;
    const so = (y * lw + x) * 4, d = (dy * W + dx) * 4;
    out[d] = src[so]; out[d + 1] = src[so + 1]; out[d + 2] = src[so + 2]; out[d + 3] = src[so + 3];
  }
  return out;
}
function pageFromEngineLayers(layers, W, H) {
  const out = new Uint8ClampedArray(W * H * 4);
  for (const layer of layers) {
    const { left, top, imageData } = layer;
    const { width: lw, height: lh, data: src } = imageData;
    for (let y = 0; y < lh; y++) for (let x = 0; x < lw; x++) {
      const dx = left + x, dy = top + y;
      if (dx < 0 || dy < 0 || dx >= W || dy >= H) continue;
      const so = (y * lw + x) * 4;
      if (!src[so + 3]) continue;
      const d = (dy * W + dx) * 4;
      out[d] = src[so]; out[d + 1] = src[so + 1]; out[d + 2] = src[so + 2]; out[d + 3] = src[so + 3];
    }
  }
  return out;
}
/** 按契约从 runHybridPage 结果独立构造期望页：B 层=所有 hybrid-b；A/N 层=A 后 N（后者覆盖）。 */
function expectedPageGroups(res, W, H) {
  const b = pageFromEngineLayers(res.layers.filter((l) => l.algorithm === 'hybrid-b'), W, H);
  const an = pageFromEngineLayers([...res.layers.filter((l) => l.algorithm === 'hybrid-a'), ...res.layers.filter((l) => l.algorithm === 'hybrid-n')], W, H);
  return { b, an };
}
function comparePageLayer(actual, expected, W, H) {
  let extra = 0, missing = 0, color = 0, mask = 0;
  for (let i = 0; i < W * H; i++) {
    const o = i * 4;
    const ea = expected[o + 3], aa = actual[o + 3];
    if (ea) {
      mask++;
      if (!aa) missing++;
      else if (aa !== ea || actual[o] !== expected[o] || actual[o + 1] !== expected[o + 1] || actual[o + 2] !== expected[o + 2]) color++;
    } else if (aa) extra++;
  }
  return { extra, missing, color, mask };
}
function rawWhitenGroup(raw) {
  return (raw.children || []).find((c) => c.name === '涂白') || null;
}
function previewOverlayPixels(t, image, labels) {
  const res = runHybridPage({ image, labels });
  const dir = tmpDir(t, 'psd-hybrid-export-preview-');
  const plan = buildHybridCachePlan({
    image: { sha256: 'a'.repeat(64), width: image.width, height: image.height },
    labels, effPpi: 72,
  });
  const manifest = writeHybridCacheEntry({
    cacheRoot: dir, plan, imageSha256: 'a'.repeat(64), image, result: res, projectId: 'p1', fileId: 'f1',
  });
  assert.equal(manifest.layersCount, res.layers.length, '预览 manifest layersCount 应等于引擎接受层数');
  const png = PNG.sync.read(fs.readFileSync(path.join(dir, plan.key, 'overlay.png')));
  return { res, png };
}

/**
 * 对一页 hybrid PSD 做完整对账：
 *  - 引擎算法序列 = expectedAlgorithms；
 *  - PSD「涂白」组恰 2 层：B 层像素 == 引擎所有 hybrid-b 合并；A/N 层 == A 后 N 合并；
 *  - PSD composite == bg + 真实预览 overlay.png（逐像素 RGB）；
 *  - bg 原图层未被修改。
 */
function assertHybridPage(t, image, labels, built, expectedAlgorithms) {
  const W = image.width, H = image.height;
  const { res, png } = previewOverlayPixels(t, image, labels);
  assert.deepEqual(res.layers.map((l) => l.algorithm), expectedAlgorithms);
  assert.equal(built.whitenLayerCount, 2);
  assert.equal(built.whitenLayerModeUsed, 'singleGroup');
  assert.equal(built.whitenAlgorithmUsed, 'hybrid');
  assert.equal(built.overlay.enabled, true);
  assert.equal(built.overlay.mode, 'whiten');
  assert.equal(built.overlay.algorithm, 'hybrid');
  assert.equal(built.overlay.version, HYBRID_VERSION);
  assert.equal(built.overlay.whitenLayerCount, 2);
  assert.equal(built.overlay.layerMode, 'singleGroup');
  assert.deepEqual(built.overlay.layerNames, [B_LAYER, AN_LAYER]);
  assert.equal(built.overlay.layers.length, 2);
  assert.equal(built.whiten.version, HYBRID_VERSION);
  assert.equal(built.whiten.whitenLayerCount, 2);

  const psd = readBack(built.buffer);
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '涂白', '框内', '框外'].filter((n) => n === 'bg' || n === '涂白' || labels.some((l) => l.group === n)));
  const group = rawWhitenGroup(readPsdRaw(built.buffer));
  assert.ok(group, '应创建「涂白」组');
  assert.deepEqual(group.children.map((l) => l.name), [B_LAYER, AN_LAYER], '下层 B 在上层 A/N 之前');
  const raw = readPsdRaw(built.buffer);
  const whitenGroup = rawWhitenGroup(raw);
  const [bLayer, anLayer] = whitenGroup.children;
  const expected = expectedPageGroups(res, W, H);
  const bDiff = comparePageLayer(layerToPage(bLayer, W, H), expected.b, W, H);
  const anDiff = comparePageLayer(layerToPage(anLayer, W, H), expected.an, W, H);
  assert.deepEqual({ extra: bDiff.extra, missing: bDiff.missing, color: bDiff.color }, { extra: 0, missing: 0, color: 0 }, 'B 层应与引擎所有 hybrid-b 合并逐像素一致');
  assert.deepEqual({ extra: anDiff.extra, missing: anDiff.missing, color: anDiff.color }, { extra: 0, missing: 0, color: 0 }, 'A/N 层应与引擎 A→N 合并逐像素一致');

  // PSD composite == bg + preview overlay.png
  const expectedComposite = new Uint8ClampedArray(image.data);
  for (let i = 0; i < W * H; i++) {
    const o = i * 4;
    if (png.data[o + 3]) { expectedComposite[o] = png.data[o]; expectedComposite[o + 1] = png.data[o + 1]; expectedComposite[o + 2] = png.data[o + 2]; }
  }
  const comp = raw.imageData.data;
  let compDiff = 0;
  for (let i = 0; i < W * H; i++) {
    const o = i * 4;
    if (comp[o] !== expectedComposite[o] || comp[o + 1] !== expectedComposite[o + 1] || comp[o + 2] !== expectedComposite[o + 2]) compDiff++;
  }
  assert.equal(compDiff, 0, 'PSD composite 应与 bg + 预览 overlay 逐像素一致');
  // bg 原图层不被涂白改动
  let bgDiff = 0;
  const bg = raw.children[0];
  assert.equal(bg.name, 'bg');
  for (let i = 0; i < W * H; i++) {
    const o = i * 4;
    if (bg.imageData.data[o] !== image.data[o] || bg.imageData.data[o + 1] !== image.data[o + 1] || bg.imageData.data[o + 2] !== image.data[o + 2]) bgDiff++;
  }
  assert.equal(bgDiff, 0, 'bg 原图层不能被涂白改动');
  return { res, raw, bLayer, anLayer, expected, bMaskPx: bDiff.mask, anMaskPx: anDiff.mask };
}

// ---------------------------------------------------------------------------
// 1) 选项校验
// ---------------------------------------------------------------------------
test('normalizeOptions：whitenAlgorithm 接受 hybrid；非法值报错；仅 autoWhiten=true 生效；Safe 默认不变', () => {
  const off = normalizeOptions({ whitenAlgorithm: 'hybrid' });
  assert.equal(off.autoWhiten, false);
  assert.equal(off.whitenAlgorithm, 'hybrid');
  assert.ok(off._warnings.some((w) => /whitenAlgorithm=hybrid 仅在 autoWhiten=true 时生效/.test(w)));
  const on = normalizeOptions({ autoWhiten: true, whitenAlgorithm: 'HYBRID' });
  assert.equal(on.autoWhiten, true);
  assert.equal(on.whitenAlgorithm, 'hybrid');
  assert.ok(!on._warnings.some((w) => /whitenAlgorithm=hybrid 仅在 autoWhiten=true 时生效/.test(w)));
  const def = normalizeOptions({});
  assert.equal(def.whitenAlgorithm, 'bubble');
  assert.equal(normalizeOptions({ autoWhiten: true, whitenAlgorithm: 'text' }).whitenAlgorithm, 'text');
  for (const bad of ['hybridx', 'box', 'hybrid2']) {
    assert.throws(
      () => normalizeOptions({ whitenAlgorithm: bad }),
      (e) => e instanceof OptionError && /whitenAlgorithm 无效/.test(e.message) && /bubble\|text\|hybrid/.test(e.message),
      bad
    );
  }
});

// ---------------------------------------------------------------------------
// 2) 合并 helper 单测：名称/顺序/重叠覆盖/空层
// ---------------------------------------------------------------------------
test('mergeHybridLayersForExport：固定 2 层、B 在下 A/N 在上；A 后 N 覆盖；空类保留 1×1 透明层', () => {
  const px = (r, g, b, a = 255) => new Uint8ClampedArray([r, g, b, a]);
  const layers = [
    // B：两段不连续（合并后 bbox 5..9 / 3..4，中间透明）
    { algorithm: 'hybrid-b', left: 5, top: 3, imageData: { width: 2, height: 1, data: new Uint8ClampedArray([...px(255, 0, 0), ...px(0, 0, 0, 0)]) }, maskPx: 1 },
    { algorithm: 'hybrid-b', left: 8, top: 3, imageData: { width: 1, height: 1, data: px(0, 0, 255) }, maskPx: 1 },
    // A：px(10,10)=绿；px(12,10)=蓝；px(16,10) 两层重叠（后者覆盖）
    { algorithm: 'hybrid-a', left: 10, top: 10, imageData: { width: 2, height: 1, data: new Uint8ClampedArray([...px(0, 255, 0), ...px(0, 0, 0, 0)]) }, maskPx: 1 },
    { algorithm: 'hybrid-a', left: 12, top: 10, imageData: { width: 1, height: 1, data: px(0, 0, 255) }, maskPx: 1 },
    { algorithm: 'hybrid-a', left: 16, top: 10, imageData: { width: 1, height: 1, data: px(10, 20, 30) }, maskPx: 1 },
    { algorithm: 'hybrid-a', left: 16, top: 10, imageData: { width: 1, height: 1, data: px(40, 50, 60) }, maskPx: 1 },
    // N：px(10,10)=品红（覆盖 A 的绿）；px(14,10)=黄；另有一个未知算法应被忽略
    { algorithm: 'hybrid-n', left: 10, top: 10, imageData: { width: 1, height: 1, data: px(255, 0, 255) }, maskPx: 1 },
    { algorithm: 'hybrid-n', left: 14, top: 10, imageData: { width: 1, height: 1, data: px(255, 255, 0) }, maskPx: 1 },
    { algorithm: 'hybrid-x', left: 0, top: 0, imageData: { width: 1, height: 1, data: px(1, 2, 3) }, maskPx: 1 },
  ];
  const merged = mergeHybridLayersForExport({ width: 20, height: 20, layers });
  assert.equal(merged.layers.length, 2);
  assert.deepEqual(merged.layerNames, [B_LAYER, AN_LAYER]);
  assert.equal(merged.layers[0].name, B_LAYER);
  assert.equal(merged.layers[1].name, AN_LAYER);
  assert.equal(merged.layers[0].algorithm, 'hybrid-b');
  assert.equal(merged.layers[1].algorithm, 'hybrid-a/n');
  assert.deepEqual(merged.layers[1].algorithms, ['hybrid-a', 'hybrid-n']);
  assert.equal(merged.layers[1].key, 'an');
  const [b, an] = merged.layers;
  assert.equal(b.empty, false);
  assert.deepEqual([b.left, b.top, b.right, b.bottom], [5, 3, 9, 4]);
  assert.equal(b.imageData.width, 4);
  assert.equal(b.maskPx, 2);
  assert.equal(b.sourceLayers, 2);
  assert.deepEqual([...b.imageData.data.slice(0, 4)], [255, 0, 0, 255]);
  assert.deepEqual([...b.imageData.data.slice(12, 16)], [0, 0, 255, 255]);
  assert.deepEqual([...b.imageData.data.slice(4, 12)], [0, 0, 0, 0, 0, 0, 0, 0]);
  assert.equal(an.empty, false);
  assert.deepEqual([an.left, an.top, an.right, an.bottom], [10, 10, 17, 11]);
  assert.equal(an.imageData.width, 7);
  assert.equal(an.maskPx, 4);
  assert.equal(an.sourceLayers, 6);
  assert.deepEqual([...an.imageData.data.slice(0, 4)], [255, 0, 255, 255], 'N 在 A 之后 → 重叠处 N 覆盖 A');
  assert.deepEqual([...an.imageData.data.slice(4, 8)], [0, 0, 0, 0], '未命中处保持透明');
  assert.deepEqual([...an.imageData.data.slice(8, 12)], [0, 0, 255, 255], 'A 像素保留');
  assert.deepEqual([...an.imageData.data.slice(16, 20)], [255, 255, 0, 255], 'N 像素保留');
  assert.deepEqual([...an.imageData.data.slice(24, 28)], [40, 50, 60, 255], '同一类内按结果顺序后者覆盖');
  assert.deepEqual(merged.counts, { b: 2, a: 4, n: 2 });
  assert.equal(merged.accepted, 8);

  // 空输入：保留 2 个 1×1 透明空层
  const empty = mergeHybridLayersForExport({ width: 20, height: 20, layers: [] });
  assert.equal(empty.layers.length, 2);
  for (const l of empty.layers) {
    assert.equal(l.empty, true);
    assert.equal(l.maskPx, 0);
    assert.equal(l.imageData.width, 1);
    assert.equal(l.imageData.height, 1);
    assert.equal(l.imageData.data[3], 0);
    assert.deepEqual([l.left, l.top, l.right, l.bottom], [0, 0, 1, 1]);
  }
  // 只有 B：A/N 层为空
  const onlyB = mergeHybridLayersForExport({ width: 20, height: 20, layers: [layers[0]] });
  assert.equal(onlyB.layers[0].empty, false);
  assert.equal(onlyB.layers[1].empty, true);
});

// ---------------------------------------------------------------------------
// 3) 单类场景：空层保留 + 结构/像素/合成
// ---------------------------------------------------------------------------
test('PSD hybrid（仅 B）：涂白组固定 2 层、A/N 为空透明层；结构/像素/合成=预览 overlay', (t) => {
  const { image, labels } = bOnlyPage();
  const built = hybridBuild(image, labels);
  assert.equal(built.layerCount, 1 + 2 + 1); // bg + 2 涂白 + 1 文字
  const { res, raw } = assertHybridPage(t, image, labels, built, ['hybrid-b']);
  assert.equal(res.layers[0].fallback, null);
  assert.equal(built.overlay.boxes[0].algorithm, 'hybrid-b');
  assert.equal(built.overlay.boxes[0].fallback, null);
  assert.equal(built.overlay.layers[0].empty, false);
  assert.equal(built.overlay.layers[1].empty, true);
  assert.equal(built.overlay.layers[1].maskPx, 0);
  assert.equal(built.overlay.layers[1].sourceMaskPx, 0);
  const [bLayer, anLayer] = rawWhitenGroup(raw).children;
  assert.equal(anLayer.imageData.width, 1, '空 A/N 层应为 1×1 全透明');
  assert.equal(anLayer.imageData.height, 1);
  assert.equal(anLayer.imageData.data[3], 0);
  assert.ok(layerToPage(bLayer, image.width, image.height)[(300 * image.width + 450) * 4 + 3] === 255, 'B 层应覆盖气泡内部');
  // 文字层仍在 涂白 组之后（涂白在 bg 之上、文字之下）
  const psd = readBack(built.buffer);
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '涂白', '框内']);
  assert.equal(flattenLayers(psd).find((x) => x.layer.name === B_LAYER).parent.name, '涂白');
  assert.equal(textLayers(psd).length, 1);
  assert.equal(built.overlay.regions, 2);
  assert.equal(built.overlay.filledPixels, built.overlay.layers[0].maskPx);
});

test('PSD hybrid（仅 A / 仅 N）：B 层为空透明层、A/N 层有像素；空层仍占位', (t) => {
  {
    const { image, labels } = aOnlyPage();
    const built = hybridBuild(image, labels);
    const { res } = assertHybridPage(t, image, labels, built, ['hybrid-a']);
    assert.equal(res.layers[0].fallback, 'inktrace');
    assert.equal(built.overlay.layers[0].empty, true);
    assert.equal(built.overlay.layers[1].empty, false);
    assert.equal(built.overlay.boxes[0].algorithm, 'hybrid-a');
    assert.equal(built.whitenLayerCount, 2);
    // 空 B 层：1×1 透明
    const raw = readPsdRaw(built.buffer);
    const [bLayer, anLayer] = rawWhitenGroup(raw).children;
    assert.equal(bLayer.imageData.width, 1);
    assert.equal(bLayer.imageData.data[3], 0);
    assert.ok(anLayer.imageData.data[3] === 255 || anLayer.imageData.width > 1);
  }
  {
    const { image, labels } = nOnlyPage();
    const built = hybridBuild(image, labels, {}, labels, ['框内']);
    const { res } = assertHybridPage(t, image, labels, built, ['hybrid-n']);
    assert.equal(res.layers[0].fallback, 'non-bubble');
    assert.equal(built.overlay.layers[0].empty, true);
    assert.equal(built.overlay.layers[1].empty, false);
    assert.equal(built.overlay.boxes[0].algorithm, 'hybrid-n');
  }
});

test('PSD hybrid B + B-edge：两层 hybrid-b 合并在同一个下层（sourceLayers=2，含 edge fallback）', (t) => {
  const { image, labels } = bAndEdgePage();
  const built = hybridBuild(image, labels);
  const { res, expected, bMaskPx } = assertHybridPage(t, image, labels, built, ['hybrid-b', 'hybrid-b']);
  assert.equal(res.layers[1].fallback, 'edge');
  assert.deepEqual(built.overlay.boxes.map((b) => b.fallback), [null, 'edge']);
  assert.equal(built.overlay.layers[0].sourceLayers, 2);
  assert.equal(built.overlay.layers[0].sourceMaskPx, res.layers[0].maskPx + res.layers[1].maskPx);
  assert.equal(built.overlay.layers[1].empty, true);
  assert.equal(bMaskPx, res.layers[0].maskPx + res.layers[1].maskPx, 'B 层应包含普通 B 与 B-edge 的全部 mask');
  // 右缘 B-edge 中心（约 x=930,y=300）在 B 层里；A/N 层为空
  const raw = readPsdRaw(built.buffer);
  const [bLayer, anLayer] = rawWhitenGroup(raw).children;
  const bPage = layerToPage(bLayer, image.width, image.height);
  assert.ok(bPage[(300 * image.width + 930) * 4 + 3] > 0, 'B-edge 区域应被 B 层覆盖');
  assert.equal(anLayer.imageData.width, 1);
  assert.equal(anLayer.imageData.data[3], 0);
  assert.equal(expected.b.length, image.width * image.height * 4);
});

test('PSD hybrid B+A+N：B 层只含整泡、A/N 层含 A 与 N；合成与预览 overlay 一致；图层顺序 B→A/N→文字', (t) => {
  const { image, labels } = combinedPage();
  const built = hybridBuild(image, labels);
  const { res, raw, bLayer, anLayer } = assertHybridPage(t, image, labels, built, ['hybrid-a', 'hybrid-b', 'hybrid-n']);
  assert.equal(built.layerCount, 1 + 2 + 3); // bg + 2 涂白 + 3 文字
  assert.deepEqual(built.overlay.boxes.map((b) => b.algorithm), ['hybrid-a', 'hybrid-b', 'hybrid-n']);
  assert.equal(built.overlay.acceptedBoxes, 3);
  assert.equal(built.overlay.targets, 3);
  assert.equal(built.overlay.partial, true, 'A/N 有 fallback → partial');
  const W = image.width, H = image.height;
  const bPage = layerToPage(bLayer, W, H);
  const anPage = layerToPage(anLayer, W, H);
  const alphaAt = (page, x, y) => page[(y * W + x) * 4 + 3];
  // A 字形（240..280,180..200）在 A/N 层，不在 B 层；结构暗块（320..360,190..230）两层都不应覆盖
  assert.ok(alphaAt(anPage, 245, 185) > 0, 'A 字形应由仅文字层覆盖');
  assert.equal(alphaAt(bPage, 245, 185), 0, 'A 字形不应进入整泡层');
  assert.equal(alphaAt(bPage, 340, 210), 0, 'A 区的结构暗块不能进入 B 层');
  assert.equal(alphaAt(anPage, 340, 210), 0, 'A 区的结构暗块不能被 A 擦掉');
  // B 泡中心（900,210）在 B 层（整泡填充），不应出现在 A/N 层
  assert.ok(alphaAt(bPage, 900, 210) > 0, 'B 泡内部应由整泡层覆盖');
  assert.equal(alphaAt(anPage, 900, 210), 0, 'B 泡内部不应进入仅文字层');
  // 泡描边（900,110 顶部）不能被 B 层覆盖
  assert.equal(alphaAt(bPage, 900, 110), 0, 'B 描边不能被涂白');
  // N 字形（1450..1535,130..150）在 A/N 层，不在 B 层
  assert.ok(alphaAt(anPage, 1455, 135) > 0, 'N 字形应由仅文字层覆盖');
  assert.equal(alphaAt(bPage, 1455, 135), 0, 'N 字形不应进入整泡层');
  // composite 中被擦处变白、未擦处保持原样
  const comp = raw.imageData.data;
  const rgbAt = (x, y) => [comp[(y * W + x) * 4], comp[(y * W + x) * 4 + 1], comp[(y * W + x) * 4 + 2]];
  assert.deepEqual(rgbAt(245, 185), [255, 255, 255], 'A 字形在合成页应被擦成白底');
  assert.deepEqual(rgbAt(1455, 135), [255, 255, 255], 'N 字形在合成页应被擦成白底');
  assert.deepEqual(rgbAt(900, 110), [0, 0, 0], 'B 描边在合成页应保持黑');
  assert.equal(res.layers.length, 3);
  // 文字层在涂白组之后（上层）
  const psd = readBack(built.buffer);
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '涂白', '框内', '框外']);
  assert.deepEqual(psd.children[1].children.map((c) => c.name), [B_LAYER, AN_LAYER]);
  assert.equal(psd.children[2].children.length, 2);
  assert.equal(psd.children[3].children.length, 1);
});

// ---------------------------------------------------------------------------
// 4) perBox / noLayerGroup warning
// ---------------------------------------------------------------------------
test('PSD hybrid whitenLayerMode=perBox：忽略 perBox、warning、仍固定 2 层 singleGroup；noLayerGroup 仅影响文字层', (t) => {
  const { image, labels } = combinedPage();
  const perBox = hybridBuild(image, labels, { whitenLayerMode: 'perBox' });
  assert.equal(perBox.whitenLayerModeUsed, 'singleGroup');
  assert.equal(perBox.overlay.layerMode, 'singleGroup');
  assert.equal(perBox.whitenLayerCount, 2);
  assert.match(perBox.warnings.join('\n'), /hybrid.*whitenLayerMode=perBox 不适用.*singleGroup\/2 层输出/);
  assert.deepEqual(readBack(perBox.buffer).children.map((c) => c.name), ['bg', '涂白', '框内', '框外']);
  assert.deepEqual(rawWhitenGroup(readPsdRaw(perBox.buffer)).children.map((l) => l.name), [B_LAYER, AN_LAYER]);
  // 没有 perBox 的 #NN 子组
  assert.ok(!flattenLayers(readBack(perBox.buffer)).some((x) => x.layer.name === '#01'));

  const noGroup = hybridBuild(image, labels, { whitenLayerMode: 'perBox', noLayerGroup: true });
  assert.equal(noGroup.whitenLayerModeUsed, 'singleGroup');
  assert.equal(noGroup.whitenLayerCount, 2);
  const w = noGroup.warnings.join('\n');
  assert.match(w, /whitenLayerMode=perBox 不适用/);
  assert.match(w, /hybrid 固定输出「涂白」组内 2 层；noLayerGroup 仅影响文字层/);
  const psdFlat = readBack(noGroup.buffer);
  assert.deepEqual(psdFlat.children.map((c) => c.name), ['bg', '涂白', 'A枠', 'B枠', 'N題']);
  assert.deepEqual(rawWhitenGroup(readPsdRaw(noGroup.buffer)).children.map((l) => l.name), [B_LAYER, AN_LAYER]);
});

// ---------------------------------------------------------------------------
// 5) Safe-only 参数 / 缓存隔离
// ---------------------------------------------------------------------------
test('PSD hybrid 忽略 Safe-only 参数（范围/fill/experimental/solidBg/contract/seedPad/tolerance）并 warning；不读不写 Safe 缓存', (t) => {
  const { image, labels } = combinedPage();
  const base = hybridBuild(image, labels);
  const cacheDir = path.join(tmpDir(t, 'psd-hybrid-export-cache-'), 'should-not-exist');
  const ignored = hybridBuild(image, labels, {
    whitenRange: '框外', whitenFill: 'white', whitenExperimental: true, whitenSolidBg: false,
    whitenContract: 0, whitenSeedPad: 0, whitenTolerance: 5,
    whitenCacheDir: cacheDir, whitenCacheImageSha256: 'a'.repeat(64),
  });
  // 仍按全部 labels（A/B 在框内、N 在框外）处理 → 2 层，且与默认构建逐层相同
  assert.equal(ignored.whitenLayerCount, 2);
  assert.equal(ignored.overlay.layers.length, 2);
  assert.deepEqual(ignored.overlay.boxes.map((b) => b.algorithm), ['hybrid-a', 'hybrid-b', 'hybrid-n']);
  assert.deepEqual(ignored.overlay.layers.map((l) => ({ name: l.name, maskPx: l.maskPx, bbox: l.bbox })), base.overlay.layers.map((l) => ({ name: l.name, maskPx: l.maskPx, bbox: l.bbox })));
  const w = ignored.warnings.join('\n');
  for (const key of ['whitenRange=框外', 'whitenFill=white', 'whitenExperimental=true', 'whitenSolidBg=false', 'whitenContract=0', 'whitenSeedPad=0', 'whitenTolerance=5']) {
    assert.ok(w.includes(key), `warning 应说明忽略 ${key}：${w}`);
  }
  assert.match(w, /Safe-only 参数已忽略/);
  assert.match(w, /hybrid 不走 Safe 涂白缓存/);
  assert.equal(ignored.overlay.whitenCacheHit, null);
  assert.equal(ignored.overlay.whitenCacheKey, null);
  assert.equal(ignored.overlay.whitenCacheIgnored, true);
  assert.deepEqual(ignored.overlay.ignoredSafeOptions.sort(), ['whitenContract=0', 'whitenExperimental=true', 'whitenFill=white', 'whitenRange=框外', 'whitenSeedPad=0', 'whitenSolidBg=false', 'whitenTolerance=5'].sort());
  assert.equal(fs.existsSync(cacheDir), false, 'hybrid 不应创建/写入 Safe 缓存目录');
  assert.equal(ignored.overlay.fill, null);
  assert.equal(ignored.overlay.solidBg, null);
  assert.equal(ignored.overlay.experimental, null);
  // 与默认构建相同：像素与合成一致
  const rawBase = readPsdRaw(base.buffer);
  const rawIgn = readPsdRaw(ignored.buffer);
  const baseGroup = rawWhitenGroup(rawBase).children;
  const ignGroup = rawWhitenGroup(rawIgn).children;
  for (let k = 0; k < 2; k++) {
    assert.equal(ignGroup[k].name, baseGroup[k].name);
    assert.deepEqual([ignGroup[k].left, ignGroup[k].top, ignGroup[k].right, ignGroup[k].bottom], [baseGroup[k].left, baseGroup[k].top, baseGroup[k].right, baseGroup[k].bottom]);
  }
  let compDiff = 0;
  for (let i = 0; i < image.width * image.height; i++) {
    const o = i * 4;
    if (rawBase.imageData.data[o] !== rawIgn.imageData.data[o] || rawBase.imageData.data[o + 1] !== rawIgn.imageData.data[o + 1] || rawBase.imageData.data[o + 2] !== rawIgn.imageData.data[o + 2]) compDiff++;
  }
  assert.equal(compDiff, 0, 'Safe-only 参数不应改变 hybrid 输出');
});

// ---------------------------------------------------------------------------
// 6) autoWhiten=false：hybrid 忽略 + 旧 legacy overlay 仍兼容；Safe 算法不回归
// ---------------------------------------------------------------------------
test('autoWhiten=false：hybrid 被忽略并 warning；旧 dialog-overlay 仍可用；Safe bubble 仍 1 层', () => {
  const { image, labels } = combinedPage();
  const off = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: ['框内', '框外'],
    options: { whitenAlgorithm: 'hybrid', rasterText: false, textDirection: 'keep' },
  });
  assert.equal(off.whitenLayerCount, 0);
  assert.equal(off.overlay.enabled, false);
  assert.equal(off.whitenLayerModeUsed, null);
  assert.equal(off.whitenAlgorithmUsed, null);
  assert.match(off.warnings.join('\n'), /whitenAlgorithm=hybrid 仅在 autoWhiten=true 时生效/);
  assert.deepEqual(readBack(off.buffer).children.map((c) => c.name), ['bg', '框内', '框外']);
  assert.ok(!readBack(off.buffer).children.some((c) => c.name === '涂白'));

  // 旧路径：autoWhiten=false + dialogOverlayLabelGroups → legacy overlay 仍创建
  const legacy = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: ['框内', '框外'],
    options: { whitenAlgorithm: 'hybrid', dialogOverlayLabelGroups: '框内', rasterText: false, textDirection: 'keep' },
  });
  assert.equal(legacy.overlay.enabled, true);
  assert.equal(legacy.overlay.mode, 'legacy-overlay');
  assert.match(legacy.warnings.join('\n'), /whitenAlgorithm=hybrid 仅在 autoWhiten=true 时生效/);
  const psdLegacy = readBack(legacy.buffer);
  assert.equal(psdLegacy.children[1].name, 'dialog-overlay');
  assert.equal(legacy.whitenLayerCount, 0);

  // Safe bubble 仍走 Safe 引擎（单层 #01 涂白，不是 hybrid 2 层）
  const b = bOnlyPage();
  const safe = buildPagePsd({
    image: b.image, labels: b.labels, allLabels: b.labels, groupOrder: ['框内'],
    options: { autoWhiten: true, whitenAlgorithm: 'bubble', whitenLayerMode: 'singleGroup', rasterText: false, textDirection: 'keep' },
  });
  assert.equal(safe.whitenLayerCount, 1);
  assert.equal(safe.whitenAlgorithmUsed, 'bubble');
  assert.equal(safe.overlay.algorithm, 'bubble');
  assert.equal(safe.overlay.whitenLayerCount, undefined);
  assert.equal(readBack(safe.buffer).children[1].children[0].name, '#01 涂白');
});

// ---------------------------------------------------------------------------
// 7) 无接受层：彩色页 / 全部 skip → 不建「涂白」组，但 metadata + warnings 正确
// ---------------------------------------------------------------------------
test('hybrid 无接受层：彩色页 color guard / 全部 skip → 不建涂白组，overlay 仍标 hybrid 且 whitenLayerCount=0，带 warnings', () => {
  // 7a) 彩色页：把 combined 页的纯白底染黄 → page chroma > 0.08
  const col = combinedPage();
  for (let i = 0; i < col.image.width * col.image.height; i++) {
    const o = i * 4;
    if (col.image.data[o] === 255 && col.image.data[o + 1] === 255 && col.image.data[o + 2] === 255) {
      col.image.data[o] = 250; col.image.data[o + 1] = 220; col.image.data[o + 2] = 90;
    }
  }
  const colored = hybridBuild(col.image, col.labels);
  assert.equal(colored.whitenLayerCount, 0);
  assert.equal(colored.layerCount, 1 + 3);
  assert.equal(colored.overlay.enabled, true);
  assert.equal(colored.overlay.algorithm, 'hybrid');
  assert.equal(colored.overlay.whitenLayerCount, 0);
  assert.equal(colored.overlay.layers.length, 0);
  assert.equal(colored.overlay.pageColorBlocked, true);
  assert.equal(colored.overlay.acceptedBoxes, 0);
  assert.equal(colored.overlay.boxes.length, 0);
  assert.ok(colored.overlay.skipped.length >= 3);
  const wCol = colored.warnings.join('\n');
  assert.match(wCol, /colour page guard/);
  assert.match(wCol, /未创建「涂白」层\/组/);
  assert.deepEqual(readBack(colored.buffer).children.map((c) => c.name), ['bg', '框内', '框外']);
  assert.equal(rawWhitenGroup(readPsdRaw(colored.buffer)), null);
  // composite 应等于原图（无涂白）
  const rawCol = readPsdRaw(colored.buffer);
  let diff = 0;
  for (let i = 0; i < col.image.width * col.image.height; i++) {
    const o = i * 4;
    if (rawCol.imageData.data[o] !== col.image.data[o] || rawCol.imageData.data[o + 1] !== col.image.data[o + 1] || rawCol.imageData.data[o + 2] !== col.image.data[o + 2]) diff++;
  }
  assert.equal(diff, 0, '彩色页不应改动画布');

  // 7b) 深底白字（type=2）→ B/A/N 全部 skip（无页色守卫）
  const W = 600, H = 300, darkImage = blank(W, H, [10, 10, 10]);
  fill(darkImage.data, W, 250, 120, 280, 156, [255, 255, 255]);
  const darkLabels = [mkLabel({ i: 1, poly: [0.36, 0.34, 0.64, 0.34, 0.64, 0.58, 0.36, 0.58], group: '框外', positionType: 2 })];
  const engDark = runHybridPage({ image: darkImage, labels: darkLabels });
  assert.equal(engDark.layers.length, 0);
  const dark = hybridBuild(darkImage, darkLabels, {}, darkLabels, ['框内']);
  assert.equal(dark.whitenLayerCount, 0);
  assert.equal(dark.overlay.algorithm, 'hybrid');
  assert.equal(dark.overlay.whitenLayerCount, 0);
  assert.equal(dark.overlay.pageColorBlocked, false);
  assert.equal(dark.overlay.layers.length, 0);
  assert.equal(dark.overlay.skipped.length, 1);
  assert.ok(dark.overlay.skipped[0].reason.length > 0);
  assert.match(dark.warnings.join('\n'), /未创建「涂白」层\/组/);
  assert.deepEqual(readBack(dark.buffer).children.map((c) => c.name), ['bg', '框外']);
  assert.equal(rawWhitenGroup(readPsdRaw(dark.buffer)), null);
});

// ---------------------------------------------------------------------------
// 8) CLI 端到端
// ---------------------------------------------------------------------------
function runCli(args, opts = {}) {
  const r = spawnSync(process.execPath, [CLI, ...args], {
    encoding: 'utf8', timeout: 180000, cwd: opts.cwd || process.cwd(), env: { ...process.env },
  });
  return { code: r.status, stdout: r.stdout || '', stderr: r.stderr || '' };
}
function hybridZipFixture(t) {
  const { image, labels } = combinedPage();
  const root = tmpDir(t, 'psd-hybrid-export-cli-');
  const png = new PNG({ width: image.width, height: image.height });
  png.data = Buffer.from(image.data.buffer, image.data.byteOffset, image.data.length);
  const spec = {
    files: [{
      name: '0001.png',
      labels: labels.map((l, k) => ({ x: l.x, y: l.y, g: k === 2 ? 2 : 1, content: l.contents })),
    }],
  };
  const fontRecords = labels.map((l) => ({
    i: l.i, poly: l.font.poly, position_type: l.font.position_type, slid: l.font.slid, rank: l.font.rank,
  }));
  const lp = buildLabelPlus(spec, { fonts: { files: { '0001.png': fontRecords } } });
  const pkg = path.join(root, 'pkg');
  writeTree(pkg, {
    'images/0001.png': PNG.sync.write(png),
    'translations/zh-CN.txt': lp.standard,
    'translations/zh-CN.fonts.txt': lp.fonts,
    'project.json': JSON.stringify({ name: 'hybrid CLI test', output_languages: [{ code: 'zh-CN', name: '简体中文' }] }),
  });
  const zip = zipDir(pkg, path.join(root, 'pkg.zip'));
  return { root, zip };
}

test('CLI：--help 含 hybrid；--whiten-algo hybrid 端到端生成 2 层；perBox/Safe-only/no-auto 警告；非法算法失败', (t) => {
  const help = runCli(['--help']);
  assert.equal(help.code, 0);
  assert.match(help.stdout, /--whiten-algo bubble\|text\|hybrid/);
  assert.match(help.stdout, /hybrid=混合引擎/);
  assert.match(help.stdout, /固定 2 层/);
  assert.match(help.stdout, /hybrid 不适用/);

  const { root, zip } = hybridZipFixture(t);
  // 8a) 正常 hybrid：JSON metadata 可识别 + PSD 2 层
  const out = path.join(root, 'out');
  const r = runCli([zip, '--out', out, '--auto-whiten', '--whiten-algo', 'hybrid', '--json']);
  assert.equal(r.code, 0, r.stderr + r.stdout);
  const j = JSON.parse(r.stdout);
  assert.equal(j.ok, true);
  const o = j.outputs[0];
  assert.equal(o.overlay.algorithm, 'hybrid');
  assert.equal(o.overlay.previewAlgorithm, 'hybrid');
  assert.equal(o.overlay.whitenLayerCount, 2);
  assert.equal(o.overlay.layers.length, 2);
  assert.deepEqual(o.overlay.layerNames, [B_LAYER, AN_LAYER]);
  assert.equal(o.overlay.version, HYBRID_VERSION);
  assert.deepEqual(o.overlay.boxes.map((b) => b.algorithm), ['hybrid-a', 'hybrid-b', 'hybrid-n']);
  assert.equal(o.overlay.whitenCacheHit, null);
  assert.equal(o.overlay.whitenCacheKey, null);
  const psd = readBack(fs.readFileSync(path.join(out, '0001.psd')));
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '涂白', '框内', '框外']);
  assert.deepEqual(psd.children[1].children.map((c) => c.name), [B_LAYER, AN_LAYER]);
  assert.equal(flattenLayers(psd).filter((x) => x.layer.name === B_LAYER).length, 1);
  assert.equal(flattenLayers(psd).filter((x) => x.layer.name === AN_LAYER).length, 1);

  // 8b) perBox → warning + 仍 2 层 singleGroup
  const outPer = path.join(root, 'out-perbox');
  const rPer = runCli([zip, '--out', outPer, '--auto-whiten', '--whiten-algo', 'hybrid', '--whiten-mode', 'perBox', '--json']);
  assert.equal(rPer.code, 0, rPer.stderr + rPer.stdout);
  const jPer = JSON.parse(rPer.stdout);
  assert.match(jPer.warnings.join('\n'), /hybrid.*whitenLayerMode=perBox 不适用/);
  assert.equal(jPer.outputs[0].overlay.whitenLayerCount, 2);
  assert.equal(jPer.outputs[0].overlay.layerMode, 'singleGroup');
  const psdPer = readBack(fs.readFileSync(path.join(outPer, '0001.psd')));
  assert.deepEqual(psdPer.children.map((c) => c.name), ['bg', '涂白', '框内', '框外']);
  assert.deepEqual(psdPer.children[1].children.map((c) => c.name), [B_LAYER, AN_LAYER]);

  // 8c) Safe-only 参数 + cache-dir：被忽略且不落缓存；仍 2 层
  const cacheDir = path.join(root, 'cache-should-not-exist');
  const outIgn = path.join(root, 'out-ignored');
  const rIgn = runCli([
    zip, '--out', outIgn, '--auto-whiten', '--whiten-algo', 'hybrid',
    '--whiten-range', '框外', '--whiten-fill', 'white', '--whiten-experimental', '--no-whiten-solid-bg',
    '--whiten-contract', '0', '--whiten-seed-pad', '0', '--whiten-cache-dir', cacheDir, '--json',
  ]);
  assert.equal(rIgn.code, 0, rIgn.stderr + rIgn.stdout);
  const jIgn = JSON.parse(rIgn.stdout);
  const wIgn = jIgn.warnings.join('\n');
  assert.match(wIgn, /Safe-only 参数已忽略/);
  assert.match(wIgn, /whitenRange=框外/);
  assert.match(wIgn, /hybrid 不走 Safe 涂白缓存/);
  assert.equal(jIgn.outputs[0].overlay.whitenLayerCount, 2);
  assert.deepEqual(jIgn.outputs[0].overlay.boxes.map((b) => b.algorithm), ['hybrid-a', 'hybrid-b', 'hybrid-n']);
  assert.equal(fs.existsSync(cacheDir), false, 'CLI hybrid 不应创建缓存目录');
  const psdIgn = readBack(fs.readFileSync(path.join(outIgn, '0001.psd')));
  assert.deepEqual(psdIgn.children[1].children.map((c) => c.name), [B_LAYER, AN_LAYER]);

  // 8d) 不带 --auto-whiten：hybrid 被忽略（warning），不建涂白组
  const outOff = path.join(root, 'out-off');
  const rOff = runCli([zip, '--out', outOff, '--whiten-algo', 'hybrid', '--json']);
  assert.equal(rOff.code, 0, rOff.stderr + rOff.stdout);
  const jOff = JSON.parse(rOff.stdout);
  assert.match(jOff.warnings.join('\n'), /whitenAlgorithm=hybrid 仅在 autoWhiten=true 时生效/);
  const psdOff = readBack(fs.readFileSync(path.join(outOff, '0001.psd')));
  assert.deepEqual(psdOff.children.map((c) => c.name), ['bg', '框内', '框外']);

  // 8e) 非法算法：CLI 失败并提示合法值
  const rBad = runCli([zip, '--out', path.join(root, 'out-bad'), '--auto-whiten', '--whiten-algo', 'bogus']);
  assert.equal(rBad.code, 1);
  assert.match(rBad.stderr, /whitenAlgorithm 无效/);
  assert.match(rBad.stderr, /bubble\|text\|hybrid/);
});
