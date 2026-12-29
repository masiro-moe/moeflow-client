/**
 * whiten-hybrid.mjs — 导出浏览「混合（实验）」涂白预览的页面级算法（task-53）。
 *
 * 混合流程（仅用于 export-browser 预览；PSD/ID 导出仍走 whiten.mjs 的 Safe 算法）：
 *   1. 页级颜色守卫：整页 chroma > 0.08 → 全部 skip（彩色封面/TOC 不处理）。
 *   2. 每框：
 *      a) type=1 → B+：ContourDomain 闭合气泡整泡重填；失败且 touch-border / area>page12% /
 *         area>80xROI 时 → B-edge 局部开口域（ROI 锚定、bg-like 泛洪、只擦 ROI+6px 字形孔）。
 *      b) 仍未接受 → A+：InkTrace 只擦字（含长竖破折号/长波浪救援；ROI chroma≤0.12）；
 *         A 自己的 bubble-guard/edge 守卫照旧。
 *      c) 仍未接受且 type=2 → N：非气泡平底灰阶纯字擦除（白面板标题/画注记等；不处理网点/画面/箭头/彩色）。
 *      d) 否则 skip（原因落盘）。
 *
 * 输入 image={width,height,data(RGBA)}、labels（与 whiten.mjs 相同结构）；输出每框独立 layer（RGBA 裁剪）
 * + targetsList/skipped/warnings；overlay/manifest 由 whiten-hybrid-cache.mjs 生成。
 * 纯内存、无文件 IO；与早期 hybrid 原型路径同源（同参数）。
 */
import * as A from './whiten-hybrid-ink.mjs';
import * as B from './whiten-hybrid-contour.mjs';
import { polygonOfLabel, whitenLabelKey } from './whiten.mjs';

export const HYBRID_VERSION = 'whiten-hybrid-v3';
export const HYBRID_PREVIEW = 'hybrid';

/**
 * Round23：PSD 导出 hybrid 涂白时的固定 2 层图层名（与预览 overlay 顺序 B→A→N 等价）。
 * 下层 = 所有 hybrid-b（含 B-edge）；上层 = 所有 hybrid-a + hybrid-n（A 在前、N 在后）。
 */
export const HYBRID_EXPORT_LAYER_NAMES = Object.freeze({
  bubble: '涂白·整泡（hybrid-b）',
  text: '涂白·仅文字（hybrid-a/n）',
});

export const HYBRID_DEFAULTS = {
  pageColorMax: 0.08,
  aFallbackChromaMax: 0.12,
  // Round19：B+ 防误涂守卫（p11 类非气泡画面/爆炸框）
  bGuards: {
    // R28：整泡 B+ 的 ROI 暗墨覆盖率下限 0.5 → 0.8。
    // 覆盖率 0.5–0.8 时 B+ 会残留整段字形（如“ゆ”被字形洞保护），此时应回退 A+ 只擦文字。
    minCoverage: 0.8,            // ROI 内暗墨被 mask 覆盖率低于此值 → 不接受 B+（回退 A+）
    minCoverageLoose: 0.85,      // 覆盖率 0.8–0.85 时，mask 不得 > maxMaskPerRoi×ROI
    maxMaskPerRoi: 3,
    maxPaintedStructuralDark: 80, // 结构性暗（描边/画面长线）被 mask 覆盖上限；> → 拒绝（不整层回拷）
    roiPad: 12,                  // 字形洞必须完整落在文本框 + pad 内；框外洞保护（框线/装饰）
    dedupeLayers: true,
  },
  n: {
    minBgLum: 200, minUniform: 0.85, maxChromaFrac: 0.06, maxInkFrac: 0.40, minInkPx: 20,
    pad: 8, aaGrow: 2, aaMinDrop: 12, minCompArea: 6, maxGlyphDim: 130, maxGlyphArea: 2600,
    minGlyphFill: 0.14, maxComps: 80,
  },
};

const N_P = HYBRID_DEFAULTS.n;
const A_PLUS = { strokeRescue: 1 };
const B_PLUS = { strokeRescue: 1, edgeEnabled: 1 };
const DARK_LUM = 110;

function roiInkCoverage(image, roi, mask) {
  const W = image.width, d = image.data;
  let before = 0, removed = 0;
  if (roi) {
    for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
      const i = y * W + x; if (!roi.mask[i]) continue;
      const o = i * 4;
      if (lumAt(d, o) < DARK_LUM) { before++; if (mask[i]) removed++; }
    }
  }
  return { inkBefore: before, inkRemoved: removed, coverage: before ? removed / before : 0 };
}

// ---------------- small utils ----------------
const lumAt = (d, o) => 0.299 * d[o] + 0.587 * d[o + 1] + 0.114 * d[o + 2];
function rgbToHex(c) {
  const h = (v) => Math.max(0, Math.min(255, Math.round(Number(v) || 0))).toString(16).padStart(2, '0');
  return '#' + h(c.r) + h(c.g) + h(c.b);
}
function innerGroup(label) {
  const g = label && label.group !== undefined && label.group !== null ? String(label.group) : '';
  const idx = g.lastIndexOf('\u0000');
  return idx >= 0 ? g.slice(idx + 1) : g;
}
function rangeIncludes(rangeSet, label) {
  const full = label && label.group !== undefined && label.group !== null ? String(label.group) : '';
  return rangeSet.has(full) || rangeSet.has(innerGroup(label));
}

// ---------------- targets / range ----------------
export function hybridAllGroups(labels) {
  const groups = new Set();
  for (const label of labels || []) {
    const full = label && label.group !== undefined && label.group !== null ? String(label.group) : '';
    if (full) groups.add(full);
  }
  return [...groups].sort();
}

/** 归一化范围：未提供/空 → 全部组（hybrid 预览默认处理框内+框外，以覆盖非气泡字）；否则排序去重。 */
export function normalizeHybridRange(raw, labels) {
  let list;
  if (raw === undefined || raw === null || raw === '') list = [];
  else if (Array.isArray(raw)) list = raw.map((s) => String(s).trim()).filter(Boolean);
  else list = String(raw).split(',').map((s) => String(s).trim()).filter(Boolean);
  const out = [];
  for (const g of list) if (!out.includes(g)) out.push(g);
  if (!out.length) return hybridAllGroups(labels);
  return out.sort();
}

/**
 * labels → targets（按 range 过滤；同一物理框去重，与 whiten-cache 的 dedup 口径一致）。
 * 返回 { range, targets }；targets 项：{index, slid, rank, position_type, group, labelKey, vertices, content, box}。
 */
export function collectHybridTargets({ labels, width, height, rangeGroups } = {}) {
  const all = Array.isArray(labels) ? labels : [];
  const range = normalizeHybridRange(rangeGroups, all);
  const rangeSet = new Set(range);
  const targets = [];
  const seen = new Set();
  let seq = 0;
  for (const label of all) {
    if (!rangeIncludes(rangeSet, label)) continue;
    seq++;
    const iRaw = Number.isFinite(label?.pos) ? label.pos : Number.isFinite(label?.i) ? label.i : seq;
    const poly = polygonOfLabel(label, width, height);
    const dedupKey = `${iRaw}|${innerGroup(label)}|${JSON.stringify(poly)}`;
    if (seen.has(dedupKey)) continue;
    seen.add(dedupKey);
    const f = label && label.font && typeof label.font === 'object' ? label.font : {};
    const slid = f.slid ?? label?.slid ?? null;
    const rankRaw = f.rank ?? label?.rank;
    const rank = Number.isFinite(Number(rankRaw)) ? Number(rankRaw) : iRaw;
    const ptRaw = f.position_type ?? f.positionType ?? label?.position_type ?? label?.positionType;
    const positionType = Number.isFinite(Number(ptRaw)) ? Number(ptRaw) : (innerGroup(label) === '框外' ? 2 : 1);
    const vertices = poly ? poly.points.flatMap(([x, y]) => [Number(x.toFixed(6)), Number(y.toFixed(6))]) : null;
    targets.push({
      index: iRaw,
      slid: slid === undefined ? null : slid,
      rank,
      position_type: positionType,
      group: label?.group !== undefined && label?.group !== null ? String(label.group) : '',
      labelKey: whitenLabelKey(label),
      vertices,
      content: String(label?.contents ?? label?.content ?? ''),
      box: poly ? poly.bbox : null,
    });
  }
  return { range, targets };
}

// ---------------- chroma guards ----------------
export function pageChromaFrac(image) {
  const d = image.data, N = image.width * image.height; let c = 0;
  for (let i = 0; i < N; i += 4) {
    const o = i * 4; const mx = Math.max(d[o], d[o + 1], d[o + 2]), mn = Math.min(d[o], d[o + 1], d[o + 2]);
    if (mx - mn > 40) c++;
  }
  return c / Math.max(1, N / 4);
}
function chromaFracOfRoi(image, roi) {
  let n = 0, c = 0; const d = image.data, W = image.width;
  for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
    const i = y * W + x; if (!roi.mask[i]) continue; n++; const o = i * 4;
    const mx = Math.max(d[o], d[o + 1], d[o + 2]), mn = Math.min(d[o], d[o + 1], d[o + 2]);
    if (mx - mn > 40) c++;
  }
  return n ? c / n : 0;
}

// ---------------- N: non-bubble flat-background text-only (type=2 only) ----------------
function wobbleOfPixels(pixels, bbox, bw, bh, w) {
  const vertical = bh >= bw; const n = vertical ? bh : bw;
  const sums = new Float32Array(n), cnts = new Uint16Array(n);
  for (const li of pixels) {
    const x = li % w, y = (li - x) / w; const lx = x - bbox.x0, ly = y - bbox.y0;
    if (vertical) { sums[ly] += lx; cnts[ly]++; } else { sums[lx] += ly; cnts[lx]++; }
  }
  let mean = 0, m = 0; const means = [];
  for (let k = 0; k < n; k++) if (cnts[k]) { const v = sums[k] / cnts[k]; means.push(v); mean += v; m++; }
  if (m < 2) return 0; mean /= m; let s = 0; for (const q of means) s += (q - mean) * (q - mean); return Math.sqrt(s / m);
}

export function tryNonBubbleFlatText(image, roi, est) {
  const { width: W, height: H } = image; const N = W * H; const d = image.data;
  const out = { ok: false, reason: '' };
  if (!est) { out.reason = 'N: no bg estimate'; return out; }
  out.bgLum = est.bgLum;
  if (est.bgLum < N_P.minBgLum) { out.reason = `N: bgLum ${est.bgLum}<${N_P.minBgLum}`; return out; }
  const ch = chromaFracOfRoi(image, roi);
  out.chromaFrac = +ch.toFixed(3);
  if (ch > N_P.maxChromaFrac) { out.reason = `N: chroma ${ch.toFixed(2)}`; return out; }
  let nonInk = 0, bgLike = 0, inkIn = 0, roiN = 0;
  for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
    const i = y * W + x; if (!roi.mask[i]) continue; roiN++;
    const o = i * 4; const L = lumAt(d, o);
    if (L < est.cut) { inkIn++; continue; }
    nonInk++;
    const mx = Math.max(d[o], d[o + 1], d[o + 2]), mn = Math.min(d[o], d[o + 1], d[o + 2]);
    if (Math.abs(L - est.bgLum) <= 40 && (mx - mn) <= 50) bgLike++;
  }
  const uniform = nonInk ? bgLike / nonInk : 0;
  out.uniform = +uniform.toFixed(3); out.inkIn = inkIn;
  if (uniform < N_P.minUniform) { out.reason = `N: non-ink bg uniform ${uniform.toFixed(2)}<${N_P.minUniform} (texture/art)`; return out; }
  if (inkIn < N_P.minInkPx) { out.reason = `N: ink ${inkIn}px<${N_P.minInkPx}`; return out; }
  if (inkIn / Math.max(1, roiN) > N_P.maxInkFrac) { out.reason = `N: ink frac ${(inkIn / roiN).toFixed(2)}>${N_P.maxInkFrac}`; return out; }
  const pad = N_P.pad;
  const x0 = Math.max(0, roi.bbox.x0 - pad), y0 = Math.max(0, roi.bbox.y0 - pad), x1 = Math.min(W, roi.bbox.x1 + pad), y1 = Math.min(H, roi.bbox.y1 + pad);
  const w = x1 - x0, h = y1 - y0;
  const ink = new Uint8Array(w * h);
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) { const gi = (y + y0) * W + (x + x0); if (lumAt(d, gi * 4) < est.cut) ink[y * w + x] = 1; }
  // label 4-conn ink components (inside ROI+pad window)
  const lab = new Int32Array(w * h); const comps = []; const q = new Int32Array(w * h);
  for (let s = 0; s < w * h; s++) {
    if (!ink[s] || lab[s]) continue;
    const id = comps.length + 1; let qh = 0, qt = 0; q[qt++] = s; lab[s] = id;
    let minx = w, miny = h, maxx = -1, maxy = -1, area = 0, touchWin = false;
    while (qh < qt) {
      const li = q[qh++]; const x = li % w, y = (li - x) / w; area++;
      if (x < minx) minx = x; if (x > maxx) maxx = x; if (y < miny) miny = y; if (y > maxy) maxy = y;
      if (x === 0 || y === 0 || x === w - 1 || y === h - 1) touchWin = true;
      if (x > 0 && ink[li - 1] && !lab[li - 1]) { lab[li - 1] = id; q[qt++] = li - 1; }
      if (x + 1 < w && ink[li + 1] && !lab[li + 1]) { lab[li + 1] = id; q[qt++] = li + 1; }
      if (y > 0 && ink[li - w] && !lab[li - w]) { lab[li - w] = id; q[qt++] = li - w; }
      if (y + 1 < h && ink[li + w] && !lab[li + w]) { lab[li + w] = id; q[qt++] = li + w; }
    }
    comps.push({ id, area, bbox: { x0: minx, y0: miny, x1: maxx + 1, y1: maxy + 1 }, touchWin });
  }
  const gpad = 4; const reasons = []; let approved = 0; let compApproved = 0;
  for (const c of comps) {
    const bw = c.bbox.x1 - c.bbox.x0, bh = c.bbox.y1 - c.bbox.y0, maxDim = Math.max(bw, bh), minDim = Math.min(bw, bh);
    const gx0 = c.bbox.x0 + x0, gy0 = c.bbox.y0 + y0, gx1 = c.bbox.x1 + x0, gy1 = c.bbox.y1 + y0;
    if (gx0 < roi.bbox.x0 - gpad || gy0 < roi.bbox.y0 - gpad || gx1 > roi.bbox.x1 + gpad || gy1 > roi.bbox.y1 + gpad || c.touchWin) { reasons.push(`comp-outside-ROI(area=${c.area})`); continue; }
    if (c.area < N_P.minCompArea) { reasons.push(`tiny(${c.area})`); continue; }
    const fill = c.area / Math.max(1, bw * bh); const elong = maxDim / Math.max(1, minDim);
    let stroke = null;
    if (maxDim > 40) {
      const pixels = [];
      for (let y = c.bbox.y0; y < c.bbox.y1; y++) for (let x = c.bbox.x0; x < c.bbox.x1; x++) { const li = y * w + x; if (lab[li] === c.id) pixels.push(li); }
      const wob = wobbleOfPixels(pixels, c.bbox, bw, bh, w);
      const isDash = fill >= 0.80 && elong >= 6 && minDim <= 16 && wob <= 1.2 && maxDim <= 200;
      const isWave = wob >= 1.6 && elong >= 3.5 && maxDim <= 180 && c.area <= 1400 && fill < 0.75;
      if (isDash) stroke = 'dash'; else if (isWave) stroke = 'wave';
    }
    const glyphLike = c.area <= N_P.maxGlyphArea && maxDim <= N_P.maxGlyphDim && fill >= N_P.minGlyphFill && !(c.area > 600 && fill > 0.88);
    if (!(glyphLike || stroke)) { reasons.push(`non-glyph(area=${c.area},maxDim=${maxDim},fill=${fill.toFixed(2)},${stroke || '-'})`); continue; }
    compApproved++; approved += c.area;
  }
  out.components = comps.length; out.approvedComps = compApproved; out.approvedArea = approved;
  if (comps.length > N_P.maxComps) { out.reason = `N: too many ink comps ${comps.length}`; return out; }
  if (reasons.length) { out.reason = 'N: ' + [...new Set(reasons)].slice(0, 4).join('; '); return out; }
  if (!compApproved) { out.reason = 'N: no glyph comps'; return out; }
  const mask = new Uint8Array(N);
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) { if (lab[y * w + x]) { const gi = (y + y0) * W + (x + x0); mask[gi] = 1; } }
  for (let step = 0; step < N_P.aaGrow; step++) {
    const add = [];
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      const gi = (y + y0) * W + (x + x0); if (mask[gi]) continue;
      const o = gi * 4; const L = lumAt(d, o);
      if (L >= est.bgLum - N_P.aaMinDrop) continue;
      let adj = false;
      if (x > 0 && mask[gi - 1]) adj = true; else if (x + 1 < w && mask[gi + 1]) adj = true; else if (y > 0 && mask[gi - W]) adj = true; else if (y + 1 < h && mask[gi + W]) adj = true;
      if (adj) add.push(gi);
    }
    for (const gi of add) mask[gi] = 1;
  }
  let maskArea = 0; for (let i = 0; i < N; i++) if (mask[i]) maskArea++;
  out.ok = true; out.reason = 'ok'; out.fill = { r: est.bg.r, g: est.bg.g, b: est.bg.b }; out.mask = mask; out.maskArea = maskArea;
  return out;
}

// ---------------- layer helpers ----------------
function countMaskPx(mask) { let n = 0; for (let i = 0; i < mask.length; i++) if (mask[i]) n++; return n; }

function inkStats(image, roi, mask) {
  const W = image.width; const d = image.data;
  let inkBefore = 0, inkRemoved = 0;
  if (roi) {
    for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
      const i = y * W + x; if (!roi.mask[i]) continue;
      if (lumAt(d, i * 4) < DARK_LUM) { inkBefore++; if (mask[i]) inkRemoved++; }
    }
  } else {
    for (let i = 0; i < mask.length; i++) if (mask[i] && lumAt(d, i * 4) < DARK_LUM) { inkBefore++; inkRemoved++; }
  }
  return { inkBefore, inkRemoved };
}

function dominantLayerColor(layerData, mask) {
  const bins = new Map(); let best = null, bestN = -1;
  for (let i = 0; i < mask.length; i++) {
    if (!mask[i]) continue; const o = i * 4;
    const k = (layerData[o] << 16) | (layerData[o + 1] << 8) | layerData[o + 2];
    const n = (bins.get(k) || 0) + 1; bins.set(k, n);
    if (n > bestN) { bestN = n; best = k; }
  }
  if (best === null) return '#ffffff';
  return '#' + best.toString(16).padStart(6, '0');
}

/**
 * Build an independent RGBA layer crop for one accepted box.
 * fillMode 'solid' (B/B-edge/N) or 'pixel' (A+; takes colors from A's layer).
 */
function buildLayerRecord({ target, algo, fallback, hybridKind, mask, fill, fillMode, aLayer, reason, roi, image }) {
  const W = image.width, H = image.height;
  let x0 = W, y0 = H, x1 = -1, y1 = -1, maskPx = 0;
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const i = y * W + x; if (!mask[i]) continue;
    maskPx++; if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y;
  }
  if (maskPx === 0) return null;
  const left = x0, top = y0, right = x1 + 1, bottom = y1 + 1, width = right - left, height = bottom - top;
  const data = new Uint8ClampedArray(width * height * 4);
  const fillHex = fillMode === 'pixel' ? dominantLayerColor(aLayer, mask) : rgbToHex(fill);
  for (let y = top; y < bottom; y++) for (let x = left; x < right; x++) {
    const i = y * W + x; if (!mask[i]) continue;
    const so = i * 4; const dofs = ((y - top) * width + (x - left)) * 4;
    if (fillMode === 'pixel' && aLayer) {
      data[dofs] = aLayer[so]; data[dofs + 1] = aLayer[so + 1]; data[dofs + 2] = aLayer[so + 2]; data[dofs + 3] = 255;
    } else {
      data[dofs] = fill.r; data[dofs + 1] = fill.g; data[dofs + 2] = fill.b; data[dofs + 3] = 255;
    }
  }
  const st = inkStats(image, roi, mask);
  const coverage = st.inkBefore > 0 ? +(st.inkRemoved / st.inkBefore).toFixed(3) : 1;
  return {
    index: target.index, slid: target.slid, rank: target.rank, position_type: target.position_type, group: target.group, labelKey: target.labelKey,
    algorithm: algo, fallback: fallback || null, hybridKind, experimentKind: algo, previewAlgorithm: HYBRID_PREVIEW,
    fill: fillHex, fillHex, fillMode,
    left, top, right, bottom, width, height,
    maskPx, coverage, inkPx: st.inkBefore, inkRemovedPx: st.inkRemoved, residualInkPx: st.inkBefore - st.inkRemoved,
    imageData: { width, height, data }, warnings: [], reason: reason || 'ok',
  };
}

// ---------------- page runner ----------------
export function runHybridPage({ image, labels, rangeGroups, options = {} } = {}) {
  if (!image || !image.width || !image.height || !image.data) throw new Error('runHybridPage: image 必须是 {width,height,data}');
  const pageColorMax = Number.isFinite(Number(options.pageColorMax)) ? Number(options.pageColorMax) : HYBRID_DEFAULTS.pageColorMax;
  const aChromaMax = Number.isFinite(Number(options.aFallbackChromaMax)) ? Number(options.aFallbackChromaMax) : HYBRID_DEFAULTS.aFallbackChromaMax;
  A.setInkParams({ ...A_PLUS, ...(options.a || {}) });
  B.setContourParams({ ...B_PLUS, ...(options.b || {}) });
  const W = image.width, H = image.height;
  const { range, targets } = collectHybridTargets({ labels, width: W, height: H, rangeGroups });
  const pageChroma = pageChromaFrac(image);
  const warnings = [];
  const bGuards = { ...HYBRID_DEFAULTS.bGuards, ...(options.bGuards || {}) };
  // 所有目标框（像素 bbox）→ 传给 B.buildGroup 限制字形洞（保护文本框外的框线/装饰/断口碎片）
  const allRoiBoxes = targets.map((t) => {
    if (!t.vertices || t.vertices.length < 8) return null;
    const xs = [], ys = [];
    for (let k = 0; k < t.vertices.length; k += 2) { xs.push(t.vertices[k]); ys.push(t.vertices[k + 1]); }
    return {
      x0: Math.max(0, Math.floor(Math.min(...xs) * W)), y0: Math.max(0, Math.floor(Math.min(...ys) * H)),
      x1: Math.min(W, Math.ceil(Math.max(...xs) * W)), y1: Math.min(H, Math.ceil(Math.max(...ys) * H)),
    };
  }).filter(Boolean);

  if (pageChroma > pageColorMax) {
    const reason = `hybrid colour page guard: page chroma ${pageChroma.toFixed(2)} > ${pageColorMax}（hybrid 仅处理灰度漫画面）`;
    warnings.push(`page: ${reason}; all ${targets.length} boxes skipped`);
    const skipped = targets.map((t) => ({ ...t, reason, warnings: [] }));
    return {
      version: HYBRID_VERSION, previewAlgorithm: HYBRID_PREVIEW, range, pageChroma: +pageChroma.toFixed(3), pageColorBlocked: true,
      layers: [], skipped, targetsList: targets, warnings,
      info: { enabled: true, version: HYBRID_VERSION, previewAlgorithm: HYBRID_PREVIEW, pageChroma: +pageChroma.toFixed(3), pageColorBlocked: true, range },
      targets: targets.length, partial: skipped.length > 0,
    };
  }

  const page = B.makePageFromImage(image, {});
  const layers = []; const skipped = [];
  const seenLayerKeys = new Set();
  const addLayer = (rec, t) => {
    if (!rec) return false;
    const key = `${rec.algorithm}|${rec.left},${rec.top},${rec.right},${rec.bottom}|${rec.maskPx}|${rec.fill}`;
    if (bGuards.dedupeLayers && seenLayerKeys.has(key)) {
      warnings.push(`#${t.index}: 重复涂白层已去重（${rec.algorithm} bbox=${key.split('|')[1]}）`);
      return false;
    }
    seenLayerKeys.add(key);
    layers.push(rec);
    return true;
  };
  const evalBCandidate = (mask, maskArea, paintedStructural) => {
    if (paintedStructural > bGuards.maxPaintedStructuralDark) {
      return { ok: false, reason: `structural-dark-painted ${paintedStructural}>${bGuards.maxPaintedStructuralDark}` };
    }
    const cov = roiInkCoverage(image, roiBForGuard, mask);
    if (!cov.inkBefore) return { ok: false, reason: 'no-roi-ink' };
    if (cov.coverage < bGuards.minCoverage) {
      return { ok: false, reason: `low-coverage ${cov.coverage.toFixed(2)} (mask ${maskArea}, roi ${roiBForGuard.area})` };
    }
    if (cov.coverage < bGuards.minCoverageLoose && maskArea > bGuards.maxMaskPerRoi * roiBForGuard.area) {
      return { ok: false, reason: `low-coverage/roi-ratio cov=${cov.coverage.toFixed(2)} mask/roi=${(maskArea / Math.max(1, roiBForGuard.area)).toFixed(1)}` };
    }
    return { ok: true, coverage: +cov.coverage.toFixed(3) };
  };
  let roiBForGuard = null;
  for (const t of targets) {
    if (!t.vertices || t.vertices.length < 8) { skipped.push({ ...t, reason: 'no-geometry', warnings: [] }); continue; }
    // ---- 1) B+ (normal → edge) for type=1 ----
    let bReason = '';
    let accepted = null;
    let roiB = null, roiA = null;
    if (t.position_type === 1) {
      roiB = B.buildRoi(W, H, t.vertices, 0);
      roiBForGuard = roiB;
      if (roiB) {
        const ch = B.chooseDomain(page, roiB, '');
        if (ch.ok) {
          if (!page.cache.bgByBarrier.has(ch.barrierKey)) page.cache.bgByBarrier.set(ch.barrierKey, { bg: ch.bg, bgLum: ch.bgLum });
          const g = B.buildGroup(page, ch.barrierKey, ch.compId, { roiBoxes: allRoiBoxes, roiPad: bGuards.roiPad });
          const verdict = evalBCandidate(g.mask, g.stats.maskArea, g.stats.paintedStructuralDark || 0);
          if (verdict.ok) {
            accepted = { algo: 'hybrid-b', fallback: null, hybridKind: 'b', mask: g.mask, fill: g.fill, fillMode: 'solid', reason: 'ok' };
          } else bReason = `guard: ${verdict.reason}`;
        } else {
          bReason = ch.reason;
          const fails = (ch.candidates && ch.candidates[0] && ch.candidates[0].fails) || [];
          const edgeRelevant = fails.some((f) => f === 'touch-border' || f.startsWith('area>page12') || f.startsWith('area>80xROI'));
          if (edgeRelevant) {
            const ed = B.chooseEdgeDomain(page, roiB, ch);
            if (ed.ok) {
              const g = ed.group;
              const verdict = evalBCandidate(g.mask, g.stats.maskArea, 0);
              if (verdict.ok) accepted = { algo: 'hybrid-b', fallback: 'edge', hybridKind: 'b', mask: g.mask, fill: g.fill, fillMode: 'solid', reason: 'edge-recovery' };
              else bReason = `${bReason} | edge guard: ${verdict.reason}`;
            } else bReason = `${bReason} | ${ed.reason}`;
          }
        }
      } else bReason = 'invalid-roi';
    } else bReason = `position_type=${t.position_type}（框外/非框内 → B 不处理）`;

    if (accepted) {
      roiA = A.buildRoi(t.vertices, W, H);
      const rec = buildLayerRecord({ target: t, ...accepted, aLayer: null, roi: roiA || roiB, image });
      if (rec) { addLayer(rec, t); continue; }
      bReason = `${bReason} | empty-mask`;
    }

    // ---- 2) A+ fallback (ROI chroma guard) ----
    roiA = roiA || A.buildRoi(t.vertices, W, H);
    let aReason = '';
    if (roiA) {
      const ch = chromaFracOfRoi(image, roiA);
      if (ch <= aChromaMax) {
        const run = A.inktrace(image, roiA, A.getInkParams());
        if (run.result.status === 'ok') {
          const rec = buildLayerRecord({
            target: t, algo: 'hybrid-a', fallback: 'inktrace', hybridKind: 'a', mask: run.mask, fill: null, fillMode: 'pixel',
            aLayer: run.layer, roi: roiA, image, reason: 'ink-fallback',
          });
          if (rec) { addLayer(rec, t); continue; }
          aReason = 'empty-mask';
        } else aReason = run.result.reason || 'skip';
      } else aReason = `A+ skipped by chroma guard (${ch.toFixed(2)}>${aChromaMax})`;
    } else aReason = 'invalid-roi';

    // ---- 3) N: non-bubble flat-bg text-only (type=2 only) ----
    let nReason = '';
    if (t.position_type === 2 && roiA) {
      const est = B.estimateBg(image, page.lum, roiA);
      const nres = tryNonBubbleFlatText(image, roiA, est);
      if (nres.ok) {
        const rec = buildLayerRecord({
          target: t, algo: 'hybrid-n', fallback: 'non-bubble', hybridKind: 'n', mask: nres.mask, fill: nres.fill, fillMode: 'solid',
          aLayer: null, roi: roiA, image, reason: 'non-bubble-flat-bg',
        });
        if (rec) { addLayer(rec, t); continue; }
        nReason = 'empty-mask';
      } else nReason = nres.reason;
    }

    // ---- 4) skip ----
    const parts = [];
    if (bReason) parts.push(`B+: ${bReason}`);
    if (aReason) parts.push(`A+: ${aReason}`);
    if (nReason) parts.push(nReason);
    skipped.push({ ...t, reason: parts.join(' | ') || 'no-accept', warnings: [] });
  }

  return {
    version: HYBRID_VERSION, previewAlgorithm: HYBRID_PREVIEW, range, pageChroma: +pageChroma.toFixed(3), pageColorBlocked: false,
    layers, skipped, targetsList: targets, warnings,
    info: {
      enabled: true, version: HYBRID_VERSION, previewAlgorithm: HYBRID_PREVIEW, pageChroma: +pageChroma.toFixed(3),
      pageColorBlocked: false, range, targets: targets.length, bGuards,
    },
    targets: targets.length, partial: skipped.length > 0 || layers.some((l) => !!l.fallback),
  };
}

// ---------------- Round23: PSD export helpers ----------------
/** 与预览 overlayFromLayers 一致的排序权重：B 在前、A 次之、N 最后（重叠时后者覆盖）。 */
export const HYBRID_EXPORT_RANK = Object.freeze({ 'hybrid-b': 0, 'hybrid-a': 1, 'hybrid-n': 2 });

function emptyExportLayer({ key, name, algorithm, algorithms }) {
  return {
    key, name, algorithm, algorithms: [...algorithms],
    left: 0, top: 0, right: 1, bottom: 1,
    imageData: { width: 1, height: 1, data: new Uint8ClampedArray(4) },
    maskPx: 0, sourceMaskPx: 0, sourceLayers: 0, empty: true,
  };
}

function countOpaquePx(data) {
  let n = 0;
  for (let i = 3; i < data.length; i += 4) if (data[i] !== 0) n++;
  return n;
}

function mergeLayerGroup({ layers, width, height, key, name, algorithm, algorithms }) {
  const W = Number.isFinite(Number(width)) && Number(width) > 0 ? Number(width) : Infinity;
  const H = Number.isFinite(Number(height)) && Number(height) > 0 ? Number(height) : Infinity;
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  let sourceMaskPx = 0;
  const usable = [];
  for (const l of layers) {
    const img = l && l.imageData;
    if (!img || !(img.width > 0) || !(img.height > 0) || !img.data) continue;
    const lx = Math.max(0, Math.trunc(Number(l.left) || 0));
    const ly = Math.max(0, Math.trunc(Number(l.top) || 0));
    const lr = Math.min(W, lx + img.width);
    const lb = Math.min(H, ly + img.height);
    if (!(lr > lx) || !(lb > ly)) continue;
    usable.push({ l, lx, ly, lr, lb });
    x0 = Math.min(x0, lx); y0 = Math.min(y0, ly);
    x1 = Math.max(x1, lr); y1 = Math.max(y1, lb);
    sourceMaskPx += Number(l.maskPx) || 0;
  }
  if (!usable.length || !Number.isFinite(x0)) {
    return emptyExportLayer({ key, name, algorithm, algorithms });
  }
  const w = x1 - x0, h = y1 - y0;
  const data = new Uint8ClampedArray(w * h * 4);
  for (const { l, lx, ly, lr, lb } of usable) {
    const { width: lw, height: lh, data: src } = l.imageData;
    for (let y = 0; y < lh; y++) {
      const dy = ly + y;
      if (dy < y0 || dy >= y1) continue;
      for (let x = 0; x < lw; x++) {
        const dx = lx + x;
        if (dx < x0 || dx >= x1 || dx >= lr || dy >= lb) continue;
        const so = (y * lw + x) * 4;
        const a = src[so + 3];
        if (!a) continue;
        // 预览 overlay 对 alpha>0 的像素按不透明覆盖（hybrid 引擎只产出 0/255）。
        // 这里采用同一语义，保证 PSD 两层合成结果与预览 overlay 逐像素一致。
        const d = ((dy - y0) * w + (dx - x0)) * 4;
        data[d] = src[so];
        data[d + 1] = src[so + 1];
        data[d + 2] = src[so + 2];
        data[d + 3] = 255;
      }
    }
  }
  const maskPx = countOpaquePx(data);
  if (!maskPx) return emptyExportLayer({ key, name, algorithm, algorithms });
  return {
    key, name, algorithm, algorithms: [...algorithms],
    left: x0, top: y0, right: x1, bottom: y1,
    imageData: { width: w, height: h, data },
    maskPx, sourceMaskPx, sourceLayers: usable.length, empty: false,
  };
}

/**
 * Round23：把 runHybridPage 的逐框层合并为 PSD 导出用的固定 2 层（始终返回 2 项）。
 *   [0] 涂白·整泡（hybrid-b）      = 所有 hybrid-b（含 B-edge），按结果顺序覆盖；
 *   [1] 涂白·仅文字（hybrid-a/n）  = 所有 hybrid-a + hybrid-n，A 在前 N 在后（= 预览 overlay 的 B→A→N 顺序）。
 * 某类没有命中时返回 1×1 全透明空层（仍占 1 层，保证 PSD 里有固定 2 层）；是否创建「涂白」组由调用方按
 * 是否有任何接受框决定（全部 skip / 彩色页 → 调用方不建组）。
 * 输入：runHybridPage 的 layers；输出层含 left/top/right/bottom/imageData/maskPx/empty 等。
 */
export function mergeHybridLayersForExport({ width, height, layers } = {}) {
  const all = Array.isArray(layers) ? layers.filter(Boolean) : [];
  const b = all.filter((l) => l.algorithm === 'hybrid-b');
  const a = all.filter((l) => l.algorithm === 'hybrid-a');
  const n = all.filter((l) => l.algorithm === 'hybrid-n');
  const out = [
    mergeLayerGroup({
      layers: b, width, height, key: 'b', name: HYBRID_EXPORT_LAYER_NAMES.bubble,
      algorithm: 'hybrid-b', algorithms: ['hybrid-b'],
    }),
    mergeLayerGroup({
      layers: [...a, ...n], width, height, key: 'an', name: HYBRID_EXPORT_LAYER_NAMES.text,
      algorithm: 'hybrid-a/n', algorithms: ['hybrid-a', 'hybrid-n'],
    }),
  ];
  return {
    layers: out,
    layerNames: out.map((l) => l.name),
    accepted: b.length + a.length + n.length,
    counts: { b: b.length, a: a.length, n: n.length },
  };
}

export const _internal = { HYBRID_DEFAULTS, A_PLUS, B_PLUS, DARK_LUM };
