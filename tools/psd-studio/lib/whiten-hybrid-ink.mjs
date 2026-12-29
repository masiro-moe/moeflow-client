/**
 * whiten-hybrid-ink.mjs — InkTrace (A) + A+ 长笔画救援，纯内存实现（无文件 IO）。
 * 来源：hybrid 墨迹研发原型（与早期 ink-trace POC 同源）。
 * 只在 whiten-hybrid.mjs 中由 hybrid 路径调用；Safe 模式不引用本文件。
 * 默认 strokeRescue:0 = 基线 A；hybrid 用 setInkParams({strokeRescue:1})。
 */
export let P;
export const DARK_LUM = 110;
export function setInkParams(o = {}) { P = { ...INK_DEFAULTS, ...o }; return P; }
export function getInkParams() { return P; }

export const INK_DEFAULTS = {
  scope: 'bubble',          // bubble | roi | auto
  // 文字检测搜索范围：auto = 气泡守卫成功时用 F(气泡内部) ∩ (ROI 外扩 searchMargin)，否则 ROI；
  // roi = 始终只用 ROI。仍然只擦字形墨迹，不填充气泡。
  search: 'auto',           // auto | roi
  searchMargin: 56,
  // ROI 主底色守卫
  dominantTol: 26,          // 判定为 ROI 主底色的逐通道容差
  minBgFrac: 0.50,          // ROI 内主底色占比下限（bubble 模式）
  autoMinBgFrac: 0.62,      // auto 回退 ROI 模式的占比下限（更保守）
  minBgLum: 140,            // 主底色亮度下限（深底白字/黑框 → skip）
  // 气泡闭合背景守卫（只门控）
  bgTol: 18,                // 全图背景连通域颜色容差
  bubbleMinArea: 300,
  bubbleMaxPageFrac: 0.12,
  bubbleMaxRoiMult: 4.0,    // 闭合气泡的 S/ROI 上限：>4× 的细窄框多半落在插画/白底画面上（如 p05 #1、0010 #11 "mol"）；安全 skip
  closedMinRoiRatio: 0.9,   // 闭合背景连通域至少应覆盖 0.9×ROI（气泡内部 ≥ 文字框）
  edgeMinDomFrac: 0.75,     // 页边被裁气泡例外：ROI 主底色占比下限（封面白底通常更低/面积比更大）
  edgeMinRoiRatio: 1.0,
  edgeMaxRoiRatio: 4.5,
  // 局部背景亮度图
  tile: 32,
  tilePctl: 0.88,           // 每个 tile 的亮度高分位作为局部背景亮度
  // 墨迹核心阈值
  coreContrast: 46,         // 局部背景亮度 − 像素亮度 ≥ 该值 → 墨迹核心
  coreMaxLum: 170,          // 核心像素亮度上限
  chromaDev: 80,            // 与主底色的逐通道差（有色文字备选条件）
  chromaMinDlum: 18,
  // 连通域分类
  minCompArea: 4,
  maxCompArea: 1600,
  maxCompAreaFrac: 0.04,    // ROI 面积占比
  maxCompDim: 96,           // bbox 最长边上限
  longElong: 4.5,
  longMinDim: 30,
  solidFill: 0.78,          // 实心块 fillRatio 阈值（粗体汉字 fillRatio 可达 0.70，不能误杀）
  solidMinArea: 700,
  solidFill2: 0.80,         // 更严格实心块（粗体汉字 fillRatio 可达 0.70）
  solidMinArea2: 750,
  ringMaxDim: 48,
  ringHoleFrac: 0.35,
  boundaryMaxDim: 48,       // 触 ROI 边界的字形：尺寸/面积/接触像素上限
  boundaryMaxArea: 400,
  boundaryMaxBndPx: 10,
  boundaryMinArea: 24,
  boundaryMaxElong: 3.0,
  // 抗锯齿生长（Round19：v3 = 最多 4 步 + 低对比阈值；消除白底注记的 1–2px 浅灰残边）
  aaMaxDist: 4,
  aaContrast: 2,
  aaMinDlum: 1,
  // Round19 非均匀背景守卫：allowedMask 内「中间调离群像素」(L 90–230 且比局部背景暗 ≥35) 占比
  // 超过该值 → 疑似网点/彩底/画面，A+ 直接 skip（避免 0014 #3 类中位白填白斑扩大）。
  nonuniformMidFrac: 0.10,
  // Round19 线稿保护：被接受的字形连通域必须完整落在 ROI 外扩该像素内；
  // 框外碎片（爆炸框尖角/断口线段/装饰）即便落在 F 内也不擦。
  roiContainPad: 12,
  // 填充
  fillMode: 'median',       // median | nearest | dominant | white
  fillRadius: 8,
  fillMinClean: 10,
  fillCleanTol: 28,
  maxEraseFrac: 0.45,       // 擦除面积超过 ROI 45% → 疑似画稿/异常，skip
  // ---- A+ extensions (off for baseline A) ----
  // 长竖破折号「ーー」/长波浪线「～～～」救援：细长、实心/摆动、在气泡内部、不触边界、
  // 且与已接受字形相邻（同一文字列/行）→ 视为文字。描边/速度线（触边/不邻字）仍拒绝。
  strokeRescue: 0,
  strokeMinDim: 60,
  strokeMaxDim: 230,
  strokeMaxArea: 3000,
  strokeMaxThick: 15,
  strokeNearGap: 26,
  strokeWaveMaxDim: 180,
  strokeWaveMaxArea: 1400,
};

// ---------------- 基础工具 ----------------
const clampInt = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);
const lumOf = (r, g, b) => 0.299 * r + 0.587 * g + 0.114 * b;
const now = () => performance.now();
function countMask(m, W, H) { let n = 0; for (let i = 0; i < W * H; i++) if (m[i]) n++; return n; }

// ---------------- ROI 几何 ----------------
function axisRectOf(pts) {
  if (pts.length !== 4) return null;
  const ux = [...new Set(pts.map((p) => Math.round(p[0] * 1000)))].sort((a, b) => a - b);
  const uy = [...new Set(pts.map((p) => Math.round(p[1] * 1000)))].sort((a, b) => a - b);
  if (ux.length !== 2 || uy.length !== 2) return null;
  return { x0: Math.min(...pts.map((p) => p[0])), y0: Math.min(...pts.map((p) => p[1])), x1: Math.max(...pts.map((p) => p[0])), y1: Math.max(...pts.map((p) => p[1])) };
}
function pointInPoly(px, py, pts) {
  let inside = false;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const xi = pts[i][0], yi = pts[i][1], xj = pts[j][0], yj = pts[j][1];
    if ((yi > py) !== (yj > py) && px < ((xj - xi) * (py - yi)) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}
function buildRoi(vertices, W, H) {
  if (!vertices || vertices.length < 6) return null;
  const pts = [];
  for (let i = 0; i + 1 < vertices.length; i += 2) pts.push([vertices[i] * W, vertices[i + 1] * H]);
  if (pts.length < 3) return null;
  const rect = axisRectOf(pts);
  let x0, y0, x1, y1;
  if (rect) {
    x0 = clampInt(Math.floor(rect.x0), 0, W); y0 = clampInt(Math.floor(rect.y0), 0, H);
    x1 = clampInt(Math.ceil(rect.x1), 0, W); y1 = clampInt(Math.ceil(rect.y1), 0, H);
  } else {
    x0 = clampInt(Math.floor(Math.min(...pts.map((p) => p[0]))), 0, W);
    y0 = clampInt(Math.floor(Math.min(...pts.map((p) => p[1]))), 0, H);
    x1 = clampInt(Math.ceil(Math.max(...pts.map((p) => p[0]))), 0, W);
    y1 = clampInt(Math.ceil(Math.max(...pts.map((p) => p[1]))), 0, H);
  }
  if (x1 <= x0 || y1 <= y0) return null;
  const mask = new Uint8Array(W * H);
  let area = 0;
  if (rect) {
    for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) { mask[y * W + x] = 1; area++; }
  } else {
    for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) if (pointInPoly(x + 0.5, y + 0.5, pts)) { mask[y * W + x] = 1; area++; }
    if (!area) return null;
  }
  return { mask, bbox: { x0, y0, x1, y1 }, area, rect, pts, polygon: !rect };
}
function buildRoiBoundary(roiMask, roiBBox, W, H) {
  const on = new Uint8Array(W * H);
  const { x0, y0, x1, y1 } = roiBBox;
  for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) {
    const i = y * W + x;
    if (!roiMask[i]) continue;
    if (x === 0 || y === 0 || x === W - 1 || y === H - 1 || !roiMask[i - 1] || !roiMask[i + 1] || !roiMask[i - W] || !roiMask[i + W]) on[i] = 1;
  }
  return on;
}

// ---------------- ROI 主底色 / 背景连通域守卫 ----------------
function dominantBg(image, roiMask, roiArea, bbox, tol) {
  const { width, data } = image;
  const bins = new Uint32Array(4096);
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!roiMask[i]) continue;
    const o = i * 4;
    bins[((data[o] >> 4) << 8) | ((data[o + 1] >> 4) << 4) | (data[o + 2] >> 4)]++;
  }
  let best = 0, bestN = -1;
  for (let b = 0; b < 4096; b++) if (bins[b] > bestN) { bestN = bins[b]; best = b; }
  const br = (best >> 8) << 4, bgc = ((best >> 4) & 15) << 4, bb = (best & 15) << 4;
  let r = 0, g = 0, b = 0, n = 0;
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!roiMask[i]) continue;
    const o = i * 4;
    if (((data[o] >> 4) << 4) === br && (((data[o + 1] >> 4) << 4) === bgc) && (((data[o + 2] >> 4) << 4) === bb)) { r += data[o]; g += data[o + 1]; b += data[o + 2]; n++; }
  }
  if (!n) return { r: 255, g: 255, b: 255, lum: 255, frac: 0, count: 0 };
  const col = { r: Math.round(r / n), g: Math.round(g / n), b: Math.round(b / n) };
  col.lum = lumOf(col.r, col.g, col.b);
  let cnt = 0;
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * width + x; if (!roiMask[i]) continue;
    const o = i * 4;
    if (Math.abs(data[o] - col.r) <= tol && Math.abs(data[o + 1] - col.g) <= tol && Math.abs(data[o + 2] - col.b) <= tol) cnt++;
  }
  col.count = cnt; col.frac = cnt / Math.max(1, roiArea);
  return col;
}
function matchBg(data, o, bg, tol) {
  return Math.abs(data[o] - bg.r) <= tol && Math.abs(data[o + 1] - bg.g) <= tol && Math.abs(data[o + 2] - bg.b) <= tol;
}
/** 从 ROI 内主底色像素出发，在全图同色连通域里找气泡/白框背景。只做安全门控，不用于填充。 */
function floodBgGuard(image, roiMask, roiBBox, roiArea, bg, tol, domFrac) {
  const { width: W, height: H, data } = image; const N = W * H;
  const visited = new Uint8Array(N);
  const q = new Int32Array(N);
  let comps = 0, best = null;
  for (let y = roiBBox.y0; y < roiBBox.y1; y++) for (let x = roiBBox.x0; x < roiBBox.x1; x++) {
    const s = y * W + x;
    if (!roiMask[s] || visited[s] || !matchBg(data, s * 4, bg, tol)) continue;
    comps++;
    let qh = 0, qt = 0; q[qt++] = s; visited[s] = 1;
    let area = 0, overlap = 0, touchBorder = false, minx = W, miny = H, maxx = -1, maxy = -1;
    while (qh < qt) {
      const i = q[qh++]; const px = i % W; const py = (i - px) / W; area++;
      if (roiMask[i]) overlap++;
      if (px === 0 || py === 0 || px === W - 1 || py === H - 1) touchBorder = true;
      if (px < minx) minx = px; if (px > maxx) maxx = px; if (py < miny) miny = py; if (py > maxy) maxy = py;
      if (px > 0 && !visited[i - 1] && matchBg(data, (i - 1) * 4, bg, tol)) { visited[i - 1] = 1; q[qt++] = i - 1; }
      if (px + 1 < W && !visited[i + 1] && matchBg(data, (i + 1) * 4, bg, tol)) { visited[i + 1] = 1; q[qt++] = i + 1; }
      if (py > 0 && !visited[i - W] && matchBg(data, (i - W) * 4, bg, tol)) { visited[i - W] = 1; q[qt++] = i - W; }
      if (py + 1 < H && !visited[i + W] && matchBg(data, (i + W) * 4, bg, tol)) { visited[i + W] = 1; q[qt++] = i + W; }
    }
    if (!best || overlap > best.overlap) best = { area, overlap, touchBorder, bbox: { x0: minx, y0: miny, x1: maxx + 1, y1: maxy + 1 }, pixels: Array.from(q.subarray(0, qt)) };
  }
  const roiBgPx = (() => {
    let c = 0;
    for (let y = roiBBox.y0; y < roiBBox.y1; y++) for (let x = roiBBox.x0; x < roiBBox.x1; x++) {
      const i = y * W + x; if (roiMask[i] && matchBg(data, i * 4, bg, tol)) c++;
    }
    return c;
  })();
  const ratio = best ? best.area / Math.max(1, roiArea) : 0;
  const overlapOk = !!best && best.overlap >= 0.5 * Math.max(1, roiBgPx);
  const closedOk = !!best && !best.touchBorder && best.area >= P.bubbleMinArea && overlapOk &&
    ratio >= P.closedMinRoiRatio && ratio <= P.bubbleMaxRoiMult && best.area <= N * P.bubbleMaxPageFrac;
  // 页边被裁的气泡：底色连通域触图像边界，但 S/ROI 面积比与底色占比符合「气泡内部」特征；
  // 封面白底/标题页通常 S 远大于 ROI 或占比低 → 仍然拒绝。
  const edgeOk = !!best && best.touchBorder && overlapOk && domFrac >= P.edgeMinDomFrac &&
    ratio >= P.edgeMinRoiRatio && ratio <= P.edgeMaxRoiRatio && best.area <= N * P.bubbleMaxPageFrac && best.area >= P.bubbleMinArea;
  const ok = closedOk || edgeOk;
  let reason = null;
  if (!ok) {
    if (!best) reason = 'ROI 内无主底色像素';
    else if (!overlapOk) reason = '底色连通域与 ROI 重叠不足';
    else if (best.area < P.bubbleMinArea) reason = '底色连通域过小';
    else if (best.area > N * P.bubbleMaxPageFrac) reason = '底色连通域过大（整页/大面板）';
    else if (ratio > (best.touchBorder ? P.edgeMaxRoiRatio : P.bubbleMaxRoiMult)) reason = '底色连通域远超 ROI（可能为封面/白底画面）';
    else if (best.touchBorder) reason = domFrac < P.edgeMinDomFrac ? `底色连通域触图像边界且 ROI 底色占比 ${domFrac.toFixed(2)} < ${P.edgeMinDomFrac}（开放背景/封面）` : `底色连通域触图像边界且 S/ROI=${ratio.toFixed(1)} 不在页边气泡范围 [${P.edgeMinRoiRatio}, ${P.edgeMaxRoiRatio}]`;
    else if (ratio < P.closedMinRoiRatio) reason = `闭合底色连通域 ${ratio.toFixed(2)}×ROI < ${P.closedMinRoiRatio}（底色区域小于 ROI，疑似 ROI 含画面/封面元素）`;
    else reason = '未通过气泡背景守卫';
  }
  return { ok, kind: edgeOk ? 'page-edge-bubble' : closedOk ? 'closed-bubble' : null, comps, roiBgPx, best, ratio: +ratio.toFixed(2), domFrac, reason };
}

/** 由背景连通域 S 求气泡内部 F = N − (与图像边界连通的非 S 区域)。仅作为文字搜索的上限（不用于填充）。 */
function bubbleInterior(pixels, W, H) {
  const N = W * H;
  const S = new Uint8Array(N);
  for (const i of pixels) S[i] = 1;
  const outside = new Uint8Array(N);
  const q = new Int32Array(N); let qh = 0, qt = 0;
  const push = (i) => { if (!S[i] && !outside[i]) { outside[i] = 1; q[qt++] = i; } };
  for (let x = 0; x < W; x++) { push(x); push((H - 1) * W + x); }
  for (let y = 0; y < H; y++) { push(y * W); push(y * W + W - 1); }
  while (qh < qt) {
    const i = q[qh++]; const x = i % W;
    if (x > 0) push(i - 1); if (x + 1 < W) push(i + 1); if (i - W >= 0) push(i - W); if (i + W < N) push(i + W);
  }
  const F = new Uint8Array(N); let area = 0;
  for (let i = 0; i < N; i++) if (!outside[i]) { F[i] = 1; area++; }
  return { F, area };
}

// ---------------- 局部背景亮度图 ----------------
function buildLocalBg(image, roiMask, roiBBox, domBg) {
  const { width: W, height: H, data } = image;
  const TS = P.tile; const TW = Math.ceil(W / TS), TH = Math.ceil(H / TS);
  const tLum = new Float32Array(TW * TH).fill(-1);
  const T = TS * TS;
  const Ls = new Float32Array(T);
  for (let ty = 0; ty < TH; ty++) for (let tx = 0; tx < TW; tx++) {
    let n = 0;
    const xa = tx * TS, xb = Math.min(W, xa + TS), ya = ty * TS, yb = Math.min(H, ya + TS);
    for (let y = ya; y < yb; y++) for (let x = xa; x < xb; x++) {
      const i = y * W + x; if (!roiMask[i]) continue;
      const o = i * 4; Ls[n++] = lumOf(data[o], data[o + 1], data[o + 2]);
    }
    if (n < 8) continue;
    const arr = Array.prototype.slice.call(Ls.subarray(0, n)).sort((a, b) => a - b);
    tLum[ty * TW + tx] = arr[Math.min(n - 1, Math.floor(P.tilePctl * (n - 1)))];
  }
  // 每个 tile 取 3x3 邻域内最大局部背景亮度（避免 tile 被粗笔画占满时亮度估计偏低）
  const nbLum = new Float32Array(TW * TH);
  for (let ty = 0; ty < TH; ty++) for (let tx = 0; tx < TW; tx++) {
    let mx = -1;
    for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
      const yy = ty + dy, xx = tx + dx;
      if (yy < 0 || yy >= TH || xx < 0 || xx >= TW) continue;
      const v = tLum[yy * TW + xx]; if (v > mx) mx = v;
    }
    nbLum[ty * TW + tx] = mx > 0 ? mx : domBg.lum;
  }
  const TWW = TW;
  return {
    at(i) {
      const x = i % W, y = (i - x) / W;
      return nbLum[((y / TS) | 0) * TWW + ((x / TS) | 0)];
    },
    nbLum, TW, TH,
  };
}

// ---------------- 连通域 ----------------
function popcount4(v) { return (v & 1) + ((v >> 1) & 1) + ((v >> 2) & 1) + ((v >> 3) & 1); }
/** 细长连通域的「摆动度」：沿主轴每行/列平均横坐标的标准差。直线≈0，波浪线（～～）≈2–4。 */
function wobbleOf(c, W) {
  const { x0, y0, x1, y1 } = c.bbox; const bw = x1 - x0, bh = y1 - y0;
  const vertical = bh >= bw;
  const n = vertical ? bh : bw;
  const sums = new Float32Array(n), cnts = new Uint16Array(n);
  for (const i of c.pixels) {
    const x = i % W; const y = (i - x) / W;
    if (vertical) { const k = y - y0; sums[k] += x - x0; cnts[k]++; }
    else { const k = x - x0; sums[k] += y - y0; cnts[k]++; }
  }
  let mean = 0, m = 0; const means = [];
  for (let k = 0; k < n; k++) if (cnts[k]) { const v = sums[k] / cnts[k]; means.push(v); mean += v; m++; }
  if (m < 2) return 0;
  mean /= m; let v = 0; for (const q of means) v += (q - mean) * (q - mean);
  return Math.sqrt(v / m);
}
function enclosedHole(c, W) {
  const bw = c.bbox.x1 - c.bbox.x0, bh = c.bbox.y1 - c.bbox.y0;
  const n = bw * bh; if (n <= 0) return 0;
  const blocked = new Uint8Array(n);
  for (const i of c.pixels) { const x = i % W; const y = (i - x) / W; blocked[(y - c.bbox.y0) * bw + (x - c.bbox.x0)] = 1; }
  const seen = new Uint8Array(n); const q = new Int32Array(n); let qh = 0, qt = 0;
  const push = (p) => { if (!blocked[p] && !seen[p]) { seen[p] = 1; q[qt++] = p; } };
  for (let x = 0; x < bw; x++) { push(x); push((bh - 1) * bw + x); }
  for (let y = 0; y < bh; y++) { push(y * bw); push(y * bw + bw - 1); }
  while (qh < qt) {
    const p = q[qh++]; const x = p % bw; const y = (p - x) / bw;
    if (x > 0) push(p - 1); if (x + 1 < bw) push(p + 1); if (y > 0) push(p - bw); if (y + 1 < bh) push(p + bw);
  }
  let hole = 0; for (let p = 0; p < n; p++) if (!blocked[p] && !seen[p]) hole++;
  return hole;
}

// ---------------- 主算法 ----------------
function inktrace(image, roi, P) {
  const { width: W, height: H, data } = image; const N = W * H;
  const { mask: roiMask, bbox, area: roiArea } = roi;
  const t0 = now();
  const dom = dominantBg(image, roiMask, roiArea, bbox, P.dominantTol);
  const result = {
    roiBBox: bbox, roiArea, domBg: { r: dom.r, g: dom.g, b: dom.b }, domLum: +dom.lum.toFixed(1), domFrac: +dom.frac.toFixed(3), polygon: !!roi.polygon,
    status: 'skip', reason: '', guardMode: null, timingMs: {},
  };
  if (dom.lum < P.minBgLum) { result.reason = `ROI 主底色偏暗（L=${dom.lum.toFixed(0)} < ${P.minBgLum}；深底白字不支持，安全 skip）`; return { result }; }
  if (dom.frac < P.minBgFrac) { result.reason = `ROI 主底色占比 ${dom.frac.toFixed(2)} < ${P.minBgFrac}（疑似插画/封面/复杂背景，skip）`; return { result }; }

  // 快速墨迹存在性检查（用主底色差）
  let darkInkPx = 0;
  for (let y = bbox.y0; y < bbox.y1; y++) for (let x = bbox.x0; x < bbox.x1; x++) {
    const i = y * W + x; if (!roiMask[i]) continue;
    const o = i * 4; const L = lumOf(data[o], data[o + 1], data[o + 2]);
    if (L < Math.min(DARK_LUM, dom.lum - 55) || Math.max(Math.abs(data[o] - dom.r), Math.abs(data[o + 1] - dom.g), Math.abs(data[o + 2] - dom.b)) >= 90) darkInkPx++;
  }
  result.darkInkPx = darkInkPx;
  if (darkInkPx < 20) { result.reason = 'ROI 内无明显深色墨迹（可能为空框/白字/纯画面），skip'; return { result }; }

  // 闭合背景守卫（只门控）
  let guardMode = null;
  let S = null;
  const tg0 = now();
  if (P.scope === 'roi') {
    guardMode = 'roi-guard';
  } else {
    const g = floodBgGuard(image, roiMask, bbox, roiArea, dom, P.bgTol, dom.frac);
    result.fg = { ok: g.ok, kind: g.kind, comps: g.comps, roiBgPx: g.roiBgPx, area: g.best?.area ?? null, overlap: g.best?.overlap ?? null, touchBorder: g.best?.touchBorder ?? null, ratio: g.ratio, reason: g.ok ? null : g.reason };
    if (g.ok) { guardMode = g.kind === 'page-edge-bubble' ? 'bubble-guard-edge' : 'bubble-guard'; S = g.best.pixels; }
    else if (P.scope === 'auto' && dom.frac >= P.autoMinBgFrac) guardMode = 'roi-guard-fallback';
    else { result.guardMode = 'bubble-guard'; result.reason = '气泡闭合背景守卫拒绝：' + g.reason + `；底色占比=${dom.frac.toFixed(2)}（安全 skip；可用 scope=roi/auto 放宽）`; result.timingMs = { total: +(now() - t0).toFixed(1) }; return { result }; }
  }
  result.guardMode = guardMode;
  // 搜索上限：气泡守卫成功时 F（气泡内部，绝不越过描边）× (ROI 外扩 searchMargin)；
  // 仅用于限定「哪些文字墨迹可以擦」，不用于填充。
  let allowedMask, sbox, allowedArea, searchMode;
  if (S && P.search !== 'roi') {
    const tF = now();
    const F = bubbleInterior(S, W, H);
    const M = P.searchMargin;
    sbox = { x0: Math.max(0, bbox.x0 - M), y0: Math.max(0, bbox.y0 - M), x1: Math.min(W, bbox.x1 + M), y1: Math.min(H, bbox.y1 + M) };
    allowedMask = new Uint8Array(N); allowedArea = 0;
    for (let y = sbox.y0; y < sbox.y1; y++) for (let x = sbox.x0; x < sbox.x1; x++) {
      const i = y * W + x; if (F.F[i]) { allowedMask[i] = 1; allowedArea++; }
    }
    searchMode = `bubbleF∩ROI+${M}px`;
    result.fMs = +(now() - tF).toFixed(1);
    if (allowedArea < 100) { allowedMask = roiMask; sbox = bbox; allowedArea = roiArea; searchMode = 'roi(fallback)'; }
  } else { allowedMask = roiMask; sbox = bbox; allowedArea = roiArea; searchMode = 'roi'; }
  result.searchMode = searchMode; result.searchArea = allowedArea;
  const guardMs = now() - tg0;
  // 搜索域内深色墨迹计数（用于「接受核心占比」守门）
  let allowedDark = 0;
  for (let y = sbox.y0; y < sbox.y1; y++) for (let x = sbox.x0; x < sbox.x1; x++) {
    const i = y * W + x; if (!allowedMask[i]) continue;
    const o = i * 4; const l = lumOf(data[o], data[o + 1], data[o + 2]);
    if (l < Math.min(DARK_LUM, dom.lum - 55) || Math.max(Math.abs(data[o] - dom.r), Math.abs(data[o + 1] - dom.g), Math.abs(data[o + 2] - dom.b)) >= 90) allowedDark++;
  }
  darkInkPx = allowedDark; result.darkInkPx = allowedDark;
  if (allowedDark < 20) { result.reason = '搜索域内无明显深色墨迹，skip'; result.timingMs = { guard: +guardMs.toFixed(1), total: +(now() - t0).toFixed(1) }; return { result }; }

  // 局部背景 + 核心墨迹
  const tb0 = now();
  const localBg = buildLocalBg(image, allowedMask, sbox, dom);
  const L = new Float32Array(N);
  for (let y = sbox.y0; y < sbox.y1; y++) for (let x = sbox.x0; x < sbox.x1; x++) {
    const i = y * W + x; if (!allowedMask[i]) continue;
    const o = i * 4; L[i] = lumOf(data[o], data[o + 1], data[o + 2]);
  }
  // Round19：非均匀背景守卫（网点/彩底/画面上的 A+ 中位填充会留白斑）→ 保守 skip
  {
    let midOutlier = 0, nAllowed = 0;
    for (let y = sbox.y0; y < sbox.y1; y++) for (let x = sbox.x0; x < sbox.x1; x++) {
      const i = y * W + x; if (!allowedMask[i]) continue;
      nAllowed++;
      const l = L[i];
      if (l >= 90 && l <= 230 && localBg.at(i) - l >= 35) midOutlier++;
    }
    const midFrac = nAllowed ? midOutlier / nAllowed : 0;
    result.midOutlierFrac = +midFrac.toFixed(3);
    if (midFrac > P.nonuniformMidFrac) {
      result.reason = `背景不均匀（中间调离群 ${midFrac.toFixed(3)} > ${P.nonuniformMidFrac}；疑似网点/彩底/画面），A+ skip`;
      result.timingMs = { guard: +guardMs.toFixed(1), total: +(now() - t0).toFixed(1) };
      return { result };
    }
  }
  const core = new Uint8Array(N);
  let corePx = 0;
  for (let y = sbox.y0; y < sbox.y1; y++) for (let x = sbox.x0; x < sbox.x1; x++) {
    const i = y * W + x; if (!allowedMask[i]) continue;
    const o = i * 4; const l = L[i];
    const dL = localBg.at(i) - l;
    const dev = Math.max(Math.abs(data[o] - dom.r), Math.abs(data[o + 1] - dom.g), Math.abs(data[o + 2] - dom.b));
    if ((dL >= P.coreContrast && l <= P.coreMaxLum) || (dev >= P.chromaDev && dL >= P.chromaMinDlum && l <= P.coreMaxLum)) { core[i] = 1; corePx++; }
  }
  result.corePx = corePx;
  if (corePx < 20) { result.reason = `局部对比度墨迹核心过少（${corePx}px），skip`; result.timingMs = { guard: +guardMs.toFixed(1), total: +(now() - t0).toFixed(1) }; return { result }; }

  // 连通域
  const onBoundary = buildRoiBoundary(allowedMask, sbox, W, H);
  const compId = new Int32Array(N);
  const q = new Int32Array(N);
  const comps = [];
  for (let y = sbox.y0; y < sbox.y1; y++) for (let x = sbox.x0; x < sbox.x1; x++) {
    const start = y * W + x;
    if (!core[start] || compId[start]) continue;
    const cid = comps.length + 1;
    let qh = 0, qt = 0; q[qt++] = start; compId[start] = cid;
    let minx = x, maxx = x, miny = y, maxy = y, area = 0, boundaryPx = 0, sides = 0, imageBorder = false;
    while (qh < qt) {
      const i = q[qh++]; const px = i % W; const py = (i - px) / W; area++;
      if (px < minx) minx = px; if (px > maxx) maxx = px; if (py < miny) miny = py; if (py > maxy) maxy = py;
      if (onBoundary[i]) {
        boundaryPx++;
        if (px === 0 || !allowedMask[i - 1]) sides |= 1;
        if (px === W - 1 || !allowedMask[i + 1]) sides |= 2;
        if (py === 0 || !allowedMask[i - W]) sides |= 4;
        if (py === H - 1 || !allowedMask[i + W]) sides |= 8;
        if (px === 0 || py === 0 || px === W - 1 || py === H - 1) imageBorder = true;
      }
      for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
        if (!dx && !dy) continue;
        const nx = px + dx, ny = py + dy;
        if (nx < 0 || ny < 0 || nx >= W || ny >= H) continue;
        const n = ny * W + nx;
        if (core[n] && !compId[n]) { compId[n] = cid; q[qt++] = n; }
      }
    }
    const pixels = Array.from(q.subarray(0, qt));
    const bw = maxx - minx + 1, bh = maxy - miny + 1;
    const c = { id: cid, area, bbox: { x0: minx, y0: miny, x1: maxx + 1, y1: maxy + 1 }, bw, bh, maxDim: Math.max(bw, bh), minDim: Math.min(bw, bh), elong: +(Math.max(bw, bh) / Math.max(1, Math.min(bw, bh))).toFixed(2), fillRatio: +(area / (bw * bh)).toFixed(3), boundaryPx, sides: popcount4(sides), imageBorder, pixels };
    const reasons = [];
    if (c.imageBorder) reasons.push('image-border');
    const areaCap = Math.max(P.maxCompArea, P.maxCompAreaFrac * allowedArea);
    if (area < P.minCompArea) reasons.push('too-small');
    if (area > areaCap) reasons.push('too-big');
    if (c.maxDim > P.maxCompDim) reasons.push('long-line');
    // 在气泡内部（F 模式）里，气泡描边已被排除；允许 ≤44px 的直笔画（如「言」的顶横、长音符），
    // ROI 模式仍用更保守的 30px，避免把框内画面直线当文字。
    if (c.elong > P.longElong && c.maxDim > (searchMode !== 'roi' ? 44 : P.longMinDim)) reasons.push('elongated');
    if ((area >= P.solidMinArea && c.fillRatio >= P.solidFill) || (area >= 1200 && c.fillRatio >= 0.65)) reasons.push('solid-block');
    if (boundaryPx > 0) {
      if (c.sides >= 2) reasons.push('boundary-multi-side');
      else if (c.maxDim > P.boundaryMaxDim || area > P.boundaryMaxArea || boundaryPx > P.boundaryMaxBndPx) reasons.push('boundary-long');
      else if (area < P.boundaryMinArea || c.elong > P.boundaryMaxElong) reasons.push('boundary-small');
    }
    if (!reasons.length && c.maxDim >= P.ringMaxDim) {
      const hole = enclosedHole(c, W);
      c.holeArea = hole; c.holeFrac = +(hole / (bw * bh)).toFixed(3);
      if (hole >= P.ringHoleFrac * bw * bh) reasons.push('ring-outline');
    }
    // 长音符「～～」/波折号：细长、在气泡内部、不触边界、面积小且中线明显摆动 → 视为文字，
    // 不被 elongated 规则误杀；直线（描边/速度线）摆动度低，仍拒绝。
    if (reasons.length && reasons.every((r) => r === 'elongated') && searchMode !== 'roi' &&
        c.maxDim <= 72 && area <= 700 && c.elong <= 12 && boundaryPx === 0 && c.maxDim >= 18) {
      const wob = wobbleOf(c, W);
      c.wobble = +wob.toFixed(2);
      if (wob >= 1.6) { reasons.length = 0; c.wavyAccepted = true; }
    }
    // Round19：文本框外扩 pad 外的连通域不得当字形擦（保护爆炸框/断口线段/泡内装饰）
    if (c.bbox.x0 < bbox.x0 - P.roiContainPad || c.bbox.y0 < bbox.y0 - P.roiContainPad ||
        c.bbox.x1 > bbox.x1 + P.roiContainPad || c.bbox.y1 > bbox.y1 + P.roiContainPad) {
      reasons.push('outside-roi');
    }
    c.accepted = reasons.length === 0;
    c.reasons = reasons;
    comps.push(c);
  }
  // ---- A+ stroke rescue: long vertical dash / long wave, only inside bubble F, only near accepted glyphs ----
  if (P.strokeRescue && searchMode !== 'roi') {
    const baseAccepted = comps.filter((c) => c.accepted);
    const allowed = new Set(['long-line', 'elongated', 'solid-block']);
    for (const c of comps) {
      if (c.accepted) continue;
      if (c.imageBorder || c.boundaryPx !== 0 || c.sides !== 0) continue;
      if (!c.reasons.length || !c.reasons.every((r) => allowed.has(r))) continue;
      if (c.maxDim < P.strokeMinDim || c.maxDim > P.strokeMaxDim || c.area > P.strokeMaxArea) continue;
      if (c.minDim > P.strokeMaxThick) continue;
      const thick = c.area / c.maxDim;
      const wob = wobbleOf(c, W);
      const isDash = c.fillRatio >= 0.80 && c.elong >= 6 && thick <= P.strokeMaxThick && wob <= 1.2;
      const isWave = wob >= 1.6 && c.elong >= 3.5 && c.maxDim <= P.strokeWaveMaxDim && c.area <= P.strokeWaveMaxArea && c.fillRatio < 0.75;
      if (!isDash && !isWave) continue;
      let near = false;
      for (const g of baseAccepted) {
        const gx = Math.max(0, Math.max(g.bbox.x0 - c.bbox.x1, c.bbox.x0 - g.bbox.x1));
        const gy = Math.max(0, Math.max(g.bbox.y0 - c.bbox.y1, c.bbox.y0 - g.bbox.y1));
        if (gx <= P.strokeNearGap && gy <= P.strokeNearGap) { near = true; break; }
      }
      if (!near) continue;
      c.accepted = true; c.reasons = []; c.wobble = +wob.toFixed(2);
      c.wavyAccepted = isWave; c.dashAccepted = isDash; c.strokeRescue = isDash ? 'dash' : 'wave';
    }
  }
  const accepted = comps.filter((c) => c.accepted);
  const rejected = comps.filter((c) => !c.accepted);
  result.components = { total: comps.length, accepted: accepted.length, rejected: rejected.length, wavyAccepted: accepted.filter((c) => c.wavyAccepted).length, dashAccepted: accepted.filter((c) => c.dashAccepted).length, strokeRescued: accepted.filter((c) => c.strokeRescue).map((c) => ({ id: c.id, kind: c.strokeRescue, area: c.area, bbox: c.bbox, maxDim: c.maxDim, wobble: c.wobble })), acceptedDefs: accepted.map((c) => ({ id: c.id, area: c.area, bbox: c.bbox, maxDim: c.maxDim, elong: c.elong, boundaryPx: c.boundaryPx, wavy: !!c.wavyAccepted, dash: !!c.dashAccepted, wobble: c.wobble })), rejectedDefs: rejected.map((c) => ({ id: c.id, area: c.area, bbox: c.bbox, maxDim: c.maxDim, elong: c.elong, fillRatio: c.fillRatio, boundaryPx: c.boundaryPx, sides: c.sides, reasons: c.reasons, wobble: c.wobble })) };
  const acceptedCorePx = accepted.reduce((s, c) => s + c.area, 0);
  result.acceptedCorePx = acceptedCorePx;
  if (!accepted.length) {
    result.reason = `无合格字形连通域（墨迹 ${corePx}px，连通域 ${comps.length} 个全部被拒：${[...new Set(rejected.flatMap((c) => c.reasons))].join('/') || '-'}），skip`;
    result.timingMs = { guard: +guardMs.toFixed(1), detect: +(now() - tb0).toFixed(1), total: +(now() - t0).toFixed(1) };
    return { result };
  }
  if (acceptedCorePx < 0.22 * darkInkPx) {
    result.reason = `被接受字形核心 ${acceptedCorePx}px 仅占搜索域深色墨迹 ${darkInkPx}px 的 ${(100 * acceptedCorePx / darkInkPx).toFixed(0)}% < 22%（其余像描边/黑块/大字/画稿，疑似封面或标题页，skip）`;
    result.timingMs = { guard: +guardMs.toFixed(1), detect: +(now() - tb0).toFixed(1), total: +(now() - t0).toFixed(1) };
    return { result };
  }

  // 保护被拒绝的结构性连通域（描边/黑块/长线/环）；过小噪点不保护，允许被邻域字形 AA 生长吸收
  const protectedMask = new Uint8Array(N);
  for (const c of rejected) if (!(c.reasons.length === 1 && c.reasons[0] === 'too-small')) for (const i of c.pixels) protectedMask[i] = 1;

  // 抗锯齿滞后生长
  const mask = new Uint8Array(N);
  let frontier = new Int32Array(accepted.reduce((s, c) => s + c.area, 0));
  let flen = 0;
  for (const c of accepted) for (const i of c.pixels) { mask[i] = 1; frontier[flen++] = i; }
  for (let step = 0; step < P.aaMaxDist; step++) {
    const next = [];
    for (let k = 0; k < flen; k++) {
      const i = frontier[k]; const px = i % W; const py = (i - px) / W;
      for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
        if (!dx && !dy) continue;
        const nx = px + dx, ny = py + dy;
        if (nx < 0 || ny < 0 || nx >= W || ny >= H) continue;
        const n = ny * W + nx;
        if (!allowedMask[n] || mask[n] || protectedMask[n]) continue;
        const o = n * 4; const l = lumOf(data[o], data[o + 1], data[o + 2]);
        const dL = localBg.at(n) - l;
        if (dL >= P.aaContrast && dL >= P.aaMinDlum) { mask[n] = 1; next.push(n); }
      }
    }
    frontier = next; flen = next.length;
    if (!flen) break;
  }
  let maskPx = 0;
  for (let i = 0; i < N; i++) if (mask[i]) maskPx++;
  result.maskPx = maskPx;
  result.maskFracRoi = +(maskPx / Math.max(1, roiArea)).toFixed(4);
  result.maskFracSearch = +(maskPx / Math.max(1, allowedArea)).toFixed(4);
  if (maskPx === 0) { result.reason = '抗锯齿生长后 mask 为空，skip'; result.timingMs = { guard: +guardMs.toFixed(1), detect: +(now() - tb0).toFixed(1), total: +(now() - t0).toFixed(1) }; return { result }; }
  if (maskPx > P.maxEraseFrac * allowedArea) {
    result.reason = `擦除面积 ${maskPx}px 占搜索域 ${(100 * maskPx / allowedArea).toFixed(1)}% > ${(100 * P.maxEraseFrac).toFixed(0)}%（疑似画稿/异常），skip`;
    result.timingMs = { guard: +guardMs.toFixed(1), detect: +(now() - tb0).toFixed(1), total: +(now() - t0).toFixed(1) };
    return { result };
  }

  // 填充
  const tf0 = now();
  const fill = new Uint8Array(maskPx * 3);
  const fillColor = { r: dom.r, g: dom.g, b: dom.b };
  if (P.fillMode === 'dominant') {
    for (let k = 0; k < maskPx; k++) { fill[k * 3] = dom.r; fill[k * 3 + 1] = dom.g; fill[k * 3 + 2] = dom.b; }
  } else if (P.fillMode === 'white') {
    for (let k = 0; k < maskPx; k++) { fill[k * 3] = 255; fill[k * 3 + 1] = 255; fill[k * 3 + 2] = 255; }
  } else {
    const clean = new Uint8Array(N);
    for (let y = sbox.y0; y < sbox.y1; y++) for (let x = sbox.x0; x < sbox.x1; x++) {
      const i = y * W + x; if (!allowedMask[i] || mask[i] || protectedMask[i]) continue;
      if (Math.abs(localBg.at(i) - L[i]) <= P.fillCleanTol) clean[i] = 1;
    }
    const maskList = []; for (let i = 0; i < N; i++) if (mask[i]) maskList.push(i);
    if (P.fillMode === 'nearest') {
      // 多源 BFS：从干净背景像素向 ROI 内扩散，mask 像素取最近干净像素色（保留局部底色/网点）
      const own = new Uint8Array(N); const cq = new Int32Array(N); let ch = 0, ct = 0;
      for (let y = sbox.y0; y < sbox.y1; y++) for (let x = sbox.x0; x < sbox.x1; x++) {
        const i = y * W + x; if (clean[i]) { own[i] = 1; cq[ct++] = i; }
      }
      while (ch < ct) {
        const i = cq[ch++]; const px = i % W; const py = (i - px) / W;
        for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
          if (!dx && !dy) continue;
          const nx = px + dx, ny = py + dy; if (nx < sbox.x0 || nx >= sbox.x1 || ny < sbox.y0 || ny >= sbox.y1) continue;
          const n = ny * W + nx; if (!allowedMask[n] || own[n]) continue;
          own[n] = 1; cq[ct++] = n;
        }
      }
      // 沿 BFS 生成顺序回溯最近干净色太麻烦：直接在 clean 像素上做距离场不可行；改为对每个 mask 像素由近到远查找 clean（半径 ≤ fillRadius*3）
      let k = 0;
      for (const i of maskList) {
        const px = i % W; const py = (i - px) / W; let found = null;
        for (let r = 1; r <= P.fillRadius * 3 + 2 && !found; r += (r < 3 ? 1 : 2)) {
          let bestD = 1e9;
          for (let dy = -r; dy <= r; dy++) for (let dx = -r; dx <= r; dx++) {
            if (Math.max(Math.abs(dx), Math.abs(dy)) !== r) continue;
            const nx = px + dx, ny = py + dy; if (nx < 0 || ny < 0 || nx >= W || ny >= H) continue;
            const n = ny * W + nx; if (!clean[n]) continue;
            const d = dx * dx + dy * dy; if (d < bestD) { bestD = d; found = n; }
          }
        }
        if (found !== null) { const o = found * 4; fill[k * 3] = data[o]; fill[k * 3 + 1] = data[o + 1]; fill[k * 3 + 2] = data[o + 2]; }
        else { fill[k * 3] = dom.r; fill[k * 3 + 1] = dom.g; fill[k * 3 + 2] = dom.b; }
        k++;
      }
    } else {
      // median：mask 像素周围 fillRadius 内干净背景像素的逐通道中位数；不足则扩大半径；再不足回落主底色
      const win = (2 * P.fillRadius + 1) * (2 * P.fillRadius + 1);
      const rs = new Float32Array(win), gs = new Float32Array(win), bs = new Float32Array(win);
      let k = 0;
      for (const i of maskList) {
        const px = i % W; const py = (i - px) / W;
        let r = P.fillRadius, cnt = 0, rr = 0, gg = 0, bb = 0;
        for (let pass = 0; pass < 2 && cnt < P.fillMinClean; pass++) {
          if (pass === 1) r = P.fillRadius * 2;
          cnt = 0;
          for (let dy = -r; dy <= r; dy++) {
            const ny = py + dy; if (ny < 0 || ny >= H) continue;
            for (let dx = -r; dx <= r; dx++) {
              const nx = px + dx; if (nx < 0 || nx >= W) continue;
              const n = ny * W + nx; if (!clean[n]) continue;
              const o = n * 4; rs[cnt] = data[o]; gs[cnt] = data[o + 1]; bs[cnt] = data[o + 2]; cnt++;
            }
          }
        }
        if (cnt >= P.fillMinClean) {
          const a = Array.prototype.slice.call(rs.subarray(0, cnt)).sort((x, y) => x - y);
          const b = Array.prototype.slice.call(gs.subarray(0, cnt)).sort((x, y) => x - y);
          const c = Array.prototype.slice.call(bs.subarray(0, cnt)).sort((x, y) => x - y);
          const mid = cnt >> 1;
          fill[k * 3] = Math.round(cnt & 1 ? a[mid] : (a[mid - 1] + a[mid]) / 2);
          fill[k * 3 + 1] = Math.round(cnt & 1 ? b[mid] : (b[mid - 1] + b[mid]) / 2);
          fill[k * 3 + 2] = Math.round(cnt & 1 ? c[mid] : (c[mid - 1] + c[mid]) / 2);
        } else {
          fill[k * 3] = dom.r; fill[k * 3 + 1] = dom.g; fill[k * 3 + 2] = dom.b;
        }
        k++;
      }
    }
    result.fillCleanPx = (() => { let c = 0; for (let y = sbox.y0; y < sbox.y1; y++) for (let x = sbox.x0; x < sbox.x1; x++) { const i = y * W + x; if (clean[i]) c++; } return c; })();
  }
  result.fillMode = P.fillMode;
  result.fill = fillColor;

  // 合成
  const out = new Uint8ClampedArray(data);
  const layer = new Uint8ClampedArray(N * 4);
  let k = 0;
  for (let i = 0; i < N; i++) {
    if (!mask[i]) continue;
    const o = i * 4;
    out[o] = fill[k * 3]; out[o + 1] = fill[k * 3 + 1]; out[o + 2] = fill[k * 3 + 2]; out[o + 3] = 255;
    layer[o] = fill[k * 3]; layer[o + 1] = fill[k * 3 + 1]; layer[o + 2] = fill[k * 3 + 2]; layer[o + 3] = 255;
    k++;
  }
  result.status = 'ok';
  result.timingMs = { guard: +guardMs.toFixed(1), detect: +(now() - tb0).toFixed(1), fill: +(now() - tf0).toFixed(1), total: +(now() - t0).toFixed(1) };
  return { result, mask, out, layer, fillInfo: { mode: P.fillMode } };
}


P = { ...INK_DEFAULTS };
export { inktrace, buildRoi, lumOf, wobbleOf, enclosedHole, countMask };
