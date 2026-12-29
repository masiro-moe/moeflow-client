/**
 * 单页 PSD 生成（ag-psd writePsdBuffer）。
 *
 * 结构（与 PS-Script 对齐）：
 *   bg（原图，最底）
 *   dialog-overlay（涂白近似层，可选；仅当 dialogOverlayLabelGroups 有命中时）
 *   每个 label 分组一个图层组（组名 = 分组名，如 框内/框外；组内按文本顺序 bottom→top）
 *     —— noLayerGroup=true 时文字层平铺
 *   Label（outputLabelIndex 时的序号层组，Arial；恒为组，与 PS-Script 一致）
 *
 * 文字层：
 *   transform = [1,0,0,1, width*x, height*y]（= PS textItem.position，首行基线左端；与 PS-Script 1:1）
 *   style: font{name}, fontSize(pt), fillColor, autoLeading=true, leading=0, fauxBold?
 *   paragraphStyle: { justification:'left', autoLeading: textLeading/100 }
 *   antiAlias: 1..5 → none/sharp/crisp/strong/smooth（0 = 不显式指定 → ag-psd 默认 sharp）
 *   orientation: horizontal（vertical 为实验性，见 docs）
 *
 * 字号：ag-psd 的 fontSize 单位是 pt；Photoshop 重绘时 px = pt * PPI/72。
 *   显式 fontSize → 原样 pt；0（自动）→ auto_px = min(w,h)/90；pt = auto_px * 72 / effectivePpi。
 *   effectivePpi = ppi>0 ? ppi : 72。默认输出写 resolutionInfo 72dpi（所以自动字号 px = min(w,h)/90）。
 *   ppi>0 只改分辨率元数据（不重采样），与原图 PPI 无关（原图 PPI 元数据不读取）。
 */
import agPsd from 'ag-psd';
import fs from 'node:fs';
import path from 'node:path';
import { PNG } from 'pngjs';
import { parseHexColor } from './image.mjs';
import { parseTextReplace, applyTextReplace, normalizeAllowlist } from './labelplus.mjs';
import { computeDialogOverlay, compositeWithOverlay } from './overlay.mjs';
import { rasterizeTextLayer, rasterAvailable, rasterLoadError, alphaOver } from './raster-text.mjs';
import { runPageWhiten, whitenLabelKey, whitenLabelIndex } from './whiten.mjs';
import { buildWhitenCachePlan, loadWhitenCacheForExport, retainWhitenTargets, writeWhitenCacheEntry } from './whiten-cache.mjs';
import {
  runHybridPage,
  mergeHybridLayersForExport,
  HYBRID_VERSION,
  HYBRID_PREVIEW,
} from './whiten-hybrid.mjs';

const { writePsdBuffer, readPsd } = agPsd;

export class OptionError extends Error {
  constructor(message, details = {}) {
    super(message);
    this.name = 'OptionError';
    this.code = 'OPTION';
    Object.assign(this, details);
  }
}

export const DEFAULT_OPTIONS = Object.freeze({
  font: '',
  fontSize: 0,
  textLeading: 120,
  // task-287：字距 tracking（PS 单位 1/1000 em；0 / +25 / -25；0 = 不写 style.tracking）
  letterSpacing: 0,
  textDirection: 'keep',
  textColor: '#000000',
  antiAlias: 5,
  ppi: 0,
  textReplace: '',
  outputLabelIndex: false,
  docTemplate: 'no',
  dialogOverlayLabelGroups: '',
  dialogOverlayTolerance: 16,
  // task-306：安全涂白（SafeBubble/SafeText）——客户端 PSD MVP
  autoWhiten: false,
  whitenAlgorithm: 'bubble', // bubble（默认 SafeBubble→SafeText 回退）| text（仅文字）| hybrid（round23：混合引擎；无 state 固定 2 层，有 state 时导出 hybrid 方法层）
  whitenFill: 'bubble', // bubble（气泡底色众数色）| white（纯白）
  whitenLayerMode: 'singleGroup', // singleGroup（全部涂白一个「涂白」组）| perBox（每框与文字同组）
  whitenRange: '框内', // 涂白范围（逗号分隔分组名；默认仅框内）
  whitenSolidBg: true, // R19：纯色底涂白（D1 黑底/暗底等擦字回填底色）；调用方默认常开
  whitenExperimental: false, // task-51/R19/R25：pattern-bubble 整泡白填（实验性；默认关；旧值 true 仍可触发 S1，兼容）
  whitenTextureAuto: true, // R25：网点/半透明框自动修复（S1 ink-only-patch，保留底纹；调用方默认常开；engine 默认 false）
  whitenAutoOutside: null, // R25 追加：框外自动注记（null=auto：solidBg||textureAuto；true/false 显式开关；仅 D1/平涂/S1）
  whitenTolerance: 16,
  whitenContract: 2, // pt（按 effPpi 换算 px；0=不内缩）
  whitenSeedPad: 4, // px：仅用于找背景种子（ROI 不参与填充）
  whitenCacheDir: '', // task-313：预计算缓存根（export-browser）；autoWhiten 时命中复用
  whitenCacheImageSha256: null, // 原图文件 sha256（与预览缓存 key 一致；CLI 由原始图片字节计算）
  // R26（task-98）：涂白图层管理 state → PSD。
  // whitenExportAll=true：导出全部已生成层（隐藏层写入 PSD 并保留 hidden 标志）；false：只导出当前可见层。
  whitenExportAll: true,
  // whitenStateByPage：pageName → { state, generativeLayers, hybridLayers, hybridKey }
  // （CLI --whiten-state-map 读入；详见 resolveWhitenPagePlan）
  whitenStateByPage: null,
  // whitenState：直接 API 调用的单页 state（同 { state, generativeLayers, hybridLayers } 结构；pageName 匹配失败时兜底）
  whitenState: null,
  noLayerGroup: false,
  ignoreNoLabelImg: false,
  fontMode: 'replace',
  useFontInfo: true,
  fontWeightMode: 'auto', // 'auto' = B/H 用 fauxBold 近似；'off' = 不处理字重
  fontMap: null,
  defaultFont: 'SimSun',
  selectedFiles: [],
  selectedGroups: [],
  selectedLanguages: [],
  lang: '',
  langGroupLabels: false,
  langBreakGroups: [],
  match: 'auto',
  imageSuffix: '',
  imagesDir: '',
  fontsPath: '',
  returnBuffers: false,
  textOnly: false,
  width: 0,
  height: 0,
  strictMissingImages: false,
  rasterText: true,
  rasterFontMap: null,
});

export const ANTI_ALIAS_MAP = Object.freeze({ 1: 'none', 2: 'sharp', 3: 'crisp', 4: 'strong', 5: 'smooth' });
export const ANTI_ALIAS_NAMES = Object.freeze({ none: 1, sharp: 2, crisp: 3, strong: 4, smooth: 5 });
export const DIRECTION_MAP = Object.freeze({ 0: 'keep', 1: 'horizontal', 2: 'vertical' });
/** task-287：允许的字距 tracking 值（PS 1/1000 em；0 / +25 / -25） */
export const TRACKING_VALUES = Object.freeze([0, 25, -25]);

/**
 * 常见「显示名 → PostScript 名」别名表（PS 的 textItem.font / PSD style.font.name 要 PostScript 名）。
 * 仅做便利映射；找不到的字体名原样传给 PS（用户可在系统安装同名字体，或用 fontMap / --font 覆盖）。
 */
export const FONT_ALIASES = Object.freeze({
  黑体: 'SimHei',
  宋体: 'SimSun',
  新宋体: 'NSimSun',
  微软雅黑: 'MicrosoftYaHei',
  '微软雅黑 Light': 'MicrosoftYaHeiLight',
  楷体: 'KaiTi',
  仿宋: 'FangSong',
  等线: 'DengXian',
  华文黑体: 'STHeiti',
  华文宋体: 'STSong',
  华文楷体: 'STKaiti',
  华文细黑: 'STXihei',
  华文仿宋: 'STFangsong',
  华文中宋: 'STZhongsong',
  思源黑体: 'SourceHanSansCN',
  思源宋体: 'SourceHanSerifCN',
  苹方: 'PingFangSC',
  '苹方-简': 'PingFangSC',
  冬青黑体简体中文: 'HiraginoSansGB-W3',
  Meiryo: 'Meiryo',
  メイリオ: 'Meiryo',
  'MS ゴシック': 'MS-Gothic',
  'MS 明朝': 'MS-Mincho',
  游ゴシック: 'YuGothic',
  'Yu Gothic': 'YuGothic',
  Arial: 'ArialMT',
  'Times New Roman': 'TimesNewRomanPSMT',
  'Courier New': 'CourierNewPSMT',
  'Microsoft YaHei': 'MicrosoftYaHei',
  微软雅黑UI: 'MicrosoftYaHeiUI',
  Verdana: 'Verdana',
  Tahoma: 'Tahoma',
  Georgia: 'Georgia',
  Consolas: 'Consolas',
});

export function isNormalizedOptions(o) {
  return !!(o && typeof o === 'object' && o._normalized === true);
}

function boolish(v, def) {
  if (v === undefined || v === null) return def;
  if (typeof v === 'boolean') return v;
  if (typeof v === 'number') return v !== 0;
  const s = String(v).trim().toLowerCase();
  if (['true', '1', 'yes', 'on', 'y'].includes(s)) return true;
  if (['false', '0', 'no', 'off', 'n', ''].includes(s)) return false;
  return def;
}

/** R25 追加：三态开关（null=auto | true | false）；'auto'/''/非法值 → def（默认 null）。 */
function triboolish(v, def = null) {
  if (v === undefined || v === null) return def;
  if (typeof v === 'boolean') return v;
  if (typeof v === 'number') return v === 0 ? false : v === 1 ? true : def;
  const s = String(v).trim().toLowerCase();
  if (s === '' || s === 'auto' || s === 'default') return null;
  if (['true', '1', 'yes', 'on', 'y'].includes(s)) return true;
  if (['false', '0', 'no', 'off', 'n'].includes(s)) return false;
  return def;
}

function numish(v, def, name) {
  if (v === undefined || v === null || v === '') return def;
  const n = Number(v);
  if (!Number.isFinite(n)) throw new OptionError(`选项 ${name} 必须是数字，收到 ${JSON.stringify(v)}`);
  return n;
}

function round(v, digits = 2) {
  const m = 10 ** digits;
  return Math.round(v * m) / m;
}

/** 归一化/校验全部选项（返回带 `_normalized`、`_warnings`、`_replaceRules`、`_overlayGroups` 的对象）。 */
export function normalizeOptions(raw = {}) {
  const src = raw && typeof raw === 'object' ? raw : {};
  if (isNormalizedOptions(src)) return src;
  const warnings = [];
  const o = { ...DEFAULT_OPTIONS };

  o.font = src.font === undefined || src.font === null ? '' : String(src.font).trim();
  o.defaultFont = src.defaultFont === undefined || src.defaultFont === null ? DEFAULT_OPTIONS.defaultFont : String(src.defaultFont).trim() || 'SimSun';
  o.fontSize = numish(src.fontSize, DEFAULT_OPTIONS.fontSize, 'fontSize');
  if (o.fontSize < 0) throw new OptionError(`选项 fontSize 不能为负：${o.fontSize}`);
  o.textLeading = numish(src.textLeading, DEFAULT_OPTIONS.textLeading, 'textLeading');
  if (o.textLeading < 0) throw new OptionError(`选项 textLeading 不能为负：${o.textLeading}`);
  // task-287：字距 tracking（PS 1/1000 em；可选 0 / +25 / -25；也接受 "+25" 字符串）
  {
    const rawTrack = src.letterSpacing === undefined || src.letterSpacing === null || src.letterSpacing === ''
      ? (src.tracking === undefined || src.tracking === null || src.tracking === '' ? DEFAULT_OPTIONS.letterSpacing : src.tracking)
      : src.letterSpacing;
    const n = typeof rawTrack === 'number' ? rawTrack : Number(String(rawTrack).trim());
    if (!Number.isFinite(n) || !TRACKING_VALUES.includes(n)) {
      throw new OptionError(`选项 letterSpacing（字距）无效：${JSON.stringify(src.letterSpacing ?? src.tracking)}（可选 0 | 25 | -25，PS tracking 1/1000 em）`);
    }
    o.letterSpacing = n;
  }
  o.ppi = numish(src.ppi, DEFAULT_OPTIONS.ppi, 'ppi');
  if (o.ppi < 0) throw new OptionError(`选项 ppi 不能为负：${o.ppi}`);

  // 方向：keep / horizontal / vertical（也接受 PS 枚举 0/1/2 与中文）
  let dir = src.textDirection === undefined || src.textDirection === null || src.textDirection === '' ? DEFAULT_OPTIONS.textDirection : src.textDirection;
  if (typeof dir === 'number') dir = DIRECTION_MAP[dir] ?? null;
  if (typeof dir === 'string') {
    const map = {
      keep: 'keep', default: 'keep', 默认: 'keep', 保持: 'keep', 保持方向: 'keep', 不改变: 'keep',
      horizontal: 'horizontal', h: 'horizontal', 横排: 'horizontal', 横向: 'horizontal', 水平: 'horizontal',
      vertical: 'vertical', v: 'vertical', 竖排: 'vertical', 竖向: 'vertical', 垂直: 'vertical',
      0: 'keep', 1: 'horizontal', 2: 'vertical',
    };
    dir = map[String(dir).trim().toLowerCase()] ?? null;
  }
  if (!dir) throw new OptionError(`选项 textDirection 无效：${JSON.stringify(src.textDirection)}（可选 keep|horizontal|vertical）`);
  o.textDirection = dir;

  // 颜色
  let colorIn = src.textColor === undefined || src.textColor === null || src.textColor === '' ? DEFAULT_OPTIONS.textColor : src.textColor;
  if (colorIn === null || colorIn === false) colorIn = DEFAULT_OPTIONS.textColor;
  const color = parseHexColor(colorIn);
  if (!color) throw new OptionError(`选项 textColor 无效：${JSON.stringify(src.textColor)}（应为 #RRGGBB）`);
  o.textColor = '#' + [color.r, color.g, color.b].map((v) => v.toString(16).padStart(2, '0')).join('').toUpperCase();

  // 消除锯齿：0 关（不显式指定）；1..5 = none/sharp/crisp/strong/smooth
  let aa = src.antiAlias === undefined || src.antiAlias === null || src.antiAlias === '' ? DEFAULT_OPTIONS.antiAlias : src.antiAlias;
  if (typeof aa === 'string') {
    const s = aa.trim().toLowerCase();
    if (ANTI_ALIAS_NAMES[s] !== undefined) aa = ANTI_ALIAS_NAMES[s];
    else if (s === '0' || s === 'off' || s === 'disabled' || s === '关') aa = 0;
    else if (s === '无') aa = 1;
    else if (s === '锐利') aa = 2;
    else if (s === '犀利') aa = 3;
    else if (s === '浑厚') aa = 4;
    else if (s === '平滑') aa = 5;
  }
  aa = Number(aa);
  if (!Number.isInteger(aa) || aa < 0 || aa > 5) {
    throw new OptionError(`选项 antiAlias 无效：${JSON.stringify(src.antiAlias)}（0=关，1=无，2=锐利，3=犀利，4=浑厚，5=平滑）`);
  }
  o.antiAlias = aa;

  // 替换规则
  let rules = [];
  try {
    rules = parseTextReplace(src.textReplace === undefined ? DEFAULT_OPTIONS.textReplace : src.textReplace);
  } catch (e) {
    throw new OptionError(`选项 textReplace 无效：${e.message}`);
  }
  o.textReplace = typeof src.textReplace === 'string' ? src.textReplace : (src.textReplace ?? '');
  o._replaceRules = rules;

  // 文档模板：'no'（默认，无模板→自动字号+横排）；'ps-zh' / 'ps-en' = 内置「PS 默认模板」等效预设（实验性）；
  // 'auto' / 'custom' = PS 的 .psd 模板，本软件不支持 → 按 no 处理 + warning。
  const tmplRaw = src.docTemplate === undefined || src.docTemplate === null || src.docTemplate === '' ? DEFAULT_OPTIONS.docTemplate : String(src.docTemplate).toLowerCase();
  const tmplMap = {
    no: 'no', none: 'no', false: 'no', 0: 'no', auto: 'auto', custom: 'custom', 1: 'auto', 3: 'custom',
    'ps-zh': 'ps-zh', 'ps-zh-cn': 'ps-zh', 'zh': 'ps-zh', 'pscn': 'ps-zh',
    'ps-en': 'ps-en', 'en': 'ps-en', 'psen': 'ps-en',
  };
  const tmpl = tmplMap[tmplRaw];
  if (!tmpl) throw new OptionError(`选项 docTemplate 无效：${JSON.stringify(src.docTemplate)}（可选 no|auto|custom|ps-zh|ps-en）`);
  o.docTemplate = tmpl;
  if (tmpl === 'ps-zh' || tmpl === 'ps-en') {
    const zh = tmpl === 'ps-zh';
    // 「PS 默认模板」等效：zh.psd = SimHei 18pt 竖排 120%（实验性）；en.psd = ArialMT 18pt 横排 120%
    if (!o.font) o.font = zh ? 'SimHei' : 'ArialMT';
    if (o.fontSize === 0) o.fontSize = 18;
    if (o.textDirection === 'keep') o.textDirection = zh ? 'vertical' : 'horizontal';
    warnings.push(
      zh
        ? '已启用「PS 中文默认模板」预设等效：SimHei 18pt、竖排、行距 120%（竖排为实验性功能；模板的其余样式/分组模板不支持）'
        : '已启用「PS 英文默认模板」预设等效：ArialMT 18pt、横排、行距 120%（模板的其余样式/分组模板不支持）'
    );
  } else if (tmpl !== 'no') {
    warnings.push(`docTemplate=${tmpl}：本软件暂不支持 PS 文档模板（.psd 模板）；已按「无模板」处理 → 自动字号 = min(w,h)/90 px 等效，字体/颜色/行距用选项值`);
  }
  if (o.textDirection === 'vertical') {
    warnings.push('竖排（vertical）为实验性功能：ag-psd 对 vertical 文本层支持不完整，Photoshop 打开可能异常（竖排预渲染 bitmap 为近似；详见 docs/core-report.md）');
  }

  o.outputLabelIndex = boolish(src.outputLabelIndex, DEFAULT_OPTIONS.outputLabelIndex);
  o.noLayerGroup = boolish(src.noLayerGroup, DEFAULT_OPTIONS.noLayerGroup);
  o.ignoreNoLabelImg = boolish(src.ignoreNoLabelImg, DEFAULT_OPTIONS.ignoreNoLabelImg);
  o.returnBuffers = boolish(src.returnBuffers, DEFAULT_OPTIONS.returnBuffers);
  o.textOnly = boolish(src.textOnly, DEFAULT_OPTIONS.textOnly);
  o.strictMissingImages = boolish(src.strictMissingImages, DEFAULT_OPTIONS.strictMissingImages);
  o.rasterText = boolish(src.rasterText, DEFAULT_OPTIONS.rasterText);
  o.rasterFontMap = src.rasterFontMap && typeof src.rasterFontMap === 'object' ? src.rasterFontMap : null;
  if (o.rasterText && !rasterAvailable()) {
    warnings.push(
      `文字层光栅化不可用（@napi-rs/canvas 加载失败：${rasterLoadError() || '未安装'}）；PSD 文本层将没有预渲染 bitmap → Photoshop 打开后需 Update text layers 才显示文字`
    );
  }
  o.width = numish(src.width, DEFAULT_OPTIONS.width, 'width');
  o.height = numish(src.height, DEFAULT_OPTIONS.height, 'height');

  // 按框字体模式
  let fontMode = src.fontMode === undefined || src.fontMode === null || src.fontMode === '' ? DEFAULT_OPTIONS.fontMode : String(src.fontMode).toLowerCase();
  if (!['replace', 'original', 'global'].includes(fontMode)) {
    throw new OptionError(`选项 fontMode 无效：${JSON.stringify(src.fontMode)}（可选 replace|original|global）`);
  }
  if (src.useFontInfo !== undefined && !boolish(src.useFontInfo, true)) fontMode = 'global';
  o.fontMode = fontMode;
  o.useFontInfo = fontMode !== 'global';
  const fwm = src.fontWeightMode === undefined || src.fontWeightMode === null || src.fontWeightMode === '' ? DEFAULT_OPTIONS.fontWeightMode : String(src.fontWeightMode).toLowerCase();
  if (!['auto', 'faux', 'off', 'none'].includes(fwm)) throw new OptionError(`选项 fontWeightMode 无效：${JSON.stringify(src.fontWeightMode)}`);
  o.fontWeightMode = fwm === 'none' ? 'off' : fwm;
  o.fontMap = src.fontMap && typeof src.fontMap === 'object' ? src.fontMap : null;

  // 涂白
  const ogRaw = src.dialogOverlayLabelGroups === undefined || src.dialogOverlayLabelGroups === null ? '' : src.dialogOverlayLabelGroups;
  const ogList = (Array.isArray(ogRaw) ? ogRaw : String(ogRaw).split(',')).map((s) => String(s).trim()).filter((s) => s !== '');
  o.dialogOverlayLabelGroups = ogList.join(',');
  o._overlayGroups = ogList;
  o.dialogOverlayTolerance = numish(src.dialogOverlayTolerance, DEFAULT_OPTIONS.dialogOverlayTolerance, 'dialogOverlayTolerance');
  if (o.dialogOverlayTolerance < 0 || o.dialogOverlayTolerance > 255) throw new OptionError('选项 dialogOverlayTolerance 必须在 0..255 之间');

  // task-306：安全版涂白（autoWhiten）——旧 dialogOverlayLabelGroups 仅在 autoWhiten 未开时作为
  // direct-API 兼容路径（旧 overlay.test 仍可走旧 dialog-overlay 单层）；CLI/psd_export 把旧
  // `--overlay-groups` / dialogOverlayLabelGroups 迁移为 autoWhiten=true（安全算法）。
  o.autoWhiten = boolish(src.autoWhiten, DEFAULT_OPTIONS.autoWhiten);
  {
    const expRaw = src.whitenExperimental !== undefined ? src.whitenExperimental : src.experimentalWhiten;
    o.whitenExperimental = boolish(expRaw, DEFAULT_OPTIONS.whitenExperimental);
    // R25：网点/半透明框自动修复（S1 ink-only-patch；调用方默认 true）；兼容 textureAuto / whiten_texture_auto
    const texRaw = src.whitenTextureAuto !== undefined
      ? src.whitenTextureAuto
      : (src.textureAuto !== undefined ? src.textureAuto : src.whiten_texture_auto);
    o.whitenTextureAuto = boolish(texRaw, DEFAULT_OPTIONS.whitenTextureAuto);
    // R25 追加：框外自动注记（三态：null=auto | true=on | false=off）；兼容 autoOutside / whiten_auto_outside
    const autoOutRaw = src.whitenAutoOutside !== undefined
      ? src.whitenAutoOutside
      : (src.autoOutside !== undefined ? src.autoOutside : src.whiten_auto_outside);
    o.whitenAutoOutside = triboolish(autoOutRaw, DEFAULT_OPTIONS.whitenAutoOutside);
    // R19：纯色底涂白（默认 true；旧选项/DEFAULT 缺省均 true）；兼容 solidBg / whiten_solid_bg 别名
    const solidRaw = src.whitenSolidBg !== undefined
      ? src.whitenSolidBg
      : (src.solidBg !== undefined ? src.solidBg : src.whiten_solid_bg);
    o.whitenSolidBg = boolish(solidRaw, DEFAULT_OPTIONS.whitenSolidBg);
  }
  o.whitenCacheDir = src.whitenCacheDir === undefined || src.whitenCacheDir === null ? '' : String(src.whitenCacheDir);
  o.whitenCacheImageSha256 = src.whitenCacheImageSha256 === undefined || src.whitenCacheImageSha256 === null
    ? null : String(src.whitenCacheImageSha256).toLowerCase();
  // R26（task-98）：涂白图层管理 state / 全量导出（仅 psd-builder 内部与 CLI 使用）
  o.whitenExportAll = boolish(src.whitenExportAll, DEFAULT_OPTIONS.whitenExportAll);
  o.whitenStateByPage = src.whitenStateByPage && typeof src.whitenStateByPage === 'object' && !Array.isArray(src.whitenStateByPage)
    ? src.whitenStateByPage : (DEFAULT_OPTIONS.whitenStateByPage || null);
  o.whitenState = src.whitenState && typeof src.whitenState === 'object' && !Array.isArray(src.whitenState)
    ? src.whitenState : null;
  {
    const rangeRaw = src.whitenRange !== undefined && src.whitenRange !== null
      ? src.whitenRange
      : (src.autoWhitenGroups !== undefined && src.autoWhitenGroups !== null ? src.autoWhitenGroups : '');
    const list = (Array.isArray(rangeRaw) ? rangeRaw : String(rangeRaw).split(','))
      .map((s) => String(s).trim())
      .filter((s) => s !== '');
    o._whitenRange = list.length ? list : ['框内'];
    o.whitenRange = o._whitenRange.join(',');

    const algoRaw = src.whitenAlgorithm !== undefined && src.whitenAlgorithm !== null && src.whitenAlgorithm !== ''
      ? src.whitenAlgorithm
      : (src.whitenAlgo !== undefined ? src.whitenAlgo : DEFAULT_OPTIONS.whitenAlgorithm);
    const algo = String(algoRaw).trim().toLowerCase();
    if (!['bubble', 'text', 'hybrid'].includes(algo)) {
      throw new OptionError(`选项 whitenAlgorithm 无效：${JSON.stringify(algoRaw)}（可选 bubble|text|hybrid）`);
    }
    o.whitenAlgorithm = algo;

    const fillRaw = src.whitenFill !== undefined && src.whitenFill !== null && src.whitenFill !== ''
      ? src.whitenFill
      : DEFAULT_OPTIONS.whitenFill;
    const fill = String(fillRaw).trim().toLowerCase();
    if (!['bubble', 'white'].includes(fill)) {
      throw new OptionError(`选项 whitenFill 无效：${JSON.stringify(fillRaw)}（可选 bubble|white）`);
    }
    o.whitenFill = fill;

    const modeRaw = src.whitenLayerMode !== undefined && src.whitenLayerMode !== null && src.whitenLayerMode !== ''
      ? src.whitenLayerMode
      : (src.whitenMode !== undefined ? src.whitenMode : DEFAULT_OPTIONS.whitenLayerMode);
    const modeKey = String(modeRaw).trim().toLowerCase().replace(/[-_\s]/g, '');
    const modeMap = {
      singlegroup: 'singleGroup', single: 'singleGroup', group: 'singleGroup', all: 'singleGroup',
      perbox: 'perBox', box: 'perBox', each: 'perBox',
    };
    if (!modeMap[modeKey]) {
      throw new OptionError(`选项 whitenLayerMode 无效：${JSON.stringify(modeRaw)}（可选 singleGroup|perBox）`);
    }
    o.whitenLayerMode = modeMap[modeKey];

    const tolRaw = src.whitenTolerance !== undefined && src.whitenTolerance !== null && src.whitenTolerance !== ''
      ? src.whitenTolerance
      : (src.overlayTolerance !== undefined && src.overlayTolerance !== null && src.overlayTolerance !== ''
        ? src.overlayTolerance
        : src.dialogOverlayTolerance);
    o.whitenTolerance = numish(tolRaw, DEFAULT_OPTIONS.whitenTolerance, 'whitenTolerance');
    if (o.whitenTolerance < 0 || o.whitenTolerance > 255) throw new OptionError('选项 whitenTolerance 必须在 0..255 之间');
    o.dialogOverlayTolerance = o.whitenTolerance;

    o.whitenContract = numish(src.whitenContract, DEFAULT_OPTIONS.whitenContract, 'whitenContract');
    if (o.whitenContract < 0 || o.whitenContract > 50) throw new OptionError('选项 whitenContract 必须在 0..50 pt 之间');
    const seedPad = numish(src.whitenSeedPad, DEFAULT_OPTIONS.whitenSeedPad, 'whitenSeedPad');
    if (!Number.isInteger(seedPad) || seedPad < 0 || seedPad > 64) throw new OptionError('选项 whitenSeedPad 必须是 0..64 的整数');
    o.whitenSeedPad = seedPad;
    if (o.whitenExperimental && !o.autoWhiten) {
      warnings.push('涂白：whitenExperimental 仅在 autoWhiten=true 时生效（当前 autoWhiten=false，已忽略）');
    }
    if (o.whitenTextureAuto === false && !o.autoWhiten) {
      warnings.push('涂白：whitenTextureAuto 仅在 autoWhiten=true 时生效（当前 autoWhiten=false，已忽略）');
    }
    if (o.whitenAutoOutside !== null && !o.autoWhiten) {
      warnings.push('涂白：whitenAutoOutside 仅在 autoWhiten=true 时生效（当前 autoWhiten=false，已忽略）');
    }
    if (o.whitenSolidBg === false && !o.autoWhiten) {
      warnings.push('涂白：whitenSolidBg 仅在 autoWhiten=true 时生效（当前 autoWhiten=false，已忽略）');
    }
    if (o.whitenAlgorithm === 'hybrid' && !o.autoWhiten) {
      warnings.push('涂白：whitenAlgorithm=hybrid 仅在 autoWhiten=true 时生效（当前 autoWhiten=false，已忽略；不会生成 hybrid 2 层涂白）');
    }
    if (o.autoWhiten && ogList.length > 0) {
      warnings.push('涂白：已启用 autoWhiten；旧 dialogOverlayLabelGroups 已忽略，范围请用 whitenRange / autoWhitenGroups（默认 框内）');
    }
  }

  // 选择与输入
  o.selectedFiles = src.selectedFiles === undefined ? [] : src.selectedFiles;
  o.selectedGroups = src.selectedGroups === undefined ? [] : src.selectedGroups;
  o.selectedLanguages = src.selectedLanguages === undefined ? [] : src.selectedLanguages;
  o.lang = src.lang === undefined || src.lang === null ? '' : String(src.lang);
  o.langGroupLabels = boolish(src.langGroupLabels, DEFAULT_OPTIONS.langGroupLabels);
  o.langBreakGroups = Array.isArray(src.langBreakGroups)
    ? src.langBreakGroups.map((s) => String(s))
    : [];
  o.match = src.match === undefined || src.match === null || src.match === '' ? DEFAULT_OPTIONS.match : String(src.match).toLowerCase();
  if (!['auto', 'name', 'order'].includes(o.match)) throw new OptionError(`选项 match 无效：${JSON.stringify(src.match)}（可选 auto|name|order）`);
  o.imageSuffix = src.imageSuffix === undefined || src.imageSuffix === null ? '' : String(src.imageSuffix).trim();
  o.imagesDir = src.imagesDir === undefined || src.imagesDir === null ? '' : String(src.imagesDir);
  o.fontsPath = src.fontsPath === undefined || src.fontsPath === null ? '' : String(src.fontsPath);

  o._normalized = true;
  o._warnings = warnings;
  return o;
}

/** 显示名 → PostScript 名（内置别名表 + fontMap 覆盖）。 */
export function resolveFontName(name, options = {}) {
  const s = String(name ?? '').trim();
  if (!s) return null;
  const map = options.fontMap ? { ...FONT_ALIASES, ...options.fontMap } : FONT_ALIASES;
  if (map[s]) return map[s];
  const lower = s.toLowerCase();
  for (const k of Object.keys(map)) {
    if (k.toLowerCase() === lower) return map[k];
  }
  return s;
}

export function weightToFauxBold(weight, mode = 'auto') {
  if (mode === 'off') return false;
  const w = String(weight ?? '').trim().toUpperCase();
  return ['B', 'H', 'BOLD', 'HEAVY', 'BLACK'].includes(w);
}

/**
 * 按「替换字体 rf → 原文字体 of → 全局 font → defaultFont」选择每框字体。
 * fontMode: replace（默认） | original（of→全局） | global（仅全局）
 */
export function pickLabelFont(label, options) {
  const opts = isNormalizedOptions(options) ? options : normalizeOptions(options);
  const f = label && label.font ? label.font : null;
  let name = null;
  let weight = null;
  let source = null;
  if (opts.fontMode !== 'global' && f) {
    const rps = Array.isArray(f.rps) && f.rps.length ? f.rps[0] : null;
    const ops = Array.isArray(f.ops) && f.ops.length ? f.ops[0] : null;
    if (opts.fontMode === 'replace' && (rps || f.rf)) {
      // 带字体 txt 的 additive `rps`（PostScript 名）优先；没有则回退显示名 rf（再用别名表映射）
      name = rps || f.rf;
      weight = f.rw || f.ow || null;
      source = 'replacement';
    } else if (ops || f.of) {
      name = ops || f.of;
      weight = f.ow || null;
      source = 'original';
    }
  }
  if (!name && opts.font) {
    name = opts.font;
    weight = null;
    source = 'global';
  }
  if (!name) {
    name = opts.defaultFont || 'SimSun';
    weight = null;
    source = 'default';
  }
  const resolved = resolveFontName(name, opts) || name;
  const fauxBold = weightToFauxBold(weight, opts.fontWeightMode) && (source === 'replacement' || source === 'original');
  return { name: resolved, rawName: String(name), weight, source, fauxBold };
}

function computeFontSize(width, height, options, effPpi) {
  if (options.fontSize > 0) return round(options.fontSize, 2);
  const autoPx = Math.min(width, height) / 90;
  return round((autoPx * 72) / effPpi, 2);
}

function orderedGroupNames(labels, groupOrder) {
  const present = [];
  for (const l of labels) {
    const g = l.group === undefined || l.group === null ? '' : String(l.group);
    if (!present.includes(g)) present.push(g);
  }
  const out = [];
  for (const g of groupOrder || []) {
    if (present.includes(g) && !out.includes(g)) out.push(g);
  }
  for (const g of present) if (!out.includes(g)) out.push(g);
  return out;
}

function layerNameForText(content, idx) {
  const oneLine = String(content).replace(/\s*(?:\r\n|\r|\n)\s*/g, ' ').trim();
  if (!oneLine) return `#${idx}`;
  return oneLine.length > 200 ? oneLine.slice(0, 199) + '…' : oneLine;
}

// ---------------------------------------------------------------------------
// R26（task-98）：whiten state → PSD 图层顺序 / 可见性 / 全量导出 / 生成式层
// R27（task-101）：追加旧 hybrid 方法层（id = `hybrid:<label_key>`；hybrid-b→bubble，hybrid-a/n→text）。
//
// state 由导出浏览前端拥有（见 R26_IMPLEMENTATION_CONTRACT.md §2.1/2.3）；psd-builder 只读：
//   { version, categories:{bubble,text,solid,dot,generative}, master,
//     layers:{ id:{visible,order} }, orderByTarget:{ label_key:[id top→bottom] } }
// Safe 层 id = `safe:<label_key>`；生成式层 id 由后端给（如 `gen:<label_key>:<model>`）。
// hybrid 层 id = `hybrid:<label_key>`（来自 whiten-hybrid 缓存，R27）。
// 列表顶部 = PSD 最上层（= children 数组最后一项）；默认每框顺序 [generative..., hybrid, safe]。
// 旧 state 未列 hybrid 时默认插到该框第一个 safe 之前；未列出的生成式层（新生成）置顶。
// 有效可见 = categories[category]!==false && layers[id].visible!==false。
// 注意：state.master 只是「所有分类是否全开」的派生显示值（hybrid 总开关状态），不参与可见性计算；
// 否则关掉任意一个分类（mixed，master=false）会把其它仍开启分类的图层也隐藏。
// whitenExportAll=true：全部纳入（不可见层写 hidden 标志，保留隐藏状态）；
// whitenExportAll=false：只纳入有效可见层（隐藏层不写入 PSD）。
// ---------------------------------------------------------------------------

/** 把 `{state, generativeLayers, hybridLayers}` 信封 / 裸 state / state map 归一成单页计划；无 state 返回 null。 */
function resolveWhitenPagePlan(opts, pageName) {
  const byPage = opts && opts.whitenStateByPage && typeof opts.whitenStateByPage === 'object' ? opts.whitenStateByPage : null;
  let raw = null;
  if (byPage) {
    const name = String(pageName ?? '');
    if (name && byPage[name] !== undefined) raw = byPage[name];
    else if (byPage.pages && typeof byPage.pages === 'object' && name && byPage.pages[name] !== undefined) raw = byPage.pages[name];
  }
  if (raw === null && opts && opts.whitenState && typeof opts.whitenState === 'object') raw = opts.whitenState;
  if (!raw || typeof raw !== 'object') return null;
  // 信封：{ state, generativeLayers/generative_layers, baseDir }
  let state = null;
  let gens = null;
  let hybrids = null;
  let baseDir = '';
  let hybridKey = '';
  if (raw.state && typeof raw.state === 'object' && !Array.isArray(raw.state)) {
    state = raw.state;
    gens = raw.generativeLayers || raw.generative_layers || state.generativeLayers || state.generative_layers || null;
    hybrids = raw.hybridLayers || raw.hybrid_layers || state.hybridLayers || state.hybrid_layers || null;
    baseDir = typeof raw.baseDir === 'string' ? raw.baseDir : '';
    hybridKey = typeof raw.hybridKey === 'string' ? raw.hybridKey : (typeof raw.hybrid_key === 'string' ? raw.hybrid_key : '');
  } else if (raw.orderByTarget || raw.layers || raw.categories || raw.master !== undefined || raw.version !== undefined) {
    // 裸 state（直接 API / 测试）
    state = raw;
    gens = raw.generativeLayers || raw.generative_layers || null;
    hybrids = raw.hybridLayers || raw.hybrid_layers || null;
    baseDir = typeof raw.baseDir === 'string' ? raw.baseDir : '';
    hybridKey = typeof raw.hybridKey === 'string' ? raw.hybridKey : (typeof raw.hybrid_key === 'string' ? raw.hybrid_key : '');
  } else {
    return null;
  }
  if (!state || typeof state !== 'object') return null;
  return {
    state,
    generativeLayers: Array.isArray(gens) ? gens : null,
    hybridLayers: Array.isArray(hybrids) ? hybrids : null,
    hybridKey,
    baseDir,
  };
}

/** R26 §2.1 类别映射（Safe 层 record → 分类开关 key）。 */
export function safeLayerCategory(rec) {
  const r = rec && typeof rec === 'object' ? rec : {};
  const experiment = String(r.experiment ?? '').trim();
  const kind = String(r.experimentalKind ?? r.experimentKind ?? '').trim();
  if (experiment === 'ink-only-patch' || kind === 'screentone' || kind === 'translucent') return 'dot';
  if (experiment === 'dark-bright-erase' || experiment === 'solid-bg-fill'
    || kind === 'dark-bg-white-text' || kind === 'flat-bg-auto-text') return 'solid';
  if (experiment === 'pattern-bubble-fill') return 'bubble';
  if (String(r.algorithm ?? '').trim() === 'text') return 'text';
  return 'bubble';
}

/** R27：hybrid 层类型（'a' | 'b' | 'n'；未知 → ''）。算法优先，其次 hybridKind。 */
function hybridKindOf(rec) {
  const r = rec && typeof rec === 'object' ? rec : {};
  for (const raw of [r.algorithm, r.method, r.hybridKind, r.hybrid_kind]) {
    const text = String(raw ?? '').trim().toLowerCase();
    if (text === 'a' || text === 'b' || text === 'n') return text;
    if (text.startsWith('hybrid-')) {
      const suffix = text.slice('hybrid-'.length).trim();
      if (suffix === 'a' || suffix === 'b' || suffix === 'n') return suffix;
    }
  }
  return '';
}

/** R27 §1.1：hybrid-b → bubble；hybrid-a / hybrid-n → text。 */
export function hybridLayerCategory(rec) {
  const kind = hybridKindOf(rec);
  if (kind === 'b') return 'bubble';
  if (kind === 'a' || kind === 'n') return 'text';
  const category = String(rec && rec.category ? rec.category : '').trim();
  if (['bubble', 'text', 'solid', 'dot', 'generative'].includes(category)) return category;
  const algorithm = String((rec && (rec.algorithm ?? rec.method)) ?? '').trim().toLowerCase();
  // 未知 hybrid 变体按仅文字类处理（与前端 whitenHybridLayerCategoryOf 一致），不误判成气泡。
  if (algorithm.startsWith('hybrid')) return 'text';
  return 'bubble';
}

/** R27 §4.2 层名后缀（PS 层名 = `#NN ${label}`）。 */
export function hybridLayerLabel(rec) {
  const kind = hybridKindOf(rec);
  if (kind === 'b') return '混合模式（整泡）';
  if (kind === 'a') return '混合模式（仅文字）';
  if (kind === 'n') return '混合模式（仅文字·非气泡）';
  return '混合模式';
}

/** 读取生成式 manifest 记录 → PSD 图层对象（PNG 文件缺失/损坏只 warning，不使整页导出失败）。 */
function loadGenerativeEntries(plan, warnings) {
  const out = [];
  const list = plan && Array.isArray(plan.generativeLayers) ? plan.generativeLayers : [];
  if (!list.length) return out;
  const baseDir = plan && typeof plan.baseDir === 'string' && plan.baseDir ? plan.baseDir : '';
  const used = new Set();
  let seq = 0;
  for (const raw of list) {
    seq++;
    if (!raw || typeof raw !== 'object') continue;
    const rel = String(raw.abs_path || raw.absPath || raw.path || raw.file || '').trim();
    const id = String(raw.id ?? raw.gen_id ?? raw.genId ?? '').trim();
    if (!id) {
      warnings.push(`涂白（生成式）：第 ${seq} 条生成式层缺少 id，已跳过`);
      continue;
    }
    if (used.has(id)) {
      warnings.push(`涂白（生成式）：图层 id 重复（${id}），已跳过重复项`);
      continue;
    }
    if (!rel) {
      warnings.push(`涂白（生成式）：图层 ${id} 缺少文件路径，已跳过`);
      continue;
    }
    const file = path.isAbsolute(rel) ? rel : path.resolve(baseDir || process.cwd(), rel);
    let png;
    try {
      png = PNG.sync.read(fs.readFileSync(file));
    } catch (e) {
      warnings.push(`涂白（生成式）：图层 ${id} 读取失败（${e && e.message ? e.message : e}），已跳过`);
      continue;
    }
    let targetKey = String(raw.target_label_key ?? raw.targetLabelKey ?? raw.label_key ?? raw.labelKey ?? raw.targetKey ?? '').trim();
    if (!targetKey && id.startsWith('gen:')) targetKey = id.slice(4).split(':')[0];
    const numOr = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : (v !== undefined && v !== null && v !== '' && Number.isFinite(Number(v)) ? Number(v) : null));
    let left = numOr(raw.left ?? raw.x);
    let top = numOr(raw.top ?? raw.y);
    // 也接受 bbox {x0,y0,x1,y1} / {left,top,...}（bbox 只用于定位，尺寸一律以 PNG 实际像素为准 → 与 ag-psd 一致）
    if ((left === null || top === null) && raw.bbox && typeof raw.bbox === 'object' && !Array.isArray(raw.bbox)) {
      const l = numOr(raw.bbox.left ?? raw.bbox.x0 ?? raw.bbox.l);
      const t = numOr(raw.bbox.top ?? raw.bbox.y0 ?? raw.bbox.t);
      if (l !== null) left = l;
      if (t !== null) top = t;
    }
    if ((left === null || top === null) && Array.isArray(raw.bbox) && raw.bbox.length >= 2) {
      const l = numOr(raw.bbox[0]);
      const t = numOr(raw.bbox[1]);
      if (l !== null) left = l;
      if (t !== null) top = t;
    }
    if (left === null) left = 0;
    if (top === null) top = 0;
    const model = String(raw.model ?? '').trim();
    let idx = numOr(raw.index);
    if (idx === null && targetKey) {
      const m = /^(\d+)\|/.exec(targetKey);
      if (m) idx = Number(m[1]);
    }
    if (idx === null) idx = seq;
    const idxText = String(idx).padStart(2, '0');
    const fallbackName = `#${idxText} 生成式${model ? `（${model}）` : ''}`;
    const name = String(raw.name ?? raw.layerName ?? raw.layer_name ?? raw.title ?? fallbackName).trim() || fallbackName;
    const obj = {
      name,
      imageData: { width: png.width, height: png.height, data: new Uint8ClampedArray(png.data) },
      left,
      top,
      right: left + png.width,
      bottom: top + png.height,
      opacity: 1,
    };
    used.add(id);
    out.push({ id, kind: 'generative', targetKey, category: 'generative', obj, model });
  }
  return out;
}

/** R27：读取计划 hybridLayers → PSD 图层对象（PNG 文件缺失/损坏只 warning，不使整页导出失败）。 */
function loadHybridEntries(plan, warnings) {
  const out = [];
  const list = plan && Array.isArray(plan.hybridLayers) ? plan.hybridLayers : [];
  if (!list.length) return out;
  const baseDir = plan && typeof plan.baseDir === 'string' && plan.baseDir ? plan.baseDir : '';
  const used = new Set();
  const numOr = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : (v !== undefined && v !== null && v !== '' && Number.isFinite(Number(v)) ? Number(v) : null));
  let seq = 0;
  for (const raw of list) {
    seq++;
    if (!raw || typeof raw !== 'object') continue;
    const rel = String(raw.abs_path || raw.absPath || raw.path || raw.file || '').trim();
    let targetKey = String(raw.target_label_key ?? raw.targetLabelKey ?? raw.label_key ?? raw.labelKey ?? raw.targetKey ?? '').trim();
    let id = String(raw.id ?? raw.layer_id ?? raw.layerId ?? '').trim();
    if (!targetKey && id.startsWith('hybrid:')) targetKey = id.slice('hybrid:'.length);
    if (!id && targetKey) id = `hybrid:${targetKey}`;
    if (!id) {
      warnings.push(`涂白（混合模式）：第 ${seq} 条 hybrid 层缺少 id，已跳过`);
      continue;
    }
    if (used.has(id)) {
      warnings.push(`涂白（混合模式）：图层 id 重复（${id}），已跳过重复项`);
      continue;
    }
    if (!rel) {
      warnings.push(`涂白（混合模式）：图层 ${id} 缺少文件路径，已跳过`);
      continue;
    }
    const file = path.isAbsolute(rel) ? rel : path.resolve(baseDir || process.cwd(), rel);
    let png;
    try {
      png = PNG.sync.read(fs.readFileSync(file));
    } catch (e) {
      warnings.push(`涂白（混合模式）：图层 ${id} 读取失败（${e && e.message ? e.message : e}），已跳过`);
      continue;
    }
    let left = numOr(raw.left ?? raw.x);
    let top = numOr(raw.top ?? raw.y);
    if ((left === null || top === null) && raw.bbox && typeof raw.bbox === 'object' && !Array.isArray(raw.bbox)) {
      const l = numOr(raw.bbox.left ?? raw.bbox.x0 ?? raw.bbox.l);
      const t = numOr(raw.bbox.top ?? raw.bbox.y0 ?? raw.bbox.t);
      if (l !== null) left = l;
      if (t !== null) top = t;
    }
    if ((left === null || top === null) && Array.isArray(raw.bbox) && raw.bbox.length >= 2) {
      const l = numOr(raw.bbox[0]);
      const t = numOr(raw.bbox[1]);
      if (l !== null) left = l;
      if (t !== null) top = t;
    }
    if (left === null) left = 0;
    if (top === null) top = 0;
    const label = hybridLayerLabel(raw);
    let idx = numOr(raw.index ?? raw.i);
    if (idx === null && targetKey) {
      const m = /^(\d+)\|/.exec(targetKey);
      if (m) idx = Number(m[1]);
    }
    if (idx === null) idx = seq;
    const fallbackName = `#${String(idx).padStart(2, '0')} ${label}`;
    const name = String(raw.name ?? raw.layerName ?? raw.layer_name ?? raw.title ?? fallbackName).trim() || fallbackName;
    const obj = {
      name,
      imageData: { width: png.width, height: png.height, data: new Uint8ClampedArray(png.data) },
      left,
      top,
      right: left + png.width,
      bottom: top + png.height,
      opacity: 1,
    };
    used.add(id);
    out.push({
      id,
      kind: 'hybrid',
      targetKey,
      category: hybridLayerCategory(raw),
      algorithm: String(raw.algorithm ?? raw.method ?? '').trim(),
      hybridKind: hybridKindOf(raw),
      fallback: raw.fallback ?? null,
      obj,
    });
  }
  return out;
}

/**
 * 按 state 规划顺序/可见性（top→bottom 对齐界面；返回 PSD 用 bottom→top entries）。
 * @returns {{entries: Array<object>, orderedIds: string[], hiddenIds: string[], droppedIds: string[], includedIds: string[]}}
 */
export function planWhitenStateEntries({ state, exportAll, safeEntries, hybridEntries, genEntries, targetKeys, labels }) {
  const safeList = Array.isArray(safeEntries) ? safeEntries : [];
  const hybridList = Array.isArray(hybridEntries) ? hybridEntries : [];
  const genList = Array.isArray(genEntries) ? genEntries : [];
  const stateLayers = state && state.layers && typeof state.layers === 'object' ? state.layers : {};
  const orderByTarget = state && state.orderByTarget && typeof state.orderByTarget === 'object' ? state.orderByTarget : {};
  const categories = state && state.categories && typeof state.categories === 'object' ? state.categories : {};
  // R30：已删除的单独层不导出（仅删除该层，不动其它层/框）；重新生成/重算后恢复。
  const deletedLayerIds = new Set(
    state && Array.isArray(state.deletedLayers) ? state.deletedLayers.map(String) : [],
  );
  const effectiveVisible = (id, category) => {
    if (categories[category] === false) return false;
    const entry = stateLayers[id];
    if (entry && typeof entry === 'object' && entry.visible === false) return false;
    return true;
  };

  const all = [...safeList, ...hybridList, ...genList].filter((e) => !deletedLayerIds.has(e.id));
  const byTarget = new Map();
  const orphan = [];
  for (const e of all) {
    if (e.targetKey) {
      if (!byTarget.has(e.targetKey)) byTarget.set(e.targetKey, []);
      byTarget.get(e.targetKey).push(e);
    } else {
      orphan.push(e);
    }
  }

  // 目标顺序：页面 label 顺序 → Safe manifest 目标顺序 → orderByTarget 额外 key → 生成式/hybrid/Safe 层 key
  const targetOrder = [];
  const seenT = new Set();
  const pushT = (t) => {
    const key = String(t ?? '');
    if (key && !seenT.has(key)) { seenT.add(key); targetOrder.push(key); }
  };
  for (const l of labels || []) pushT(whitenLabelKey(l));
  for (const k of targetKeys || []) pushT(k);
  for (const k of Object.keys(orderByTarget)) pushT(k);
  for (const e of genList) pushT(e.targetKey);
  for (const e of hybridList) pushT(e.targetKey);
  for (const e of safeList) pushT(e.targetKey);

  const ordered = [];
  const placed = new Set();
  const kindOf = (e) => (e.kind === 'generative' ? 'generative' : e.kind === 'hybrid' ? 'hybrid' : 'safe');
  const orderNum = (e) => {
    const v = stateLayers[e.id] && typeof stateLayers[e.id] === 'object' ? stateLayers[e.id].order : undefined;
    return typeof v === 'number' && Number.isFinite(v) ? v : (v !== undefined && v !== null && v !== '' && Number.isFinite(Number(v)) ? Number(v) : null);
  };
  const sortRest = (arr) => arr.slice().sort((a, b) => {
    const ao = orderNum(a);
    const bo = orderNum(b);
    if (ao !== null && bo !== null && ao !== bo) return ao - bo;
    if ((ao !== null) !== (bo !== null)) return ao !== null ? -1 : 1;
    return 0;
  });
  // R30 默认覆盖优先级：生成式 → 气泡 → 纯色/暗底 → 网点补点 → 仅文字（顶部=最上层）
  const overlayPriority = (e) => {
    const c = e && e.category;
    if (c === 'generative') return 0;
    if (c === 'bubble') return 1;
    if (c === 'solid') return 2;
    if (c === 'dot') return 3;
    if (c === 'text') return 4;
    // 分类缺失时保持旧来源顺序：生成式 → hybrid → safe
    return kindOf(e) === 'generative' ? 0 : kindOf(e) === 'hybrid' ? 1.5 : 2.5;
  };
  // 同优先级：生成式/hybrid 在 Safe 之上（与 R27 默认 [生成式, hybrid, safe] 一致）
  const sourceRank = (e) => (kindOf(e) === 'safe' ? 1 : 0);
  const sortDefault = (arr) => sortRest(arr).sort((a, b) => {
    const priority = overlayPriority(a) - overlayPriority(b);
    return priority !== 0 ? priority : sourceRank(a) - sourceRank(b);
  });
  const pushEntry = (e) => { ordered.push(e); placed.add(e.id); };
  for (const t of targetOrder) {
    const list = byTarget.get(t) || [];
    if (!list.length) continue;
    const want = Array.isArray(orderByTarget[t]) ? orderByTarget[t].map(String) : [];
    const segStart = ordered.length;
    if (want.length) {
      // R27：未列入 orderByTarget 的生成式层（新生成）插到该框最顶部
      for (const e of sortRest(list.filter((x) => kindOf(x) === 'generative' && !want.includes(x.id) && !placed.has(x.id)))) pushEntry(e);
      // 已有 orderByTarget 顺序原样保留（top→bottom）
      for (const id of want) {
        const e = list.find((x) => x.id === id && !placed.has(x.id));
        if (e) pushEntry(e);
      }
      // R30：未列入 orderByTarget 的 hybrid / Safe 层按覆盖优先级插入（生成式已置顶）；
      // 同优先级 hybrid 在 Safe 之上；显式用户顺序仍原样保留。
      const unlisted = sortDefault(
        list.filter((x) => kindOf(x) !== 'generative' && !placed.has(x.id)),
      );
      for (const e of unlisted) {
        const priority = overlayPriority(e);
        const rank = kindOf(e) === 'hybrid' ? 0 : 1;
        let insertAt = ordered.length;
        for (let i = segStart; i < ordered.length; i++) {
          const cur = ordered[i];
          const curPriority = overlayPriority(cur);
          const curRank = kindOf(cur) === 'hybrid' ? 0 : 1;
          if (
            curPriority > priority ||
            (curPriority === priority && curRank > rank)
          ) {
            insertAt = i;
            break;
          }
        }
        ordered.splice(insertAt, 0, e);
        placed.add(e.id);
      }
    } else {
      // R30：旧 state 无该框顺序 / 新框 → 默认生成式 → 气泡 → 纯色/暗底 → 网点补点 → 仅文字
      for (const e of sortDefault(list.filter((x) => !placed.has(x.id)))) pushEntry(e);
    }
    // 防御：该框剩余层（未知 kind 等）追加到该框末尾
    for (const e of sortRest(list.filter((x) => !placed.has(x.id)))) pushEntry(e);
    // 已经列在 orderByTarget 中、但重复/不存在的 id 不再处理（重复 id 的层由 placed 防重）
  }
  // 无 targetKey 的层：同样按覆盖优先级默认排序
  for (const e of sortDefault(orphan.filter((x) => !placed.has(x.id)))) { ordered.push(e); placed.add(e.id); }
  // 防御：任何未放置的层（理论上不会发生）按其默认顺序追加
  for (const e of all) if (!placed.has(e.id)) { ordered.push(e); placed.add(e.id); }

  const hiddenIds = [];
  const droppedIds = [];
  const keptTop = [];
  for (const e of ordered) {
    const visible = effectiveVisible(e.id, e.category || 'bubble');
    if (!exportAll) {
      if (!visible) { droppedIds.push(e.id); continue; }
      keptTop.push(e);
    } else {
      if (!visible) { e.obj.hidden = true; hiddenIds.push(e.id); }
      else if (e.obj.hidden) delete e.obj.hidden;
      keptTop.push(e);
    }
  }
  const entries = keptTop.slice().reverse(); // PSD children 顺序：bottom → top
  return {
    entries,
    orderedIds: ordered.map((e) => e.id), // 界面顺序（top → bottom）
    includedIds: entries.slice().reverse().map((e) => e.id),
    hiddenIds,
    droppedIds,
  };
}

/**
 * 生成一页 PSD。
 * @param {object} args
 * @param {{width:number,height:number,data:Uint8ClampedArray}} args.image 背景图
 * @param {Array<object>} args.labels 已按 selectedGroups 过滤的 label 列表（含 font, pos, i, x, y, group, contents）
 * @param {Array<object>} [args.allLabels] 未过滤的全部 label（用于涂白，PS 语义：涂白不受分组选择影响）
 * @param {string[]} [args.groupOrder] 分组顺序（通常 = 文本头里的 groups）
 * @param {object} [args.options]
 * @param {string} [args.pageName]
 */
export function buildPagePsd({ image, labels, allLabels, groupOrder, options, pageName = '' } = {}) {
  if (!image || !image.width || !image.height || !image.data) throw new Error('buildPagePsd: image 必须是 {width,height,data}');
  const opts = isNormalizedOptions(options) ? options : normalizeOptions(options);
  const warnings = [...(opts._warnings || [])];
  let warnedVertical = false;
  const warnVerticalOnce = () => {
    if (warnedVertical) return;
    warnedVertical = true;
    warnings.push('竖排（vertical）为实验性功能：ag-psd 对 vertical 文本层支持不完整，Photoshop 打开可能异常（竖排预渲染 bitmap 为近似；详见 docs/core-report.md）');
  };
  const { width, height, data } = image;
  if (data.length !== width * height * 4) throw new Error(`buildPagePsd: image.data 长度 ${data.length} 与 ${width}x${height} 不符`);
  const all = Array.isArray(allLabels) ? allLabels : labels || [];
  const selected = Array.isArray(labels) ? labels : [];
  const effPpi = opts.ppi > 0 ? opts.ppi : 72;
  const fontSize = computeFontSize(width, height, opts, effPpi);
  const color = parseHexColor(opts.textColor) || { r: 0, g: 0, b: 0 };
  const aa = opts.antiAlias === 0 ? undefined : ANTI_ALIAS_MAP[opts.antiAlias];
  /**
   * task-287：方向改为**逐框**决定：
   * - `vertical` / `horizontal`：强制统一；
   * - `keep`（默认，= 跟随项目）：按框 bbox 的**像素**宽高判定——
   *   **高 ≥ 宽 → 竖排**，高 < 宽 → 横排（与前端嵌字预览 `resolveTypesetOrientation` 同规则、
   *   同相对容差：max(w,h) × 1e-4）；框没有像素尺寸信息 → 横排兜底（与旧行为兼容）。
   *   框的像素尺寸来源：label 上可带的 `left/top/right/bottom` 或 `bbox` / `box` 归一化矩形
   *   （× 页面像素尺寸），或 `pixelBox`；`textDirection` 强制时忽略。
   */
  const isVerticalBox = (label) => {
    // task-305：客户端 PSD 的标签来自 LabelPlus 文本（只有 x/y 锚点）→ 字体标签 `#MOEFLOW-FONTS`
    // 里可带 `font.box`（归一化 [l,t,r,b]）/ `font.bbox`，由 python exporting 从 source.vertices_json 写入。
    const fontBox =
      label && typeof label === 'object' && label.font && typeof label.font === 'object'
        ? label.font.box || label.font.bbox || null
        : null;
    let raw = label && typeof label === 'object' ? (label.bbox || label.box || fontBox || null) : null;
    // task-305：也接受 [l,t,r,b] 数组（psd-studio 的 font.box 归一化后是对象；未归一化的原始标签是数组）
    if (Array.isArray(raw) && raw.length === 4 && raw.every((n) => typeof n === 'number' && Number.isFinite(n))) {
      raw = { left: raw[0], top: raw[1], right: raw[2], bottom: raw[3] };
    }
    let w = 0;
    let h = 0;
    const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null);
    // 1) 归一化矩形（× 页面像素宽高 → 像素宽高；页面尺寸未知时退化为归一化宽高）
    const rectSource = raw || label || {};
    const l = num(rectSource.left ?? rectSource.l ?? rectSource.x0);
    const t = num(rectSource.top ?? rectSource.t ?? rectSource.y0);
    const r = num(rectSource.right ?? rectSource.r ?? rectSource.x1);
    const b = num(rectSource.bottom ?? rectSource.b ?? rectSource.y1);
    if (l !== null && t !== null && r !== null && b !== null) {
      const norm = !raw && (r > 1 || b > 1 || l > 1 || t > 1);
      w = norm ? r - l : (r - l) * width;
      h = norm ? b - t : (b - t) * height;
    }
    // 2) 显式像素框
    const px = label && typeof label === 'object' ? (label.pixelBox || (label.bbox && label.bbox.pixelBox) || null) : null;
    if ((!(w > 0) || !(h > 0)) && px && typeof px === 'object') {
      const pl = num(px.left ?? px.l);
      const pt = num(px.top ?? px.t);
      const pr = num(px.right ?? px.r);
      const pb = num(px.bottom ?? px.b);
      if (pl !== null && pt !== null && pr !== null && pb !== null) {
        w = pr - pl;
        h = pb - pt;
      }
    }
    if (!(w > 0) || !(h > 0)) return false;
    const tieTolerance = Math.max(1e-6, Math.max(w, h) * 1e-4);
    return h + tieTolerance >= w;
  };
  /**
   * task-305：keep（跟随项目）时的逐框方向优先级：
   *   1) **手动方向**（嵌字模式点「切换为横排/竖排」持久化到 source.text_direction）：
   *      `label.manualOrientation` / `label.manual_orientation` / `label.orientation` / `label.textDirection`
   *      （也接受字体标签里带的 `label.font.dir`）→ 'horizontal' | 'vertical'；
   *   2) 否按框 bbox 像素宽高：高 ≥ 宽 → 竖排；无 bbox → 横排兜底。
   * 强制 `textDirection: 'vertical' | 'horizontal'`（导出设置「文字方向=竖排/横排」）时**忽略**手动值。
   */
  const manualOrientationOf = (label) => {
    if (!label || typeof label !== 'object') return null;
    const candidates = [
      label.manualOrientation,
      label.manual_orientation,
      label.orientation,
      label.textDirection,
      label.text_direction,
      label.dir,
      label.font && typeof label.font === 'object' ? label.font.dir : null,
    ];
    for (const raw of candidates) {
      const s = String(raw ?? '').trim().toLowerCase();
      if (s === 'horizontal' || s === 'vertical') return s;
    }
    return null;
  };
  const resolveOrientation = (label) => {
    if (opts.textDirection === 'vertical') return 'vertical';
    if (opts.textDirection === 'horizontal') return 'horizontal';
    const manual = manualOrientationOf(label);
    if (manual) return manual;
    return isVerticalBox(label) ? 'vertical' : 'horizontal';
  };
  // task-287：字距 tracking（0 / 25 / -25；PS 1/1000 em）→ 写入文字层 style.tracking（0 = 不写）
  const tracking = opts.letterSpacing || 0;
  const doRaster = opts.rasterText !== false && rasterAvailable();
  const pxFontSize = (fontSize * effPpi) / 72;
  const leadingRatio = opts.textLeading > 0 ? opts.textLeading / 100 : 1.2;
  const leadingPx = pxFontSize * leadingRatio;
  const rasterInfo = new Map();
  let rasterizedLayers = 0;
  const rasterWarnings = [];

  /** 给文本层挂上预渲染 bitmap（layer.left/top/right/bottom + imageData；text 块不动 → 仍是 TEXT 层）。 */
  const attachRaster = (layer, spec) => {
    if (!doRaster) return null;
    let r = null;
    try {
      r = rasterizeTextLayer({
        text: spec.text,
        fontName: spec.fontName,
        fontSizePx: pxFontSize,
        color: spec.color || color,
        bold: !!spec.bold,
        leadingPx,
        orientation: spec.orientation || 'horizontal',
        tracking,
        tx: spec.tx,
        ty: spec.ty,
        pageWidth: width,
        pageHeight: height,
        rasterFontMap: opts.rasterFontMap,
      });
    } catch (e) {
      rasterWarnings.push(`光栅化失败（${spec.fontName} / ${String(spec.text).slice(0, 12)}）：${e.message}`);
      return null;
    }
    if (!r) {
      rasterWarnings.push(`光栅化：文字层「${String(spec.text).slice(0, 20)}」没有生成 bitmap（空渲染或字体缺字）；PS 打开后需 Update text layers 才显示`);
      return null;
    }
    layer.left = r.left;
    layer.top = r.top;
    layer.right = r.right;
    layer.bottom = r.bottom;
    layer.imageData = r.imageData;
    rasterInfo.set(layer, r);
    rasterizedLayers++;
    for (const w of r.warnings) if (!rasterWarnings.includes(w)) rasterWarnings.push(w);
    return r;
  };

  const warningsBefore = warnings.length;
  // ---- 涂白 ----
  // task-306：autoWhiten=true 走安全版（SafeBubble/SafeText，每框独立层）；
  // 旧的 dialogOverlayLabelGroups 仅在没有 autoWhiten 时作为 direct-API 兼容路径保留旧单层
  // （CLI --overlay-groups / psd_export 旧字段会迁移成 autoWhiten=true）。
  // R26（task-98）：本页存在导出浏览 whiten state 时，按 state 导出「涂白」组（Safe 层 + 生成式层）：
  // 顺序/可见性来自 state；即使 autoWhiten=false 也复用已生成的 Safe 缓存层（无缓存则只导出生成式层）。
  const pageWhitenPlan = resolveWhitenPagePlan(opts, pageName);
  const stateMode = !!pageWhitenPlan;
  const whitenState = stateMode ? pageWhitenPlan.state : null;
  const whitenExportAll = opts.whitenExportAll !== false;
  const stateOnlyCache = stateMode && opts.autoWhiten !== true;
  const useNewWhiten = opts.autoWhiten === true || stateMode;
  // Round23：hybrid = 混合引擎（B+ / A+ / N），固定输出 2 层涂白（整泡 + 仅文字）。
  // R26：state 里的层是 Safe 每框层（+ 生成式），hybrid 的 2 层不适用 → state 模式强制 Safe 路径。
  const hybridActive = useNewWhiten && opts.whitenAlgorithm === 'hybrid' && !stateMode;
  // R25 追加：框外自动注记解析（与 whiten-cache normalize / core 同规则：auto=null → solidBg||textureAuto）
  const whitenAutoOutsideResolved = opts.whitenAutoOutside === null
    ? !!(opts.whitenSolidBg || opts.whitenTextureAuto)
    : !!opts.whitenAutoOutside;
  const whitenAutoOutsideMode = opts.whitenAutoOutside === null ? 'auto' : (opts.whitenAutoOutside ? 'on' : 'off');
  const legacyOverlayGroups = !useNewWhiten && opts._overlayGroups && opts._overlayGroups.length > 0 ? opts._overlayGroups : [];
  const multiLangActive = !!(opts.langGroupLabels && (opts.langBreakGroups || []).length > 0);
  // R26：state 模式下「涂白」组内层顺序必须与界面清单一致 → 固定 singleGroup（perBox 会把层拆进文字组）。
  let perBoxActive = useNewWhiten && !hybridActive && opts.whitenLayerMode === 'perBox' && !stateMode;
  if (stateMode && opts.whitenAlgorithm === 'hybrid') {
    warnings.push('涂白：本页存在 whiten state（导出浏览图层管理）→ 按 state 的 Safe 每框层 + hybrid 方法层 + 生成式层导出，忽略 hybrid 算法（不再额外生成旧 hybrid 2 层）');
  }
  if (stateMode && opts.whitenLayerMode === 'perBox') {
    warnings.push('涂白：本页存在 whiten state → 固定 singleGroup（「涂白」组内层顺序与导出浏览清单一致），忽略 whitenLayerMode=perBox');
  }
  if (perBoxActive && multiLangActive) {
    warnings.push('涂白：多语言 PSD 不支持「与对应文字框同组」(perBox) → 已回退 singleGroup（全部涂白一个「涂白」组）');
    perBoxActive = false;
  }
  if (perBoxActive && opts.noLayerGroup) {
    warnings.push('涂白：noLayerGroup=true 时 perBox 不适用 → 已回退 singleGroup（全部涂白一个「涂白」组）');
    perBoxActive = false;
  }
  // Round23：hybrid 的图层语义固定为 singleGroup/2 层；perBox 不适用，noLayerGroup 只影响文字层。
  if (hybridActive && opts.whitenLayerMode === 'perBox') {
    warnings.push('涂白：hybrid 固定输出 2 层（「涂白」组内：整泡 hybrid-b 在下、仅文字 hybrid-a/n 在上），whitenLayerMode=perBox 不适用 → 已忽略并按 singleGroup/2 层输出');
  }
  if (hybridActive && opts.noLayerGroup) {
    warnings.push('涂白：hybrid 固定输出「涂白」组内 2 层；noLayerGroup 仅影响文字层，不影响 hybrid 涂白组');
  }
  // Round23：Safe-only 参数不参与 hybrid；显式非默认值时给出 warning（默认值不提示，避免正常 hybrid 导出刷屏）。
  const ignoredSafeWhitenOptions = [];
  if (hybridActive) {
    if (opts.whitenRange !== DEFAULT_OPTIONS.whitenRange) ignoredSafeWhitenOptions.push(`whitenRange=${opts.whitenRange}`);
    if (opts.whitenFill !== DEFAULT_OPTIONS.whitenFill) ignoredSafeWhitenOptions.push(`whitenFill=${opts.whitenFill}`);
    if (opts.whitenExperimental !== DEFAULT_OPTIONS.whitenExperimental) ignoredSafeWhitenOptions.push(`whitenExperimental=${opts.whitenExperimental}`);
    if (opts.whitenSolidBg !== DEFAULT_OPTIONS.whitenSolidBg) ignoredSafeWhitenOptions.push(`whitenSolidBg=${opts.whitenSolidBg}`);
    if (opts.whitenTextureAuto !== DEFAULT_OPTIONS.whitenTextureAuto) ignoredSafeWhitenOptions.push(`whitenTextureAuto=${opts.whitenTextureAuto}`);
    if (opts.whitenAutoOutside !== DEFAULT_OPTIONS.whitenAutoOutside) ignoredSafeWhitenOptions.push(`whitenAutoOutside=${opts.whitenAutoOutside}`);
    if (opts.whitenContract !== DEFAULT_OPTIONS.whitenContract) ignoredSafeWhitenOptions.push(`whitenContract=${opts.whitenContract}`);
    if (opts.whitenSeedPad !== DEFAULT_OPTIONS.whitenSeedPad) ignoredSafeWhitenOptions.push(`whitenSeedPad=${opts.whitenSeedPad}`);
    if (opts.whitenTolerance !== DEFAULT_OPTIONS.whitenTolerance) ignoredSafeWhitenOptions.push(`whitenTolerance=${opts.whitenTolerance}`);
    if (ignoredSafeWhitenOptions.length) {
      warnings.push(`涂白：hybrid 固定处理全部 labels（框内+框外，与导出浏览 hybrid 预览一致），Safe-only 参数已忽略：${ignoredSafeWhitenOptions.join('、')}`);
    }
    if (opts.whitenCacheDir) {
      warnings.push('涂白：hybrid 不走 Safe 涂白缓存（whitenCacheDir / whitenCacheImageSha256 已忽略，不读不写导出缓存）');
    }
  }
  let overlayLayer = null;
  let compositeData = data;
  let overlayWarnings = [];
  let overlayInfo = { enabled: false, filledPixels: 0, regions: 0, mode: 'none' };
  let whitenResult = null;
  let hybridInfo = null;
  let whitenStateInfo = null;
  const whitenEntries = [];
  const whitenByKey = new Map();
  // task-51：每框文字颜色（仅实验 D1 等给出；无则沿用全局 opts.textColor）
  const whitenTextColorByKey = new Map();
  if (hybridActive) {
    // Round23：hybrid 导出——复用导出浏览 hybrid 预览引擎（runHybridPage），输入全部 labels。
    // 约定：不传 rangeGroups（= 全部组），不读不写 Safe whiten cache；Safe-only 参数不参与。
    const whitenStart = Date.now();
    const hybridResult = runHybridPage({ image, labels: all });
    const grouped = mergeHybridLayersForExport({ width, height, layers: hybridResult.layers });
    // 仅当 hybrid 至少接受 1 框时才写入 2 层（含「某类为空」的透明占位层）；
    // 全部 skip / 彩色页 / 无目标（accepted=0）→ 不 push 任何层、不建「涂白」组、不合成。
    const hybridAccepted = grouped.accepted > 0;
    if (hybridAccepted) {
      for (const rec of grouped.layers) {
        const obj = {
          name: rec.name,
          imageData: rec.imageData,
          left: rec.left,
          top: rec.top,
          right: rec.right,
          bottom: rec.bottom,
          opacity: 1,
        };
        whitenEntries.push({ rec, obj });
      }
    }
    const hybridWarnings = Array.isArray(hybridResult.warnings) ? [...hybridResult.warnings] : [];
    overlayWarnings.push(...hybridWarnings);
    if (whitenEntries.length > 0) {
      // 固定 2 层：先 B（整泡），再 A/N（仅文字）→ 与预览 overlay 的 B→A→N 顺序等价。
      compositeData = new Uint8ClampedArray(data);
      for (const entry of whitenEntries) alphaOver(compositeData, width, height, entry.obj);
    } else {
      overlayWarnings.push('涂白：hybrid 本页没有任何接受框（全部跳过/彩色页守卫/无目标），未创建「涂白」层/组');
    }
    const boxSummaries = hybridResult.layers.map((l) => ({
      index: l.index,
      slid: l.slid ?? null,
      rank: l.rank ?? null,
      group: l.group,
      labelKey: l.labelKey,
      algorithm: l.algorithm,
      fallback: l.fallback || null,
      hybridKind: l.hybridKind || null,
      experimentKind: l.experimentKind || null,
      fill: l.fillHex || l.fill || null,
      fillMode: l.fillMode || null,
      maskPx: l.maskPx,
      inkPx: l.inkPx ?? null,
      inkRemovedPx: l.inkRemovedPx ?? null,
      residualInkPx: l.residualInkPx ?? null,
      coverage: l.coverage ?? null,
      bbox: { x0: l.left, y0: l.top, x1: l.right, y1: l.bottom },
      reason: l.reason || null,
    }));
    const layerSummaries = hybridAccepted ? grouped.layers.map((l) => ({
      name: l.name,
      kind: l.key,
      algorithm: l.algorithm,
      algorithms: l.algorithms,
      empty: !!l.empty,
      maskPx: l.maskPx,
      sourceMaskPx: l.sourceMaskPx,
      sourceLayers: l.sourceLayers,
      bbox: { x0: l.left, y0: l.top, x1: l.right, y1: l.bottom },
      left: l.left,
      top: l.top,
      right: l.right,
      bottom: l.bottom,
    })) : [];
    const layerNames = layerSummaries.map((l) => l.name);
    const hybridVersion = hybridResult.version || HYBRID_VERSION;
    const layerCount = whitenEntries.length;
    const rangeGroups = Array.isArray(hybridResult.range) ? hybridResult.range : [];
    hybridInfo = {
      enabled: true,
      mode: 'whiten',
      version: hybridVersion,
      previewAlgorithm: HYBRID_PREVIEW,
      algorithm: 'hybrid',
      engine: 'hybrid',
      layerMode: 'singleGroup',
      whitenLayerCount: layerCount,
      layerNames,
      range: rangeGroups,
      pageChroma: hybridResult.pageChroma,
      pageColorBlocked: !!hybridResult.pageColorBlocked,
      targets: hybridResult.targets,
      acceptedBoxes: boxSummaries.length,
      boxes: boxSummaries,
      layers: layerSummaries,
      skipped: hybridResult.skipped || [],
      warnings: hybridWarnings,
      partial: !!hybridResult.partial,
      whitenCacheHit: null,
      whitenCacheKey: null,
      whitenMs: Date.now() - whitenStart,
    };
    overlayInfo = {
      enabled: true,
      mode: 'whiten',
      version: hybridVersion,
      algorithmVersion: hybridVersion,
      algorithm: 'hybrid',
      previewAlgorithm: HYBRID_PREVIEW,
      engine: 'hybrid',
      layerMode: 'singleGroup',
      whitenLayerCount: layerCount,
      layerNames,
      // Safe-only 字段在 hybrid 下不适用，显式置 null，避免被误读为生效值。
      fill: null,
      solidBg: null,
      experimental: null,
      textureAuto: null,
      autoOutside: null,
      range: rangeGroups.join(','),
      rangeGroups,
      pageChroma: hybridResult.pageChroma,
      pageColorBlocked: !!hybridResult.pageColorBlocked,
      partial: !!hybridResult.partial,
      layers: layerSummaries,
      boxes: boxSummaries,
      targets: hybridResult.targets,
      acceptedBoxes: boxSummaries.length,
      skipped: hybridResult.skipped || [],
      filledPixels: layerSummaries.reduce((n, l) => n + (l.maskPx || 0), 0),
      regions: layerCount,
      warnings: hybridWarnings,
      ignoredSafeOptions: [...ignoredSafeWhitenOptions],
      whitenCacheIgnored: !!opts.whitenCacheDir,
      whitenCacheHit: null,
      whitenCacheKey: null,
      whitenMs: Date.now() - whitenStart,
      hybrid: { ...hybridInfo },
    };
  } else if (useNewWhiten) {
    const whitenStart = Date.now();
    // R26：state 模式只用 Safe 每框层（hybrid 无逐框层 → 按 bubble 重新取/算 Safe 缓存）。
    const safeWhitenAlgorithm = stateMode && opts.whitenAlgorithm === 'hybrid' ? 'bubble' : opts.whitenAlgorithm;
    let cachePlan = null;
    let cacheHit = false;
    if (opts.whitenCacheDir && opts.whitenCacheImageSha256) {
      try {
        cachePlan = buildWhitenCachePlan({
          image: { sha256: opts.whitenCacheImageSha256, width, height },
          labels: all,
          whiten: {
            algorithm: safeWhitenAlgorithm,
            fill: opts.whitenFill,
            solidBg: opts.whitenSolidBg,
            experimental: opts.whitenExperimental,
            textureAuto: opts.whitenTextureAuto,
            autoOutside: opts.whitenAutoOutside,
            tolerance: opts.whitenTolerance,
            contract: opts.whitenContract,
            seedPad: opts.whitenSeedPad,
            rangeGroups: opts._whitenRange && opts._whitenRange.length ? opts._whitenRange : ['框内'],
          },
          effPpi,
        });
      } catch (e) {
        cachePlan = null;
        overlayWarnings.push(`涂白缓存：签名失败（${e && e.message ? e.message : e}），本次不使用缓存`);
      }
    }
    if (cachePlan) {
      try {
        const cached = loadWhitenCacheForExport({ cacheRoot: opts.whitenCacheDir, plan: cachePlan });
        if (cached.hit && cached.result) {
          whitenResult = cached.result;
          cacheHit = true;
        }
      } catch (e) {
        overlayWarnings.push(`涂白缓存：读取失败（${e && e.message ? e.message : e}），改为现算`);
      }
    }
    // R26：autoWhiten=false 但本页有 whiten state → 只复用已生成的 Safe 缓存（不重新跑 Safe 算法）。
    if (!whitenResult && stateOnlyCache) {
      whitenResult = {
        layers: [],
        warnings: [],
        info: {
          enabled: false, version: null, algorithm: safeWhitenAlgorithm, fill: opts.whitenFill,
          solidBg: !!opts.whitenSolidBg, experimental: !!opts.whitenExperimental,
          textureAuto: !!opts.whitenTextureAuto, autoOutside: whitenAutoOutsideResolved,
          autoOutsideMode: whitenAutoOutsideMode, range: opts.whitenRange,
          layers: [], targets: 0, skipped: [], targetsList: [],
        },
        targetsList: [],
        targets: 0,
        skipped: [],
      };
      overlayWarnings.push('涂白：本页有 whiten state 但未启用 autoWhiten 且当前设置没有已生成的 Safe 缓存 → 仅按 state 导出生成式层与 hybrid 层（不重新计算 Safe 涂白）');
    }
    if (!whitenResult) {
    const contractPx = Math.max(0, Math.round((Number(opts.whitenContract) || 0) * effPpi / 72));
    whitenResult = runPageWhiten({
      image,
      labels: all,
      rangeGroups: opts._whitenRange && opts._whitenRange.length ? opts._whitenRange : ['框内'],
      options: {
        algorithm: safeWhitenAlgorithm,
        fill: opts.whitenFill,
        solidBg: opts.whitenSolidBg,
        experimental: opts.whitenExperimental,
        textureAuto: opts.whitenTextureAuto,
        autoOutside: opts.whitenAutoOutside,
        tolerance: opts.whitenTolerance,
        contractPx,
        seedPadPx: opts.whitenSeedPad,
      },
    });
      // R25 追加（lead 裁决）：fresh 结果同样剔除「框外自动尝试但未接受」的统计，避免污染 overlay.targets/skipped
      // 与 whiten metadata，并与 cache-hit（manifest/load 已过滤）保持一致。signature/key 不受影响。
      whitenResult = retainWhitenTargets({
        settings: {
          range: opts._whitenRange && opts._whitenRange.length ? opts._whitenRange : ['框内'],
          autoOutsideResolved: whitenAutoOutsideResolved,
        },
        result: whitenResult,
      });
      if (cachePlan && (opts.autoWhiten || stateMode)) {
        try {
          writeWhitenCacheEntry({
            cacheRoot: opts.whitenCacheDir,
            plan: cachePlan,
            imageSha256: opts.whitenCacheImageSha256,
            image,
            result: whitenResult,
            projectId: opts.whitenCacheProjectId || null,
            fileId: opts.whitenCacheFileId || null,
            durationMs: Date.now() - whitenStart,
          });
        } catch (e) {
          overlayWarnings.push(`涂白缓存：写入失败（${e && e.message ? e.message : e}），不影响本次导出`);
        }
      }
    }
    // R25：whiten metadata 必须输出 textureAuto；旧 core 未返回时按调用方设置补齐（新/缓存路径已自带）
    if (whitenResult && whitenResult.info && whitenResult.info.textureAuto === undefined) {
      whitenResult.info = { ...whitenResult.info, textureAuto: !!opts.whitenTextureAuto };
    }
    // R25 追加：框外自动注记 metadata（旧 core 未返回时按解析规则补齐；新/缓存路径已自带）
    if (whitenResult && whitenResult.info && whitenResult.info.autoOutside === undefined) {
      whitenResult.info = {
        ...whitenResult.info,
        autoOutside: whitenAutoOutsideResolved,
        autoOutsideMode: whitenAutoOutsideMode,
      };
    }
    for (const rec of whitenResult.layers) {
      const obj = {
        name: rec.layerName,
        imageData: rec.imageData,
        left: rec.left,
        top: rec.top,
        right: rec.right,
        bottom: rec.bottom,
        opacity: 1,
      };
      const entry = { rec, obj };
      whitenEntries.push(entry);
      const key = rec.labelKey || '';
      if (!whitenByKey.has(key)) whitenByKey.set(key, []);
      whitenByKey.get(key).push(entry);
      if (rec.textColor && !whitenTextColorByKey.has(key)) whitenTextColorByKey.set(key, rec.textColor);
    }
    overlayWarnings.push(...whitenResult.warnings);
    // R26（task-98）：存在 whiten state → 载入生成式层，按 state.orderByTarget / 页面目标顺序 / 可见性重排。
    // R27（task-101）：同时载入 hybrid 方法层（与 Safe/生成式统一排序/可见性/全量导出）。
    if (stateMode) {
      const genEntries = loadGenerativeEntries(pageWhitenPlan, overlayWarnings);
      const hybridEntries = loadHybridEntries(pageWhitenPlan, overlayWarnings);
      if (!hybridEntries.length) {
        const hybridRefs = Object.keys(whitenState.layers && typeof whitenState.layers === 'object' ? whitenState.layers : {})
          .filter((id) => String(id).startsWith('hybrid:'));
        if (hybridRefs.length) {
          overlayWarnings.push(`涂白：whiten state 引用了 ${hybridRefs.length} 个 hybrid 层，但计划没有可用的 hybridLayers（hybrid 缓存缺失），已跳过 hybrid 层`);
        }
      }
      const safeEntries = whitenEntries.map((e) => ({
        id: `safe:${e.rec.labelKey}`,
        kind: 'safe',
        targetKey: e.rec.labelKey || '',
        category: safeLayerCategory(e.rec),
        obj: e.obj,
        rec: e.rec,
      }));
      const targetKeys = (whitenResult.targetsList || [])
        .map((t) => String(t.labelKey || t.label_key || `${t.index ?? ''}|${t.group ?? ''}`))
        .filter(Boolean);
      const planned = planWhitenStateEntries({
        state: whitenState,
        exportAll: whitenExportAll,
        safeEntries,
        hybridEntries,
        genEntries,
        targetKeys,
        labels: all,
      });
      // whitenEntries 变为 PSD「涂白」组实际纳入的层（bottom → top；含 hidden 层，含 hybrid/生成式层）。
      whitenEntries.length = 0;
      whitenEntries.push(...planned.entries);
      const safeIncluded = planned.entries.filter((e) => e.kind === 'safe').length;
      const genIncluded = planned.entries.filter((e) => e.kind === 'generative').length;
      const hybridIncluded = planned.entries.filter((e) => e.kind === 'hybrid').length;
      const hybridHidden = planned.entries.filter((e) => e.kind === 'hybrid' && e.obj.hidden).length;
      const hybridDropped = planned.droppedIds.filter((id) => String(id).startsWith('hybrid:')).length;
      const hybridPlanCount = Array.isArray(pageWhitenPlan.hybridLayers) ? pageWhitenPlan.hybridLayers.length : 0;
      whitenStateInfo = {
        enabled: true,
        exportAll: whitenExportAll,
        stateVersion: whitenState.version ?? null,
        // master 仅记录（派生显示值）；可见性只看 categories + layers.visible
        master: whitenState.master !== false,
        visibilityRule: 'categories+layers.visible',
        categories: whitenState.categories && typeof whitenState.categories === 'object' ? { ...whitenState.categories } : {},
        // order = 导出浏览清单顺序（top → bottom）；psdOrder = PSD children 顺序（bottom → top）
        order: planned.includedIds,
        psdOrder: planned.entries.map((e) => e.id),
        hidden: planned.hiddenIds,
        dropped: planned.droppedIds,
        safeLayers: safeIncluded,
        generativeLayers: genIncluded,
        // R27（task-101）：hybrid 方法层统计（有效可见 / hidden / dropped / 计划可用 / 缓存 key）
        hybridLayers: hybridIncluded,
        hybridVisible: hybridIncluded - hybridHidden,
        hybridHidden,
        hybridDropped,
        hybridAvailable: hybridPlanCount,
        hybridCacheKey: pageWhitenPlan.hybridKey || null,
        safeGenerated: whitenResult.layers.length,
        generativeAvailable: Array.isArray(pageWhitenPlan.generativeLayers) ? pageWhitenPlan.generativeLayers.length : 0,
      };
      if (planned.droppedIds.length) {
        overlayWarnings.push(`涂白：按 whiten state（whitenExportAll=false）只纳入当前可见层，跳过 ${planned.droppedIds.length} 个隐藏层`);
      }
      if (!planned.entries.length) {
        overlayWarnings.push('涂白：whiten state 下没有可导出的图层（全部不可见或 hybrid/生成式文件缺失），未创建「涂白」组');
      }
    }
    if (whitenEntries.length > 0) {
      compositeData = new Uint8ClampedArray(data);
      // 隐藏层（whitenExportAll=true 保留 hidden）不参与合成预览图。
      for (const entry of whitenEntries) if (!entry.obj.hidden) alphaOver(compositeData, width, height, entry.obj);
    } else if (!stateMode) {
      overlayWarnings.push('涂白：本页没有生成任何涂白层（无命中/全部跳过），未创建「涂白」层/组');
    }
    const layerMode = perBoxActive ? 'perBox' : 'singleGroup';
    overlayInfo = {
      enabled: true,
      mode: 'whiten',
      version: whitenResult.info.version,
      layerMode,
      algorithm: stateMode && opts.whitenAlgorithm === 'hybrid' ? 'bubble' : opts.whitenAlgorithm,
      fill: opts.whitenFill,
      solidBg: !!opts.whitenSolidBg,
      experimental: !!opts.whitenExperimental,
      textureAuto: !!opts.whitenTextureAuto,
      // R25 追加：框外自动注记（最终解析结果 + 模式；与 whiten.info 一致）
      autoOutside: whitenAutoOutsideResolved,
      autoOutsideMode: whitenAutoOutsideMode,
      range: opts.whitenRange,
      layers: whitenResult.info.layers,
      targets: whitenResult.info.targets,
      skipped: whitenResult.info.skipped,
      // R25 追加（lead 裁决）：框外自动未接受目标计数（已从 targets/skipped/boxes 剔除；仅诊断）
      outsideAutoSkipped: whitenResult.info.outsideAutoSkipped ?? 0,
      filledPixels: whitenEntries.reduce((n, e) => n + ((e.rec && e.rec.maskPx) || 0), 0),
      regions: whitenEntries.length,
      warnings: [...whitenResult.warnings],
      whitenCacheHit: cachePlan ? cacheHit : null,
      whitenCacheKey: cachePlan ? cachePlan.key : null,
      whitenMs: Date.now() - whitenStart,
      ...(whitenStateInfo ? { whitenState: whitenStateInfo } : {}),
    };
  } else if (legacyOverlayGroups.length > 0) {
    const points = all.filter((l) => legacyOverlayGroups.includes(l.group));
    if (points.length === 0) {
      overlayWarnings.push(`涂白：本页没有属于分组「${legacyOverlayGroups.join(',')}」的 label，未生成 dialog-overlay 层`);
    } else {
      const contractPx = Math.max(1, Math.round((2 * effPpi) / 72));
      const res = computeDialogOverlay(image, points, {
        tolerance: opts.dialogOverlayTolerance,
        contractPx,
        minBBoxPx: Math.round((20 * effPpi) / 72), // PS isSelectionValid: 宽或高 < 20pt 跳过
        warnings: overlayWarnings,
      });
      if (res.filledPixels > 0) {
        overlayLayer = {
          name: 'dialog-overlay',
          imageData: res.imageData,
          opacity: 1,
        };
        compositeData = compositeWithOverlay(image, res.imageData);
        overlayInfo = { enabled: true, mode: 'legacy-overlay', filledPixels: res.filledPixels, regions: res.regions.length };
      } else if (!overlayWarnings.length) {
        overlayWarnings.push('涂白：没有像素被填充（选区过小或全部被跳过），未生成 dialog-overlay 层');
      }
    }
  }
  warnings.push(...overlayWarnings);
  void warningsBefore;

  // ---- 文字层 ----
  const textChildrenByGroup = new Map();
  const flatText = [];
  const indexLayers = [];
  const textDetails = [];
  const fontUsage = {};
  let textLayers = 0;
  let skippedLabels = 0;
  const replaceWarnings = [];
  const perBoxUnits = [];
  const consumedWhiten = new Set();

  selected.forEach((label, seq) => {
    const idx = Number.isFinite(label.pos) ? label.pos : Number.isFinite(label.i) ? label.i : seq + 1;
    const groupName = label.group === undefined || label.group === null ? '' : String(label.group);
    const tx = width * Number(label.x);
    const ty = height * Number(label.y);
    // task-51：逐框文字颜色（实验 D1 黑底白字 → #FFFFFF；无则全局 textColor / 可选 font.tc）
    const rawLabelColor = whitenTextColorByKey.get(whitenLabelKey(label))
      || (label.font && (label.font.tc || label.font.textColor))
      || label.textColor
      || null;
    const labelColor = (rawLabelColor && parseHexColor(rawLabelColor)) || color;
    const labelColorHex = '#' + [labelColor.r, labelColor.g, labelColor.b].map((v) => v.toString(16).padStart(2, '0')).join('').toUpperCase();
    // task-306：perBox 模式下匹配「对应框的涂白层」（同一 i/分组/x/y；allLabels 与 selected 同源）
    const boxWhitenEntries = perBoxActive ? (whitenByKey.get(whitenLabelKey(label)) || []) : [];

    if (opts.outputLabelIndex) {
      const indexText = String(idx);
      const indexLayer = {
        name: indexText,
        text: {
          text: indexText,
          transform: [1, 0, 0, 1, tx, ty],
          antiAlias: 'smooth',
          orientation: 'horizontal',
          style: {
            font: { name: 'ArialMT' },
            fontSize,
            fillColor: { r: 0, g: 0, b: 0 },
            autoLeading: true,
            leading: 0,
          },
          paragraphStyle: { justification: 'left' },
        },
        opacity: 1,
      };
      if (doRaster) {
        attachRaster(indexLayer, {
          text: indexText,
          fontName: 'ArialMT',
          bold: false,
          color: { r: 0, g: 0, b: 0 },
          tx,
          ty,
          orientation: 'horizontal',
        });
      }
      indexLayers.push(indexLayer);
    }

    let content = String(label.contents ?? '');
    if (opts._replaceRules && opts._replaceRules.length) {
      content = applyTextReplace(content, opts._replaceRules, replaceWarnings);
    }
    if (content.trim() === '') {
      if (perBoxActive && boxWhitenEntries.length > 0) {
        perBoxUnits.push({ groupName, idx, children: boxWhitenEntries.map((e) => e.obj) });
        for (const e of boxWhitenEntries) consumedWhiten.add(e.rec);
      }
      skippedLabels++;
      return;
    }
    const font = pickLabelFont(label, opts);
    fontUsage[font.name] = (fontUsage[font.name] || 0) + 1;
    // task-287：逐框方向（keep → 跟随项目 bbox 像素宽高；horizontal / vertical 强制）
    const orientation = resolveOrientation(label);
    if (orientation === 'vertical') warnVerticalOnce();
    const style = {
      font: { name: font.name },
      fontSize,
      fillColor: { r: labelColor.r, g: labelColor.g, b: labelColor.b },
      autoLeading: true,
      leading: 0,
    };
    // task-287：字距 tracking（PS 1/1000 em）；0 = 不写（回读默认 0）
    if (tracking !== 0) style.tracking = tracking;
    if (font.fauxBold) style.fauxBold = true;
    const paragraphStyle = { justification: 'left' };
    if (opts.textLeading > 0) paragraphStyle.autoLeading = Math.round((opts.textLeading / 100) * 10000) / 10000;

    const layer = {
      name: layerNameForText(content, idx),
      text: {
        text: content,
        transform: [1, 0, 0, 1, tx, ty],
        ...(aa ? { antiAlias: aa } : {}),
        orientation,
        style,
        paragraphStyle,
      },
      opacity: 1,
    };
    let raster = null;
    if (doRaster) {
      raster = attachRaster(layer, {
        text: content,
        fontName: font.name,
        bold: font.fauxBold,
        color: labelColor,
        tx,
        ty,
        orientation,
      });
    }
    if (perBoxActive) {
      // perBox：每框一个子组 [涂白层, 文字层]（无对应涂白层时仅文字层）→ 放到所属 框内/框外 组
      const children = [...boxWhitenEntries.map((e) => e.obj), layer];
      perBoxUnits.push({ groupName, idx, children });
      for (const e of boxWhitenEntries) consumedWhiten.add(e.rec);
    } else if (!opts.noLayerGroup) {
      if (!textChildrenByGroup.has(groupName)) textChildrenByGroup.set(groupName, []);
      textChildrenByGroup.get(groupName).push(layer);
    } else {
      flatText.push(layer);
    }
    textLayers++;
    textDetails.push({
      index: idx,
      group: groupName,
      text: content,
      layerName: layer.name,
      font: font.name,
      fontSource: font.source,
      fontSize,
      fauxBold: !!font.fauxBold,
      transform: layer.text.transform,
      antiAlias: aa || null,
      orientation,
      tracking,
      color: labelColorHex,
      raster: raster
        ? { left: raster.left, top: raster.top, right: raster.right, bottom: raster.bottom, family: raster.family, exactFamily: raster.exactFamily }
        : null,
    });
  });

  for (const w of replaceWarnings) if (!warnings.includes(w)) warnings.push(w);
  for (const w of rasterWarnings) if (!warnings.includes(w)) warnings.push(w);
  let standaloneWhiten = [];
  if (perBoxActive) {
    standaloneWhiten = whitenEntries.filter((e) => !consumedWhiten.has(e.rec));
    if (standaloneWhiten.length > 0) {
      warnings.push(`涂白：perBox 模式下有 ${standaloneWhiten.length} 个涂白层没有对应文字层（如分组未被选中），已放入单独「涂白」组`);
    }
  }

  // ---- 组装 children（bottom → top）----
  const children = [{ name: 'bg', imageData: { width, height, data }, opacity: 1 }];
  if (overlayLayer) children.push(overlayLayer);
  // singleGroup（默认）：所有涂白层放一个「涂白」组，位于 bg 之上、文字组之下
  if (useNewWhiten && !perBoxActive && whitenEntries.length > 0) {
    children.push({ name: '涂白', blendMode: 'normal', opened: true, children: whitenEntries.map((e) => e.obj) });
  }

  /**
   * task-287：多语言（顶层语言组）。`langGroupLabels=true` 且 labels 的 group 形如
   * `${语言组}\u0000${原分组}` 时，按 `groupOrder` 依次输出；遇到 `langBreakGroups`
   * （每语言的首个原分组）开始一个新的大组 `{ name: 语言组, children: [ {name: 原分组,...}, ... ] }`。
   * 不再输出单一平铺的框内/框外组（每个语言组内部仍是 框内/框外 两层）。
   */
  let groupNames = opts.noLayerGroup ? [] : orderedGroupNames(selected, groupOrder);
  const langBreak = new Set(opts.langBreakGroups || []);
  let langGroupNames = [];
  if (perBoxActive) {
    // perBox：每框子组 [涂白层, 文字层]；无对应文字层的涂白层放单独「涂白」组（warning 已记录）
    if (standaloneWhiten.length > 0) {
      children.push({ name: '涂白', blendMode: 'normal', opened: true, children: standaloneWhiten.map((e) => e.obj) });
    }
    const unitGroupNames = orderedGroupNames(perBoxUnits.map((u) => ({ group: u.groupName })), groupOrder);
    for (const g of unitGroupNames) {
      const units = perBoxUnits.filter((u) => u.groupName === g);
      children.push({
        name: g,
        blendMode: 'normal',
        opened: true,
        children: units.map((u) => ({
          name: `#${String(u.idx).padStart(2, '0')}`,
          blendMode: 'normal',
          opened: true,
          children: u.children,
        })),
      });
    }
    groupNames = unitGroupNames;
  } else if (!opts.noLayerGroup && opts.langGroupLabels && langBreak.size > 0) {
    /** @type {Map<string, any>} 当前已打开的语言组 */
    const started = new Map();
    for (const g of groupNames) {
      const text = String(g);
      const [langPart, innerPart] = text.split('\u0000');
      if (!langBreak.has(text)) {
        // 兼容：非断点的组合组名（理论上不会出现；按「当前语言组」追加）
        const open = [...started.values()].pop();
        if (open) {
          open.children.push({
            name: innerPart || '',
            blendMode: 'normal',
            opened: true,
            children: textChildrenByGroup.get(g) || [],
          });
        }
        continue;
      }
      const langGroup = {
        name: langPart || 'language',
        blendMode: 'normal',
        opened: true,
        children: [
          {
            name: innerPart || '',
            blendMode: 'normal',
            opened: true,
            children: textChildrenByGroup.get(g) || [],
          },
        ],
      };
      children.push(langGroup);
      started.set(text, langGroup);
    }
    langGroupNames = children
      .filter((c) => c && c.name !== 'bg' && c.name !== 'dialog-overlay' && c.name !== 'Label' && Array.isArray(c.children) && c.children.some((x) => x && Array.isArray(x.children)))
      .map((c) => c.name);
    groupNames = langGroupNames;
  } else if (!opts.noLayerGroup) {
    for (const g of groupNames) {
      children.push({
        name: g,
        blendMode: 'normal',
        opened: true,
        children: textChildrenByGroup.get(g) || [],
      });
    }
  } else {
    children.push(...flatText);
  }
  if (opts.outputLabelIndex && indexLayers.length) {
    children.push({ name: 'Label', blendMode: 'normal', opened: true, children: indexLayers });
  }

  // ---- 合成预览图（composite imageData）：bg + overlay + 文字层 bitmap（底部→顶部顺序 alpha-over）----
  let finalComposite = compositeData;
  if (rasterInfo.size > 0) {
    if (finalComposite === data) finalComposite = new Uint8ClampedArray(data);
    const orderedRasters = [];
    const collectRasters = (layers) => {
      for (const l of layers || []) {
        if (Array.isArray(l.children)) collectRasters(l.children);
        else if (rasterInfo.has(l)) orderedRasters.push(rasterInfo.get(l));
      }
    };
    collectRasters(children);
    for (const r of orderedRasters) alphaOver(finalComposite, width, height, r);
  }

  const psd = {
    width,
    height,
    children,
    imageData: { width, height, data: finalComposite },
    imageResources: {
      resolutionInfo: {
        horizontalResolution: effPpi,
        horizontalResolutionUnit: 'PPI',
        widthUnit: 'Inches',
        verticalResolution: effPpi,
        verticalResolutionUnit: 'PPI',
        heightUnit: 'Inches',
      },
    },
  };

  let buffer;
  try {
    buffer = writePsdBuffer(psd, { generateThumbnail: false });
  } catch (e) {
    const err = new Error(`写入 PSD 失败（${pageName}）：${e.message}`);
    err.code = 'PSD_WRITE';
    err.cause = e;
    throw err;
  }

  const layerCount = 1 + (overlayLayer ? 1 : 0) + whitenEntries.length + textLayers + indexLayers.length;

  return {
    buffer,
    width,
    height,
    textLayers,
    indexLayers: indexLayers.length,
    layerCount,
    rasterizedLayers,
    skippedLabels,
    warnings: [...new Set(warnings)],
    groups: groupNames,
    /** task-287：多语言时的顶层语言组名（单语言 = []） */
    langGroups: langGroupNames,
    fontsUsed: fontUsage,
    textDetails,
    overlay: overlayInfo,
    /** task-306：涂白诊断（Safe=whitenResult.info；round23 hybrid=hybridInfo；未启用/旧 overlay 时为 null） */
    whiten: whitenResult ? whitenResult.info : (hybridInfo || null),
    /** round23：实际生效的涂白算法（hybrid 时恒为 'hybrid'；autoWhiten=false 时为 null） */
    whitenAlgorithmUsed: useNewWhiten
      ? (stateMode && opts.whitenAlgorithm === 'hybrid' ? 'bubble' : opts.whitenAlgorithm)
      : null,
    whitenLayerCount: whitenEntries.length,
    whitenLayerModeUsed: useNewWhiten ? (perBoxActive ? 'perBox' : 'singleGroup') : null,
    /** R26（task-98）：whiten state 导出诊断（无 state 时为 null） */
    whitenState: whitenStateInfo,
    effectivePpi: effPpi,
    autoFontSize: opts.fontSize > 0 ? null : fontSize,
  };
}

export { writePsdBuffer, readPsd, rasterAvailable };
export { pickCanvasFamily, CANVAS_FAMILY_MAP } from './raster-text.mjs';
