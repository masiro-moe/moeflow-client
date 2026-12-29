/**
 * 涂白预计算缓存（task-313 / export-browser 后端）。
 *
 * - Key 单点由本模块生成/校验：cacheVersion + algorithmVersion + 图像 sha256/宽高 + 目标框几何
 *   （slid/rank/position_type/vertices）+ 涂白范围 + 涂白设置（algorithm/fill/solidBg/experimental/
 *   textureAuto/tolerance/contract/fallback/seedPad）+ effPpi；**不含**译文/字体/字号/文字方向/图层分组模式。
 * - 缓存目录：`<cacheRoot>/<key>/{manifest.json, overlay.png, layers/NN.png}`；写临时目录后原子 rename。
 * - manifest 记录 signature + 每个文件的 sha256/bytes；读取时校验（损坏/缺文件/版本不符 → miss）。
 * - 导出命中时用 loadWhitenCacheForExport() 直接还原 runPageWhiten 等价结果，跳过 SafeBubble 计算。
 */
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { PNG } from 'pngjs';
import { WHITEN_VERSION, WHITEN_DEFAULTS, polygonOfLabel } from './whiten.mjs';

// R19：签名新增 solidBg（纯色底涂白，默认 true）；schema 变化 → 旧缓存全部失效。
// R25：签名/manifest 新增 textureAuto（网点/半透明框自动修复 S1，调用方默认 true；engine 默认 false）。
//      textureAuto 与 experimental（pattern-bubble 整泡白填，默认 false）独立；schema 变化 → 旧缓存不命中。
export const CACHE_VERSION = 'whiten-cache-v3';
export const CACHE_ROOT_REL = path.join('cache', 'export_browser', 'whiten');
export const KEY_RE = /^[0-9a-f]{64}$/;

function sha256Hex(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex');
}

/** 稳定 JSON（对象 key 排序；数组保序） */
export function stableStringify(value) {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return '[' + value.map((v) => stableStringify(v)).join(',') + ']';
  const keys = Object.keys(value).sort();
  return '{' + keys.map((k) => JSON.stringify(k) + ':' + stableStringify(value[k])).join(',') + '}';
}

function innerGroup(label) {
  const g = label && label.group !== undefined && label.group !== null ? String(label.group) : '';
  const idx = g.lastIndexOf('\u0000');
  return idx >= 0 ? g.slice(idx + 1) : g;
}

function splitRange(raw) {
  const arr = Array.isArray(raw) ? raw : String(raw ?? '').split(',');
  const list = arr.map((s) => String(s).trim()).filter(Boolean);
  const out = [];
  for (const g of list) if (!out.includes(g)) out.push(g);
  // 范围集合的书写顺序不影响 key：排序后入签名（涂白结果与范围顺序无关）
  return out.length ? out.sort() : ['框内'];
}

/**
 * 归一化涂白设置（用于 cache key 与 runPageWhiten）。
 * 接受 psd-builder 规范化选项或 API 传的 whiten 设置。
 */
export function normalizeWhitenSettings(raw = {}) {
  const w = raw && typeof raw === 'object' ? raw : {};
  const d = WHITEN_DEFAULTS;
  const num = (v, fallback) => (Number.isFinite(Number(v)) ? Number(v) : fallback);
  const bool = (v, fallback) => {
    if (v === true || v === 1 || v === '1') return true;
    if (typeof v === 'string') {
      const s = v.trim().toLowerCase();
      if (s === 'true' || s === '1' || s === 'on' || s === 'yes') return true;
      if (s === 'false' || s === '0' || s === 'off' || s === 'no' || s === '') return false;
      return fallback;
    }
    if (v === false || v === 0) return false;
    return fallback;
  };
  const expRaw = w.experimental !== undefined ? w.experimental : w.whitenExperimental;
  // R25：网点/半透明框自动修复（S1 ink-only-patch；调用方默认 true，引擎默认 false）。
  // 与 experimental（pattern-bubble 整泡白填实验，默认 false）独立；兼容 whitenTextureAuto / whiten_texture_auto。
  const texRaw = w.textureAuto !== undefined
    ? w.textureAuto
    : (w.whitenTextureAuto !== undefined ? w.whitenTextureAuto : w.whiten_texture_auto);
  // R19：纯色底涂白（D1 黑底/暗底等擦字回填底色）。引擎默认 false，但调用方（CLI/导出）默认 true；
  // 旧设置/旧 payload 没有该字段 → 视为 true（新默认常开），并进入 cache key/manifest。
  const solidRaw = w.solidBg !== undefined
    ? w.solidBg
    : (w.whitenSolidBg !== undefined ? w.whitenSolidBg : w.whiten_solid_bg);
  const solidBg = bool(solidRaw, true);
  const experimental = bool(expRaw, false);
  const textureAuto = bool(texRaw, true);
  // Round25 追加（lead 决策）：框外自动注记 autoOutside —— 默认 null=auto（解析为 solidBg || textureAuto）。
  // 引擎显式 true/false 优先；缓存需与引擎同规则解析，并把「显式值 + 解析结果」都纳入 key/manifest，
  // 这样显式 false（不处理框外）与默认 true（框外自动 D1/flat/S1）不会误用同一缓存。
  const autoRawIn = w.autoOutside !== undefined
    ? w.autoOutside
    : (w.whitenAutoOutside !== undefined
      ? w.whitenAutoOutside
      : (w.whiten_auto_outside !== undefined ? w.whiten_auto_outside : w.auto_outside));
  let autoOutside = null; // null=auto | true=on | false=off
  if (autoRawIn !== undefined && autoRawIn !== null) {
    if (autoRawIn === true || autoRawIn === 1) autoOutside = true;
    else if (autoRawIn === false || autoRawIn === 0) autoOutside = false;
    else if (typeof autoRawIn === 'string') {
      const s = autoRawIn.trim().toLowerCase();
      if (s === 'true' || s === '1' || s === 'on' || s === 'yes') autoOutside = true;
      else if (s === 'false' || s === '0' || s === 'off' || s === 'no') autoOutside = false;
      else autoOutside = null; // 'auto' / '' / 其它 → auto
    }
  }
  const autoOutsideResolved = autoOutside === null ? (solidBg || textureAuto) : autoOutside;
  const autoOutsideMode = autoOutside === null ? 'auto' : (autoOutside ? 'on' : 'off');
  return {
    algorithm: w.algorithm === 'text' ? 'text' : 'bubble',
    fill: w.fill === 'white' ? 'white' : 'bubble',
    solidBg,
    // task-51：实验模式（默认 false；进 key，与普通安全涂白缓存隔离）
    // R19/R25：语义收窄为「pattern-bubble 整泡白填（实验性）」（仅 Safe 失败框尝试）；
    // 网点/半透明框的 S1 自动修复改由 textureAuto 控制（默认 true）。
    experimental,
    // R25：网点/半透明框自动修复（S1 ink-only-patch，保留底纹）；调用方默认 true，旧 payload 缺字段按 true
    textureAuto,
    // R25：框外自动注记（显式 null=auto；解析值见 autoOutsideResolved / autoOutsideMode）
    autoOutside,
    autoOutsideResolved,
    autoOutsideMode,
    tolerance: Math.max(0, Math.min(255, Math.round(num(w.tolerance, d.tolerance)))),
    contract: Math.max(0, Math.min(50, num(w.contract !== undefined ? w.contract : w.whitenContract, 2))),
    fallback: 'text',
    seedPad: Math.max(0, Math.min(64, Math.round(num(w.seedPad !== undefined ? w.seedPad : w.seedPadPx, d.seedPadPx)))),
    range: splitRange(w.rangeGroups !== undefined ? w.rangeGroups : (w.range !== undefined ? w.range : (w.whitenRange !== undefined ? w.whitenRange : '框内'))),
  };
}

function rangeIncludes(range, label) {
  const inner = innerGroup(label);
  const full = label && label.group !== undefined && label.group !== null ? String(label.group) : '';
  return range.includes(full) || range.includes(inner);
}

function boxMeta(label, fallbackIndex) {
  const f = label && label.font && typeof label.font === 'object' ? label.font : {};
  const iRaw = Number.isFinite(label?.pos) ? label.pos : Number.isFinite(label?.i) ? label.i : fallbackIndex;
  const slid = f.slid ?? label?.slid ?? null;
  const rankRaw = f.rank ?? label?.rank;
  const rank = Number.isFinite(Number(rankRaw)) ? Number(rankRaw) : iRaw;
  const ptRaw = f.position_type ?? f.positionType ?? label?.position_type ?? label?.positionType;
  const positionType = Number.isFinite(Number(ptRaw)) ? Number(ptRaw) : (innerGroup(label) === '框外' ? 2 : 1);
  return { i: iRaw, slid: slid === undefined ? null : slid, rank, position_type: positionType };
}

/**
 * 统一签名（cache key 的输入；key = sha256(stableStringify(signature))）。
 * @param {{image:{sha256:string,width:number,height:number}, labels:Array, whiten?:object, effPpi?:number, rangeGroups?:string[]|string}} args
 */
export function buildWhitenCacheSignature({ image, labels, whiten = {}, effPpi, rangeGroups } = {}) {
  if (!image || !image.sha256) throw new Error('buildWhitenCacheSignature: image.sha256 必填');
  const W = Number(image.width) || 0;
  const H = Number(image.height) || 0;
  if (!(W > 0) || !(H > 0)) throw new Error('buildWhitenCacheSignature: image.width/height 必须 > 0');
  const settings = normalizeWhitenSettings({ ...(whiten || {}), ...(rangeGroups !== undefined ? { rangeGroups } : {}) });
  const boxes = [];
  const seen = new Set();
  let seq = 0;
  // R25 框外自动注记：autoOutside 解析为 true 时，范围外的框外（position_type=2 / group=框外）label
  // 也会成为引擎 target → 必须进签名（否则框外几何/内容变化不会让 key 失效，复用旧缓存会错位）。
  // 与 whiten.mjs 的 autoOutside 解析/筛选规则保持一致：显式值优先，否则 solidBg || textureAuto。
  const includeOutside = settings.autoOutsideResolved === true;
  for (const label of labels || []) {
    const inRange = rangeIncludes(settings.range, label);
    const meta = boxMeta(label, seq + 1);
    const outsideAuto = !inRange && includeOutside && (meta.position_type === 2 || innerGroup(label) === '框外');
    if (!inRange && !outsideAuto) continue;
    seq++;
    const poly = polygonOfLabel(label, W, H);
    const key = `${Number.isFinite(label.i) ? label.i : Number.isFinite(label.pos) ? label.pos : seq}|${innerGroup(label)}|${JSON.stringify(poly)}`;
    if (seen.has(key)) continue; // 多语言：同一物理框只入一次
    seen.add(key);
    const vertices = poly ? poly.points.flatMap(([x, y]) => [Number(x.toFixed(6)), Number(y.toFixed(6))]) : null;
    const geom = { slid: meta.slid, rank: meta.rank, position_type: meta.position_type, vertices };
    if (meta.slid === null || meta.slid === '') geom.i = meta.i; // 无 slid 的旧输入：用页内序号兜底
    if (outsideAuto) geom.outsideAuto = true; // 仅用于诊断/恢复；位置/顺序语义不变
    boxes.push(geom);
  }
  // effPpi 只影响 contractPt→px（与 whiten 计算一致）；0/缺省→72
  const eff = Number.isFinite(Number(effPpi)) && Number(effPpi) > 0 ? Number(effPpi) : 72;
  return {
    cacheVersion: CACHE_VERSION,
    algorithmVersion: WHITEN_VERSION,
    image: { sha256: String(image.sha256), width: W, height: H },
    boxes,
    whiten: {
      algorithm: settings.algorithm,
      fill: settings.fill,
      solidBg: settings.solidBg,
      experimental: settings.experimental,
      textureAuto: settings.textureAuto,
      // R25：显式值（null=auto | true | false）与实际是否启用（auto 解析结果）都进 key
      autoOutside: settings.autoOutside,
      autoOutsideResolved: settings.autoOutsideResolved,
      tolerance: settings.tolerance,
      contract: settings.contract,
      fallback: settings.fallback,
      seedPad: settings.seedPad,
      range: settings.range,
    },
    effPpi: eff,
  };
}

export function whitenCacheKeyFromSignature(signature) {
  return sha256Hex(Buffer.from(stableStringify(signature), 'utf8'));
}

export function buildWhitenCachePlan({ image, labels, whiten, effPpi, rangeGroups } = {}) {
  const signature = buildWhitenCacheSignature({ image, labels, whiten, effPpi, rangeGroups });
  return { signature, key: whitenCacheKeyFromSignature(signature), whiten: normalizeWhitenSettings({ ...(whiten || {}), ...(rangeGroups !== undefined ? { rangeGroups } : {}) }), effPpi: signature.effPpi };
}

export function cacheEntryDir(cacheRoot, key) {
  if (!KEY_RE.test(String(key || ''))) throw new Error(`非法 whiten cache key：${key}`);
  return path.join(cacheRoot, key);
}

function fileShaInfo(file) {
  const buf = fs.readFileSync(file);
  return { bytes: buf.length, sha256: sha256Hex(buf) };
}

function pngBuffer(rgba, width, height) {
  const png = new PNG({ width, height });
  png.data = Buffer.from(rgba.buffer, rgba.byteOffset, rgba.length);
  return PNG.sync.write(png);
}

function overlayFromResult(image, result) {
  const { width, height } = image;
  const out = new Uint8ClampedArray(width * height * 4);
  for (const layer of result.layers || []) {
    const { imageData, left, top } = layer;
    for (let y = 0; y < imageData.height; y++) for (let x = 0; x < imageData.width; x++) {
      const so = (y * imageData.width + x) * 4;
      if (imageData.data[so + 3] === 0) continue;
      const dx = left + x, dy = top + y;
      if (dx < 0 || dy < 0 || dx >= width || dy >= height) continue;
      const d = (dy * width + dx) * 4;
      // task-51：overlay 取层像素本身（普通层=填充色；S1 patch 层=保纹理填充）
      out[d] = imageData.data[so]; out[d + 1] = imageData.data[so + 1]; out[d + 2] = imageData.data[so + 2]; out[d + 3] = 255;
    }
  }
  return { width, height, data: out };
}

export function hexToRgb(hex) {
  const m = /^#?([0-9a-fA-F]{6})$/.exec(String(hex || ''));
  if (!m) return { r: 255, g: 255, b: 255 };
  return { r: parseInt(m[1].slice(0, 2), 16), g: parseInt(m[1].slice(2, 4), 16), b: parseInt(m[1].slice(4, 6), 16) };
}

/**
 * R25：透传实验/自动纹理修复层的元数据（存在即保留，旧字段名称/形态不变）。
 * textureAuto=true 时 S1（网点/半透明框自动修复）可能不再依赖 experimental，core 可能输出
 * experiment/experimentalKind/texturePreserved/textureAuto 等字段；这里按「有就带上」兼容透传。
 * `withReason=false` 用于 boxes（reason 已在 box 顶层单独输出），避免重复。
 */
function experimentMeta(l, { withReason = true } = {}) {
  if (!l) return {};
  const out = {};
  if (l.experiment) out.experiment = l.experiment;
  if (l.experiment) {
    out.experimentalKind = l.experimentalKind || null;
    if (withReason) out.reason = l.reason || null;
    out.texturePreserved = !!l.texturePreserved;
  } else {
    if (l.experimentalKind) out.experimentalKind = l.experimentalKind;
    if (withReason && l.reason) out.reason = l.reason;
    if (l.texturePreserved !== undefined) out.texturePreserved = !!l.texturePreserved;
  }
  // R25 新字段：core 若在每层输出，原样带入 manifest / 缓存恢复。
  if (l.textureAuto !== undefined) out.textureAuto = !!l.textureAuto;
  if (l.autoTextColor !== undefined) out.autoTextColor = !!l.autoTextColor;
  return out;
}

function whitenItemKey(x) {
  if (!x) return '';
  if (x.labelKey !== undefined && x.labelKey !== null && String(x.labelKey) !== '') return String(x.labelKey);
  return `${x.index ?? ''}|${x.group ?? ''}`;
}

/**
 * R25 追加（lead 裁决）：框外自动注记（autoOutside）目标判定。
 * core 的 target/skipped/layer 带 `outsideAuto: true` 时直接采用；缺标记时按设置与字段推断（与 core 规则一致）：
 * outsideAuto = !inRange && autoOutsideResolved && (position_type===2 || group==='框外')。
 */
function outsideAutoPredicate(settings = {}) {
  const range = Array.isArray(settings.range) ? settings.range.map((g) => String(g)) : [String(settings.range || '框内')];
  const autoResolved = settings.autoOutsideResolved === true;
  return (item) => {
    if (!item) return false;
    if (item.outsideAuto === true) return true;
    if (item.outsideAuto === false) return false;
    if (!autoResolved) return false;
    const group = item.group === undefined || item.group === null ? '' : String(item.group);
    const inRange = range.some((g) => g === group || g.endsWith('\u0000' + group));
    if (inRange) return false;
    const pt = Number(item.position_type);
    return pt === 2 || group === '框外';
  };
}

/**
 * R25 追加（lead 裁决）：把「框外自动注记尝试但未接受（无 layer）」的目标从统计中剔除：
 *   - targetsList/targets：只保留 range 内目标 + 已接受的框外自动目标（保留的框外目标带 outsideAuto:true）；
 *   - skipped：剔除上述未接受的框外自动 skip；保留 range 内 skip；
 *   - layers/info.layers：只含已接受层，并给接受的框外自动层补 outsideAuto:true；
 *   - outsideAutoSkipped：被剔除的框外自动未接受目标数（诊断计数）。
 * signature/key 不变（缓存仍含框外 label 几何）；仅改展示/manifest 统计。幂等（对已过滤的缓存恢复结果再调用不变）。
 */
export function retainWhitenTargets({ settings = {}, result = {} } = {}) {
  const isOutside = outsideAutoPredicate(settings);
  const layers = Array.isArray(result.layers) ? result.layers : [];
  const infoIn = result.info && typeof result.info === 'object' ? result.info : {};
  const targets = Array.isArray(infoIn.targetsList) ? infoIn.targetsList
    : (Array.isArray(result.targetsList) ? result.targetsList : []);
  const skipped = Array.isArray(infoIn.skipped) ? infoIn.skipped
    : (Array.isArray(result.skipped) ? result.skipped : []);
  const targetByKey = new Map();
  for (const t of targets) targetByKey.set(whitenItemKey(t), t);
  const layerKeys = new Set(layers.map(whitenItemKey));
  const layerOutside = new Set();
  for (const l of layers) {
    const k = whitenItemKey(l);
    const t = targetByKey.get(k);
    if (l.outsideAuto === true || (t && isOutside(t))) layerOutside.add(k);
  }
  // 幂等：保留已有计数（builder 现算后 writeWhitenCacheEntry→buildWhitenManifest 会再次过滤同一结果）
  let outsideAutoSkipped = Number.isFinite(Number(infoIn.outsideAutoSkipped))
    ? Number(infoIn.outsideAutoSkipped)
    : (Number.isFinite(Number(result.outsideAutoSkipped)) ? Number(result.outsideAutoSkipped) : 0);
  const targetsList = [];
  for (const t of targets) {
    const k = whitenItemKey(t);
    const out = isOutside(t);
    if (out && !layerKeys.has(k)) { outsideAutoSkipped++; continue; }
    targetsList.push(out ? { ...t, outsideAuto: true } : t);
  }
  const retainedSkipped = [];
  for (const s of skipped) {
    const k = whitenItemKey(s);
    const out = isOutside(s);
    if (out && !layerKeys.has(k)) continue;
    retainedSkipped.push(out ? { ...s, outsideAuto: true } : s);
  }
  const layersOut = layers.map((l) => {
    const k = whitenItemKey(l);
    return layerOutside.has(k) && l.outsideAuto !== true ? { ...l, outsideAuto: true } : l;
  });
  const outsideLayerIds = new Set();
  for (const l of layers) {
    if (layerOutside.has(whitenItemKey(l))) outsideLayerIds.add(`${l.index ?? ''}|${l.group ?? ''}`);
  }
  const info = { ...infoIn };
  if (Array.isArray(info.layers)) {
    info.layers = info.layers.map((l) => {
      const id = `${l.index ?? ''}|${l.group ?? ''}`;
      return outsideLayerIds.has(id) && l.outsideAuto !== true ? { ...l, outsideAuto: true } : l;
    });
  }
  info.targets = targetsList.length;
  info.targetsList = targetsList;
  info.skipped = retainedSkipped;
  info.outsideAutoSkipped = outsideAutoSkipped;
  return {
    ...result,
    layers: layersOut,
    skipped: retainedSkipped,
    targets: targetsList.length,
    targetsList,
    outsideAutoSkipped,
    info,
  };
}

/** 由 runPageWhiten 结果构建 manifest（不写盘）；文件清单/哈希在 writeWhitenCacheEntry 里补 */
export function buildWhitenManifest({
  plan, imageSha256, image, result, projectId = null, fileId = null, durationMs = 0, createdAt = new Date().toISOString(),
} = {}) {
  const { signature, key } = plan;
  const W = image.width, H = image.height;
  // R25 追加（lead 裁决）：剔除「框外自动注记尝试但未接受」的目标，避免污染 boxes/skipped/targets/partial；
  // signature/key 不变（仍含框外 label 几何）。core 已给 target/skipped/layer 打 outsideAuto 标记。
  const stats = retainWhitenTargets({ settings: signature.whiten, result });
  const resultLayers = stats.layers;
  const resultSkipped = stats.skipped;
  const layerByKey = new Map();
  for (const l of resultLayers) layerByKey.set(l.labelKey || `${l.index}|${l.group}`, l);
  const skipByKey = new Map();
  for (const s of resultSkipped) skipByKey.set(s.labelKey || `${s.index}|${s.group}`, s);
  const targets = stats.targetsList || [];
  const boxes = [];
  const layers = [];
  let layerNo = 0;
  const usedLayer = new Set();
  for (const t of targets) {
    const k = t.labelKey || `${t.index}|${t.group}`;
    const l = layerByKey.get(k);
    const s = skipByKey.get(k);
    if (l) {
      layerNo++;
      usedLayer.add(k);
      const pathRel = `layers/${String(layerNo).padStart(2, '0')}.png`;
      const png = pngBuffer(l.imageData.data, l.imageData.width, l.imageData.height);
      layers.push({
        index: l.index, group: l.group, label_key: k, algorithm: l.algorithm, fallback: l.fallback || null,
        ...(l.outsideAuto ? { outsideAuto: true } : {}),
        fill: l.fillHex, path: pathRel, left: l.left, top: l.top, right: l.right, bottom: l.bottom,
        fillMode: l.fillMode || 'solid', ...(l.textColor ? { textColor: l.textColor } : {}),
        ...experimentMeta(l),
        width: l.imageData.width, height: l.imageData.height, maskPx: l.maskPx, coverage: l.coverage,
        inkPx: l.inkPx ?? null, safeBubble: l.safeBubble ? { ok: !!l.safeBubble.ok, reason: l.safeBubble.reason ?? null } : null,
        bytes: png.length, sha256: sha256Hex(png),
        _png: png,
      });
      boxes.push({
        index: t.index, slid: t.slid, rank: t.rank, position_type: t.position_type, group: t.group, label_key: k,
        ...(l.outsideAuto || t.outsideAuto ? { outsideAuto: true } : {}),
        algorithm: l.algorithm, fallback: l.fallback || null, coverage: l.coverage, maskPx: l.maskPx,
        bbox: l.bbox, warnings: l.warnings || [], reason: l.reason || null, fill: l.fillHex, fillMode: l.fillMode || 'solid',
        layer: pathRel,
        ...(l.textColor ? { textColor: l.textColor } : {}),
        ...experimentMeta(l, { withReason: false }),
      });
    } else {
      boxes.push({
        index: t.index, slid: t.slid, rank: t.rank, position_type: t.position_type, group: t.group, label_key: k,
        algorithm: 'skip', fallback: null, coverage: 0, maskPx: 0, bbox: null,
        warnings: s?.warnings || [], reason: s?.reason || 'skip', fill: null, layer: null,
      });
    }
  }
  // 极端：结果层未出现在 targetsList（旧/自定义输入）→ 追加，避免丢层
  for (const l of resultLayers) {
    const k = l.labelKey || `${l.index}|${l.group}`;
    if (usedLayer.has(k)) continue;
    layerNo++;
    const pathRel = `layers/${String(layerNo).padStart(2, '0')}.png`;
    const png = pngBuffer(l.imageData.data, l.imageData.width, l.imageData.height);
    layers.push({
      index: l.index, group: l.group, label_key: k, algorithm: l.algorithm, fallback: l.fallback || null,
      ...(l.outsideAuto ? { outsideAuto: true } : {}),
      fill: l.fillHex, path: pathRel, left: l.left, top: l.top, right: l.right, bottom: l.bottom,
      fillMode: l.fillMode || 'solid', ...(l.textColor ? { textColor: l.textColor } : {}),
      ...experimentMeta(l),
      width: l.imageData.width, height: l.imageData.height, maskPx: l.maskPx, coverage: l.coverage,
      inkPx: l.inkPx ?? null, safeBubble: l.safeBubble ? { ok: !!l.safeBubble.ok, reason: l.safeBubble.reason ?? null } : null,
      bytes: png.length, sha256: sha256Hex(png), _png: png,
    });
    boxes.push({
      index: l.index, slid: null, rank: l.index, position_type: l.group === '框外' ? 2 : 1, group: l.group, label_key: k,
      ...(l.outsideAuto ? { outsideAuto: true } : {}),
      algorithm: l.algorithm, fallback: l.fallback || null, coverage: l.coverage, maskPx: l.maskPx,
      bbox: l.bbox, warnings: l.warnings || [], reason: l.reason || null, fill: l.fillHex, fillMode: l.fillMode || 'solid',
      layer: pathRel,
      ...(l.textColor ? { textColor: l.textColor } : {}),
      ...experimentMeta(l, { withReason: false }),
    });
  }
  const ov = overlayFromResult(image, result);
  const ovPng = pngBuffer(ov.data, W, H);
  const overlay = { path: 'overlay.png', width: W, height: H, bytes: ovPng.length, sha256: sha256Hex(ovPng), _png: ovPng };
  const partial = boxes.some((b) => b.algorithm === 'skip' || b.algorithm === 'text' && b.fallback === 'text');
  const manifest = {
    cacheVersion: CACHE_VERSION,
    algorithmVersion: WHITEN_VERSION,
    key,
    signature,
    projectId: projectId || null,
    fileId: fileId || null,
    image: { sha256: imageSha256, width: W, height: H },
    effPpi: plan.effPpi,
    whiten: {
      algorithm: signature.whiten.algorithm, fill: signature.whiten.fill, tolerance: signature.whiten.tolerance,
      contract: signature.whiten.contract, fallback: signature.whiten.fallback, seedPad: signature.whiten.seedPad,
      range: signature.whiten.range, solidBg: !!signature.whiten.solidBg, experimental: !!signature.whiten.experimental,
      textureAuto: signature.whiten.textureAuto !== false,
      // R25 框外自动注记：解析结果（是否启用）与模式（auto/on/off）；显式值已在 signature.whiten.autoOutside
      autoOutside: !!signature.whiten.autoOutsideResolved,
      autoOutsideMode: signature.whiten.autoOutside === null ? 'auto' : (signature.whiten.autoOutside ? 'on' : 'off'),
    },
    boxes,
    skipped: resultSkipped,
    layers,
    overlay,
    // targets 与 retained boxes 对齐（不含被剔除的框外自动未接受目标）
    targets: boxes.length,
    outsideAutoSkipped: stats.outsideAutoSkipped || 0,
    layersCount: layers.length,
    partial,
    warnings: result.warnings || [],
    createdAt,
    durationMs: Math.max(0, Math.round(Number(durationMs) || 0)),
  };
  return manifest;
}

function atomicWriteEntry(cacheRoot, key, manifest, files) {
  // files: [{path:'overlay.png', data:Buffer}, {path:'layers/01.png', data:Buffer}]
  const entry = cacheEntryDir(cacheRoot, key);
  fs.mkdirSync(cacheRoot, { recursive: true });
  const tmp = path.join(cacheRoot, `.tmp-${key.slice(0, 12)}-${process.pid}-${Date.now()}`);
  fs.mkdirSync(tmp, { recursive: true });
  for (const f of files) {
    const dest = path.join(tmp, ...f.path.split('/'));
    fs.mkdirSync(path.dirname(dest), { recursive: true });
    fs.writeFileSync(dest, f.data);
  }
  fs.writeFileSync(path.join(tmp, 'manifest.json'), JSON.stringify(manifest, null, 1));
  let old = null;
  if (fs.existsSync(entry)) {
    old = path.join(cacheRoot, `.old-${key.slice(0, 12)}-${process.pid}-${Date.now()}`);
    fs.renameSync(entry, old);
  }
  try {
    fs.renameSync(tmp, entry);
  } catch (e) {
    if (old && !fs.existsSync(entry)) { try { fs.renameSync(old, entry); } catch { /* ignore */ } }
    try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
    throw e;
  }
  if (old) { try { fs.rmSync(old, { recursive: true, force: true }); } catch { /* ignore */ } }
  return entry;
}

/** 写缓存（原子）；返回写盘 manifest（去掉 _png 内部字段） */
export function writeWhitenCacheEntry({ cacheRoot, plan, imageSha256, image, result, projectId = null, fileId = null, durationMs = 0 } = {}) {
  const manifest = buildWhitenManifest({ plan, imageSha256, image, result, projectId, fileId, durationMs });
  const files = [{ path: 'overlay.png', data: manifest.overlay._png }, ...manifest.layers.map((l) => ({ path: l.path, data: l._png }))];
  // 临时去掉内部 _png 字段再写 manifest
  const clean = JSON.parse(JSON.stringify(manifest));
  clean.overlay = { ...manifest.overlay }; delete clean.overlay._png;
  clean.layers = manifest.layers.map((l) => { const c = { ...l }; delete c._png; return c; });
  atomicWriteEntry(cacheRoot, plan.key, clean, files);
  return clean;
}

function verifyManifestFiles(cacheRoot, key, manifest) {
  const dir = cacheEntryDir(cacheRoot, key);
  for (const rel of ['overlay.png', ...(manifest.layers || []).map((l) => l.path)]) {
    const p = path.join(dir, ...String(rel).split('/'));
    if (!fs.existsSync(p)) return false;
  }
  // 校验 overlay sha/bytes
  const ov = manifest.overlay || {};
  const ovFile = path.join(dir, 'overlay.png');
  const ovInfo = fileShaInfo(ovFile);
  if (ov.sha256 && ov.sha256 !== ovInfo.sha256) return false;
  if (Number.isFinite(Number(ov.bytes)) && Number(ov.bytes) !== ovInfo.bytes) return false;
  for (const l of manifest.layers || []) {
    const req = /^layers\/[0-9A-Za-z_.-]+\.png$/.test(String(l.path || ''));
    if (!req) return false;
    const info = fileShaInfo(path.join(dir, ...String(l.path).split('/')));
    if (l.sha256 && l.sha256 !== info.sha256) return false;
    if (Number.isFinite(Number(l.bytes)) && Number(l.bytes) !== info.bytes) return false;
  }
  return true;
}

/** 读取并校验 manifest；损坏/版本不符/缺文件 → null（miss） */
export function readWhitenCacheEntry(cacheRoot, key, { verifyFiles = true } = {}) {
  if (!KEY_RE.test(String(key || '')) || !cacheRoot) return null;
  const dir = cacheEntryDir(cacheRoot, key);
  const manifestPath = path.join(dir, 'manifest.json');
  let manifest;
  try {
    manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
  } catch {
    return null;
  }
  if (!manifest || typeof manifest !== 'object') return null;
  if (manifest.cacheVersion !== CACHE_VERSION || manifest.algorithmVersion !== WHITEN_VERSION) return null;
  if (manifest.key !== key || !manifest.signature || typeof manifest.signature !== 'object') return null;
  try {
    if (whitenCacheKeyFromSignature(manifest.signature) !== key) return null;
  } catch {
    return null;
  }
  if (!manifest.overlay || manifest.overlay.path !== 'overlay.png' || !Array.isArray(manifest.layers) || !Array.isArray(manifest.boxes)) return null;
  if (verifyFiles && !verifyManifestFiles(cacheRoot, key, manifest)) return null;
  if (verifyFiles) {
    try { if (!fs.existsSync(path.join(dir, 'overlay.png'))) return null; } catch { return null; }
  }
  return manifest;
}

/** 校验当前设置是否命中（export / status 共用）；返回 {hit, manifest, key, keyCurrent} */
export function lookupWhitenCache(cacheRoot, plan, { verifyFiles = true } = {}) {
  if (!cacheRoot) return { hit: false, manifest: null, key: plan.key };
  const manifest = readWhitenCacheEntry(cacheRoot, plan.key, { verifyFiles });
  if (!manifest) return { hit: false, manifest: null, key: plan.key };
  // 防御：manifest 的签名必须与当前 plan 一致（key 碰撞/旧算法已由版本校验挡掉）
  if (stableStringify(manifest.signature) !== stableStringify(plan.signature)) return { hit: false, manifest: null, key: plan.key };
  return { hit: true, manifest, key: plan.key };
}

/** 列出缓存目录里的 manifest（按 createdAt 降序；不含 .tmp/.old）；无校验（用于 stale 扫描） */
export function listWhitenCacheEntries(cacheRoot, { validate = false } = {}) {
  if (!cacheRoot || !fs.existsSync(cacheRoot)) return [];
  const out = [];
  let names = [];
  try { names = fs.readdirSync(cacheRoot); } catch { return []; }
  for (const name of names) {
    if (!KEY_RE.test(name) || name.startsWith('.')) continue;
    const m = validate ? readWhitenCacheEntry(cacheRoot, name, { verifyFiles: false }) : (() => {
      try { return JSON.parse(fs.readFileSync(path.join(cacheRoot, name, 'manifest.json'), 'utf8')); } catch { return null; }
    })();
    if (m && m.key === name) out.push(m);
  }
  out.sort((a, b) => String(b.createdAt || '').localeCompare(String(a.createdAt || '')));
  return out;
}

export function findCachedEntriesForFile(cacheRoot, projectId, fileId) {
  return listWhitenCacheEntries(cacheRoot).filter((m) => m.projectId === projectId && m.fileId === fileId);
}

/**
 * 导出命中：把缓存层还原成 runPageWhiten 等价结果（供 psd-builder 直接复用，跳过 SafeBubble）。
 * layers PNG 解码为 RGBA imageData；boxes/skipped/warnings/目标列表来自 manifest。
 */
export function loadWhitenCacheForExport({ cacheRoot, plan } = {}) {
  const found = lookupWhitenCache(cacheRoot, plan, { verifyFiles: true });
  if (!found.hit) return { hit: false, key: plan.key, manifest: null };
  const manifest = found.manifest;
  const dir = cacheEntryDir(cacheRoot, plan.key);
  const layers = [];
  for (const l of manifest.layers || []) {
    let png;
    try { png = PNG.sync.read(fs.readFileSync(path.join(dir, ...String(l.path).split('/')))); } catch { return { hit: false, key: plan.key, manifest: null, corrupt: true }; }
    const fill = hexToRgb(l.fill);
    const box = (manifest.boxes || []).find((b) => b.label_key === l.label_key) || {};
    layers.push({
      index: l.index, labelKey: l.label_key || box.label_key || `${l.index}|${l.group}`, group: l.group,
      ...(l.outsideAuto ? { outsideAuto: true } : {}),
      name: `#${String(l.index).padStart(2, '0')} 涂白`, layerName: `#${String(l.index).padStart(2, '0')} 涂白`,
      algorithm: l.algorithm, fallback: l.fallback || null, fill, fillHex: l.fill,
      fillMode: l.fillMode || 'solid', ...(l.textColor ? { textColor: l.textColor } : {}),
      ...experimentMeta(l),
      maskPx: l.maskPx, inkPx: l.inkPx ?? null, coverage: l.coverage,
      bbox: { x0: l.left, y0: l.top, x1: l.right, y1: l.bottom },
      left: l.left, top: l.top, right: l.right, bottom: l.bottom,
      imageData: { width: l.width, height: l.height, data: new Uint8ClampedArray(png.data) },
      warnings: box.warnings || [],
    });
  }
  const skipped = manifest.skipped || [];
  const targetsList = (manifest.boxes || []).map((b) => ({
    index: b.index, slid: b.slid, rank: b.rank, position_type: b.position_type, group: b.group,
    labelKey: b.label_key || `${b.index}|${b.group}`,
    ...(b.outsideAuto ? { outsideAuto: true } : {}),
    vertices: (plan.signature.boxes || []).find((x) => x.rank === b.rank && x.position_type === b.position_type)?.vertices ?? null,
  }));
  const info = {
    enabled: true, version: manifest.algorithmVersion, algorithm: manifest.whiten.algorithm, fill: manifest.whiten.fill,
    solidBg: !!manifest.whiten.solidBg, experimental: !!manifest.whiten.experimental,
    // R25：网点/半透明框自动修复（S1）；旧 manifest 已在 CACHE_VERSION/WHITEN_VERSION 校验处失效
    textureAuto: manifest.whiten.textureAuto !== false,
    // R25：框外自动注记（解析结果 + 模式）；旧 schema 已失效，新 manifest 必有
    autoOutside: manifest.whiten.autoOutside === true,
    autoOutsideMode: manifest.whiten.autoOutsideMode || 'auto',
    tolerance: manifest.whiten.tolerance, contractPx: Math.round((manifest.whiten.contract || 0) * (manifest.effPpi || 72) / 72),
    seedPadPx: manifest.whiten.seedPad, rangeGroups: manifest.whiten.range, targets: manifest.targets,
    layers: manifest.layers.map((l) => ({
      index: l.index, group: l.group, name: `#${String(l.index).padStart(2, '0')} 涂白`, algorithm: l.algorithm,
      fallback: l.fallback || null, fill: l.fill, maskPx: l.maskPx, coverage: l.coverage, bbox: { x0: l.left, y0: l.top, x1: l.right, y1: l.bottom },
      fillMode: l.fillMode || 'solid',
      ...(l.outsideAuto ? { outsideAuto: true } : {}),
      inkPx: l.inkPx ?? null, safeBubble: l.safeBubble || null,
      ...(l.textColor ? { textColor: l.textColor } : {}),
      ...experimentMeta(l),
    })),
    skipped, warnings: manifest.warnings || [], targetsList,
    outsideAutoSkipped: manifest.outsideAutoSkipped || 0,
  };
  return {
    hit: true, key: plan.key, manifest,
    result: { layers, warnings: manifest.warnings || [], info, skipped, targets: manifest.targets, targetsList },
  };
}

/** 清缓存（供 CLI/测试；API 也可调用）：按 project/file 或 all */
export function clearWhitenCache(cacheRoot, { projectId, fileId, all = false } = {}) {
  const entries = listWhitenCacheEntries(cacheRoot);
  const keys = [];
  for (const m of entries) {
    if (all || (m.projectId === projectId && m.fileId === fileId)) {
      try { fs.rmSync(path.join(cacheRoot, m.key), { recursive: true, force: true }); keys.push(m.key); } catch { /* ignore */ }
    }
  }
  return { cleared: keys.length, keys };
}

export const _internal = { sha256Hex, verifyManifestFiles };
