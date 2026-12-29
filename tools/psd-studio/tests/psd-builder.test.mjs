/**
 * Round25（task-93）：whitenTextureAuto 接线单测（psd-builder 侧；cache 侧见 whiten-cache.test.mjs）。
 *  - normalizeOptions：默认 true / 别名 textureAuto·whiten_texture_auto / 显式 false / 非 autoWhiten 警告
 *  - Safe：overlayInfo / whiten metadata 输出 textureAuto；与 whitenExperimental 独立
 *  - hybrid：忽略 Safe-only 的 whitenTextureAuto，warning + ignoredSafeOptions，overlay.textureAuto=null
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { buildPagePsd, normalizeOptions, DEFAULT_OPTIONS } from '../lib/psd-builder.mjs';
import { tmpDir, readBack, textLayers } from './helpers.mjs';

const W = 320, H = 240;
const POLY = [0.3, 0.3, 0.7, 0.3, 0.7, 0.7, 0.3, 0.7];

function whiteImage() {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) {
    data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255;
  }
  return { width: W, height: H, data };
}

const IMG = whiteImage();
const LABEL = {
  i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: '测试译文',
  font: { poly: POLY, box: [0.3, 0.3, 0.7, 0.7], slid: 's_1', rank: 0, position_type: 1 },
};
const OUTSIDE_LABEL = {
  i: 2, pos: 2, x: 0.1, y: 0.1, group: '框外', contents: '框外译文',
  font: { poly: [0.05, 0.05, 0.15, 0.05, 0.15, 0.15, 0.05, 0.15], box: [0.05, 0.05, 0.15, 0.15], slid: 's_2', rank: 1, position_type: 2 },
};

// 900×700 白底 + 椭圆气泡（黑描边 + 气泡内黑字形）——框内 label 会被 SafeBubble 接受
const BW = 900, BH = 700;
function makeBubbleImage() {
  const data = new Uint8ClampedArray(BW * BH * 4);
  for (let i = 0; i < BW * BH; i++) { data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255; }
  const cx = 450, cy = 350, rx = 210, ry = 140, thick = 6;
  for (let y = 0; y < BH; y++) for (let x = 0; x < BW; x++) {
    const d1 = Math.sqrt(((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2);
    const d2 = Math.sqrt(((x - cx) / (rx - thick)) ** 2 + ((y - cy) / (ry - thick)) ** 2);
    if (d1 <= 1 && d2 >= 1) { const o = (y * BW + x) * 4; data[o] = 0; data[o + 1] = 0; data[o + 2] = 0; }
  }
  for (const [gx, gy, gw, gh] of [[410, 310, 26, 34], [410, 350, 26, 10], [410, 366, 26, 10], [450, 310, 26, 34], [450, 350, 26, 10], [450, 366, 26, 10]]) {
    for (let y = gy; y < gy + gh; y++) for (let x = gx; x < gx + gw; x++) {
      const o = (y * BW + x) * 4; data[o] = 0; data[o + 1] = 0; data[o + 2] = 0;
    }
  }
  return { width: BW, height: BH, data };
}
const BUBBLE_POLY = [0.28, 0.28, 0.72, 0.28, 0.72, 0.72, 0.28, 0.72];
const BUBBLE_LABEL = {
  i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: '气泡译文',
  font: { poly: BUBBLE_POLY, box: [0.28, 0.28, 0.72, 0.72], slid: 's_bubble', rank: 0, position_type: 1 },
};
const FAR_OUTSIDE_LABEL = {
  i: 2, pos: 2, x: 0.05, y: 0.05, group: '框外', contents: '框外注记',
  font: { poly: [0.02, 0.02, 0.1, 0.02, 0.1, 0.1, 0.02, 0.1], box: [0.02, 0.02, 0.1, 0.1], slid: 's_far', rank: 1, position_type: 2 },
};

function build(options, labels = [LABEL]) {
  return buildPagePsd({
    image: IMG,
    labels,
    allLabels: labels,
    groupOrder: ['框内', '框外'],
    options: { autoWhiten: true, rasterText: false, ...options },
  });
}

test('R25 normalizeOptions：whitenTextureAuto 默认 true；别名/显式 false/非法值；与 whitenExperimental 独立', () => {
  assert.equal(DEFAULT_OPTIONS.whitenTextureAuto, true);
  assert.equal(DEFAULT_OPTIONS.whitenExperimental, false);
  assert.equal(normalizeOptions({}).whitenTextureAuto, true);
  assert.equal(normalizeOptions({ autoWhiten: true }).whitenTextureAuto, true);
  assert.equal(normalizeOptions({ whitenTextureAuto: false }).whitenTextureAuto, false);
  assert.equal(normalizeOptions({ textureAuto: false }).whitenTextureAuto, false);
  assert.equal(normalizeOptions({ whiten_texture_auto: 'off' }).whitenTextureAuto, false);
  assert.equal(normalizeOptions({ whitenTextureAuto: 'true' }).whitenTextureAuto, true);
  assert.equal(normalizeOptions({ whitenTextureAuto: 0 }).whitenTextureAuto, false);
  assert.equal(normalizeOptions({ whitenTextureAuto: 'maybe' }).whitenTextureAuto, true, '非法值回退默认 true');
  // 两个开关独立：旧 experimental（pattern-bubble）默认仍 false
  const exp = normalizeOptions({ autoWhiten: true, whitenExperimental: true });
  assert.equal(exp.whitenTextureAuto, true);
  assert.equal(exp.whitenExperimental, true);
  const off = normalizeOptions({ autoWhiten: true, whitenTextureAuto: false });
  assert.equal(off.whitenTextureAuto, false);
  assert.equal(off.whitenExperimental, false);
  // 非 autoWhiten 时显式关闭才提示（默认 true 不应在每个普通导出上刷 warning）
  const warnOff = normalizeOptions({ whitenTextureAuto: false })._warnings;
  assert.ok(warnOff.some((w) => /whitenTextureAuto 仅在 autoWhiten=true 时生效/.test(w)));
  const warnDefault = normalizeOptions({})._warnings;
  assert.ok(!warnDefault.some((w) => /whitenTextureAuto/.test(w)));
  const warnOn = normalizeOptions({ autoWhiten: true, whitenTextureAuto: false })._warnings;
  assert.ok(!warnOn.some((w) => /whitenTextureAuto/.test(w)));
  // R25 追加：whitenAutoOutside 三态（null=auto | true | false）
  assert.equal(DEFAULT_OPTIONS.whitenAutoOutside, null);
  assert.equal(normalizeOptions({}).whitenAutoOutside, null);
  assert.equal(normalizeOptions({ whitenAutoOutside: false }).whitenAutoOutside, false);
  assert.equal(normalizeOptions({ autoOutside: true }).whitenAutoOutside, true);
  assert.equal(normalizeOptions({ whiten_auto_outside: 'off' }).whitenAutoOutside, false);
  assert.equal(normalizeOptions({ whitenAutoOutside: 'auto' }).whitenAutoOutside, null);
  assert.equal(normalizeOptions({ whitenAutoOutside: 'maybe' }).whitenAutoOutside, null);
  assert.ok(normalizeOptions({ whitenAutoOutside: false })._warnings.some((w) => /whitenAutoOutside 仅在 autoWhiten=true 时生效/.test(w)));
  assert.ok(!normalizeOptions({})._warnings.some((w) => /whitenAutoOutside/.test(w)));
});

test('R25 Safe：overlay/whiten metadata 输出 textureAuto；与 experimental（pattern）独立', () => {
  const on = build({});
  assert.equal(on.overlay.enabled, true);
  assert.equal(on.overlay.textureAuto, true);
  assert.equal(on.overlay.experimental, false);
  assert.ok(on.whiten, 'whiten metadata 存在');
  assert.equal(on.whiten.textureAuto, true, 'whiten.textureAuto 必须输出');
  assert.equal(on.whiten.experimental, false);

  const off = build({ whitenTextureAuto: false });
  assert.equal(off.overlay.textureAuto, false);
  assert.equal(off.whiten.textureAuto, false);
  assert.equal(off.overlay.experimental, false);

  // 旧开关 true 仍只代表 pattern-bubble；textureAuto 默认不随之改变
  const exp = build({ whitenExperimental: true });
  assert.equal(exp.overlay.experimental, true);
  assert.equal(exp.overlay.textureAuto, true);
  assert.equal(exp.whiten.experimental, true);
  assert.equal(exp.whiten.textureAuto, true);
});

test('R25 hybrid：安全涂白 whitenTextureAuto 被忽略（warning + ignoredSafeOptions）；默认 true 不刷屏', () => {
  const def = build({ whitenAlgorithm: 'hybrid' });
  assert.equal(def.overlay.algorithm, 'hybrid');
  assert.equal(def.overlay.textureAuto, null, 'hybrid 下 Safe-only 字段显式为 null');
  assert.deepEqual(def.overlay.ignoredSafeOptions, []);
  assert.ok(!def.warnings.some((w) => /whitenTextureAuto/.test(w)));
  assert.ok(def.whiten && def.whiten.enabled === true, 'hybrid metadata 仍输出');

  const off = build({ whitenAlgorithm: 'hybrid', whitenTextureAuto: false });
  assert.equal(off.overlay.textureAuto, null);
  assert.deepEqual(off.overlay.ignoredSafeOptions, ['whitenTextureAuto=false']);
  assert.ok(off.warnings.some((w) => /Safe-only 参数已忽略：whitenTextureAuto=false/.test(w)));
  // 与旧开关并列时两者都列出
  const both = build({ whitenAlgorithm: 'hybrid', whitenTextureAuto: false, whitenExperimental: true });
  assert.deepEqual(both.overlay.ignoredSafeOptions.sort(), ['whitenExperimental=true', 'whitenTextureAuto=false'].sort());
  // R25 追加：whitenAutoOutside 也属 Safe-only（显式非 auto 才列出；默认 auto 不提示）
  const autoOutsideOff = build({ whitenAlgorithm: 'hybrid', whitenAutoOutside: false });
  assert.equal(autoOutsideOff.overlay.autoOutside, null);
  assert.deepEqual(autoOutsideOff.overlay.ignoredSafeOptions, ['whitenAutoOutside=false']);
  assert.ok(autoOutsideOff.warnings.some((w) => /whitenAutoOutside=false/.test(w)));
});

// ---------------------------------------------------------------------------
// R25 追加：autoOutside（框外自动注记；默认 auto = solidBg || textureAuto）
// ---------------------------------------------------------------------------
test('R25 追加：autoOutside 默认 auto → 框外 label 成为 target/进 key；显式 false 复旧；metadata/manifest 记录', (t) => {
  const cacheRoot = path.join(tmpDir(t, 'psd-builder-r25-auto-outside-'), 'whiten');
  const labels = [LABEL, OUTSIDE_LABEL];
  const base = { whitenCacheDir: cacheRoot, whitenCacheImageSha256: 'e'.repeat(64) };
  const auto = build(base, labels);
  assert.equal(auto.overlay.autoOutside, true);
  assert.equal(auto.overlay.autoOutsideMode, 'auto');
  assert.equal(auto.whiten.autoOutside, true);
  assert.equal(auto.whiten.autoOutsideMode, 'auto');
  const keyAuto = auto.overlay.whitenCacheKey;
  const manAuto = JSON.parse(fs.readFileSync(path.join(cacheRoot, keyAuto, 'manifest.json'), 'utf8'));
  assert.equal(manAuto.whiten.autoOutside, true);
  assert.equal(manAuto.whiten.autoOutsideMode, 'auto');
  // 白色空页：框内 label 被 Safe 守卫 skip（保留）；框外 auto 尝试未命中 → 不写 boxes/skipped（只计数）
  assert.equal(manAuto.boxes.length, 1);
  assert.equal(manAuto.boxes[0].position_type, 1);
  assert.ok(!manAuto.boxes.some((b) => b.position_type === 2 || b.outsideAuto === true));
  assert.equal(manAuto.skipped.length, 1);
  assert.ok(!manAuto.skipped.some((s) => s.outsideAuto === true));
  assert.equal(manAuto.targets, 1);
  assert.equal(manAuto.outsideAutoSkipped, 1);
  assert.equal(manAuto.partial, true, 'partial 仍由框内 skip 触发，但不因框外 auto skip 触发');
  // fresh overlay/whiten metadata 与 manifest 一致（框外未命中被剔除）
  assert.equal(auto.overlay.targets, 1);
  assert.equal(auto.overlay.skipped.length, 1);
  assert.equal(auto.overlay.outsideAutoSkipped, 1);
  assert.equal(auto.whiten.targets, 1);
  assert.equal(auto.whiten.skipped.length, 1);
  assert.equal(auto.whiten.outsideAutoSkipped, 1);
  // 命中：autoOutside 元数据随缓存恢复
  const hit = build(base, labels);
  assert.equal(hit.overlay.whitenCacheHit, true);
  assert.equal(hit.overlay.whitenCacheKey, keyAuto);
  assert.equal(hit.overlay.autoOutside, true);
  assert.equal(hit.overlay.autoOutsideMode, 'auto');
  assert.equal(hit.whiten.autoOutside, true);
  assert.equal(hit.whiten.autoOutsideMode, 'auto');
  assert.equal(hit.overlay.targets, auto.overlay.targets);
  assert.equal(hit.overlay.skipped.length, auto.overlay.skipped.length);
  assert.equal(hit.overlay.outsideAutoSkipped, 1);
  assert.equal(hit.whiten.targets, 1);
  assert.equal(hit.whiten.outsideAutoSkipped, 1);
  assert.equal(hit.whiten.skipped.length, 1);
  // 显式 false：框外不成为 target → boxes 仅框内；key 不同；manifest 记录 off
  const off = build({ ...base, whitenAutoOutside: false }, labels);
  assert.equal(off.overlay.autoOutside, false);
  assert.equal(off.overlay.autoOutsideMode, 'off');
  assert.equal(off.whiten.autoOutside, false);
  assert.equal(off.whiten.autoOutsideMode, 'off');
  assert.notEqual(off.overlay.whitenCacheKey, keyAuto);
  const manOff = JSON.parse(fs.readFileSync(path.join(cacheRoot, off.overlay.whitenCacheKey, 'manifest.json'), 'utf8'));
  assert.equal(manOff.whiten.autoOutside, false);
  assert.equal(manOff.whiten.autoOutsideMode, 'off');
  assert.equal(manOff.boxes.length, 1);
  assert.equal(manOff.boxes[0].position_type, 1);
  assert.equal(manOff.skipped.length, 1);
  assert.equal(manOff.targets, 1);
  assert.equal(manOff.outsideAutoSkipped, 0);
  assert.equal(off.overlay.outsideAutoSkipped, 0);
  assert.equal(manOff.partial, true, '框内 skip 仍触发 partial');
  // 显式 true（即使 solidBg/textureAuto 都关）→ 框外仍参与；mode=on
  const forced = build({ ...base, whitenAutoOutside: true, whitenSolidBg: false, whitenTextureAuto: false }, labels);
  assert.equal(forced.overlay.autoOutside, true);
  assert.equal(forced.overlay.autoOutsideMode, 'on');
  assert.equal(forced.whiten.autoOutside, true);
  assert.equal(forced.whiten.autoOutsideMode, 'on');
  assert.notEqual(forced.overlay.whitenCacheKey, keyAuto);
  assert.notEqual(forced.overlay.whitenCacheKey, off.overlay.whitenCacheKey);
  const manForced = JSON.parse(fs.readFileSync(path.join(cacheRoot, forced.overlay.whitenCacheKey, 'manifest.json'), 'utf8'));
  assert.equal(manForced.boxes.length, 1);
  assert.equal(manForced.targets, 1);
  assert.equal(manForced.skipped.length, 1);
  assert.equal(manForced.outsideAutoSkipped, 1);
  assert.equal(forced.overlay.outsideAutoSkipped, 1);
  assert.equal(manForced.whiten.autoOutside, true);
  assert.equal(manForced.whiten.autoOutsideMode, 'on');
});

test('R25 追加：框外自动未命中不污染 boxes/skipped/targets/partial（框内命中 + 框外失败 → partial=false）', (t) => {
  const cacheRoot = path.join(tmpDir(t, 'psd-builder-r25-outside-filter-'), 'whiten');
  const img = makeBubbleImage();
  const labels = [BUBBLE_LABEL, FAR_OUTSIDE_LABEL];
  const base = { autoWhiten: true, rasterText: false, whitenCacheDir: cacheRoot, whitenCacheImageSha256: 'f'.repeat(64) };
  const built = buildPagePsd({ image: img, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: base });
  assert.equal(built.whitenLayerCount, 1, '框内气泡应被接受 1 层');
  assert.equal(built.overlay.layers.length, 1);
  assert.equal(built.overlay.layers[0].algorithm, 'bubble');
  // fresh overlay/whiten metadata 不含框外未命中 target/skip
  assert.equal(built.overlay.targets, 1);
  assert.equal(built.overlay.skipped.length, 0);
  assert.equal(built.overlay.outsideAutoSkipped, 1);
  assert.equal(built.whiten.targets, 1);
  assert.equal(built.whiten.skipped.length, 0);
  assert.equal(built.whiten.targetsList.length, 1);
  assert.equal(built.whiten.outsideAutoSkipped, 1);
  const key = built.overlay.whitenCacheKey;
  const man = JSON.parse(fs.readFileSync(path.join(cacheRoot, key, 'manifest.json'), 'utf8'));
  assert.equal(man.partial, false, '框外自动未命中不得触发 partial');
  assert.equal(man.targets, 1);
  assert.equal(man.boxes.length, 1);
  assert.equal(man.boxes[0].algorithm, 'bubble');
  assert.equal(man.boxes[0].position_type, 1);
  assert.equal(man.boxes[0].outsideAuto, undefined);
  assert.equal(man.skipped.length, 0);
  assert.equal(man.outsideAutoSkipped, 1);
  assert.equal(man.whiten.autoOutside, true);
  assert.equal(man.whiten.autoOutsideMode, 'auto');
  // 缓存命中：overlay/whiten metadata/manifest 统计一致；PSD 逐字节一致
  const hit = buildPagePsd({ image: img, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: base });
  assert.equal(hit.overlay.whitenCacheHit, true);
  assert.equal(hit.overlay.whitenCacheKey, key);
  assert.equal(hit.overlay.targets, 1);
  assert.equal(hit.overlay.skipped.length, 0);
  assert.equal(hit.overlay.outsideAutoSkipped, 1);
  assert.equal(hit.whiten.targets, 1);
  assert.equal(hit.whiten.skipped.length, 0);
  assert.equal(hit.whiten.targetsList.length, 1);
  assert.equal(hit.whiten.outsideAutoSkipped, 1);
  assert.equal(Buffer.compare(Buffer.from(built.buffer), Buffer.from(hit.buffer)), 0);
  // 显式 autoOutside=false：框外不参与（旧行为）；partial 仍 false；计数 0；key 不同
  const off = buildPagePsd({ image: img, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: { ...base, whitenAutoOutside: false } });
  assert.equal(off.overlay.autoOutside, false);
  assert.notEqual(off.overlay.whitenCacheKey, key);
  assert.equal(off.overlay.targets, 1);
  assert.equal(off.overlay.skipped.length, 0);
  assert.equal(off.overlay.outsideAutoSkipped, 0);
  assert.equal(off.whiten.outsideAutoSkipped, 0);
  const manOff = JSON.parse(fs.readFileSync(path.join(cacheRoot, off.overlay.whitenCacheKey, 'manifest.json'), 'utf8'));
  assert.equal(manOff.partial, false);
  assert.equal(manOff.targets, 1);
  assert.equal(manOff.boxes.length, 1);
  assert.equal(manOff.skipped.length, 0);
  assert.equal(manOff.outsideAutoSkipped, 0);
});

// ---------------------------------------------------------------------------
// R25：自动文字色（textColor）全链路：core 平涂灰自动填充 → whiten metadata/缓存 → PSD 文字层颜色
// ---------------------------------------------------------------------------
const FW = 900, FH = 520;
const FLAT_ROI = [60 / FW, 120 / FH, 400 / FW, 120 / FH, 400 / FW, 400 / FH, 60 / FW, 400 / FH];

function makeFlatGrayPanel(bg = 70, fg = 255) {
  const data = new Uint8ClampedArray(FW * FH * 4);
  for (let i = 0; i < FW * FH; i++) { data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255; }
  for (let y = 100; y <= 420; y++) for (let x = 40; x <= 420; x++) {
    const o = (y * FW + x) * 4; data[o] = bg; data[o + 1] = bg; data[o + 2] = bg;
  }
  for (const cx of [90, 145, 200, 255, 310, 365]) {
    for (const [x0, y0, x1, y1] of [
      [cx - 22, 236, cx - 12, 283], [cx + 12, 236, cx + 22, 283], [cx - 22, 255, cx + 22, 264],
    ]) {
      for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) {
        const o = (y * FW + x) * 4; data[o] = fg; data[o + 1] = fg; data[o + 2] = fg;
      }
    }
  }
  return { width: FW, height: FH, data };
}

const FLAT_LABEL = {
  i: 1, pos: 1, x: 0.5, y: 0.5, group: '框内', contents: 'テスト',
  font: { poly: FLAT_ROI, box: [60 / FW, 120 / FH, 400 / FW, 400 / FH], slid: 's_flat', rank: 0, position_type: 1 },
};

test('R25 自动文字色贯通：平涂灰底（bg=70 白字）→ textColor=#FFFFFF → 缓存命中后 PSD 文字层仍为白色', (t) => {
  const cacheRoot = path.join(tmpDir(t, 'psd-builder-r25-auto-color-'), 'whiten');
  const image = makeFlatGrayPanel(70, 255);
  const sha = 'c'.repeat(64);
  const options = {
    autoWhiten: true, rasterText: false, textColor: '#000000',
    whitenCacheDir: cacheRoot, whitenCacheImageSha256: sha,
  };
  const built = buildPagePsd({ image, labels: [FLAT_LABEL], allLabels: [FLAT_LABEL], groupOrder: ['框内', '框外'], options });
  assert.equal(built.whitenLayerCount, 1);
  assert.equal(built.overlay.textureAuto, true);
  assert.equal(built.overlay.experimental, false);
  assert.equal(built.whiten.textureAuto, true);
  assert.equal(built.whiten.experimental, false);
  // core：平涂灰自动填充走 solid-bg-fill / flat-bg-auto-text；fill≈bg；textColor 自动选 #FFFFFF
  const layer = built.overlay.layers[0];
  assert.equal(layer.algorithm, 'text');
  assert.equal(layer.fillMode, 'solid');
  assert.equal(layer.experiment, 'solid-bg-fill');
  assert.equal(layer.experimentalKind, 'flat-bg-auto-text');
  assert.equal(layer.textColor, '#FFFFFF');
  assert.equal(built.whiten.layers[0].textColor, '#FFFFFF');
  assert.equal(built.whiten.layers[0].fillMode, 'solid');
  // PSD 文字层：每框自动色覆盖全局 #000000 → 白色（PSD 颜色描述符经 RGB→HSB→RGB 浮点近似）
  const textOf = (buf) => {
    const t = textLayers(readBack(buf))[0];
    assert.ok(t, '应有文字层');
    return t.text.style.fillColor;
  };
  const c1 = textOf(built.buffer);
  assert.ok(c1.r > 254.9 && c1.g > 254.9 && c1.b > 254.9, `PSD 文字层应为白色，实际 ${JSON.stringify(c1)}`);

  // 缓存命中：textColor / S1 无关的 solid-bg-fill 元数据不丢；PSD 逐字节一致
  const hit = buildPagePsd({ image, labels: [FLAT_LABEL], allLabels: [FLAT_LABEL], groupOrder: ['框内', '框外'], options });
  assert.equal(hit.overlay.whitenCacheHit, true);
  assert.equal(hit.overlay.whitenCacheKey, built.overlay.whitenCacheKey);
  assert.equal(hit.whiten.textureAuto, true);
  assert.equal(hit.overlay.textureAuto, true);
  assert.equal(hit.overlay.layers[0].textColor, '#FFFFFF');
  assert.equal(hit.overlay.layers[0].experiment, 'solid-bg-fill');
  assert.equal(hit.whiten.layers[0].textColor, '#FFFFFF');
  const key = built.overlay.whitenCacheKey;
  const manifest = JSON.parse(fs.readFileSync(path.join(cacheRoot, key, 'manifest.json'), 'utf8'));
  assert.equal(manifest.whiten.textureAuto, true);
  assert.equal(manifest.layers[0].textColor, '#FFFFFF');
  assert.equal(manifest.boxes[0].textColor, '#FFFFFF');
  const c2 = textOf(hit.buffer);
  assert.ok(c2.r > 254.9 && c2.g > 254.9 && c2.b > 254.9, `缓存命中后 PSD 文字层仍应为白色，实际 ${JSON.stringify(c2)}`);
  assert.equal(Buffer.compare(Buffer.from(built.buffer), Buffer.from(hit.buffer)), 0, '命中缓存与现算 PSD 必须逐字节一致');
});
