/**
 * 自动涂白（dialog overlay）近似实现。
 *
 * 对 `src/dialog_clear.ts` 的语义还原（关键在 tmp 层上的「透明区」魔棒）：
 *  1. 在 bg 层以 label 点 (x*w, y*h) 做魔棒（连续、容差 dialogOverlayTolerance）→ 选区 S
 *     （通常是气泡内的白色底色；不含气泡里的旧文字墨迹）
 *  2. 取 S 各通道直方图众数颜色 = fill_color（对话气泡底色）
 *  3. 在临时层把 S 填成品红；再在四个角（非品红）用魔棒点临时层的**透明区**并 addTo
 *     → 选中「与页面边缘连通的、S 之外」的区域（= 气泡外部/画稿），不包含被 S 包围的墨迹空洞
 *  4. 反选 → 得到「气泡内部 + 被包住的旧文字墨迹」；contract 2pt 收缩保护描边；填 fill_color
 *     → 实现在 overlay 层上把旧文字抹掉、保留气泡描边。
 *
 * 我们的等价近似：
 *  - S：种子点 4 邻域 flood fill（逐通道 |Δ| <= tolerance）
 *  - outside：所有「不在 S 中」且与画面边缘 4 邻域连通的像素（不用临时层/魔棒）
 *  - fill 区域 F = 全图 \ outside（= S + 被 S 围住的墨迹空洞）
 *  - 对 F 做 4 邻域迭代腐蚀 contractPx 像素（≈ PS contract 2pt；contractPx = round(2 * effPPI/72)）
 *  - 在 overlay 层用 fill_color 画 F 的剩余像素（alpha=255）
 *  - 保护：S 或 F ≥ 画面 85% 时跳过（避免把整页涂白）；F 太小（< minArea 或包围盒 < 6px）跳过
 *
 * 与 PS 的差异（写入 docs/core-report.md）：
 *  - 容差判定用逐通道最大差（PS 魔棒内部算法未知）
 *  - PS 在「四角」补选；我们以「画面边缘」代替
 *  - PS 的 isSelectionValid 有 20pt 下限；我们用 minArea/小包围盒
 */
function clampInt(v, lo, hi) {
  return v < lo ? lo : v > hi ? hi : v;
}

/**
 * @param {{width:number,height:number,data:Uint8ClampedArray}} image 背景图
 * @param {Array<{x:number,y:number}>} points 归一化坐标（label.x/y）
 * @param {{tolerance?:number, contractPx?:number, minArea?:number, maxAreaRatio?:number, warnings?:string[]}} [opts]
 */
export function computeDialogOverlay(image, points, opts = {}) {
  const { width, height, data } = image;
  const N = width * height;
  const tolerance = Math.max(0, Math.min(255, Number.isFinite(Number(opts.tolerance)) ? Number(opts.tolerance) : 16));
  const contractPx = Math.max(0, Math.round(Number(opts.contractPx ?? 2)));
  const maxAreaRatio = opts.maxAreaRatio ?? 0.85;
  const minArea = opts.minArea ?? 80;
  const minBBoxPx = opts.minBBoxPx ?? 20; // PS-Script isSelectionValid: 选区宽或高 < 20pt 就跳过（builder 传 20*effPpi/72）
  const warnings = opts.warnings || [];
  const overlay = new Uint8ClampedArray(N * 4); // 全透明
  const inS = new Int32Array(N); // 0 = 未访问；S 访问代号
  const outStamp = new Int32Array(N); // 0 = 未访问；outside 访问代号
  let sGen = 0;
  let oGen = 0;
  const queue = new Int32Array(N);
  const histR = new Int32Array(256);
  const histG = new Int32Array(256);
  const histB = new Int32Array(256);
  const regions = [];
  let filledPixels = 0;

  const pts = (points || []).filter((p) => p && Number.isFinite(Number(p.x)) && Number.isFinite(Number(p.y)));
  for (const p of pts) {
    const sx = clampInt(Math.floor(Number(p.x) * width), 0, width - 1);
    const sy = clampInt(Math.floor(Number(p.y) * height), 0, height - 1);
    const seed = sy * width + sx;
    const sr = data[seed * 4];
    const sg = data[seed * 4 + 1];
    const sb = data[seed * 4 + 2];

    // ---- 1) S: seed flood fill with tolerance ----
    sGen++;
    histR.fill(0);
    histG.fill(0);
    histB.fill(0);
    let qh = 0;
    let qt = 0;
    queue[qt++] = seed;
    inS[seed] = sGen;
    while (qh < qt) {
      const idx = queue[qh++];
      const o = idx * 4;
      histR[data[o]]++;
      histG[data[o + 1]]++;
      histB[data[o + 2]]++;
      const x = idx % width;
      const y = (idx - x) / width;
      if (x > 0) {
        const n = idx - 1;
        if (inS[n] !== sGen && Math.abs(data[n * 4] - sr) <= tolerance && Math.abs(data[n * 4 + 1] - sg) <= tolerance && Math.abs(data[n * 4 + 2] - sb) <= tolerance) {
          inS[n] = sGen;
          queue[qt++] = n;
        }
      }
      if (x + 1 < width) {
        const n = idx + 1;
        if (inS[n] !== sGen && Math.abs(data[n * 4] - sr) <= tolerance && Math.abs(data[n * 4 + 1] - sg) <= tolerance && Math.abs(data[n * 4 + 2] - sb) <= tolerance) {
          inS[n] = sGen;
          queue[qt++] = n;
        }
      }
      if (y > 0) {
        const n = idx - width;
        if (inS[n] !== sGen && Math.abs(data[n * 4] - sr) <= tolerance && Math.abs(data[n * 4 + 1] - sg) <= tolerance && Math.abs(data[n * 4 + 2] - sb) <= tolerance) {
          inS[n] = sGen;
          queue[qt++] = n;
        }
      }
      if (y + 1 < height) {
        const n = idx + width;
        if (inS[n] !== sGen && Math.abs(data[n * 4] - sr) <= tolerance && Math.abs(data[n * 4 + 1] - sg) <= tolerance && Math.abs(data[n * 4 + 2] - sb) <= tolerance) {
          inS[n] = sGen;
          queue[qt++] = n;
        }
      }
    }
    const sArea = qt;
    if (sArea >= N * maxAreaRatio) {
      warnings.push(
        `涂白跳过 label (${p.x}, ${p.y})：魔棒选区 ${sArea}px 达画面 ${((100 * sArea) / N).toFixed(1)}%（≥${Math.round(maxAreaRatio * 100)}%），疑似落在整页底色上，已跳过`
      );
      continue;
    }
    let mr = 0, mg = 0, mb = 0;
    for (let v = 1; v < 256; v++) {
      if (histR[v] > histR[mr]) mr = v;
      if (histG[v] > histG[mg]) mg = v;
      if (histB[v] > histB[mb]) mb = v;
    }

    // ---- 2) outside: pixels not in S connected to image border ----
    oGen++;
    qh = 0;
    qt = 0;
    const pushOutside = (idx) => {
      if (inS[idx] === sGen || outStamp[idx] === oGen) return;
      outStamp[idx] = oGen;
      queue[qt++] = idx;
    };
    for (let x = 0; x < width; x++) {
      pushOutside(x); // top
      pushOutside((height - 1) * width + x); // bottom
    }
    for (let y = 0; y < height; y++) {
      pushOutside(y * width); // left
      pushOutside(y * width + width - 1); // right
    }
    while (qh < qt) {
      const idx = queue[qh++];
      const x = idx % width;
      const y = (idx - x) / width;
      if (x > 0) pushOutside(idx - 1);
      if (x + 1 < width) pushOutside(idx + 1);
      if (y > 0) pushOutside(idx - width);
      if (y + 1 < height) pushOutside(idx + width);
    }
    const outsideCount = qt;
    const fArea = N - outsideCount; // F = 全图 \ outside（S + 包住的空洞）
    if (fArea >= N * maxAreaRatio) {
      warnings.push(
        `涂白跳过 label (${p.x}, ${p.y})：可填充区域 ${fArea}px 达画面 ${((100 * fArea) / N).toFixed(1)}%（≥${Math.round(maxAreaRatio * 100)}%），疑似整页被涂白，已跳过`
      );
      continue;
    }
    if (fArea < minArea) {
      warnings.push(`涂白跳过 label (${p.x}, ${p.y})：可填充区域仅 ${fArea}px（<${minArea}px），取点可能在文字/噪点上`);
      continue;
    }

    // ---- 3) 收集 F 像素（不在 outside 中）----
    let fminx = width, fminy = height, fmaxx = -1, fmaxy = -1;
    const fList = [];
    for (let idx = 0; idx < N; idx++) {
      if (outStamp[idx] === oGen) continue;
      fList.push(idx);
      const x = idx % width;
      const y = (idx - x) / width;
      if (x < fminx) fminx = x;
      if (x > fmaxx) fmaxx = x;
      if (y < fminy) fminy = y;
      if (y > fmaxy) fmaxy = y;
    }
    const bw = fmaxx - fminx + 1;
    const bh = fmaxy - fminy + 1;
    if (bw < Math.max(6, minBBoxPx) || bh < Math.max(6, minBBoxPx)) {
      warnings.push(`涂白跳过 label (${p.x}, ${p.y})：可填充区域包围盒 ${bw}×${bh} 小于 PS 的 20pt 最小选区（${minBBoxPx}px）`);
      continue;
    }

    // ---- 4) 4 邻域迭代腐蚀 contractPx 次（保护描边）----
    let list = fList;
    let curMask = new Uint8Array(N);
    for (const idx of fList) curMask[idx] = 1;
    for (let step = 0; step < contractPx; step++) {
      const next = [];
      const nextMask = new Uint8Array(N);
      for (const idx of list) {
        const x = idx % width;
        const y = (idx - x) / width;
        if (x === 0 || y === 0 || x === width - 1 || y === height - 1) continue;
        if (!curMask[idx - 1] || !curMask[idx + 1] || !curMask[idx - width] || !curMask[idx + width]) continue;
        next.push(idx);
        nextMask[idx] = 1;
      }
      list = next;
      curMask = nextMask;
      if (!list.length) break;
    }

    // ---- 5) 画到 overlay ----
    for (let k = 0; k < list.length; k++) {
      const idx = list[k];
      const o = idx * 4;
      overlay[o] = mr;
      overlay[o + 1] = mg;
      overlay[o + 2] = mb;
      overlay[o + 3] = 255;
    }
    filledPixels += list.length;
    regions.push({
      x: Number(p.x),
      y: Number(p.y),
      sArea,
      fArea,
      painted: list.length,
      color: { r: mr, g: mg, b: mb },
      bbox: { x: fminx, y: fminy, width: fmaxx - fminx + 1, height: fmaxy - fminy + 1 },
      seed: { x: sx, y: sy },
    });
    if (list.length === 0) {
      warnings.push(`涂白 label (${p.x}, ${p.y})：区域 ${fArea}px 经收缩 ${contractPx}px 后为空，未填充`);
    }
  }

  return {
    imageData: { width, height, data: overlay },
    overlay: { width, height, data: overlay },
    regions,
    filledPixels,
    warnings,
  };
}

/** 把 overlay（alpha>0 的像素）叠到 composite 拷贝上（用于 PSD 的合成预览图）。 */
export function compositeWithOverlay(image, overlayImageData) {
  const { width, height, data } = image;
  const out = new Uint8ClampedArray(data); // copy
  const ov = overlayImageData?.data;
  if (!ov || ov.length !== out.length) return out;
  for (let i = 0; i < width * height; i++) {
    const a = ov[i * 4 + 3];
    if (a === 255) {
      out[i * 4] = ov[i * 4];
      out[i * 4 + 1] = ov[i * 4 + 1];
      out[i * 4 + 2] = ov[i * 4 + 2];
      out[i * 4 + 3] = 255;
    } else if (a > 0) {
      const k = a / 255;
      out[i * 4] = Math.round(ov[i * 4] * k + out[i * 4] * (1 - k));
      out[i * 4 + 1] = Math.round(ov[i * 4 + 1] * k + out[i * 4 + 1] * (1 - k));
      out[i * 4 + 2] = Math.round(ov[i * 4 + 2] * k + out[i * 4 + 2] * (1 - k));
      out[i * 4 + 3] = 255;
    }
  }
  return out;
}
