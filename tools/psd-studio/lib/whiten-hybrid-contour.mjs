/**
 * whiten-hybrid-contour.mjs — ContourDomain (B) + B+（B-edge 开口/巨大/连体泡局部域、stroke rescue、结构洞修正），纯内存实现。
 * 来源：hybrid 轮廓研发原型（与早期 contour POC 同源）。
 * 只在 whiten-hybrid.mjs 中由 hybrid 路径调用；Safe 模式不引用本文件。
 * 默认 strokeRescue:0 / edgeEnabled:0 = 基线 B；hybrid 用 {strokeRescue:1, edgeEnabled:1}。
 */
export const CONTOUR_DEFAULTS = {
  bgPercentile: 0.80, minRoiBrightFrac: 0.30, minRoiInkPx: 12, bgLikeLumDelta: 55, bgLikeChroma: 60,
  darkDelta: 85, cutMin: 55, cutMax: 130, gapClose: 1,
  minDomainArea: 900, maxDomainPageFrac: 0.12, maxDomainRoiRatio: 80,
  minOverlapRoiFrac: 0.30, minOverlapBgFrac: 0.45, minBgLikeFrac: 0.62, minRingStrong: 0.45, minRingThick: 0.55,
  ringStrongRatio: 0.85, minConvexity: 0.35,
  holeCropMargin: 14, glyphMaxAreaAbs: 2600, glyphMaxAreaFrac: 0.06, glyphMaxDim: 140,
  structuralDarkFrac: 0.72, structuralMinArea: 1400, structuralAreaCap: 9000, structuralDimCap: 170,
  shrink: 2, inkHalo: 2,
  // ---- B+ extensions (off for baseline run) ----
  strokeRescue: 0,          // 1 = rescue long thin text strokes (vertical dash / wave) from structural
  strokeMaxDim: 220,
  strokeMaxArea: 2800,
  strokeMaxThick: 16,
  strokeNearGap: 26,
  strokeMinDarkFrac: 0.65,
  // ---- B-Edge local open-domain path (off for baseline run) ----
  edgeEnabled: 0,
  edgeWindowMargin: 28,
  edgeBgLumDelta: 26,
  edgeBgChroma: 26,
  edgeMinOverlapRoiFrac: 0.50,
  edgeMinSArea: 1200,
  edgeMaxSArea: 420000,
  edgeGlyphPad: 6,
  edgeMaxGlyphAreaFracOfRoi: 0.35,
  edgeMaxGlyphDim: 150,
  edgeMargins: [48, 96, 160, 224, 320],
  edgeMinRoiBgFrac: 0.55,
  edgeMinRingStrong: 0.42,
  edgeMinDarkFrac: 0.55,
  edgeMaxWindowCutFrac: 0.18,
  edgeMinGlyphHoleArea: 10,
  edgeMaxChromaFrac: 0.12,
  // ---- N non-bubble flat-bg text-only (off for baseline run) ----
  nEnabled: 0,
  nMaxNonBgFrac: 0.10,
  nMaxInkFrac: 0.35,
};
export let P = { ...CONTOUR_DEFAULTS };
export function setContourParams(o = {}) { P = { ...CONTOUR_DEFAULTS, ...o }; return P; }
export function getContourParams() { return P; }

// ---------------- 基础 ----------------
const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);
const lumOf = (d, o) => 0.299 * d[o] + 0.587 * d[o + 1] + 0.114 * d[o + 2];
const countMask = (m) => { let n = 0; for (let i = 0; i < m.length; i++) if (m[i]) n++; return n; };

// ---------------- 连通域 / 形态学 ----------------
function labelComps(mask, W, H) {
  const N = W * H; const labels = new Int32Array(N); const comps = []; const q = new Int32Array(N);
  let cid = 0;
  for (let start = 0; start < N; start++) {
    if (!mask[start] || labels[start]) continue;
    cid++; let qh = 0, qt = 0; q[qt++] = start; labels[start] = cid;
    let area = 0, minx = W, miny = H, maxx = -1, maxy = -1, touch = false;
    while (qh < qt) {
      const i = q[qh++]; const x = i % W, y = (i - x) / W; area++;
      if (x === 0 || y === 0 || x === W - 1 || y === H - 1) touch = true;
      if (x < minx) minx = x; if (x > maxx) maxx = x; if (y < miny) miny = y; if (y > maxy) maxy = y;
      if (x > 0) { const n = i - 1; if (mask[n] && !labels[n]) { labels[n] = cid; q[qt++] = n; } }
      if (x + 1 < W) { const n = i + 1; if (mask[n] && !labels[n]) { labels[n] = cid; q[qt++] = n; } }
      if (y > 0) { const n = i - W; if (mask[n] && !labels[n]) { labels[n] = cid; q[qt++] = n; } }
      if (y + 1 < H) { const n = i + W; if (mask[n] && !labels[n]) { labels[n] = cid; q[qt++] = n; } }
    }
    comps.push({ id: cid, area, bbox: { x0: minx, y0: miny, x1: maxx + 1, y1: maxy + 1 }, touchBorder: touch });
  }
  return { labels, comps };
}
function dilateMask(mask, W, H, steps) {
  let cur = mask;
  for (let s = 0; s < steps; s++) {
    const next = new Uint8Array(cur);
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const i = y * W + x; if (!cur[i]) continue;
      if (x > 0 && !next[i - 1]) next[i - 1] = 1;
      if (x + 1 < W && !next[i + 1]) next[i + 1] = 1;
      if (y > 0 && !next[i - W]) next[i - W] = 1;
      if (y + 1 < H && !next[i + W]) next[i + W] = 1;
    }
    cur = next;
  }
  return cur;
}
function erodeMask(mask, W, H, steps) {
  let cur = mask;
  for (let s = 0; s < steps; s++) {
    const next = new Uint8Array(cur.length);
    for (let y = 1; y < H - 1; y++) for (let x = 1; x < W - 1; x++) {
      const i = y * W + x;
      if (cur[i] && cur[i - 1] && cur[i + 1] && cur[i - W] && cur[i + W]) next[i] = 1;
    }
    cur = next;
  }
  return cur;
}

// ---------------- ROI / 背景估计 ----------------
function buildRoi(W, H, vertices, expandPx = 0) {
  let v = vertices || [];
  if (v.length && Array.isArray(v[0])) v = v.flat();
  v = v.slice(0, v.length - (v.length % 2));
  if (v.length < 4) return null;
  const xs = []; const ys = [];
  for (let i = 0; i < v.length; i += 2) { xs.push(v[i] * W); ys.push(v[i + 1] * H); }
  const x0 = clamp(Math.floor(Math.min(...xs)) - expandPx, 0, W);
  const y0 = clamp(Math.floor(Math.min(...ys)) - expandPx, 0, H);
  const x1 = clamp(Math.ceil(Math.max(...xs)) + expandPx, 0, W);
  const y1 = clamp(Math.ceil(Math.max(...ys)) + expandPx, 0, H);
  if (x1 - x0 < 2 || y1 - y0 < 2) return null;
  const mask = new Uint8Array(W * H);
  for (let y = y0; y < y1; y++) mask.fill(1, y * W + x0, y * W + x1);
  return { mask, area: (x1 - x0) * (y1 - y0), bbox: { x0, y0, x1, y1 }, expandPx };
}

function percentiles(hist, n, qs) {
  const out = {}; let acc = 0, qi = 0;
  const targets = qs.map((q) => q * n);
  for (let v = 0; v < 256 && qi < qs.length; v++) {
    acc += hist[v];
    while (qi < qs.length && acc >= targets[qi]) { out[qs[qi]] = v; qi++; }
  }
  for (const q of qs) if (out[q] === undefined) out[q] = 255;
  return out;
}

function estimateBg(image, lum, roi) {
  const { width: W } = image;
  const hist = new Int32Array(256); let n = 0;
  for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
    const i = y * W + x; if (!roi.mask[i]) continue;
    hist[lum[i]]++; n++;
  }
  if (!n) return null;
  const pct = percentiles(hist, n, [0.5, 0.8]);
  const q = pct[0.8];
  // 取 [q-18, 255] 的亮像素估计中位色
  const hr = new Int32Array(256), hg = new Int32Array(256), hb = new Int32Array(256); let bn = 0;
  for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
    const i = y * W + x; if (!roi.mask[i]) continue;
    if (lum[i] < q - 18) continue;
    const o = i * 4; hr[image.data[o]]++; hg[image.data[o + 1]]++; hb[image.data[o + 2]]++; bn++;
  }
  const med = (h) => { let a = 0; for (let v = 0; v < 256; v++) { a += h[v]; if (a >= bn / 2) return v; } return 255; };
  const bg = { r: med(hr), g: med(hg), b: med(hb) };
  bg.lum = Math.round(lumOf([bg.r, bg.g, bg.b], 0));
  // ROI 内亮背景占比 & 暗墨像素
  let bright = 0, ink = 0;
  for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
    const i = y * W + x; if (!roi.mask[i]) continue;
    const L = lum[i];
    if (Math.abs(L - bg.lum) <= P.bgLikeLumDelta && Math.max(Math.abs(image.data[i * 4] - bg.r), Math.abs(image.data[i * 4 + 1] - bg.g), Math.abs(image.data[i * 4 + 2] - bg.b)) <= P.bgLikeChroma) bright++;
    if (L < bg.lum - 55) ink++;
  }
  const brightFrac = +(bright / n).toFixed(3);
  const cut = clamp(Math.round(bg.lum - P.darkDelta), P.cutMin, P.cutMax);
  return { bg, bgLum: bg.lum, q80: q, brightFrac, roiInk: ink, cut, n };
}

// ---------------- barrier 缓存 ----------------
function getBarrier(page, cut, gap) {
  const key = `${cut}|${gap}`;
  if (page.cache.barriers.has(key)) return page.cache.barriers.get(key);
  const { width: W, height: H } = page.image; const N = W * H;
  let B = new Uint8Array(N);
  for (let i = 0; i < N; i++) if (page.lum[i] < cut) B[i] = 1;
  if (gap > 0) { B = dilateMask(B, W, H, gap); B = erodeMask(B, W, H, gap); }
  const nonB = new Uint8Array(N);
  for (let i = 0; i < N; i++) nonB[i] = B[i] ? 0 : 1;
  const lab = labelComps(nonB, W, H);
  const bar = { key, cut, gap, B, labels: lab.labels, comps: lab.comps };
  page.cache.barriers.set(key, bar);
  return bar;
}

// ---------------- 封闭域选择（ROI 仅提示） ----------------
const DIRS = [[-1, 0], [1, 0], [0, -1], [0, 1]];
function evalCandidate(page, bar, id, overlap, roi, est, roiNonBarrier) {
  const { width: W, height: H } = page.image; const N = W * H; const lum = page.lum; const { bg, bgLum, cut } = est;
  const comp = bar.comps[id - 1]; const fails = [];
  const area = comp.area; const b = comp.bbox;
  if (comp.touchBorder) fails.push('touch-border');
  if (area < P.minDomainArea) fails.push('area<min');
  if (area > N * P.maxDomainPageFrac) fails.push('area>page12%');
  if (area > roi.area * P.maxDomainRoiRatio) fails.push('area>80xROI');
  const overlapRoiFrac = +(overlap / roi.area).toFixed(3);
  const overlapBgFrac = +(overlap / Math.max(1, roiNonBarrier)).toFixed(3);
  if (overlapRoiFrac < P.minOverlapRoiFrac) fails.push(`overlapROI=${overlapRoiFrac}<${P.minOverlapRoiFrac}`);
  if (overlapBgFrac < P.minOverlapBgFrac) fails.push(`overlapBg=${overlapBgFrac}<${P.minOverlapBgFrac}`);
  const ev = {
    id, area, bbox: b, overlapROI: overlap, overlapRoiFrac, overlapBgFrac,
    touchBorder: comp.touchBorder, fails,
  };
  if (fails.length) return ev;

  // 重指标：背景纯度、环带描边强度/厚度、凸度
  let bgLike = 0, ringEdges = 0, ringStrong = 0, ringThick = 0;
  for (let y = b.y0; y < b.y1; y++) for (let x = b.x0; x < b.x1; x++) {
    const i = y * W + x; if (bar.labels[i] !== id) continue;
    if (Math.abs(lum[i] - bgLum) <= P.bgLikeLumDelta &&
      Math.max(Math.abs(page.image.data[i * 4] - bg.r), Math.abs(page.image.data[i * 4 + 1] - bg.g), Math.abs(page.image.data[i * 4 + 2] - bg.b)) <= P.bgLikeChroma) bgLike++;
    for (const [dx, dy] of DIRS) {
      const nx = x + dx, ny = y + dy;
      if (nx < 0 || ny < 0 || nx >= W || ny >= H) continue;
      const n = ny * W + nx;
      if (bar.labels[n] === id) continue;
      ringEdges++;
      if (lum[n] < cut * P.ringStrongRatio) ringStrong++;
      let dark = 0;
      for (let d = 1; d <= 3; d++) {
        const px = x + dx * d, py = y + dy * d;
        if (px < 0 || py < 0 || px >= W || py >= H) continue;
        const pi = py * W + px;
        if (lum[pi] < cut) dark++;
      }
      if (dark >= 2) ringThick++;
    }
  }
  ev.bgLikeFrac = +(bgLike / area).toFixed(3);
  ev.ringStrongFrac = +(ringStrong / Math.max(1, ringEdges)).toFixed(3);
  ev.ringThickFrac = +(ringThick / Math.max(1, ringEdges)).toFixed(3);
  ev.convexity = +((b.x1 - b.x0) * (b.y1 - b.y0) ? area / ((b.x1 - b.x0) * (b.y1 - b.y0)) : 0).toFixed(3);
  if (ev.bgLikeFrac < P.minBgLikeFrac) fails.push(`bgLike=${ev.bgLikeFrac}<${P.minBgLikeFrac}`);
  if (ev.ringStrongFrac < P.minRingStrong) fails.push(`ringStrong=${ev.ringStrongFrac}<${P.minRingStrong}`);
  if (ev.ringThickFrac < P.minRingThick) fails.push(`ringThick=${ev.ringThickFrac}<${P.minRingThick}`);
  if (ev.convexity < P.minConvexity) fails.push(`convexity=${ev.convexity}<${P.minConvexity}`);
  ev.pass = fails.length === 0;
  return ev;
}

function chooseDomain(page, roi, label) {
  const { width: W, height: H } = page.image;
  const est = estimateBg(page.image, page.lum, roi);
  if (!est) return { ok: false, reason: 'empty-roi', roi };
  const dbg = { bg: est.bg, bgLum: est.bgLum, q80: est.q80, brightFrac: est.brightFrac, roiInk: est.roiInk, cut: est.cut };
  if (est.brightFrac < P.minRoiBrightFrac) return { ok: false, reason: `ROI 亮背景占比 ${est.brightFrac}<${P.minRoiBrightFrac}（疑似非气泡/画面上白字）`, ...dbg };
  if (est.roiInk < P.minRoiInkPx) return { ok: false, reason: `ROI 暗墨 ${est.roiInk}px<${P.minRoiInkPx}（无字/纯白字）`, ...dbg };
  const bar = getBarrier(page, est.cut, P.gapClose);
  // ROI 内非 barrier 像素按连通域计数
  const counts = new Map(); let roiNonBarrier = 0;
  for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
    const i = y * W + x; if (!roi.mask[i]) continue;
    if (bar.B[i]) continue;
    roiNonBarrier++;
    const id = bar.labels[i];
    if (id > 0) counts.set(id, (counts.get(id) || 0) + 1);
  }
  dbg.roiNonBarrier = roiNonBarrier;
  dbg.compCount = counts.size;
  const evals = [];
  for (const [id, overlap] of counts) evals.push(evalCandidate(page, bar, id, overlap, roi, est, roiNonBarrier));
  evals.sort((a, b) => (b.pass ? 1 : 0) - (a.pass ? 1 : 0) || b.overlapROI - a.overlapROI || (b.ringStrongFrac || 0) - (a.ringStrongFrac || 0));
  dbg.candidates = evals.slice(0, 6).map((e) => ({
    id: e.id, area: e.area, overlapROI: e.overlapROI, overlapRoiFrac: e.overlapRoiFrac, overlapBgFrac: e.overlapBgFrac,
    touchBorder: e.touchBorder, bgLikeFrac: e.bgLikeFrac, ringStrongFrac: e.ringStrongFrac, ringThickFrac: e.ringThickFrac,
    convexity: e.convexity, bbox: e.bbox, fails: e.fails,
  }));
  const best = evals.find((e) => e.pass);
  if (!best) {
    const top = evals[0];
    return { ok: false, reason: `无合格封闭域（候选 ${evals.length}；最佳 fails: ${top ? top.fails.join(';') : 'none'}）`, ...dbg };
  }
  return { ok: true, barrierKey: bar.key, cut: est.cut, compId: best.id, ev: best, est, ...dbg };
}

// ---------------- 域内 mask 构建 ----------------
function buildGroup(page, barrierKey, compId, options = {}) {
  // Round19: options.roiBoxes 可把「字形洞」限制在文本框（+pad）内；框线/装饰/断口碎片在框外 → 保护。
  // roiBoxes 为像素坐标 [{x0,y0,x1,y1}]；未提供时保持旧行为（全部域内洞按 glyph 处理）。
  const roiBoxes = Array.isArray(options.roiBoxes) && options.roiBoxes.length ? options.roiBoxes : null;
  const roiPad = Number.isFinite(Number(options.roiPad)) ? Number(options.roiPad) : 12;
  const roiSig = roiBoxes ? roiBoxes.map((b) => `${Math.round(b.x0)},${Math.round(b.y0)},${Math.round(b.x1)},${Math.round(b.y1)}`).join(';') : '';
  const gkey = roiSig ? `${barrierKey}#${compId}#r:${roiSig}#${roiPad}` : `${barrierKey}#${compId}`;
  if (page.cache.groups.has(gkey)) return page.cache.groups.get(gkey);
  const { width: W, height: H } = page.image; const N = W * H; const lum = page.lum;
  const bar = page.cache.barriers.get(barrierKey);
  const comp = bar.comps[compId - 1]; const cut = bar.cut;
  // 背景色/亮度：直接用该 barrier 对应的背景统计（由首个映射到该域的 ROI 记录）
  const bst = page.cache.bgByBarrier.get(barrierKey);
  const bg = bst.bg, bgLum = bst.bgLum;

  const margin = P.holeCropMargin;
  const x0 = Math.max(0, comp.bbox.x0 - margin), y0 = Math.max(0, comp.bbox.y0 - margin);
  const x1 = Math.min(W, comp.bbox.x1 + margin), y1 = Math.min(H, comp.bbox.y1 + margin);
  const w = x1 - x0, h = y1 - y0;

  // 局部 S + 补集连通域
  const sLoc = new Uint8Array(w * h); const compLoc = new Uint8Array(w * h);
  const globalLabels = bar.labels;
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const gi = (y + y0) * W + (x + x0); const li = y * w + x;
    const isS = globalLabels[gi] === compId;
    if (isS) sLoc[li] = 1; else compLoc[li] = 1;
  }
  const loc = labelComps(compLoc, w, h);
  const holes = [];
  for (const c of loc.comps) {
    if (c.touchBorder) continue;
    // 统计洞的暗像素占比
    let darkPx = 0, px = 0;
    for (let y = c.bbox.y0; y < c.bbox.y1; y++) for (let x = c.bbox.x0; x < c.bbox.x1; x++) {
      const li = y * w + x; if (loc.labels[li] !== c.id) continue;
      px++; const gi = (y + y0) * W + (x + x0); if (lum[gi] < cut) darkPx++;
    }
    const darkFrac = +(darkPx / Math.max(1, px)).toFixed(3);
    const bw = c.bbox.x1 - c.bbox.x0, bh = c.bbox.y1 - c.bbox.y0;
    const maxDim = Math.max(bw, bh);
    const sArea = comp.area;
    const structural = (darkFrac >= P.structuralDarkFrac && c.area >= P.structuralMinArea) || c.area >= P.structuralAreaCap || maxDim >= P.structuralDimCap;
    const tooBigForGlyph = c.area > Math.min(P.glyphMaxAreaAbs, Math.max(900, sArea * P.glyphMaxAreaFrac)) || maxDim > P.glyphMaxDim;
    const kind = structural ? 'structural' : (tooBigForGlyph ? 'large-text?' : 'glyph');
    // Round19：域内洞必须完整落在某个文本框 + pad 内才允许当字形洞；否则视为框线/画面/装饰（保护）。
    const gx0 = c.bbox.x0 + x0, gy0 = c.bbox.y0 + y0, gx1 = c.bbox.x1 + x0, gy1 = c.bbox.y1 + y0;
    const withinROI = !roiBoxes || roiBoxes.some((b) => gx0 >= b.x0 - roiPad && gy0 >= b.y0 - roiPad && gx1 <= b.x1 + roiPad && gy1 <= b.y1 + roiPad);
    if (!withinROI && kind !== 'structural') { /* 留作 outside-roi；见下方重新标记 */ }
    holes.push({ ...c, darkFrac, maxDim, kind, bw, bh, withinROI, outsideRoi: !withinROI });
  }
  for (const hl of holes) {
    if (!hl.withinROI && hl.kind !== 'structural') hl.kind = 'outside-roi';
  }
  // Round19 实验路径：落在文本框(+pad)内的深色块按字形处理（大号粗体字 area 可 >1400，旧 structural 规则会漏擦）；
  // 仍受面积/尺寸上限保护，且 ROI 外的框线/画面暗块保持 structural。默认不开（只影响 pattern-bubble 实验）。
  if (roiBoxes && options.roiGlyphOverride) {
    const capA = Number.isFinite(Number(options.roiGlyphMaxArea)) ? Number(options.roiGlyphMaxArea) : 6000;
    const capD = Number.isFinite(Number(options.roiGlyphMaxDim)) ? Number(options.roiGlyphMaxDim) : 170;
    for (const hl of holes) {
      if (hl.withinROI && hl.kind === 'structural' && hl.area <= capA && hl.maxDim <= capD) hl.kind = 'glyph';
    }
  }
  // ---- B+ stroke rescue: long thin vertical dash / wave that was classified structural (or large) but is text ----
  if (P.strokeRescue) {
    const refs = holes.filter((hl) => hl.withinROI && hl.kind !== 'structural' && hl.kind !== 'outside-roi' && hl.area >= 20);
    for (const hl of holes) {
      if (hl.kind !== 'structural') continue;
      if (!hl.withinROI) continue;
      if (hl.area < 200 || hl.area > P.strokeMaxArea || hl.maxDim < P.strokeMinDim || hl.maxDim > P.strokeMaxDim) continue;
      if (hl.darkFrac < P.strokeMinDarkFrac) continue;
      const thick = hl.area / hl.maxDim;
      if (thick > P.strokeMaxThick) continue;
      // collect local pixels for wobble
      const pixels = [];
      for (let y = hl.bbox.y0; y < hl.bbox.y1; y++) for (let x = hl.bbox.x0; x < hl.bbox.x1; x++) { const li = y * w + x; if (loc.labels[li] === hl.id) pixels.push(li); }
      const wob = strokeWobble(pixels, hl.bbox, hl.bw, hl.bh, w);
      const fill = hl.area / Math.max(1, hl.bw * hl.bh);
      const elong = hl.maxDim / Math.max(1, Math.min(hl.bw, hl.bh));
      const isDash = fill >= 0.80 && elong >= 6 && wob <= 1.2;
      const isWave = wob >= 1.6 && elong >= 3.5 && hl.maxDim <= 180 && hl.area <= 1400 && fill < 0.75;
      if (!isDash && !isWave) continue;
      let near = false;
      for (const g of refs) {
        const gx = Math.max(0, Math.max(g.bbox.x0 - hl.bbox.x1, hl.bbox.x0 - g.bbox.x1));
        const gy = Math.max(0, Math.max(g.bbox.y0 - hl.bbox.y1, hl.bbox.y0 - g.bbox.y1));
        if (gx <= P.strokeNearGap && gy <= P.strokeNearGap) { near = true; break; }
      }
      if (!near) continue;
      hl.kind = 'glyph'; hl.strokeRescue = isDash ? 'dash' : 'wave'; hl.wobble = +wob.toFixed(2);
    }
  }

  // F0：S ∪ 字形洞（outside-roi / structural 保留；large-text? 仍按字形处理但记录）
  const glyphSet = new Set();
  for (const hl of holes) if (hl.kind !== 'structural' && hl.kind !== 'outside-roi') glyphSet.add(hl.id);
  const F0 = new Uint8Array(w * h);
  for (let li = 0; li < w * h; li++) {
    if (sLoc[li]) { F0[li] = 1; continue; }
    const hl = loc.labels[li]; if (hl && glyphSet.has(hl)) F0[li] = 1;
  }
  const F = P.shrink > 0 ? erodeMask(F0, w, h, P.shrink) : F0;

  // Ink 变体：字形洞 ∪ (洞 dilate halo ∩ S)
  const holeMask = new Uint8Array(w * h);
  for (let li = 0; li < w * h; li++) { const hl = loc.labels[li]; if (hl && glyphSet.has(hl)) holeMask[li] = 1; }
  const halo = P.inkHalo > 0 ? dilateMask(holeMask, w, h, P.inkHalo) : holeMask;
  const inkMaskLoc = new Uint8Array(w * h);
  for (let li = 0; li < w * h; li++) {
    const hl = loc.labels[li];
    if (hl && glyphSet.has(hl)) inkMaskLoc[li] = 1;
    else if (halo[li] && sLoc[li]) inkMaskLoc[li] = 1;
  }

  // 填充色：S 内背景像素逐通道中位数
  const histR = new Int32Array(256), histG = new Int32Array(256), histB = new Int32Array(256); let bn = 0;
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const li = y * w + x; if (!sLoc[li]) continue;
    const gi = (y + y0) * W + (x + x0);
    if (Math.abs(lum[gi] - bgLum) > 40) continue;
    const o = gi * 4;
    const dr = Math.max(Math.abs(page.image.data[o] - bg.r), Math.abs(page.image.data[o + 1] - bg.g), Math.abs(page.image.data[o + 2] - bg.b));
    if (dr > P.bgLikeChroma) continue;
    histR[page.image.data[o]]++; histG[page.image.data[o + 1]]++; histB[page.image.data[o + 2]]++; bn++;
  }
  const med = (hst) => { if (!bn) return 255; let a = 0; for (let v = 0; v < 256; v++) { a += hst[v]; if (a >= bn / 2) return v; } return 255; };
  const fill = bn ? { r: med(histR), g: med(histG), b: med(histB) } : { r: bg.r, g: bg.g, b: bg.b };

  // 全页 mask（便于度量/合成）
  const mask = new Uint8Array(N); const inkMask = new Uint8Array(N);
  const maskBox = { x0: W, y0: H, x1: -1, y1: -1 };
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const li = y * w + x; const gi = (y + y0) * W + (x + x0);
    if (F[li]) { mask[gi] = 1; const gx = x + x0, gy = y + y0; if (gx < maskBox.x0) maskBox.x0 = gx; if (gx > maskBox.x1) maskBox.x1 = gx; if (gy < maskBox.y0) maskBox.y0 = gy; if (gy > maskBox.y1) maskBox.y1 = gy; }
    if (inkMaskLoc[li]) inkMask[gi] = 1;
  }
  if (maskBox.x1 < 0) { maskBox.x0 = 0; maskBox.y0 = 0; maskBox.x1 = 0; maskBox.y1 = 0; }

  // 度量：域区域 = S ∪ 全部「域内洞」（不触 crop 边界的补集连通域；不含描边/外部）
  const holeIds = new Set(holes.map((hl) => hl.id));
  const domainRegion = new Uint8Array(N); let domainArea = 0;
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const li = y * w + x; const gi = (y + y0) * W + (x + x0);
    if (sLoc[li] || holeIds.has(loc.labels[li])) { domainRegion[gi] = 1; domainArea++; }
  }
  let inkBefore = 0, inkAfter = 0, inkPainted = 0, maskAdjBarrier = 0, glyphResidual = 0;
  let maskAdjOutline = 0, inkAdjOutline = 0;
  const inkCut = bgLum - 55;
  for (let i = 0; i < N; i++) {
    if (domainRegion[i] && lum[i] < inkCut) { inkBefore++; if (!mask[i]) inkAfter++; }
    if (mask[i] && lum[i] < inkCut) inkPainted++;
    if (mask[i]) {
      const x = i % W, y = (i - x) / W;
      if ((x > 0 && lum[i - 1] < cut) || (x + 1 < W && lum[i + 1] < cut) || (y > 0 && lum[i - W] < cut) || (y + 1 < H && lum[i + W] < cut)) maskAdjBarrier++;
      // 真正说明「贴到描边」：mask 像素的四邻有未被 mask 覆盖的暗像素（描边/画面线）
      if ((x > 0 && !mask[i - 1] && lum[i - 1] < cut) || (x + 1 < W && !mask[i + 1] && lum[i + 1] < cut) || (y > 0 && !mask[i - W] && lum[i - W] < cut) || (y + 1 < H && !mask[i + W] && lum[i + W] < cut)) maskAdjOutline++;
    }
    if (inkMask[i]) {
      const x = i % W, y = (i - x) / W;
      if ((x > 0 && !inkMask[i - 1] && lum[i - 1] < cut) || (x + 1 < W && !inkMask[i + 1] && lum[i + 1] < cut) || (y > 0 && !inkMask[i - W] && lum[i - W] < cut) || (y + 1 < H && !inkMask[i + W] && lum[i + W] < cut)) inkAdjOutline++;
    }
  }
  // 字形洞内残墨（应恒为 0；inkAfter 中其余部分是描边内缘 2px 抗锯齿带）
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const li = y * w + x; const hl = loc.labels[li];
    if (hl && glyphSet.has(hl) && !F[li]) {
      const gi = (y + y0) * W + (x + x0);
      if (lum[gi] < inkCut) glyphResidual++;
    }
  }
  // 结构暗像素被涂数（全局暗连通域，粗分类：area>=5000 或 maxDim>=180）
  if (!page.cache.darkStruct) {
    const dm = new Uint8Array(N); for (let i = 0; i < N; i++) if (lum[i] < P.gtDarkLum) dm[i] = 1;
    const dl = labelComps(dm, W, H);
    const st = new Uint8Array(N);
    for (const c of dl.comps) {
      const bw = c.bbox.x1 - c.bbox.x0, bh = c.bbox.y1 - c.bbox.y0;
      if (c.area >= 5000 || Math.max(bw, bh) >= 180) {
        for (let y = c.bbox.y0; y < c.bbox.y1; y++) for (let x = c.bbox.x0; x < c.bbox.x1; x++) { const i = y * W + x; if (dl.labels[i] === c.id) st[i] = 1; }
      }
    }
    page.cache.darkStruct = st;
  }
  // Round19 线稿回拷：结构性暗像素（描边/画面长线，area>=5000 或 maxDim>=180）若被 mask 覆盖，
  // 先从 mask 中剔除（还原原图线稿）；paintedStructuralDark 记录回拷前的数量，供上层决定是否整层拒绝。
  let paintedStructuralDark = 0;
  let copiedStructuralDark = 0;
  for (let i = 0; i < N; i++) if (mask[i] && page.cache.darkStruct[i]) paintedStructuralDark++;
  if (paintedStructuralDark > 0) {
    for (let i = 0; i < N; i++) if (mask[i] && page.cache.darkStruct[i]) { mask[i] = 0; copiedStructuralDark++; }
  }

  const group = {
    gkey, barrierKey, compId, cut, bg, bgLum, fill, comp,
    mask, inkMask, domainRegion, maskBox, domainBox: comp.bbox,
    stats: {
      domainArea: comp.area, maskArea: countMask(mask), maskBox: { x0: maskBox.x0, y0: maskBox.y0, x1: maskBox.x1 + 1, y1: maskBox.y1 + 1 },
      shrink: P.shrink, inkHalo: P.inkHalo, inkMaskArea: countMask(inkMask),
      holes: holes.map((hl) => ({ area: hl.area, bbox: hl.bbox, darkFrac: hl.darkFrac, maxDim: hl.maxDim, kind: hl.kind })),
      glyphHoles: holes.filter((hl) => hl.kind !== 'structural').length,
      structuralHoles: holes.filter((hl) => hl.kind === 'structural').length,
      inkBefore, inkAfter, inkPainted, maskAdjBarrier, maskAdjOutline, inkAdjOutline, paintedStructuralDark, copiedStructuralDark, glyphResidual, domainArea2: domainArea,
      outsideGlyphs: holes.filter((hl) => hl.kind === 'outside-roi').length,
      outsideGlyphArea: holes.filter((hl) => hl.kind === 'outside-roi').reduce((s, hl) => s + hl.area, 0),
    },
  };
  page.cache.groups.set(gkey, group);
  return group;
}


// ---------------- page factory (in-memory; no file IO) ----------------
export function makePageFromImage(image, meta = {}) {
  const { width: W, height: H } = image; const N = W * H;
  const lum = new Uint8Array(N);
  for (let i = 0; i < N; i++) lum[i] = Math.round(lumOf(image.data, i * 4));
  return {
    image, lum, W, H, N, meta,
    cache: { barriers: new Map(), groups: new Map(), gts: new Map(), darkStruct: null, bgByBarrier: new Map() },
  };
}
export function applyMaskToImage(image, mask, fill) {
  const out = new Uint8ClampedArray(image.data);
  for (let i = 0; i < mask.length; i++) if (mask[i]) { const o = i * 4; out[o] = fill.r; out[o + 1] = fill.g; out[o + 2] = fill.b; out[o + 3] = 255; }
  return { width: image.width, height: image.height, data: out };
}

// ---------------- B+ shared helpers ----------------
/** wobble of a thin component: std-dev of per-row (vertical) / per-col (horizontal) mean cross coordinate. */
function strokeWobble(pixels, bbox, bw, bh, w) {
  const vertical = bh >= bw;
  const n = vertical ? bh : bw;
  const sums = new Float32Array(n), cnts = new Uint16Array(n);
  for (const li of pixels) {
    const x = li % w, y = (li - x) / w;
    const lx = x - bbox.x0, ly = y - bbox.y0;
    if (vertical) { const k = ly; sums[k] += lx; cnts[k]++; } else { const k = lx; sums[k] += ly; cnts[k]++; }
  }
  let mean = 0, m = 0; const means = [];
  for (let k = 0; k < n; k++) if (cnts[k]) { const v = sums[k] / cnts[k]; means.push(v); mean += v; m++; }
  if (m < 2) return 0;
  mean /= m; let s = 0; for (const q of means) s += (q - mean) * (q - mean);
  return Math.sqrt(s / m);
}

/** Classify a long hole as text stroke (thin vertical dash or wavy line) and rescue it if near other glyph holes. */
function maybeRescueStrokeEdge(hl, refs, loc, w) {
  if (hl.kind !== 'structural') return false;
  if (hl.area < 200 || hl.area > P.strokeMaxArea || hl.maxDim < P.strokeMinDim || hl.maxDim > P.strokeMaxDim) return false;
  if (hl.darkFrac < P.strokeMinDarkFrac) return false;
  const thick = hl.area / hl.maxDim;
  if (thick > P.strokeMaxThick) return false;
  const pixels = [];
  for (let y = hl.bbox.y0; y < hl.bbox.y1; y++) for (let x = hl.bbox.x0; x < hl.bbox.x1; x++) { const li = y * w + x; if (loc.labels[li] === hl.id) pixels.push(li); }
  const wob = strokeWobble(pixels, hl.bbox, hl.bw, hl.bh, w);
  const fill = hl.area / Math.max(1, hl.bw * hl.bh);
  const elong = hl.maxDim / Math.max(1, Math.min(hl.bw, hl.bh));
  const isDash = fill >= 0.80 && elong >= 6 && wob <= 1.2;
  const isWave = wob >= 1.6 && elong >= 3.5 && hl.maxDim <= 180 && hl.area <= 1400 && fill < 0.75;
  if (!isDash && !isWave) return false;
  for (const g of refs) {
    const gx = Math.max(0, Math.max(g.bbox.x0 - hl.bbox.x1, hl.bbox.x0 - g.bbox.x1));
    const gy = Math.max(0, Math.max(g.bbox.y0 - hl.bbox.y1, hl.bbox.y0 - g.bbox.y1));
    if (gx <= P.strokeNearGap && gy <= P.strokeNearGap) {
      hl.kind = 'glyph'; hl.strokeRescue = isDash ? 'dash' : 'wave'; hl.wobble = +wob.toFixed(2);
      return true;
    }
  }
  return false;
}

// ---------------- B-Edge: ROI-local open/giant/connected bubble recovery ----------------
// When the bubble interior is open at the page edge (or its global white component is huge),
// global-domain selection fails (touch-border / area>page12%).  Instead of filling the huge
// page-connected component, flood a bounded local window (ROI + adaptive margin) over
// bg-like pixels; the dark outline/text become complement components.  Only glyph-text holes
// whose bbox lies within ROI+pad are erased; everything else (outline, art, text outside ROI)
// is protected.  Guards: ring support, window-cut fraction, ROI bright/ink, glyph-area cap.
export function chooseEdgeDomain(page, roi, est) {
  const { width: W, height: H } = page.image; const N = W * H; const lum = page.lum;
  const bar = getBarrier(page, est.cut, P.gapClose);
  const bg = est.bg, bgLum = est.bgLum;
  // ROI bg-like fraction
  let roiBg = 0;
  const isBgLike = (i) => {
    if (bar.B[i]) return false;
    const o = i * 4;
    if (Math.abs(lum[i] - bgLum) > P.edgeBgLumDelta) return false;
    return Math.max(Math.abs(page.image.data[o] - bg.r), Math.abs(page.image.data[o + 1] - bg.g), Math.abs(page.image.data[o + 2] - bg.b)) <= P.edgeBgChroma;
  };
  for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) { const i = y * W + x; if (roi.mask[i] && isBgLike(i)) roiBg++; }
  const roiBgFrac = roiBg / Math.max(1, roi.area);
  if (roiBgFrac < P.edgeMinRoiBgFrac) return { ok: false, reason: `edge: ROI bg-like ${roiBgFrac.toFixed(2)}<${P.edgeMinRoiBgFrac}`, roiBgFrac };
  // colour guard: edge recovery is for B&W manga bubbles; colourful ROI (cover/TOC/art) is rejected
  let chromaPx = 0, roiPx = 0;
  for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) {
    const i = y * W + x; if (!roi.mask[i]) continue; roiPx++;
    const o = i * 4; const mx = Math.max(page.image.data[o], page.image.data[o + 1], page.image.data[o + 2]);
    const mn = Math.min(page.image.data[o], page.image.data[o + 1], page.image.data[o + 2]);
    if (mx - mn > 40) chromaPx++;
  }
  const chromaFrac = chromaPx / Math.max(1, roiPx);
  if (chromaFrac > P.edgeMaxChromaFrac) return { ok: false, reason: `edge: ROI chroma ${chromaFrac.toFixed(2)}>${P.edgeMaxChromaFrac} (colour/art)`, chromaFrac };

  let last = null;
  for (const margin of P.edgeMargins) {
    const x0 = Math.max(0, roi.bbox.x0 - margin), y0 = Math.max(0, roi.bbox.y0 - margin);
    const x1 = Math.min(W, roi.bbox.x1 + margin), y1 = Math.min(H, roi.bbox.y1 + margin);
    const w = x1 - x0, h = y1 - y0;
    const S = new Uint8Array(N);
    const q = new Int32Array(w * h); let qh = 0, qt = 0;
    for (let y = roi.bbox.y0; y < roi.bbox.y1; y++) for (let x = roi.bbox.x0; x < roi.bbox.x1; x++) { const i = y * W + x; if (roi.mask[i] && isBgLike(i) && !S[i]) { S[i] = 1; q[qt++] = i; } }
    while (qh < qt) {
      const i = q[qh++]; const x = i % W, y = (i - x) / W;
      if (x > x0) { const n = i - 1; if (isBgLike(n) && !S[n]) { S[n] = 1; q[qt++] = n; } }
      if (x + 1 < x1) { const n = i + 1; if (isBgLike(n) && !S[n]) { S[n] = 1; q[qt++] = n; } }
      if (y > y0) { const n = i - W; if (isBgLike(n) && !S[n]) { S[n] = 1; q[qt++] = n; } }
      if (y + 1 < y1) { const n = i + W; if (isBgLike(n) && !S[n]) { S[n] = 1; q[qt++] = n; } }
    }
    let sArea = 0, overlapROI = 0;
    for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) { const i = y * W + x; if (!S[i]) continue; sArea++; if (roi.mask[i]) overlapROI++; }
    // ring metrics around S (4-neighbour perimeter edges)
    let darkEdge = 0, strongEdge = 0, softEdge = 0, windowEdge = 0, imageEdge = 0, totalBnd = 0;
    for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) {
      const i = y * W + x; if (!S[i]) continue;
      // 4 dirs
      for (const [dx, dy] of DIRS) {
        const nx = x + dx, ny = y + dy;
        if (nx < 0 || ny < 0 || nx >= W || ny >= H) { imageEdge++; totalBnd++; continue; }
        if (nx < x0 || nx >= x1 || ny < y0 || ny >= y1) { windowEdge++; totalBnd++; continue; }
        const n = ny * W + nx; if (S[n]) continue;
        totalBnd++;
        if (lum[n] < est.cut) { darkEdge++; if (lum[n] < est.cut * P.ringStrongRatio) strongEdge++; }
        else softEdge++;
      }
    }
    // Ring metric: only outline/barrier + image/window edges matter. "soft" edges are AA / gray
    // transitions around glyph holes (text AA is not barrier); ignoring them keeps the ring
    // metric about the bubble outline rather than about text density.
    const nonImage = darkEdge + windowEdge;
    const ringStrongFrac = nonImage ? strongEdge / nonImage : 0;
    const darkFrac = nonImage ? darkEdge / nonImage : 0;
    const windowFrac = nonImage ? windowEdge / nonImage : 1;
    const res = { margin, sArea, overlapROI, overlapFrac: overlapROI / Math.max(1, roi.area), roiBgFrac, totalBnd, imageEdge, darkEdge, strongEdge, softEdge, windowEdge, ringStrongFrac: +ringStrongFrac.toFixed(3), darkFrac: +darkFrac.toFixed(3), windowFrac: +windowFrac.toFixed(3), x0, y0, x1, y1, S };
    last = res;
    if (sArea < P.edgeMinSArea || sArea > P.edgeMaxSArea) continue;
    if (res.overlapFrac < P.edgeMinOverlapRoiFrac) continue;
    if (windowFrac > P.edgeMaxWindowCutFrac) continue;
    if (ringStrongFrac < P.edgeMinRingStrong) continue;
    if (darkFrac < P.edgeMinDarkFrac) continue;
    // ---- classify complement components inside window ----
    const compLoc = new Uint8Array(w * h);
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) { const gi = (y + y0) * W + (x + x0); if (!S[gi]) compLoc[y * w + x] = 1; }
    const loc = labelComps(compLoc, w, h);
    const pad = P.edgeGlyphPad;
    const holes = [];
    for (const c of loc.comps) {
      if (c.touchBorder) continue;
      let darkPx = 0, px = 0;
      for (let y = c.bbox.y0; y < c.bbox.y1; y++) for (let x = c.bbox.x0; x < c.bbox.x1; x++) {
        const li = y * w + x; if (loc.labels[li] !== c.id) continue;
        px++; const gi = (y + y0) * W + (x + x0); if (lum[gi] < est.cut) darkPx++;
      }
      const darkF = +(darkPx / Math.max(1, px)).toFixed(3);
      const bw = c.bbox.x1 - c.bbox.x0, bh = c.bbox.y1 - c.bbox.y0, maxDim = Math.max(bw, bh);
      const gx0 = c.bbox.x0 + x0, gy0 = c.bbox.y0 + y0, gx1 = c.bbox.x1 + x0, gy1 = c.bbox.y1 + y0;
      const withinROI = gx0 >= roi.bbox.x0 - pad && gy0 >= roi.bbox.y0 - pad && gx1 <= roi.bbox.x1 + pad && gy1 <= roi.bbox.y1 + pad;
      // Edge path: a merged cluster of 2-3 bold glyphs (e.g. 自撮: area~1586, fill~0.60, maxDim~73)
      // must NOT be treated as structural dark decoration; only solid blocks / big or long shapes are.
      const fillH = c.area / Math.max(1, bw * bh);
      let structural = (darkF >= P.structuralDarkFrac && c.area >= P.structuralMinArea && (fillH >= 0.75 || maxDim >= 100)) || c.area >= P.structuralAreaCap || maxDim >= P.structuralDimCap;
      let kind = structural ? 'structural' : ((c.area > Math.min(P.glyphMaxAreaAbs, Math.max(900, sArea * P.glyphMaxAreaFrac)) || maxDim > P.glyphMaxDim) ? 'large-text?' : 'glyph');
      if (!withinROI) kind = 'outside-roi';
      holes.push({ ...c, darkFrac: darkF, maxDim, kind, bw, bh, gbbox: { x0: gx0, y0: gy0, x1: gx1, y1: gy1 }, withinROI });
    }
    if (P.strokeRescue) {
      const refs = holes.filter((hl) => hl.withinROI && hl.kind !== 'structural' && hl.area >= 20);
      for (const hl of holes) {
        if (!hl.withinROI) continue;
        if (hl.kind !== 'structural') continue;
        maybeRescueStrokeEdge(hl, refs, loc, w);
        if (hl.kind === 'glyph') hl.withinROI = true;
      }
    }
    const glyphHoles = holes.filter((hl) => hl.kind === 'glyph' || hl.kind === 'large-text?');
    const glyphArea = glyphHoles.reduce((s, hl) => s + hl.area, 0);
    const structuralHoles = holes.filter((hl) => hl.kind === 'structural');
    const outsideHoles = holes.filter((hl) => hl.kind === 'outside-roi');
    const glyphFracRoi = glyphArea / Math.max(1, roi.area);
    res.glyphHoles = glyphHoles.length; res.structuralHoles = structuralHoles.length; res.outsideHoles = outsideHoles.length;
    res.glyphArea = glyphArea; res.glyphFracRoi = +glyphFracRoi.toFixed(3);
    res.edgeHoleList = holes.map((hl) => ({ area: hl.area, bbox: hl.gbbox, kind: hl.kind, darkFrac: hl.darkFrac, strokeRescue: hl.strokeRescue || null, maxDim: hl.maxDim }));
    if (glyphHoles.length < 1 || glyphArea < 20) { res.reject = 'no glyph holes'; continue; }
    if (glyphHoles.some((hl) => hl.area < P.edgeMinGlyphHoleArea)) { res.reject = `tiny-glyph-holes (min ${Math.min(...glyphHoles.map((hl) => hl.area))})`; continue; }
    if (glyphFracRoi > P.edgeMaxGlyphAreaFracOfRoi) { res.reject = `glyphFracRoi ${glyphFracRoi.toFixed(2)}`; continue; }
    // fill color = median RGB of S pixels
    const hr = new Int32Array(256), hg = new Int32Array(256), hb = new Int32Array(256); let bn = 0;
    for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) { const i = y * W + x; if (!S[i]) continue; const o = i * 4; hr[page.image.data[o]]++; hg[page.image.data[o + 1]]++; hb[page.image.data[o + 2]]++; bn++; }
    const med = (hst) => { let a = 0; for (let v = 0; v < 256; v++) { a += hst[v]; if (a >= bn / 2) return v; } return 255; };
    const fill = { r: med(hr), g: med(hg), b: med(hb) };
    // build mask = S ∪ glyph holes
    const mask = new Uint8Array(N); let maskArea = 0; let box = { x0: W, y0: H, x1: -1, y1: -1 };
    for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) if (S[y * W + x]) { mask[y * W + x] = 1; maskArea++; if (x < box.x0) box.x0 = x; if (x > box.x1) box.x1 = x; if (y < box.y0) box.y0 = y; if (y > box.y1) box.y1 = y; }
    for (const hl of glyphHoles) for (let y = hl.bbox.y0; y < hl.bbox.y1; y++) for (let x = hl.bbox.x0; x < hl.bbox.x1; x++) { const li = y * w + x; if (loc.labels[li] !== hl.id) continue; const gi = (y + y0) * W + (x + x0); if (!mask[gi]) { mask[gi] = 1; maskArea++; if (x + x0 < box.x0) box.x0 = x + x0; if (x + x0 > box.x1) box.x1 = x + x0; if (y + y0 < box.y0) box.y0 = y + y0; if (y + y0 > box.y1) box.y1 = y + y0; } }
    const group = {
      gkey: `edge:${margin}#R${roi.bbox.x0},${roi.bbox.y0}`, edge: true, barrierKey: bar.key, compId: -1, cut: est.cut, bg, bgLum, fill,
      mask, inkMask: mask, domainRegion: S, maskBox: box,
      stats: {
        domainArea: sArea, maskArea, maskBox: { x0: box.x0, y0: box.y0, x1: box.x1 + 1, y1: box.y1 + 1 },
        shrink: 0, inkHalo: 0, inkMaskArea: maskArea,
        holes: holes.map((hl) => ({ area: hl.area, bbox: hl.gbbox, darkFrac: hl.darkFrac, maxDim: hl.maxDim, kind: hl.kind, strokeRescue: hl.strokeRescue || null })),
        glyphHoles: glyphHoles.length, structuralHoles: structuralHoles.length,
        inked: glyphArea, roiBgFrac: +roiBgFrac.toFixed(3), margin,
        ring: { totalBnd, imageEdge, darkEdge, strongEdge, softEdge, windowEdge, ringStrongFrac: res.ringStrongFrac, darkFrac: res.darkFrac, windowFrac: res.windowFrac },
      },
      edgeInfo: { margin, ringStrongFrac: res.ringStrongFrac, darkFrac: res.darkFrac, windowFrac: res.windowFrac, sArea, overlapFrac: res.overlapFrac, roiBgFrac: res.roiBgFrac, glyphFracRoi: res.glyphFracRoi },
    };
    return { ok: true, reason: 'ok', group, ...res, S: undefined };
  }
  return { ok: false, reason: `edge: no margin passed (last margin ${last ? last.margin : '-'} ringStrong=${last ? last.ringStrongFrac : '-'} windowFrac=${last ? last.windowFrac : '-'} sArea=${last ? last.sArea : '-'})`, last: last ? { ...last, S: undefined } : null, roiBgFrac };
}

export { buildRoi, estimateBg, getBarrier, chooseDomain, buildGroup, labelComps, dilateMask, erodeMask, lumOf, countMask, clamp, percentiles, evalCandidate };
