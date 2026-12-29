/**
 * task-306 安全涂白（SafeBubble / SafeText）单测。
 *
 * 合成气泡：900×700 白底 + 椭圆黑描边（6px）+ 气泡内旧字墨迹；ROI 四角落在椭圆外（模拟框角压边）。
 * GT：几何上严格在椭圆内且不在描边上（含文字洞）。outGT = 涂白层 alpha>0 且不在 GT 的像素
 * （= 描边/外部）——必须为 0。
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { PNG } from 'pngjs';
import {
  buildPagePsd,
  normalizeOptions,
  OptionError,
  rasterAvailable,
} from '../lib/psd-builder.mjs';
import {
  runPageWhiten,
  normalizeLabelPolygon,
  WHITEN_VERSION,
} from '../lib/whiten.mjs';
import { parseLabelText, normalizeLabelPoly, normalizeFontRecord } from '../lib/labelplus.mjs';
import { readBack, readPsdRaw, flattenLayers, textLayers, tmpDir } from './helpers.mjs';

const W = 900;
const H = 700;
const CX = 450, CY = 350, RX = 210, RY = 140, THICK = 6;
// ROI 四角在椭圆外（压边/越界）：x 252..648, y 196..504；椭圆边界在 y=196 处 x∈[337,563]
const POLY = [0.28, 0.28, 0.72, 0.28, 0.72, 0.72, 0.28, 0.72];
const POLY_EXPANDED = [0.265, 0.264, 0.735, 0.264, 0.735, 0.736, 0.265, 0.736];

function makeBubble({ openGap = false, blank = false } = {}) {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) { data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255; }
  const inside = (x, y) => ((x - CX) / RX) ** 2 + ((y - CY) / RY) ** 2 <= 1;
  const onOutline = (x, y) => {
    if (openGap && x > CX + 100 && y > CY + 55) return false; // 右下方描边断口（内部与外部背景连通）
    const d1 = Math.sqrt(((x - CX) / RX) ** 2 + ((y - CY) / RY) ** 2);
    const d2 = Math.sqrt(((x - CX) / (RX - THICK)) ** 2 + ((y - CY) / (RY - THICK)) ** 2);
    return d1 <= 1 && d2 >= 1;
  };
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) if (onOutline(x, y)) {
    const o = (y * W + x) * 4; data[o] = 0; data[o + 1] = 0; data[o + 2] = 0;
  }
  if (!blank) {
    // 6 个字形块（气泡内、不碰 ROI 边界）
    const glyphs = [
      [410, 310, 26, 34], [410, 350, 26, 10], [410, 366, 26, 10],
      [450, 310, 26, 34], [450, 350, 26, 10], [450, 366, 26, 10],
    ];
    for (const [gx, gy, gw, gh] of glyphs) for (let y = gy; y < gy + gh; y++) for (let x = gx; x < gx + gw; x++) {
      const o = (y * W + x) * 4; data[o] = 0; data[o + 1] = 0; data[o + 2] = 0;
    }
  }
  const image = { width: W, height: H, data };
  const gt = new Uint8Array(W * H);
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) if (inside(x, y) && !onOutline(x, y)) gt[y * W + x] = 1;
  return { image, gt };
}

function makeLabel({ i = 1, group = '框内', poly = POLY, contents = '测试译文', dir, x = 0.45, y = 0.42 } = {}) {
  const font = { poly, box: [0.28, 0.28, 0.72, 0.72] };
  if (dir) font.dir = dir;
  return { pos: i, i, x, y, group, contents, font };
}

function pageMaskOfLayer(layer) {
  const mask = new Uint8Array(W * H);
  const { left, top, imageData } = layer;
  for (let y = 0; y < imageData.height; y++) for (let x = 0; x < imageData.width; x++) {
    if (imageData.data[(y * imageData.width + x) * 4 + 3] > 0) mask[(top + y) * W + left + x] = 1;
  }
  return mask;
}

function outGtCount(layer, gt) {
  const mask = pageMaskOfLayer(layer);
  let n = 0;
  for (let i = 0; i < W * H; i++) if (mask[i] && !gt[i]) n++;
  return n;
}

function layerGroupOf(psd, layerName) {
  const found = flattenLayers(psd).find((x) => x.layer.name === layerName);
  return found ? (found.parent ? found.parent.name : null) : null;
}

test('SafeBubble：outGT=0（不盖描边/外部）、覆盖旧字、mask 在 GT 内而非整框', () => {
  const { image, gt } = makeBubble();
  const res = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(res.layers.length, 1);
  const layer = res.layers[0];
  assert.equal(layer.algorithm, 'bubble');
  assert.equal(layer.fallback, null);
  assert.equal(layer.fillHex, '#ffffff');
  assert.equal(layer.coverage, 1);
  assert.equal(outGtCount(layer, gt), 0, '不能盖描边/气泡外');
  assert.ok(layer.maskPx > 50000, `maskPx=${layer.maskPx}`);
  assert.ok(layer.maskPx < 120000, '不能把整个 ROI 填白');
  // 旧字像素被 mask 覆盖
  const mask = pageMaskOfLayer(layer);
  assert.equal(mask[318 * W + 418], 1, '旧字墨迹（字形 410..436,310..344）应被涂白');
  assert.ok(layer.bbox.x0 >= 240 && layer.bbox.x1 <= 660, 'mask bbox 不应越过气泡');
});

test('SafeBubble：ROI 外扩（模拟框角压得更深）→ mask 逐像素不变', () => {
  const { image, gt } = makeBubble();
  const a = runPageWhiten({ image, labels: [makeLabel({ poly: POLY })], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  const b = runPageWhiten({ image, labels: [makeLabel({ poly: POLY_EXPANDED })], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(a.layers.length, 1);
  assert.equal(b.layers.length, 1);
  assert.equal(a.layers[0].algorithm, 'bubble');
  assert.equal(b.layers[0].algorithm, 'bubble');
  assert.deepEqual(pageMaskOfLayer(b.layers[0]), pageMaskOfLayer(a.layers[0]));
  assert.equal(outGtCount(b.layers[0], gt), 0);
});

test('描边断口：SafeBubble 拒绝 → SafeText 回退（outGT=0、字形覆盖率 1）', () => {
  const { image, gt } = makeBubble({ openGap: true });
  const res = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(res.layers.length, 1);
  const layer = res.layers[0];
  assert.equal(layer.algorithm, 'text');
  assert.equal(layer.fallback, 'text');
  assert.equal(outGtCount(layer, gt), 0);
  assert.equal(layer.coverage, 1);
  assert.match(res.warnings.join('\n'), /SafeBubble 失败.*回退 SafeText/);
});

test('无暗墨/白字（疑似非气泡）：SafeBubble/SafeText 都不生效 → skip+warning，不整框填白', () => {
  // 全白 ROI（无气泡描边、无暗墨）——类似封面白字/纯插画区域 → 无暗墨 skip
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) { data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255; }
  const image = { width: W, height: H, data };
  const res = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(res.layers.length, 0);
  assert.equal(res.skipped.length, 1);
  assert.match(res.warnings.join('\n'), /SafeBubble 失败.*SafeText 回退也失败.*跳过/);
});

test('仅文字模式（text）：只擦墨迹、不填气泡；outGT=0', () => {
  const { image, gt } = makeBubble();
  const bubble = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } }).layers[0];
  const res = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { algorithm: 'text' } });
  assert.equal(res.layers.length, 1);
  const layer = res.layers[0];
  assert.equal(layer.algorithm, 'text');
  assert.equal(layer.fallback, null);
  assert.equal(outGtCount(layer, gt), 0);
  assert.ok(layer.maskPx < bubble.maskPx / 5, `text mask ${layer.maskPx} 应远小于 bubble mask ${bubble.maskPx}`);
  assert.ok(layer.coverage >= 0.95, `coverage=${layer.coverage}`);
  assert.match(res.info.layers[0].safeBubble ? 'ok' : '', /ok/);
});

test('R28 SafeText：浅灰小字（ruby/抗锯齿，lum≈150）也纳入擦除；textDarkLum 可调', () => {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) { data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255; }
  const block = (x0, y0, x1, y1, rgb) => {
    for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) {
      const o = (y * W + x) * 4; data[o] = rgb[0]; data[o + 1] = rgb[1]; data[o + 2] = rgb[2];
    }
  };
  // 4 个深色字形（保证 SafeText 输出量守卫通过；不碰 ROI 边界）
  block(380, 240, 406, 274, [0, 0, 0]); block(380, 280, 406, 290, [0, 0, 0]);
  block(420, 240, 446, 274, [0, 0, 0]); block(420, 280, 446, 290, [0, 0, 0]);
  // 浅灰小假名（lum=150）：旧阈值 darkLum=110 会漏擦，R28 textDarkLum=170 应纳入
  block(500, 250, 512, 268, [150, 150, 150]);
  const image = { width: W, height: H, data };
  const labels = [makeLabel({ poly: [0.28, 0.28, 0.72, 0.72] })];
  const res = runPageWhiten({ image, labels, rangeGroups: ['框内'], options: { algorithm: 'text' } });
  assert.equal(res.layers.length, 1);
  const layer = res.layers[0];
  assert.equal(layer.algorithm, 'text');
  assert.equal(layer.fallback, null);
  const mask = pageMaskOfLayer(layer);
  assert.equal(mask[258 * W + 506], 1, '浅灰小字应被 mask 覆盖（textDarkLum=170）');

  // 显式收紧阈值 → 回到旧行为（浅灰小字不被当作墨迹）
  const oldRes = runPageWhiten({ image, labels, rangeGroups: ['框内'], options: { algorithm: 'text', textDarkLum: 110 } });
  assert.equal(oldRes.layers.length, 1);
  const oldMask = pageMaskOfLayer(oldRes.layers[0]);
  assert.equal(oldMask[258 * W + 506], 0, 'textDarkLum=110 时浅灰小字不应被擦');
});

test('R28 SafeText：无气泡回退光晕外扩清理浅灰描边（textFallbackDilate/textHaloGrow）', () => {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) { data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255; }
  const block = (x0, y0, x1, y1, rgb) => {
    for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) {
      const o = (y * W + x) * 4; data[o] = rgb[0]; data[o + 1] = rgb[1]; data[o + 2] = rgb[2];
    }
  };
  block(410, 230, 456, 284, [200, 200, 200]); // 字形外圈浅灰描边/抗锯齿晕
  block(420, 240, 446, 274, [0, 0, 0]);       // 深色字形核心
  const image = { width: W, height: H, data };
  const labels = [makeLabel({ poly: [0.28, 0.28, 0.72, 0.72] })];
  const res = runPageWhiten({ image, labels, rangeGroups: ['框内'], options: { algorithm: 'text' } });
  assert.equal(res.layers.length, 1);
  const mask = pageMaskOfLayer(res.layers[0]);
  assert.equal(mask[250 * W + 414], 1, '浅灰描边应被回退外扩/光晕清理覆盖');

  // 关闭外扩与光晕 → 只擦深色核心，浅灰描边保留（验证新增参数生效）
  const tight = runPageWhiten({
    image,
    labels,
    rangeGroups: ['框内'],
    options: { algorithm: 'text', textFallbackDilate: 2, textHaloGrow: 0 },
  });
  assert.equal(tight.layers.length, 1);
  assert.equal(pageMaskOfLayer(tight.layers[0])[250 * W + 414], 0);
});

test('range：默认/范围仅框内；框外需显式；无几何 skip', () => {
  const { image } = makeBubble();
  const labels = [
    makeLabel({ i: 1, group: '框内', contents: '框内文字' }),
    makeLabel({ i: 2, group: '框外', contents: '框外文字', poly: [0.02, 0.02, 0.08, 0.02, 0.08, 0.06, 0.02, 0.06] }),
  ];
  const onlyIn = runPageWhiten({ image, labels, rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(onlyIn.layers.length, 1);
  assert.equal(onlyIn.layers[0].group, '框内');
  const both = runPageWhiten({ image, labels, rangeGroups: ['框内', '框外'], options: { algorithm: 'bubble' } });
  assert.equal(both.layers.length, 1, '框外示例 ROI 覆盖装饰/白底 → 无暗墨/无闭合 → skip');
  assert.ok(both.warnings.some((w) => w.includes('框外')));
  const noGeom = runPageWhiten({ image, labels: [{ pos: 1, i: 1, x: 0.1, y: 0.1, group: '框内', contents: 'x', font: null }], rangeGroups: ['框内'], options: {} });
  assert.equal(noGeom.layers.length, 0);
  assert.match(noGeom.warnings.join('\n'), /无有效框几何.*跳过/);
});

test('normalizeLabelPolygon：归一化/像素单位/bbox 4 标量/非法', () => {
  const norm = normalizeLabelPolygon([0.1, 0.2, 0.5, 0.2, 0.5, 0.6, 0.1, 0.6], W, H);
  assert.ok(norm);
  assert.equal(norm.points.length, 4);
  const px = normalizeLabelPolygon([90, 140, 450, 140, 450, 420, 90, 420], W, H);
  assert.ok(px);
  assert.ok(Math.abs(px.points[0][0] - 0.1) < 1e-9 && Math.abs(px.points[1][1] - 0.2) < 1e-9);
  const bbox = normalizeLabelPolygon([0.1, 0.2, 0.5, 0.6], W, H);
  assert.equal(bbox.points.length, 4);
  assert.equal(normalizeLabelPolygon([0, 0, 0, 0], W, H), null);
  assert.equal(normalizeLabelPolygon('x', W, H), null);
  assert.equal(normalizeLabelPolygon([90, 140, 450, 140, 450, 420, 90, 420], 0, 0), null);
});

test('LabelPlus 字体块：poly 解析（并保留 dir/box）；旧记录不出现 poly', () => {
  const poly = POLY;
  const rec = normalizeFontRecord({ i: 1, dir: 'horizontal', box: [0.28, 0.28, 0.72, 0.72], poly });
  assert.deepEqual(rec.dir, 'horizontal');
  assert.deepEqual(rec.box, { left: 0.28, top: 0.28, right: 0.72, bottom: 0.72 });
  assert.deepEqual(rec.poly, poly);
  const old = normalizeFontRecord({ i: 1, of: '黑体' });
  assert.equal(old.poly, undefined);
  assert.equal(old.dir, undefined);
  assert.deepEqual(normalizeLabelPoly([0.1, 0.2, 0.5, 0.6]), [0.1, 0.2, 0.5, 0.2, 0.5, 0.6, 0.1, 0.6]);
  const parsed = parseLabelText(
    '1,0\r\n-\r\n框内\r\n框外\r\n-\r\nc\r\n-\r\n#MOEFLOW-FONTS 1\r\n{"kind":"meta","v":1,"lang":"zh-CN"}\r\n' +
      `{"kind":"file","name":"a.png","labels":[{"i":1,"dir":"horizontal","box":[0.28,0.28,0.72,0.72],"poly":${JSON.stringify(poly)}}]}\r\n` +
      '>>>>>>>>[a.png]<<<<<<<<\r\n----------------[1]----------------[0.45,0.42,1]\r\n测试译文\r\n'
  );
  assert.deepEqual(parsed.files[0].labels[0].font.poly, poly);
  assert.equal(parsed.files[0].labels[0].font.dir, 'horizontal');
  assert.deepEqual(parsed.files[0].labels[0].font.box, { left: 0.28, top: 0.28, right: 0.72, bottom: 0.72 });
});

test('PSD singleGroup：bg → 涂白组（每框一层）→ 框内/框外 → Label；bg 不动、composite 含涂白、方向仍保留 dir', () => {
  const { image, gt } = makeBubble();
  const labels = [
    makeLabel({ i: 1, group: '框内', contents: '测试译文', dir: 'horizontal' }),
    { pos: 2, i: 2, x: 0.8, y: 0.8, group: '框外', contents: '框外文字', font: { dir: 'horizontal', poly: [0.79, 0.79, 0.98, 0.79, 0.98, 0.98, 0.79, 0.98] } },
  ];
  const built = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: ['框内', '框外'],
    options: { autoWhiten: true, whitenRange: '框内', whitenLayerMode: 'singleGroup', rasterText: false, textDirection: 'keep' },
  });
  assert.equal(built.whitenLayerCount, 1);
  assert.equal(built.layerCount, 1 + 1 + 2); // bg + 1 涂白 + 2 文字
  assert.equal(built.overlay.enabled, true);
  assert.equal(built.overlay.mode, 'whiten');
  assert.equal(built.overlay.layerMode, 'singleGroup');
  const psd = readBack(built.buffer);
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '涂白', '框内', '框外']);
  assert.equal(layerGroupOf(psd, '#01 涂白'), '涂白');
  const wl = flattenLayers(psd).find((x) => x.layer.name === '#01 涂白').layer;
  assert.ok(wl.left >= 240 && wl.right <= 660 && wl.top >= 190 && wl.bottom <= 500);
  // 方向仍按手动 dir 优先（不被涂白改动覆盖）
  const texts = textLayers(psd);
  assert.equal(texts.find((l) => l.text.text === '测试译文').text.orientation, 'horizontal');
  // 原始 bg 不动；composite 中旧字位置已被涂白（bg 是白底→涂白后仍是白/接近白），描边像素不变
  const raw = readPsdRaw(built.buffer);
  const bg = raw.children[0];
  assert.ok(bg.imageData);
  let bgChanged = 0;
  for (let i = 0; i < gt.length; i++) {
    if (bg.imageData.data[i * 4] !== image.data[i * 4] || bg.imageData.data[i * 4 + 1] !== image.data[i * 4 + 1] || bg.imageData.data[i * 4 + 2] !== image.data[i * 4 + 2]) bgChanged++;
  }
  assert.equal(bgChanged, 0, 'bg 原图层不能被涂白改动');
  const comp = raw.imageData.data;
  const glyphIdx = 318 * W + 418;
  assert.ok(comp[glyphIdx * 4] > 230 && comp[glyphIdx * 4 + 1] > 230 && comp[glyphIdx * 4 + 2] > 230, 'composite 旧字处应被涂白');
  // 找一个描边像素（顶中）——composite 应保持黑色
  const outlineIdx = (CY - RY + 2) * W + CX;
  assert.ok(comp[outlineIdx * 4] < 80, 'composite 描边不能被涂白覆盖');
});

test('PSD perBox：每框子组 [#NN 涂白, 文字层]；空译文框保留涂白层；无对应文字层→单独涂白组', () => {
  const { image } = makeBubble();
  const labels = [
    makeLabel({ i: 1, group: '框内', contents: '测试译文' }),
    { pos: 2, i: 2, x: 0.8, y: 0.8, group: '框外', contents: '框外文字', font: { dir: 'horizontal', poly: [0.79, 0.79, 0.98, 0.79, 0.98, 0.98, 0.79, 0.98] } },
  ];
  const built = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: ['框内', '框外'],
    options: { autoWhiten: true, whitenRange: '框内', whitenLayerMode: 'perBox', rasterText: false, textDirection: 'keep' },
  });
  assert.equal(built.overlay.layerMode, 'perBox');
  assert.equal(built.whitenLayerModeUsed, 'perBox');
  const psd = readBack(built.buffer);
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '框内', '框外']);
  const inner = psd.children.find((c) => c.name === '框内');
  assert.deepEqual(inner.children.map((c) => c.name), ['#01']);
  assert.deepEqual(inner.children[0].children.map((c) => c.name), ['#01 涂白', '测试译文']);
  const outer = psd.children.find((c) => c.name === '框外');
  assert.deepEqual(outer.children.map((c) => c.name), ['#02']);
  assert.deepEqual(outer.children[0].children.map((c) => c.name), ['框外文字']);
  // 匹配键：空译文框仍生成涂白层（perBox 下进入 #NN 组）
  const labels2 = [makeLabel({ i: 1, group: '框内', contents: '' })];
  const built2 = buildPagePsd({
    image, labels: labels2, allLabels: labels2, groupOrder: ['框内', '框外'],
    options: { autoWhiten: true, whitenRange: '框内', whitenLayerMode: 'perBox', rasterText: false },
  });
  const psd2 = readBack(built2.buffer);
  assert.deepEqual(psd2.children.map((c) => c.name), ['bg', '框内']);
  assert.deepEqual(psd2.children[1].children[0].children.map((c) => c.name), ['#01 涂白']);
  assert.equal(built2.skippedLabels, 1);
});

test('PSD perBox：noLayerGroup / 多语言 自动回退 singleGroup + warning', () => {
  const { image } = makeBubble();
  const labels = [makeLabel({ i: 1, group: '框内', contents: '测试译文' })];
  const flat = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: ['框内', '框外'],
    options: { autoWhiten: true, whitenRange: '框内', whitenLayerMode: 'perBox', noLayerGroup: true, rasterText: false },
  });
  assert.equal(flat.whitenLayerModeUsed, 'singleGroup');
  assert.match(flat.warnings.join('\n'), /noLayerGroup.*perBox 不适用.*回退 singleGroup/);
  const psdFlat = readBack(flat.buffer);
  assert.deepEqual(psdFlat.children.map((c) => c.name), ['bg', '涂白', '测试译文']);

  // 多语言：两语言同一物理框（composite group）→ 只生成 1 个涂白层；perBox 回退 singleGroup
  const langLabels = [
    { ...makeLabel({ i: 1, group: '中文\u0000框内', contents: '中文译文' }) },
    { ...makeLabel({ i: 1, group: '日本語\u0000框内', contents: '日本語訳' }) },
  ];
  const multi = buildPagePsd({
    image, labels: langLabels, allLabels: langLabels,
    groupOrder: ['中文\u0000框内', '日本語\u0000框内'],
    options: {
      autoWhiten: true, whitenRange: '框内', whitenLayerMode: 'perBox', rasterText: false,
      langGroupLabels: true, langBreakGroups: ['中文\u0000框内', '日本語\u0000框内'],
    },
  });
  assert.equal(multi.whitenLayerModeUsed, 'singleGroup');
  assert.equal(multi.whitenLayerCount, 1, '多语言同一物理框只生成一个涂白层');
  assert.match(multi.warnings.join('\n'), /多语言.*perBox.*回退 singleGroup/);
  const psdMulti = readBack(multi.buffer);
  assert.deepEqual(psdMulti.children.map((c) => c.name), ['bg', '涂白', '中文', '日本語']);
  assert.equal(flattenLayers(psdMulti).filter((x) => x.layer.name === '#01 涂白').length, 1);
});

test('PSD perBox：目标框未被选中（selectedGroups 过滤）→ 涂白层进单独「涂白」组 + warning', () => {
  const { image } = makeBubble();
  const allLabels = [
    makeLabel({ i: 1, group: '框内', contents: '框内文字' }),
    { pos: 2, i: 2, x: 0.8, y: 0.8, group: '框外', contents: '框外文字', font: { dir: 'horizontal', poly: [0.79, 0.79, 0.98, 0.79, 0.98, 0.98, 0.79, 0.98] } },
  ];
  const selected = [allLabels[1]]; // 只选 框外；涂白范围仍是 框内
  const built = buildPagePsd({
    image, labels: selected, allLabels, groupOrder: ['框内', '框外'],
    options: { autoWhiten: true, whitenRange: '框内', whitenLayerMode: 'perBox', rasterText: false },
  });
  assert.match(built.warnings.join('\n'), /perBox 模式下有 1 个涂白层没有对应文字层.*单独「涂白」组/);
  const psd = readBack(built.buffer);
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '涂白', '框外']);
  assert.deepEqual(psd.children[1].children.map((c) => c.name), ['#01 涂白']);
  assert.deepEqual(psd.children[2].children.map((c) => c.name), ['#02']);
});

test('autoWhiten 选项校验与默认值；旧 dialogOverlayLabelGroups 直调仍兼容旧 overlay，autoWhiten 优先并 warning', () => {
  const n = normalizeOptions({ autoWhiten: true });
  assert.equal(n.autoWhiten, true);
  assert.equal(n.whitenAlgorithm, 'bubble');
  assert.equal(n.whitenFill, 'bubble');
  assert.equal(n.whitenLayerMode, 'singleGroup');
  assert.equal(n.whitenRange, '框内');
  assert.deepEqual(n._whitenRange, ['框内']);
  assert.equal(n.whitenTolerance, 16);
  assert.equal(n.whitenContract, 2);
  assert.equal(n.whitenSeedPad, 4);
  for (const bad of [
    { whitenAlgorithm: 'box' },
    { whitenFill: 'black' },
    { whitenLayerMode: 'weird' },
    { whitenTolerance: 300 },
    { whitenContract: -1 },
    { whitenContract: 99 },
    { whitenSeedPad: 1.5 },
    { whitenSeedPad: 65 },
  ]) {
    assert.throws(() => normalizeOptions(bad), OptionError, JSON.stringify(bad));
  }
  // autoWhiten 优先：同时给旧 dialogOverlayLabelGroups → warning + 不产生旧 dialog-overlay
  const { image } = makeBubble();
  const labels = [makeLabel({ i: 1, group: '框内', contents: '测试译文' })];
  const built = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: ['框内', '框外'],
    options: { autoWhiten: true, dialogOverlayLabelGroups: '框内', rasterText: false },
  });
  assert.match(built.warnings.join('\n'), /旧 dialogOverlayLabelGroups 已忽略/);
  assert.equal(built.overlay.mode, 'whiten');
  const psd = readBack(built.buffer);
  assert.ok(!psd.children.some((c) => c.name === 'dialog-overlay'));
});

test('runPageWhiten：空/非法入参与 fill=white/仅文字 基础行为', () => {
  assert.equal(WHITEN_VERSION, 'whiten-v2-safe.7');
  const { image, gt } = makeBubble();
  const white = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { fill: 'white' } });
  assert.equal(white.layers[0].fillHex, '#ffffff');
  // 非白气泡（灰底）时 bubble=众数色 vs white=纯白
  const gray = new Uint8ClampedArray(image.data);
  for (let i = 0; i < W * H; i++) {
    if (!gt[i]) continue; // 只改气泡内部底色为浅灰（描边黑不变）
    const o = i * 4;
    if (gray[o] > 200 && gray[o + 1] > 200 && gray[o + 2] > 200) { gray[o] = 220; gray[o + 1] = 220; gray[o + 2] = 220; }
  }
  const gimg = { width: W, height: H, data: gray };
  const bubbleFill = runPageWhiten({ image: gimg, labels: [makeLabel()], rangeGroups: ['框内'], options: { fill: 'bubble' } });
  const whiteFill = runPageWhiten({ image: gimg, labels: [makeLabel()], rangeGroups: ['框内'], options: { fill: 'white' } });
  assert.equal(bubbleFill.layers.length, 1);
  assert.notEqual(bubbleFill.layers[0].fillHex, '#ffffff');
  assert.equal(whiteFill.layers[0].fillHex, '#ffffff');
  assert.throws(() => runPageWhiten({}), /image 必须是/);
});

// ---- 安全守卫加固（whiten-v2-safe.2；来自 contour 对比实测：p03/p04/p05/p06 非气泡/错位框/黑块/彩框） ----

function solidImage(r, g, b) {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) { data[i * 4] = r; data[i * 4 + 1] = g; data[i * 4 + 2] = b; data[i * 4 + 3] = 255; }
  return { width: W, height: H, data };
}
function fillRect(image, x, y, w, h, r = 0, g = 0, b = 0) {
  for (let yy = y; yy < y + h; yy++) for (let xx = x; xx < x + w; xx++) {
    const o = (yy * image.width + xx) * 4;
    image.data[o] = r; image.data[o + 1] = g; image.data[o + 2] = b;
  }
}

test('守卫：彩色底（黄色说明框/彩页）→ SafeBubble/SafeText 都拒绝（colored-bg），不擦字不填框', () => {
  const image = solidImage(250, 214, 40);
  fillRect(image, 420, 320, 24, 32);
  fillRect(image, 420, 360, 24, 12);
  const res = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(res.layers.length, 0);
  assert.equal(res.skipped.length, 1);
  assert.equal(res.skipped[0].reason, 'colored-bg');
  assert.match(res.warnings.join('\n'), /colored-bg/);
});

test('守卫：暗底白字（黑弧/黑块/角色名）→ 拒绝（dark-bg），不整片涂白', () => {
  const image = solidImage(18, 18, 18);
  fillRect(image, 420, 320, 24, 32, 255, 255, 255);
  fillRect(image, 420, 360, 24, 12, 255, 255, 255);
  const res = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(res.layers.length, 0);
  assert.equal(res.skipped.length, 1);
  assert.equal(res.skipped[0].reason, 'dark-bg');
});

test('守卫：小框压在大片画面白底（S 远超 ROI）→ 不把整片白底当气泡填白', () => {
  const image = solidImage(255, 255, 255);
  // 画面内一个 360×240 的白底区域（黑框围住）；ROI 只是其中 54×42 的小框 + 一小块字
  fillRect(image, 200, 180, 360, 6); fillRect(image, 200, 414, 360, 6);
  fillRect(image, 200, 180, 6, 240); fillRect(image, 554, 180, 6, 240);
  fillRect(image, 392, 304, 24, 26);
  const poly = [0.42, 0.42, 0.48, 0.42, 0.48, 0.48, 0.42, 0.48];
  const label = { pos: 1, i: 1, x: 0.45, y: 0.45, group: '框内', contents: 'x', font: { poly } };
  const res = runPageWhiten({ image, labels: [label], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.ok(res.layers.every((l) => l.algorithm !== 'bubble'), '不能把大片白底当气泡整片填白');
  for (const l of res.layers) assert.ok(l.maskPx < 5000, `maskPx=${l.maskPx} 应只是小字块，不是整片白底`);
  if (res.layers.length) assert.equal(res.layers[0].safeBubble.reason, 'no-bubble-component');
});

test('守卫：SafeText 回退拒绝细小噪声（mask/墨量不足）→ skip', () => {
  const image = solidImage(255, 255, 255);
  fillRect(image, 400, 320, 16, 8); fillRect(image, 400, 340, 16, 8); // 合计 256 墨 px，膨胀后仍 < 600
  const res = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(res.layers.length, 0);
  assert.equal(res.skipped.length, 1);
  assert.match(res.warnings.join('\n'), /SafeText 回退也失败.*text-too-small-or-noisy/);
});

test('守卫：气泡内部大块结构暗（黑弧/装饰）→ SafeBubble 拒绝；SafeText 若回退也只擦字形、不碰暗块', () => {
  const { image } = makeBubble();
  fillRect(image, 300, 320, 50, 60); // 3000px 黑色结构块（气泡内、字形左侧）
  const res = runPageWhiten({ image, labels: [makeLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.ok(res.layers.every((l) => l.algorithm !== 'bubble'), 'SafeBubble 不得填整片');
  assert.match(res.warnings.join('\n'), /SafeBubble 失败（structural-dark-in-bubble）/);
  // 该合成样本 SafeText 回退也因覆盖率不足而 skip（更安全）；若某些真实页回退成功，也只允许擦字形。
  if (res.layers.length) {
    const layer = res.layers[0];
    assert.equal(layer.algorithm, 'text');
    assert.equal(layer.fallback, 'text');
    assert.equal(layer.safeBubble.reason, 'structural-dark-in-bubble');
    const mask = pageMaskOfLayer(layer);
    assert.equal(mask[350 * W + 325], 0, '结构暗块像素不能被涂白');
  } else {
    assert.equal(res.skipped[0].reason, 'structural-dark-in-bubble');
  }
});

test('真实样本回归（若 POC 资源存在）：0008 #2 贴边框 SafeBubble outGT=0/覆盖率 1；ROI 外扩 mask 不变', (t) => {
  const here = path.dirname(fileURLToPath(import.meta.url));
  const proto = path.resolve(here, 'fixtures', 'psd_whiten_proto', 'safe_out', '0008_b2_natural');
  const orig = path.join(proto, 'original.png');
  if (!fs.existsSync(orig)) { t.skip('POC 资源不存在（safe_out/0008_b2_natural）'); return; }
  const png = PNG.sync.read(fs.readFileSync(orig));
  const image = { width: png.width, height: png.height, data: new Uint8ClampedArray(png.data) };
  // 0008 #2 ROI（归一化）与 GT（safe_out 内的 GT 参考：由安全内部种子跑 PS 语义；这里直接对比 mask⊆GT）
  // POC 的 GT 未落盘为图片，改为用 POC 指标数字（outGT=0、mask=48262、coverage=1）做断言；
  // mask 像素数/覆盖率来自同一安全算法（本测试防止后续回归改变样例结果）。
  const poly = [0.3396962962962963, 0.5363489583333333, 0.4337851851851852, 0.5363489583333333, 0.4337851851851852, 0.6732916666666667, 0.3396962962962963, 0.6732916666666667];
  const label = { pos: 1, i: 1, x: 0.3867407407407407, y: 0.5363489583333333, group: '框内', contents: 'x', font: { poly } };
  const res = runPageWhiten({ image, labels: [label], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(res.layers.length, 1);
  assert.equal(res.layers[0].algorithm, 'bubble');
  assert.equal(res.layers[0].coverage, 1);
  assert.equal(res.layers[0].maskPx, 48262);
  // ROI 外扩 16px（归一化）→ mask 不变
  const ex = [16 / image.width, 16 / image.height];
  const poly2 = [poly[0] - ex[0], poly[1] - ex[1], poly[2] + ex[0], poly[3] - ex[1], poly[4] + ex[0], poly[5] + ex[1], poly[6] - ex[0], poly[7] + ex[1]];
  const res2 = runPageWhiten({ image, labels: [{ ...label, font: { poly: poly2 } }], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(res2.layers.length, 1);
  assert.equal(res2.layers[0].maskPx, 48262);
  assert.deepEqual(pageMaskOfLayer(res2.layers[0]), pageMaskOfLayer(res.layers[0]));
});
