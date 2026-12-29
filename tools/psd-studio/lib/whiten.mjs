/**
 * 安全涂白（SafeBubble / SafeText）—— PSD 每框独立涂白层。
 *
 * 约束：
 *  - ROI 只做「种子定位」，绝不直接填充；永不整框填白。
 *  - SafeBubble：取 ROI（外扩 seedPad）内背景色像素为种子，在全图背景连通域中选
 *    「不触图像边界、与 ROI 背景重叠≥50%、ROI 内确有暗墨、面积≤15%页面且≤20×ROI、
 *    环带暗度足够、与 ROI 重叠最大」的气泡内部背景连通域 S；
 *    F = 全图 −（与图像边界连通的非 S 区域）= S ∪ 被 S 围住的洞（旧文字墨迹）；
 *    F 内缩 contractPx（默认 2pt 按 effPpi 换算）→ mask；填气泡底色（或纯白）。
 *    描边/气泡外不在 F 内；ROI 压边/越界不影响 mask。
 *  - SafeBubble 失败（无闭合内部/暗墨不足等）→ SafeText（只擦文字）；
 *    有 F 时仅在 F 内擦墨迹连通域并过滤大块/长线/装饰；无 F 时仅在 ROI 内做
 *    「背景占比≥0.55 + 不触 ROI 边界 + 字形尺寸」的保守文字擦除；再失败 → skip。
 *  - 无有效框几何 → skip（不回退旧锚点/整框）。
 *
 * 本模块纯 Node/typed array，无外部依赖（输入 image 为 RGBA {width,height,data}）。
 *
 * task-51：新增**实验性模式**（`options.experimental=true`；生产默认 false）。
 *  - 仅当安全路径 SafeBubble/SafeText 失败时，才会尝试 `whiten-experimental.mjs`：
 *    D1 暗底亮字擦除（黑底白字；每框 textColor=#FFFFFF）与 S1 网点/半透明只擦字保底纹。
 *  - 实验路径仍每框独立层、绝不整框/覆盖原图；默认关闭时行为与 whiten-v2-safe.2 完全一致。
 *  - 版本进缓存 key（whiten-v2-safe.3），旧预计算自动失效。
 *
 * Round25（whiten-v2-safe.5）：
 *  - `options.textureAuto`（引擎默认 false；调用方默认 true）：网点/半透明自动修复——D1 失败后、
 *    SafeText 回退前尝试 S1 `ink-only-patch`（不依赖 experimental）；`experimental` 仍控制
 *    pattern-bubble（闭合网点/透明气泡整泡白填）。S1 只擦字形并按相位 patch 重建底纹。
 *  - `options.solidBg` 扩展：D1（暗底亮字）之后新增 `solidFlatErase` 平涂灰/暗/低彩度纯色自动填充
 *    （背景中位色回填 + 自动黑/白文字色；暗纹理/暗彩色纹理/网点/半透明/P8 仍拒绝）。
 *  - 自动逐框文字色：SafeBubble/SafeText/S1/solidFlat/pattern 接受层按填充实际颜色（WCAG 相对亮度）
 *    决定 `textColor`：#FFFFFF 或 #000000；近白底（相对亮度≥0.75）不写，沿用全局默认。
 *  - 框外自动注记（`options.autoOutside`，默认 null=auto → `solidBg||textureAuto`）：默认 range=['框内']
 *    时，额外对框外（position_type=2/group=框外）label 只尝试 D1/平涂/S1（绝不 SafeBubble/SafeText/pattern），
 *    命中才接受（如 0008#7 D1、0014#3 S1），未命中 skip；框内目标与旧 range 语义不变。
 *    显式 `autoOutside=false` 或 solidBg/textureAuto 全关时完全复旧。
 *  - 输出字段沿用：layer.textColor / fillHex / fillMode（solid|patch）/ experiment / experimentalKind；
 *    info 新增 textureAuto / autoOutside / autoOutsideMode。WHITEN_VERSION 进缓存 key，旧缓存自动失效。
 */
import {
  darkBrightErase,
  inkOnlyPatch,
  s1GateReason,
  cropLayerFromProbe,
  patternBubbleWhiten,
  pageChromaFrac,
  solidFlatErase,
  autoTextColorForFill,
} from './whiten-experimental.mjs';

export const WHITEN_VERSION = 'whiten-v2-safe.7';

const DEFAULTS = Object.freeze({
  algorithm: 'bubble', // bubble | text
  fill: 'bubble', // bubble | white
  // Round19：solidBg=true 时 Safe 失败框按 D1（暗/纯色底亮字）处理，不依赖 experimental；
  // 引擎默认 false 保持旧行为，调用方（normalize/cache/CLI）默认传 true。
  solidBg: false,
  // experimental=true 控制 S1（非气泡网点/半透明只擦字保底纹）与闭合网点/透明气泡整泡净色填充（实验）；默认关
  experimental: false,
  // Round25：textureAuto=true 时 S1（网点/半透明只擦字保底纹）自动执行，不依赖 experimental；
  // experimental 仅保留给 pattern-bubble。引擎默认 false 保持底层安全旧行为，调用方默认 true。
  textureAuto: false,
  // Round25：框外自动注记。null=自动（solidBg||textureAuto 开启时生效）；true/false 显式开关。
  // 仅对不在 range 的 position_type=2/框外 label 尝试 D1/平涂/S1（绝不 SafeBubble/SafeText/pattern），
  // 命中才接受、未命中 skip；框内目标与旧 range 语义不变。调用方默认（solidBg/textureAuto=true）即开启。
  autoOutside: null,
  tolerance: 16,
  contractPx: 2,
  seedPadPx: 4,
  rangeGroups: ['框内'],
  // 安全守卫（与 POC 一致）
  inkThreshold: 55,
  darkLum: 110,
  // R28：SafeText 字形判别阈值（默认 170；比 safeBubble 的 darkLum 更宽，以覆盖浅灰抗锯齿/小假名注音）。
  // 仅安全回退路径（SafeText）使用；不改变 SafeBubble / 框外自动注记的 darkLum 守卫。
  textDarkLum: 170,
  // R28：SafeText 光晕清理——在文字框内沿“非背景”像素受限生长，吸收字形外沿的 JPEG/抗锯齿浅灰边；
  // 只吃与已擦字形连通且颜色偏离背景 > textHaloDiff 的像素，最多 textHaloGrow 步（不会整框填白/吃远处线稿）。
  textHaloGrow: 8,
  textHaloDiff: 10,
  ringDarkCut: 170,
  minRingDark: 0.15,
  minOverlapBgFrac: 0.5,
  minOverlapRoiFrac: 0.2,
  maxSAreaRatio: 0.15,
  // 气泡候选 S 相对 ROI 的面积上限（旧 20 会接受「小框压在大片画面白底/网点区」→ 整片填白）
  maxSAreaPerRoi: 6,
  minSArea: 64,
  minRoiDarkPx: 20,
  // 背景/ROI 安全守卫（宁可 skip，不伤漫画画面/黑块/彩框/错位框）
  bgMinLum: 140, // 气泡底色必须偏亮（拒黑底白字/黑弧/角色名）
  bgMaxChroma: 56, // 气泡底色必须接近中性（拒黄色说明框/蓝天等彩色背景）
  minRoiBgFrac: 0.55, // ROI 内背景像素占比下限（框落在画面上/错位框 → 低）
  maxRoiDarkFrac: 0.32, // ROI 内暗墨占比上限（黑块/结构暗/角色名 → 高）
  maxFDarkFrac: 0.16, // 气泡内部 F 的结构性暗像素占比上限
  maxFDarkComp: 1200, // F 内单个暗连通域面积上限（黑弧/装饰/大黑块）
  textDilate: 2,
  // R28：SafeText 无气泡回退（narration/仅文字）时的外扩；旧值 2px 会留下整圈浅灰字形鬼影。
  // 仅 !allowedMask（无可靠气泡内部）生效；气泡内 SafeText 仍用保守的 textDilate=2。
  textFallbackDilate: 8,
  textMinArea: 4,
  textMaxDim: 96,
  textMaxAreaFrac: 0.03,
  textMaxAreaFloor: 600,
  // 单个字形连通域面积上限：黑弧/装饰/大黑块即使落在 ROI/F 内也不能被当字擦掉
  // （真实样本字形连通域 max 600；contour 的 structuralMinArea=1400）
  textMaxCompArea: 1400,
  textBgFracMin: 0.55,
  // SafeText 输出量守卫（拒绝 p03/p04/p06 这类 80–400px 的纹理/线条误擦）
  textFallbackMinMask: 600, // 无气泡 F 时的保守回退：最小 mask 像素
  textFallbackMinInk: 250, // 无气泡 F 时的保守回退：最小被接受字形墨量
  // 被接受墨量 / ROI 暗墨总量（拒绝把线稿/结构当字擦）。真实裁切气泡实测 0.865–0.999，
  // 0010 #01 .675 / p02 .656；ROI 压到气泡描边的合成断口样本 .367；错位框压画面 p05 #06 仅 .121。
  textFallbackMinCoverage: 0.3,
  textAllowedMinMask: 80, // 有气泡 F 内：最小 mask 像素
  textAllowedMinInk: 40, // 有气泡 F 内：最小墨量
});

const lum = (r, g, b) => 0.299 * r + 0.587 * g + 0.114 * b;
const clampInt = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);
const countMask = (mask) => {
  let n = 0;
  for (let i = 0; i < mask.length; i++) if (mask[i]) n++;
  return n;
};

function innerGroup(label) {
  const g = label && label.group !== undefined && label.group !== null ? String(label.group) : '';
  const idx = g.lastIndexOf('\u0000');
  return idx >= 0 ? g.slice(idx + 1) : g;
}

export function whitenLabelIndex(label, seq = 0) {
  const raw = label && typeof label === 'object'
    ? (Number.isFinite(label.pos) ? label.pos : Number.isFinite(label.i) ? label.i : label.index)
    : undefined;
  return Number.isFinite(raw) ? raw : seq + 1;
}

/** perBox 匹配键：i/pos + 分组（inner）+ 锚点（x/y 四舍五入到 1e-4） */
export function whitenLabelKey(label) {
  if (!label || typeof label !== 'object') return '';
  const i = Number.isFinite(label.i) ? label.i : Number.isFinite(label.pos) ? label.pos : '';
  return `${i}|${innerGroup(label)}`;
}

function normalizePairList(raw) {
  if (!Array.isArray(raw) || raw.length === 0) return null;
  if (raw.every((p) => Array.isArray(p) && p.length >= 2 && Number.isFinite(Number(p[0])) && Number.isFinite(Number(p[1])))) {
    const flat = [];
    for (const p of raw) flat.push(Number(p[0]), Number(p[1]));
    return flat;
  }
  return null;
}

/**
 * 从 label（font.poly / poly / vertices / font.box / box / bbox）取归一化多边形
 * → { points: [[x,y]...] (归一化), bbox: {x0,y0,x1,y1} } | null。
 * 支持：8 标量、4 二元组、4 标量 bbox、{left,top,right,bottom}；旧像素单位（>1.5）按页面尺寸换算。
 */
export function normalizeLabelPolygon(raw, width, height) {
  if (raw === undefined || raw === null) return null;
  let flat = null;
  if (Array.isArray(raw)) {
    if (raw.length === 8 && raw.every((n) => Number.isFinite(Number(n)))) {
      flat = raw.map(Number);
    } else if (raw.length === 4 && raw.every((n) => Number.isFinite(Number(n)))) {
      const [l, t, r, b] = raw.map(Number);
      flat = [l, t, r, t, r, b, l, b];
    } else {
      flat = normalizePairList(raw);
    }
  } else if (typeof raw === 'object') {
    const nums = [raw.left ?? raw.l ?? raw.x0, raw.top ?? raw.t ?? raw.y0, raw.right ?? raw.r ?? raw.x1, raw.bottom ?? raw.b ?? raw.y1];
    if (nums.every((n) => n !== undefined && n !== null && Number.isFinite(Number(n)))) {
      const [l, t, r, b] = nums.map(Number);
      flat = [l, t, r, t, r, b, l, b];
    }
  }
  if (!flat || flat.length < 8 || flat.length % 2 !== 0) return null;
  // 像素单位（旧）：任一坐标明显 >1.5 → 需要页面尺寸换算
  const nums = flat.map(Number);
  const maxAbs = Math.max(...nums.map((n) => Math.abs(n)));
  if (maxAbs > 1.5) {
    const w = Number(width) || 0;
    const h = Number(height) || 0;
    if (!(w > 0) || !(h > 0)) return null;
    for (let i = 0; i < nums.length; i += 2) {
      nums[i] = nums[i] / w;
      nums[i + 1] = nums[i + 1] / h;
    }
  }
  if (nums.some((n) => !Number.isFinite(n))) return null;
  const points = [];
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (let i = 0; i + 1 < nums.length; i += 2) {
    const x = Math.min(1, Math.max(0, nums[i]));
    const y = Math.min(1, Math.max(0, nums[i + 1]));
    points.push([x, y]);
    x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y);
  }
  if (!(x1 > x0) || !(y1 > y0)) return null;
  return { points, bbox: { x0, y0, x1, y1 } };
}

export function polygonOfLabel(label, width, height) {
  if (!label || typeof label !== 'object') return null;
  const f = label.font && typeof label.font === 'object' ? label.font : {};
  const candidates = [f.poly, label.poly, f.vertices, label.vertices, f.polygon, f.box, f.bbox, label.box, label.bbox];
  for (const raw of candidates) {
    const g = normalizeLabelPolygon(raw, width, height);
    if (g) return g;
  }
  return null;
}

function pointInPoly(px, py, pts) {
  let inside = false;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const xi = pts[i][0], yi = pts[i][1], xj = pts[j][0], yj = pts[j][1];
    if ((yi > py) !== (yj > py) && px < ((xj - xi) * (py - yi)) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}

function axisRectOf(points) {
  if (points.length !== 4) return null;
  const xs = [...new Set(points.map((p) => Math.round(p[0] * 1e6)))];
  const ys = [...new Set(points.map((p) => Math.round(p[1] * 1e6)))];
  if (xs.length !== 2 || ys.length !== 2) return null;
  const x0 = Math.min(...points.map((p) => p[0])), x1 = Math.max(...points.map((p) => p[0]));
  const y0 = Math.min(...points.map((p) => p[1])), y1 = Math.max(...points.map((p) => p[1]));
  return { x0, y0, x1, y1 };
}

/** 由归一化多边形构建 base ROI（真实多边形）与 seed ROI（bbox 外扩 seedPadPx 的矩形） */
export function buildRois(poly, width, height, seedPadPx = 0) {
  const ptsPx = poly.points.map(([x, y]) => [x * width, y * height]);
  const xs = ptsPx.map((p) => p[0]);
  const ys = ptsPx.map((p) => p[1]);
  const bx0 = clampInt(Math.floor(Math.min(...xs)), 0, width);
  const by0 = clampInt(Math.floor(Math.min(...ys)), 0, height);
  const bx1 = clampInt(Math.ceil(Math.max(...xs)), 0, width);
  const by1 = clampInt(Math.ceil(Math.max(...ys)), 0, height);
  const rect = axisRectOf(poly.points);
  const base = new Uint8Array(width * height);
  if (rect) {
    const x0 = clampInt(Math.floor(rect.x0 * width), 0, width);
    const y0 = clampInt(Math.floor(rect.y0 * height), 0, height);
    const x1 = clampInt(Math.ceil(rect.x1 * width), 0, width);
    const y1 = clampInt(Math.ceil(rect.y1 * height), 0, height);
    for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) base[y * width + x] = 1;
  } else {
    for (let y = by0; y < by1; y++) for (let x = bx0; x < bx1; x++) {
      if (pointInPoly(x + 0.5, y + 0.5, ptsPx)) base[y * width + x] = 1;
    }
  }
  const pad = Math.max(0, Math.round(Number(seedPadPx) || 0));
  const sx0 = clampInt(bx0 - pad, 0, width), sy0 = clampInt(by0 - pad, 0, height);
  const sx1 = clampInt(bx1 + pad, 0, width), sy1 = clampInt(by1 + pad, 0, height);
  const seed = new Uint8Array(width * height);
  for (let y = sy0; y < sy1; y++) for (let x = sx0; x < sx1; x++) seed[y * width + x] = 1;
  return { base, seed, baseBBox: { x0: bx0, y0: by0, x1: bx1, y1: by1 }, seedBBox: { x0: sx0, y0: sy0, x1: sx1, y1: sy1 } };
}

function matchBg(data, o, bg, tol) {
  return Math.abs(data[o] - bg.r) <= tol && Math.abs(data[o + 1] - bg.g) <= tol && Math.abs(data[o + 2] - bg.b) <= tol;
}

/** 背景风险守卫：彩色底（说明框/天空）或暗底（黑弧白字/黑块）→ 不涂白。 */
function riskBgReason(bg, p) {
  if (!bg) return 'no-bg';
  const chroma = Math.max(bg.r, bg.g, bg.b) - Math.min(bg.r, bg.g, bg.b);
  if (chroma > p.bgMaxChroma) return 'colored-bg';
  if (lum(bg.r, bg.g, bg.b) < p.bgMinLum) return 'dark-bg';
  return null;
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
  let r = 0, g = 0, b = 0, n = 0;
  const br = (best >> 8) << 4, bgc = ((best >> 4) & 15) << 4, bb = (best & 15) << 4;
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!mask[i]) continue;
    const o = i * 4;
    if ((data[o] >> 4) * 16 === br && (data[o + 1] >> 4) * 16 === bgc && (data[o + 2] >> 4) * 16 === bb) { r += data[o]; g += data[o + 1]; b += data[o + 2]; n++; }
  }
  if (!n) return null;
  return { r: Math.round(r / n), g: Math.round(g / n), b: Math.round(b / n) };
}

function erode(mask, width, height, steps) {
  let cur = mask;
  for (let s = 0; s < steps; s++) {
    const next = new Uint8Array(width * height);
    for (let y = 1; y < height - 1; y++) for (let x = 1; x < width - 1; x++) {
      const i = y * width + x;
      if (cur[i] && cur[i - 1] && cur[i + 1] && cur[i - width] && cur[i + width]) next[i] = 1;
    }
    cur = next;
  }
  return cur;
}

function dilate(mask, width, height, steps, limitMask) {
  let cur = mask;
  for (let s = 0; s < steps; s++) {
    const next = new Uint8Array(cur);
    for (let y = 1; y < height - 1; y++) for (let x = 1; x < width - 1; x++) {
      const i = y * width + x; if (!cur[i]) continue;
      for (const n of [i - 1, i + 1, i - width, i + width]) if ((!limitMask || limitMask[n]) && !next[n]) next[n] = 1;
    }
    if (limitMask) for (let i = 0; i < cur.length; i++) if (!limitMask[i]) next[i] = 0;
    cur = next;
  }
  return cur;
}

function inkComponents(image, mask, width, height, darkLum) {
  // mask 内暗像素的 8 连通域（mask 可以是 ROI 或任意区域）
  const seen = new Uint8Array(width * height);
  const comps = [];
  const q = new Int32Array(width * height);
  for (let start = 0; start < width * height; start++) {
    if (!mask[start] || seen[start]) continue;
    const o = start * 4;
    if (lum(image.data[o], image.data[o + 1], image.data[o + 2]) >= darkLum) continue;
    let qh = 0, qt = 0; q[qt++] = start; seen[start] = 1;
    let minx = width, miny = height, maxx = -1, maxy = -1;
    while (qh < qt) {
      const i = q[qh++]; const x = i % width, y = (i - x) / width;
      if (x < minx) minx = x; if (x > maxx) maxx = x; if (y < miny) miny = y; if (y > maxy) maxy = y;
      for (const n of [i - 1, i + 1, i - width, i + width, i - width - 1, i - width + 1, i + width - 1, i + width + 1]) {
        if (n < 0 || n >= width * height || seen[n] || !mask[n]) continue;
        const nx = n % width, ny = (n - nx) / width;
        if (Math.abs(nx - x) > 1 || Math.abs(ny - y) > 1) continue;
        const no = n * 4;
        if (lum(image.data[no], image.data[no + 1], image.data[no + 2]) >= darkLum) continue;
        seen[n] = 1; q[qt++] = n;
      }
    }
    comps.push({ pixels: Array.from(q.subarray(0, qt)), area: qt, bbox: { x0: minx, y0: miny, x1: maxx + 1, y1: maxy + 1 } });
  }
  return comps;
}

/** SafeBubble：候选 S 选择；返回 {ok, mask, S, F, sArea, fArea, ...} 或 {ok:false, reason, debug} */
function safeBubble(image, rois, bg, p) {
  const { width, height, data } = image; const N = width * height;
  const { seed, seedBBox, base, baseBBox } = rois;
  const roiArea = countMask(seed);
  if (roiArea <= 0) return { ok: false, reason: 'empty-roi' };
  const bgRisk = riskBgReason(bg, p);
  if (bgRisk) return { ok: false, reason: bgRisk };
  let roiDarkPx = 0, roiBgPx = 0;
  for (let y = baseBBox.y0; y < baseBBox.y1; y++) for (let x = baseBBox.x0; x < baseBBox.x1; x++) {
    const i = y * width + x; if (!base[i]) continue;
    const o = i * 4;
    if (lum(data[o], data[o + 1], data[o + 2]) < p.darkLum) roiDarkPx++;
    if (matchBg(data, o, bg, p.tolerance)) roiBgPx++;
  }
  if (roiDarkPx < p.minRoiDarkPx) return { ok: false, reason: 'no-dark-ink', roiDarkPx };
  const baseArea = countMask(base);
  const roiBgFrac = baseArea ? roiBgPx / baseArea : 0;
  if (roiBgFrac < p.minRoiBgFrac) return { ok: false, reason: 'roi-bg-not-dominant', roiBgFrac };
  if (baseArea && roiDarkPx / baseArea > p.maxRoiDarkFrac) return { ok: false, reason: 'roi-too-dark', roiDarkFrac: roiDarkPx / baseArea };

  // 背景色连通域（全图）；仅从 seed 内的背景像素出发
  const compId = new Int32Array(N);
  const comps = [];
  const q = new Int32Array(N);
  const seeds = [];
  for (let y = seedBBox.y0; y < seedBBox.y1; y++) for (let x = seedBBox.x0; x < seedBBox.x1; x++) {
    const i = y * width + x; if (seed[i] && matchBg(data, i * 4, bg, p.tolerance)) seeds.push(i);
  }
  if (!seeds.length) return { ok: false, reason: 'no-bg-in-roi', roiDarkPx };
  let cid = 0;
  for (const s of seeds) {
    if (compId[s]) continue;
    cid++; let qh = 0, qt = 0; q[qt++] = s; compId[s] = cid;
    let area = 0, touchBorder = false, overlapROI = 0;
    let minx = width, miny = height, maxx = -1, maxy = -1;
    while (qh < qt) {
      const i = q[qh++]; const x = i % width, y = (i - x) / width;
      area++; if (seed[i]) overlapROI++;
      if (x === 0 || y === 0 || x === width - 1 || y === height - 1) touchBorder = true;
      if (x < minx) minx = x; if (x > maxx) maxx = x; if (y < miny) miny = y; if (y > maxy) maxy = y;
      for (const n of [x > 0 ? i - 1 : -1, x + 1 < width ? i + 1 : -1, y > 0 ? i - width : -1, y + 1 < height ? i + width : -1]) {
        if (n < 0 || compId[n]) continue;
        if (!matchBg(data, n * 4, bg, p.tolerance)) continue;
        compId[n] = cid; q[qt++] = n;
      }
    }
    comps.push({ id: cid, area, touchBorder, overlapROI, bbox: { x0: minx, y0: miny, x1: maxx, y1: maxy }, pixels: Array.from(q.subarray(0, qt)) });
  }
  const roiBg = seeds.length;
  for (const c of comps) {
    let ring = 0, dark = 0;
    for (const i of c.pixels) {
      const x = i % width, y = (i - x) / width;
      for (const n of [x > 0 ? i - 1 : -1, x + 1 < width ? i + 1 : -1, y > 0 ? i - width : -1, y + 1 < height ? i + width : -1]) {
        if (n < 0 || compId[n] === c.id) continue;
        ring++;
        const o = n * 4;
        if (lum(data[o], data[o + 1], data[o + 2]) < p.ringDarkCut) dark++;
      }
    }
    c.ring = ring; c.ringDarkFrac = ring ? dark / ring : 0;
  }
  const passes = comps.filter((c) => {
    if (c.touchBorder || c.area < p.minSArea) return false;
    if (c.area > N * p.maxSAreaRatio) return false;
    if (c.area > roiArea * p.maxSAreaPerRoi) return false;
    const overlapBgFrac = c.overlapROI / roiBg;
    const overlapRoiFrac = c.overlapROI / Math.max(1, roiArea);
    if (overlapBgFrac < p.minOverlapBgFrac) return false;
    if (overlapRoiFrac < p.minOverlapRoiFrac) return false;
    if (c.ringDarkFrac < p.minRingDark) return false;
    return true;
  });
  const debug = comps.map((c) => ({ id: c.id, area: c.area, touchBorder: c.touchBorder, overlapROI: c.overlapROI, overlapBgFrac: +(c.overlapROI / roiBg).toFixed(3), ringDarkFrac: +c.ringDarkFrac.toFixed(3) })).filter((c) => c.overlapROI > 0).slice(0, 8);
  if (!passes.length) return { ok: false, reason: 'no-bubble-component', roiDarkPx, debug };
  passes.sort((a, b) => b.overlapROI - a.overlapROI || a.area - b.area);
  const chosen = passes[0];
  const S = new Uint8Array(N);
  for (const i of chosen.pixels) S[i] = 1;
  // outside = 与图像边界连通的非 S
  const outside = new Uint8Array(N); let qh = 0, qt = 0;
  const push = (i) => { if (S[i] || outside[i]) return; outside[i] = 1; q[qt++] = i; };
  for (let x = 0; x < width; x++) { push(x); push((height - 1) * width + x); }
  for (let y = 0; y < height; y++) { push(y * width); push(y * width + width - 1); }
  while (qh < qt) {
    const i = q[qh++]; const x = i % width, y = (i - x) / width;
    if (x > 0) push(i - 1); if (x + 1 < width) push(i + 1); if (y > 0) push(i - width); if (y + 1 < height) push(i + width);
  }
  let F = new Uint8Array(N); let fArea = 0;
  for (let i = 0; i < N; i++) if (!outside[i]) { F[i] = 1; fArea++; }
  if (fArea > N * 0.34) return { ok: false, reason: 'F-too-large', sArea: chosen.area, fArea, debug };
  // 结构性暗块守卫：F 内暗像素（黑弧/装饰/大黑块/线稿）占比与最大暗连通域
  let fDarkPx = 0, maxFDarkComp = 0;
  {
    const seenDark = new Uint8Array(N);
    const dq = new Int32Array(N);
    for (let start = 0; start < N; start++) {
      if (!F[start] || seenDark[start]) continue;
      const so = start * 4;
      if (lum(data[so], data[so + 1], data[so + 2]) >= p.darkLum) continue;
      let qh = 0, qt = 0, compArea = 0; dq[qt++] = start; seenDark[start] = 1;
      while (qh < qt) {
        const i = dq[qh++]; compArea++; const x = i % width;
        for (const n of [x > 0 ? i - 1 : -1, x + 1 < width ? i + 1 : -1, i - width, i + width]) {
          if (n < 0 || n >= N || seenDark[n] || !F[n]) continue;
          const no = n * 4;
          if (lum(data[no], data[no + 1], data[no + 2]) >= p.darkLum) continue;
          seenDark[n] = 1; dq[qt++] = n;
        }
      }
      fDarkPx += compArea;
      if (compArea > maxFDarkComp) maxFDarkComp = compArea;
    }
  }
  const fDarkFrac = fArea ? fDarkPx / fArea : 0;
  if (fDarkFrac > p.maxFDarkFrac || maxFDarkComp >= p.maxFDarkComp) {
    return { ok: false, reason: 'structural-dark-in-bubble', fDarkFrac, maxFDarkComp, sArea: chosen.area, fArea, debug };
  }
  F = erode(F, width, height, p.contractPx);
  return {
    ok: true, S, F, sArea: chosen.area, fArea,
    selected: { area: chosen.area, overlapROI: chosen.overlapROI, overlapBgFrac: chosen.overlapROI / roiBg, ringDarkFrac: chosen.ringDarkFrac, areaRoiRatio: chosen.area / Math.max(1, roiArea) },
    passes: passes.length,
  };
}

/** SafeText：只擦文字墨迹。allowedMask 有值 = 只在该区域（气泡 F 内缩后）擦；否则 ROI 内保守回退 */
function safeText(image, rois, bg, p, allowedMask = null) {
  const { width, height, data } = image; const N = width * height;
  const { base, baseBBox } = rois;
  const roiArea = countMask(base);
  const bgRisk = riskBgReason(bg, p);
  if (bgRisk) return { ok: false, reason: bgRisk, allowed: allowedMask ? 'bubble' : 'roi' };
  const searchMask = allowedMask || base;
  const limit = allowedMask || erode(base, width, height, 1);
  const bgFrac = (() => {
    let n = 0;
    for (let y = baseBBox.y0; y < baseBBox.y1; y++) for (let x = baseBBox.x0; x < baseBBox.x1; x++) {
      const i = y * width + x; if (base[i] && matchBg(data, i * 4, bg, p.tolerance)) n++;
    }
    return roiArea ? n / roiArea : 0;
  })();
  if (!allowedMask && bgFrac < p.textBgFracMin) return { ok: false, reason: 'bg-not-dominant', bgFrac };

  const ink = new Uint8Array(N);
  for (let y = baseBBox.y0; y < baseBBox.y1; y++) for (let x = baseBBox.x0; x < baseBBox.x1; x++) {
    const i = y * width + x;
    if (!base[i] || !searchMask[i]) continue;
    const o = i * 4;
    const d = Math.max(Math.abs(data[o] - bg.r), Math.abs(data[o + 1] - bg.g), Math.abs(data[o + 2] - bg.b));
    if (d > p.inkThreshold && lum(data[o], data[o + 1], data[o + 2]) < p.textDarkLum) ink[i] = 1;
  }
  const comps = inkComponents(image, ink, width, height, 255);
  const accepted = [];
  let rejected = 0;
  const allowedArea = allowedMask ? countMask(allowedMask) : roiArea;
  for (const c of comps) {
    const bw = c.bbox.x1 - c.bbox.x0, bh = c.bbox.y1 - c.bbox.y0;
    const maxDim = Math.max(bw, bh), minDim = Math.max(1, Math.min(bw, bh));
    const elong = maxDim / minDim;
    let touchesRoiBoundary = false;
    if (!allowedMask) {
      for (const i of c.pixels) {
        const x = i % width, y = (i - x) / width;
        if (x === 0 || y === 0 || x === width - 1 || y === height - 1 || !base[i - 1] || !base[i + 1] || !base[i - width] || !base[i + width]) { touchesRoiBoundary = true; break; }
      }
    }
    const tooBigArea = c.area > Math.max(p.textMaxAreaFloor, p.textMaxAreaFrac * allowedArea);
    const tooBigComp = c.area > p.textMaxCompArea;
    const tooLong = maxDim > p.textMaxDim || (elong > 4.5 && maxDim > 30);
    if (tooBigArea || tooBigComp || tooLong || touchesRoiBoundary || c.area < p.textMinArea) { rejected++; continue; }
    accepted.push(c);
  }
  const acceptedMask = new Uint8Array(N);
  for (const c of accepted) for (const i of c.pixels) acceptedMask[i] = 1;
  // 输出量守卫按旧 textDilate 口径判断（防小噪声；R28 的外扩/光晕不改变 skip 判定）。
  const baseDilatePx = Math.max(0, Number.isFinite(Number(p.textDilate)) ? Number(p.textDilate) : 2);
  const baseDilateMask = dilate(acceptedMask, width, height, baseDilatePx, limit);
  const guardMaskPx = countMask(baseDilateMask);
  const growPx = allowedMask
    ? p.textDilate
    : Number.isFinite(Number(p.textFallbackDilate))
      ? Number(p.textFallbackDilate)
      : p.textDilate;
  let mask =
    growPx === baseDilatePx
      ? baseDilateMask
      : dilate(acceptedMask, width, height, growPx, limit);
  // R28：光晕生长——从已擦字形向外（4 邻接）吃掉浅灰抗锯齿边，但不越出 limit、不吃背景像素。
  const haloGrow = Math.max(0, Math.round(Number(p.textHaloGrow) || 0));
  const haloDiff = Math.max(0, Number(p.textHaloDiff) || 0);
  if (haloGrow > 0 && haloDiff > 0) {
    for (let step = 0; step < haloGrow; step++) {
      const add = [];
      for (let y = baseBBox.y0; y < baseBBox.y1; y++) {
        for (let x = baseBBox.x0; x < baseBBox.x1; x++) {
          const i = y * width + x;
          if (mask[i] || !limit[i]) continue;
          if (
            !(
              (x > 0 && mask[i - 1]) ||
              (x < width - 1 && mask[i + 1]) ||
              (y > 0 && mask[i - width]) ||
              (y < height - 1 && mask[i + width])
            )
          ) {
            continue;
          }
          const o = i * 4;
          const d = Math.max(
            Math.abs(data[o] - bg.r),
            Math.abs(data[o + 1] - bg.g),
            Math.abs(data[o + 2] - bg.b),
          );
          if (d > haloDiff) add.push(i);
        }
      }
      if (add.length === 0) break;
      for (const i of add) mask[i] = 1;
    }
  }
  const maskPx = countMask(mask);
  const acceptedInk = accepted.reduce((sum, c) => sum + c.area, 0);
  const totalInk = comps.reduce((sum, c) => sum + c.area, 0);
  const inkCoverage = totalInk ? acceptedInk / totalInk : 0;
  const small = allowedMask
    ? (acceptedInk < p.textAllowedMinInk || guardMaskPx < p.textAllowedMinMask)
    : (acceptedInk < p.textFallbackMinInk || guardMaskPx < p.textFallbackMinMask || inkCoverage < p.textFallbackMinCoverage);
  const ok = maskPx > 0 && !small;
  let reason;
  if (!ok) reason = maskPx > 0 ? 'text-too-small-or-noisy' : 'no-text-components';
  return {
    ok, mask, accepted: accepted.length, rejected, bgFrac, allowed: allowedMask ? 'bubble' : 'roi',
    maskPx, acceptedInk, totalInk, inkCoverage: +inkCoverage.toFixed(3), reason,
  };
}

function cropLayer(image, mask, fill, width, height) {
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
    if (!mask[(y + miny) * width + (x + minx)]) continue;
    const o = (y * w + x) * 4;
    out[o] = fill.r; out[o + 1] = fill.g; out[o + 2] = fill.b; out[o + 3] = 255;
  }
  return { width: w, height: h, left: minx, top: miny, right: maxx + 1, bottom: maxy + 1, pixelCount: n, data: out };
}

function coveragePct(image, mask, rois, bg, p) {
  const { width, height, data } = image; const { base, baseBBox } = rois;
  // 「字形类」暗墨覆盖率：ROI 内暗墨连通域，排除触 ROI 边界/大块（描边、装饰/黑块），
  // 与 POC 的 coverage 口径一致（避免把描边算进分母导致虚低）。
  const ink = new Uint8Array(width * height);
  for (let y = baseBBox.y0; y < baseBBox.y1; y++) for (let x = baseBBox.x0; x < baseBBox.x1; x++) {
    const i = y * width + x; if (!base[i]) continue;
    const o = i * 4;
    const d = Math.max(Math.abs(data[o] - bg.r), Math.abs(data[o + 1] - bg.g), Math.abs(data[o + 2] - bg.b));
    if (lum(data[o], data[o + 1], data[o + 2]) < p.darkLum && d > p.inkThreshold) ink[i] = 1;
  }
  const comps = inkComponents(image, ink, width, height, 255);
  let inkPx = 0, covered = 0;
  const roiArea = countMask(base);
  for (const c of comps) {
    const bw = c.bbox.x1 - c.bbox.x0, bh = c.bbox.y1 - c.bbox.y0;
    let touches = false;
    for (const i of c.pixels) {
      const x = i % width, y = (i - x) / width;
      if (x === 0 || y === 0 || x === width - 1 || y === height - 1 || !base[i - 1] || !base[i + 1] || !base[i - width] || !base[i + width]) { touches = true; break; }
    }
    if (touches) continue;
    if (Math.max(bw, bh) > 96 || c.area > Math.max(1200, roiArea * 0.04)) continue;
    for (const i of c.pixels) {
      inkPx++;
      if (mask[i]) covered++;
    }
  }
  return { inkPx, coveredPx: covered, coverage: inkPx ? +(covered / inkPx).toFixed(3) : null };
}

function rangeIncludes(rangeGroups, label) {
  const inner = innerGroup(label);
  const full = label && label.group !== undefined && label.group !== null ? String(label.group) : '';
  if (rangeGroups.includes(full) || rangeGroups.includes(inner)) return true;
  return false;
}

function hexOf(fill) {
  return '#' + [fill.r, fill.g, fill.b].map((v) => clampInt(Math.round(v), 0, 255).toString(16).padStart(2, '0')).join('');
}

/**
 * 计算整页安全涂白层。
 * @param {object} args
 * @param {{width:number,height:number,data:Uint8ClampedArray}} args.image
 * @param {Array<object>} args.labels allLabels（未按 selectedGroups 过滤）
 * @param {string[]} [args.rangeGroups] 范围分组（inner 名，如 ['框内']；多语言 composite 取 \0 后）
 * @param {object} [args.options] {algorithm,fill,tolerance,contractPx,seedPadPx}
 * @returns {{layers:Array, warnings:string[], info:object, skipped:Array, targets:number}}
 */
export function runPageWhiten({ image, labels, rangeGroups, options = {} } = {}) {
  if (!image || !image.width || !image.height || !image.data) throw new Error('runPageWhiten: image 必须是 {width,height,data}');
  const p = { ...DEFAULTS, ...options, ...(rangeGroups !== undefined && rangeGroups !== null ? { rangeGroups } : {}) };
  if (!Array.isArray(p.rangeGroups)) p.rangeGroups = String(p.rangeGroups || '').split(',').map((s) => s.trim()).filter(Boolean);
  if (!p.rangeGroups.length) p.rangeGroups = ['框内'];
  p.experimental = p.experimental === true || p.experimental === 'true' || p.experimental === 1;
  p.solidBg = p.solidBg === true || p.solidBg === 'true' || p.solidBg === 1;
  p.textureAuto = p.textureAuto === true || p.textureAuto === 'true' || p.textureAuto === 1;
  const autoOutsideRaw = p.autoOutside;
  const autoOutsideExplicit = autoOutsideRaw === true || autoOutsideRaw === 'true' || autoOutsideRaw === 1
    ? true
    : autoOutsideRaw === false || autoOutsideRaw === 'false' || autoOutsideRaw === 0
      ? false
      : null;
  p.autoOutside = autoOutsideExplicit === null ? !!(p.solidBg || p.textureAuto) : autoOutsideExplicit;
  const width = image.width, height = image.height;
  const warnings = [];
  const layers = [];
  const skipped = [];
  const targetsList = [];
  const all = Array.isArray(labels) ? labels : [];
  const seen = new Set();
  let pageChroma = null;
  let seq = 0;
  for (const label of all) {
    const groupEarly = innerGroup(label);
    const fEarly = label.font && typeof label.font === 'object' ? label.font : {};
    const ptRawEarly = fEarly.position_type ?? fEarly.positionType ?? label.position_type ?? label.positionType;
    const positionTypeEarly = Number.isFinite(Number(ptRawEarly)) ? Number(ptRawEarly) : (groupEarly === '框外' ? 2 : 1);
    const inRange = rangeIncludes(p.rangeGroups, label);
    // Round25：框外自动注记——只在范围外、确为框外（position_type=2 或 group=框外）、且 autoOutside 生效时，
    // 额外尝试自动路径（D1/平涂/S1）；绝不走 SafeBubble/SafeText/pattern，也不改变框内/旧 range 行为。
    const outsideAuto = !inRange && p.autoOutside === true && (positionTypeEarly === 2 || groupEarly === '框外');
    if (!inRange && !outsideAuto) continue;
    const key = whitenLabelKey(label);
    // 多语言：同一物理框在多个语言组重复出现 → 只生成一次
    const dedupeKey = `${key}|${JSON.stringify(polygonOfLabel(label, width, height) || null)}`;
    if (seen.has(dedupeKey)) continue;
    seen.add(dedupeKey);
    seq++;
    const idx = whitenLabelIndex(label, seq - 1);
    const name = `#${String(idx).padStart(2, '0')} 涂白`;
    const poly = polygonOfLabel(label, width, height);
    const group = groupEarly;
    const baseWarn = `涂白 #${String(idx).padStart(2, '0')}（${group || '未分组'}）`;
    const f = fEarly;
    const slid = f.slid ?? label.slid ?? null;
    const rankRaw = f.rank ?? label.rank;
    const rank = Number.isFinite(Number(rankRaw)) ? Number(rankRaw) : idx;
    const positionType = positionTypeEarly;
    const vertexFlat = poly ? poly.points.flatMap(([x, y]) => [Number(x.toFixed(6)), Number(y.toFixed(6))]) : null;
    const target = {
      index: idx, slid, rank, position_type: positionType, group, labelKey: key, vertices: vertexFlat,
      // R25：标记「范围外自动注记」目标（D1/平涂/S1 自动尝试）；manifest/缓存据此过滤未命中的框外目标。
      ...(outsideAuto ? { outsideAuto: true } : {}),
    };
    targetsList.push(target);
    const boxWarnings = [];
    const warn = (msg) => { warnings.push(msg); boxWarnings.push(msg); };
    if (!poly) {
      warn(`${baseWarn}：无有效框几何（font.poly/box 缺失），已跳过（不回退整框/锚点）`);
      skipped.push({ ...target, reason: 'no-geometry', warnings: boxWarnings });
      continue;
    }
    const rois = buildRois(poly, width, height, p.seedPadPx);
    const roiArea = countMask(rois.base);
    if (roiArea <= 0) {
      warn(`${baseWarn}：框几何为空，已跳过`);
      skipped.push({ ...target, reason: 'empty-roi', warnings: boxWarnings });
      continue;
    }
    const bg = dominantColor(image, rois.base, rois.baseBBox) || dominantColor(image, rois.seed, rois.seedBBox);
    if (!bg) {
      warn(`${baseWarn}：ROI 内取不到背景色，已跳过`);
      skipped.push({ ...target, reason: 'no-bg', warnings: boxWarnings });
      continue;
    }
    const fillWhite = options.fill === 'white' || p.fill === 'white';
    const fill = fillWhite ? { r: 255, g: 255, b: 255 } : bg;

    let algorithm = p.algorithm === 'text' ? 'text' : 'bubble';
    let sb = null;
    let mask = null;
    let fallback = null;
    let reason = null;
    let selected = null;
    // task-51 / Round19 / Round25：D1/平涂自动填充（solidBg）、pattern（experimental）与 S1（textureAuto
    // 或旧 experimental）只在安全路径失败后接手。顺序：D1 → 平涂灰/纯色 → pattern → S1 → SafeText。
    let exp = null;
    let expAttempted = false;
    let expFailReason = null;
    let patternAttempted = false;
    const expFailures = [];
    const trySolidBg = () => {
      if (!p.solidBg || !sb || sb.ok) return null;
      expAttempted = true;
      const e = darkBrightErase(image, rois, bg);
      if (e.ok) return e;
      if (e.reason) expFailures.push(e.reason);
      // Round25：D1 的平涂扩展（非暗底灰/低彩度纯色；亮字或暗字均可，自动黑/白字）。
      // 只在 D1 明确「非暗平涂」（not-dark-flat-bg）时尝试：暗纹理/暗彩色纹理/P8 的拒绝原因保持不变，
      // 不改变既有 skip reason 契约。
      if (e.reason === 'not-dark-flat-bg') {
        const f = solidFlatErase(image, rois, bg);
        if (f.ok) return f;
        // 仅把「确实是平涂候选但字形阶段被拒」的原因并入 skip reason；近白/彩色/非平涂保持
        // D1 的 not-dark-flat-bg（避免大量真实 skip reason 变长、保持既有诊断契约）。
        if (f.reason && /^flat-bg-(no-glyphs|mixed-polarity|residual)$/.test(f.reason)) expFailures.push(f.reason);
      }
      return null;
    };
    const tryPatternBubble = () => {
      // 框外自动注记绝不走 pattern-bubble（整泡白填只属 range 内目标）。
      if (outsideAuto) return null;
      if (!p.experimental || !sb || sb.ok) return null;
      if (positionType !== 1 || !vertexFlat) return null;
      // D1 已确认是「暗底」类（dark-bg-*）时不再尝试网点/透明气泡实验；
      // 若 D1 只是 not-dark-flat-bg（如网点平均偏暗但低尺度背景仍亮），仍允许 B+ 闭合域判断。
      if (sb.reason === 'dark-bg' && p.solidBg && expFailures.some((r) => /^dark-bg-/.test(String(r)))) return null;
      patternAttempted = true;
      expAttempted = true;
      if (pageChroma === null) pageChroma = pageChromaFrac(image);
      const e = patternBubbleWhiten(image, vertexFlat, { positionType, pageChroma, fillWhite, label, rois });
      if (e.ok) return e;
      expFailures.push(e.reason || 'pattern-skip');
      return null;
    };
    const tryS1 = () => {
      // Round25：S1 由 textureAuto 独立启用（不依赖 experimental）；旧 experimental=true 仍兼容启用。
      if (!(p.textureAuto || p.experimental) || !sb || sb.ok) return null;
      // 只对「网点/半透明/彩底文字」类 safe 失败尝试 S1；暗底只走 D1（P8 负例保持拒绝）
      const gate = s1GateReason(label, sb.reason, rois, positionType);
      if (!gate.eligible) return null;
      expAttempted = true;
      const e = inkOnlyPatch(image, rois);
      if (e.ok) return e;
      expFailures.push(e.reason || gate.reason || 'experimental-s1-weak');
      return null;
    };
    const tryExperimental = () => {
      if (!sb || sb.ok) return null;
      let e = trySolidBg();
      if (e) { expAttempted = true; return e; }
      e = tryPatternBubble();
      if (e) return e;
      e = tryS1();
      if (e) return e;
      if (expAttempted || patternAttempted) expFailReason = expFailures.filter(Boolean).join(' | ') || null;
      return null;
    };
    if (outsideAuto) {
      // Round25 框外自动注记：safeBubble 只作为门槛（不采用其 mask/F/selected），只跑 D1/平涂/S1；
      // pattern 已在 tryPatternBubble 中禁用；未命中直接 skip，绝不回退 SafeText/SafeBubble。
      sb = safeBubble(image, rois, bg, p);
      exp = tryExperimental();
      if (!exp) {
        const autoReason = expFailures.filter(Boolean).join(' | ')
          || (sb && sb.ok ? 'outside-auto-skip-safe-bubble-kept' : `outside-auto-skip${sb && sb.reason ? `(${sb.reason})` : ''}`);
        skipped.push({ ...target, reason: autoReason, warnings: boxWarnings });
        continue;
      }
    } else if (algorithm === 'bubble') {
      sb = safeBubble(image, rois, bg, p);
      if (sb.ok) {
        mask = sb.F;
        selected = sb.selected;
      } else {
        reason = sb.reason;
        exp = tryExperimental();
        if (!exp) {
          const st = safeText(image, rois, bg, p, null);
          if (st.ok) { mask = st.mask; algorithm = 'text'; fallback = 'text'; }
          else {
            const extra = expAttempted ? `；实验模式未修复（${expFailReason || 'skip'}）` : '';
            warn(`${baseWarn}：SafeBubble 失败（${sb.reason}），SafeText 回退也失败（${st.reason || 'empty'}）${extra}，已跳过`);
            skipped.push({
              ...target,
              reason: expAttempted ? (expFailReason || sb.reason || st.reason || 'skip') : (sb.reason || st.reason || 'skip'),
              warnings: boxWarnings,
            });
            continue;
          }
        }
      }
    } else {
      // 仅文字模式：先尝试气泡检测以取得 F（只允许在 F 内擦文字）；失败则 ROI 保守回退
      sb = safeBubble(image, rois, bg, p);
      if (sb.ok) {
        const st = safeText(image, rois, bg, p, sb.F);
        if (st.ok) { mask = st.mask; algorithm = 'text'; fallback = null; selected = sb.selected; }
        else {
          warn(`${baseWarn}：SafeText 未得到可擦文字（${st.reason || 'empty'}），已跳过`);
          skipped.push({ ...target, reason: st.reason || 'no-text-components', warnings: boxWarnings });
          continue;
        }
      } else {
        exp = tryExperimental();
        if (!exp) {
          const st = safeText(image, rois, bg, p, null);
          if (st.ok) { mask = st.mask; algorithm = 'text'; fallback = null; }
          else {
            const extra = expAttempted ? `；实验模式未修复（${expFailReason || 'skip'}）` : '';
            warn(`${baseWarn}：SafeText 未得到可擦文字（${st.reason || 'empty'}；无可靠气泡内部）${extra}，已跳过`);
            skipped.push({
              ...target,
              reason: expAttempted ? (expFailReason || st.reason || 'no-text-components') : (st.reason || 'no-text-components'),
              warnings: boxWarnings,
            });
            continue;
          }
        }
      }
    }
    let layerMeta = null;
    if (exp) {
      algorithm = 'text';
      fallback = null;
      mask = exp.mask;
      layerMeta = exp;
    }
    if (!mask || countMask(mask) === 0) {
      warn(`${baseWarn}：mask 为空，已跳过`);
      skipped.push({ ...target, reason: 'empty-mask', warnings: boxWarnings });
      continue;
    }
    let cropped, inkPx, coverage, layerFill, layerFillHex;
    if (layerMeta) {
      cropped = cropLayerFromProbe(mask, layerMeta.probe, layerMeta.fillRgb, width, height);
      inkPx = layerMeta.inkPx;
      coverage = layerMeta.coverage;
      layerFill = layerMeta.fillRgb;
      layerFillHex = layerMeta.fillHex;
    } else {
      cropped = cropLayer(image, mask, fill, width, height);
      const cov = coveragePct(image, mask, rois, bg, p);
      inkPx = cov.inkPx;
      coverage = cov.coverage;
      layerFill = fill;
      layerFillHex = hexOf(fill);
    }
    if (!cropped) {
      warn(`${baseWarn}：涂白层为空，已跳过`);
      skipped.push({ ...target, reason: 'empty-layer', warnings: boxWarnings });
      continue;
    }
    // Round25：逐框自动文字色——D1/S1/solidFlat 自带 textColor 优先；SafeBubble/SafeText/pattern 等
    // 按实际填充色（layerFill）用 WCAG 对比度自动选 #FFFFFF/#000000；近白底不写（沿用全局默认）。
    const textColor = layerMeta && layerMeta.textColor ? layerMeta.textColor : autoTextColorForFill(layerFill);
    const rec = {
      index: idx,
      labelKey: key,
      group,
      ...(target.outsideAuto ? { outsideAuto: true } : {}),
      name,
      layerName: name,
      algorithm,
      fallback,
      fill: { ...layerFill },
      fillHex: layerFillHex,
      fillMode: layerMeta ? layerMeta.fillMode : 'solid',
      ...(textColor ? { textColor } : {}),
      ...(layerMeta
        ? {
            experiment: layerMeta.experiment,
            experimentalKind: layerMeta.experimentalKind,
            reason: layerMeta.experimentalReason,
            texturePreserved: !!layerMeta.texturePreserved,
          }
        : {}),
      maskPx: cropped.pixelCount,
      inkPx,
      coverage,
      bbox: { x0: cropped.left, y0: cropped.top, x1: cropped.right, y1: cropped.bottom },
      left: cropped.left, top: cropped.top, right: cropped.right, bottom: cropped.bottom,
      imageData: { width: cropped.width, height: cropped.height, data: cropped.data },
      pngData: cropped.data,
      safeBubble: sb ? { ok: !!sb.ok, reason: sb.reason || null, selected: selected || null, passes: sb.passes || 0 } : null,
      warnings: boxWarnings,
    };
    if (layerMeta) {
      warn(`${baseWarn}：自动涂白 ${layerMeta.experiment} 接受（${layerMeta.experimentalKind}；mask ${cropped.pixelCount}px${textColor ? `；文字色 ${textColor}` : ''}）`);
    } else if (fallback) warn(`${baseWarn}：SafeBubble 失败（${reason || 'unknown'}）→ 已回退 SafeText（只文字；不进整框）`);
    layers.push(rec);
  }
  const info = {
    enabled: true,
    version: WHITEN_VERSION,
    algorithm: p.algorithm,
    fill: p.fill,
    experimental: !!p.experimental,
    solidBg: !!p.solidBg,
    textureAuto: !!p.textureAuto,
    autoOutside: !!p.autoOutside,
    autoOutsideMode: autoOutsideExplicit === null ? 'auto' : (autoOutsideExplicit ? 'on' : 'off'),
    patternBubbles: !!p.experimental,
    tolerance: p.tolerance,
    contractPx: p.contractPx,
    seedPadPx: p.seedPadPx,
    rangeGroups: p.rangeGroups,
    targets: seq,
    layers: layers.map((l) => ({
      index: l.index, group: l.group, name: l.layerName, algorithm: l.algorithm, fallback: l.fallback,
      fill: l.fillHex, fillMode: l.fillMode || 'solid', maskPx: l.maskPx, inkPx: l.inkPx, coverage: l.coverage, bbox: l.bbox,
      safeBubble: l.safeBubble ? { ok: l.safeBubble.ok, reason: l.safeBubble.reason } : null,
      // R25：仅「范围外自动注记」目标带 outsideAuto:true（缓存/manifest.partial 据此过滤未命中的框外目标）。
      ...(l.outsideAuto ? { outsideAuto: true } : {}),
      ...(l.textColor ? { textColor: l.textColor } : {}),
      ...(l.experiment ? { experiment: l.experiment, experimentalKind: l.experimentalKind, reason: l.reason, texturePreserved: !!l.texturePreserved } : {}),
    })),
    skipped,
    targetsList,
    warnings: [...warnings],
  };
  return { layers, warnings, info, skipped, targets: seq, targetsList };
}

const _internal = { innerGroup, dominantColor, safeBubble, safeText };
export { DEFAULTS as WHITEN_DEFAULTS, _internal };
