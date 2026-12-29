/**
 * R26-D（task-98）：psd-builder 按 whiten state 导出「涂白」组。
 *
 * 覆盖：
 *  - 顺序：orderByTarget（列表顶部=PSD 最上层）+ 页面目标顺序；R27 默认 [generative..., hybrid, safe]；
 *  - 可见性：有效可见 = master && categories[cat] && layers[id].visible；
 *  - whitenExportAll=true：全部层纳入（不可见层 hidden=true，PSD flags 保留隐藏；合成图不含隐藏层）；
 *  - whitenExportAll=false：只纳入可见层（隐藏层不写入）；
 *  - 生成式层：PNG 文件读取、名称/几何、插入「涂白」组、缺失文件 warning；
 *  - 无 state / 旧配置：行为不变；state 模式下 whitenAlgorithm=hybrid / perBox 不再驱动旧 hybrid 2 层
 *    （hybrid 方法层来自 hybridLayers；perBox 固定 singleGroup），并给 warning；
 *  - CLI `--whiten-state-map` / `--no-whiten-export-all` 端到端。
 *
 * R27（task-101）追加：
 *  - hybrid 方法层（hybridLayers）：与 Safe/生成式一起按 orderByTarget / 默认 [生成式, hybrid, safe] 排序；
 *  - hybrid 层名/ID/类别（hybrid-b→bubble；hybrid-a/n→text）、逐层可见/类别/全量 hidden/dropped；
 *  - 旧 state 无 hybrid ID 时 hybrid 默认插到该框首个 safe 之前；缺 hybrid 缓存只 warning 降级；
 *  - autoWhiten=false 复用 Safe 缓存 + hybrid 层；CLI 端到端。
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
  DEFAULT_OPTIONS,
  safeLayerCategory,
  hybridLayerCategory,
  hybridLayerLabel,
  planWhitenStateEntries,
} from '../lib/psd-builder.mjs';
import { buildLabelPlus, tmpDir, readBack, readPsdRaw, writeTree, zipDir } from './helpers.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CLI = path.resolve(HERE, '..', 'cli.mjs');
const PAGE = '0001.png';
const SHA = 'a'.repeat(64);
const GEN_ID = 'gen:1|框内:lama-manga-fp16';
const HYB1 = 'hybrid:1|框内';
const HYB2 = 'hybrid:2|框内';

// ---- 合成两气泡页（与 psd-builder.test.mjs 同风格；两个框内 label 各得 1 个 Safe 层）----
const W = 900;
const H = 700;
const BOX1 = [0.08, 0.22, 0.42, 0.78];
const BOX2 = [0.58, 0.22, 0.92, 0.78];
function makeTwoBubbleImage() {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) {
    data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255;
  }
  const blobs = [[220, 350, 120, 90], [680, 350, 120, 90]];
  for (const [cx, cy, rx, ry] of blobs) {
    const thick = 5;
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const d1 = Math.sqrt(((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2);
      const d2 = Math.sqrt(((x - cx) / (rx - thick)) ** 2 + ((y - cy) / (ry - thick)) ** 2);
      if (d1 <= 1 && d2 >= 1) { const o = (y * W + x) * 4; data[o] = 0; data[o + 1] = 0; data[o + 2] = 0; }
    }
    for (const [gx, gy, gw, gh] of [
      [cx - 40, cy - 40, 26, 34], [cx - 40, cy, 26, 10], [cx - 40, cy + 16, 26, 10],
      [cx, cy - 40, 26, 34], [cx, cy, 26, 10], [cx, cy + 16, 26, 10],
    ]) {
      for (let y = gy; y < gy + gh; y++) for (let x = gx; x < gx + gw; x++) {
        const o = (y * W + x) * 4; data[o] = 0; data[o + 1] = 0; data[o + 2] = 0;
      }
    }
  }
  return { width: W, height: H, data };
}
const IMAGE = makeTwoBubbleImage();
function label(i, box) {
  return {
    i, pos: i, x: (box[0] + box[2]) / 2, y: (box[1] + box[3]) / 2, group: '框内', contents: `第${i}框译文`,
    font: { poly: box, box, slid: `s_${i}`, rank: i - 1, position_type: 1 },
  };
}
const LABELS = [label(1, BOX1), label(2, BOX2)];
const PIX_GLYPH1 = [205, 335];
const PIX_GLYPH2 = [665, 335];
const PIX_GEN = [20, 30];

function fixture(t, name = 'r26-whiten-state-') {
  const root = tmpDir(t, name);
  const cacheRoot = path.join(root, 'whiten');
  const base = {
    autoWhiten: true,
    rasterText: false,
    whitenCacheDir: cacheRoot,
    whitenCacheImageSha256: SHA,
  };
  return { root, cacheRoot, base };
}
function build(fx, extra = {}, { labels = LABELS, pageName = PAGE } = {}) {
  return buildPagePsd({
    image: IMAGE,
    labels,
    allLabels: labels,
    groupOrder: ['框内'],
    pageName,
    options: { ...fx.base, ...extra },
  });
}
function makeGenPng(root) {
  const png = new PNG({ width: 40, height: 30 });
  for (let i = 0; i < 40 * 30; i++) {
    png.data[i * 4] = 250; png.data[i * 4 + 1] = 10; png.data[i * 4 + 2] = 10; png.data[i * 4 + 3] = 255;
  }
  const file = path.join(root, 'gen-layer.png');
  fs.writeFileSync(file, PNG.sync.write(png));
  return file;
}
function makeHybridPng(root, name, color = [10, 120, 240, 255], width = 60, height = 40) {
  const png = new PNG({ width, height });
  for (let i = 0; i < width * height; i++) {
    png.data[i * 4] = color[0]; png.data[i * 4 + 1] = color[1]; png.data[i * 4 + 2] = color[2]; png.data[i * 4 + 3] = color[3];
  }
  const file = path.join(root, name);
  fs.writeFileSync(file, PNG.sync.write(png));
  return file;
}
function genRecord(file, extra = {}) {
  return {
    id: GEN_ID,
    target_label_key: '1|框内',
    path: file,
    left: 10,
    top: 20,
    width: 40,
    height: 30,
    model: 'lama-manga-fp16',
    ...extra,
  };
}
function hybridRecord(file, extra = {}) {
  return {
    id: HYB1,
    target_label_key: '1|框内',
    path: file,
    left: 180,
    top: 280,
    width: 60,
    height: 40,
    algorithm: 'hybrid-b',
    hybridKind: 'b',
    category: 'bubble',
    fallback: null,
    ...extra,
  };
}
const HYB2_EXTRA = {
  id: HYB2,
  target_label_key: '2|框内',
  left: 640,
  top: 300,
  width: 50,
  height: 30,
  algorithm: 'hybrid-a',
  hybridKind: 'a',
  category: 'text',
  fallback: 'inktrace',
};
const BASE_CATEGORIES = { bubble: true, text: true, solid: true, dot: true, generative: true };
function makeState(overrides = {}) {
  return {
    version: 1,
    categories: { ...BASE_CATEGORIES },
    master: true,
    layers: {
      'safe:1|框内': { visible: true, order: 0 },
      'safe:2|框内': { visible: true, order: 1 },
    },
    orderByTarget: {
      '1|框内': ['safe:1|框内'],
      '2|框内': ['safe:2|框内'],
    },
    ...overrides,
  };
}
const paintGroup = (psd) => (psd.children || []).find((c) => c.name === '涂白') || null;
const paintNames = (psd) => (paintGroup(psd) || { children: [] }).children.map((c) => c.name);
const paintHidden = (psd) => (paintGroup(psd) || { children: [] }).children.map((c) => !!c.hidden);
function pixel(psdRaw, [x, y]) {
  const o = (y * psdRaw.width + x) * 4;
  return Array.from(psdRaw.imageData.data.slice(o, o + 4));
}

// ---------------------------------------------------------------------------
// 1. normalizeOptions / helptext
// ---------------------------------------------------------------------------
test('R26 normalizeOptions：whitenExportAll 默认 true；whitenStateByPage/whitenState 透传；无 state 为 null', () => {
  assert.equal(DEFAULT_OPTIONS.whitenExportAll, true);
  assert.equal(normalizeOptions({}).whitenExportAll, true);
  assert.equal(normalizeOptions({ whitenExportAll: false }).whitenExportAll, false);
  assert.equal(normalizeOptions({ whitenExportAll: '0' }).whitenExportAll, false);
  assert.equal(normalizeOptions({ whitenExportAll: 'maybe' }).whitenExportAll, true);
  const plan = { [PAGE]: { state: makeState() } };
  const opts = normalizeOptions({ whitenStateByPage: plan });
  assert.equal(opts.whitenStateByPage[PAGE].state.version, 1);
  assert.equal(normalizeOptions({}).whitenStateByPage, null);
  assert.equal(normalizeOptions({}).whitenState, null);
});

test('R26 safeLayerCategory：按契约 §2.1 优先级归类', () => {
  assert.equal(safeLayerCategory({ experiment: 'ink-only-patch', experimentalKind: 'screentone', algorithm: 'ink-only-patch' }), 'dot');
  assert.equal(safeLayerCategory({ experimentalKind: 'translucent' }), 'dot');
  assert.equal(safeLayerCategory({ experiment: 'dark-bright-erase', experimentalKind: 'dark-bg-white-text' }), 'solid');
  assert.equal(safeLayerCategory({ experiment: 'solid-bg-fill', experimentalKind: 'flat-bg-auto-text' }), 'solid');
  assert.equal(safeLayerCategory({ experimentalKind: 'flat-bg-auto-text' }), 'solid');
  assert.equal(safeLayerCategory({ experiment: 'pattern-bubble-fill' }), 'bubble');
  assert.equal(safeLayerCategory({ algorithm: 'text' }), 'text');
  assert.equal(safeLayerCategory({ algorithm: 'bubble' }), 'bubble');
  assert.equal(safeLayerCategory({}), 'bubble');
});

test('R27 hybridLayerCategory / hybridLayerLabel：hybrid-b→bubble 整泡；hybrid-a/n→text；层名后缀正确', () => {
  assert.equal(hybridLayerCategory({ algorithm: 'hybrid-b', hybridKind: 'b' }), 'bubble');
  assert.equal(hybridLayerCategory({ algorithm: 'hybrid-a', hybridKind: 'a' }), 'text');
  assert.equal(hybridLayerCategory({ algorithm: 'hybrid-n', hybridKind: 'n' }), 'text');
  assert.equal(hybridLayerCategory({ hybridKind: 'b' }), 'bubble');
  assert.equal(hybridLayerCategory({ hybridKind: 'n' }), 'text');
  // 类别缺失/未知时兜底（plan 的 category 可用；算法优先于 category）
  assert.equal(hybridLayerCategory({ category: 'text' }), 'text');
  assert.equal(hybridLayerCategory({ algorithm: 'hybrid-a', category: 'bubble' }), 'text');
  assert.equal(hybridLayerCategory({ algorithm: 'hybrid-x' }), 'text', '未知 hybrid 变体按文字类（与前端一致）');
  assert.equal(hybridLayerCategory({}), 'bubble');

  assert.equal(hybridLayerLabel({ algorithm: 'hybrid-b' }), '混合模式（整泡）');
  assert.equal(hybridLayerLabel({ algorithm: 'hybrid-a' }), '混合模式（仅文字）');
  assert.equal(hybridLayerLabel({ algorithm: 'hybrid-n' }), '混合模式（仅文字·非气泡）');
  assert.equal(hybridLayerLabel({ hybridKind: 'b' }), '混合模式（整泡）');
  assert.equal(hybridLayerLabel({}), '混合模式');
});

// ---------------------------------------------------------------------------
// 2. 顺序 / 可见性 / 全量 vs 仅可见（Safe 层）
// ---------------------------------------------------------------------------
test('R26 state 顺序+隐藏层：orderByTarget top→bottom；exportAll=true 全部纳入、hidden 保留；false 只留可见层', (t) => {
  const fx = fixture(t);
  const first = build(fx);
  assert.equal(first.whitenLayerCount, 2, '两气泡页应生成 2 个 Safe 层');
  assert.equal(first.overlay.whitenCacheHit, false);
  // 目标顺序 = 页面 label 顺序 [1|框内, 2|框内]；层顺序 = orderByTarget
  const state = makeState({
    layers: {
      'safe:1|框内': { visible: true, order: 0 },
      'safe:2|框内': { visible: false, order: 1 },
    },
  });
  const all = build(fx, { whitenState: { state, generativeLayers: [] } });
  assert.equal(all.overlay.whitenCacheHit, true, '第二次导出应命中 Safe 缓存');
  assert.equal(all.whitenState.enabled, true);
  assert.equal(all.whitenState.exportAll, true);
  assert.deepEqual(all.whitenState.order, ['safe:1|框内', 'safe:2|框内'], '界面顺序（top→bottom）');
  assert.deepEqual(all.whitenState.psdOrder, ['safe:2|框内', 'safe:1|框内'], 'PSD children 顺序（bottom→top）');
  assert.deepEqual(all.whitenState.hidden, ['safe:2|框内']);
  assert.deepEqual(all.whitenState.dropped, []);
  const psdAll = readBack(all.buffer);
  assert.deepEqual(paintNames(psdAll), ['#02 涂白', '#01 涂白']);
  assert.deepEqual(paintHidden(psdAll), [true, false], '隐藏层保留 hidden 标志（PSD flags 0x02）');
  // 合成预览：隐藏层不参与（框 2 字形保持黑色；框 1 字形被涂白）
  const rawAll = readPsdRaw(all.buffer);
  assert.deepEqual(pixel(rawAll, PIX_GLYPH1), [255, 255, 255, 255], '框 1 可见 Safe 层应涂白字形');
  assert.deepEqual(pixel(rawAll, PIX_GLYPH2), [0, 0, 0, 255], '框 2 隐藏层不应进入合成图');

  // exportAll=false：只纳入当前可见层（隐藏层不写入 PSD）
  const vis = build(fx, { whitenExportAll: false, whitenState: { state, generativeLayers: [] } });
  assert.equal(vis.whitenState.exportAll, false);
  assert.deepEqual(vis.whitenState.order, ['safe:1|框内']);
  assert.deepEqual(vis.whitenState.psdOrder, ['safe:1|框内']);
  assert.deepEqual(vis.whitenState.hidden, []);
  assert.deepEqual(vis.whitenState.dropped, ['safe:2|框内']);
  assert.equal(vis.whitenLayerCount, 1);
  const psdVis = readBack(vis.buffer);
  assert.deepEqual(paintNames(psdVis), ['#01 涂白']);
  assert.deepEqual(paintHidden(psdVis), [false]);
  const rawVis = readPsdRaw(vis.buffer);
  assert.deepEqual(pixel(rawVis, PIX_GLYPH2), [0, 0, 0, 255], '未纳入隐藏层 → 框 2 字形保持黑色');
  assert.ok(vis.warnings.some((w) => /只纳入当前可见层/.test(w)));
});

test('R26 orderByTarget 顶部=最上层：反序/缺省 layers[id].order 兜底/默认 [safe, ...gen]', (t) => {
  const fx = fixture(t);
  build(fx); // prime cache

  // 页面目标顺序优先于 layers[id].order：safe:2(order=0) 仍在目标 1 的 safe:1(order=1) 之下。
  const pageOrder = build(fx, {
    whitenState: {
      state: makeState({
        orderByTarget: {},
        layers: { 'safe:1|框内': { visible: true, order: 1 }, 'safe:2|框内': { visible: true, order: 0 } },
      }),
      generativeLayers: [],
    },
  });
  assert.deepEqual(pageOrder.whitenState.order, ['safe:1|框内', 'safe:2|框内'], '页面目标顺序优先');
  assert.deepEqual(pageOrder.whitenState.psdOrder, ['safe:2|框内', 'safe:1|框内']);
  assert.deepEqual(paintNames(readBack(pageOrder.buffer)), ['#02 涂白', '#01 涂白']);

  // 同一目标内无 orderByTarget 时，layers[id].order 兜底：gen(order=0) 在 safe:1(order=1) 之上。
  const genFile = makeGenPng(fx.root);
  const ordered = build(fx, {
    whitenState: {
      state: makeState({
        orderByTarget: {},
        layers: {
          'safe:1|框内': { visible: true, order: 1 },
          'safe:2|框内': { visible: true, order: 1 },
          [GEN_ID]: { visible: true, order: 0 },
        },
      }),
      generativeLayers: [genRecord(genFile)],
    },
  });
  assert.deepEqual(ordered.whitenState.order, [GEN_ID, 'safe:1|框内', 'safe:2|框内'], 'order 兜底：order=0 在上');
  assert.deepEqual(ordered.whitenState.psdOrder, ['safe:2|框内', 'safe:1|框内', GEN_ID]);
  assert.deepEqual(paintNames(readBack(ordered.buffer)), ['#02 涂白', '#01 涂白', '#01 生成式（lama-manga-fp16）']);

  // 完全不写 layers/orderByTarget：默认全部可见 + 页面目标顺序
  const plain = build(fx, { whitenState: { state: { version: 1 }, generativeLayers: [] } });
  assert.deepEqual(plain.whitenState.order, ['safe:1|框内', 'safe:2|框内']);
  assert.deepEqual(plain.whitenState.hidden, []);
  assert.deepEqual(paintNames(readBack(plain.buffer)), ['#02 涂白', '#01 涂白']);
});

test('R26 有效可见性：categories 与逐层 visible 叠加（master 是派生值，不参与可见性）', (t) => {
  const fx = fixture(t);
  build(fx); // prime cache

  // 我们的合成图 Safe 层算法为 text（SafeBubble 失败回退 SafeText）→ 关闭 categories.text → 两层有效不可见
  // 前端在 mixed（有分类关闭）时会把 master 写成 false；不能因此隐藏其它仍开启分类的图层。
  const catOff = build(fx, {
    whitenState: {
      state: makeState({
        master: false,
        categories: { ...BASE_CATEGORIES, text: false },
        layers: { 'safe:1|框内': { visible: true }, 'safe:2|框内': { visible: true } },
        orderByTarget: {},
      }),
      generativeLayers: [],
    },
  });
  assert.deepEqual(catOff.whitenState.hidden, ['safe:1|框内', 'safe:2|框内'], '分类关闭 → 层为隐藏（逐层 visible 仍 true）');
  assert.equal(catOff.whitenState.order.length, 2);
  assert.deepEqual(paintHidden(readBack(catOff.buffer)), [true, true]);
  assert.deepEqual(pixel(readPsdRaw(catOff.buffer), PIX_GLYPH1), [0, 0, 0, 255], '分类关闭的层不进入合成图');

  // 分类关闭 + exportAll=false → 0 层、不创建「涂白」组
  const catOffVis = build(fx, {
    whitenExportAll: false,
    whitenState: {
      state: makeState({ master: false, categories: { ...BASE_CATEGORIES, text: false }, orderByTarget: {} }),
      generativeLayers: [],
    },
  });
  assert.equal(catOffVis.whitenLayerCount, 0);
  assert.deepEqual(catOffVis.whitenState.dropped.sort(), ['safe:1|框内', 'safe:2|框内'].sort());
  assert.equal(paintGroup(readBack(catOffVis.buffer)), null, '无可见层 → 不创建「涂白」组');
  assert.ok(catOffVis.warnings.some((w) => /没有可导出的图层/.test(w)));

  // master=false 但 categories 全 true（历史/派生值不同步）→ 以 categories 为准：全部可见
  const masterOnly = build(fx, {
    whitenState: {
      state: makeState({
        master: false,
        layers: { 'safe:1|框内': { visible: true }, 'safe:2|框内': { visible: true } },
        orderByTarget: {},
      }),
      generativeLayers: [],
    },
  });
  assert.deepEqual(masterOnly.whitenState.hidden, [], 'master=false 不应隐藏任何层（只看 categories）');
  assert.deepEqual(paintHidden(readBack(masterOnly.buffer)), [false, false]);
});

// ---------------------------------------------------------------------------
// 3. 生成式层
// ---------------------------------------------------------------------------
test('R26 生成式层：从 PNG 载入并写入「涂白」组；orderByTarget 决定上下；名称/几何正确', (t) => {
  const fx = fixture(t);
  build(fx); // prime cache
  const genFile = makeGenPng(fx.root);
  const state = makeState({
    layers: {
      'safe:1|框内': { visible: true, order: 1 },
      'safe:2|框内': { visible: true, order: 1 },
      [GEN_ID]: { visible: true, order: 0 },
    },
    orderByTarget: {
      '1|框内': [GEN_ID, 'safe:1|框内'], // 生成式在目标 1 最上
      '2|框内': ['safe:2|框内'],
    },
  });
  const built = build(fx, { whitenState: { state, generativeLayers: [genRecord(genFile)] } });
  assert.equal(built.whitenState.generativeLayers, 1);
  assert.equal(built.whitenState.safeLayers, 2);
  assert.deepEqual(built.whitenState.order, [GEN_ID, 'safe:1|框内', 'safe:2|框内']);
  assert.deepEqual(built.whitenState.psdOrder, ['safe:2|框内', 'safe:1|框内', GEN_ID]);
  const psd = readBack(built.buffer);
  // children bottom→top：目标 2 的 safe2 在最底；目标 1 的 safe1 在 gen 之下；gen 为最上层
  assert.deepEqual(paintNames(psd), ['#02 涂白', '#01 涂白', '#01 生成式（lama-manga-fp16）']);
  const genLayer = paintGroup(psd).children.at(-1);
  assert.equal(genLayer.left, 10);
  assert.equal(genLayer.top, 20);
  assert.equal(genLayer.right, 50);
  assert.equal(genLayer.bottom, 50);
  // PNG 像素内容进入图层（40×30 红色）
  const raw = readPsdRaw(built.buffer);
  const flat = [];
  const walk = (ls) => { for (const l of ls || []) { flat.push(l); if (l.children) walk(l.children); } };
  walk(raw.children);
  const genRaw = flat.find((l) => l.name === '#01 生成式（lama-manga-fp16）');
  assert.ok(genRaw.imageData, '生成式层应有 imageData');
  assert.equal(genRaw.imageData.width, 40);
  assert.equal(genRaw.imageData.height, 30);
  assert.deepEqual(Array.from(genRaw.imageData.data.slice(0, 4)), [250, 10, 10, 255]);
  // 合成预览包含生成式层（(20,30) = 红色）
  assert.deepEqual(pixel(raw, PIX_GEN), [250, 10, 10, 255]);
});

test('R27 生成式层默认顺序（无 orderByTarget）：[生成式..., hybrid, safe]（R26 旧默认 [safe, ...gen] 已按 R27 契约调整）与 layers[id].order 兜底', (t) => {
  const fx = fixture(t);
  build(fx);
  const genFile = makeGenPng(fx.root);
  const defaultState = { version: 1, categories: { ...BASE_CATEGORIES }, master: true, layers: {}, orderByTarget: {} };
  const def = build(fx, { whitenState: { state: defaultState, generativeLayers: [genRecord(genFile)] } });
  // R27 §1.1：无用户顺序时默认 [生成式层..., hybrid, safe]（top→bottom）→ children bottom→top: [safe2, safe1, gen]
  assert.deepEqual(def.whitenState.order, [GEN_ID, 'safe:1|框内', 'safe:2|框内']);
  assert.deepEqual(def.whitenState.psdOrder, ['safe:2|框内', 'safe:1|框内', GEN_ID]);
  assert.deepEqual(paintNames(readBack(def.buffer)), ['#02 涂白', '#01 涂白', '#01 生成式（lama-manga-fp16）']);

  // layers[id].order 兜底：同 kind 内按 order 排序（gen order=0 仍在该框最上）
  const orderedState = {
    ...defaultState,
    layers: { [GEN_ID]: { visible: true, order: 0 }, 'safe:1|框内': { visible: true, order: 1 } },
  };
  const ord = build(fx, { whitenState: { state: orderedState, generativeLayers: [genRecord(genFile)] } });
  assert.deepEqual(ord.whitenState.order, [GEN_ID, 'safe:1|框内', 'safe:2|框内'], 'order=0 的生成式层排到 safe 前');
  assert.deepEqual(paintNames(readBack(ord.buffer)), ['#02 涂白', '#01 涂白', '#01 生成式（lama-manga-fp16）']);
});

test('R26 生成式层隐藏/丢弃：exportAll=true 保留 hidden；false 不纳入；合成图跳过隐藏层', (t) => {
  const fx = fixture(t);
  build(fx);
  const genFile = makeGenPng(fx.root);
  const state = makeState({
    layers: {
      'safe:1|框内': { visible: true },
      'safe:2|框内': { visible: true },
      [GEN_ID]: { visible: false },
    },
    orderByTarget: { '1|框内': [GEN_ID, 'safe:1|框内'], '2|框内': ['safe:2|框内'] },
  });
  const all = build(fx, { whitenState: { state, generativeLayers: [genRecord(genFile)] } });
  assert.deepEqual(all.whitenState.hidden, [GEN_ID]);
  const psdAll = readBack(all.buffer);
  assert.deepEqual(paintNames(psdAll), ['#02 涂白', '#01 涂白', '#01 生成式（lama-manga-fp16）']);
  assert.deepEqual(paintHidden(psdAll), [false, false, true], '隐藏的生成式层保留 hidden');
  assert.deepEqual(pixel(readPsdRaw(all.buffer), PIX_GEN), [255, 255, 255, 255], '隐藏生成式层不进入合成图');

  const vis = build(fx, { whitenExportAll: false, whitenState: { state, generativeLayers: [genRecord(genFile)] } });
  assert.deepEqual(vis.whitenState.dropped, [GEN_ID]);
  assert.equal(vis.whitenState.generativeLayers, 0);
  assert.deepEqual(paintNames(readBack(vis.buffer)), ['#02 涂白', '#01 涂白']);

  // categories.generative=false → 生成式层有效不可见（同 master/category 规则）
  const cat = build(fx, {
    whitenState: {
      state: makeState({
        master: false, // mixed：仅生成式分类关闭
        categories: { ...BASE_CATEGORIES, generative: false },
        layers: { 'safe:1|框内': { visible: true }, 'safe:2|框内': { visible: true }, [GEN_ID]: { visible: true } },
        orderByTarget: { '1|框内': [GEN_ID, 'safe:1|框内'], '2|框内': ['safe:2|框内'] },
      }),
      generativeLayers: [genRecord(genFile)],
    },
  });
  assert.deepEqual(cat.whitenState.hidden, [GEN_ID]);
  assert.deepEqual(paintHidden(readBack(cat.buffer)), [false, false, true]);
});

test('R26 生成式层缺失/损坏：warning + 跳过，不影响 Safe 层与导出', (t) => {
  const fx = fixture(t);
  build(fx);
  const missing = path.join(fx.root, 'nope.png');
  const corrupt = path.join(fx.root, 'bad.png');
  fs.writeFileSync(corrupt, 'not-a-png');
  const state = makeState();
  const built = build(fx, {
    whitenState: {
      state,
      generativeLayers: [genRecord(missing), genRecord(corrupt, { id: 'gen:1|框内:other-model' })],
    },
  });
  assert.equal(built.whitenState.generativeLayers, 0);
  assert.equal(built.whitenState.safeLayers, 2);
  assert.ok(built.warnings.some((w) => /生成式.*读取失败/.test(w)));
  assert.deepEqual(paintNames(readBack(built.buffer)), ['#02 涂白', '#01 涂白']);
});

test('R26 生成式层按 target_label_key 归属 + 目标顺序（跨目标 / 仅生成式目标）', (t) => {
  const fx = fixture(t);
  build(fx);
  const genFile = makeGenPng(fx.root);
  const genId2 = 'gen:2|框内:lama-manga-fp16';
  const state = makeState({
    layers: {
      'safe:1|框内': { visible: true },
      'safe:2|框内': { visible: true },
      [genId2]: { visible: true },
    },
    orderByTarget: {
      '2|框内': [genId2, 'safe:2|框内'],
      '1|框内': ['safe:1|框内'],
    },
  });
  const built = build(fx, {
    whitenState: {
      state,
      generativeLayers: [genRecord(genFile, { id: genId2, target_label_key: '2|框内' })],
    },
  });
  // 页面目标顺序 [1,2] 优先于 orderByTarget 的 key 顺序（'2|框内' 在对象里先写）
  assert.deepEqual(built.whitenState.order, ['safe:1|框内', genId2, 'safe:2|框内']);
  assert.deepEqual(paintNames(readBack(built.buffer)), ['#02 涂白', '#02 生成式（lama-manga-fp16）', '#01 涂白']);
});

// ---------------------------------------------------------------------------
// 3.5 R27（task-101）hybrid 方法层
// ---------------------------------------------------------------------------
test('R27 Safe+Hybrid+Gen 顺序：默认 [生成式..., hybrid, safe]；旧 state 无 hybrid ID 时插到 safe 前；orderByTarget 原样保留；层名/几何正确', (t) => {
  const fx = fixture(t);
  build(fx); // prime Safe cache
  const genFile = makeGenPng(fx.root);
  const hyb1File = makeHybridPng(fx.root, 'hybrid-1.png', [10, 120, 240, 255], 60, 40);
  const hyb2File = makeHybridPng(fx.root, 'hybrid-2.png', [10, 200, 10, 255], 50, 30);
  const hybridLayers = [hybridRecord(hyb1File), hybridRecord(hyb2File, HYB2_EXTRA)];

  // A. 旧 R26 state：orderByTarget 只列 safe，无 hybrid ID → hybrid 默认插到该框首个 safe 之前；
  //    生成式层（state 已列）仍在 hybrid/safe 之上；未列出的生成式层按 R27 置顶（见下）。
  const oldState = makeState();
  const built = build(fx, {
    whitenState: { state: oldState, generativeLayers: [genRecord(genFile)], hybridLayers },
  });
  assert.deepEqual(
    built.whitenState.order,
    [GEN_ID, HYB1, 'safe:1|框内', HYB2, 'safe:2|框内'],
    '默认 [生成式..., hybrid, safe]（top→bottom）',
  );
  assert.deepEqual(built.whitenState.psdOrder, ['safe:2|框内', HYB2, 'safe:1|框内', HYB1, GEN_ID]);
  assert.equal(built.whitenState.safeLayers, 2);
  assert.equal(built.whitenState.hybridLayers, 2);
  assert.equal(built.whitenState.hybridAvailable, 2);
  assert.equal(built.whitenState.hybridVisible, 2);
  assert.equal(built.whitenState.hybridHidden, 0);
  assert.equal(built.whitenState.hybridDropped, 0);
  assert.equal(built.whitenState.generativeLayers, 1);
  assert.deepEqual(built.whitenState.hidden, []);
  assert.deepEqual(built.whitenState.dropped, []);
  const psd = readBack(built.buffer);
  assert.deepEqual(paintNames(psd), [
    '#02 涂白',
    '#02 混合模式（仅文字）',
    '#01 涂白',
    '#01 混合模式（整泡）',
    '#01 生成式（lama-manga-fp16）',
  ]);
  assert.deepEqual(paintHidden(psd), [false, false, false, false, false]);
  const hyb1Layer = paintGroup(psd).children.find((c) => c.name === '#01 混合模式（整泡）');
  const hyb2Layer = paintGroup(psd).children.find((c) => c.name === '#02 混合模式（仅文字）');
  assert.ok(hyb1Layer && hyb2Layer);
  assert.deepEqual([hyb1Layer.left, hyb1Layer.top, hyb1Layer.right, hyb1Layer.bottom], [180, 280, 240, 320]);
  assert.deepEqual([hyb2Layer.left, hyb2Layer.top, hyb2Layer.right, hyb2Layer.bottom], [640, 300, 690, 330]);
  const raw = readPsdRaw(built.buffer);
  assert.deepEqual(pixel(raw, [210, 300]), [10, 120, 240, 255], 'hybrid-b 像素进入合成（在 Safe 之上）');
  assert.deepEqual(pixel(raw, [665, 315]), [10, 200, 10, 255], 'hybrid-a 像素进入合成（在 Safe 之上）');

  // A2. 旧 R26 顺序 [safe, gen]（旧默认 Safe 在生成式之上）仍原样保留；新 hybrid 插到首个 safe 之前。
  const r26OrderState = makeState({
    orderByTarget: {
      '1|框内': ['safe:1|框内', GEN_ID],
      '2|框内': ['safe:2|框内'],
    },
  });
  const r26Ordered = build(fx, {
    whitenState: { state: r26OrderState, generativeLayers: [genRecord(genFile)], hybridLayers },
  });
  assert.deepEqual(r26Ordered.whitenState.order, [HYB1, 'safe:1|框内', GEN_ID, HYB2, 'safe:2|框内']);
  assert.deepEqual(paintNames(readBack(r26Ordered.buffer)), [
    '#02 涂白',
    '#02 混合模式（仅文字）',
    '#01 生成式（lama-manga-fp16）',
    '#01 涂白',
    '#01 混合模式（整泡）',
  ]);

  // B. 已有 orderByTarget（含 hybrid）时保留用户顺序（top→bottom），不重新插层。
  const explicitState = makeState({
    layers: {
      'safe:1|框内': { visible: true, order: 0 },
      'safe:2|框内': { visible: true, order: 1 },
      [HYB1]: { visible: true, order: 2 },
      [HYB2]: { visible: true, order: 3 },
      [GEN_ID]: { visible: true, order: 4 },
    },
    orderByTarget: {
      '1|框内': ['safe:1|框内', HYB1, GEN_ID],
      '2|框内': ['safe:2|框内', HYB2],
    },
  });
  const reordered = build(fx, {
    whitenState: { state: explicitState, generativeLayers: [genRecord(genFile)], hybridLayers },
  });
  assert.deepEqual(reordered.whitenState.order, ['safe:1|框内', HYB1, GEN_ID, 'safe:2|框内', HYB2]);
  assert.deepEqual(paintNames(readBack(reordered.buffer)), [
    '#02 混合模式（仅文字）',
    '#02 涂白',
    '#01 生成式（lama-manga-fp16）',
    '#01 混合模式（整泡）',
    '#01 涂白',
  ]);

  // C. 完全无用户顺序（无 orderByTarget/layers.order）：默认 [生成式..., hybrid, safe]。
  const defaultState = {
    version: 1,
    categories: { ...BASE_CATEGORIES },
    master: true,
    layers: {},
    orderByTarget: {},
  };
  const def = build(fx, {
    whitenState: { state: defaultState, generativeLayers: [genRecord(genFile)], hybridLayers },
  });
  assert.deepEqual(def.whitenState.order, [GEN_ID, HYB1, 'safe:1|框内', HYB2, 'safe:2|框内']);

  // D. hybrid-n 层名（仅文字·非气泡）：旧 state 无 hybrid ID → 插到 safe 前。
  const nHybrid = hybridRecord(hyb2File, { ...HYB2_EXTRA, algorithm: 'hybrid-n', hybridKind: 'n' });
  const nState = makeState({ orderByTarget: { '2|框内': ['safe:2|框内'] } });
  const nBuilt = build(fx, { whitenState: { state: nState, hybridLayers: [nHybrid] } });
  assert.deepEqual(nBuilt.whitenState.order, ['safe:1|框内', HYB2, 'safe:2|框内']);
  assert.deepEqual(paintNames(readBack(nBuilt.buffer)), ['#02 涂白', '#02 混合模式（仅文字·非气泡）', '#01 涂白']);
});

test('R27 hybrid 类别/逐层可见/组隐藏：hidden（全量保留）vs dropped（仅可见）；类别关闭与合成图', (t) => {
  const fx = fixture(t);
  build(fx);
  const hyb1File = makeHybridPng(fx.root, 'hybrid-vis-1.png', [10, 120, 240, 255], 60, 40);
  const hyb2File = makeHybridPng(fx.root, 'hybrid-vis-2.png', [10, 200, 10, 255], 50, 30);
  const hybridLayers = [hybridRecord(hyb1File), hybridRecord(hyb2File, HYB2_EXTRA)];
  const allLayers = {
    'safe:1|框内': { visible: true },
    'safe:2|框内': { visible: true },
    [HYB1]: { visible: true },
    [HYB2]: { visible: true },
  };
  const orderByTarget = {
    '1|框内': [HYB1, 'safe:1|框内'],
    '2|框内': [HYB2, 'safe:2|框内'],
  };
  const buildWith = (state, extra = {}) => build(fx, { whitenState: { state, hybridLayers }, ...extra });

  // 基准：两层 hybrid 可见 → 合成图中 hybrid 像素覆盖 Safe。
  const base = buildWith(makeState({ layers: allLayers, orderByTarget }));
  assert.deepEqual(base.whitenState.order, [HYB1, 'safe:1|框内', HYB2, 'safe:2|框内']);
  assert.deepEqual(paintNames(readBack(base.buffer)), [
    '#02 涂白',
    '#02 混合模式（仅文字）',
    '#01 涂白',
    '#01 混合模式（整泡）',
  ]);
  assert.deepEqual(pixel(readPsdRaw(base.buffer), [210, 300]), [10, 120, 240, 255]);
  assert.deepEqual(pixel(readPsdRaw(base.buffer), [665, 315]), [10, 200, 10, 255]);

  // 1) 逐层 visible=false + exportAll=true → 保留 hidden；顺序不变；隐藏层不参与合成。
  const layerHiddenState = makeState({
    layers: { ...allLayers, [HYB1]: { visible: false } },
    orderByTarget,
  });
  const layerHidden = buildWith(layerHiddenState);
  assert.deepEqual(layerHidden.whitenState.order, [HYB1, 'safe:1|框内', HYB2, 'safe:2|框内']);
  assert.deepEqual(layerHidden.whitenState.hidden, [HYB1]);
  assert.deepEqual(layerHidden.whitenState.dropped, []);
  assert.equal(layerHidden.whitenState.hybridLayers, 2);
  assert.equal(layerHidden.whitenState.hybridVisible, 1);
  assert.equal(layerHidden.whitenState.hybridHidden, 1);
  assert.equal(layerHidden.whitenState.hybridDropped, 0);
  const psdHidden = readBack(layerHidden.buffer);
  assert.deepEqual(paintNames(psdHidden), [
    '#02 涂白',
    '#02 混合模式（仅文字）',
    '#01 涂白',
    '#01 混合模式（整泡）',
  ]);
  assert.deepEqual(paintHidden(psdHidden), [false, false, false, true]);
  const rawHidden = readPsdRaw(layerHidden.buffer);
  assert.deepEqual(pixel(rawHidden, [210, 300]), [255, 255, 255, 255], '隐藏 hybrid 层不参与合成（露出可见 Safe）');
  assert.deepEqual(pixel(rawHidden, [665, 315]), [10, 200, 10, 255], '仍可见的 hybrid 层参与合成');

  // 2) 同一 state + whitenExportAll=false → 只纳入可见层；隐藏 hybrid 不写入（dropped）。
  const visOnly = buildWith(layerHiddenState, { whitenExportAll: false });
  assert.deepEqual(visOnly.whitenState.order, ['safe:1|框内', HYB2, 'safe:2|框内']);
  assert.deepEqual(visOnly.whitenState.dropped, [HYB1]);
  assert.deepEqual(visOnly.whitenState.hidden, []);
  assert.equal(visOnly.whitenState.hybridLayers, 1);
  assert.equal(visOnly.whitenState.hybridVisible, 1);
  assert.equal(visOnly.whitenState.hybridHidden, 0);
  assert.equal(visOnly.whitenState.hybridDropped, 1);
  assert.deepEqual(paintNames(readBack(visOnly.buffer)), ['#02 涂白', '#02 混合模式（仅文字）', '#01 涂白']);
  assert.deepEqual(paintHidden(readBack(visOnly.buffer)), [false, false, false]);
  assert.deepEqual(pixel(readPsdRaw(visOnly.buffer), [210, 300]), [255, 255, 255, 255]);
  assert.ok(visOnly.warnings.some((w) => /只纳入当前可见层/.test(w)));

  // 3) 类别：hybrid-b → bubble；关闭 bubble 只隐藏 hybrid-b（Safe/text 仍可见）。
  const catBubbleOff = buildWith(
    makeState({ layers: allLayers, orderByTarget, categories: { ...BASE_CATEGORIES, bubble: false } }),
  );
  assert.deepEqual(catBubbleOff.whitenState.hidden, [HYB1]);
  assert.equal(catBubbleOff.whitenState.hybridHidden, 1);
  assert.deepEqual(paintHidden(readBack(catBubbleOff.buffer)), [false, false, false, true]);
  assert.deepEqual(pixel(readPsdRaw(catBubbleOff.buffer), [210, 300]), [255, 255, 255, 255]);

  // 4) 类别：hybrid-a → text；关闭 text 会隐藏 hybrid-a（同类别 Safe 层也隐藏）。
  const catTextOff = buildWith(
    makeState({ layers: allLayers, orderByTarget, categories: { ...BASE_CATEGORIES, text: false } }),
  );
  assert.ok(catTextOff.whitenState.hidden.includes(HYB2), 'text 分类关闭 → hybrid-a 隐藏');
  assert.equal(catTextOff.whitenState.hybridHidden, 1);
  assert.equal(catTextOff.whitenState.hybridLayers, 2);

  // 5) 组眼睛（前端把该框所有子层 visible 写 false）：该框 hybrid + Safe 同时 hidden，其它框不受影响。
  const groupHiddenState = makeState({
    layers: {
      ...allLayers,
      [HYB1]: { visible: false },
      'safe:1|框内': { visible: false },
    },
    orderByTarget,
  });
  const groupHidden = buildWith(groupHiddenState);
  assert.deepEqual(groupHidden.whitenState.hidden, [HYB1, 'safe:1|框内']);
  assert.equal(groupHidden.whitenState.hybridHidden, 1);
  assert.equal(groupHidden.whitenState.hybridVisible, 1);
  assert.deepEqual(paintHidden(readBack(groupHidden.buffer)), [false, false, true, true]);
});

test('R27 state + whitenAlgorithm=hybrid：不再输出旧 hybrid 2 层；按 hybridLayers 每框方法层 + Safe 导出', (t) => {
  const fx = fixture(t);
  build(fx); // prime Safe cache
  const hyb1File = makeHybridPng(fx.root, 'hybrid-algo-1.png', [10, 120, 240, 255], 60, 40);
  const hyb2File = makeHybridPng(fx.root, 'hybrid-algo-2.png', [10, 200, 10, 255], 50, 30);
  const built = build(fx, {
    whitenAlgorithm: 'hybrid',
    whitenState: {
      state: makeState(),
      hybridLayers: [hybridRecord(hyb1File), hybridRecord(hyb2File, HYB2_EXTRA)],
    },
  });
  assert.equal(built.whitenAlgorithmUsed, 'bubble');
  assert.ok(built.warnings.some((w) => /存在 whiten state.*忽略 hybrid/.test(w)));
  assert.ok(built.warnings.some((w) => /不再额外生成旧 hybrid 2 层/.test(w)));
  assert.equal(built.whitenState.hybridLayers, 2);
  assert.equal(built.whitenLayerCount, 4, '2 Safe + 2 hybrid（不是旧 hybrid 2 层）');
  assert.deepEqual(built.whitenState.order, [HYB1, 'safe:1|框内', HYB2, 'safe:2|框内']);
  const names = paintNames(readBack(built.buffer));
  assert.deepEqual(names, ['#02 涂白', '#02 混合模式（仅文字）', '#01 涂白', '#01 混合模式（整泡）']);
  assert.ok(!names.includes('涂白·整泡（hybrid-b）'), 'state 页不再输出旧 hybrid 2 层');
  assert.ok(!names.includes('涂白·仅文字（hybrid-a/n）'), 'state 页不再输出旧 hybrid 2 层');
});

test('R27 缺 hybrid 缓存/层文件缺失降级：只 warning 并跳过 hybrid，不影响 Safe/Gen', (t) => {
  const fx = fixture(t);
  build(fx);
  const genFile = makeGenPng(fx.root);
  const state = makeState({
    layers: {
      'safe:1|框内': { visible: true },
      'safe:2|框内': { visible: true },
      [HYB1]: { visible: true },
      [GEN_ID]: { visible: true },
    },
    orderByTarget: {
      '1|框内': [GEN_ID, HYB1, 'safe:1|框内'],
      '2|框内': ['safe:2|框内'],
    },
  });

  // 计划没有 hybridLayers（Python 侧无缓存只 warning）：state 引用的 hybrid 层被跳过。
  const missing = build(fx, {
    whitenState: { state, generativeLayers: [genRecord(genFile)] },
  });
  assert.equal(missing.whitenState.hybridLayers, 0);
  assert.equal(missing.whitenState.hybridAvailable, 0);
  assert.equal(missing.whitenState.safeLayers, 2);
  assert.equal(missing.whitenState.generativeLayers, 1);
  assert.equal(missing.whitenState.hybridCacheKey, null);
  assert.ok(missing.warnings.some((w) => /hybrid.*(缓存缺失|hybridLayers)/.test(w)));
  assert.deepEqual(missing.whitenState.order, [GEN_ID, 'safe:1|框内', 'safe:2|框内']);
  assert.deepEqual(paintNames(readBack(missing.buffer)), ['#02 涂白', '#01 涂白', '#01 生成式（lama-manga-fp16）']);

  // 计划有 hybridLayers 但 PNG 缺失 → warning 跳过该层；Safe/Gen 正常。
  const broken = build(fx, {
    whitenState: {
      state,
      generativeLayers: [genRecord(genFile)],
      hybridLayers: [hybridRecord(path.join(fx.root, 'missing-hybrid.png'))],
    },
  });
  assert.equal(broken.whitenState.hybridLayers, 0);
  assert.equal(broken.whitenState.hybridAvailable, 1);
  assert.equal(broken.whitenState.safeLayers, 2);
  assert.equal(broken.whitenState.generativeLayers, 1);
  assert.ok(broken.warnings.some((w) => /混合模式.*读取失败/.test(w)));
  assert.deepEqual(broken.whitenState.order, [GEN_ID, 'safe:1|框内', 'safe:2|框内']);
});

test('R27 autoWhiten=false + state：复用 Safe 缓存并加载 hybridLayers；无 Safe 缓存仍导出 hybrid/生成式', (t) => {
  const fx = fixture(t);
  build(fx); // prime Safe cache（autoWhiten=true）
  const genFile = makeGenPng(fx.root);
  const hyb1File = makeHybridPng(fx.root, 'hybrid-auto-1.png', [10, 120, 240, 255], 60, 40);
  const hyb2File = makeHybridPng(fx.root, 'hybrid-auto-2.png', [10, 200, 10, 255], 50, 30);
  const hybridLayers = [hybridRecord(hyb1File), hybridRecord(hyb2File, HYB2_EXTRA)];
  const state = makeState({
    layers: {
      'safe:1|框内': { visible: true },
      'safe:2|框内': { visible: true },
      [GEN_ID]: { visible: true },
      [HYB1]: { visible: true },
      [HYB2]: { visible: true },
    },
    orderByTarget: {
      '1|框内': [GEN_ID, HYB1, 'safe:1|框内'],
      '2|框内': [HYB2, 'safe:2|框内'],
    },
  });

  // 有 Safe 缓存：复用缓存 + 同时加载 hybrid/生成式（不现算 Safe）。
  const cached = build(fx, {
    autoWhiten: false,
    whitenState: { state, generativeLayers: [genRecord(genFile)], hybridLayers },
  });
  assert.equal(cached.overlay.whitenCacheHit, true);
  assert.equal(cached.whitenState.safeLayers, 2);
  assert.equal(cached.whitenState.hybridLayers, 2);
  assert.equal(cached.whitenState.generativeLayers, 1);
  assert.deepEqual(cached.whitenState.order, [GEN_ID, HYB1, 'safe:1|框内', HYB2, 'safe:2|框内']);
  assert.deepEqual(paintNames(readBack(cached.buffer)), [
    '#02 涂白',
    '#02 混合模式（仅文字）',
    '#01 涂白',
    '#01 混合模式（整泡）',
    '#01 生成式（lama-manga-fp16）',
  ]);

  // 无 Safe 缓存（不同图片 sha → 不同 key）：不现算 Safe；仍按 state 导出 hybrid + 生成式。
  const noCache = build(fx, {
    autoWhiten: false,
    whitenCacheImageSha256: 'b'.repeat(64),
    whitenState: { state, generativeLayers: [genRecord(genFile)], hybridLayers },
  });
  assert.equal(noCache.overlay.whitenCacheHit, false);
  assert.equal(noCache.whitenState.safeLayers, 0);
  assert.equal(noCache.whitenState.hybridLayers, 2);
  assert.equal(noCache.whitenState.generativeLayers, 1);
  assert.ok(noCache.warnings.some((w) => /未启用 autoWhiten.*仅按 state 导出生成式层与 hybrid 层/.test(w)));
  assert.deepEqual(noCache.whitenState.order, [GEN_ID, HYB1, HYB2]);
  assert.deepEqual(paintNames(readBack(noCache.buffer)), [
    '#02 混合模式（仅文字）',
    '#01 混合模式（整泡）',
    '#01 生成式（lama-manga-fp16）',
  ]);
});

// ---------------------------------------------------------------------------
// 4. 兼容 / 覆盖
// ---------------------------------------------------------------------------
test('R26 无 state：旧行为（Safe 默认顺序、全部可见、无 whitenState 诊断）', (t) => {
  const fx = fixture(t);
  const built = build(fx);
  assert.equal(built.whitenState, null);
  assert.equal(built.whitenLayerCount, 2);
  assert.deepEqual(paintNames(readBack(built.buffer)), ['#01 涂白', '#02 涂白'], '旧顺序：manifest 层顺序（bottom→top）');
  assert.deepEqual(paintHidden(readBack(built.buffer)), [false, false]);
  assert.equal(built.overlay.whitenState, undefined);
});

test('R26/R27 state 模式（无 hybridLayers）：忽略 hybrid 算法 / perBox，按 Safe 每框层 + singleGroup 导出并给 warning', (t) => {
  const fx = fixture(t);
  build(fx); // prime cache
  const state = makeState();
  const built = build(fx, {
    whitenAlgorithm: 'hybrid',
    whitenLayerMode: 'perBox',
    whitenState: { state, generativeLayers: [] },
  });
  assert.equal(built.whitenAlgorithmUsed, 'bubble');
  assert.equal(built.whitenLayerModeUsed, 'singleGroup');
  assert.ok(built.warnings.some((w) => /存在 whiten state.*忽略 hybrid/.test(w)));
  assert.ok(built.warnings.some((w) => /存在 whiten state.*singleGroup/.test(w)));
  const psd = readBack(built.buffer);
  assert.ok(paintGroup(psd), '应有一个「涂白」组');
  assert.deepEqual(paintNames(psd), ['#02 涂白', '#01 涂白']);
  const textGroup = psd.children.find((c) => c.name === '框内');
  assert.ok(textGroup, 'perBox 被覆盖：文字仍是 框内 组');
  assert.equal(textGroup.children.length, 2);
  assert.ok(textGroup.children.every((c) => c.text), '文字层直接位于 框内 组下（无 perBox 子组）');
});

test('R26 autoWhiten=false + state：有缓存则复用 Safe 缓存层；无缓存则只导出生成式层', (t) => {
  const fx = fixture(t);
  build(fx); // prime cache with autoWhiten=true
  const genFile = makeGenPng(fx.root);
  const state = makeState({
    layers: {
      'safe:1|框内': { visible: true },
      'safe:2|框内': { visible: true },
      [GEN_ID]: { visible: true },
    },
    orderByTarget: { '1|框内': [GEN_ID, 'safe:1|框内'], '2|框内': ['safe:2|框内'] },
  });
  // 有缓存：复用（不现算）
  const cached = build(fx, { autoWhiten: false, whitenState: { state, generativeLayers: [genRecord(genFile)] } });
  assert.equal(cached.overlay.whitenCacheHit, true);
  assert.equal(cached.whitenState.safeLayers, 2);
  assert.equal(cached.whitenState.generativeLayers, 1);
  assert.deepEqual(paintNames(readBack(cached.buffer)), ['#02 涂白', '#01 涂白', '#01 生成式（lama-manga-fp16）']);

  // 无缓存（不同图片 sha → key 不同）：不现算 Safe；只导出生成式层
  const noCache = build(
    fx,
    {
      autoWhiten: false,
      whitenCacheImageSha256: 'b'.repeat(64),
      whitenState: { state, generativeLayers: [genRecord(genFile)] },
    },
  );
  assert.equal(noCache.overlay.whitenCacheHit, false);
  assert.equal(noCache.whitenState.safeLayers, 0);
  assert.equal(noCache.whitenState.generativeLayers, 1);
  assert.ok(noCache.warnings.some((w) => /未启用 autoWhiten.*仅按 state 导出生成式层/.test(w)));
  assert.deepEqual(paintNames(readBack(noCache.buffer)), ['#01 生成式（lama-manga-fp16）']);
});

test('R26 whitenStateByPage：按 pageName 匹配；不匹配的页不应用 state', (t) => {
  const fx = fixture(t);
  build(fx);
  const state = makeState({
    layers: { 'safe:1|框内': { visible: true }, 'safe:2|框内': { visible: false } },
  });
  const map = { [PAGE]: { state, generativeLayers: [] } };
  const matched = build(fx, { whitenStateByPage: map });
  assert.equal(matched.whitenState.enabled, true);
  assert.deepEqual(matched.whitenState.hidden, ['safe:2|框内']);
  const other = build(fx, { whitenStateByPage: map }, { pageName: '0002.png' });
  assert.equal(other.whitenState, null);
  assert.deepEqual(paintNames(readBack(other.buffer)), ['#01 涂白', '#02 涂白']);
});

// ---------------------------------------------------------------------------
// 5. CLI 端到端：--whiten-state-map / --no-whiten-export-all
// ---------------------------------------------------------------------------
function runCli(args) {
  const r = spawnSync(process.execPath, [CLI, ...args], {
    encoding: 'utf8',
    timeout: 120000,
    cwd: process.cwd(),
    env: { ...process.env },
  });
  return { code: r.status, stdout: r.stdout || '', stderr: r.stderr || '' };
}

function makeBubbleZip(root) {
  const pkg = path.join(root, 'pkg');
  const labelPlus = buildLabelPlus(
    {
      files: [{
        name: PAGE,
        labels: [
          { x: 0.25, y: 0.5, g: 1, content: '第1框译文' },
          { x: 0.75, y: 0.5, g: 1, content: '第2框译文' },
        ],
      }],
    },
    {
      fonts: {
        meta: { lang: 'zh-CN' },
        files: {
          [PAGE]: [
            { i: 1, poly: BOX1, box: BOX1, slid: 's_1', rank: 0, position_type: 1 },
            { i: 2, poly: BOX2, box: BOX2, slid: 's_2', rank: 1, position_type: 1 },
          ],
        },
      },
    }
  );
  const png = PNG.sync.write(IMAGE);
  writeTree(pkg, {
    [`images/${PAGE}`]: png,
    'translations/zh-CN.txt': labelPlus.standard,
    'translations/zh-CN.fonts.txt': labelPlus.fonts,
    'project.json': JSON.stringify({ name: 'R26 state CLI 测试', output_languages: [{ code: 'zh-CN', name: '简体中文' }] }),
  });
  return zipDir(pkg, path.join(root, 'pkg.zip'));
}

test('R26 CLI：--whiten-state-map + --no-whiten-export-all 端到端（顺序/隐藏/生成式）', (t) => {
  const root = tmpDir(t, 'r26-whiten-state-cli-');
  const zip = makeBubbleZip(root);
  const genFile = makeGenPng(root);
  const state = makeState({
    layers: {
      'safe:1|框内': { visible: true, order: 1 },
      'safe:2|框内': { visible: false, order: 1 },
      [GEN_ID]: { visible: true, order: 0 },
    },
    orderByTarget: {
      '1|框内': [GEN_ID, 'safe:1|框内'],
      '2|框内': ['safe:2|框内'],
    },
  });
  const plan = {
    version: 1,
    projectId: 'p_cli',
    pages: {
      [PAGE]: {
        fileId: 'f_cli',
        state,
        generativeLayers: [genRecord(genFile)],
      },
    },
  };
  const planPath = path.join(root, 'plan.json');
  fs.writeFileSync(planPath, JSON.stringify(plan), 'utf8');

  // 默认 whitenExportAll=true
  const outAll = path.join(root, 'out-all');
  const rAll = runCli([zip, '--out', outAll, '--auto-whiten', '--whiten-state-map', planPath, '--json']);
  assert.equal(rAll.code, 0, rAll.stderr + rAll.stdout);
  const psdAll = readBack(fs.readFileSync(path.join(outAll, '0001.psd')));
  assert.deepEqual(paintNames(psdAll), ['#02 涂白', '#01 涂白', '#01 生成式（lama-manga-fp16）']);
  assert.deepEqual(paintHidden(psdAll), [true, false, false]);
  const genLayer = paintGroup(psdAll).children.at(-1);
  assert.equal(genLayer.left, 10);
  assert.equal(genLayer.top, 20);

  // --no-whiten-export-all → 隐藏层不写入
  const outVis = path.join(root, 'out-vis');
  const rVis = runCli([zip, '--out', outVis, '--auto-whiten', '--no-whiten-export-all', '--whiten-state-map', planPath, '--json']);
  assert.equal(rVis.code, 0, rVis.stderr + rVis.stdout);
  const psdVis = readBack(fs.readFileSync(path.join(outVis, '0001.psd')));
  assert.deepEqual(paintNames(psdVis), ['#01 涂白', '#01 生成式（lama-manga-fp16）']);
  assert.deepEqual(paintHidden(psdVis), [false, false]);

  // --help 列出新选项
  const help = runCli(['--help']);
  assert.equal(help.code, 0);
  assert.match(help.stdout, /--whiten-state-map/);
  assert.match(help.stdout, /--no-whiten-export-all/);
  assert.match(help.stdout, /--whiten-export-all/);

  // 坏计划文件 → 清晰失败
  const bad = runCli([zip, '--out', path.join(root, 'out-bad'), '--whiten-state-map', path.join(root, 'missing.json')]);
  assert.equal(bad.code, 1);
  assert.match(bad.stderr, /--whiten-state-map 读取\/解析失败/);
});

test('R27 CLI：--whiten-state-map hybridLayers 端到端（Safe+Hybrid+Gen 顺序/隐藏/全量/统计）', (t) => {
  const root = tmpDir(t, 'r27-hybrid-state-cli-');
  const zip = makeBubbleZip(root);
  const genFile = makeGenPng(root);
  const hyb1File = makeHybridPng(root, 'hyb-cli-1.png', [10, 120, 240, 255], 60, 40);
  const hyb2File = makeHybridPng(root, 'hyb-cli-2.png', [10, 200, 10, 255], 50, 30);
  const hybKey = 'c'.repeat(64);
  const state = makeState({
    layers: {
      'safe:1|框内': { visible: true, order: 1 },
      'safe:2|框内': { visible: true, order: 1 },
      [GEN_ID]: { visible: true, order: 0 },
      [HYB1]: { visible: true, order: 0 },
      [HYB2]: { visible: false, order: 0 },
    },
    orderByTarget: {
      '1|框内': [GEN_ID, HYB1, 'safe:1|框内'],
      '2|框内': [HYB2, 'safe:2|框内'],
    },
  });
  const plan = {
    version: 1,
    projectId: 'p_cli_hybrid',
    pages: {
      [PAGE]: {
        fileId: 'f_cli_hybrid',
        state,
        generativeLayers: [genRecord(genFile)],
        hybridLayers: [hybridRecord(hyb1File), hybridRecord(hyb2File, HYB2_EXTRA)],
        hybridKey: hybKey,
      },
    },
  };
  const planPath = path.join(root, 'plan-hybrid.json');
  fs.writeFileSync(planPath, JSON.stringify(plan), 'utf8');

  // 默认 whitenExportAll=true：隐藏的 hybrid 层保留 hidden；顺序 = [gen, hybrid, safe] 的 state 顺序。
  const outAll = path.join(root, 'out-all');
  const rAll = runCli([zip, '--out', outAll, '--auto-whiten', '--whiten-state-map', planPath, '--json']);
  assert.equal(rAll.code, 0, rAll.stderr + rAll.stdout);
  const psdAll = readBack(fs.readFileSync(path.join(outAll, '0001.psd')));
  assert.deepEqual(paintNames(psdAll), [
    '#02 涂白',
    '#02 混合模式（仅文字）',
    '#01 涂白',
    '#01 混合模式（整泡）',
    '#01 生成式（lama-manga-fp16）',
  ]);
  assert.deepEqual(paintHidden(psdAll), [false, true, false, false, false]);
  const allOut = JSON.parse(rAll.stdout);
  const allState = allOut.outputs[0].overlay.whitenState;
  assert.equal(allState.safeLayers, 2);
  assert.equal(allState.hybridLayers, 2);
  assert.equal(allState.hybridAvailable, 2);
  assert.equal(allState.hybridHidden, 1);
  assert.equal(allState.hybridVisible, 1);
  assert.equal(allState.hybridDropped, 0);
  assert.equal(allState.generativeLayers, 1);
  assert.equal(allState.hybridCacheKey, hybKey);
  assert.deepEqual(allState.order, [GEN_ID, HYB1, 'safe:1|框内', HYB2, 'safe:2|框内']);

  // --no-whiten-export-all → 隐藏 hybrid 层不写入（dropped）。
  const outVis = path.join(root, 'out-vis');
  const rVis = runCli([zip, '--out', outVis, '--auto-whiten', '--no-whiten-export-all', '--whiten-state-map', planPath, '--json']);
  assert.equal(rVis.code, 0, rVis.stderr + rVis.stdout);
  const psdVis = readBack(fs.readFileSync(path.join(outVis, '0001.psd')));
  assert.deepEqual(paintNames(psdVis), [
    '#02 涂白',
    '#01 涂白',
    '#01 混合模式（整泡）',
    '#01 生成式（lama-manga-fp16）',
  ]);
  assert.deepEqual(paintHidden(psdVis), [false, false, false, false]);
  const visState = JSON.parse(rVis.stdout).outputs[0].overlay.whitenState;
  assert.equal(visState.hybridLayers, 1);
  assert.equal(visState.hybridDropped, 1);
  assert.equal(visState.hybridHidden, 0);
  assert.deepEqual(visState.dropped, [HYB2]);
});

// ---------------------------------------------------------------------------
// 3.9 R30：默认覆盖优先级（生成式 → 气泡 → 纯色/暗底 → 网点补点 → 仅文字）+ 删除单独层
// ---------------------------------------------------------------------------
test('R30 默认覆盖优先级：生成式→气泡→纯色/暗底→网点补点→仅文字；同优先级 hybrid 在 Safe 上；显式顺序保留', () => {
  const state = {
    version: 1,
    categories: { ...BASE_CATEGORIES },
    master: true,
    layers: {},
    orderByTarget: {},
  };
  const mk = (id, kind, targetKey, category) => ({ id, kind, targetKey, category, obj: {} });
  const safeEntries = [
    mk('safe:1|框内', 'safe', '1|框内', 'bubble'),
    mk('safe:2|框内', 'safe', '2|框内', 'text'),
    mk('safe:3|框内', 'safe', '3|框内', 'solid'),
    mk('safe:4|框内', 'safe', '4|框内', 'dot'),
  ];
  const hybridEntries = [
    mk('hybrid:1|框内', 'hybrid', '1|框内', 'text'),
    mk('hybrid:2|框内', 'hybrid', '2|框内', 'bubble'),
    mk('hybrid:3|框内', 'hybrid', '3|框内', 'bubble'),
    mk('hybrid:4|框内', 'hybrid', '4|框内', 'bubble'),
  ];
  const genEntries = [mk(GEN_ID, 'generative', '1|框内', 'generative')];
  const targetKeys = ['1|框内', '2|框内', '3|框内', '4|框内'];
  const planned = planWhitenStateEntries({
    state,
    exportAll: true,
    safeEntries,
    hybridEntries,
    genEntries,
    targetKeys,
    labels: [],
  });
  assert.deepEqual(planned.orderedIds, [
    GEN_ID,
    'safe:1|框内',
    'hybrid:1|框内',
    'hybrid:2|框内',
    'safe:2|框内',
    'hybrid:3|框内',
    'safe:3|框内',
    'hybrid:4|框内',
    'safe:4|框内',
  ]);

  // 用户显式顺序（orderByTarget）原样保留，不被默认优先级重排
  const explicit = {
    ...state,
    orderByTarget: {
      '1|框内': ['hybrid:1|框内', GEN_ID, 'safe:1|框内'],
      '2|框内': ['safe:2|框内', 'hybrid:2|框内'],
    },
  };
  const explicitPlanned = planWhitenStateEntries({
    state: explicit,
    exportAll: true,
    safeEntries,
    hybridEntries,
    genEntries,
    targetKeys,
    labels: [],
  });
  assert.deepEqual(explicitPlanned.orderedIds.slice(0, 5), [
    'hybrid:1|框内',
    GEN_ID,
    'safe:1|框内',
    'safe:2|框内',
    'hybrid:2|框内',
  ]);
});

test('R30 planWhitenStateEntries：deletedLayers 只剔除所属单独层，其它层/组保留', () => {
  const state = {
    version: 1,
    categories: { ...BASE_CATEGORIES },
    master: true,
    layers: {},
    orderByTarget: {},
    deletedLayers: [GEN_ID, 'hybrid:2|框内', 'safe:4|框内'],
  };
  const mk = (id, kind, targetKey, category) => ({ id, kind, targetKey, category, obj: {} });
  const planned = planWhitenStateEntries({
    state,
    exportAll: true,
    safeEntries: [
      mk('safe:1|框内', 'safe', '1|框内', 'bubble'),
      mk('safe:2|框内', 'safe', '2|框内', 'text'),
      mk('safe:4|框内', 'safe', '4|框内', 'dot'),
    ],
    hybridEntries: [
      mk('hybrid:1|框内', 'hybrid', '1|框内', 'bubble'),
      mk('hybrid:2|框内', 'hybrid', '2|框内', 'text'),
    ],
    genEntries: [mk(GEN_ID, 'generative', '1|框内', 'generative')],
    targetKeys: ['1|框内', '2|框内', '4|框内'],
    labels: [],
  });
  assert.deepEqual(planned.orderedIds, [
    'hybrid:1|框内',
    'safe:1|框内',
    'safe:2|框内',
  ]);
  assert.deepEqual(planned.hiddenIds, []);
  assert.deepEqual(planned.droppedIds, []);
});

test('R30 state.deletedLayers 集成：被删的生成式/hybrid 单独层不写入 PSD，Safe 与框内其它层保留', (t) => {
  const fx = fixture(t);
  build(fx);
  const genFile = makeGenPng(fx.root);
  const hyb1File = makeHybridPng(fx.root, 'hybrid-1.png', [10, 120, 240, 255], 60, 40);
  const hyb2File = makeHybridPng(fx.root, 'hybrid-2.png', [10, 200, 10, 255], 50, 30);
  const state = { ...makeState(), deletedLayers: [GEN_ID, HYB2] };
  const built = build(fx, {
    whitenState: {
      state,
      generativeLayers: [genRecord(genFile)],
      hybridLayers: [hybridRecord(hyb1File), hybridRecord(hyb2File, HYB2_EXTRA)],
    },
  });
  assert.deepEqual(built.whitenState.order, [HYB1, 'safe:1|框内', 'safe:2|框内']);
  assert.equal(built.whitenState.generativeLayers, 0);
  assert.equal(built.whitenState.hybridLayers, 1);
  assert.equal(built.whitenState.safeLayers, 2);
  assert.deepEqual(paintNames(readBack(built.buffer)), [
    '#02 涂白',
    '#01 涂白',
    '#01 混合模式（整泡）',
  ]);
  assert.equal(paintGroup(readBack(built.buffer)).children.length, 3);
});
