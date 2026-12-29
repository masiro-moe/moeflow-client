/**
 * task-313：涂白预计算缓存（whiten-cache.mjs）+ 导出复用单测。
 *  - key 单点/稳定/敏感项（图像 sha/宽高、框几何、范围、算法/填充/容差/contract/seedPad/effPpi）
 *  - 不敏感项：译文/字体/字号/颜色/方向/layerMode/x/y（anchor）
 *  - manifest/overlay/layers 写盘、原子 rename、损坏 → miss
 *  - psd-builder 命中缓存跳过计算、PSD 与现算逐字节一致、corrupt 后自动重算
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  CACHE_VERSION,
  buildWhitenCachePlan,
  buildWhitenCacheSignature,
  whitenCacheKeyFromSignature,
  readWhitenCacheEntry,
  lookupWhitenCache,
  loadWhitenCacheForExport,
  clearWhitenCache,
  listWhitenCacheEntries,
  findCachedEntriesForFile,
  writeWhitenCacheEntry,
  normalizeWhitenSettings,
} from '../lib/whiten-cache.mjs';
import { runPageWhiten, WHITEN_VERSION } from '../lib/whiten.mjs';
import { buildPagePsd, normalizeOptions } from '../lib/psd-builder.mjs';
import { decodeImageBuffer } from '../lib/image.mjs';
import { tmpDir, readBack, readPsdRaw } from './helpers.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const EVAL_JSON = path.resolve(HERE, 'fixtures', 'whiten_edge_eval', 'eval_samples.json');

const W = 900, H = 700;
const CX = 450, CY = 350, RX = 210, RY = 140, THICK = 6;
const POLY = [0.28, 0.28, 0.72, 0.28, 0.72, 0.72, 0.28, 0.72];

function makeBubble() {
  const data = new Uint8ClampedArray(W * H * 4);
  for (let i = 0; i < W * H; i++) { data[i * 4] = 255; data[i * 4 + 1] = 255; data[i * 4 + 2] = 255; data[i * 4 + 3] = 255; }
  const inside = (x, y) => ((x - CX) / RX) ** 2 + ((y - CY) / RY) ** 2 <= 1;
  const onOutline = (x, y) => {
    const d1 = Math.sqrt(((x - CX) / RX) ** 2 + ((y - CY) / RY) ** 2);
    const d2 = Math.sqrt(((x - CX) / (RX - THICK)) ** 2 + ((y - CY) / (RY - THICK)) ** 2);
    return d1 <= 1 && d2 >= 1;
  };
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) if (onOutline(x, y)) { const o = (y * W + x) * 4; data[o] = 0; data[o + 1] = 0; data[o + 2] = 0; }
  const glyphs = [[410, 310, 26, 34], [410, 350, 26, 10], [410, 366, 26, 10], [450, 310, 26, 34], [450, 350, 26, 10], [450, 366, 26, 10]];
  for (const [gx, gy, gw, gh] of glyphs) for (let y = gy; y < gy + gh; y++) for (let x = gx; x < gx + gw; x++) { const o = (y * W + x) * 4; data[o] = 0; data[o + 1] = 0; data[o + 2] = 0; }
  return { width: W, height: H, data };
}

function makeLabel(overrides = {}) {
  const i = overrides.i ?? 1;
  const font = { poly: POLY, box: [0.28, 0.28, 0.72, 0.72], slid: `s_${i}`, rank: i - 1, position_type: 1, ...(overrides.font || {}) };
  return { i, pos: i, x: 0.5, y: 0.5, group: overrides.group ?? '框内', contents: overrides.contents ?? '译文', font, ...(overrides.label || {}) };
}

const IMG = makeBubble();
const SHA = 'a'.repeat(64);
const IMAGE = { sha256: SHA, width: W, height: H };
const baseWhiten = { algorithm: 'bubble', fill: 'bubble', tolerance: 16, contract: 2, seedPad: 4, range: '框内' };

test('key：稳定/单点；含算法版本/cache 版本/effPpi；不含 layerMode、字体/字号/方向/译文/anchor', () => {
  const labels = [makeLabel()];
  const p1 = buildWhitenCachePlan({ image: IMAGE, labels, whiten: baseWhiten, effPpi: 72 });
  const p2 = buildWhitenCachePlan({ image: { ...IMAGE }, labels: [makeLabel()], whiten: { ...baseWhiten }, effPpi: 72 });
  assert.equal(p1.key, p2.key);
  assert.equal(p1.key, whitenCacheKeyFromSignature(p1.signature));
  assert.equal(p1.signature.cacheVersion, CACHE_VERSION);
  assert.equal(p1.signature.algorithmVersion, WHITEN_VERSION);
  assert.equal(p1.signature.whiten.textureAuto, true, 'R25：签名含 textureAuto（调用方默认 true）');
  assert.equal(p1.signature.whiten.experimental, false);
  // 框中位置(anchor x/y)、译文、字体、字号、方向、layerMode 不参与 key
  const variant = makeLabel({ contents: '完全不同的译文', label: { x: 0.1, y: 0.9 }, font: { dir: 'vertical', of: '黑体', rf: '宋体', rw: 'B' } });
  const p3 = buildWhitenCachePlan({ image: IMAGE, labels: [variant], whiten: { ...baseWhiten, layerMode: 'perBox' }, effPpi: 72 });
  assert.equal(p3.key, p1.key);
  // 范围排序不影响 key（规范化排序? 保持数组顺序；顺序变化（框内,框外 -> 框外,框内）会不同；范围集合本身变化→不同）
  const inOutA = buildWhitenCachePlan({ image: IMAGE, labels, whiten: { ...baseWhiten, range: '框内,框外' }, effPpi: 72 });
  const inOutB = buildWhitenCachePlan({ image: IMAGE, labels, whiten: { ...baseWhiten, range: '框外,框内' }, effPpi: 72 });
  assert.equal(inOutA.key, inOutB.key, '范围顺序不应改变 key');
});

test('key：敏感项（图像 sha/尺寸、框几何、范围、算法、填充、容差、contract、seedPad、effPpi）', () => {
  const labels = [makeLabel()];
  const base = buildWhitenCachePlan({ image: IMAGE, labels, whiten: baseWhiten, effPpi: 72 }).key;
  const k = (o) => buildWhitenCachePlan({ image: o.image ?? IMAGE, labels: o.labels ?? labels, whiten: o.whiten ?? baseWhiten, effPpi: o.effPpi ?? 72 }).key;
  assert.notEqual(k({ image: { ...IMAGE, sha256: 'b'.repeat(64) } }), base);
  assert.notEqual(k({ image: { ...IMAGE, width: W + 1 } }), base);
  assert.notEqual(k({ image: { ...IMAGE, height: H + 1 } }), base);
  assert.notEqual(k({ labels: [makeLabel({ font: { poly: [0.27, 0.28, 0.72, 0.28, 0.72, 0.72, 0.27, 0.72] } }) ] }), base);
  assert.notEqual(k({ labels: [makeLabel({ font: { slid: 's_other' } })] }), base);
  assert.notEqual(k({ labels: [makeLabel({ font: { position_type: 2 } })] }), base);
  assert.notEqual(k({ whiten: { ...baseWhiten, range: '框内,框外' } }), base);
  assert.notEqual(k({ whiten: { ...baseWhiten, algorithm: 'text' } }), base);
  assert.notEqual(k({ whiten: { ...baseWhiten, fill: 'white' } }), base);
  assert.notEqual(k({ whiten: { ...baseWhiten, tolerance: 24 } }), base);
  assert.notEqual(k({ whiten: { ...baseWhiten, contract: 3 } }), base);
  assert.notEqual(k({ whiten: { ...baseWhiten, seedPad: 6 } }), base);
  // R19：纯色底涂白 / 网点透明气泡实验开关必须进入 key（切换 → 重新计算，不命中旧缓存）
  assert.notEqual(k({ whiten: { ...baseWhiten, solidBg: false } }), base);
  assert.notEqual(k({ whiten: { ...baseWhiten, experimental: true } }), base);
  // R25：textureAuto（网点/半透明自动修复）进 key；默认 true 与显式 true 等价；与 experimental 独立
  assert.equal(k({ whiten: { ...baseWhiten, textureAuto: true } }), base);
  assert.notEqual(k({ whiten: { ...baseWhiten, textureAuto: false } }), base);
  assert.notEqual(
    k({ whiten: { ...baseWhiten, textureAuto: false } }),
    k({ whiten: { ...baseWhiten, experimental: true } }),
  );
  assert.notEqual(
    k({ whiten: { ...baseWhiten, solidBg: false } }),
    k({ whiten: { ...baseWhiten, experimental: true } }),
  );
  assert.notEqual(k({ effPpi: 144 }), base);
  // 坐标/框几何相同但 font.box 的归一化精度/表示差异 → 同一几何 key 稳定
  assert.equal(k({}), base);
});

test('key：无 slid 的旧输入用 i 兜底；无几何（skip）也纳入目标引用', () => {
  const noSlid = { ...makeLabel(), font: { poly: POLY, box: [0.28, 0.28, 0.72, 0.72] } };
  const a = buildWhitenCachePlan({ image: IMAGE, labels: [noSlid], whiten: baseWhiten, effPpi: 72 });
  const b = buildWhitenCachePlan({ image: IMAGE, labels: [{ ...noSlid, i: 2, pos: 2 }], whiten: baseWhiten, effPpi: 72 });
  assert.notEqual(a.key, b.key);
  assert.equal(a.signature.boxes[0].i, 1);
  const noGeom = { ...makeLabel(), font: { slid: 's_1', rank: 0, position_type: 1 } };
  const c = buildWhitenCachePlan({ image: IMAGE, labels: [noGeom], whiten: baseWhiten, effPpi: 72 });
  assert.equal(c.signature.boxes[0].vertices, null);
  assert.notEqual(c.key, a.key);
});

test('缓存写入：manifest/overlay.png/layers/*.png；原子（无 .tmp/.old）；命中与导出还原等价', (t) => {
  const cacheRoot = path.join(tmpDir(t, 'whiten-cache-'), 'export_browser', 'whiten');
  const labels = [makeLabel()];
  const plan = buildWhitenCachePlan({ image: IMAGE, labels, whiten: baseWhiten, effPpi: 72 });
  const result = runPageWhiten({ image: IMG, labels, rangeGroups: ['框内'], options: { algorithm: 'bubble', fill: 'bubble', tolerance: 16, contractPx: 2, seedPadPx: 4 } });
  assert.equal(result.layers.length, 1);
  const manifest = writeWhitenCacheEntry({ cacheRoot, plan, imageSha256: SHA, image: IMG, result, projectId: 'p1', fileId: 'f1', durationMs: 12 });
  assert.equal(manifest.key, plan.key);
  assert.equal(manifest.partial, false);
  assert.equal(manifest.whiten.solidBg, true, 'R19：manifest 记录 solidBg（默认常开）');
  assert.equal(manifest.whiten.experimental, false);
  assert.equal(manifest.whiten.textureAuto, true, 'R25：manifest 记录 textureAuto（默认 true）');
  assert.equal(manifest.layers.length, 1);
  assert.deepEqual(manifest.boxes[0].algorithm, 'bubble');
  assert.equal(manifest.boxes[0].slid, 's_1');
  assert.equal(manifest.boxes[0].rank, 0);
  assert.equal(manifest.boxes[0].position_type, 1);
  assert.ok(manifest.boxes[0].coverage >= 0.9);
  assert.ok(manifest.boxes[0].maskPx > 1000);
  assert.equal(manifest.boxes[0].fallback, null);
  assert.ok(manifest.boxes[0].layer && manifest.boxes[0].layer.startsWith('layers/'));
  const dir = path.join(cacheRoot, plan.key);
  for (const f of ['manifest.json', 'overlay.png', manifest.layers[0].path]) assert.ok(fs.existsSync(path.join(dir, f)), f);
  assert.deepEqual(fs.readdirSync(cacheRoot).sort(), [plan.key], '无残留 .tmp/.old');
  // 命中读取
  const found = lookupWhitenCache(cacheRoot, plan);
  assert.equal(found.hit, true);
  assert.equal(found.manifest.key, plan.key);
  assert.equal(readWhitenCacheEntry(cacheRoot, plan.key).key, plan.key);
  // 导出还原：layers 与现算 mask 等价（逐像素）
  const restored = loadWhitenCacheForExport({ cacheRoot, plan });
  assert.equal(restored.hit, true);
  assert.equal(restored.result.layers.length, result.layers.length);
  assert.equal(restored.result.info.solidBg, true);
  assert.equal(restored.result.info.experimental, false);
  assert.equal(restored.result.info.textureAuto, true);
  const rl = restored.result.layers[0];
  const ol = result.layers[0];
  assert.equal(rl.labelKey, ol.labelKey);
  assert.equal(rl.algorithm, ol.algorithm);
  assert.equal(rl.maskPx, ol.maskPx);
  assert.equal(rl.left, ol.left);
  assert.equal(rl.top, ol.top);
  assert.deepEqual(Array.from(rl.imageData.data), Array.from(ol.imageData.data));
  // 按页查询
  assert.equal(findCachedEntriesForFile(cacheRoot, 'p1', 'f1').length, 1);
  assert.equal(findCachedEntriesForFile(cacheRoot, 'p1', 'other').length, 0);
  // clear
  const cleared = clearWhitenCache(cacheRoot, { projectId: 'p1', fileId: 'f1' });
  assert.equal(cleared.cleared, 1);
  assert.equal(listWhitenCacheEntries(cacheRoot).length, 0);
});

test('损坏 / 缺文件 / 版本不符 → miss；force/重写可恢复', (t) => {
  const cacheRoot = path.join(tmpDir(t, 'whiten-cache-corrupt-'), 'whiten');
  const labels = [makeLabel()];
  const plan = buildWhitenCachePlan({ image: IMAGE, labels, whiten: baseWhiten, effPpi: 72 });
  const result = runPageWhiten({ image: IMG, labels, rangeGroups: ['框内'], options: { algorithm: 'bubble', fill: 'bubble', tolerance: 16, contractPx: 2, seedPadPx: 4 } });
  writeWhitenCacheEntry({ cacheRoot, plan, imageSha256: SHA, image: IMG, result });
  const dir = path.join(cacheRoot, plan.key);
  const mpath = path.join(dir, 'manifest.json');
  const good = fs.readFileSync(mpath, 'utf8');
  // 1) 坏 JSON
  fs.writeFileSync(mpath, '{bad');
  assert.equal(readWhitenCacheEntry(cacheRoot, plan.key), null);
  assert.equal(lookupWhitenCache(cacheRoot, plan).hit, false);
  // 修复后 2) 缺 overlay
  fs.writeFileSync(mpath, good);
  const ov = path.join(dir, 'overlay.png');
  const ovBytes = fs.readFileSync(ov);
  fs.rmSync(ov);
  assert.equal(lookupWhitenCache(cacheRoot, plan).hit, false, '缺 overlay 必须 miss');
  // 3) overlay 内容被改（sha 不符）
  fs.writeFileSync(ov, Buffer.concat([ovBytes, Buffer.from([0])]));
  assert.equal(lookupWhitenCache(cacheRoot, plan).hit, false, 'overlay 内容损坏必须 miss');
  // 4) 版本不符
  fs.writeFileSync(ov, ovBytes);
  const m = JSON.parse(good); m.algorithmVersion = 'old-version'; fs.writeFileSync(mpath, JSON.stringify(m));
  assert.equal(readWhitenCacheEntry(cacheRoot, plan.key), null);
  // 5) R25 schema 变化：旧 cacheVersion（whiten-cache-v2，无 textureAuto）→ miss
  const mOld = JSON.parse(good); mOld.cacheVersion = 'whiten-cache-v2'; delete mOld.whiten.textureAuto;
  fs.writeFileSync(mpath, JSON.stringify(mOld));
  assert.equal(readWhitenCacheEntry(cacheRoot, plan.key), null, '旧 schema 缓存必须 miss');
  // 重写恢复
  writeWhitenCacheEntry({ cacheRoot, plan, imageSha256: SHA, image: IMG, result });
  assert.equal(lookupWhitenCache(cacheRoot, plan).hit, true);
});

test('导出复用（psd-builder）：首次 miss 写缓存、二次 hit 跳过计算；PSD/涂白层逐字节一致；损坏后自动重算', (t) => {
  const cacheRoot = path.join(tmpDir(t, 'whiten-cache-builder-'), 'whiten');
  const labels = [makeLabel({ group: '框内', contents: '测试译文' })];
  const baseOptions = {
    autoWhiten: true, whitenRange: '框内', whitenLayerMode: 'singleGroup', rasterText: false,
    whitenCacheDir: cacheRoot, whitenCacheImageSha256: SHA,
  };
  const b1 = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: baseOptions });
  assert.equal(b1.overlay.whitenCacheHit, false, '首次应为 miss（并写缓存）');
  assert.ok(b1.overlay.whitenCacheKey && /^[0-9a-f]{64}$/.test(b1.overlay.whitenCacheKey));
  assert.equal(b1.overlay.layers.length, 1);
  assert.equal(b1.whitenLayerCount, 1);
  assert.equal(readBack(b1.buffer).children.map((c) => c.name).join(','), 'bg,涂白,框内');
  const key = b1.overlay.whitenCacheKey;
  assert.ok(fs.existsSync(path.join(cacheRoot, key, 'manifest.json')));
  assert.ok(fs.existsSync(path.join(cacheRoot, key, 'overlay.png')));

  const b2 = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: baseOptions });
  assert.equal(b2.overlay.whitenCacheHit, true, '第二次应命中缓存');
  assert.equal(b2.overlay.whitenCacheKey, key);
  assert.equal(b2.overlay.layers.length, 1);
  assert.deepEqual(b2.overlay.layers, b1.overlay.layers);
  assert.equal(Buffer.compare(Buffer.from(b1.buffer), Buffer.from(b2.buffer)), 0, '命中缓存 vs 现算 PSD 必须逐字节一致');
  // 合成图/涂白层像素一致
  const raw1 = readPsdRaw(b1.buffer);
  const raw2 = readPsdRaw(b2.buffer);
  assert.deepEqual(Array.from(raw2.imageData.data), Array.from(raw1.imageData.data));

  // perBox 命中：缓存层按 labelKey 匹配进 #NN 子组
  const b3 = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: { ...baseOptions, whitenLayerMode: 'perBox' } });
  assert.equal(b3.overlay.whitenCacheHit, true, 'layerMode 不参与 key → perBox 也能命中同一缓存');
  assert.equal(b3.overlay.layerMode, 'perBox');
  assert.equal(b3.whitenLayerModeUsed, 'perBox');
  const psd3 = readBack(b3.buffer);
  assert.deepEqual(psd3.children.map((c) => c.name), ['bg', '框内']);
  assert.deepEqual(psd3.children[1].children[0].children.map((c) => c.name), ['#01 涂白', '测试译文']);

  // 损坏 manifest → 自动重算（miss）并恢复缓存
  fs.writeFileSync(path.join(cacheRoot, key, 'manifest.json'), '{broken');
  const b4 = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: baseOptions });
  assert.equal(b4.overlay.whitenCacheHit, false, '损坏缓存 → 现算');
  assert.equal(Buffer.compare(Buffer.from(b4.buffer), Buffer.from(b1.buffer)), 0);
  const b5 = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: baseOptions });
  assert.equal(b5.overlay.whitenCacheHit, true, '重算后写回缓存 → 下次命中');
});

test('normalizeWhitenSettings：范围/默认；非 autoWhiten 无缓存路径不受影响', () => {
  const s = normalizeWhitenSettings({ algorithm: 'text', fill: 'white', tolerance: '24', contract: 3, seedPad: 6, rangeGroups: '框内, 框外' });
  assert.equal(s.algorithm, 'text');
  assert.equal(s.fill, 'white');
  assert.equal(s.tolerance, 24);
  assert.equal(s.contract, 3);
  assert.equal(s.seedPad, 6);
  assert.deepEqual(s.range, ['框内', '框外']);
  const d = normalizeWhitenSettings({});
  assert.equal(d.algorithm, 'bubble');
  assert.equal(d.fill, 'bubble');
  // R19：solidBg 调用方默认 true；experimental 默认 false；别名/字符串归一
  assert.equal(d.solidBg, true);
  assert.equal(d.experimental, false);
  // R25：textureAuto 调用方默认 true；与 experimental（pattern）独立；别名/字符串归一
  assert.equal(d.textureAuto, true);
  assert.equal(normalizeWhitenSettings({ textureAuto: false }).textureAuto, false);
  assert.equal(normalizeWhitenSettings({ textureAuto: 'false' }).textureAuto, false);
  assert.equal(normalizeWhitenSettings({ textureAuto: 0 }).textureAuto, false);
  assert.equal(normalizeWhitenSettings({ textureAuto: 'maybe' }).textureAuto, true);
  assert.equal(normalizeWhitenSettings({ whitenTextureAuto: false }).textureAuto, false);
  assert.equal(normalizeWhitenSettings({ whiten_texture_auto: false }).textureAuto, false);
  assert.equal(normalizeWhitenSettings({ experimental: true }).textureAuto, true, 'experimental 只影响 pattern-bubble');
  assert.equal(normalizeWhitenSettings({ textureAuto: false }).experimental, false, 'textureAuto 不开启 pattern-bubble');
  assert.equal(normalizeWhitenSettings({ solidBg: false }).solidBg, false);
  assert.equal(normalizeWhitenSettings({ solidBg: 'false' }).solidBg, false);
  assert.equal(normalizeWhitenSettings({ solidBg: 0 }).solidBg, false);
  assert.equal(normalizeWhitenSettings({ solidBg: 'maybe' }).solidBg, true);
  assert.equal(normalizeWhitenSettings({ whitenSolidBg: false }).solidBg, false);
  assert.equal(normalizeWhitenSettings({ whiten_solid_bg: false }).solidBg, false);
  assert.equal(normalizeWhitenSettings({ experimental: true }).experimental, true);
  assert.equal(normalizeWhitenSettings({ whitenExperimental: true }).experimental, true);
  assert.equal(d.fallback, 'text');
  assert.deepEqual(d.range, ['框内']);
  // 未开启 autoWhiten / 未传 cacheDir → 不读写缓存（whitenCacheHit=null）
  const labels = [makeLabel()];
  const built = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: { autoWhiten: false, rasterText: false } });
  assert.equal(built.overlay.enabled, false);
  assert.equal(built.overlay.whitenCacheHit, undefined);
  const built2 = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: { autoWhiten: true, rasterText: false } });
  assert.equal(built2.overlay.whitenCacheHit, null);
});

test('R19：psd-builder 透传 whitenSolidBg（默认 true / 别名 / --no-whiten-solid-bg）并进缓存 key', (t) => {
  // normalizeOptions：调用方默认 true；显式 false / 别名 / snake_case 均识别
  assert.equal(normalizeOptions({}).whitenSolidBg, true);
  assert.equal(normalizeOptions({ autoWhiten: true }).whitenSolidBg, true);
  assert.equal(normalizeOptions({ whitenSolidBg: false }).whitenSolidBg, false);
  assert.equal(normalizeOptions({ solidBg: false }).whitenSolidBg, false);
  assert.equal(normalizeOptions({ whiten_solid_bg: false }).whitenSolidBg, false);
  assert.equal(normalizeOptions({ whitenSolidBg: 'true' }).whitenSolidBg, true);
  assert.equal(normalizeOptions({ autoWhiten: true, whitenExperimental: true }).whitenExperimental, true);

  const cacheRoot = path.join(tmpDir(t, 'whiten-cache-r19-'), 'whiten');
  const labels = [makeLabel({ group: '框内', contents: '测试译文' })];
  const base = {
    autoWhiten: true, whitenRange: '框内', whitenLayerMode: 'singleGroup', rasterText: false,
    whitenCacheDir: cacheRoot, whitenCacheImageSha256: SHA,
  };
  const on = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: base });
  assert.equal(on.overlay.solidBg, true, '默认开启 solidBg');
  assert.equal(on.overlay.experimental, false);
  const onKey = on.overlay.whitenCacheKey;
  const manifestOn = JSON.parse(fs.readFileSync(path.join(cacheRoot, onKey, 'manifest.json'), 'utf8'));
  assert.equal(manifestOn.whiten.solidBg, true);
  assert.equal(manifestOn.whiten.experimental, false);

  // 关闭 solidBg → 不同 key；不命中「默认 true」的旧缓存，重新计算并写新 entry
  const off = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: { ...base, whitenSolidBg: false } });
  assert.equal(off.overlay.solidBg, false);
  assert.equal(off.overlay.whitenCacheHit, false);
  assert.notEqual(off.overlay.whitenCacheKey, onKey);
  const manifestOff = JSON.parse(fs.readFileSync(path.join(cacheRoot, off.overlay.whitenCacheKey, 'manifest.json'), 'utf8'));
  assert.equal(manifestOff.whiten.solidBg, false);

  // 切回默认 true → 再次命中先前 true 缓存（而不是 false 缓存）
  const again = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: base });
  assert.equal(again.overlay.whitenCacheHit, true);
  assert.equal(again.overlay.whitenCacheKey, onKey);

  // experimental 切换同样进 key
  const exp = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: { ...base, whitenExperimental: true } });
  assert.notEqual(exp.overlay.whitenCacheKey, onKey);
  assert.equal(exp.overlay.experimental, true);
  const manifestExp = JSON.parse(fs.readFileSync(path.join(cacheRoot, exp.overlay.whitenCacheKey, 'manifest.json'), 'utf8'));
  assert.equal(manifestExp.whiten.experimental, true);
  assert.equal(manifestExp.whiten.solidBg, true);
});

// ---------------------------------------------------------------------------
// Round25（task-93）：whitenTextureAuto（网点/半透明框自动修复，默认 true）
// ---------------------------------------------------------------------------
test('R25：缓存 manifest/恢复保留 textureAuto、S1（patch）/纯色自动填充层元数据与 textColor', (t) => {
  const cacheRoot = path.join(tmpDir(t, 'whiten-cache-r25-meta-'), 'whiten');
  const labels = [makeLabel()];
  const plan = buildWhitenCachePlan({
    image: IMAGE, labels, whiten: { ...baseWhiten, textureAuto: true, experimental: false }, effPpi: 72,
  });
  assert.equal(plan.signature.whiten.textureAuto, true);
  assert.equal(plan.signature.whiten.experimental, false);
  // 假结果：模拟 core 在 textureAuto=true 下给出的 S1（patch，保底纹）与平涂灰/纯色自动填充（solid-bg-fill）层
  const data1 = new Uint8ClampedArray(4 * 4 * 4);
  for (let i = 0; i < 4 * 4; i++) { data1[i * 4] = 200; data1[i * 4 + 1] = 200; data1[i * 4 + 2] = 200; data1[i * 4 + 3] = 255; }
  const data2 = new Uint8ClampedArray(4 * 4 * 4);
  for (let i = 0; i < 4 * 4; i++) { data2[i * 4] = 10; data2[i * 4 + 1] = 10; data2[i * 4 + 2] = 10; data2[i * 4 + 3] = 255; }
  const targetsList = [
    { index: 1, slid: 's_1', rank: 0, position_type: 1, group: '框内', labelKey: 'k1' },
    { index: 2, slid: 's_2', rank: 1, position_type: 1, group: '框内', labelKey: 'k2' },
  ];
  const result = {
    layers: [
      {
        index: 1, labelKey: 'k1', group: '框内', algorithm: 'text', fallback: null, fillHex: '#c8c8c8', fillMode: 'patch',
        experiment: 'S1', experimentalKind: 'texture-patch', reason: 'experimental-s1', texturePreserved: true, textColor: '#000000',
        left: 100, top: 100, right: 104, bottom: 104, imageData: { width: 4, height: 4, data: data1 },
        maskPx: 16, inkPx: 3, coverage: 0.5, bbox: { x0: 100, y0: 100, x1: 104, y1: 104 }, warnings: [], safeBubble: null,
      },
      {
        index: 2, labelKey: 'k2', group: '框内', algorithm: 'bubble', fallback: null, fillHex: '#0a0a0a', fillMode: 'solid',
        experiment: 'solid-bg-fill', experimentalKind: 'flat-bg-auto-text', reason: 'experimental-solid-bg-fill',
        texturePreserved: false, textColor: '#FFFFFF', left: 120, top: 100, right: 124, bottom: 104,
        imageData: { width: 4, height: 4, data: data2 }, maskPx: 16, inkPx: 2, coverage: 0.5,
        bbox: { x0: 120, y0: 100, x1: 124, y1: 104 }, warnings: [], safeBubble: null,
      },
    ],
    warnings: [], skipped: [], targetsList,
  };
  const manifest = writeWhitenCacheEntry({ cacheRoot, plan, imageSha256: SHA, image: IMG, result, projectId: 'p1', fileId: 'f1' });
  assert.equal(manifest.whiten.textureAuto, true);
  assert.equal(manifest.whiten.experimental, false);
  // 层：textColor / fillMode / S1 元数据全部保留
  const ml0 = manifest.layers[0], ml1 = manifest.layers[1];
  assert.equal(ml0.textColor, '#000000');
  assert.equal(ml0.fillMode, 'patch');
  assert.equal(ml0.experiment, 'S1');
  assert.equal(ml0.experimentalKind, 'texture-patch');
  assert.equal(ml0.reason, 'experimental-s1');
  assert.equal(ml0.texturePreserved, true);
  assert.equal(ml0.algorithm, 'text');
  assert.equal(ml1.textColor, '#FFFFFF');
  assert.equal(ml1.experiment, 'solid-bg-fill');
  assert.equal(ml1.experimentalKind, 'flat-bg-auto-text');
  assert.equal(ml1.reason, 'experimental-solid-bg-fill');
  assert.equal(ml1.texturePreserved, false);
  // boxes：textColor / experiment / reason 保留
  const mb0 = manifest.boxes[0];
  assert.equal(mb0.textColor, '#000000');
  assert.equal(mb0.experiment, 'S1');
  assert.equal(mb0.fillMode, 'patch');
  assert.equal(mb0.reason, 'experimental-s1');
  assert.equal(manifest.boxes[1].textColor, '#FFFFFF');
  assert.equal(manifest.boxes[1].experiment, 'solid-bg-fill');

  // 缓存命中恢复：层数据/元数据/纯色填充逐项还原
  const restored = loadWhitenCacheForExport({ cacheRoot, plan });
  assert.equal(restored.hit, true);
  const info = restored.result.info;
  assert.equal(info.textureAuto, true);
  assert.equal(info.experimental, false);
  const rl0 = restored.result.layers[0], rl1 = restored.result.layers[1];
  assert.equal(rl0.textColor, '#000000');
  assert.equal(rl0.fillMode, 'patch');
  assert.equal(rl0.experiment, 'S1');
  assert.equal(rl0.experimentalKind, 'texture-patch');
  assert.equal(rl0.reason, 'experimental-s1');
  assert.equal(rl0.texturePreserved, true);
  assert.equal(rl1.textColor, '#FFFFFF');
  assert.equal(rl1.fillMode, 'solid');
  assert.equal(rl1.experiment, 'solid-bg-fill');
  assert.equal(rl1.experimentalKind, 'flat-bg-auto-text');
  assert.equal(info.layers[0].textColor, '#000000');
  assert.equal(info.layers[0].texturePreserved, true);
  assert.equal(info.layers[1].textColor, '#FFFFFF');
  assert.deepEqual(Array.from(rl0.imageData.data), Array.from(data1));
  assert.deepEqual(Array.from(rl1.imageData.data), Array.from(data2));
});

test('R25：psd-builder 透传 whitenTextureAuto（默认 true / 显式 false / 别名）并进缓存 key/manifest', (t) => {
  // normalizeOptions：默认 true；别名/显式 false 识别
  assert.equal(normalizeOptions({}).whitenTextureAuto, true);
  assert.equal(normalizeOptions({ whitenTextureAuto: false }).whitenTextureAuto, false);
  assert.equal(normalizeOptions({ textureAuto: false }).whitenTextureAuto, false);
  assert.equal(normalizeOptions({ whiten_texture_auto: 'off' }).whitenTextureAuto, false);

  const cacheRoot = path.join(tmpDir(t, 'whiten-cache-r25-'), 'whiten');
  const labels = [makeLabel({ group: '框内', contents: '测试译文' })];
  const base = {
    autoWhiten: true, whitenRange: '框内', whitenLayerMode: 'singleGroup', rasterText: false,
    whitenCacheDir: cacheRoot, whitenCacheImageSha256: SHA,
  };
  const on = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: base });
  assert.equal(on.overlay.textureAuto, true);
  assert.equal(on.overlay.experimental, false);
  assert.equal(on.whiten.textureAuto, true, 'whiten metadata 输出 textureAuto');
  assert.equal(on.whiten.experimental, false);
  const onKey = on.overlay.whitenCacheKey;
  const manifestOn = JSON.parse(fs.readFileSync(path.join(cacheRoot, onKey, 'manifest.json'), 'utf8'));
  assert.equal(manifestOn.whiten.textureAuto, true);
  assert.equal(manifestOn.whiten.experimental, false);

  // 命中缓存：info.textureAuto 保持 true（不因恢复丢失）
  const hit = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: base });
  assert.equal(hit.overlay.whitenCacheHit, true);
  assert.equal(hit.overlay.textureAuto, true);
  assert.equal(hit.whiten.textureAuto, true);
  assert.equal(hit.overlay.whitenCacheKey, onKey);

  // 显式关闭 → 新 key、不命中默认 true 缓存；manifest/metadata 均记录 false
  const off = buildPagePsd({
    image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'],
    options: { ...base, whitenTextureAuto: false },
  });
  assert.equal(off.overlay.textureAuto, false);
  assert.equal(off.whiten.textureAuto, false);
  assert.equal(off.overlay.whitenCacheHit, false);
  assert.notEqual(off.overlay.whitenCacheKey, onKey);
  const manifestOff = JSON.parse(fs.readFileSync(path.join(cacheRoot, off.overlay.whitenCacheKey, 'manifest.json'), 'utf8'));
  assert.equal(manifestOff.whiten.textureAuto, false);
  assert.equal(manifestOff.whiten.experimental, false);

  // 切回默认 true → 再次命中先前 true 缓存
  const again = buildPagePsd({ image: IMG, labels, allLabels: labels, groupOrder: ['框内', '框外'], options: base });
  assert.equal(again.overlay.whitenCacheHit, true);
  assert.equal(again.overlay.whitenCacheKey, onKey);
});

// ---------------------------------------------------------------------------
// Round25 追加：autoOutside（框外自动注记；默认 auto = solidBg || textureAuto）
// ---------------------------------------------------------------------------
function makeOutsideLabel(overrides = {}) {
  return makeLabel({
    i: 2, group: '框外',
    font: {
      poly: [0.05, 0.05, 0.2, 0.05, 0.2, 0.2, 0.05, 0.2],
      box: [0.05, 0.05, 0.2, 0.2], slid: 's_out', rank: 1, position_type: 2,
    },
    ...overrides,
  });
}

test('R25 追加：autoOutside 解析（auto=true/false/on/off）；默认 auto 时框外 label 进签名，显式 false 复旧', () => {
  // normalize：默认 null=auto，解析 = solidBg || textureAuto（调用方默认均为 true → true）
  const d = normalizeWhitenSettings({});
  assert.equal(d.autoOutside, null);
  assert.equal(d.autoOutsideResolved, true);
  assert.equal(d.autoOutsideMode, 'auto');
  const autoFalse = normalizeWhitenSettings({ solidBg: false, textureAuto: false });
  assert.equal(autoFalse.autoOutside, null);
  assert.equal(autoFalse.autoOutsideResolved, false);
  assert.equal(normalizeWhitenSettings({ autoOutside: false }).autoOutsideResolved, false);
  assert.equal(normalizeWhitenSettings({ autoOutside: false }).autoOutsideMode, 'off');
  assert.equal(normalizeWhitenSettings({ autoOutside: true, solidBg: false, textureAuto: false }).autoOutsideResolved, true);
  assert.equal(normalizeWhitenSettings({ autoOutside: true, solidBg: false, textureAuto: false }).autoOutsideMode, 'on');
  // 显式 false 优先于 solidBg/textureAuto=true；显式 true 优先于二者 false
  assert.equal(normalizeWhitenSettings({ autoOutside: false, solidBg: true, textureAuto: true }).autoOutsideResolved, false);
  // 别名 / 字符串 / 非法值 → auto
  assert.equal(normalizeWhitenSettings({ whitenAutoOutside: false }).autoOutside, false);
  assert.equal(normalizeWhitenSettings({ whiten_auto_outside: 'off' }).autoOutside, false);
  assert.equal(normalizeWhitenSettings({ auto_outside: 'on' }).autoOutside, true);
  assert.equal(normalizeWhitenSettings({ autoOutside: 'auto' }).autoOutside, null);
  assert.equal(normalizeWhitenSettings({ autoOutside: 'maybe' }).autoOutside, null);
  // 只有 textureAuto/solidBg 任一开启时 auto 才解析 true
  assert.equal(normalizeWhitenSettings({ solidBg: false, textureAuto: true }).autoOutsideResolved, true);
  assert.equal(normalizeWhitenSettings({ solidBg: true, textureAuto: false }).autoOutsideResolved, true);

  const inside = makeLabel({ i: 1 });
  const outside = makeOutsideLabel();
  const labels = [inside, outside];
  const plan = (whiten) => buildWhitenCachePlan({ image: IMAGE, labels, whiten: { ...baseWhiten, ...whiten }, effPpi: 72 });
  // 默认 auto（solidBg/textureAuto 默认 true）→ 框内 + 框外都进签名
  const pAuto = plan({});
  assert.equal(pAuto.signature.boxes.length, 2);
  const outBox = pAuto.signature.boxes.find((b) => b.position_type === 2);
  assert.ok(outBox && outBox.outsideAuto === true && outBox.slid === 's_out');
  assert.ok(pAuto.signature.boxes.some((b) => b.position_type === 1 && b.outsideAuto === undefined));
  assert.equal(pAuto.signature.whiten.autoOutside, null);
  assert.equal(pAuto.signature.whiten.autoOutsideResolved, true);
  // 显式 false → 框外不成为 target/不进签名；key 不同
  const pOff = plan({ autoOutside: false });
  assert.equal(pOff.signature.boxes.length, 1);
  assert.equal(pOff.signature.whiten.autoOutside, false);
  assert.equal(pOff.signature.whiten.autoOutsideResolved, false);
  assert.notEqual(pOff.key, pAuto.key);
  // solidBg=false + textureAuto=false（auto 解析 false）→ 也不含框外；与显式 false 隔离（显式值入 key）
  const pAutoFalse = plan({ solidBg: false, textureAuto: false });
  assert.equal(pAutoFalse.signature.boxes.length, 1);
  assert.equal(pAutoFalse.signature.whiten.autoOutsideResolved, false);
  assert.notEqual(pAutoFalse.key, pOff.key);
  // 显式 true（即使 solidBg/textureAuto 都关）→ 含框外；mode=on 与 auto 隔离
  const pOn = plan({ autoOutside: true, solidBg: false, textureAuto: false });
  assert.equal(pOn.signature.boxes.length, 2);
  assert.equal(pOn.signature.whiten.autoOutsideResolved, true);
  const pAutoOnBoth = plan({ autoOutside: true });
  assert.notEqual(pAutoOnBoth.key, pAuto.key, '显式 true（mode=on）与默认 auto（mode=auto）隔离');
  // 框外几何变化：默认 auto 下 key 变化；显式 false 下 key 不变（框外不参与）
  const outsideMoved = makeOutsideLabel({
    font: {
      poly: [0.06, 0.05, 0.24, 0.05, 0.24, 0.22, 0.06, 0.22],
      box: [0.06, 0.05, 0.24, 0.22], slid: 's_out', rank: 1, position_type: 2,
    },
  });
  const planMoved = (whiten) => buildWhitenCachePlan({ image: IMAGE, labels: [inside, outsideMoved], whiten: { ...baseWhiten, ...whiten }, effPpi: 72 });
  assert.notEqual(planMoved({}).key, pAuto.key);
  assert.equal(planMoved({ autoOutside: false }).key, pOff.key);
});

test('R25 追加：缓存 manifest/恢复记录 autoOutside 解析+模式；框外层（D1）随缓存恢复', (t) => {
  const cacheRoot = path.join(tmpDir(t, 'whiten-cache-r25-auto-outside-'), 'whiten');
  const labels = [makeLabel({ i: 1 }), makeOutsideLabel()];
  const plan = buildWhitenCachePlan({ image: IMAGE, labels, whiten: { ...baseWhiten }, effPpi: 72 });
  // 模拟 core：框外 D1 接受（layer）+ 框内 skip
  const data1 = new Uint8ClampedArray(4 * 4 * 4);
  for (let i = 0; i < 4 * 4; i++) { data1[i * 4] = 4; data1[i * 4 + 1] = 4; data1[i * 4 + 2] = 4; data1[i * 4 + 3] = 255; }
  const targetsList = [
    { index: 1, slid: 's_1', rank: 0, position_type: 1, group: '框内', labelKey: 'k_in' },
    { index: 2, slid: 's_out', rank: 1, position_type: 2, group: '框外', labelKey: 'k_out' },
  ];
  const result = {
    layers: [{
      index: 2, labelKey: 'k_out', group: '框外', algorithm: 'text', fallback: null, fillHex: '#040404', fillMode: 'solid',
      experiment: 'dark-bright-erase', experimentalKind: 'dark-bg-white-text', reason: 'experimental-dark-bright-erase',
      texturePreserved: false, textColor: '#FFFFFF', left: 10, top: 10, right: 14, bottom: 14,
      imageData: { width: 4, height: 4, data: data1 }, maskPx: 16, inkPx: 2, coverage: 0.5,
      bbox: { x0: 10, y0: 10, x1: 14, y1: 14 }, warnings: [], safeBubble: null,
    }],
    warnings: [], skipped: [{ index: 1, slid: 's_1', rank: 0, position_type: 1, group: '框内', labelKey: 'k_in', reason: 'not-dark-flat-bg', warnings: [] }],
    targetsList,
  };
  const manifest = writeWhitenCacheEntry({ cacheRoot, plan, imageSha256: SHA, image: IMG, result });
  assert.equal(manifest.whiten.autoOutside, true);
  assert.equal(manifest.whiten.autoOutsideMode, 'auto');
  assert.equal(manifest.boxes.length, 2);
  assert.ok(manifest.boxes.some((b) => b.position_type === 2 && b.group === '框外' && b.experiment === 'dark-bright-erase' && b.textColor === '#FFFFFF'));
  const restored = loadWhitenCacheForExport({ cacheRoot, plan });
  assert.equal(restored.hit, true);
  assert.equal(restored.result.info.autoOutside, true);
  assert.equal(restored.result.info.autoOutsideMode, 'auto');
  assert.equal(restored.result.targets, 2);
  const out = restored.result.layers.find((l) => l.group === '框外');
  assert.ok(out && out.experiment === 'dark-bright-erase' && out.textColor === '#FFFFFF' && out.fillMode === 'solid');
  // 显式 false 的 plan 不会命中默认缓存，manifest 记录解析 false / mode off
  const planOff = buildWhitenCachePlan({ image: IMAGE, labels, whiten: { ...baseWhiten, autoOutside: false }, effPpi: 72 });
  assert.notEqual(planOff.key, plan.key);
  assert.notEqual(lookupWhitenCache(cacheRoot, planOff).hit, true);
  const manifestOff = writeWhitenCacheEntry({
    cacheRoot, plan: planOff, imageSha256: SHA, image: IMG,
    result: { layers: [], warnings: [], skipped: [], targetsList: [] },
  });
  assert.equal(manifestOff.whiten.autoOutside, false);
  assert.equal(manifestOff.whiten.autoOutsideMode, 'off');
});

test('R25 追加：框外 S1 命中仍进 boxes/layers（真实 0014#3）；框外风险框未命中不污染统计（POC 样本存在才跑）', (t) => {
  if (!fs.existsSync(EVAL_JSON)) { t.skip('POC 样本不存在（eval_samples.json）'); return; }
  const pages = JSON.parse(fs.readFileSync(EVAL_JSON, 'utf8')).pages;
  const page = pages.find((x) => x.book === 'oniichan' && x.page === '0014.jpg');
  if (!page) { t.skip('eval_samples 缺 oniichan/0014.jpg'); return; }
  const sTone = page.sources.find((x) => x.rank === 3); // 框外 S1（真实 0014#3）
  const sRisk = page.sources.find((x) => x.rank === 2); // 框外风险框（仍应拒绝）
  if (!sTone || !sRisk) { t.skip('eval_samples 缺 0014 #2/#3'); return; }
  assert.equal(sTone.position_type, 2, '0014#3 应为框外');
  assert.equal(sRisk.position_type, 2, '0014#2 应为框外');
  const img = decodeImageBuffer(fs.readFileSync(page.image), page.image);
  const mkLabel = (s) => ({
    i: s.rank + 1, pos: s.rank + 1, x: s.x, y: s.y, group: s.position_type === 2 ? '框外' : '框内',
    contents: s.content || '',
    font: { slid: s.slid, poly: s.vertices, rank: s.rank, position_type: s.position_type },
  });
  const labels = [mkLabel(sTone), mkLabel(sRisk)];
  const image = { sha256: '9'.repeat(64), width: img.width, height: img.height };
  const plan = buildWhitenCachePlan({ image, labels, whiten: { ...baseWhiten }, effPpi: 72 });
  const result = runPageWhiten({
    image: img, labels, rangeGroups: ['框内'],
    options: { algorithm: 'bubble', fill: 'bubble', solidBg: true, textureAuto: true, experimental: false, tolerance: 16, contractPx: 2, seedPadPx: 4 },
  });
  // 前置：core 接受框外 S1（0014#3），拒绝框外风险框（0014#2），两者都带 outsideAuto 标记
  assert.equal(result.layers.length, 1);
  assert.equal(result.layers[0].outsideAuto, true, 'core 已给接受 S1 layer 打 outsideAuto 标记');
  assert.equal(result.layers[0].experiment, 'ink-only-patch');
  assert.equal(result.layers[0].fillMode, 'patch');
  assert.equal(result.info.layers.length, 1);
  assert.equal(result.info.layers[0].outsideAuto, true, 'core 已给 info.layers 打 outsideAuto 标记');
  assert.equal(result.skipped.length, 1);
  assert.equal(result.skipped[0].outsideAuto, true, '框外风险框 skip 带 outsideAuto 标记');
  assert.ok(result.skipped[0].reason);
  const cacheRoot = path.join(tmpDir(t, 'whiten-cache-r25-outside-s1-'), 'whiten');
  const manifest = writeWhitenCacheEntry({ cacheRoot, plan, imageSha256: image.sha256, image: img, result });
  // 只保留接受的框外 S1 层/box；框外风险框未命中不进 boxes/skipped；partial 不因此为 true
  assert.equal(manifest.partial, false);
  assert.equal(manifest.targets, 1);
  assert.equal(manifest.boxes.length, 1);
  assert.equal(manifest.boxes[0].outsideAuto, true);
  assert.equal(manifest.boxes[0].position_type, 2);
  assert.equal(manifest.boxes[0].group, '框外');
  assert.equal(manifest.boxes[0].algorithm, 'text');
  assert.equal(manifest.boxes[0].fillMode, 'patch');
  assert.equal(manifest.boxes[0].experiment, 'ink-only-patch');
  assert.equal(manifest.boxes[0].texturePreserved, true);
  assert.equal(manifest.skipped.length, 0);
  assert.equal(manifest.outsideAutoSkipped, 1);
  assert.equal(manifest.layers.length, 1);
  assert.equal(manifest.layers[0].outsideAuto, true);
  assert.equal(manifest.layers[0].fillMode, 'patch');
  assert.equal(manifest.layers[0].experiment, 'ink-only-patch');
  assert.equal(manifest.whiten.autoOutside, true);
  // 缓存恢复：保留 accepted outside 层/box 与标记；未命中框外仍不出现；outsideAutoSkipped 保留
  const restored = loadWhitenCacheForExport({ cacheRoot, plan });
  assert.equal(restored.hit, true);
  assert.equal(restored.result.layers.length, 1);
  assert.equal(restored.result.layers[0].outsideAuto, true);
  assert.equal(restored.result.layers[0].fillMode, 'patch');
  assert.equal(restored.result.targetsList.length, 1);
  assert.equal(restored.result.targetsList[0].outsideAuto, true);
  assert.equal(restored.result.info.targets, 1);
  assert.equal(restored.result.info.skipped.length, 0);
  assert.equal(restored.result.info.outsideAutoSkipped, 1);
  assert.equal(restored.result.info.layers[0].outsideAuto, true);
  assert.equal(restored.result.info.layers[0].experiment, 'ink-only-patch');
});
