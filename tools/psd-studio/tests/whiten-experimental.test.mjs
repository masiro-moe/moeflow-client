/**
 * task-51：实验性涂白（whitenExperimental）单测。
 *
 * 覆盖：
 *  - D1 黑底白字：合成 P7 / 真实 0008 #07、0017 #00（有 POC 样本才跑）；默认关仍 skip；暗部错位 P8 拒绝。
 *  - S1 网点/半透明/彩底：合成网点（浅/密网点语义）、合成彩色面板 / POC 合成半透明；默认关不启用实验算法。
 *  - 严格入口守卫：真实 0014 #03 接受；p05 #04（P8）与 0014 #02、0017 #01、p05 #02、p12 #04 等风险框拒绝。
 *  - PSD：逐框白字（style.fillColor / raster 像素 / textDetails.color）、全局色回退、每框独立涂白层
 *    （singleGroup 组内多框独立层；perBox 每框 [#NN 涂白, 文字] 子组）、原图/背景不被覆盖。
 *  - 缓存：experimental 进 key；缓存命中复用层/逐框 textColor/fillMode；hit/miss PSD 逐字节一致。
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { buildPagePsd, normalizeOptions } from '../lib/psd-builder.mjs';
import { runPageWhiten } from '../lib/whiten.mjs';
import { patternBubbleWhiten } from '../lib/whiten-experimental.mjs';
import {
  buildWhitenCachePlan,
  normalizeWhitenSettings,
} from '../lib/whiten-cache.mjs';
import { decodeImageBuffer } from '../lib/image.mjs';
import {
  readBack,
  readPsdRaw,
  flattenLayers,
  textLayers,
  tmpDir,
} from './helpers.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const EDGE = path.resolve(HERE, 'fixtures', 'whiten_edge_eval');
const SYN = path.join(EDGE, 'synthetic');
const SYN_ROI = [112 / 720, 160 / 520, 608 / 720, 160 / 520, 608 / 720, 360 / 520, 112 / 720, 360 / 520];

function fillRect(img, x0, y0, x1, y1, r, g, b) {
  for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) {
    const o = (y * img.width + x) * 4;
    img.data[o] = r; img.data[o + 1] = g; img.data[o + 2] = b; img.data[o + 3] = 255;
  }
}

/** 画一个“H”形字形（面积 1200px，填充率 .57；D1/S1 都按字形连通域处理）。 */
function drawH(img, cx, cy, color) {
  const [r, g, b] = color;
  fillRect(img, cx - 22, cy - 24, cx - 12, cy + 24, r, g, b);
  fillRect(img, cx + 12, cy - 24, cx + 22, cy + 24, r, g, b);
  fillRect(img, cx - 22, cy - 5, cx + 22, cy + 5, r, g, b);
}

function makeCanvas(w, h, bg = [255, 255, 255]) {
  const data = new Uint8ClampedArray(w * h * 4);
  const img = { width: w, height: h, data };
  for (let i = 0; i < w * h; i++) { data[i * 4] = bg[0]; data[i * 4 + 1] = bg[1]; data[i * 4 + 2] = bg[2]; data[i * 4 + 3] = 255; }
  return img;
}

/** 合成 P7：900×520 白页上两个纯黑面板（每个 6 个白字 H 形）；两个 ROI 均为横向宽框。 */
function makeDarkPanelsPage() {
  const img = makeCanvas(900, 520);
  fillRect(img, 40, 100, 420, 420, 4, 4, 4);
  fillRect(img, 480, 100, 860, 420, 4, 4, 4);
  const centers = [90, 145, 200, 255, 310, 365];
  for (const cx of centers) drawH(img, cx, 260, [255, 255, 255]);
  for (const cx of centers) drawH(img, cx + 440, 260, [255, 255, 255]);
  const labels = [
    { i: 1, pos: 1, x: 0.25, y: 0.5, group: '框内', contents: '黑底白字测试一', font: { slid: 's_dark1', rank: 0, position_type: 1, poly: [60 / 900, 120 / 520, 400 / 900, 120 / 520, 400 / 900, 400 / 520, 60 / 900, 400 / 520] } },
    { i: 2, pos: 2, x: 0.72, y: 0.5, group: '框内', contents: '黑底白字测试二', font: { slid: 's_dark2', rank: 1, position_type: 1, poly: [500 / 900, 120 / 520, 840 / 900, 120 / 520, 840 / 900, 400 / 520, 500 / 900, 400 / 520] } },
  ];
  return { image: img, labels };
}

/** 合成网点：720×520 白页 + ROI 内灰底（238）+ 2×2 灰点（160，pitch 6）+ 8 个黑字 H。 */
function makeScreentonePage() {
  const img = makeCanvas(720, 520);
  for (let y = 160; y < 360; y++) for (let x = 112; x < 608; x++) {
    const dot = (x % 6) < 2 && (y % 6) < 2;
    fillRect(img, x, y, x + 1, y + 1, dot ? 160 : 238, dot ? 160 : 238, dot ? 160 : 238);
  }
  const centers = [140, 190, 240, 290, 340, 390, 440, 490];
  for (const cx of centers) drawH(img, cx, 260, [0, 0, 0]);
  return {
    image: img,
    labels: [{ i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: '網点の吹き出しテスト文字', font: { slid: 's_tone', rank: 0, position_type: 1, poly: SYN_ROI } }],
  };
}

/** 合成彩色面板：ROI 内浅青灰底 (200,214,216)（色度 16，低尺度均匀）+ 8 个黑字 H。 */
function makeColoredPanelPage() {
  const img = makeCanvas(720, 520);
  fillRect(img, 112, 160, 608, 360, 200, 214, 216);
  const centers = [140, 190, 240, 290, 340, 390, 440, 490];
  for (const cx of centers) drawH(img, cx, 260, [0, 0, 0]);
  return {
    image: img,
    labels: [{ i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: '半透明底の文字テスト', font: { slid: 's_color', rank: 0, position_type: 1, poly: SYN_ROI } }],
  };
}

function runWhiten(page, { experimental = true, algorithm = 'bubble', solidBg = false } = {}) {
  return runPageWhiten({
    image: page.image,
    labels: page.labels,
    rangeGroups: ['框内', '框外'],
    options: { algorithm, experimental, solidBg },
  });
}

function pixelOfImageData(imageData, left, top, px, py) {
  const o = ((py - top) * imageData.width + (px - left)) * 4;
  return [imageData.data[o], imageData.data[o + 1], imageData.data[o + 2], imageData.data[o + 3]];
}

function rawLayerByName(psd, name) {
  return flattenLayers(psd).find((x) => x.layer.name === name)?.layer || null;
}

/** 统计文字层 raster 图里不透明像素颜色（验证白字/全局色） */
function rasterColors(psd) {
  const stats = { white: 0, blue: 0, other: 0, opaque: 0 };
  for (const { layer } of flattenLayers(psd)) {
    if (!layer.text || !layer.imageData) continue;
    const d = layer.imageData;
    for (let i = 0; i < d.data.length; i += 4) {
      if (d.data[i + 3] < 250) continue; // 仅取不透明像素（AA 边像素按 alpha 混合，不做颜色断言）
      stats.opaque++;
      const r = d.data[i], g = d.data[i + 1], b = d.data[i + 2];
      if (r >= 250 && g >= 250 && b >= 250) stats.white++;
      else if (r === 51 && g === 102 && b === 153) stats.blue++;
      else stats.other++;
    }
  }
  return stats;
}

test('实验模式默认关：D1 暗底白字仍 skip dark-bg；S1 不产生实验层；默认选项为 false', () => {
  const dark = makeDarkPanelsPage();
  const off = runWhiten(dark, { experimental: false });
  assert.equal(off.layers.length, 0);
  assert.ok(off.skipped.every((s) => s.reason === 'dark-bg'));
  const tone = makeScreentonePage();
  const offTone = runWhiten(tone, { experimental: false });
  assert.equal(offTone.layers.filter((l) => l.experiment).length, 0);
  const colored = makeColoredPanelPage();
  const offColor = runWhiten(colored, { experimental: false });
  assert.equal(offColor.layers.filter((l) => l.experiment).length, 0);
  assert.equal(normalizeOptions({}).whitenExperimental, false);
  assert.equal(normalizeWhitenSettings({}).experimental, false);
});

test('P7 合成黑底白字：D1 擦亮字→暗底 + textColor=#FFFFFF；两个黑底框各自独立层；原图不变', () => {
  const { image, labels } = makeDarkPanelsPage();
  // Round19：D1 由 solidBg 控制（默认常开）；experimental 只控制 S1/网点泡实验
  const res = runWhiten({ image, labels }, { experimental: false, solidBg: true });
  assert.equal(res.layers.length, 2, '两个黑底框应各生成一层');
  assert.equal(res.skipped.length, 0);
  for (const l of res.layers) {
    assert.equal(l.algorithm, 'text');
    assert.equal(l.fallback, null);
    assert.equal(l.experiment, 'dark-bright-erase');
    assert.equal(l.experimentalKind, 'dark-bg-white-text');
    assert.equal(l.textColor, '#FFFFFF');
    assert.equal(l.fillMode, 'solid');
    assert.ok(l.maskPx > 3000 && l.maskPx < 20000, `maskPx=${l.maskPx}`);
    assert.ok(l.inkPx >= 5000, `inkPx=${l.inkPx}`);
    assert.match(l.fillHex, /^#[0-9a-f]{6}$/);
    const [fr, fg, fb] = [1, 3, 5].map((i) => parseInt(l.fillHex.slice(i, i + 2), 16));
    assert.ok(fr < 20 && fg < 20 && fb < 20, `fill 应为暗色（实际 ${l.fillHex}）`);
    assert.match(l.reason, /^experimental-dark-bright-erase/);
    for (let y = l.bbox.y0; y < l.bbox.y1; y++) for (let x = l.bbox.x0; x < l.bbox.x1; x++) {
      const [r, g, b, a] = pixelOfImageData(l.imageData, l.left, l.top, x, y);
      if (a > 0) assert.ok(r < 40 && g < 40 && b < 40, `mask 内不应残留亮字：${r},${g},${b}`);
    }
  }
  assert.notEqual(res.layers[0].labelKey, res.layers[1].labelKey);
  assert.ok(res.layers[0].bbox.x0 < 420 && res.layers[1].bbox.x0 >= 480);
  // 原图不被覆盖：黑面板上的白字仍在；白页边缘不变
  assert.equal(image.data[(260 * image.width + 90) * 4], 255);
  assert.equal(image.data[(260 * image.width + 90) * 4 + 2], 255);
  assert.equal(image.data[(260 * image.width + 30) * 4], 255);
  const info = res.info.layers.find((l) => l.index === 1);
  assert.equal(info.textColor, '#FFFFFF');
  assert.equal(info.experiment, 'dark-bright-erase');
  assert.equal(res.info.experimental, false);
  assert.equal(res.info.solidBg, true);
});

test('D1 守卫：暗部无亮字（P8 语义）→ skip dark-bg-no-bright-text；暗纹理/彩色白字 → skip', () => {
  const img = makeCanvas(720, 520);
  fillRect(img, 80, 140, 600, 380, 4, 4, 4);
  for (let y = 180; y < 340; y += 7) fillRect(img, 120, y, 560, y + 1, 30, 30, 30);
  const labels = [{ i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: '錯位枠テスト', font: { slid: 's_p8', rank: 0, position_type: 1, poly: SYN_ROI } }];
  const res = runWhiten({ image: img, labels }, { experimental: true, solidBg: true });
  assert.equal(res.layers.length, 0);
  assert.equal(res.skipped[0].reason, 'dark-bg-no-bright-text');
  for (const name of ['synth_tone_whitetext', 'synth_black_tone_whitetext', 'synth_translucent_whitetext']) {
    const file = path.join(SYN, name + '.png');
    if (!fs.existsSync(file)) continue;
    const image = decodeImageBuffer(fs.readFileSync(file), name + '.png');
    const r = runPageWhiten({
      image,
      labels: [{ i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: '白字テスト', font: { poly: SYN_ROI, slid: 's_wt', rank: 0, position_type: 1 } }],
      rangeGroups: ['框内'],
      options: { algorithm: 'bubble', experimental: true, solidBg: true },
    });
    assert.equal(r.layers.length, 0, `${name} 不应被实验模式接受`);
    assert.match(r.skipped[0].reason, /^dark-bg-(textured|colored)$/);
  }
});

test('S1 合成网点：只擦字并 patch 保底纹（非扁平填充）；实验层独立；默认不启用', () => {
  const page = makeScreentonePage();
  const res = runWhiten(page, { experimental: true });
  assert.equal(res.layers.length, 1);
  const l = res.layers[0];
  assert.equal(l.algorithm, 'text');
  assert.equal(l.experiment, 'ink-only-patch');
  assert.equal(l.experimentalKind, 'screentone');
  assert.equal(l.fillMode, 'patch');
  assert.equal(l.texturePreserved, true);
  assert.equal(l.textColor, undefined, 'S1 不覆盖全局文字颜色');
  assert.match(l.reason, /^experimental-screentone/);
  assert.ok(l.maskPx > 4000, `maskPx=${l.maskPx}`);
  assert.ok(l.coverage >= 0.2, `coverage=${l.coverage}`);
  assert.ok(l.inkPx >= 6000, `inkPx=${l.inkPx}`);
  // patch 层必须保留底纹/多色，而不是单色扁平填充
  const colors = new Set();
  let dark = 0;
  for (let y = 0; y < l.imageData.height; y++) for (let x = 0; x < l.imageData.width; x++) {
    const o = (y * l.imageData.width + x) * 4;
    if (l.imageData.data[o + 3] === 0) continue;
    colors.add(`${l.imageData.data[o]},${l.imageData.data[o + 1]},${l.imageData.data[o + 2]}`);
    if (l.imageData.data[o] < 60) dark++;
  }
  assert.ok(colors.size >= 2, `patch 层应为网点纹理（颜色数 ${colors.size}）`);
  assert.equal(dark, 0, 'mask 内不应残留黑字（0 亮度的旧字被擦除）');
  // 原图不变
  assert.equal(page.image.data[(260 * page.image.width + 140) * 4], 0);
  assert.equal(page.image.data[(164 * page.image.width + 116) * 4], 238);
});

test('S1 合成彩色/半透明面板 + POC 半透明图：实验模式走 translucent 分支，只擦字保画面', () => {
  const page = makeColoredPanelPage();
  const res = runWhiten(page, { experimental: true });
  assert.equal(res.layers.length, 1);
  const l = res.layers[0];
  assert.equal(l.experiment, 'ink-only-patch');
  assert.equal(l.experimentalKind, 'translucent');
  assert.equal(l.fillMode, 'patch');
  assert.equal(l.texturePreserved, true);
  assert.match(l.reason, /^experimental-translucent/);
  assert.ok(l.maskPx > 3000, `maskPx=${l.maskPx}`);
  assert.ok(l.coverage >= 0.75, `coverage=${l.coverage}`);
  // 原图色块不变
  assert.equal(page.image.data[(165 * page.image.width + 115) * 4], 200);
  // POC 合成半透明（若资源存在）回归：Round25 AA 滞后生长 +5px（12085 → 12090），仍 S1 patch
  const synFile = path.join(SYN, 'synth_translucent_blacktext.png');
  if (fs.existsSync(synFile)) {
    const image = decodeImageBuffer(fs.readFileSync(synFile), 'synth_translucent_blacktext.png');
    const r = runPageWhiten({
      image,
      labels: [{ i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: '半透明底黑字测试', font: { poly: SYN_ROI, slid: 's_tr', rank: 0, position_type: 1 } }],
      rangeGroups: ['框内'],
      options: { algorithm: 'bubble', experimental: true },
    });
    assert.equal(r.layers.length, 1);
    assert.equal(r.layers[0].experiment, 'ink-only-patch');
    assert.equal(r.layers[0].experimentalKind, 'translucent');
    assert.equal(r.layers[0].maskPx, 12090, 'POC 半透明合成 mask：Round25 AA 生长后 +5px，仍保持 S1 patch');
  }
});

test('真实样例（POC 样本存在才跑）：0008 #07 / 0017 #00 D1 白字；0014 #03 S1；P8 与风险框全部拒绝', () => {
  const evalFile = path.join(EDGE, 'eval_samples.json');
  if (!fs.existsSync(evalFile)) { return; }
  const pages = JSON.parse(fs.readFileSync(evalFile, 'utf8')).pages;
  const runBox = (book, pageName, box, experimental = true, solidBg = true) => {
    const p = pages.find((x) => x.book === book && x.page === pageName);
    if (!p) return null;
    const s = p.sources.find((x) => x.rank === box);
    if (!s) return null;
    const image = decodeImageBuffer(fs.readFileSync(p.image), p.image);
    return runPageWhiten({
      image,
      labels: [{
        i: s.rank + 1, pos: s.rank + 1, x: s.x, y: s.y, group: s.position_type === 2 ? '框外' : '框内',
        contents: s.content || '', font: { slid: s.slid, poly: s.vertices, rank: s.rank, position_type: s.position_type },
      }],
      rangeGroups: ['框内', '框外'],
      options: { algorithm: 'bubble', experimental, solidBg },
    });
  };
  const dark1 = runBox('oniichan', '0008.jpg', 7);
  if (dark1) {
    assert.equal(dark1.layers.length, 1);
    assert.equal(dark1.layers[0].experiment, 'dark-bright-erase');
    assert.equal(dark1.layers[0].textColor, '#FFFFFF');
    assert.equal(dark1.layers[0].maskPx, 6333);
    assert.equal(dark1.layers[0].fillHex, '#040404');
    // 默认关：仍 skip dark-bg
    const off = runBox('oniichan', '0008.jpg', 7, false, false);
    assert.equal(off.layers.length, 0);
    assert.equal(off.skipped[0].reason, 'dark-bg');
  }
  const dark2 = runBox('oniichan', '0017.jpg', 0);
  if (dark2) {
    assert.equal(dark2.layers.length, 1);
    assert.equal(dark2.layers[0].experiment, 'dark-bright-erase');
    assert.equal(dark2.layers[0].textColor, '#FFFFFF');
    assert.equal(dark2.layers[0].maskPx, 8351);
  }
  const tone = runBox('oniichan', '0014.jpg', 3);
  if (tone) {
    assert.equal(tone.layers.length, 1);
    assert.equal(tone.layers[0].experiment, 'ink-only-patch');
    assert.equal(tone.layers[0].experimentalKind, 'screentone');
    // Round25：S1 局部对比度滞后 AA 生长（字形外 AA 灰边吸进 mask）→ 3602 → 4334；
    // 外圈（mask 外）无改动、无暗残墨（见 whiten-round25.test.mjs 与报告）。
    assert.equal(tone.layers[0].maskPx, 4334);
    assert.equal(tone.layers[0].textColor, undefined);
  }
  // P8（错误框/无字暗部）必须继续拒绝
  const p8 = runBox('tenyears', 'p05.jpg', 4);
  if (p8) {
    assert.equal(p8.layers.length, 0);
    assert.equal(p8.skipped[0].reason, 'dark-bg-no-bright-text');
  }
  // POC 的 17 个风险接受框代表（封面/标题/勾选/错位/SFX）——实验模式也必须拒绝
  const risky = [
    ['tenyears', 'p05.jpg', 2], ['tenyears', 'p12.jpg', 4], ['tenyears', 'p09.jpg', 16], ['tenyears', 'p08.jpg', 5],
    ['oniichan', '0014.jpg', 2], ['oniichan', '0017.jpg', 1], ['mimikuri', '0001.jpg', 0], ['mimikuri', '0001.jpg', 2],
    ['mimikuri', '0001.jpg', 3], ['mimikuri', '0167.jpg', 9], ['oniichan', '0005.jpg', 0], ['oniichan', '0005.jpg', 11],
    ['oniichan', '0006.jpg', 0], ['oniichan', '0016.jpg', 1],
  ];
  for (const [book, pageName, box] of risky) {
    const r = runBox(book, pageName, box);
    if (!r) continue;
    assert.equal(r.layers.length, 0, `${book} ${pageName} #${box} 风险框不应被实验模式接受`);
  }
});

test('PSD 逐框白字 + 独立涂白层：singleGroup / perBox；全局色回退；raster 像素白；原图不覆盖', () => {
  const { image, labels } = makeDarkPanelsPage();
  const baseOptions = {
    autoWhiten: true, whitenExperimental: true, rasterText: true, textColor: '#336699', font: 'Microsoft YaHei', fontSize: 24,
  };
  // --- singleGroup：涂白组两个独立层（不合并），文字层白色 ---
  const single = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: ['框内'],
    options: { ...baseOptions, whitenLayerMode: 'singleGroup' },
  });
  assert.equal(single.whitenLayerCount, 2);
  assert.equal(single.overlay.enabled, true);
  assert.equal(single.overlay.layers.length, 2);
  for (const l of single.overlay.layers) {
    assert.equal(l.experiment, 'dark-bright-erase');
    assert.equal(l.textColor, '#FFFFFF');
    assert.equal(l.fillMode, 'solid');
  }
  const singlePsd = readBack(single.buffer);
  assert.deepEqual(singlePsd.children.map((c) => c.name), ['bg', '涂白', '框内']);
  const whitenGroup = singlePsd.children.find((c) => c.name === '涂白');
  assert.deepEqual(whitenGroup.children.map((c) => c.name), ['#01 涂白', '#02 涂白']);
  assert.equal(singlePsd.children.find((c) => c.name === '框内').children.length, 2);
  for (const t of textLayers(singlePsd)) {
    assert.deepEqual(t.text.style.fillColor, { r: 255, g: 255, b: 255 }, 'D1 框文字层必须写白字');
  }
  assert.deepEqual(single.textDetails.map((d) => d.color), ['#FFFFFF', '#FFFFFF']);
  const rawSingle = readPsdRaw(single.buffer);
  const rc = rasterColors(rawSingle);
  assert.ok(rc.opaque > 0 && rc.white === rc.opaque && rc.other === 0, `raster 像素应全白：${JSON.stringify(rc)}`);
  // 原图层保留白色旧字（未被覆盖）；涂白层独立存在且为暗色
  const bg = rawLayerByName(rawSingle, 'bg');
  assert.ok(bg.imageData, 'bg 层原始像素应存在');
  const bgPix = pixelOfImageData(bg.imageData, 0, 0, 90, 260);
  assert.deepEqual(bgPix, [255, 255, 255, 255], '原图 bg 层不应被覆盖（旧白字仍在）');
  const w1 = rawLayerByName(rawSingle, '#01 涂白');
  assert.ok(w1 && w1.imageData);
  const wPix = pixelOfImageData(w1.imageData, w1.left, w1.top, 90, 260);
  assert.ok(wPix[3] === 255 && wPix[0] < 20 && wPix[1] < 20 && wPix[2] < 20, `涂白层像素应暗色，实际 ${wPix}`);
  // --- perBox：每框子组 [#NN 涂白, 文字层]；仍各一层 ---
  const perBox = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: ['框内'],
    options: { ...baseOptions, whitenLayerMode: 'perBox' },
  });
  assert.equal(perBox.whitenLayerCount, 2);
  const pbPsd = readBack(perBox.buffer);
  assert.deepEqual(pbPsd.children.map((c) => c.name), ['bg', '框内']);
  const boxGroup = pbPsd.children.find((c) => c.name === '框内');
  assert.deepEqual(boxGroup.children.map((c) => c.name), ['#01', '#02']);
  for (const unit of boxGroup.children) {
    assert.deepEqual(unit.children.map((c) => c.name), [`#${unit.name.slice(1)} 涂白`, expectTextName(unit)]);
    assert.deepEqual(unit.children[1].text.style.fillColor, { r: 255, g: 255, b: 255 });
  }
  // --- S1（无 textColor）→ 沿用全局 textColor #336699；raster 像素为全局色 ---
  const tonePage = makeScreentonePage();
  const toneBuilt = buildPagePsd({
    image: tonePage.image, labels: tonePage.labels, allLabels: tonePage.labels, groupOrder: ['框内'],
    options: { ...baseOptions, whitenLayerMode: 'singleGroup' },
  });
  assert.equal(toneBuilt.overlay.layers[0].experiment, 'ink-only-patch');
  assert.equal(toneBuilt.overlay.layers[0].textColor, undefined);
  const tonePsd = readBack(toneBuilt.buffer);
  assert.deepEqual(textLayers(tonePsd)[0].text.style.fillColor, { r: 51, g: 102, b: 153 }, '未指定逐框颜色时应沿用全局 textColor');
  assert.equal(toneBuilt.textDetails[0].color, '#336699');
  const toneRaw = readPsdRaw(toneBuilt.buffer);
  const trc = rasterColors(toneRaw);
  // 抗锯齿边缘可产生少量近似色；主体（≥80%）必须是全局色（#336699），且不得出现白/黑字
  assert.ok(trc.opaque > 0 && trc.blue >= trc.opaque * 0.8 && trc.white === 0, `S1 raster 应使用全局色：${JSON.stringify(trc)}`);
});

/** 取子组里的文字层名（预期文字层名为译文内容；用于断言子组结构） */
function expectTextName(unit) {
  const t = unit.children.find((c) => c.text);
  assert.ok(t, 'perBox 子组应包含文字层');
  return t.name;
}

test('实验缓存：experimental 进 key；D1/S1 命中复用 textColor/fillMode；hit/miss PSD 逐字节一致', (t) => {
  const cacheDir = tmpDir(t, 'whiten-exp-cache-');
  const { image, labels } = makeDarkPanelsPage();
  const sha = crypto.createHash('sha256').update('synthetic-dark-panels').digest('hex');
  const opts = {
    autoWhiten: true, whitenExperimental: true, whitenLayerMode: 'singleGroup', rasterText: false,
    textColor: '#336699', whitenCacheDir: cacheDir, whitenCacheImageSha256: sha,
  };
  const b1 = buildPagePsd({ image, labels, allLabels: labels, groupOrder: ['框内'], options: opts });
  assert.equal(b1.overlay.whitenCacheHit, false);
  const key = b1.overlay.whitenCacheKey;
  assert.ok(key);
  const b2 = buildPagePsd({ image, labels, allLabels: labels, groupOrder: ['框内'], options: opts });
  assert.equal(b2.overlay.whitenCacheHit, true);
  assert.equal(b2.overlay.whitenCacheKey, key);
  assert.deepEqual(b1.buffer, b2.buffer, '实验缓存命中与现算 PSD 必须逐字节一致');
  const manifest = JSON.parse(fs.readFileSync(path.join(cacheDir, key, 'manifest.json'), 'utf8'));
  assert.equal(manifest.whiten.experimental, true);
  assert.equal(manifest.algorithmVersion, 'whiten-v2-safe.7');
  assert.equal(manifest.boxes.length, 2);
  for (const box of manifest.boxes) {
    assert.equal(box.algorithm, 'text');
    assert.equal(box.experiment, 'dark-bright-erase');
    assert.equal(box.textColor, '#FFFFFF');
    assert.match(box.reason, /^experimental-dark-bright-erase/);
    assert.equal(box.fillMode, 'solid');
  }
  for (const l of manifest.layers) {
    assert.equal(l.experiment, 'dark-bright-erase');
    assert.equal(l.textColor, '#FFFFFF');
  }
  // 缓存命中后文字层仍为白字（loadWhitenCacheForExport 恢复 textColor）
  assert.deepEqual(textLayers(readBack(b2.buffer))[0].text.style.fillColor, { r: 255, g: 255, b: 255 });
  // key：experimental 开关变化 → key 变化
  const imageMeta = { sha256: sha, width: 900, height: 520 };
  const kOff = buildWhitenCachePlan({ image: imageMeta, labels, whiten: { experimental: false }, effPpi: 72 });
  const kOn = buildWhitenCachePlan({ image: imageMeta, labels, whiten: { experimental: true }, effPpi: 72 });
  assert.notEqual(kOff.key, kOn.key);
  assert.equal(kOff.signature.whiten.experimental, false);
  assert.equal(kOn.signature.whiten.experimental, true);
  assert.equal(kOn.key, key, '实验缓存 key 应与导出/API 单点一致');
  // S1 patch 层缓存：命中后保留 fillMode=patch / 纹理像素
  const s1 = makeScreentonePage();
  const s1sha = crypto.createHash('sha256').update('synthetic-screentone').digest('hex');
  const s1opts = {
    autoWhiten: true, whitenExperimental: true, whitenLayerMode: 'singleGroup', rasterText: false,
    textColor: '#336699', whitenCacheDir: cacheDir, whitenCacheImageSha256: s1sha,
  };
  const s1a = buildPagePsd({ image: s1.image, labels: s1.labels, allLabels: s1.labels, groupOrder: ['框内'], options: s1opts });
  assert.equal(s1a.overlay.whitenCacheHit, false);
  const s1b = buildPagePsd({ image: s1.image, labels: s1.labels, allLabels: s1.labels, groupOrder: ['框内'], options: s1opts });
  assert.equal(s1b.overlay.whitenCacheHit, true);
  assert.deepEqual(s1a.buffer, s1b.buffer);
  const s1manifest = JSON.parse(fs.readFileSync(path.join(cacheDir, s1a.overlay.whitenCacheKey, 'manifest.json'), 'utf8'));
  assert.equal(s1manifest.whiten.experimental, true);
  assert.equal(s1manifest.boxes[0].experiment, 'ink-only-patch');
  assert.equal(s1manifest.boxes[0].fillMode, 'patch');
  assert.equal(s1manifest.boxes[0].textColor, undefined);
  assert.equal(s1manifest.layers[0].fillMode, 'patch');
  assert.deepEqual(textLayers(readBack(s1b.buffer))[0].text.style.fillColor, { r: 51, g: 102, b: 153 });
});

// ---------------------------------------------------------------------------
// Round19：solidBg 默认路径 / 网点·透明气泡实验（pattern-bubble-fill）
// ---------------------------------------------------------------------------

test('Round19 纯色底涂白默认路径：solidBg=true 不依赖 experimental；缺省/关闭保持旧行为', () => {
  const { image, labels } = makeDarkPanelsPage();
  const on = runWhiten({ image, labels }, { experimental: false, solidBg: true });
  assert.equal(on.layers.length, 2, 'solidBg=true 且 experimental=false 也应生成 D1 两层');
  for (const l of on.layers) {
    assert.equal(l.experiment, 'dark-bright-erase');
    assert.equal(l.textColor, '#FFFFFF');
    assert.equal(l.fillMode, 'solid');
  }
  assert.equal(on.info.solidBg, true);
  assert.equal(on.info.experimental, false);
  // 显式关闭 → 旧行为（dark-bg skip）
  const off = runWhiten({ image, labels }, { experimental: false, solidBg: false });
  assert.equal(off.layers.length, 0);
  assert.ok(off.skipped.every((s) => s.reason === 'dark-bg'));
  // 引擎默认（不传 solidBg）= 旧行为
  const dflt = runPageWhiten({ image, labels, rangeGroups: ['框内', '框外'], options: { algorithm: 'bubble' } });
  assert.equal(dflt.layers.length, 0);
  assert.equal(dflt.info.solidBg, false);
});

/** 合成闭合网点爆炸泡：白底 + 黑框椭圆 + 灰点(90)内填 + 黑字；返回框线 GT mask。 */
function makeHalftoneBubblePage() {
  const W = 1000, H = 700; const img = makeCanvas(W, H);
  const CX = 500, CY = 350, RX = 160, RY = 110, TH = 7;
  const inEll = (x, y, r) => ((x - CX) / (RX - r)) ** 2 + ((y - CY) / (RY - r)) ** 2 <= 1;
  const frameMask = new Uint8Array(W * H);
  for (let y = 220; y < 480; y += 7) for (let x = 320; x < 680; x += 7) if (inEll(x, y, 12)) fillRect(img, x, y, x + 3, y + 3, 90, 90, 90);
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const d1 = Math.sqrt(((x - CX) / RX) ** 2 + ((y - CY) / RY) ** 2);
    const d2 = Math.sqrt(((x - CX) / (RX - TH)) ** 2 + ((y - CY) / (RY - TH)) ** 2);
    if (d1 <= 1 && d2 >= 1) { fillRect(img, x, y, x + 1, y + 1, 10, 10, 10); frameMask[y * W + x] = 1; }
  }
  for (const [x0, y0, x1, y1] of [[460, 320, 468, 380], [480, 320, 488, 380], [455, 320, 485, 328], [500, 325, 508, 375], [520, 325, 528, 375], [500, 350, 528, 358]]) fillRect(img, x0, y0, x1, y1, 10, 10, 10);
  const poly = [0.45, 0.443, 0.55, 0.443, 0.55, 0.557, 0.45, 0.557];
  return { image: img, frameMask, poly, CX, CY, RX, RY, W, H };
}

test('Round19 网点气泡实验：experimental=true 闭合网点泡整泡白填且保留框线；关→skip；彩色页阶段2', () => {
  const { image, frameMask, poly, CX, CY, RX, RY, W, H } = makeHalftoneBubblePage();
  const labels = [{ i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: 'ひえあっ!!', font: { slid: 's_tone_bubble', rank: 0, position_type: 1, poly } }];
  // 旧行为 / 实验关：SafeBubble 因网点过密失败，不产生层
  const off = runPageWhiten({ image, labels, rangeGroups: ['框内'], options: { algorithm: 'bubble', experimental: false, solidBg: true } });
  assert.equal(off.layers.length, 0);
  // 实验开：整泡白填；实验层独立；框线像素 0 被涂
  const on = runPageWhiten({ image, labels, rangeGroups: ['框内'], options: { algorithm: 'bubble', experimental: true, solidBg: true } });
  assert.equal(on.layers.length, 1, `skipped=${JSON.stringify(on.skipped.map((s) => s.reason))}`);
  const l = on.layers[0];
  assert.equal(l.experiment, 'pattern-bubble-fill');
  assert.equal(l.experimentalKind, 'halftone-bubble');
  assert.equal(l.fillHex, '#ffffff');
  assert.equal(l.algorithm, 'text');
  assert.equal(l.fillMode, 'solid');
  assert.equal(l.textColor, undefined);
  // 框线保留
  let frameMasked = 0, frameTotal = 0;
  for (let i = 0; i < W * H; i++) {
    if (!frameMask[i]) continue; frameTotal++;
    const x = i % W, y = (i - x) / W;
    if (x < l.left || x >= l.right || y < l.top || y >= l.bottom) continue;
    const o = ((y - l.top) * l.imageData.width + (x - l.left)) * 4;
    if (l.imageData.data[o + 3] > 0) frameMasked++;
  }
  assert.ok(frameTotal > 3000);
  assert.equal(frameMasked, 0, '闭合网点泡整泡白填不得涂掉框线');
  // 泡内（含网点/文字）被整片填白（离框线 ≥25px 的内部区域全部 alpha=255）
  let innerTotal = 0, innerFilled = 0;
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    if (((x - CX) / (RX - 25)) ** 2 + ((y - CY) / (RY - 25)) ** 2 > 1) continue;
    innerTotal++;
    const o = ((y - l.top) * l.imageData.width + (x - l.left)) * 4;
    if (l.imageData.data[o + 3] > 0) innerFilled++;
  }
  assert.ok(innerTotal > 5000);
  assert.equal(innerFilled, innerTotal, '泡内网点+文字应整片填白');
  // 原图不变
  assert.equal(image.data[(CY * W + CX) * 4 + 3], 255);
  // 彩色页阶段 2：直接调用 patternBubbleWhiten 应拒绝并给出 colored-page-stage2
  const tint = new Uint8ClampedArray(image.data);
  for (let i = 0; i < W * H; i++) {
    const o = i * 4; const r = tint[o], g = tint[o + 1], b = tint[o + 2];
    if (r === g && g === b) { tint[o] = Math.min(255, Math.round(r * 0.75 + 15)); tint[o + 1] = Math.min(255, Math.round(g * 0.85 + 20)); tint[o + 2] = 255; }
  }
  const pr = patternBubbleWhiten({ width: W, height: H, data: tint }, poly, { positionType: 1 });
  assert.equal(pr.ok, false);
  assert.match(pr.reason, /colored-page-stage2/);
});
