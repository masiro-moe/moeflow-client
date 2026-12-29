/**
 * Round25-B：涂白核心引擎单测（whiten-v2-safe.7；R28 SafeText 浅灰字形/光晕清理）。
 *
 * 覆盖：
 *  - textureAuto：engine 默认 false；true 时 S1 ink-only-patch 自动执行且不依赖 experimental
 *    （experimental 只保留给 pattern-bubble）；POC 合成 ④⑤⑥ 全部 S1 patch、保底纹、无残字/无外圈
 *    （clean GT 量化：diffClean / ringDiff / 残墨 / 底纹 std+gradient 比）；⑦ 黑底白字仍 D1。
 *  - 平涂灰/暗/低彩度纯色自动填充：D1 扩展 solid-bg-fill，背景中位色回填 + 自动 textColor（WCAG）；
 *    黑/灰 70/100/120/160/200、黑字/白字、暖灰、暗蓝；填充≈背景、无旧字残墨；暗纹理/暗彩色纹理/
 *    白字低对比/高饱和纯色拒绝；P8 与真实风险框仍拒绝。
 *  - 自动逐框 textColor：SafeBubble/SafeText/S1/solidFlat/D1；近白底（#eaeaea/#eeeeee/纯白）不写；
 *    纯白气泡与 fill=white 保持全局默认；逐框 textColor 经 psd-builder 流到文字层/raster。
 *  - 真实样本回归：0008 #7 / 0017 #0 D1 白字、0014 #3 S1（mask 4334，Round25 AA 生长）、
 *    0009 #4 / 0104 #0 不变、P8 与 POC 风险框 / p11 / p15 仍拒绝（textureAuto 默认路径 pattern 关）。
 *  - 框外自动注记（autoOutside）：默认 range=['框内'] 下，solidBg||textureAuto 开启时对框外 label
 *    只尝试 D1/平涂/S1（绝不 SafeBubble/SafeText/pattern）→ 0008 #7 D1、0014 #3 S1 自动命中；
 *    框外普通气泡不处理；显式 autoOutside=false / 旧默认（solidBg、textureAuto 全关）范围行为完全复旧。
 *  - 全量扫描（318 页/589 框）为内部评估时的记录。
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { runPageWhiten, WHITEN_VERSION, WHITEN_DEFAULTS } from '../lib/whiten.mjs';
import { autoTextColorForFill, autoTextColorInfo, relativeLuminance } from '../lib/whiten-experimental.mjs';
import { buildPagePsd } from '../lib/psd-builder.mjs';
import { decodeImageBuffer } from '../lib/image.mjs';
import { readBack, readPsdRaw, flattenLayers, textLayers } from './helpers.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const EDGE = path.resolve(HERE, 'fixtures', 'whiten_edge_eval');
const SYN = path.join(EDGE, 'synthetic');
const EVAL = path.join(EDGE, 'eval_samples.json');

const W = 720;
const H = 520;
const ROI = [112 / W, 160 / H, 608 / W, 160 / H, 608 / W, 360 / H, 112 / W, 360 / H];
const FLAT_TEXT = 'テスト文字テスト';

const lum = (r, g, b) => 0.299 * r + 0.587 * g + 0.114 * b;
const hex = (c) => '#' + [c[0], c[1], c[2]].map((v) => v.toString(16).padStart(2, '0')).join('');

function makeCanvas(w, h, bg) {
  const data = new Uint8ClampedArray(w * h * 4);
  for (let i = 0; i < w * h; i++) { data[i * 4] = bg[0]; data[i * 4 + 1] = bg[1]; data[i * 4 + 2] = bg[2]; data[i * 4 + 3] = 255; }
  return { width: w, height: h, data };
}
function fillRect(img, x0, y0, x1, y1, c) {
  for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) {
    const o = (y * img.width + x) * 4; img.data[o] = c[0]; img.data[o + 1] = c[1]; img.data[o + 2] = c[2]; img.data[o + 3] = 255;
  }
}
/** H 形字形（2 竖 + 1 横，面积 1200px；与 whiten-experimental.test.mjs 同口径）。 */
function drawH(img, cx, cy, c) {
  fillRect(img, cx - 22, cy - 24, cx - 12, cy + 24, c);
  fillRect(img, cx + 12, cy - 24, cx + 22, cy + 24, c);
  fillRect(img, cx - 22, cy - 5, cx + 22, cy + 5, c);
}
/** 平涂页：可选 texture(fillRect) 先画纹理，再画 8 个 H 字形（保证字形在上层）。 */
function makeFlatPage({ bg, textColor, texture = null, centers = [140, 190, 240, 290, 340, 390, 440, 490] }) {
  const image = makeCanvas(W, H, bg);
  if (texture) texture(image);
  for (const cx of centers) drawH(image, cx, 260, textColor);
  return image;
}
function flatLabel(contents = FLAT_TEXT) {
  return { i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents, font: { poly: ROI, slid: 's_r25', rank: 0, position_type: 1 } };
}
function runFlat(image, options = {}, contents = FLAT_TEXT) {
  return runPageWhiten({
    image, labels: [flatLabel(contents)], rangeGroups: ['框内'],
    options: { algorithm: 'bubble', solidBg: true, experimental: false, textureAuto: false, ...options },
  });
}
function composite(image, layers) {
  const final = new Uint8ClampedArray(image.data);
  for (const l of layers) {
    for (let y = 0; y < l.imageData.height; y++) for (let x = 0; x < l.imageData.width; x++) {
      const so = (y * l.imageData.width + x) * 4;
      if (!l.imageData.data[so + 3]) continue;
      const di = ((l.top + y) * image.width + (l.left + x)) * 4;
      final[di] = l.imageData.data[so]; final[di + 1] = l.imageData.data[so + 1]; final[di + 2] = l.imageData.data[so + 2]; final[di + 3] = 255;
    }
  }
  return final;
}
function roiBBox(image) {
  const r = typeof ROI[0] === 'number' ? ROI : null;
  const xs = [r[0], r[2], r[4], r[6]].map((v) => Math.round(v * image.width));
  const ys = [r[1], r[3], r[5], r[7]].map((v) => Math.round(v * image.height));
  return { x0: Math.min(...xs), y0: Math.min(...ys), x1: Math.max(...xs), y1: Math.max(...ys) };
}
/** 平涂层校验：填充层纯色=fillHex、ROI 内最终像素≈背景（无残字/无旧墨）、原图未被修改。 */
function assertFlatClean(res, image, beforeSha, textColor, expected) {
  assert.equal(crypto.createHash('sha256').update(image.data).digest('hex'), beforeSha, 'runPageWhiten 不得修改输入原图');
  const layer = res.layers[0];
  assert.equal(layer.fillHex, expected.fillHex, `fillHex 应≈背景色（实际 ${layer.fillHex}）`);
  assert.equal(layer.fillMode, 'solid');
  assert.equal(layer.textColor, expected.textColor, `textColor 应由 WCAG 对比度决定（实际 ${layer.textColor}）`);
  assert.ok(layer.coverage === null || layer.coverage >= 0.95, `coverage=${layer.coverage}`);
  // 层像素必须全部是同一种填充色（solid），且不含旧字墨色
  const [fr, fg, fb] = [1, 3, 5].map((i) => parseInt(layer.fillHex.slice(i, i + 2), 16));
  let other = 0, n = 0;
  for (let i = 0; i < layer.imageData.data.length; i += 4) {
    if (layer.imageData.data[i + 3] === 0) continue;
    n++;
    if (layer.imageData.data[i] !== fr || layer.imageData.data[i + 1] !== fg || layer.imageData.data[i + 2] !== fb) other++;
  }
  assert.ok(n > 0 && other === 0, `solid 层应全部为填充色（other=${other}/${n}）`);
  // ROI 内最终像素：应为背景/填充色（旧字完全消失；纯平涂合成页无其它结构）
  const final = composite(image, res.layers);
  const bb = roiBBox(image);
  let bad = 0, oldText = 0;
  for (let y = bb.y0; y < bb.y1; y++) for (let x = bb.x0; x < bb.x1; x++) {
    const o = (y * image.width + x) * 4;
    const d = Math.max(Math.abs(final[o] - expected.fill[0]), Math.abs(final[o + 1] - expected.fill[1]), Math.abs(final[o + 2] - expected.fill[2]));
    if (d > 24) bad++;
    if (image.data[o] === textColor[0] && image.data[o + 1] === textColor[1] && image.data[o + 2] === textColor[2]) oldText++;
  }
  assert.equal(bad, 0, `ROI 内不应有旧字/残墨/外圈残留（bad=${bad}px）`);
  assert.ok(oldText > 5000, '测试样本应确有旧字（校验口径）');
}

// ---------------------------------------------------------------------------
// 1) textureAuto 契约 + POC 合成 ④⑤⑥ / ⑦ / 负例
// ---------------------------------------------------------------------------

test('Round25 契约：textureAuto 默认 false；为 true 时 S1 独立于 experimental 生效（experimental 只留 pattern）', () => {
  assert.equal(WHITEN_VERSION, 'whiten-v2-safe.7');
  assert.equal(WHITEN_DEFAULTS.textureAuto, false, 'engine 默认 textureAuto=false（调用方默认 true）');
  assert.equal(WHITEN_DEFAULTS.experimental, false);
  assert.equal(WHITEN_DEFAULTS.solidBg, false);
  const file = path.join(SYN, 'synth_tone_blacktext.png');
  if (!fs.existsSync(file)) return;
  const image = decodeImageBuffer(fs.readFileSync(file), 'synth_tone_blacktext.png');
  const label = { i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: '網点の吹き出しテスト文字', font: { poly: ROI, slid: 's_tone', rank: 0, position_type: 1 } };
  const run = (options) => runPageWhiten({
    image, labels: [label], rangeGroups: ['框内'],
    options: { algorithm: 'bubble', solidBg: true, experimental: false, textureAuto: false, ...options },
  });
  // 旧默认（都不开）：SafeText 回退（生产旧行为），不是 S1
  const off = run({});
  assert.equal(off.layers.length, 1);
  assert.equal(off.layers[0].experiment, undefined);
  assert.equal(off.layers[0].algorithm, 'text');
  assert.equal(off.layers[0].fallback, 'text');
  assert.equal(off.info.textureAuto, false);
  assert.equal(off.info.experimental, false);
  // textureAuto=true & experimental=false：S1 独立生效
  const auto = run({ textureAuto: true });
  assert.equal(auto.layers.length, 1);
  assert.equal(auto.layers[0].experiment, 'ink-only-patch');
  assert.equal(auto.layers[0].experimentalKind, 'screentone');
  assert.equal(auto.layers[0].fillMode, 'patch');
  assert.equal(auto.layers[0].texturePreserved, true);
  assert.equal(auto.info.textureAuto, true);
  assert.equal(auto.info.experimental, false);
  assert.equal(auto.info.patternBubbles, false);
  // 旧 experimental=true 仍兼容启用 S1（textureAuto=false）
  const legacy = run({ experimental: true });
  assert.equal(legacy.layers[0].experiment, 'ink-only-patch');
  assert.equal(legacy.layers[0].maskPx, auto.layers[0].maskPx);
  assert.equal(legacy.info.textureAuto, false);
  // experimental=true + textureAuto=true：S1 结果一致（experimental 不再影响 S1）
  const both = run({ experimental: true, textureAuto: true });
  assert.equal(both.layers[0].experiment, 'ink-only-patch');
  assert.equal(both.layers[0].maskPx, auto.layers[0].maskPx);
  assert.equal(both.layers[0].fillHex, auto.layers[0].fillHex);
});

/** clean GT 量化：diffClean / 外圈 ringDiff / 残墨（final<70 且 clean>140）/ 底纹 std+gradient 比。 */
function cleanMetrics(res, image, clean, gtText, gtAny) {
  const final = composite(image, res.layers);
  const w = image.width, h = image.height;
  const lumOf = (d, o) => lum(d[o], d[o + 1], d[o + 2]);
  const inRing = (i, dy, dx) => {
    const x = i % w, y = (i - x) / w;
    if (!gtText[i]) return false;
    for (let yy = -3; yy <= 3; yy++) for (let xx = -3; xx <= 3; xx++) {
      const nx = x + xx, ny = y + yy; if (nx < 0 || ny < 0 || nx >= w || ny >= h) continue;
      if (!gtText[ny * w + nx]) return true;
    }
    return false;
  };
  // ring = GT 3px 膨胀内、非 GT 文本核心
  const dil = dilate(gtText, w, h, 3);
  let diffClean = 0, ringDiff = 0, outsideDiff = 0, residInkCore = 0, residInkRing = 0, darkCore = 0;
  let coreN = 0, coreLumF = 0, coreLumC = 0, coreSqF = 0, coreSqC = 0;
  let gradF = 0, gradC = 0;
  for (let i = 0; i < w * h; i++) {
    const o = i * 4;
    const fr = final[o], fg = final[o + 1], fb = final[o + 2];
    const cr = clean.data[o], cg = clean.data[o + 1], cb = clean.data[o + 2];
    const fl = lum(fr, fg, fb), cl = lum(cr, cg, cb);
    const dmax = Math.max(Math.abs(fr - cr), Math.abs(fg - cg), Math.abs(fb - cb));
    if (dmax > 20) diffClean++;
    if (gtText[i]) {
      coreN++; coreLumF += fl; coreLumC += cl; coreSqF += fl * fl; coreSqC += cl * cl;
      if (fl < 110) darkCore++;
      if (fl < 70 && cl > 140) residInkCore++;
    } else if (dil[i]) {
      if (dmax > 20) ringDiff++;
      if (fl < 70 && cl > 140) residInkRing++;
    } else if (dmax > 20) outsideDiff++;
    if (gtText[i] && gtText[i + 1] && gtText[i + w]) {
      const fl1 = lumOf(final, (i + 1) * 4), fl2 = lumOf(final, (i + w) * 4);
      const cl1 = lumOf(clean.data, (i + 1) * 4), cl2 = lumOf(clean.data, (i + w) * 4);
      gradF += Math.abs(fl - fl1) + Math.abs(fl - fl2);
      gradC += Math.abs(cl - cl1) + Math.abs(cl - cl2);
    }
  }
  const meanF = coreLumF / Math.max(1, coreN), meanC = coreLumC / Math.max(1, coreN);
  const stdF = Math.sqrt(Math.max(0, coreSqF / Math.max(1, coreN) - meanF * meanF));
  const stdC = Math.sqrt(Math.max(0, coreSqC / Math.max(1, coreN) - meanC * meanC));
  return {
    diffClean, ringDiff, outsideDiff, residInkCore, residInkRing, darkCore,
    coreStdRatio: stdF / Math.max(1e-6, stdC), gradRatio: gradF / Math.max(1e-6, gradC),
    coreMeanFinal: meanF, coreMeanClean: meanC,
  };
}
function dilate(mask, w, h, steps) {
  let cur = Uint8Array.from(mask);
  for (let s = 0; s < steps; s++) {
    const nx = new Uint8Array(cur);
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      if (!cur[y * w + x]) continue;
      for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
        const xx = x + dx, yy = y + dy; if (xx < 0 || yy < 0 || xx >= w || yy >= h) continue;
        nx[yy * w + xx] = 1;
      }
    }
    cur = nx;
  }
  return cur;
}
function loadGt(name, suffix) {
  const p = path.join(SYN, name + '_gt_' + suffix + '.png');
  if (!fs.existsSync(p)) return null;
  const im = decodeImageBuffer(fs.readFileSync(p), name);
  const m = new Uint8Array(im.width * im.height);
  for (let i = 0; i < m.length; i++) { const o = i * 4; if (im.data[o + 3] > 0 && (im.data[o] + im.data[o + 1] + im.data[o + 2]) > 0) m[i] = 1; }
  return m;
}

test('textureAuto POC ④⑤⑥：全部 S1 ink-only-patch、patch 保底纹、无残字/无外圈（clean GT 量化）', (t) => {
  const cases = [
    { name: 'synth_tone_blacktext', kind: 'screentone', maskPx: 13437, fillHex: '#eeeeee', textColor: undefined, diffClean: 360, ringDiff: 130, stdMin: 0.98, gradMin: 0.98, gradMax: 1.02 },
    { name: 'synth_tone_dense_blacktext', kind: 'screentone', maskPx: 13814, fillHex: '#e4e4e4', textColor: undefined, diffClean: 680, ringDiff: 270, stdMin: 0.97, gradMin: 0.97, gradMax: 1.03 },
    { name: 'synth_translucent_blacktext', kind: 'translucent', maskPx: 12090, fillHex: null, textColor: '#000000', diffClean: 0, ringDiff: 0, stdMin: 0.95, gradMin: 0.95, gradMax: 1.25 },
  ];
  for (const c of cases) {
    const file = path.join(SYN, c.name + '.png');
    const cleanFile = path.join(SYN, c.name + '_clean.png');
    if (!fs.existsSync(file) || !fs.existsSync(cleanFile)) { t.skip(`POC 资源不存在：${c.name}`); return; }
    const image = decodeImageBuffer(fs.readFileSync(file), c.name + '.png');
    const clean = decodeImageBuffer(fs.readFileSync(cleanFile), 'clean');
    const gtText = loadGt(c.name, 'text');
    const imageSha = crypto.createHash('sha256').update(image.data).digest('hex');
    const res = runFlat(image, { textureAuto: true }, '網点の吹き出しテスト文字');
    assert.equal(res.layers.length, 1, `${c.name} 应生成 1 层`);
    const l = res.layers[0];
    assert.equal(l.experiment, 'ink-only-patch', `${c.name} 应为 S1`);
    assert.equal(l.experimentalKind, c.kind);
    assert.equal(l.fillMode, 'patch');
    assert.equal(l.texturePreserved, true);
    assert.equal(l.maskPx, c.maskPx, `${c.name} maskPx`);
    if (c.fillHex) assert.equal(l.fillHex, c.fillHex, `${c.name} fillHex`);
    else assert.match(l.fillHex, /^#d[0-9a-f]{5}$/, `${c.name} fillHex 应为 patch 实际代表色：${l.fillHex}`);
    assert.equal(l.textColor, c.textColor, `${c.name} textColor（近白底不写，非近白彩色底写黑）`);
    // patch 层不得残留旧黑字：无 <70 亮度像素；tone 应同时含底与网点（颜色数 ≥2）
    let darkInk = 0; const colors = new Set();
    for (let i = 0; i < l.imageData.data.length; i += 4) {
      if (l.imageData.data[i + 3] === 0) continue;
      const r = l.imageData.data[i], g = l.imageData.data[i + 1], b = l.imageData.data[i + 2];
      if (lum(r, g, b) < 70) darkInk++;
      colors.add(`${r},${g},${b}`);
    }
    assert.equal(darkInk, 0, `${c.name} patch 层不应残留旧字墨（lum<70）`);
    if (c.kind === 'screentone') assert.ok(colors.size >= 2, `${c.name} patch 层应保留网点纹理（颜色数 ${colors.size}）`);
    // clean GT 量化
    const m = cleanMetrics(res, image, clean, gtText, null);
    assert.equal(m.residInkCore, 0, `${c.name} 残墨（core）=0（实际 ${m.residInkCore}）`);
    assert.equal(m.residInkRing, 0, `${c.name} 外圈残墨=0（实际 ${m.residInkRing}）`);
    assert.ok(m.diffClean <= c.diffClean, `${c.name} diffClean=${m.diffClean} > ${c.diffClean}`);
    assert.ok(m.ringDiff <= c.ringDiff, `${c.name} ringDiff=${m.ringDiff} > ${c.ringDiff}（外圈残留）`);
    assert.ok(m.outsideDiff <= 8, `${c.name} 3px 外差异=${m.outsideDiff} > 8`);
    assert.ok(m.coreStdRatio >= c.stdMin, `${c.name} 底纹 std 比=${m.coreStdRatio.toFixed(3)} < ${c.stdMin}`);
    assert.ok(m.gradRatio >= c.gradMin && m.gradRatio <= c.gradMax, `${c.name} 底纹 gradient 比=${m.gradRatio.toFixed(3)} 超出 [${c.gradMin},${c.gradMax}]`);
    assert.equal(crypto.createHash('sha256').update(image.data).digest('hex'), imageSha, `${c.name} 原图不得被修改`);
  }
});

test('textureAuto POC ⑦ 黑底白字仍 D1（clean GT diff=0，textColor #FFFFFF）；白字网点/暗纹理/半透明仍拒绝', (t) => {
  const file = path.join(SYN, 'synth_black_whitetext.png');
  const cleanFile = path.join(SYN, 'synth_black_whitetext_clean.png');
  if (!fs.existsSync(file) || !fs.existsSync(cleanFile)) { t.skip('POC 资源不存在'); return; }
  const image = decodeImageBuffer(fs.readFileSync(file), 'synth_black_whitetext.png');
  const clean = decodeImageBuffer(fs.readFileSync(cleanFile), 'clean');
  const gtText = loadGt('synth_black_whitetext', 'text');
  const res = runFlat(image, { textureAuto: true }, '白字テスト');
  assert.equal(res.layers.length, 1);
  const l = res.layers[0];
  assert.equal(l.experiment, 'dark-bright-erase');
  assert.equal(l.experimentalKind, 'dark-bg-white-text');
  assert.equal(l.textColor, '#FFFFFF');
  assert.equal(l.fillHex, '#020202');
  assert.equal(l.fillMode, 'solid');
  assert.equal(l.maskPx, 14525);
  const m = cleanMetrics(res, image, clean, gtText, null);
  assert.equal(m.diffClean, 0, 'D1 黑底白字应完全干净（diffClean=0）');
  assert.equal(m.residInkCore, 0);
  assert.equal(m.residInkRing, 0);
  assert.equal(m.outsideDiff, 0);
  // 白字负例：网点/暗纹理/半透明底白字全部拒绝（D1/S1/flat 均不接）
  for (const name of ['synth_tone_whitetext', 'synth_black_tone_whitetext', 'synth_translucent_whitetext']) {
    const f = path.join(SYN, name + '.png');
    if (!fs.existsSync(f)) continue;
    const img = decodeImageBuffer(fs.readFileSync(f), name + '.png');
    for (const opts of [{ textureAuto: true }, { textureAuto: true, experimental: true }]) {
      const r = runFlat(img, opts, '白字テスト');
      assert.equal(r.layers.length, 0, `${name} 不应被接受（opts=${JSON.stringify(opts)}）`);
      assert.match(r.skipped[0].reason, /^dark-bg-(textured|colored)$/, `${name} 应保持暗纹理/暗彩色拒绝原因`);
    }
  }
});

// ---------------------------------------------------------------------------
// 2) 平涂灰/暗/纯色自动填充 + 自动文字色
// ---------------------------------------------------------------------------

test('自动文字色：WCAG 对比度选择白/黑；近白底（≥0.75 相对亮度）返回 null（沿用全局默认）', () => {
  const expect = (bg, color, relLum) => {
    const info = autoTextColorInfo(bg);
    assert.ok(info, `autoTextColorInfo(${JSON.stringify(bg)})`);
    assert.equal(info.textColor, color, `bg ${bg.join(',')} → ${color}`);
    assert.ok(Math.abs(info.relLum - relLum) < 0.003, `relLum ${info.relLum} vs ${relLum}`);
  };
  expect([70, 70, 70], '#FFFFFF', 0.061);
  expect([100, 100, 100], '#FFFFFF', 0.127);
  expect([120, 120, 120], '#000000', 0.188); // WCAG：黑 4.76:1 > 白 4.42:1
  expect([160, 160, 160], '#000000', 0.352);
  expect([200, 200, 200], '#000000', 0.578);
  expect([30, 50, 90], '#FFFFFF', 0.033);
  expect([130, 120, 110], '#000000', 0.193);
  expect([238, 238, 238], null, 0.855); // #eeeeee 近白 → 不写
  expect([234, 234, 234], null, 0.823); // #eaeaea 真实 0014 S1 近白 → 不写
  expect([255, 255, 255], null, 1);
  assert.equal(autoTextColorForFill('#ffffff'), null);
  assert.equal(autoTextColorForFill('#000000'), '#FFFFFF');
  assert.equal(autoTextColorForFill('#787878'), '#000000');
  assert.equal(autoTextColorForFill('oops'), null);
  assert.equal(autoTextColorForFill(null), null);
  assert.ok(Math.abs(relativeLuminance('#787878') - 0.1878) < 0.001);
  const i120 = autoTextColorInfo([120, 120, 120]);
  assert.ok(i120.contrastBlack > i120.contrastWhite && i120.contrastBlack >= 4.5, 'bg120 应取黑字（AA 4.76:1）');
});

test('平涂灰/暗/纯色自动填充：背景中位色回填、无残墨、textColor 正确；白字低对比/高饱和/暗纹理/彩色纹理拒绝', () => {
  const cases = [
    // bg, 旧字色, 期望 experiment, 期望 fillHex, 期望 textColor
    [[4, 4, 4], [255, 255, 255], 'dark-bright-erase', '#040404', '#FFFFFF'],
    [[70, 70, 70], [255, 255, 255], 'solid-bg-fill', '#464646', '#FFFFFF'],
    [[100, 100, 100], [255, 255, 255], 'solid-bg-fill', '#646464', '#FFFFFF'],
    [[120, 120, 120], [255, 255, 255], 'solid-bg-fill', '#787878', '#000000'],
    [[120, 120, 120], [0, 0, 0], 'solid-bg-fill', '#787878', '#000000'],
    [[160, 160, 160], [255, 255, 255], 'solid-bg-fill', '#a0a0a0', '#000000'],
    [[200, 200, 200], [0, 0, 0], 'solid-bg-fill', '#c8c8c8', '#000000'],
    [[130, 120, 110], [0, 0, 0], 'solid-bg-fill', '#82786e', '#000000'],
    [[30, 50, 90], [255, 255, 255], 'solid-bg-fill', '#1e325a', '#FFFFFF'],
  ];
  for (const [bg, tc, exp, fillHex, textColor] of cases) {
    const image = makeFlatPage({ bg, textColor: tc });
    const sha = crypto.createHash('sha256').update(image.data).digest('hex');
    const res = runFlat(image);
    assert.equal(res.layers.length, 1, `bg ${bg} 应接受 1 层（skip=${JSON.stringify(res.skipped.map((s) => s.reason))}）`);
    const l = res.layers[0];
    assert.equal(l.experiment, exp, `bg ${bg}`);
    assert.equal(l.experimentalKind, exp === 'solid-bg-fill' ? 'flat-bg-auto-text' : 'dark-bg-white-text');
    assert.equal(l.algorithm, 'text');
    assert.equal(l.fallback, null);
    assert.match(l.reason, exp === 'solid-bg-fill' ? /^experimental-solid-bg-fill/ : /^experimental-dark-bright-erase/);
    assert.equal(l.texturePreserved, false);
    assertFlatClean(res, image, sha, tc, { fillHex, textColor, fill: bg });
    const info = res.info.layers[0];
    assert.equal(info.textColor, textColor);
    assert.equal(info.fillMode, 'solid');
    assert.equal(info.experiment, exp);
  }
  // 白字在浅灰 200 上对比不足（diff 55 < 80）→ 无字形，不接；不误填
  {
    const image = makeFlatPage({ bg: [200, 200, 200], textColor: [255, 255, 255] });
    const r = runFlat(image);
    assert.equal(r.layers.length, 0);
    assert.match(r.skipped[0].reason, /flat-bg-no-glyphs/);
    assert.equal(r.layers.length, 0, '低对比白字不得被当旧字擦除');
  }
  // 高饱和纯色平涂（红 chroma 170 > 72）→ 拒绝（不接彩色画面/封面）
  {
    const r = runFlat(makeFlatPage({ bg: [200, 30, 30], textColor: [255, 255, 255] }));
    assert.equal(r.layers.length, 0);
    assert.equal(r.skipped[0].reason, 'not-dark-flat-bg');
  }
  // 暗纹理（亮条纹 60 on bg 4，先纹后字）→ D1 拒绝 dark-bg-textured；平涂路径不接手
  {
    const image = makeFlatPage({
      bg: [4, 4, 4], textColor: [255, 255, 255],
      texture: (img) => { for (let y = 160; y < 360; y += 6) fillRect(img, 112, y, 608, y + 2, [60, 60, 60]); },
    });
    const r = runFlat(image);
    assert.equal(r.layers.length, 0, '暗纹理不应被自动填充');
    assert.equal(r.skipped[0].reason, 'dark-bg-textured');
  }
  // 暗棋盘纹理 40 on bg 4 → dark-bg-textured
  {
    const image = makeFlatPage({
      bg: [4, 4, 4], textColor: [255, 255, 255],
      texture: (img) => { for (let y = 160; y < 360; y += 8) for (let x = 112; x < 608; x += 8) fillRect(img, x, y, x + 4, y + 4, [40, 40, 40]); },
    });
    const r = runFlat(image);
    assert.equal(r.layers.length, 0);
    assert.equal(r.skipped[0].reason, 'dark-bg-textured');
  }
  // 暗彩色纹理（暗蓝底 + 条纹）→ 拒绝；不得当平涂蓝色填充
  {
    const image = makeFlatPage({
      bg: [30, 50, 90], textColor: [255, 255, 255],
      texture: (img) => { for (let y = 160; y < 360; y += 6) fillRect(img, 112, y, 608, y + 2, [70, 90, 130]); },
    });
    const r = runFlat(image);
    assert.equal(r.layers.length, 0, '暗彩色纹理不应被自动填充');
    assert.equal(r.skipped[0].reason, 'not-dark-flat-bg');
  }
  // 浅灰格子纹理：平涂路径拒绝（不整片填平），textureAuto 下由 S1 patch 保纹擦字
  {
    const image = makeFlatPage({
      bg: [200, 200, 200], textColor: [0, 0, 0],
      texture: (img) => { for (let y = 160; y < 360; y += 8) for (let x = 112; x < 608; x += 8) fillRect(img, x, y, x + 4, y + 4, [150, 150, 150]); },
    });
    const r = runFlat(image, { textureAuto: true });
    assert.equal(r.layers.length, 1);
    const l = r.layers[0];
    assert.equal(l.experiment, 'ink-only-patch', '纹理底不能走 flat solid，应走 S1 patch 保纹');
    assert.equal(l.fillMode, 'patch');
    assert.equal(l.textColor, '#000000', 'S1 非近白底自动黑字');
    let darkInk = 0; const colors = new Set();
    for (let i = 0; i < l.imageData.data.length; i += 4) {
      if (l.imageData.data[i + 3] === 0) continue;
      const rr = l.imageData.data[i], gg = l.imageData.data[i + 1], bb = l.imageData.data[i + 2];
      if (lum(rr, gg, bb) < 70) darkInk++;
      colors.add(`${rr},${gg},${bb}`);
    }
    assert.equal(darkInk, 0, 'S1 patch 后不应残留旧黑字');
    assert.ok(colors.size >= 2, 'S1 patch 应保留格子纹理（多色）');
  }
});

// ---------------------------------------------------------------------------
// 3) 已接受非白平涂层自动 textColor：SafeBubble / SafeText / fill=white / 纯白
// ---------------------------------------------------------------------------

const BW = 900, BH = 700, BCX = 450, BCY = 350, BRX = 210, BRY = 140, BTHICK = 6;
const BPOLY = [0.28, 0.28, 0.72, 0.28, 0.72, 0.72, 0.28, 0.72];
/** 白页 + 黑描边椭圆气泡 + 内部底色 bg + 6 个深色字形块（与 whiten.test.mjs 同构）。 */
function makeBubblePage(bg) {
  const data = new Uint8ClampedArray(BW * BH * 4);
  for (let i = 0; i < BW * BH; i++) { data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255; }
  const inside = (x, y) => ((x - BCX) / BRX) ** 2 + ((y - BCY) / BRY) ** 2 <= 1;
  const onOutline = (x, y) => {
    const d1 = Math.sqrt(((x - BCX) / BRX) ** 2 + ((y - BCY) / BRY) ** 2);
    const d2 = Math.sqrt(((x - BCX) / (BRX - BTHICK)) ** 2 + ((y - BCY) / (BRY - BTHICK)) ** 2);
    return d1 <= 1 && d2 >= 1;
  };
  for (let y = 0; y < BH; y++) for (let x = 0; x < BW; x++) {
    const o = (y * BW + x) * 4;
    if (inside(x, y) && !onOutline(x, y)) { data[o] = bg; data[o + 1] = bg; data[o + 2] = bg; }
    if (onOutline(x, y)) { data[o] = 0; data[o + 1] = 0; data[o + 2] = 0; }
  }
  const glyphs = [[410, 310, 26, 34], [410, 350, 26, 10], [410, 366, 26, 10], [450, 310, 26, 34], [450, 350, 26, 10], [450, 366, 26, 10]];
  for (const [gx, gy, gw, gh] of glyphs) for (let y = gy; y < gy + gh; y++) for (let x = gx; x < gx + gw; x++) {
    const o = (y * BW + x) * 4; data[o] = 0; data[o + 1] = 0; data[o + 2] = 0;
  }
  return { width: BW, height: BH, data };
}
function bubbleLabel() {
  return { pos: 1, i: 1, x: 0.45, y: 0.42, group: '框内', contents: '测试译文', font: { poly: BPOLY, box: [0.28, 0.28, 0.72, 0.72] } };
}

test('已接受非白平涂层自动 textColor：灰气泡 SafeBubble→#000000；纯白/ fill=white 保持不写；SafeText 灰底→#000000', () => {
  // 纯白气泡：不写 textColor（沿用全局默认）
  const white = makeBubblePage(255);
  const rw = runPageWhiten({ image: white, labels: [bubbleLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(rw.layers.length, 1);
  assert.equal(rw.layers[0].algorithm, 'bubble');
  assert.equal(rw.layers[0].fillHex, '#ffffff');
  assert.equal(rw.layers[0].textColor, undefined, '纯白气泡不得写 textColor');
  // 非白灰气泡（SafeBubble 接受）：自动黑字
  const gray = makeBubblePage(200);
  const rg = runPageWhiten({ image: gray, labels: [bubbleLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble' } });
  assert.equal(rg.layers.length, 1);
  assert.equal(rg.layers[0].algorithm, 'bubble');
  assert.equal(rg.layers[0].fillHex, '#c8c8c8');
  assert.equal(rg.layers[0].textColor, '#000000');
  assert.equal(rg.info.layers[0].textColor, '#000000');
  // fill=white：实际层为纯白 → 不写 textColor（即使原底色是灰）
  const rfw = runPageWhiten({ image: gray, labels: [bubbleLabel()], rangeGroups: ['框内'], options: { algorithm: 'bubble', fill: 'white' } });
  assert.equal(rfw.layers.length, 1);
  assert.equal(rfw.layers[0].fillHex, '#ffffff');
  assert.equal(rfw.layers[0].textColor, undefined, 'fill=white 的实际填充是纯白 → 不覆盖全局文字色');
  // SafeText 回退接受（关 flat/S1）：灰底 200 自动黑字
  const flatGray = makeFlatPage({ bg: [200, 200, 200], textColor: [0, 0, 0] });
  const rst = runFlat(flatGray, { solidBg: false });
  assert.equal(rst.layers.length, 1);
  assert.equal(rst.layers[0].algorithm, 'text');
  assert.equal(rst.layers[0].fallback, 'text');
  assert.equal(rst.layers[0].fillHex, '#c8c8c8');
  assert.equal(rst.layers[0].textColor, '#000000', 'SafeText 接受的非白平涂层应自动写逐框文字色');
});

test('逐框 textColor 经 psd-builder 流到文字层：深蓝平涂白字 → 白字覆盖全局 #336699；raster 白；原图/涂白层独立', () => {
  const image = makeFlatPage({ bg: [30, 50, 90], textColor: [255, 255, 255] });
  const labels = [flatLabel()];
  const built = buildPagePsd({
    image, labels, allLabels: labels, groupOrder: ['框内'],
    options: {
      autoWhiten: true, whitenLayerMode: 'singleGroup', rasterText: true, textColor: '#336699',
      font: 'Microsoft YaHei', fontSize: 24,
    },
  });
  assert.equal(built.whitenLayerCount, 1);
  assert.equal(built.overlay.layers.length, 1);
  const ov = built.overlay.layers[0];
  assert.equal(ov.experiment, 'solid-bg-fill');
  assert.equal(ov.experimentalKind, 'flat-bg-auto-text');
  assert.equal(ov.textColor, '#FFFFFF');
  assert.equal(ov.fill, '#1e325a', 'overlay.layers[].fill 为填充色 hex');
  assert.equal(ov.fillMode, 'solid');
  assert.equal(built.textDetails.length, 1);
  assert.equal(built.textDetails[0].color, '#FFFFFF', '逐框 textColor 应覆盖全局 #336699');
  const psd = readBack(built.buffer);
  for (const t of textLayers(psd)) {
    assert.deepEqual(t.text.style.fillColor, { r: 255, g: 255, b: 255 }, '深蓝平涂白字框文字层必须为白字');
  }
  // raster 不透明像素全白（AA 边按 alpha 混合，不做颜色断言）
  const raw = readPsdRaw(built.buffer);
  let opaque = 0, whitePx = 0, other = 0;
  for (const { layer } of flattenLayers(raw)) {
    if (!layer.text || !layer.imageData) continue;
    const d = layer.imageData;
    for (let i = 0; i < d.data.length; i += 4) {
      if (d.data[i + 3] < 250) continue;
      opaque++;
      const r = d.data[i], g = d.data[i + 1], b = d.data[i + 2];
      if (r >= 250 && g >= 250 && b >= 250) whitePx++; else other++;
    }
  }
  assert.ok(opaque > 0 && whitePx === opaque && other === 0, `raster 像素应全白：opaque=${opaque} white=${whitePx} other=${other}`);
  // 原图 bg 层保留旧白字；涂白层为蓝色底
  const bgLayer = flattenLayers(raw).find((x) => x.layer.name === 'bg')?.layer || null;
  assert.ok(bgLayer && bgLayer.imageData, 'bg 层应存在');
  const bgPix = ((260 - 0) * bgLayer.imageData.width + 140) * 4;
  assert.equal(bgLayer.imageData.data[bgPix], 255, '原图 bg 层不应被覆盖（旧白字仍在）');
  const wLayer = flattenLayers(raw).find((x) => x.layer.name === '#01 涂白')?.layer || null;
  assert.ok(wLayer && wLayer.imageData, '涂白层应存在');
  const wx = 140 - wLayer.left, wy = 260 - wLayer.top;
  const wo = (wy * wLayer.imageData.width + wx) * 4;
  const wp = [wLayer.imageData.data[wo], wLayer.imageData.data[wo + 1], wLayer.imageData.data[wo + 2], wLayer.imageData.data[wo + 3]];
  assert.ok(wp[3] === 255 && wp[0] === 30 && wp[1] === 50 && wp[2] === 90, `涂白层应为深蓝底，实际 ${wp}`);
});

// ---------------------------------------------------------------------------
// 4) 真实样本回归（POC 样本存在才跑）
// ---------------------------------------------------------------------------

test('真实样例（textureAuto 默认路径）：0008#7/0017#0 D1 白字；0014#3 S1；0009#4/0104#0 不变；P8/风险框/p11/p15 仍拒绝', (t) => {
  if (!fs.existsSync(EVAL)) { t.skip('POC 样本不存在（eval_samples.json）'); return; }
  const pages = JSON.parse(fs.readFileSync(EVAL, 'utf8')).pages;
  const runBox = (book, pageName, box, overrides = {}) => {
    const p = pages.find((x) => x.book === book && x.page === pageName);
    if (!p) return null;
    const s = p.sources.find((x) => x.rank === box);
    if (!s) return null;
    const image = decodeImageBuffer(fs.readFileSync(p.image), p.image);
    const sha = crypto.createHash('sha256').update(image.data).digest('hex');
    const res = runPageWhiten({
      image,
      labels: [{
        i: s.rank + 1, pos: s.rank + 1, x: s.x, y: s.y, group: s.position_type === 2 ? '框外' : '框内',
        contents: s.content || '', font: { slid: s.slid, poly: s.vertices, rank: s.rank, position_type: s.position_type },
      }],
      rangeGroups: ['框内', '框外'],
      options: { algorithm: 'bubble', experimental: false, solidBg: true, textureAuto: true, ...overrides },
    });
    return { res, image, sha };
  };
  // D1：0008 #7 / 0017 #0
  const dark1 = runBox('oniichan', '0008.jpg', 7);
  if (dark1) {
    assert.equal(dark1.res.layers.length, 1);
    const l = dark1.res.layers[0];
    assert.equal(l.experiment, 'dark-bright-erase');
    assert.equal(l.textColor, '#FFFFFF');
    assert.equal(l.maskPx, 6333);
    assert.equal(l.fillHex, '#040404');
    assert.equal(crypto.createHash('sha256').update(dark1.image.data).digest('hex'), dark1.sha);
  }
  const dark2 = runBox('oniichan', '0017.jpg', 0);
  if (dark2) {
    assert.equal(dark2.res.layers.length, 1);
    assert.equal(dark2.res.layers[0].experiment, 'dark-bright-erase');
    assert.equal(dark2.res.layers[0].textColor, '#FFFFFF');
    assert.equal(dark2.res.layers[0].maskPx, 8351);
  }
  // S1：真实 0014 #3（Round25 AA 滞后生长 3602→4334；近白网点底不写 textColor）
  const tone = runBox('oniichan', '0014.jpg', 3);
  if (tone) {
    assert.equal(tone.res.layers.length, 1);
    const l = tone.res.layers[0];
    assert.equal(l.experiment, 'ink-only-patch');
    assert.equal(l.experimentalKind, 'screentone');
    assert.equal(l.fillMode, 'patch');
    assert.equal(l.maskPx, 4334);
    assert.equal(l.textColor, undefined);
    assert.ok(/^#e[0-9a-f]{5}$/.test(l.fillHex), `fillHex=${l.fillHex}`);
  }
  // 0009 #4「翌日」白框（框外网点）与 0104 #0 真实回归：结果不变、不写 textColor
  const nine = runBox('oniichan', '0009.jpg', 4);
  if (nine) {
    assert.equal(nine.res.layers.length, 1);
    assert.equal(nine.res.layers[0].algorithm, 'bubble');
    assert.equal(nine.res.layers[0].maskPx, 9790);
    assert.equal(nine.res.layers[0].fillHex, '#fefefe');
    assert.equal(nine.res.layers[0].textColor, undefined);
  }
  const p104 = runBox('mimikuri', '0104.jpg', 0);
  if (p104) {
    assert.equal(p104.res.layers.length, 1);
    assert.equal(p104.res.layers[0].algorithm, 'bubble');
    assert.equal(p104.res.layers[0].maskPx, 45971);
    assert.equal(p104.res.layers[0].textColor, undefined);
  }
  // P8（错位暗部）：仍拒绝，原因不变
  const p8 = runBox('tenyears', 'p05.jpg', 4);
  if (p8) {
    assert.equal(p8.res.layers.length, 0);
    assert.equal(p8.res.skipped[0].reason, 'dark-bg-no-bright-text');
  }
  // textureAuto 默认路径 pattern-bubble 关闭：p11 #2 / p15 #1 不得被整泡白填（实验开时是既有 pattern 风险，不属本默认）
  for (const [book, pageName, box] of [['tenyears', 'p11.jpg', 2], ['tenyears', 'p15.jpg', 1]]) {
    const r = runBox(book, pageName, box);
    if (r) assert.equal(r.res.layers.length, 0, `${book} ${pageName} #${box} 在 textureAuto-only 默认路径应拒绝`);
  }
  // POC 的 17 个风险接受框代表（封面/标题/勾选/错位/SFX）——textureAuto 默认路径仍全部拒绝
  const risky = [
    ['tenyears', 'p05.jpg', 2], ['tenyears', 'p12.jpg', 4], ['tenyears', 'p09.jpg', 16], ['tenyears', 'p08.jpg', 5],
    ['oniichan', '0014.jpg', 2], ['oniichan', '0017.jpg', 1], ['mimikuri', '0001.jpg', 0],
    ['mimikuri', '0001.jpg', 2], ['mimikuri', '0001.jpg', 3], ['mimikuri', '0167.jpg', 9], ['oniichan', '0005.jpg', 0],
    ['oniichan', '0005.jpg', 11], ['oniichan', '0006.jpg', 0], ['oniichan', '0016.jpg', 1],
  ];
  for (const [book, pageName, box] of risky) {
    const r = runBox(book, pageName, box);
    if (!r) continue;
    assert.equal(r.res.layers.length, 0, `${book} ${pageName} #${box} 风险框不应被 textureAuto 默认路径接受（${r.res.skipped[0]?.reason || ''}）`);
  }
});

// ---------------------------------------------------------------------------
// 5) Round25 框外自动注记（autoOutside）
// ---------------------------------------------------------------------------

/** 框外 label（position_type 可指定；group 框外）。 */
function outsideLabel(contents = FLAT_TEXT, positionType = 2) {
  return { i: 1, pos: 1, x: 0.5, y: 0.5, group: '框外', contents, font: { poly: ROI, slid: 's_out', rank: 0, position_type: positionType } };
}
function runOutside(image, label, options = {}, rangeGroups = ['框内']) {
  return runPageWhiten({
    image, labels: [label], rangeGroups,
    options: { algorithm: 'bubble', solidBg: true, experimental: false, textureAuto: true, ...options },
  });
}

test('Round25 框外自动注记：默认 range=[框内] 下框外 D1/flat/S1 自动命中；框外普通气泡不处理；显式关闭/旧默认复旧', (t) => {
  const blackFile = path.join(SYN, 'synth_black_whitetext.png');
  const toneFile = path.join(SYN, 'synth_tone_blacktext.png');
  if (!fs.existsSync(blackFile) || !fs.existsSync(toneFile)) { t.skip('POC 资源不存在'); return; }
  // 框外 D1（position_type=2，黑底白字）
  {
    const image = decodeImageBuffer(fs.readFileSync(blackFile), 'synth_black_whitetext.png');
    const r = runOutside(image, outsideLabel('白字テスト', 2));
    assert.equal(r.layers.length, 1, `skip=${JSON.stringify(r.skipped.map((s) => s.reason))}`);
    const l = r.layers[0];
    assert.equal(l.experiment, 'dark-bright-erase');
    assert.equal(l.experimentalKind, 'dark-bg-white-text');
    assert.equal(l.textColor, '#FFFFFF');
    assert.equal(l.fillHex, '#020202');
    assert.equal(l.maskPx, 14525);
    assert.equal(l.group, '框外');
    assert.equal(l.outsideAuto, true, '框外自动命中 layer 应带 outsideAuto:true（缓存/manifest.partial 过滤用）');
    assert.equal(r.info.layers[0].outsideAuto, true, 'info.layers 也应带 outsideAuto:true');
    assert.equal(r.targetsList[0].outsideAuto, true, 'targetsList 也应带 outsideAuto:true');
    assert.equal(r.info.autoOutside, true);
    assert.equal(r.info.autoOutsideMode, 'auto');
    assert.ok(r.warnings.some((w) => w.includes('框外') && w.includes('dark-bright-erase')), 'warning 应标明框外自动命中');
  }
  // 框外 S1（group=框外；position_type=1 使 s1Gate 的 no-bubble-component 分支可用；0014 真实样本的
  // roi-bg-not-dominant 分支对 position_type=2 也放行，见下方真实样例）
  {
    const image = decodeImageBuffer(fs.readFileSync(toneFile), 'synth_tone_blacktext.png');
    const r = runOutside(image, outsideLabel('網点の吹き出しテスト文字', 1));
    assert.equal(r.layers.length, 1);
    assert.equal(r.layers[0].experiment, 'ink-only-patch');
    assert.equal(r.layers[0].experimentalKind, 'screentone');
    assert.equal(r.layers[0].maskPx, 13437);
    assert.equal(r.layers[0].fillMode, 'patch');
    assert.equal(r.layers[0].textColor, undefined);
    assert.equal(r.layers[0].outsideAuto, true);
    assert.equal(r.info.layers[0].outsideAuto, true);
    assert.equal(r.targetsList[0].outsideAuto, true);
    assert.equal(r.info.autoOutside, true);
  }
  // 框外平涂灰（solid-bg-fill，白字 → #FFFFFF）
  {
    const image = makeFlatPage({ bg: [70, 70, 70], textColor: [255, 255, 255] });
    const r = runOutside(image, outsideLabel(FLAT_TEXT, 2));
    assert.equal(r.layers.length, 1, `skip=${JSON.stringify(r.skipped.map((s) => s.reason))}`);
    assert.equal(r.layers[0].experiment, 'solid-bg-fill');
    assert.equal(r.layers[0].fillHex, '#464646');
    assert.equal(r.layers[0].textColor, '#FFFFFF');
    assert.equal(r.layers[0].group, '框外');
    assert.equal(r.layers[0].outsideAuto, true);
    assert.equal(r.info.layers[0].outsideAuto, true);
  }
  // 框内目标不得带 outsideAuto 标记（字段应不存在；缓存/manifest 不把它当框外自动目标）
  {
    const tone = decodeImageBuffer(fs.readFileSync(toneFile), 'synth_tone_blacktext.png');
    const inside = { ...outsideLabel('網点の吹き出しテスト文字', 1), group: '框内' };
    const r = runOutside(tone, inside);
    assert.equal(r.layers.length, 1);
    assert.equal(Object.prototype.hasOwnProperty.call(r.layers[0], 'outsideAuto'), false, '框内 layer 不应带 outsideAuto');
    assert.equal(Object.prototype.hasOwnProperty.call(r.info.layers[0], 'outsideAuto'), false, '框内 info.layers 不应带 outsideAuto');
    assert.equal(Object.prototype.hasOwnProperty.call(r.targetsList[0], 'outsideAuto'), false, '框内 targetsList 不应带 outsideAuto');
  }
  // 框外普通气泡：SafeBubble 本会成功 → 自动路径不得接手（白色/灰色气泡都不处理，也不回退 SafeText）
  for (const bg of [255, 200]) {
    const image = makeBubblePage(bg);
    for (const contents of ['测试译文', 'テスト文字テスト']) {
      const r = runOutside(image, { ...bubbleLabel(), group: '框外', contents });
      assert.equal(r.layers.length, 0, `框外普通气泡（bg=${bg}）不应被自动路径/ SafeBubble 处理`);
      assert.equal(r.skipped.length, 1);
      assert.equal(r.skipped[0].reason, 'outside-auto-skip-safe-bubble-kept');
      assert.equal(r.skipped[0].outsideAuto, true, '框外未命中 skip 应带 outsideAuto:true');
      assert.equal(r.info.skipped[0].outsideAuto, true);
      assert.equal(r.targetsList[0].outsideAuto, true);
      assert.equal(r.targets, 1);
    }
  }
  // 显式 autoOutside=false：框外不成为 target，skip 也不产生（旧 range 行为）
  {
    const black = decodeImageBuffer(fs.readFileSync(blackFile), 'synth_black_whitetext.png');
    const tone = decodeImageBuffer(fs.readFileSync(toneFile), 'synth_tone_blacktext.png');
    for (const [img, label] of [[black, outsideLabel('白字テスト', 2)], [tone, outsideLabel('網点の吹き出しテスト文字', 1)]]) {
      const r = runOutside(img, label, { autoOutside: false });
      assert.equal(r.layers.length, 0);
      assert.equal(r.skipped.length, 0, 'autoOutside=false 时框外不应进入 target/skip');
      assert.equal(r.targets, 0);
      assert.equal(r.info.autoOutside, false);
      assert.equal(r.info.autoOutsideMode, 'off');
    }
  }
  // 旧默认（solidBg=false、textureAuto=false、experimental=false）：范围行为完全复旧
  {
    const black = decodeImageBuffer(fs.readFileSync(blackFile), 'synth_black_whitetext.png');
    const r = runOutside(black, outsideLabel('白字テスト', 2), { solidBg: false, textureAuto: false, experimental: false });
    assert.equal(r.layers.length, 0);
    assert.equal(r.skipped.length, 0);
    assert.equal(r.targets, 0);
    assert.equal(r.info.autoOutside, false);
    assert.equal(r.info.autoOutsideMode, 'auto', '默认按 auto 模式解析（此处 solidBg/textureAuto 均关 → 实际 false）');
  }
  // 仅 experimental=true（solidBg/textureAuto 全关）：不触发框外自动注记（旧 experimental 行为不变）
  {
    const tone = decodeImageBuffer(fs.readFileSync(toneFile), 'synth_tone_blacktext.png');
    const r = runOutside(tone, outsideLabel('網点の吹き出しテスト文字', 1), { solidBg: false, textureAuto: false, experimental: true });
    assert.equal(r.layers.length, 0);
    assert.equal(r.skipped.length, 0);
    assert.equal(r.targets, 0);
    assert.equal(r.info.autoOutside, false);
  }
});

test('真实框外自动注记（默认 range=[框内]）：0008#7 D1 / 0014#3 S1 自动命中；0017#0 框内已命中；P8/框外风险框仍拒；关闭复旧', (t) => {
  if (!fs.existsSync(EVAL)) { t.skip('POC 样本不存在（eval_samples.json）'); return; }
  const pages = JSON.parse(fs.readFileSync(EVAL, 'utf8')).pages;
  const runBox = (book, pageName, box, { range = ['框内'], ...overrides } = {}) => {
    const p = pages.find((x) => x.book === book && x.page === pageName);
    if (!p) return null;
    const s = p.sources.find((x) => x.rank === box);
    if (!s) return null;
    const image = decodeImageBuffer(fs.readFileSync(p.image), p.image);
    const res = runPageWhiten({
      image,
      labels: [{
        i: s.rank + 1, pos: s.rank + 1, x: s.x, y: s.y, group: s.position_type === 2 ? '框外' : '框内',
        contents: s.content || '', font: { slid: s.slid, poly: s.vertices, rank: s.rank, position_type: s.position_type },
      }],
      rangeGroups: range,
      options: { algorithm: 'bubble', experimental: false, solidBg: true, textureAuto: true, ...overrides },
    });
    return { res, pt: s.position_type };
  };
  // 0008 #7（框外）D1
  const dark1 = runBox('oniichan', '0008.jpg', 7);
  if (dark1) {
    assert.equal(dark1.pt, 2, '0008#7 应为框外（position_type=2）');
    assert.equal(dark1.res.layers.length, 1, `skip=${JSON.stringify(dark1.res.skipped.map((s) => s.reason))}`);
    assert.equal(dark1.res.layers[0].experiment, 'dark-bright-erase');
    assert.equal(dark1.res.layers[0].textColor, '#FFFFFF');
    assert.equal(dark1.res.layers[0].maskPx, 6333);
    assert.equal(dark1.res.layers[0].group, '框外');
    assert.equal(dark1.res.layers[0].outsideAuto, true);
    assert.equal(dark1.res.info.layers[0].outsideAuto, true);
    assert.equal(dark1.res.targetsList[0].outsideAuto, true);
    assert.equal(dark1.res.info.autoOutside, true);
  }
  // 0014 #3（框外）S1
  const tone = runBox('oniichan', '0014.jpg', 3);
  if (tone) {
    assert.equal(tone.pt, 2, '0014#3 应为框外（position_type=2）');
    assert.equal(tone.res.layers.length, 1, `skip=${JSON.stringify(tone.res.skipped.map((s) => s.reason))}`);
    assert.equal(tone.res.layers[0].experiment, 'ink-only-patch');
    assert.equal(tone.res.layers[0].experimentalKind, 'screentone');
    assert.equal(tone.res.layers[0].maskPx, 4334);
    assert.equal(tone.res.layers[0].textColor, undefined);
    assert.equal(tone.res.layers[0].group, '框外');
    assert.equal(tone.res.layers[0].outsideAuto, true);
    assert.equal(tone.res.info.layers[0].outsideAuto, true);
    assert.equal(tone.res.targetsList[0].outsideAuto, true);
    assert.equal(tone.res.info.autoOutside, true);
  }
  // 0017 #0（框内）：旧默认 range 框内已命中，auto 下不变
  const dark2 = runBox('oniichan', '0017.jpg', 0);
  if (dark2) {
    assert.equal(dark2.pt, 1);
    assert.equal(dark2.res.layers.length, 1);
    assert.equal(dark2.res.layers[0].experiment, 'dark-bright-erase');
    assert.equal(dark2.res.layers[0].maskPx, 8351);
    assert.equal(Object.prototype.hasOwnProperty.call(dark2.res.layers[0], 'outsideAuto'), false, '框内 0017#0 不应带 outsideAuto');
    assert.equal(Object.prototype.hasOwnProperty.call(dark2.res.targetsList[0], 'outsideAuto'), false);
  }
  // P8（错位暗部）仍拒绝
  const p8 = runBox('tenyears', 'p05.jpg', 4);
  if (p8) {
    assert.equal(p8.res.layers.length, 0);
    assert.equal(p8.res.skipped[0].reason, 'dark-bg-no-bright-text');
  }
  // 框外风险框：默认 range 框内 + autoOutside 下仍全部拒绝
  const riskyOutside = [
    ['oniichan', '0014.jpg', 2], ['oniichan', '0017.jpg', 1], ['mimikuri', '0001.jpg', 0], ['mimikuri', '0001.jpg', 2],
    ['mimikuri', '0001.jpg', 3], ['oniichan', '0005.jpg', 0], ['oniichan', '0006.jpg', 0], ['mimikuri', '0167.jpg', 9],
    ['mimikuri', '0155.jpg', 7],
  ];
  for (const [book, pageName, box] of riskyOutside) {
    const r = runBox(book, pageName, box);
    if (!r) continue;
    assert.equal(r.res.layers.length, 0, `${book} ${pageName} #${box} 框外风险框不应被自动注记接受（${r.res.skipped[0]?.reason || ''}）`);
    if (r.res.skipped[0]) {
      assert.equal(r.res.skipped[0].outsideAuto, true, `${book} ${pageName} #${box} 框外 skip 应带 outsideAuto:true`);
      assert.equal(r.res.info.skipped[0].outsideAuto, true);
    }
  }
  // 显式 autoOutside=false：0008#7 / 0014#3 不成为 target（旧 range 行为）；0017#0 仍框内命中
  for (const [book, pageName, box] of [['oniichan', '0008.jpg', 7], ['oniichan', '0014.jpg', 3]]) {
    const off = runBox(book, pageName, box, { autoOutside: false });
    if (!off) continue;
    assert.equal(off.res.layers.length, 0);
    assert.equal(off.res.skipped.length, 0, 'autoOutside=false 时框外不进入 skip');
    assert.equal(off.res.targets, 0);
    assert.equal(off.res.info.autoOutside, false);
  }
  const inRange = runBox('oniichan', '0017.jpg', 0, { autoOutside: false });
  if (inRange) assert.equal(inRange.res.layers.length, 1, 'autoOutside=false 不影响框内 D1');
  // 旧默认（solidBg/textureAuto 全关）+ range 框内：框外 0008#7 / 0014#3 不成为 target；
  // 框内 0017#0 仍走旧 Safe 失败 skip（dark-bg），不生成层。
  for (const [book, pageName, box] of [['oniichan', '0008.jpg', 7], ['oniichan', '0014.jpg', 3]]) {
    const old = runBox(book, pageName, box, { solidBg: false, textureAuto: false, experimental: false });
    if (!old) continue;
    assert.equal(old.res.layers.length, 0, `${book} ${pageName} #${box} 旧默认不影响框外`);
    assert.equal(old.res.skipped.length, 0);
    assert.equal(old.res.targets, 0);
    assert.equal(old.res.info.autoOutside, false);
  }
  const oldInner = runBox('oniichan', '0017.jpg', 0, { solidBg: false, textureAuto: false, experimental: false });
  if (oldInner) {
    assert.equal(oldInner.res.layers.length, 0);
    assert.equal(oldInner.res.targets, 1);
    assert.equal(oldInner.res.skipped.length, 1);
    assert.equal(oldInner.res.skipped[0].reason, 'dark-bg');
    assert.equal(oldInner.res.info.autoOutside, false);
  }
});
