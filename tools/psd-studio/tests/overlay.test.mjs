import test from 'node:test';
import assert from 'node:assert/strict';
import { PNG } from 'pngjs';
import { computeDialogOverlay, compositeWithOverlay } from '../lib/overlay.mjs';
import { alphaOver } from '../lib/raster-text.mjs';
import { buildPagePsd } from '../lib/psd-builder.mjs';
import { parseLabelText } from '../lib/labelplus.mjs';
import { readPsdRaw, readBack, flattenLayers } from './helpers.mjs';

const BG = [220, 230, 240, 255];
const WHITE = [252, 252, 252, 255];
const INK = [40, 40, 40, 255];
const BORDER = [20, 20, 20, 255];

/** 200×300：浅蓝背景 + 白气泡(50..150, 40..140，边框 3px) + 气泡内"旧文字"黑块(70..130, 85..105)。 */
function makeBubbleImage() {
  const W = 200;
  const H = 300;
  const png = new PNG({ width: W, height: H });
  const set = (x, y, c) => png.data.set(c, (y * W + x) * 4);
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) set(x, y, BG);
  for (let y = 40; y <= 140; y++) for (let x = 50; x <= 150; x++) set(x, y, BORDER);
  for (let y = 44; y <= 136; y++) for (let x = 54; x <= 146; x++) set(x, y, WHITE);
  for (let y = 85; y <= 105; y++) for (let x = 70; x <= 130; x++) set(x, y, INK);
  const data = new Uint8ClampedArray(png.data);
  return { width: W, height: H, data };
}

const px = (img, x, y) => Array.from(img.data.slice((y * img.width + x) * 4, (y * img.width + x) * 4 + 4));

test('computeDialogOverlay：填「气泡内部（含旧文字墨迹）」为众数色，收缩 2px 保护描边，外部不动', () => {
  const image = makeBubbleImage();
  const warnings = [];
  const res = computeDialogOverlay(image, [{ x: 0.5, y: 0.2 }], { tolerance: 16, contractPx: 2, minBBoxPx: 20, warnings });
  assert.equal(warnings.length, 0);
  assert.equal(res.regions.length, 1);
  const ov = res.imageData;
  assert.equal(ov.width, 200);
  assert.equal(ov.height, 300);
  assert.deepEqual(px(ov, 100, 60), [...WHITE.slice(0, 3), 255]); // 气泡白区
  assert.deepEqual(px(ov, 80, 90), [...WHITE.slice(0, 3), 255]); // 旧文字墨迹也被覆盖（invert 语义：S + 被包住的洞）
  assert.equal(px(ov, 10, 10)[3], 0); // 气泡外背景不涂
  assert.equal(px(ov, 50, 100)[3], 0); // 描边（保护）
  assert.equal(px(ov, 55, 60)[3], 0); // 边缘被 contract 2px 收缩掉 (F 从 54 起 → 56 起)
  assert.equal(px(ov, 57, 60)[3], 255);
  assert.equal(px(ov, 100, 45)[3], 0); // 顶部：F 从 44 起 → 收缩 2 行到 46 起
  assert.equal(px(ov, 100, 46)[3], 255);
  assert.equal(px(ov, 100, 134)[3], 255); // 底部：F 到 136 止 → 收缩到 134
  assert.equal(px(ov, 100, 135)[3], 0);
  assert.equal(res.regions[0].color.r, 252);
  assert.equal(res.regions[0].color.g, 252);
  assert.equal(res.regions[0].color.b, 252);
  assert.ok(res.filledPixels > 0);
  const area = res.regions[0].fArea;
  assert.ok(area > 7000 && area < 9000); // ≈ 93×93 内部 + 墨迹
});

test('computeDialogOverlay：contractPx 0 → 不收缩；容差过大/整页背景 → 跳过并 warning', () => {
  const image = makeBubbleImage();
  const r0 = computeDialogOverlay(image, [{ x: 0.5, y: 0.2 }], { tolerance: 16, contractPx: 0, minBBoxPx: 20 });
  assert.ok(r0.filledPixels > 0);
  assert.equal(px(r0.imageData, 54, 60)[3], 255);
  assert.equal(px(r0.imageData, 146, 60)[3], 255);

  // 容差 255：S 连成整页 → 85% 防护 skip
  const w2 = [];
  const r2 = computeDialogOverlay(image, [{ x: 0.5, y: 0.2 }], { tolerance: 255, contractPx: 2, warnings: w2 });
  assert.equal(r2.filledPixels, 0);
  assert.equal(r2.regions.length, 0);
  assert.ok(w2.some((w) => w.includes('85%') || w.includes('整页')));

  // 种子在页背景上（框外 label）→ S=背景，占据大部分 → 跳过
  const w3 = [];
  const r3 = computeDialogOverlay(image, [{ x: 0.05, y: 0.9 }], { tolerance: 16, contractPx: 2, warnings: w3 });
  assert.equal(r3.filledPixels, 0);
  assert.ok(w3.some((w) => w.includes('跳过')));
});

test('computeDialogOverlay：20pt 最小选区（小气泡跳过）；多个气泡互不影响；种子在墨迹上无效', () => {
  // 小气泡 14×14 内部
  const W = 120;
  const H = 120;
  const png = new PNG({ width: W, height: H });
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) png.data.set([200, 200, 200, 255], (y * W + x) * 4);
  for (let y = 30; y < 44; y++) for (let x = 40; x < 54; x++) png.data.set([250, 250, 250, 255], (y * W + x) * 4);
  const small = { width: W, height: H, data: new Uint8ClampedArray(png.data) };
  const ws = [];
  const rs = computeDialogOverlay(small, [{ x: 46 / W, y: 36 / H }], { tolerance: 16, contractPx: 1, minBBoxPx: 20, warnings: ws });
  assert.equal(rs.filledPixels, 0);
  assert.ok(ws.some((w) => w.includes('20pt')));

  // 两个气泡：多次调用同一 image
  const image = makeBubbleImage();
  const res = computeDialogOverlay(
    image,
    [{ x: 0.5, y: 0.2 }, { x: 0.5, y: 0.2 }],
    { tolerance: 16, contractPx: 2, minBBoxPx: 20, warnings: [] }
  );
  assert.equal(res.regions.length, 2);
  assert.ok(res.filledPixels > 0);
  // 第二个仍基于原图采样（不因第一个的覆盖而改变）
  assert.deepEqual(res.regions[1].color, res.regions[0].color);

  // 种子落在墨迹上：S=墨迹；F=S（无洞）→ 用墨色填墨迹 = 视觉上无变化（PS 原行为）
  const wt = [];
  const rt = computeDialogOverlay(image, [{ x: 0.5, y: 0.32 }], { tolerance: 16, contractPx: 2, minBBoxPx: 20, warnings: wt });
  assert.ok(rt.filledPixels > 0);
  assert.deepEqual([rt.regions[0].color.r, rt.regions[0].color.g, rt.regions[0].color.b], [40, 40, 40]);
  assert.equal(px(rt.imageData, 100, 60)[3], 0); // 气泡白底没被填
  assert.deepEqual(px(rt.imageData, 100, 96), [40, 40, 40, 255]);
  assert.ok(rt.regions[0].fArea < 2000);
});

test('compositeWithOverlay：仅把 alpha=255 的 overlay 像素叠到底图（拷贝，不改原图）', () => {
  const image = makeBubbleImage();
  const before = px(image, 80, 90).slice();
  const overlay = { width: 200, height: 300, data: new Uint8ClampedArray(200 * 300 * 4) };
  overlay.data.set([1, 2, 3, 255], (90 * 200 + 80) * 4);
  const comp = compositeWithOverlay(image, overlay);
  assert.deepEqual(px({ width: 200, data: comp }, 80, 90), [1, 2, 3, 255]);
  assert.deepEqual(px({ width: 200, data: comp }, 10, 10), BG);
  assert.deepEqual(px(image, 80, 90), before); // 原图未被改
});

test('buildPagePsd + 涂白：dialog-overlay 层在 bg 之上、文字组之下；composite 已含涂白与文字 bitmap', () => {
  const image = makeBubbleImage();
  const text = [
    '1,0', '-', '框内', '框外', '-', 'c',
    '>>>>>>>>[a.png]<<<<<<<<',
    '----------------[1]----------------[0.3,0.2,1]', // seed (60,60) 在气泡白区
    '新台词',
    '----------------[2]----------------[0.05,0.9,2]',
    '框外旁白',
    '',
  ].join('\r\n');
  const parsed = parseLabelText(text);
  const labels = parsed.files[0].labels;
  const built = buildPagePsd({
    image,
    labels,
    allLabels: labels,
    groupOrder: parsed.groups,
    options: { dialogOverlayLabelGroups: '框内', dialogOverlayTolerance: 16, fontSize: 20, outputLabelIndex: true },
  });
  assert.equal(built.overlay.enabled, true);
  assert.ok(built.overlay.filledPixels > 0);
  assert.equal(built.overlay.regions, 1);
  assert.ok(built.warnings.every((w) => !w.includes('涂白')));
  const raw = readPsdRaw(built.buffer);
  assert.deepEqual(raw.children.map((c) => c.name), ['bg', 'dialog-overlay', '框内', '框外', 'Label']);
  const ov = raw.children[1];
  assert.ok(ov.imageData);
  assert.deepEqual(Array.from(ov.imageData.data.slice((90 * 200 + 80) * 4, (90 * 200 + 80) * 4 + 4)), [...WHITE.slice(0, 3), 255]);
  // composite：旧墨迹处 = 气泡底色；外部背景不动；文字 bitmap 已合成（气泡内出现非白非墨的像素）
  const comp = raw.imageData;
  assert.deepEqual(Array.from(comp.data.slice((90 * 200 + 80) * 4, (90 * 200 + 80) * 4 + 3)), WHITE.slice(0, 3));
  assert.deepEqual(Array.from(comp.data.slice((290 * 200 + 10) * 4, (290 * 200 + 10) * 4 + 3)), BG.slice(0, 3));
  let textPixels = 0;
  for (let y = 40; y < 80; y++) {
    for (let x = 50; x < 160; x++) {
      const o = (y * 200 + x) * 4;
      const r = comp.data[o];
      const g = comp.data[o + 1];
      const b = comp.data[o + 2];
      if (r < 130 && g < 130 && b < 130) textPixels++;
    }
  }
  assert.ok(textPixels > 20, `composite 里应该有文字像素，实际 ${textPixels}`);
  // 文字层保留 + 有 bitmap + 左/上边界非 0
  const tl = flattenLayers(raw).filter((x) => x.layer.text).map((x) => x.layer);
  assert.equal(tl.length, 4); // 新台词 + 框外旁白 + 2 个序号（Label 组）
  const main = tl.find((l) => l.text.text === '新台词');
  assert.ok(main.imageData);
  assert.ok(main.left >= 59 && main.left <= 63, `left=${main.left}`);
  assert.ok(main.top < 60 && main.bottom >= 58, `top=${main.top} bottom=${main.bottom}`);
});

test('涂白：只作用于 allLabels 中匹配分组的点，不受 selectedGroups 过滤影响（PS 语义）', () => {
  const image = makeBubbleImage();
  const text = [
    '1,0', '-', '框内', '框外', '-', 'c',
    '>>>>>>>>[a.png]<<<<<<<<',
    '----------------[1]----------------[0.3,0.2,1]', '框内文字',
    '----------------[2]----------------[0.05,0.9,2]', '框外文字',
    '',
  ].join('\r\n');
  const parsed = parseLabelText(text);
  const all = parsed.files[0].labels;
  const onlyOuter = all.filter((l) => l.group === '框外');
  const built = buildPagePsd({
    image,
    labels: onlyOuter,
    allLabels: all,
    groupOrder: parsed.groups,
    options: { dialogOverlayLabelGroups: '框内', fontSize: 20 },
  });
  assert.equal(built.overlay.enabled, true);
  assert.equal(built.overlay.regions, 1);
  assert.equal(built.textLayers, 1); // 只导入了框外文字
  const raw = readPsdRaw(built.buffer);
  assert.deepEqual(raw.children.map((c) => c.name), ['bg', 'dialog-overlay', '框外']);
});

test('涂白：分组无命中 / 无分组选项 → 不产生 dialog-overlay 层 + 相应 warning', () => {
  const image = makeBubbleImage();
  const parsed = parseLabelText('1,0\r\n-\r\n框内\r\n框外\r\n-\r\nc\r\n>>>>>>>>[a.png]<<<<<<<<\r\n----------------[1]----------------[0.3,0.2,1]\r\n文字\r\n');
  const labels = parsed.files[0].labels;
  const noOpt = buildPagePsd({ image, labels, allLabels: labels, groupOrder: parsed.groups, options: { fontSize: 20 } });
  assert.equal(noOpt.overlay.enabled, false);
  assert.deepEqual(readBack(noOpt.buffer).children.map((c) => c.name), ['bg', '框内']);

  const noMatch = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: parsed.groups,
    options: { fontSize: 20, dialogOverlayLabelGroups: '不存在的组' },
  });
  assert.equal(noMatch.overlay.enabled, false);
  assert.ok(noMatch.warnings.some((w) => w.includes('涂白') && w.includes('不存在的组')));
  assert.deepEqual(readBack(noMatch.buffer).children.map((c) => c.name), ['bg', '框内']);
});
