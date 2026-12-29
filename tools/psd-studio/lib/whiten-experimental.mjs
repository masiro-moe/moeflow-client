/**
 * 实验性/自动涂白算法（task-51；Round25 起拆分为 D1/纯色填充 + S1 自动 + pattern 实验）。
 *
 * 来源：D1 / S1 原型算法（早期评估阶段）。生产化时加严了入口守卫：
 *  - D1 `darkBrightErase`：暗底亮字（纯黑/近黑平涂底 + 亮字）→ 只擦亮字并填暗底色，返回
 *    `textColor:'#FFFFFF'`。只对 safe 路径 reason=dark-bg 的框尝试；暗纹理/暗彩色/错位暗部/
 *    无亮字一律 skip（P8 负例不纳入验收，仍会被拒）。
 *  - S1 `inkOnlyPatch`：网点/半透明/彩色底黑字 → 只擦字形 + 邻域 patch 填充（保留网点/纹理/
 *    半透明画面）。`s1GateReason` 在运行前做严格门槛（宽框 + 内容长度 + safe reason/位置）；
 *    背景低尺度守卫区分平坦/网点（严格）与彩色/半透明（放宽但要求覆盖率/数量更高）。
 *  - 两个函数都只修改 mask 内像素；输出 `probe` 供上层裁成独立透明底涂白层，绝不覆盖原图。
 *
 * Round25（`whiten-v2-safe.5`）：
 *  - `solidFlatErase`：D1 的平涂扩展——非近白、低彩度（≤72）、低尺度均匀的平涂灰/暗/纯色底，
 *    无论亮字（白字）还是暗字（黑字）都按对比检测字形连通域 → 用背景中位色回填旧字 + AA 滞后生长，
 *    并按 WCAG 对比度自动给出逐框 textColor（白/黑；近白底返回 null 保持全局默认）。
 *    严格守卫：背景须占 ROI ≥58%、同色均匀 ≥85%、3×3 高频能量 ≤22%；暗纹理/暗彩色纹理/网点/
 *    半透明/画面/错位暗部全部拒绝（P8 仍由 D1 拒绝）。
 *  - S1 `inkOnlyPatch`：Round25 由 `textureAuto=true` 独立启用；patch 局部细搜索（粗 5px→细 1px）
 *    降低网点相位错位造成的 patch ghost；fillRgb 取 patch 实际中位色并据此自动 textColor。
 *  - `autoTextColorForFill`：SafeBubble/SafeText/S1/pattern/D1 统一逐框文字色（仅非近白底写入）。
 */

import {
  makePageFromImage, setContourParams, buildRoi, chooseDomain, buildGroup,
} from './whiten-hybrid-contour.mjs';

export const EXP_VERSION = 'whiten-exp-v3';

const EXP_DEFAULTS = Object.freeze({
  // D1
  darkBgMaxLum: 60,
  darkBgMaxChroma: 42,
  minDarkFrac: 0.45,
  minDarkUniformFrac: 0.80,
  brightLum: 180,
  brightMaxChroma: 48,
  minGlyphArea: 20,
  maxGlyphArea: 2600,
  maxGlyphDim: 110,
  maxElong: 4.5,
  minFill: 0.16,
  minRingDark: 0.50,
  minInkFrac: 0.06,
  maxInkFrac: 0.50,
  minInkPx: 250,
  minCount: 2,
  // Round25 平涂扩展（D1 之后；非近白平涂灰/暗/低彩度纯色）
  nearWhiteRelLum: 0.75, // WCAG 相对亮度 ≥0.75（约 #e2e2e2 以上）视为近白：不自动改文字色
  flatBgTol: 24, // 与主背景色的最大通道差 ≤24 视为背景像素
  flatBgUnifTol: 12, // 背景像素内 ≤12 视为均匀（否则半透明条纹/渐变/纹理）
  flatMaxChroma: 72, // 平涂底彩度上限（低彩度彩色；高饱和画面/封面拒绝）
  flatMinBgFrac: 0.58, // ROI 内背景像素占比下限
  flatMinBgUnifFrac: 0.85, // 背景像素中「均匀」占比下限
  flatHfRange: 24, // 3×3 局部亮度极差 ≥24 记为高频像素
  flatMaxHfFrac: 0.22, // 高频像素占比上限（网点/纹理/画面/黑发 >0.25，平涂约 0.04）
  flatGlyphContrast: 80, // 与背景最大通道差 ≥80 才可能字形（低对比白字/灰字不接）
  flatMinCount: 2, // 至少 2 个字形连通域（单勾选/单图标不接）
  flatMinInkPx: 250,
  flatMinInkFrac: 0.02,
  flatMaxInkFrac: 0.40,
  flatMinRingBg: 0.50, // 字形 bbox+3 环带背景占比下限
  flatAaGrowPx: 2, // 2px 基础 AA 后再做最多 2px 滞后生长
  flatAaMaxContrast: 64, // 滞后生长只进入与背景最大通道差 ≤64 的 AA/近背景像素
  flatMaxResidualFrac: 0.02, // 未覆盖强字形像素 / ROI 上限（诊断守卫）
  // S1
  tile: 32,
  tilePctl: 0.88,
  contrast: 46,
  inkMaxLum: 170,
  minArea: 24,
  maxArea: 3200,
  maxDim: 110,
  s1MinFill: 0.10,
  s1MaxFill: 0.84,
  thickMinArea: 60,
  s1MinInkPx: 80,
  aaContrast: 12,
  textDilate: 2,
  // Round25：S1 外圈/patch ghost——粗搜索后局部 1px 细搜索
  patchFineRadius: 5,
  patchFineSeeds: 4,
  patchCoarseStep: 5,
  patchCoarseSpan: 64,
  // Round25：S1 局部对比度驱动滞后 AA 生长（基础 2px 后，再进 AA 带 12≤contrast<46，最多 2 步）
  s1AaGrowPx: 2,
  patchPad: 56,
  srcMinLum: 70,
  // 背景低尺度守卫
  lfStdMax: 6,
  lfRangeMax: 16,
  lfChromaMedMax: 10,
  lfChromaP90Max: 16,
  // 彩色/半透明放宽（实验；要求更高覆盖/数量）
  lfStdMaxColored: 8,
  lfRangeMaxColored: 20,
  lfChromaMedMaxColored: 24,
  lfChromaP90MaxColored: 45,
  // 输出量门槛（加严）
  expMinCountFlat: 6,
  expMinInkFlat: 800,
  expMinInkFracFlat: 0.04,
  expMaxInkFrac: 0.45,
  expMinCoverageFlat: 0.20,
  expMinCountColored: 8,
  expMinInkColored: 1500,
  expMinInkFracColored: 0.06,
  expMinCoverageColored: 0.75,
  // 入口 geometry/text 门槛
  gateMinAspect: 1.6,
  gateMinPlainLen: 4,
  gateMaxPlainLen: 40,
  // Round19：闭合网点/透明气泡整泡净色填充（实验；仅灰度页 + position_type=1 闭合泡）
  patternPageColorMax: 0.08,
  patternMinCoverage: 0.35,
  patternMinCoverageLoose: 0.6,
  patternMaxMaskPerRoi: 3,
  patternMaxPaintedStructuralDark: 80,
  patternRoiPad: 12,
  patternMinMaskPx: 200,
});

const lum = (r, g, b) => 0.299 * r + 0.587 * g + 0.114 * b;
const chromaOf = (r, g, b) => Math.max(r, g, b) - Math.min(r, g, b);
const clampInt = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);

function countMask(mask) {
  let n = 0;
  for (let i = 0; i < mask.length; i++) if (mask[i]) n++;
  return n;
}

function dominantColor(image, mask, bbox) {
  const { width, data } = image;
  const bins = new Uint32Array(4096);
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!mask[i]) continue;
    const o = i * 4;
    bins[((data[o] >> 4) << 8) | ((data[o + 1] >> 4) << 4) | (data[o + 2] >> 4)]++;
  }
  let best = 0, bestN = -1;
  for (let b = 0; b < 4096; b++) if (bins[b] > bestN) { bestN = bins[b]; best = b; }
  if (bestN <= 0) return null;
  const br = (best >> 8) << 4, bgc = ((best >> 4) & 15) << 4, bb = (best & 15) << 4;
  let r = 0, g = 0, b = 0, n = 0;
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!mask[i]) continue;
    const o = i * 4;
    if ((data[o] >> 4) * 16 === br && (data[o + 1] >> 4) * 16 === bgc && (data[o + 2] >> 4) * 16 === bb) { r += data[o]; g += data[o + 1]; b += data[o + 2]; n++; }
  }
  return n ? { r: Math.round(r / n), g: Math.round(g / n), b: Math.round(b / n) } : null;
}

function cloneImage(image) {
  return { width: image.width, height: image.height, data: new Uint8ClampedArray(image.data) };
}

function medianOfValues(values) {
  if (!values.length) return 0;
  const a = Array.from(values).sort((x, y) => x - y);
  return a[Math.floor(a.length / 2)];
}

function medianRgb(image, mask, predicate) {
  const { data } = image;
  const rs = [], gs = [], bs = [];
  for (let i = 0; i < mask.length; i++) {
    if (!mask[i]) continue;
    const o = i * 4;
    if (predicate && !predicate(data[o], data[o + 1], data[o + 2])) continue;
    rs.push(data[o]); gs.push(data[o + 1]); bs.push(data[o + 2]);
  }
  if (!rs.length) return null;
  return { r: medianOfValues(rs), g: medianOfValues(gs), b: medianOfValues(bs) };
}

function hexOf(c) {
  return '#' + [c.r, c.g, c.b].map((v) => clampInt(Math.round(v), 0, 255).toString(16).padStart(2, '0')).join('');
}

const srgbToLinear = (v) => {
  const c = clampInt(Number(v), 0, 255) / 255;
  return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
};

/** WCAG 2.x 相对亮度（0..1）；入参可为 {r,g,b} 或 #rrggbb。 */
export function relativeLuminance(fill) {
  let r, g, b;
  if (typeof fill === 'string') {
    const m = /^#?([0-9a-f]{6})$/i.exec(fill.trim());
    if (!m) return null;
    const n = parseInt(m[1], 16);
    r = (n >> 16) & 255; g = (n >> 8) & 255; b = n & 255;
  } else if (fill && typeof fill === 'object') {
    if (Array.isArray(fill)) { r = Number(fill[0]); g = Number(fill[1]); b = Number(fill[2]); }
    else { r = Number(fill.r); g = Number(fill.g); b = Number(fill.b); }
  } else return null;
  if (![r, g, b].every(Number.isFinite)) return null;
  return 0.2126 * srgbToLinear(r) + 0.7152 * srgbToLinear(g) + 0.0722 * srgbToLinear(b);
}

/**
 * 逐框自动文字色：按 WCAG 对比度在 #FFFFFF / #000000 中选对比更高者（白字 vs 黑字）。
 * 近白底（相对亮度 ≥ nearWhiteRelLum）返回 null → 不写 textColor，沿用全局默认（白气泡/白底）。
 * 例：bg 70→#FFFFFF（9.2:1）、bg 100→#FFFFFF（5.9:1）、bg 120→#000000（4.76:1，略高于白字 4.42:1）、
 *     bg 200→#000000（12.6:1）、纯黑→#FFFFFF（21:1）。
 */
export function autoTextColorForFill(fill, options = {}) {
  const info = autoTextColorInfo(fill, options);
  return info ? info.textColor : null;
}

/** 返回 {textColor, relLum, contrastWhite, contrastBlack, nearWhite} 供诊断/报告（近白时 textColor=null）。 */
export function autoTextColorInfo(fill, options = {}) {
  const nearWhite = options.nearWhiteRelLum ?? EXP_DEFAULTS.nearWhiteRelLum;
  const L = relativeLuminance(fill);
  if (L === null) return null;
  const contrastWhite = 1.05 / (L + 0.05);
  const contrastBlack = (L + 0.05) / 0.05;
  const isNearWhite = L >= nearWhite;
  return {
    textColor: isNearWhite ? null : (contrastWhite > contrastBlack ? '#FFFFFF' : '#000000'),
    relLum: +L.toFixed(4),
    contrastWhite: +contrastWhite.toFixed(2),
    contrastBlack: +contrastBlack.toFixed(2),
    nearWhite: isNearWhite,
  };
}

/** 8 连通域；限定在 roi 内。返回 {pixels, area, bbox, touch}；touch = 触及 ROI 边界（4 邻域越界）。 */
function connectedComponents8(mask, roi, bbox, width, height) {
  const comps = [];
  const seen = new Uint8Array(width * height);
  const stack = new Int32Array(width * height);
  const x0b = Math.max(0, bbox.x0), y0b = Math.max(0, bbox.y0);
  const x1b = Math.min(width, bbox.x1), y1b = Math.min(height, bbox.y1);
  for (let y = y0b; y < y1b; y++) for (let x = x0b; x < x1b; x++) {
    const start = y * width + x;
    if (!mask[start] || seen[start]) continue;
    let sp = 0; stack[sp++] = start; seen[start] = 1;
    const pixels = [];
    let x0 = x, x1 = x, y0 = y, y1 = y, touch = false;
    while (sp > 0) {
      const i = stack[--sp]; pixels.push(i);
      const px = i % width, py = (i - px) / width;
      if (px < x0) x0 = px; if (px > x1) x1 = px; if (py < y0) y0 = py; if (py > y1) y1 = py;
      if (px === 0 || py === 0 || px === width - 1 || py === height - 1 || !roi[i - 1] || !roi[i + 1] || !roi[i - width] || !roi[i + width]) touch = true;
      for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
        if (dx === 0 && dy === 0) continue;
        const nx = px + dx, ny = py + dy;
        if (nx < 0 || ny < 0 || nx >= width || ny >= height) continue;
        const n = ny * width + nx;
        if (!mask[n] || seen[n] || !roi[n]) continue;
        seen[n] = 1; stack[sp++] = n;
      }
    }
    comps.push({ pixels, area: pixels.length, bbox: { x0, y0, x1: x1 + 1, y1: y1 + 1 }, touch });
  }
  return comps;
}

/** 4/8 邻域膨胀；limit 为可进入掩码（可空）。 */
function dilateMask8(mask, width, height, steps, limit = null) {
  let cur = mask;
  for (let s = 0; s < steps; s++) {
    const next = new Uint8Array(cur);
    for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
      const i = y * width + x;
      if (cur[i]) { next[i] = 1; continue; }
      if (limit && !limit[i]) continue;
      let hit = false;
      for (let dy = -1; dy <= 1 && !hit; dy++) for (let dx = -1; dx <= 1; dx++) {
        if (dx === 0 && dy === 0) continue;
        const nx = x + dx, ny = y + dy;
        if (nx < 0 || ny < 0 || nx >= width || ny >= height) continue;
        if (cur[ny * width + nx]) { hit = true; break; }
      }
      if (hit) next[i] = 1;
    }
    if (limit) for (let i = 0; i < next.length; i++) if (!limit[i]) next[i] = 0;
    cur = next;
  }
  return cur;
}

/** 裁出透明底涂白层；像素取自 probe（S1 为 patch 纹理填充；D1 为暗底色；普通层亦可用）。 */
export function cropLayerFromProbe(mask, probe, fill, width, height) {
  let minx = width, miny = height, maxx = -1, maxy = -1, n = 0;
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
    const i = y * width + x; if (!mask[i]) continue;
    n++;
    if (x < minx) minx = x; if (x > maxx) maxx = x; if (y < miny) miny = y; if (y > maxy) maxy = y;
  }
  if (!n || maxx < 0) return null;
  const w = maxx - minx + 1, h = maxy - miny + 1;
  const out = new Uint8ClampedArray(w * h * 4);
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const gx = x + minx, gy = y + miny;
    const i = gy * width + gx;
    if (!mask[i]) continue;
    const so = i * 4, o = (y * w + x) * 4;
    out[o] = probe.data[so]; out[o + 1] = probe.data[so + 1]; out[o + 2] = probe.data[so + 2]; out[o + 3] = 255;
  }
  return { width: w, height: h, left: minx, top: miny, right: maxx + 1, bottom: maxy + 1, pixelCount: n, data: out, fill };
}

// ---------------------------------------------------------------------------
// D1：暗底亮字擦除（P7 / 真实 0008 #07、0017 #00）
// ---------------------------------------------------------------------------

export function darkBrightErase(image, rois, bgIn = null, options = {}) {
  const P = { ...EXP_DEFAULTS, ...options };
  const { width, height, data } = image;
  const base = rois.base, bbox = rois.baseBBox;
  const roiArea = countMask(base);
  const bg = bgIn || dominantColor(image, base, bbox) || { r: 0, g: 0, b: 0 };
  const lumBg = lum(bg.r, bg.g, bg.b);
  const chromaBg = chromaOf(bg.r, bg.g, bg.b);
  let darkPx = 0, uniformPx = 0, brightPx = 0, darkChromaSum = 0, darkChromaHighPx = 0;
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!base[i]) continue;
    const o = i * 4;
    const l = lum(data[o], data[o + 1], data[o + 2]);
    if (l < 110) {
      darkPx++;
      const ch = chromaOf(data[o], data[o + 1], data[o + 2]);
      darkChromaSum += ch;
      if (ch > 16) darkChromaHighPx++;
      const md = Math.max(Math.abs(data[o] - bg.r), Math.abs(data[o + 1] - bg.g), Math.abs(data[o + 2] - bg.b));
      if (l < Math.max(45, lumBg + 40) && md <= 32) uniformPx++;
    }
    if (l >= P.brightLum) brightPx++;
  }
  const darkFrac = roiArea ? darkPx / roiArea : 0;
  const darkUniformFrac = darkPx ? uniformPx / darkPx : 0;
  const darkChromaMean = darkPx ? darkChromaSum / darkPx : 0;
  const darkChromaHighFrac = darkPx ? darkChromaHighPx / darkPx : 0;
  const stats = {
    roiArea, bg: [bg.r, bg.g, bg.b], lumBg: +lumBg.toFixed(1), chromaBg,
    darkFrac: +darkFrac.toFixed(3), darkUniformFrac: +darkUniformFrac.toFixed(3),
    darkChromaMean: +darkChromaMean.toFixed(1), darkChromaHighFrac: +darkChromaHighFrac.toFixed(3),
    brightFrac: +(roiArea ? brightPx / roiArea : 0).toFixed(3),
  };
  if (!(lumBg <= P.darkBgMaxLum && chromaBg <= P.darkBgMaxChroma && darkFrac >= P.minDarkFrac)) {
    return { ok: false, isDark: false, reason: 'not-dark-flat-bg', algorithm: 'dark-bright-erase', stats };
  }
  if (darkChromaMean > 8 || darkChromaHighFrac > 0.15) {
    return { ok: false, isDark: true, reason: 'dark-bg-colored', algorithm: 'dark-bright-erase', stats };
  }
  if (darkUniformFrac < P.minDarkUniformFrac) {
    return { ok: false, isDark: true, reason: 'dark-bg-textured', algorithm: 'dark-bright-erase', stats };
  }
  // 亮连通域（仅 ROI 内；lum>=180 且 chroma<=48）
  const brightMask = new Uint8Array(width * height);
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!base[i]) continue;
    const o = i * 4;
    if (lum(data[o], data[o + 1], data[o + 2]) >= P.brightLum && chromaOf(data[o], data[o + 1], data[o + 2]) <= P.brightMaxChroma) brightMask[i] = 1;
  }
  const comps = connectedComponents8(brightMask, base, bbox, width, height);
  const accepted = [], rejected = [];
  for (const c of comps) {
    const bw = c.bbox.x1 - c.bbox.x0, bh = c.bbox.y1 - c.bbox.y0;
    const maxDim = Math.max(bw, bh), minDim = Math.max(1, Math.min(bw, bh));
    const fill = c.area / Math.max(1, bw * bh);
    const elong = maxDim / minDim;
    // 环带暗占比（bbox 外扩 3px，ROI 内；排除本连通域与亮像素）
    let ringN = 0, ringDark = 0;
    for (let y = Math.max(bbox.y0, c.bbox.y0 - 3); y < Math.min(bbox.y1, c.bbox.y1 + 3); y++) {
      for (let x = Math.max(bbox.x0, c.bbox.x0 - 3); x < Math.min(bbox.x1, c.bbox.x1 + 3); x++) {
        if (x >= c.bbox.x0 && x < c.bbox.x1 && y >= c.bbox.y0 && y < c.bbox.y1) continue;
        const i = y * width + x; if (!base[i]) continue;
        const o = i * 4;
        const l = lum(data[o], data[o + 1], data[o + 2]);
        if (l >= P.brightLum) continue;
        ringN++;
        if (l < 110) ringDark++;
      }
    }
    const ringDarkFrac = ringN ? ringDark / ringN : 0;
    let reason = null;
    if (c.touch) reason = 'touch-roi';
    else if (c.area < P.minGlyphArea) reason = 'too-small';
    else if (c.area > P.maxGlyphArea) reason = 'too-large';
    else if (maxDim > P.maxGlyphDim) reason = 'too-long';
    else if (elong > P.maxElong && maxDim > 70) reason = 'elongated';
    else if (fill < P.minFill && c.area > 80) reason = 'too-sparse';
    else if (fill > 0.95 && c.area > 600) reason = 'solid-blob';
    else if (ringDarkFrac < P.minRingDark) reason = 'ring-not-dark';
    if (reason) { rejected.push({ ...c, reason, fill: +fill.toFixed(2), ringDarkFrac: +ringDarkFrac.toFixed(2) }); continue; }
    accepted.push({ ...c, fill, ringDarkFrac });
  }
  const acceptedInk = accepted.reduce((s, c) => s + c.area, 0);
  const rejectedInk = rejected.reduce((s, c) => s + c.area, 0);
  const inkFrac = roiArea ? acceptedInk / roiArea : 0;
  const ok = accepted.length >= P.minCount && acceptedInk >= P.minInkPx && inkFrac >= P.minInkFrac && inkFrac <= P.maxInkFrac;
  const baseStats = {
    ...stats,
    brightComps: comps.length,
    acceptedCount: accepted.length,
    acceptedInk,
    inkFrac: +inkFrac.toFixed(3),
    rejectedCount: rejected.length,
    coverage: +(acceptedInk / Math.max(1, acceptedInk + rejectedInk)).toFixed(3),
    rejectedTop: rejected.sort((a, b) => b.area - a.area).slice(0, 5).map((c) => ({ area: c.area, reason: c.reason, fill: c.fill, ringDarkFrac: c.ringDarkFrac })),
    thresholds: P,
  };
  if (!ok) {
    return { ok: false, isDark: true, reason: 'dark-bg-no-bright-text', algorithm: 'dark-bright-erase', stats: baseStats };
  }
  // 擦除 mask = 接受字形 core + 2px AA 膨胀（仅限 ROI 且不进入被拒亮块/白边）
  const coreMask = new Uint8Array(width * height);
  for (const c of accepted) for (const i of c.pixels) coreMask[i] = 1;
  const rejectedBright = new Uint8Array(width * height);
  for (const c of rejected) for (const i of c.pixels) rejectedBright[i] = 1;
  const limit = new Uint8Array(width * height);
  for (let i = 0; i < limit.length; i++) if (base[i] && !rejectedBright[i]) limit[i] = 1;
  const mask = dilateMask8(coreMask, width, height, P.textDilate, limit);
  // 填充色 = ROI 内暗核心像素中位色（0008/0017 均为 #040404）
  const darkCoreMask = new Uint8Array(width * height);
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!base[i]) continue;
    const o = i * 4;
    const l = lum(data[o], data[o + 1], data[o + 2]);
    const md = Math.max(Math.abs(data[o] - bg.r), Math.abs(data[o + 1] - bg.g), Math.abs(data[o + 2] - bg.b));
    if (l < Math.max(45, lumBg + 40) && md <= 32) darkCoreMask[i] = 1;
  }
  const fillRgb = medianRgb(image, darkCoreMask) || bg;
  const probe = cloneImage(image);
  let maskPx = 0;
  for (let i = 0; i < mask.length; i++) {
    if (!mask[i]) continue;
    maskPx++;
    const o = i * 4;
    probe.data[o] = fillRgb.r; probe.data[o + 1] = fillRgb.g; probe.data[o + 2] = fillRgb.b; probe.data[o + 3] = 255;
  }
  // 残亮量测（诊断）
  let residualBrightPx = 0;
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!base[i] || rejectedBright[i]) continue;
    const o = i * 4;
    if (lum(probe.data[o], probe.data[o + 1], probe.data[o + 2]) >= P.brightLum) residualBrightPx++;
  }
  return {
    ok: true, isDark: true, algorithm: 'dark-bright-erase', reason: null,
    experiment: 'dark-bright-erase', experimentalKind: 'dark-bg-white-text',
    experimentalReason: 'experimental-dark-bright-erase',
    mask, probe, fillRgb, fillHex: hexOf(fillRgb), fillMode: 'solid', texturePreserved: false,
    textColor: '#FFFFFF', inkPx: acceptedInk, coverage: baseStats.coverage, maskPx,
    residualBrightPx, stats: { ...baseStats, residualBrightPx },
  };
}

// ---------------------------------------------------------------------------
// Round25：平涂灰/暗/低彩度纯色自动填充（D1 扩展；由 solidBg 控制，独立于 experimental）
// ---------------------------------------------------------------------------

/**
 * 平涂底色（非近白、低彩度、低尺度均匀）自动填充：
 *  - 背景：ROI 主色；要求相对亮度 < nearWhiteRelLum、彩度 ≤ flatMaxChroma、背景占比 ≥58%、
 *    背景像素均匀度 ≥85%、3×3 高频能量占比 ≤22%（网点/半透明条纹/画面/黑发全部拒绝）。
 *  - 字形：与背景最大通道差 ≥80 的 8 连通域；沿用 D1 的尺寸/填充/细长/实心块守卫，
 *    并要求环带 (bbox+3) 背景占比 ≥0.50；全部接受字形必须同极性（深底亮字或浅底暗字）。
 *  - 填充：背景匹配像素的中位 RGB；mask = 字形 core + 2px AA + 最多 2px 滞后生长
 *    （只进入与背景差 ≤64 的 AA/近背景像素；被拒连通域及其 2px 邻域受保护）。
 *  - 文字色：autoTextColorForFill(fill)（WCAG 对比度；近白不走这里）。
 * 返回结构与 darkBrightErase 同形（experiment='solid-bg-fill'，fillMode='solid'）。
 */
export function solidFlatErase(image, rois, bgIn = null, options = {}) {
  const P = { ...EXP_DEFAULTS, ...options };
  const { width, height, data } = image;
  const base = rois.base, bbox = rois.baseBBox;
  const roiArea = countMask(base);
  const bg = bgIn || dominantColor(image, base, bbox) || { r: 0, g: 0, b: 0 };
  const lumBg = lum(bg.r, bg.g, bg.b);
  const relBg = relativeLuminance(bg);
  const chromaBg = chromaOf(bg.r, bg.g, bg.b);
  const stats = { roiArea, bg: [bg.r, bg.g, bg.b], lumBg: +lumBg.toFixed(1), relLum: +relBg.toFixed(3), chromaBg };
  const fail = (reason, extra = {}) => ({
    ok: false, reason, algorithm: 'solid-bg-fill', experiment: 'solid-bg-fill',
    stats: { ...stats, ...extra },
  });
  if (relBg >= P.nearWhiteRelLum) return fail('flat-bg-near-white');
  if (chromaBg > P.flatMaxChroma) return fail('flat-bg-colored');
  const N = width * height;
  const bgMask = new Uint8Array(N);
  const glyphMask = new Uint8Array(N);
  let bgMatch = 0, bgUnif = 0, darkPx = 0, brightPx = 0;
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!base[i]) continue;
    const o = i * 4;
    const l = lum(data[o], data[o + 1], data[o + 2]);
    const md = Math.max(Math.abs(data[o] - bg.r), Math.abs(data[o + 1] - bg.g), Math.abs(data[o + 2] - bg.b));
    if (md <= P.flatBgTol) { bgMatch++; bgMask[i] = 1; if (md <= P.flatBgUnifTol) bgUnif++; }
    if (l < 110) darkPx++;
    if (l >= 180) brightPx++;
    if (md >= P.flatGlyphContrast) glyphMask[i] = 1;
  }
  const bgFrac = roiArea ? bgMatch / roiArea : 0;
  const bgUnifFrac = bgMatch ? bgUnif / bgMatch : 0;
  Object.assign(stats, {
    bgFrac: +bgFrac.toFixed(3), bgUnifFrac: +bgUnifFrac.toFixed(3),
    darkFrac: +(roiArea ? darkPx / roiArea : 0).toFixed(3), brightFrac: +(roiArea ? brightPx / roiArea : 0).toFixed(3),
  });
  if (bgFrac < P.flatMinBgFrac) return fail('flat-bg-not-dominant');
  if (bgUnifFrac < P.flatMinBgUnifFrac) return fail('flat-bg-nonuniform');
  // 3×3 局部亮度极差 → 高频占比（网点/纹理/线稿 >0.25；平涂约 0.04）
  let hf = 0, hfN = 0;
  for (let y = Math.max(1, bbox.y0); y < Math.min(height - 1, bbox.y1); y++) {
    for (let x = Math.max(1, bbox.x0); x < Math.min(width - 1, bbox.x1); x++) {
      const i = y * width + x; if (!base[i]) continue;
      hfN++;
      let mn = 999, mx = -1;
      for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
        const o = (i + dy * width + dx) * 4;
        const l = lum(data[o], data[o + 1], data[o + 2]);
        if (l < mn) mn = l; if (l > mx) mx = l;
      }
      if (mx - mn >= P.flatHfRange) hf++;
    }
  }
  const hfFrac = hfN ? hf / hfN : 0;
  stats.hfFrac = +hfFrac.toFixed(3);
  if (hfFrac > P.flatMaxHfFrac) return fail('flat-bg-textured');

  const comps = connectedComponents8(glyphMask, base, bbox, width, height);
  const accepted = [], rejected = [];
  for (const c of comps) {
    const cw = c.bbox.x1 - c.bbox.x0, chh = c.bbox.y1 - c.bbox.y0;
    const maxDim = Math.max(cw, chh), minDim = Math.max(1, Math.min(cw, chh));
    const fill = c.area / Math.max(1, cw * chh);
    const elong = maxDim / minDim;
    // 环带背景占比（bbox 外扩 3px，ROI 内，排除本连通域）
    let ringN = 0, ringBg = 0;
    const pm = new Set(c.pixels);
    for (let y = Math.max(bbox.y0, c.bbox.y0 - 3); y < Math.min(bbox.y1, c.bbox.y1 + 3); y++) {
      for (let x = Math.max(bbox.x0, c.bbox.x0 - 3); x < Math.min(bbox.x1, c.bbox.x1 + 3); x++) {
        const i = y * width + x; if (!base[i] || pm.has(i)) continue;
        const o = i * 4;
        const md = Math.max(Math.abs(data[o] - bg.r), Math.abs(data[o + 1] - bg.g), Math.abs(data[o + 2] - bg.b));
        ringN++;
        if (md <= P.flatBgTol) ringBg++;
      }
    }
    const ringBgFrac = ringN ? ringBg / ringN : 0;
    let meanLum = 0;
    for (const i of c.pixels) { const o = i * 4; meanLum += lum(data[o], data[o + 1], data[o + 2]); }
    meanLum = c.area ? meanLum / c.area : 0;
    let reason = null;
    if (c.touch) reason = 'touch-roi';
    else if (c.area < P.minGlyphArea) reason = 'too-small';
    else if (c.area > P.maxGlyphArea) reason = 'too-large';
    else if (maxDim > P.maxGlyphDim) reason = 'too-long';
    else if (elong > P.maxElong && maxDim > 70) reason = 'elongated';
    else if (fill < P.minFill && c.area > 80) reason = 'too-sparse';
    else if (fill > 0.95 && c.area > 600) reason = 'solid-blob';
    else if (ringBgFrac < P.flatMinRingBg) reason = 'ring-not-bg';
    if (reason) { rejected.push({ ...c, reason, fill, ringBgFrac, meanLum }); continue; }
    accepted.push({ ...c, fill, ringBgFrac, meanLum });
  }
  // 极性一致性：平涂底上的字形应同向（深底亮字 或 浅底暗字）；混合极性不接
  let brightInk = 0, darkInk = 0;
  for (const c of accepted) {
    if (c.meanLum > lumBg + 20) brightInk += c.area;
    else if (c.meanLum < lumBg - 20) darkInk += c.area;
  }
  const mixedPolarity = !!(brightInk && darkInk && Math.min(brightInk, darkInk) > 0.15 * (brightInk + darkInk));
  const acceptedInk = accepted.reduce((s, c) => s + c.area, 0);
  const totalInk = comps.reduce((s, c) => s + c.area, 0);
  const inkFrac = roiArea ? acceptedInk / roiArea : 0;
  const coverage = totalInk ? +(acceptedInk / totalInk).toFixed(3) : 0;
  const baseStats = {
    ...stats,
    glyphComps: comps.length, acceptedCount: accepted.length, acceptedInk,
    inkFrac: +inkFrac.toFixed(3), coverage, mixedPolarity,
    rejectedCount: rejected.length,
    rejectedTop: rejected.sort((a, b) => b.area - a.area).slice(0, 5).map((c) => ({ area: c.area, reason: c.reason, fill: +c.fill.toFixed(2), ringBgFrac: +c.ringBgFrac.toFixed(2) })),
    thresholds: P,
  };
  const okGate = !mixedPolarity && accepted.length >= P.flatMinCount && acceptedInk >= P.flatMinInkPx
    && inkFrac >= P.flatMinInkFrac && inkFrac <= P.flatMaxInkFrac;
  if (!okGate) {
    return {
      ok: false, reason: mixedPolarity ? 'flat-bg-mixed-polarity' : 'flat-bg-no-glyphs',
      algorithm: 'solid-bg-fill', experiment: 'solid-bg-fill', stats: baseStats,
    };
  }
  // 填充色 = 背景匹配像素的中位色（与真实底色亮度/色相一致）
  const fillRgb = medianRgb(image, bgMask) || bg;
  const textInfo = autoTextColorInfo(fillRgb);
  if (!textInfo || !textInfo.textColor) {
    return { ok: false, reason: 'flat-bg-near-white', algorithm: 'solid-bg-fill', experiment: 'solid-bg-fill', stats: baseStats };
  }
  // mask = 字形 core + 2px AA + 最多 2px 滞后生长（只进近背景/AA 像素；保护被拒结构及其 2px 邻域）
  const coreMask = new Uint8Array(N);
  for (const c of accepted) for (const i of c.pixels) coreMask[i] = 1;
  const rejectedMask = new Uint8Array(N);
  for (const c of rejected) for (const i of c.pixels) rejectedMask[i] = 1;
  const protectedMask = dilateMask8(rejectedMask, width, height, 2, base);
  const limit = new Uint8Array(N);
  for (let i = 0; i < limit.length; i++) if (base[i] && !rejectedMask[i] && !protectedMask[i]) limit[i] = 1;
  let mask = dilateMask8(coreMask, width, height, P.textDilate, limit);
  const mdAt = (i) => {
    const o = i * 4;
    return Math.max(Math.abs(data[o] - bg.r), Math.abs(data[o + 1] - bg.g), Math.abs(data[o + 2] - bg.b));
  };
  for (let s = 0; s < P.flatAaGrowPx; s++) {
    const next = new Uint8Array(mask);
    for (let y = 1; y < height - 1; y++) for (let x = 1; x < width - 1; x++) {
      const i = y * width + x;
      if (mask[i] || !limit[i]) continue;
      if (mdAt(i) > P.flatAaMaxContrast) continue;
      if (mask[i - 1] || mask[i + 1] || mask[i - width] || mask[i + width]
        || mask[i - width - 1] || mask[i - width + 1] || mask[i + width - 1] || mask[i + width + 1]) next[i] = 1;
    }
    mask = next;
  }
  const probe = cloneImage(image);
  let maskPx = 0;
  for (let i = 0; i < mask.length; i++) {
    if (!mask[i]) continue;
    maskPx++;
    const o = i * 4;
    probe.data[o] = fillRgb.r; probe.data[o + 1] = fillRgb.g; probe.data[o + 2] = fillRgb.b; probe.data[o + 3] = 255;
  }
  // 残墨诊断：mask 外仍存在强字形像素（不含被拒结构/受保护邻域）
  let residualStrongPx = 0;
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!base[i] || mask[i] || rejectedMask[i] || protectedMask[i]) continue;
    if (mdAt(i) >= P.flatGlyphContrast) residualStrongPx++;
  }
  const residualFrac = roiArea ? residualStrongPx / roiArea : 0;
  if (residualFrac > P.flatMaxResidualFrac) {
    return {
      ok: false, reason: 'flat-bg-residual', algorithm: 'solid-bg-fill', experiment: 'solid-bg-fill',
      stats: { ...baseStats, residualStrongPx, residualFrac: +residualFrac.toFixed(3) },
    };
  }
  return {
    ok: true, algorithm: 'solid-bg-fill', reason: null,
    experiment: 'solid-bg-fill', experimentalKind: 'flat-bg-auto-text',
    experimentalReason: 'experimental-solid-bg-fill',
    mask, probe, fillRgb, fillHex: hexOf(fillRgb), fillMode: 'solid', texturePreserved: false,
    textColor: textInfo.textColor, inkPx: acceptedInk, coverage, maskPx, residualStrongPx,
    stats: { ...baseStats, residualStrongPx, residualFrac: +residualFrac.toFixed(3), fill: fillRgb, textColor: textInfo },
  };
}

// ---------------------------------------------------------------------------
// S1：只擦字 + 邻域 patch 保底纹（网点/半透明/彩色底）
// ---------------------------------------------------------------------------

/** 入口门槛（不做像素计算）：宽框 + 内容长度 + safe reason/位置。返回 {eligible, reason}。 */
export function s1GateReason(label, sbReason, rois, positionType) {
  const plainLen = Array.from(String(label?.contents ?? '').replace(/\s+/g, '')).length;
  const width = rois.baseBBox.x1 - rois.baseBBox.x0;
  const height = rois.baseBBox.y1 - rois.baseBBox.y0;
  const aspect = width / Math.max(1, height);
  if (plainLen < EXP_DEFAULTS.gateMinPlainLen) return { eligible: false, reason: 'experimental-s1-text-gate' };
  if (plainLen > EXP_DEFAULTS.gateMaxPlainLen) return { eligible: false, reason: 'experimental-s1-text-gate' };
  if (aspect < EXP_DEFAULTS.gateMinAspect) return { eligible: false, reason: 'experimental-s1-not-wide' };
  if (sbReason === 'roi-bg-not-dominant') return { eligible: true, reason: null };
  if (sbReason === 'no-bubble-component' || sbReason === 'colored-bg' || sbReason === 'roi-too-dark') {
    if (Number(positionType) === 1) return { eligible: true, reason: null };
    return { eligible: false, reason: 'experimental-s1-outside' };
  }
  return { eligible: false, reason: 'experimental-s1-reason' };
}

/** 大尺度背景均匀性（max 滤波去字/网点后 24px tile 中位）：平坦/网点 vs 半透明/画面。 */
export function bgLowFreq(image, base, bbox) {
  const { width, data } = image;
  const bw = bbox.x1 - bbox.x0, bh = bbox.y1 - bbox.y0;
  if (bw < 8 || bh < 8) return { lfStd: 0, lfRange: 0, lfChromaMed: 0, lfChromaP90: 0, tiles: 0 };
  const N = bw * bh;
  const ch = [new Float32Array(N), new Float32Array(N), new Float32Array(N)];
  const m = new Uint8Array(N);
  for (let y = 0; y < bh; y++) for (let x = 0; x < bw; x++) {
    const i = (bbox.y0 + y) * width + (bbox.x0 + x);
    const j = y * bw + x;
    if (base[i]) m[j] = 1;
    const o = i * 4;
    ch[0][j] = data[o]; ch[1][j] = data[o + 1]; ch[2][j] = data[o + 2];
  }
  // 可分离 max 滤波（半径 4）：去暗字/网点，估计「亮底」
  const r = 4;
  const maxF = (a0) => {
    let a = a0;
    for (let d = 1; d <= r; d++) {
      const t = new Float32Array(a);
      for (let y = 0; y < bh; y++) for (let x = 0; x < bw; x++) {
        const j = y * bw + x;
        if (x >= d) t[j] = Math.max(t[j], a[j - d]);
        if (x + d < bw) t[j] = Math.max(t[j], a[j + d]);
      }
      a = t;
    }
    for (let d = 1; d <= r; d++) {
      const u = new Float32Array(a);
      for (let y = 0; y < bh; y++) for (let x = 0; x < bw; x++) {
        const j = y * bw + x;
        if (y >= d) u[j] = Math.max(u[j], a[j - d * bw]);
        if (y + d < bh) u[j] = Math.max(u[j], a[j + d * bw]);
      }
      a = u;
    }
    return a;
  };
  const f0 = maxF(ch[0]), f1 = maxF(ch[1]), f2 = maxF(ch[2]);
  const tile = 24;
  const meds = [], chromas = [];
  for (let ty = 0; ty < bh; ty += tile) for (let tx = 0; tx < bw; tx += tile) {
    const y1 = Math.min(ty + tile, bh), x1 = Math.min(tx + tile, bw);
    const lv = [], cv = [];
    for (let y = ty; y < y1; y++) for (let x = tx; x < x1; x++) {
      const j = y * bw + x; if (!m[j]) continue;
      lv.push(lum(f0[j], f1[j], f2[j]));
      cv.push(chromaOf(f0[j], f1[j], f2[j]));
    }
    if (lv.length < 0.35 * tile * tile) continue;
    meds.push(medianOfValues(lv));
    chromas.push(medianOfValues(cv));
  }
  if (!meds.length) return { lfStd: 0, lfRange: 0, lfChromaMed: 0, lfChromaP90: 0, tiles: 0 };
  const mean = meds.reduce((a, b) => a + b, 0) / meds.length;
  const std = Math.sqrt(meds.reduce((s, v) => s + (v - mean) * (v - mean), 0) / meds.length);
  const sorted = [...meds].sort((a, b) => a - b);
  const pct = (p) => sorted[Math.min(sorted.length - 1, Math.floor(p * (sorted.length - 1)))];
  const cSorted = [...chromas].sort((a, b) => a - b);
  const cpct = (p) => cSorted[Math.min(cSorted.length - 1, Math.floor(p * (cSorted.length - 1)))];
  return {
    lfStd: +std.toFixed(1), lfRange: +(pct(0.9) - pct(0.1)).toFixed(1),
    lfChromaMed: +medianOfValues(chromas).toFixed(1), lfChromaP90: +cpct(0.9).toFixed(1), tiles: meds.length,
  };
}

export function inkOnlyPatch(image, rois, options = {}) {
  const P = { ...EXP_DEFAULTS, ...options };
  const { width, height, data } = image;
  const base = rois.base, bbox = rois.baseBBox;
  const roiArea = countMask(base);
  const bgStats = bgLowFreq(image, base, bbox);
  const bgFlat = bgStats.lfStd <= P.lfStdMax && bgStats.lfRange <= P.lfRangeMax
    && bgStats.lfChromaMed <= P.lfChromaMedMax && bgStats.lfChromaP90 <= P.lfChromaP90Max;
  const bgColored = bgStats.lfStd <= P.lfStdMaxColored && bgStats.lfRange <= P.lfRangeMaxColored
    && bgStats.lfChromaMed <= P.lfChromaMedMaxColored && bgStats.lfChromaP90 <= P.lfChromaP90MaxColored;
  const stats = { roiArea, bgStats, bgFlat, bgColored };

  // ROI bbox 内的亮度
  const bw = bbox.x1 - bbox.x0, bh = bbox.y1 - bbox.y0;
  const N = bw * bh;
  const lumArr = new Float32Array(N);
  for (let y = 0; y < bh; y++) for (let x = 0; x < bw; x++) {
    const i = (bbox.y0 + y) * width + (bbox.x0 + x);
    const o = i * 4;
    lumArr[y * bw + x] = lum(data[o], data[o + 1], data[o + 2]);
  }
  // 局部背景亮度：32px tile 的 p88
  const tileBgMap = new Float32Array(N);
  for (let ty = 0; ty < bh; ty += P.tile) for (let tx = 0; tx < bw; tx += P.tile) {
    const y1 = Math.min(ty + P.tile, bh), x1 = Math.min(tx + P.tile, bw);
    const vals = [];
    for (let y = ty; y < y1; y++) for (let x = tx; x < x1; x++) {
      const i = (bbox.y0 + y) * width + (bbox.x0 + x);
      if (base[i]) vals.push(lumArr[y * bw + x]);
    }
    vals.sort((a, b) => a - b);
    const bg = vals.length ? vals[Math.min(vals.length - 1, Math.floor(P.tilePctl * (vals.length - 1)))] : 255;
    for (let y = ty; y < y1; y++) for (let x = tx; x < x1; x++) tileBgMap[y * bw + x] = bg;
  }
  const inkMask = new Uint8Array(width * height);
  const contrastMask = new Uint8Array(width * height);
  for (let y = 0; y < bh; y++) for (let x = 0; x < bw; x++) {
    const i = (bbox.y0 + y) * width + (bbox.x0 + x);
    if (!base[i]) continue;
    const l = lumArr[y * bw + x];
    const c = tileBgMap[y * bw + x] - l;
    if (c >= P.aaContrast) contrastMask[i] = 1;
    if (c >= P.contrast && l < P.inkMaxLum) inkMask[i] = 1;
  }
  const comps = connectedComponents8(inkMask, base, bbox, width, height);
  const accepted = [], rejected = [];
  for (const c of comps) {
    const cw = c.bbox.x1 - c.bbox.x0, chh = c.bbox.y1 - c.bbox.y0;
    const maxDim = Math.max(cw, chh), minDim = Math.max(1, Math.min(cw, chh));
    const fill = c.area / Math.max(1, cw * chh);
    const elong = maxDim / minDim;
    // 3x3 腐蚀：去孤立网点/细点，保留有粗细的笔画
    const pm = new Set(c.pixels);
    let thick = 0;
    for (const i of c.pixels) {
      const px = i % width, py = (i - px) / width;
      let all = true;
      for (let dy = -1; dy <= 1 && all; dy++) for (let dx = -1; dx <= 1; dx++) {
        if (!dx && !dy) continue;
        if (!pm.has((py + dy) * width + px + dx)) { all = false; break; }
      }
      if (all) thick++;
    }
    let reason = null;
    if (c.touch) reason = 'touch-roi';
    else if (c.area < P.minArea) reason = 'too-small';
    else if (c.area > P.maxArea) reason = 'too-large';
    else if (maxDim > P.maxDim) reason = 'too-long';
    else if (elong > P.maxElong && maxDim > 70) reason = 'elongated';
    else if (fill < P.s1MinFill && c.area > 80) reason = 'too-sparse';
    else if (fill > 0.93 && c.area > 600) reason = 'solid-blob';
    else if (c.area >= P.thickMinArea && thick < 1) reason = 'thin-dot';
    if (reason) { rejected.push({ ...c, reason }); continue; }
    accepted.push({ ...c, thick, fill });
  }
  // 小标记（浊点/半浊点等）：面积 10–23、细长、紧邻已接受字形 → 补收（不误收圆网点）
  const smallDotCount = rejected.filter((c) => c.reason === 'too-small').length;
  const flatInkBg = smallDotCount <= 6;
  for (let ri = rejected.length - 1; ri >= 0; ri--) {
    const rc = rejected[ri];
    if (rc.reason !== 'too-small') continue;
    const rw = rc.bbox.x1 - rc.bbox.x0, rh = rc.bbox.y1 - rc.bbox.y0;
    const rMax = Math.max(rw, rh), rMin = Math.max(1, Math.min(rw, rh));
    if (flatInkBg) {
      if (rc.area < 4 || rMax > 10) continue;
    } else if (rc.area < 10 || rMax > 16 || rMax / rMin < 1.35) continue;
    let near = false;
    for (const ac of accepted) {
      const gapX = Math.max(0, Math.max(ac.bbox.x0 - rc.bbox.x1, rc.bbox.x0 - ac.bbox.x1));
      const gapY = Math.max(0, Math.max(ac.bbox.y0 - rc.bbox.y1, rc.bbox.y0 - ac.bbox.y1));
      if (Math.max(gapX, gapY) <= (flatInkBg ? 14 : 16)) { near = true; break; }
    }
    if (near) {
      accepted.push({ ...rc, reason: null, smallMark: true });
      rejected.splice(ri, 1);
    }
  }
  const acceptedInk = accepted.reduce((s, c) => s + c.area, 0);
  const totalInk = comps.reduce((s, c) => s + c.area, 0);
  const inkCoverage = totalInk ? acceptedInk / totalInk : 0;
  const inkFrac = roiArea ? acceptedInk / roiArea : 0;
  const coreMask = new Uint8Array(width * height);
  for (const c of accepted) for (const i of c.pixels) coreMask[i] = 1;
  const rejectedInk = new Uint8Array(width * height);
  for (const c of rejected) for (const i of c.pixels) rejectedInk[i] = 1;

  // 擦除 mask：core + 2px AA（限制在 ROI 内、局部对比 >=12、且不进入被拒墨点/网点）
  const limit = new Uint8Array(width * height);
  for (let i = 0; i < limit.length; i++) if (base[i] && contrastMask[i] && !rejectedInk[i]) limit[i] = 1;
  // Round25：局部对比度驱动的滞后 AA 生长——基础 2px 之后，只把「AA 灰边带」（12≤局部对比<46）
  // 吸进 mask（最多 s1AaGrowPx 步）；强墨/网点（contrast≥46）与被拒墨点/结构及其 1px 邻域受保护。
  // 目的：真实 AA 灰边在 2px 之外时不再残留；网点纹理由 patch 按相位重建，不整体抹掉。
  let aaBand = null, rejectedHalo = null;
  if (P.s1AaGrowPx > 0) {
    aaBand = new Uint8Array(width * height);
    for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
      const i = y * width + x; if (!base[i] || rejectedInk[i]) continue;
      const c = tileBgMap[(y - bbox.y0) * bw + (x - bbox.x0)] - lumArr[(y - bbox.y0) * bw + (x - bbox.x0)];
      if (c >= P.aaContrast && c < P.contrast) aaBand[i] = 1;
    }
    rejectedHalo = dilateMask8(rejectedInk, width, height, 1, base);
  }
  const growEraseMask = (seedMask) => {
    let m = dilateMask8(seedMask, width, height, P.textDilate, limit);
    if (!aaBand) return m;
    for (let s = 0; s < P.s1AaGrowPx; s++) {
      const next = new Uint8Array(m);
      let added = 0;
      for (let y = 1; y < height - 1; y++) for (let x = 1; x < width - 1; x++) {
        const i = y * width + x;
        if (m[i] || !aaBand[i] || rejectedHalo[i]) continue;
        if (m[i - 1] || m[i + 1] || m[i - width] || m[i + width]
          || m[i - width - 1] || m[i - width + 1] || m[i + width - 1] || m[i + width + 1]) {
          next[i] = 1; added++;
        }
      }
      m = next;
      if (!added) break;
    }
    return m;
  };
  let eraseMask = growEraseMask(coreMask);
  const aaGrowPx = countMask(eraseMask) - countMask(dilateMask8(coreMask, width, height, P.textDilate, limit));
  const allAcceptedDilated = dilateMask8(coreMask, width, height, 3, base);

  // patch 填充：对每个接受字形找一个小偏移，使周围 ring 与源区域最相似，然后拷贝纹理
  const out = cloneImage(image);
  const filled = new Uint8Array(width * height);
  let patchComps = 0, flatFallback = 0;
  const patchInfo = [];
  const PATCH_PAD = P.patchPad;
  const searchBox = {
    x0: Math.max(0, bbox.x0 - PATCH_PAD), y0: Math.max(0, bbox.y0 - PATCH_PAD),
    x1: Math.min(width, bbox.x1 + PATCH_PAD), y1: Math.min(height, bbox.y1 + PATCH_PAD),
  };
  const srcMinLum = P.srcMinLum;
  const lumAt = (i) => { const o = i * 4; return lum(data[o], data[o + 1], data[o + 2]); };
  for (const c of accepted) {
    const compMask = new Uint8Array(width * height);
    for (const i of c.pixels) compMask[i] = 1;
    const compErase = growEraseMask(compMask);
    // ring 目标（bbox 外扩 5，ROI 内，非擦除）
    const ex = 5;
    const rx0 = Math.max(bbox.x0, c.bbox.x0 - ex), ry0 = Math.max(bbox.y0, c.bbox.y0 - ex);
    const rx1 = Math.min(bbox.x1, c.bbox.x1 + ex), ry1 = Math.min(bbox.y1, c.bbox.y1 + ex);
    const ring = [];
    for (let y = ry0; y < ry1; y++) for (let x = rx0; x < rx1; x++) {
      const i = y * width + x;
      if (!base[i] || eraseMask[i] || allAcceptedDilated[i]) continue;
      if (x >= c.bbox.x0 && x < c.bbox.x1 && y >= c.bbox.y0 && y < c.bbox.y1) continue;
      ring.push(i);
    }
    // ring 背景中位色（fallback）与 ring 亮度中位
    const ringMask = new Uint8Array(width * height);
    const ringLums = [];
    for (const i of ring) { ringMask[i] = 1; ringLums.push(lumAt(i)); }
    const bgFallback = medianRgb(image, ringMask) || { r: 240, g: 240, b: 240 };
    const ringMedLum = ringLums.length ? medianOfValues(ringLums) : 240;
    // 候选偏移：源 bbox = 字形 bbox + offset（可超出 ROI 至 searchBox），源内不得有 <70 的墨/描边
    const step = P.patchCoarseStep, span = P.patchCoarseSpan;
    const candidates = [];
    const srcOk = (dx, dy) => {
      const sx0 = c.bbox.x0 + dx, sy0 = c.bbox.y0 + dy, sx1 = c.bbox.x1 + dx, sy1 = c.bbox.y1 + dy;
      if (sx0 < searchBox.x0 || sy0 < searchBox.y0 || sx1 > searchBox.x1 || sy1 > searchBox.y1) return false;
      for (let y = sy0; y < sy1; y++) for (let x = sx0; x < sx1; x++) {
        const i = y * width + x;
        if (allAcceptedDilated[i]) return false;
        if (lumAt(i) < srcMinLum) return false;
      }
      return true;
    };
    const evalCandidate = (dx, dy) => {
      if (!srcOk(dx, dy)) return null;
      // 源 bbox 亮度中位 vs ring 中位（防把白纸/别的色调复制进来）
      const sl = [];
      for (let y = c.bbox.y0 + dy; y < c.bbox.y1 + dy; y += 2) for (let x = c.bbox.x0 + dx; x < c.bbox.x1 + dx; x += 2) sl.push(lumAt(y * width + x));
      const srcMedLum = sl.length ? medianOfValues(sl) : 0;
      if (Math.abs(srcMedLum - ringMedLum) > 30) return null;
      // ring MAD（逐通道）
      let sum = 0, n = 0;
      for (const i of ring) {
        const x = i % width, y = (i - x) / width;
        const sx = x + dx, sy = y + dy;
        if (sx < searchBox.x0 || sy < searchBox.y0 || sx >= searchBox.x1 || sy >= searchBox.y1) continue;
        const si = sy * width + sx;
        if (allAcceptedDilated[si] || lumAt(si) < srcMinLum) continue;
        const o = i * 4, so = si * 4;
        sum += Math.abs(data[o] - data[so]) + Math.abs(data[o + 1] - data[so + 1]) + Math.abs(data[o + 2] - data[so + 2]);
        n++;
      }
      if (!n) return null;
      const score = sum / n;
      return { dx, dy, score, srcMedLum: +srcMedLum.toFixed(1) };
    };
    for (let dy = -span; dy <= span; dy += step) for (let dx = -span; dx <= span; dx += step) {
      if (Math.abs(dx) < 12 && Math.abs(dy) < 12) continue;
      const cand = evalCandidate(dx, dy);
      if (!cand) continue;
      candidates.push(cand);
      const score = cand.score;
      if (score <= 4) break; // 平坦白底：首个零误差即可
    }
    candidates.sort((a, b) => a.score - b.score);
    // Round25：粗步长（5px）易与网点相位（pitch 5.5 等）错位 → 对粗搜索 top 种子做 1px 局部细搜索，
    // 降低 patch ghost / 外圈残留（仅当粗搜索未达近零误差时；平坦白底不增加耗时）。
    if (P.patchFineRadius > 0 && candidates.length && candidates[0].score > 4) {
      const seen = new Set(candidates.map((x) => `${x.dx},${x.dy}`));
      const seeds = candidates.slice(0, P.patchFineSeeds);
      for (const seed of seeds) {
        for (let dy = seed.dy - P.patchFineRadius; dy <= seed.dy + P.patchFineRadius; dy++) {
          for (let dx = seed.dx - P.patchFineRadius; dx <= seed.dx + P.patchFineRadius; dx++) {
            if (Math.abs(dx) < 12 && Math.abs(dy) < 12) continue;
            const key = `${dx},${dy}`;
            if (seen.has(key)) continue;
            seen.add(key);
            const cand = evalCandidate(dx, dy);
            if (cand) candidates.push(cand);
          }
        }
      }
      candidates.sort((a, b) => a.score - b.score);
    }
    const top = candidates.slice(0, 4);
    let okPixels = 0, total = 0;
    for (let i = 0; i < compErase.length; i++) {
      if (!compErase[i] || filled[i]) continue;
      total++;
      const x = i % width, y = (i - x) / width;
      for (const cand of top) {
        const sx = x + cand.dx, sy = y + cand.dy;
        if (sx < searchBox.x0 || sy < searchBox.y0 || sx >= searchBox.x1 || sy >= searchBox.y1) continue;
        const si = sy * width + sx;
        if (allAcceptedDilated[si] || lumAt(si) < srcMinLum) continue;
        const o = i * 4, so = si * 4;
        out.data[o] = data[so]; out.data[o + 1] = data[so + 1]; out.data[o + 2] = data[so + 2]; out.data[o + 3] = 255;
        filled[i] = 1; okPixels++;
        break;
      }
    }
    if (okPixels > 0) {
      patchComps++;
      patchInfo.push({ area: c.area, dx: top[0].dx, dy: top[0].dy, score: +top[0].score.toFixed(1), okPixels, total, candidates: top.length });
    }
    // 剩余未覆盖（源不足）→ ring 中位色兜底
    let rest = 0;
    for (let i = 0; i < compErase.length; i++) {
      if (!compErase[i] || filled[i]) continue;
      const o = i * 4;
      out.data[o] = bgFallback.r; out.data[o + 1] = bgFallback.g; out.data[o + 2] = bgFallback.b; out.data[o + 3] = 255;
      filled[i] = 1; rest++;
    }
    if (okPixels === 0 || rest > 0) {
      flatFallback += rest;
      patchInfo.push({ area: c.area, dx: null, dy: null, fallback: true, restPixels: rest });
    }
  }
  // 未被覆盖的 eraseMask 像素（保护：ring/全局中位色兜底）
  let maskPx = 0, uncovered = 0;
  const fallbackColor = medianRgb(image, base) || { r: 240, g: 240, b: 240 };
  for (let i = 0; i < eraseMask.length; i++) {
    if (!eraseMask[i]) continue;
    maskPx++;
    if (!filled[i]) {
      uncovered++;
      const o = i * 4;
      out.data[o] = fallbackColor.r; out.data[o + 1] = fallbackColor.g; out.data[o + 2] = fallbackColor.b; out.data[o + 3] = 255;
    }
  }
  // 残墨（诊断）
  let residualPx = 0;
  for (let i = 0; i < coreMask.length; i++) {
    if (!coreMask[i]) continue;
    const o = i * 4;
    const x = i % width, y = (i - x) / width;
    const l = lum(out.data[o], out.data[o + 1], out.data[o + 2]);
    const bgV = tileBgMap[(y - bbox.y0) * bw + (x - bbox.x0)];
    if (bgV - l >= P.contrast && l < P.inkMaxLum) residualPx++;
  }

  // 生产加严门槛（默认实验模式显式开启时才走到这里）
  let reason = null;
  const kind = bgFlat ? 'screentone' : (bgColored ? 'translucent' : null);
  if (!kind) reason = 'experimental-bg-unsafe';
  else if (!accepted.length || acceptedInk < P.expMinInkFlat) reason = 'experimental-s1-weak';
  else if (bgFlat) {
    if (accepted.length < P.expMinCountFlat || acceptedInk < P.expMinInkFlat
      || inkFrac < P.expMinInkFracFlat || inkFrac > P.expMaxInkFrac || inkCoverage < P.expMinCoverageFlat) reason = 'experimental-s1-weak';
  } else {
    if (accepted.length < P.expMinCountColored || acceptedInk < P.expMinInkColored
      || inkFrac < P.expMinInkFracColored || inkFrac > P.expMaxInkFrac || inkCoverage < P.expMinCoverageColored) reason = 'experimental-s1-weak';
  }
  const ok = !reason;
  let fillRgb = { r: 240, g: 240, b: 240 };
  if (ok) {
    // 代表色（manifest fill 用；实际层像素来自 patch 纹理）
    const outMask = new Uint8Array(width * height);
    for (let i = 0; i < eraseMask.length; i++) if (eraseMask[i]) outMask[i] = 1;
    fillRgb = medianRgb(out, outMask) || fallbackColor;
  }
  // Round25：S1 逐框文字色——按 patch 实际背景代表色（fillRgb）的 WCAG 对比度自动选黑/白；
  // 近白底（#eaeaea/#eeeeee 等网点底）返回 null → 不写 textColor，沿用全局默认。
  const textInfo = autoTextColorInfo(fillRgb);
  const textColor = textInfo ? textInfo.textColor : null;
  const statsOut = {
    ...stats,
    inkComps: comps.length, acceptedCount: accepted.length, rejectedCount: rejected.length,
    acceptedInk, acceptedInkFrac: +inkFrac.toFixed(3), inkCoverage: +inkCoverage.toFixed(3),
    patchComps, flatFallback, uncovered, residualPx, aaGrowPx, textColor: textInfo,
    rejectedTop: rejected.sort((a, b) => b.area - a.area).slice(0, 5).map((c) => ({ area: c.area, reason: c.reason })),
    thresholds: P,
  };
  return {
    ok, algorithm: 'ink-only-patch',
    experiment: 'ink-only-patch',
    experimentalKind: kind === 'screentone' ? 'screentone' : (kind === 'translucent' ? 'translucent' : null),
    experimentalReason: ok ? (kind === 'screentone' ? 'experimental-screentone' : 'experimental-translucent') : null,
    reason: reason || null,
    mask: eraseMask, probe: out, fillRgb, fillHex: hexOf(fillRgb), fillMode: 'patch', texturePreserved: true,
    ...(textColor ? { textColor } : {}),
    inkPx: acceptedInk, coverage: +inkCoverage.toFixed(3), maskPx, stats: statsOut,
  };
}

// ---------------------------------------------------------------------------
// Round19：「网点、透明气泡涂白（实验性）」——闭合网点/透明气泡整泡净色填充 + 线稿保护
// 复用 hybrid B+ 的闭合域（ContourDomain）纯函数：S→F→mask=erode(F,2)；只接受闭合域（不走 edge），
// 并要求：灰度页（整页 chroma≤0.08；彩色/透明彩色页阶段 2 跳过）、框内（type=1）、
// ROI 暗墨覆盖率达标、结构性暗像素（描边/画面长线）被 mask 覆盖 ≤ 阈值；字形洞仅限 ROI+pad（框线/装饰保护）。
// 失败返回 {ok:false, reason}，上层按 S1/旧安全回退处理（不静默假成功）。
// ---------------------------------------------------------------------------

/** 整页彩色像素占比（chroma = max-min > 40）；与 hybrid pageChromaFrac 同口径。 */
export function pageChromaFrac(image) {
  const d = image.data, N = image.width * image.height; let c = 0;
  for (let i = 0; i < N; i++) {
    const o = i * 4; const mx = Math.max(d[o], d[o + 1], d[o + 2]), mn = Math.min(d[o], d[o + 1], d[o + 2]);
    if (mx - mn > 40) c++;
  }
  return c / Math.max(1, N);
}

export function patternBubbleWhiten(image, vertices, options = {}) {
  const P = { ...EXP_DEFAULTS, ...options };
  const { width: W, height: H } = image;
  const fail = (reason, extra = {}) => ({ ok: false, algorithm: 'pattern-bubble-fill', experiment: 'pattern-bubble-fill', reason, ...extra });
  if (!Array.isArray(vertices) || vertices.length < 8) return fail('pattern-no-geometry');
  if (Number(options.positionType ?? 1) !== 1) return fail('pattern-outside-roi');
  const pageChroma = options.pageChroma !== undefined && options.pageChroma !== null ? Number(options.pageChroma) : pageChromaFrac(image);
  if (pageChroma > P.patternPageColorMax) return fail(`pattern-bubble-colored-page-stage2 (chroma ${pageChroma.toFixed(2)} > ${P.patternPageColorMax})`, { pageChroma: +pageChroma.toFixed(3) });
  const baseRoi = buildRoi(W, H, vertices, 0);
  if (!baseRoi) return fail('pattern-invalid-roi');
  // 两次尝试：
  //  1) frame-barrier（首选）：把 barrier 收紧到深黑线稿（cut 48–62、gapClose=0）——网点点（灰 70–170）不再成为 barrier，
  //     所以 S=泡内全部（含网点/透明底），F=S∪文字洞，整泡填白但框线/文字线稿仍为 barrier/结构洞（+ROI+pad 保护）。
  //     这是「网点/透明气泡涂白」在密网点泡上能稳定成立的关键；仍只用于灰度页+框内+闭合域。
  //  2) standard：B+ 默认 barrier（cut≈bgLum-85，最低 55）。适合浅色/灰色框线（cut 55 抓不到的框）的闭合泡。
  const attempts = [
    {
      name: 'frame-barrier',
      params: {
        strokeRescue: 1, edgeEnabled: 1, darkDelta: 200, cutMin: 48, cutMax: 62, gapClose: 0, bgLikeLumDelta: 60,
        // 网点/透明底本身不是 bg-like（灰点/半透明），放宽 S 的 bgLike 下限；ring/overlap/ROI 守卫仍严格
        minBgLikeFrac: 0.45,
        ...(options.contour || {}),
      },
    },
    { name: 'standard', params: { strokeRescue: 1, edgeEnabled: 1, ...(options.contour || {}) } },
  ];
  const failures = [];
  for (const attempt of attempts) {
    setContourParams(attempt.params);
    const page = makePageFromImage(image, {});
    const roi = buildRoi(W, H, vertices, 0);
    if (!roi) { failures.push('pattern-invalid-roi'); continue; }
    const ch = chooseDomain(page, roi, '');
    if (!ch.ok) { failures.push(`pattern-no-closed-domain[${attempt.name}] (${String(ch.reason || '').slice(0, 100)})`); continue; }
    if (!page.cache.bgByBarrier.has(ch.barrierKey)) page.cache.bgByBarrier.set(ch.barrierKey, { bg: ch.bg, bgLum: ch.bgLum });
    // 字形洞仅限当前 ROI+pad；框线/装饰/断口碎片在 ROI 外 → 保护
    const g = buildGroup(page, ch.barrierKey, ch.compId, {
      roiBoxes: [roi.bbox], roiPad: P.patternRoiPad, roiGlyphOverride: true,
    });
    const painted = g.stats.paintedStructuralDark || 0;
    if (painted > P.patternMaxPaintedStructuralDark) { failures.push(`pattern-structural-dark-painted[${attempt.name}] ${painted}>${P.patternMaxPaintedStructuralDark}`); continue; }
    const maskPx = countMask(g.mask);
    if (maskPx < P.patternMinMaskPx) { failures.push(`pattern-mask-too-small[${attempt.name}] ${maskPx}`); continue; }
    let inkBefore = 0, inkRemoved = 0;
    for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
      const i = y * W + x; if (!roi.mask[i]) continue;
      const o = i * 4;
      if (lum(image.data[o], image.data[o + 1], image.data[o + 2]) < 110) { inkBefore++; if (g.mask[i]) inkRemoved++; }
    }
    const coverage = inkBefore ? inkRemoved / inkBefore : 0;
    if (!inkBefore || coverage < P.patternMinCoverage) { failures.push(`pattern-low-coverage[${attempt.name}] ${coverage.toFixed(2)} (ink ${inkBefore}, mask ${maskPx})`); continue; }
    if (coverage < P.patternMinCoverageLoose && maskPx > P.patternMaxMaskPerRoi * roi.area) { failures.push(`pattern-roi-ratio[${attempt.name}] mask/roi ${(maskPx / Math.max(1, roi.area)).toFixed(1)}`); continue; }
    // 整泡白填：固定纯白（网点/透明泡涂白目标）；用户 fill=white 时亦一致
    const fillRgb = { r: 255, g: 255, b: 255 };
    const probe = cloneImage(image);
    for (let i = 0; i < g.mask.length; i++) {
      if (!g.mask[i]) continue;
      const o = i * 4;
      probe.data[o] = fillRgb.r; probe.data[o + 1] = fillRgb.g; probe.data[o + 2] = fillRgb.b; probe.data[o + 3] = 255;
    }
    // 网点泡判别：ROI 中间调像素占比（网点点/透明底）；用于 manifest/UI 提示
    let midPx = 0, roiN = 0;
    for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
      const i = y * W + x; if (!roi.mask[i]) continue; roiN++;
      const o = i * 4; const l = lum(image.data[o], image.data[o + 1], image.data[o + 2]);
      if (l >= 60 && l <= 215) midPx++;
    }
    const midFrac = roiN ? midPx / roiN : 0;
    const kind = midFrac >= 0.12 ? 'halftone-bubble' : 'pattern-bubble';
    const smallDots = (g.stats.holes || []).filter((h) => h.area <= 30 && h.darkFrac >= 0.5).length;
    return {
      ok: true, algorithm: 'pattern-bubble-fill', experiment: 'pattern-bubble-fill', experimentalKind: kind,
      experimentalReason: kind === 'halftone-bubble' ? 'experimental-halftone-bubble' : 'experimental-pattern-bubble',
      reason: null,
      mask: g.mask, probe, fillRgb, fillHex: hexOf(fillRgb), fillMode: 'solid', texturePreserved: false,
      inkPx: inkBefore, coverage: +coverage.toFixed(3), maskPx,
      stats: {
        domainArea: g.stats.domainArea, maskPx, inkBefore, inkRemoved, coverage: +coverage.toFixed(3),
        holes: (g.stats.holes || []).length, smallDots, midFrac: +midFrac.toFixed(3), paintedStructuralDark: painted,
        outsideGlyphs: g.stats.outsideGlyphs || 0, outsideGlyphArea: g.stats.outsideGlyphArea || 0,
        pageChroma: +pageChroma.toFixed(3), fill: fillRgb, attempt: attempt.name,
      },
    };
  }
  return fail(failures.join(' | ') || 'pattern-skip', { pageChroma: +pageChroma.toFixed(3) });
}

const _internal = { bgLowFreq, connectedComponents8, dilateMask8, medianRgb, dominantColor, patternBubbleWhiten };
export { EXP_DEFAULTS, _internal };
