/**
 * 文字层光栅化（raster text bitmap）。
 *
 * 为什么需要：ag-psd 从零写文本层时只有 TySh/EngineData，没有 layer bitmap；Photoshop 2022 打开后
 * 文本层 bounds=0（不重绘就没有字），其他 PSD 预览器也看不到文字。这里用 @napi-rs/canvas 按
 * PS point-text 语义把文字画成透明 bitmap，作为 `layer.imageData` + left/top/right/bottom 写进同一层
 * （text 块保留 → 仍是可编辑的 TEXT 层；已由 psd-research 在 PS 2022 实测验证）。
 *
 * 语义（与 PS-Script / ag-psd 对齐）：
 *  - 原点 (tx, ty) = textItem.position = 首行**基线左端**（横排）；transform 的 tx,ty。
 *  - 字号 px = fontSize(pt) * effPpi / 72（PS 重绘同公式）。
 *  - 自动行距：lineHeight = fontSizePx * textLeading% ；缺省 120%。
 *  - 横排：逐行 fillText(line, tx, ty + i*lineHeight)，alphabetic / left。
 *  - 竖排（实验性近似）：第 0 列中心 x=tx、首字 top=ty；每列向下逐字 fontSizePx；下一列向左 lineHeight。
 *    PS 的竖排标点旋转/字距等未精确模拟 —— 只是给「PS 未 Update 时也能看到字」的近似 bitmap；
 *    真实字形由 PS 按 text 块重绘（Update）后为准。
 *  - 字体：style.font.name 是 PostScript 名；这里映射到本机 canvas family（内置表 + rasterFontMap）。
 *    找不到对应本机字体时用 CJK 回退字体（并 warning），text 块里的字体名不变。
 *  - fauxBold（B/H 字重）→ canvas 用 bold 绘制。
 *
 * 仅在 @napi-rs/canvas 可用时启用；不可用则 rasterAvailable()=false，builder 退回「无 bitmap」并 warning。
 */
import fs from 'node:fs';
import path from 'node:path';

let canvasLib = null;
let canvasLoadError = null;
try {
  canvasLib = await import('@napi-rs/canvas');
} catch (e) {
  canvasLib = null;
  canvasLoadError = e && e.message ? e.message : String(e);
}

export function rasterAvailable() {
  return !!canvasLib;
}
export function rasterLoadError() {
  return canvasLoadError;
}

/** PostScript 名 → 本机 canvas 可用的 family 候选（第一个存在的就用）。 */
export const CANVAS_FAMILY_MAP = Object.freeze({
  SimHei: ['SimHei', '黑体'],
  SimSun: ['SimSun', '宋体'],
  NSimSun: ['NSimSun', '新宋体'],
  MicrosoftYaHei: ['Microsoft YaHei', '微软雅黑'],
  MicrosoftYaHeiUI: ['Microsoft YaHei UI', '微软雅黑 UI'],
  MicrosoftYaHeiLight: ['Microsoft YaHei Light', 'Microsoft YaHei UI Light', 'Microsoft YaHei'],
  KaiTi: ['KaiTi', '楷体'],
  FangSong: ['FangSong', '仿宋'],
  DengXian: ['DengXian', '等线'],
  STHeiti: ['STHeiti', '华文黑体'],
  STSong: ['STSong', '华文宋体'],
  STKaiti: ['STKaiti', '华文楷体'],
  STXihei: ['STXihei', '华文细黑'],
  STFangsong: ['STFangsong', '华文仿宋'],
  STZhongsong: ['STZhongsong', '华文中宋'],
  'SourceHanSansCN': ['Source Han Sans CN', 'Source Han Sans SC', 'Noto Sans SC', '思源黑体'],
  'SourceHanSansCN-Regular': ['Source Han Sans CN', 'Noto Sans SC', '思源黑体'],
  'SourceHanSansCN-Bold': ['Source Han Sans CN', 'Noto Sans SC', '思源黑体'],
  'SourceHanSerifCN': ['Source Han Serif CN', 'Source Han Serif SC', 'Noto Serif SC', '思源宋体'],
  PingFangSC: ['PingFang SC', 'Noto Sans SC'],
  'HiraginoSansGB-W3': ['Hiragino Sans GB', 'Noto Sans SC'],
  ArialMT: ['Arial'],
  'Arial-BoldMT': ['Arial'],
  'TimesNewRomanPSMT': ['Times New Roman'],
  'CourierNewPSMT': ['Courier New'],
  Verdana: ['Verdana'],
  Tahoma: ['Tahoma'],
  Georgia: ['Georgia'],
  Consolas: ['Consolas'],
  Meiryo: ['Meiryo'],
  'MS-Gothic': ['MS Gothic'],
  'MS-Mincho': ['MS Mincho'],
  YuGothic: ['Yu Gothic'],
});

const FALLBACK_FAMILIES = ['Microsoft YaHei', 'SimSun', 'Noto Sans SC', 'Noto Sans CJK SC', 'Arial', 'sans-serif'];

let familyLowerSet = null;
function familySet() {
  if (!canvasLib) return new Set();
  if (!familyLowerSet) {
    try {
      familyLowerSet = new Set((canvasLib.GlobalFonts.families || []).map((f) => String(f.family).toLowerCase()));
    } catch {
      familyLowerSet = new Set();
    }
  }
  return familyLowerSet;
}

function hasFamily(family) {
  return familySet().has(String(family).toLowerCase());
}

/** 解析光线字体：返回 {family, exact, warnings}。 */
export function pickCanvasFamily(fontName, rasterFontMap = null) {
  const warnings = [];
  const name = String(fontName || '').trim();
  if (!canvasLib) return { family: null, exact: false, warnings: ['@napi-rs/canvas 不可用'] };
  const map = rasterFontMap && typeof rasterFontMap === 'object' ? rasterFontMap : null;
  // 1) 用户显式映射（family 名或字体文件路径）
  if (map && name && map[name]) {
    let v = String(map[name]);
    if (/\.(ttf|ttc|otf)$/i.test(v) && fs.existsSync(v)) {
      try {
        const fam = path.basename(v).replace(/\.(ttf|ttc|otf)$/i, '');
        const registered = canvasLib.GlobalFonts.registerFromPath(v, fam);
        familyLowerSet = null;
        const finalFam = registered || fam;
        if (hasFamily(finalFam)) return { family: finalFam, exact: true, warnings };
        warnings.push(`rasterFontMap：字体文件 ${v} 注册后仍找不到 family ${finalFam}`);
      } catch (e) {
        warnings.push(`rasterFontMap：注册字体文件 ${v} 失败：${e.message}`);
      }
    } else if (hasFamily(v)) {
      return { family: v, exact: true, warnings };
    } else {
      warnings.push(`rasterFontMap：本机找不到 family「${v}」（来自 ${name}）`);
    }
  }
  // 2) 内置候选
  const candidates = CANVAS_FAMILY_MAP[name] || [name];
  for (const c of candidates) {
    if (hasFamily(c)) return { family: c, exact: true, warnings };
  }
  // 3) 名字本身带空格的变体（例如 "MicrosoftYaHei-Bold" → 去掉 -Bold 再找）
  const base = name.replace(/[- ]?(Bold|Regular|Light|Medium|Heavy|Black|Italic|Oblique)$/i, '');
  if (base !== name) {
    for (const c of CANVAS_FAMILY_MAP[base] || [base]) if (hasFamily(c)) return { family: c, exact: true, warnings };
  }
  // 4) 回退（尽量选 CJK 字体）
  for (const f of FALLBACK_FAMILIES) if (hasFamily(f)) {
    warnings.push(`光栅化：本机找不到字体「${name}」对应的 family，已用回退字体「${f}」绘制 bitmap（PSD text 层字体仍是 ${name}）`);
    return { family: f, exact: false, warnings };
  }
  warnings.push(`光栅化：本机找不到字体「${name}」，回退 sans-serif`);
  return { family: 'sans-serif', exact: false, warnings };
}

function quoteFamily(f) {
  return `"${String(f).replace(/"/g, '\\"')}"`;
}

function normalizeTextLines(text) {
  return String(text ?? '').replace(/\r\n?/g, '\n').split('\n');
}

/**
 * 渲染一个文本层 bitmap。
 * @param {object} spec
 * @param {string} spec.text
 * @param {string} spec.fontName 已解析的 PostScript/字体名
 * @param {number} spec.fontSizePx 像素字号（= pt * effPpi/72）
 * @param {{r:number,g:number,b:number}} spec.color
 * @param {boolean} [spec.bold]
 * @param {number} spec.leadingPx 行高像素
 * @param {'horizontal'|'vertical'} [spec.orientation]
 * @param {number} [spec.tracking] 字距（PS 1/1000 em；0 / 25 / -25，默认 0）——
 *   光栅近似：横排逐字绘制，每字步进 `measureText(ch).width + fontSizePx*tracking/1000`；
 *   竖排逐字位置 `ty + i*(size + fontSizePx*tracking/1000)`。真实字形以 PS 按 text 块重绘为准。
 * @param {number} spec.tx 页面像素坐标（横排：首行基线左端；竖排：首列中心 + 首字 top）
 * @param {number} spec.ty
 * @param {number} spec.pageWidth
 * @param {number} spec.pageHeight
 * @param {object|null} [spec.rasterFontMap]
 * @returns {{imageData:{width:number,height:number,data:Uint8ClampedArray}, left:number, top:number, right:number, bottom:number, family:string, exactFamily:boolean, warnings:string[]}|null}
 */
export function rasterizeTextLayer(spec) {
  if (!canvasLib) return null;
  const {
    text, fontName, fontSizePx, color = { r: 0, g: 0, b: 0 }, bold = false,
    leadingPx, orientation = 'horizontal', tracking = 0, tx, ty, pageWidth, pageHeight, rasterFontMap = null,
  } = spec;
  const lines = normalizeTextLines(text);
  const size = Math.max(1, Number(fontSizePx) || 12);
  const lh = Math.max(1, Number(leadingPx) || size * 1.2);
  // task-287：字距 tracking → 每字额外 advance（px）；0 = 保留原有整行 fillText 路径
  const trackingPx = size * ((Number(tracking) || 0) / 1000);
  const pick = pickCanvasFamily(fontName, rasterFontMap);
  const warnings = [...pick.warnings];
  if (!pick.family) return null;

  const W = Math.max(1, Math.round(pageWidth));
  const H = Math.max(1, Math.round(pageHeight));
  const canvas = canvasLib.createCanvas(W, H);
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, W, H);
  try {
    ctx.font = `${bold ? 'bold ' : ''}${size}px ${quoteFamily(pick.family)}`;
  } catch (e) {
    warnings.push(`光栅化：设置 canvas 字体失败（${fontName} / ${pick.family}）：${e.message}`);
    return null;
  }
  ctx.fillStyle = `rgb(${Math.round(color.r)},${Math.round(color.g)},${Math.round(color.b)})`;
  ctx.textAlign = 'left';
  ctx.textBaseline = 'alphabetic';

  if (orientation === 'vertical') {
    // 近似：每段（行）一列，首列中心 tx、首字 top ty，逐字向下 size px，列向左 lh px
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    for (let c = 0; c < lines.length; c++) {
      const colX = Number(tx) - c * lh;
      const chars = Array.from(lines[c]);
      for (let i = 0; i < chars.length; i++) {
        const ch = chars[i];
        if (ch === ' ' || ch === '\u3000') continue;
        // task-287：竖排逐字：每个字沿竖轴多留/少留 trackingPx（近似 PS 竖排 tracking）
        ctx.fillText(ch, colX, Number(ty) + i * (size + trackingPx));
      }
    }
  } else if (trackingPx === 0) {
    for (let i = 0; i < lines.length; i++) {
      ctx.fillText(lines[i], Number(tx), Number(ty) + i * lh);
    }
  } else {
    // 横排 + tracking：逐字绘制，每字前进 measureText(ch).width + trackingPx（含空格步进）
    ctx.textAlign = 'left';
    ctx.textBaseline = 'alphabetic';
    for (let i = 0; i < lines.length; i++) {
      const baseline = Number(ty) + i * lh;
      let x = Number(tx);
      for (const ch of Array.from(lines[i])) {
        if (ch !== ' ' && ch !== '\u3000') ctx.fillText(ch, x, baseline);
        x += ctx.measureText(ch).width + trackingPx;
      }
    }
  }

  let img;
  try {
    img = ctx.getImageData(0, 0, W, H);
  } catch (e) {
    warnings.push(`光栅化：getImageData 失败：${e.message}`);
    return null;
  }
  const d = img.data;
  let minX = W, minY = H, maxX = -1, maxY = -1;
  for (let y = 0; y < H; y++) {
    const row = y * W * 4;
    for (let x = 0; x < W; x++) {
      if (d[row + x * 4 + 3] > 0) {
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
        if (y < minY) minY = y;
        if (y > maxY) maxY = y;
      }
    }
  }
  if (maxX < 0) return null;
  const cw = maxX - minX + 1;
  const ch = maxY - minY + 1;
  const crop = ctx.getImageData(minX, minY, cw, ch);
  return {
    imageData: { width: cw, height: ch, data: new Uint8ClampedArray(crop.data) },
    left: minX,
    top: minY,
    right: minX + cw,
    bottom: minY + ch,
    family: pick.family,
    exactFamily: pick.exact,
    warnings,
  };
}

/** 把一张光栅化文字（left/top/imageData）alpha-over 到 base RGBA（底图不透明）。 */
export function alphaOver(base, baseWidth, baseHeight, raster) {
  if (!raster || !raster.imageData) return;
  const { left = 0, top = 0 } = raster;
  const { width: rw, height: rh, data: src } = raster.imageData;
  for (let y = 0; y < rh; y++) {
    const dy = top + y;
    if (dy < 0 || dy >= baseHeight) continue;
    for (let x = 0; x < rw; x++) {
      const dx = left + x;
      if (dx < 0 || dx >= baseWidth) continue;
      const so = (y * rw + x) * 4;
      const a = src[so + 3];
      if (a === 0) continue;
      const dOff = (dy * baseWidth + dx) * 4;
      if (a === 255) {
        base[dOff] = src[so];
        base[dOff + 1] = src[so + 1];
        base[dOff + 2] = src[so + 2];
        base[dOff + 3] = 255;
      } else {
        const k = a / 255;
        base[dOff] = Math.round(src[so] * k + base[dOff] * (1 - k));
        base[dOff + 1] = Math.round(src[so + 1] * k + base[dOff + 1] * (1 - k));
        base[dOff + 2] = Math.round(src[so + 2] * k + base[dOff + 2] * (1 - k));
        base[dOff + 3] = 255;
      }
    }
  }
}
