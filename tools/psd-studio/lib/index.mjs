/**
 * psd-studio 核心引擎入口（ESM）。
 *
 * 常用：
 *   import { loadInput, generatePages, parseText } from './lib/index.mjs'
 *   const summary = await loadInput('C:/path/to/export.zip')        // 摘要（JSON 可序列化）
 *   const result  = await generatePages(summary, options, 'C:/out') // 生成 PSD 到目录 + 返回统计
 *
 * 也导出：parseText / parseLabelText / parseJsonLabelPlus / parseFontsOnly / parseTextReplace /
 *         applyTextReplace / selectFiles / normalizeOptions / psdOptionsFromUi / buildPagePsd /
 *         decodeImageBuffer / readPsd / writePsdBuffer / DEFAULT_OPTIONS / FONT_ALIASES 等。
 */
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {
  parseText,
  parseLabelText,
  parseJsonLabelPlus,
  parseFontsOnly,
  parseTextReplace,
  applyTextReplace,
  selectFiles,
  normalizeAllowlist,
  stripFileSuffix,
  baseName,
  mergeFontsIntoParsed,
  emptyFonts,
  LabelPlusParseError,
} from './labelplus.mjs';
import {
  loadInput,
  loadSource,
  InputError,
} from './input.mjs';
import {
  normalizeOptions,
  buildPagePsd,
  DEFAULT_OPTIONS,
  FONT_ALIASES,
  resolveFontName,
  pickLabelFont,
  OptionError,
  readPsd,
  writePsdBuffer,
} from './psd-builder.mjs';
import { computeImageAssignments, listImagesInDirectory, normalizeImageSuffix, computeImageAssignments as matchImages } from './image-match.mjs';
import { decodeImageBuffer, makeBlankImage, parseHexColor, ImageDecodeError, IMAGE_EXTENSIONS } from './image.mjs';
import { rasterAvailable, rasterLoadError, rasterizeTextLayer, pickCanvasFamily, CANVAS_FAMILY_MAP } from './raster-text.mjs';

export const VERSION = '1.0.0';

export {
  // 解析
  parseText,
  parseLabelText,
  parseJsonLabelPlus,
  parseFontsOnly,
  parseTextReplace,
  applyTextReplace,
  mergeFontsIntoParsed,
  emptyFonts,
  selectFiles,
  normalizeAllowlist,
  stripFileSuffix,
  baseName,
  LabelPlusParseError,
  // 输入
  loadInput,
  loadSource,
  InputError,
  computeImageAssignments,
  matchImages,
  listImagesInDirectory,
  normalizeImageSuffix,
  // 生成
  normalizeOptions,
  buildPagePsd,
  DEFAULT_OPTIONS,
  FONT_ALIASES,
  resolveFontName,
  pickLabelFont,
  OptionError,
  readPsd,
  writePsdBuffer,
  // 图片
  decodeImageBuffer,
  makeBlankImage,
  parseHexColor,
  ImageDecodeError,
  IMAGE_EXTENSIONS,
  // 光栅化
  rasterAvailable,
  rasterLoadError,
  pickCanvasFamily,
  CANVAS_FAMILY_MAP,
};

/** UI 表单对象 → 归一化 options（psd-ui 可直接用；等价于 normalizeOptions）。 */
export function psdOptionsFromUi(raw) {
  return normalizeOptions(raw);
}

const FALLBACK_TEXT_ONLY = { width: 1000, height: 1500 };

// ---------------------------------------------------------------------------
// task-287：多语言（一份 PSD 里每语言一个顶层大组）
// ---------------------------------------------------------------------------
/**
 * 组合一个多语言页的 labels 与**语言组**（每语言一个顶层组；组内仍是 `bg` + 框内/框外 …）：
 * psd-studio 现有 `buildPagePsd` 只接受一组扁平 labels（输出 bg → 框内/框外 → …）。
 * 这里把多语言依次合成为一个「伪页」：labels = 各语言 labels 拼接；`group` 改写为
 * `语言组 › 原分组`（改 groupName 字符串），`groupOrder` 为各语言在项目里的分组顺序；
 * 另外 `langBreakGroups` 记录每个语言组的「起始原分组名」。
 *
 * `buildPagePsd` 在遇到 `group` 属于 `langBreakGroups` 且已输出过该组时，会插入
 * `{ name: '\/group', children: [...] }`（Photoshop 分组结束符）→ 重新开始一个大组。
 * `buildPagePsd` 的 `langGroupLabels` 选项把它翻译成真实的 ag-psd 嵌套 children 结构。
 *
 * @param {Array<{ code: string, labels: Array<object>, groupOrder?: string[] }>} languages
 * @returns {null | { labels: object[], groupOrder: string[], groupNames: string[], langBreakGroups: string[] }}
 *   languages 为空/未定义 → null（调用方走单语言旧路径）
 */
export function combineLanguageLabels(languages) {
  if (!Array.isArray(languages) || languages.length === 0) return null;
  const labels = [];
  const groupOrder = [];
  const langBreakGroups = [];
  const groupNames = [];
  for (const lang of languages) {
    const groupName = String(lang.groupName || lang.code || '').trim() || 'language';
    if (!groupNames.includes(groupName)) groupNames.push(groupName);
    const per = lang.labels || [];
    for (const label of per) {
      const inner = label.group === undefined || label.group === null ? '' : String(label.group);
      const composite = `${groupName}\u0000${inner}`;
      labels.push({ ...label, group: composite, _lang: lang.code || groupName });
      if (!groupOrder.includes(composite)) groupOrder.push(composite);
    }
  }
  if (labels.length === 0) return null;
  // 每个语言（langGroup）在 groupOrder 里出现的**首个** composite → 「新语言大组开始」的断点
  const firstOfLang = new Set();
  const seenLang = new Set();
  for (const composite of groupOrder) {
    const langPart = composite.split('\u0000')[0];
    if (!seenLang.has(langPart)) {
      seenLang.add(langPart);
      firstOfLang.add(composite);
    }
  }
  for (const composite of firstOfLang) langBreakGroups.push(composite);
  return { labels, groupOrder, groupNames, langBreakGroups };
}

/** 语言组内的「原分组名」→ 顶层组名 + 内层分组名 */
export function splitLangGroupName(composite) {
  const [langPart, innerPart] = String(composite).split('\u0000');
  return { langGroup: langPart, innerGroup: innerPart ?? '' };
}

function sanitizeOutputBase(name) {
  let base = stripFileSuffix(baseName(name));
  base = base.replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_').replace(/\s+/g, ' ').trim().replace(/[. ]+$/g, '');
  if (!base) base = 'page';
  if (/^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i.test(base)) base = '_' + base;
  if (base.length > 150) base = base.slice(0, 150);
  return base;
}

function uniqueName(base, used) {
  let candidate = base + '.psd';
  let n = 2;
  while (used.has(candidate.toLowerCase())) {
    candidate = `${base}-${n}.psd`;
    n++;
  }
  used.add(candidate.toLowerCase());
  return candidate;
}

function bufferFromRead(read, filename) {
  return decodeImageBuffer(read, filename);
}

function dedupe(arr) {
  const seen = new Set();
  const out = [];
  for (const w of arr || []) {
    const s = String(w ?? '');
    if (s === '' || seen.has(s)) continue;
    seen.add(s);
    out.push(s);
  }
  return out;
}

/** 读取某张页面的图片（zip 条目 / 外置文件）；返回 Buffer 或抛错。 */
function readImageBytes(ctx, item) {
  if (!item) return null;
  if (item.entry) {
    const entry = ctx.zip.getEntry(item.entry);
    if (!entry) throw new InputError(`zip 中找不到图片条目：${item.entry}`);
    return entry.getData();
  }
  return fs.readFileSync(item.abs);
}

/**
 * 生成 PSD。
 * @param {string|object} input 输入路径，或 loadInput() 的摘要对象（至少有 source）
 * @param {object} [options]
 * @param {string|null} [outDir] 输出目录（不给则只在结果里返回 buffer）
 * @returns {Promise<{ok:boolean, outputs:Array, pages:Array, stats:object, warnings:string[], logs:string[], missingImages:string[], skipped:Array}>}
 */
export async function generatePages(input, options = {}, outDir = null) {
  const rawOptions = options && typeof options === 'object' ? options : {};
  const opts = normalizeOptions(options);
  const warnings = [...(opts._warnings || [])];
  const logs = [];

  // ---- 确定输入 & 载入 ----
  let source;
  let priorSummary = null;
  if (typeof input === 'string') {
    source = input;
  } else if (input && typeof input === 'object' && typeof input.source === 'string') {
    source = input.source;
    priorSummary = input;
  } else {
    throw new InputError('generatePages(input, options, outDir)：input 必须是路径字符串或 loadInput() 返回的对象');
  }
  const selLang = normalizeAllowlist(opts.selectedLanguages);
  // 未在本次 options 里显式给 match/imageSuffix 时，沿用 loadInput 时记录的设置（summary.loadOptions）
  const matchOpt = rawOptions.match !== undefined && rawOptions.match !== null && rawOptions.match !== ''
    ? String(rawOptions.match).toLowerCase()
    : priorSummary?.loadOptions?.match || opts.match;
  const imageSuffixOpt = rawOptions.imageSuffix !== undefined && rawOptions.imageSuffix !== null
    ? String(rawOptions.imageSuffix)
    : priorSummary?.loadOptions?.imageSuffix || opts.imageSuffix;
  const loadOpts = {
    lang: opts.lang || (selLang && selLang[0]) || priorSummary?.activeLanguage || priorSummary?.loadOptions?.lang || undefined,
    imagesDir: opts.imagesDir || priorSummary?.imagesDir || undefined,
    fontsPath: opts.fontsPath || priorSummary?.loadOptions?.fontsPath || undefined,
  };
  let ctx;
  try {
    ctx = await loadSource(source, loadOpts);
  } catch (e) {
    throw e;
  }
  if (ctx.active.error) throw new InputError(`文本解析失败：${ctx.active.error}`);
  const parsed = ctx.active.parsed;
  warnings.push(...(parsed.warnings || []));
  logs.push(`输入：${source}（${ctx.kind}）`);
  logs.push(`语言：${ctx.active.code}${ctx.active.hasFonts ? '（带字体）' : ''}；文件 ${parsed.files.length} 个，框 ${parsed.files.reduce((a, f) => a + f.labels.length, 0)} 个`);

  // ---- 过滤 ----
  const selection = selectFiles(parsed, {
    selectedFiles: opts.selectedFiles,
    selectedGroups: opts.selectedGroups,
  });
  warnings.push(...selection.warnings);
  const selectedFiles = selection.files;
  if (selectedFiles.length === 0) {
    warnings.push('没有选中任何文件（selectedFiles 过滤后为空），不会生成 PSD');
  }
  const totalSelectedLabels = selectedFiles.reduce((a, f) => a + f.labels.length, 0);
  if (selectedFiles.length > 0 && totalSelectedLabels === 0) {
    warnings.push('所选分组在这些文件里没有匹配到任何 label：只会输出背景（+涂白）页');
  }
  if (selection.allowGroups && selection.allowGroups.length) logs.push(`分组筛选：${selection.allowGroups.join('、')}`);
  if (selection.allowFiles && selection.allowFiles.length) logs.push(`文件筛选：${selection.allowFiles.join('、')}`);

  // ---- 图源匹配（用全部文件下标；order 模式按原 label 文件顺序）----
  const { assignments, warnings: matchWarnings } = computeImageAssignments(parsed.files, ctx.pool, {
    match: matchOpt,
    imageSuffix: imageSuffixOpt,
  });
  warnings.push(...matchWarnings);

  // 严格模式：缺图直接报错
  if (opts.strictMissingImages) {
    const missing = [];
    for (const f of selectedFiles) {
      if (opts.ignoreNoLabelImg && f.allLabelCount === 0) continue;
      if (!assignments[f.fileIndex]?.item) missing.push(f.name);
    }
    if (missing.length) {
      const err = new InputError(`缺少图源（strictMissingImages=true）：${missing.join('、')}`, { code: 'MISSING_IMAGE', missing });
      throw err;
    }
  }

  // ---- task-287：多语言（一份 PSD：每语言一个顶层大组）----
  // `selectedLanguages` 填 ≥2 个语言 code → 每页 1 个 PSD，顶层组 = 各语言（组名 = 语言 code），
  // 组内仍是 框内/框外 分组；`selectedLanguages` 空 / 单个 → 旧行为（单语言 PSD）。
  // ctx.candidates 里每个候选已带 `parsed`（zip / 目录 多语言输入均预解析）。
  const requestedLangCodes = selLang && selLang.length > 0 ? selLang : [];
  const multiLangs = requestedLangCodes.length >= 2
    ? requestedLangCodes.map((code) => {
        const cand = ctx.candidates.find((c) => c.code === code);
        return { code, candidate: cand || null };
      }).filter((item) => item.candidate && item.candidate.parsed)
    : [];

  // ---- 逐页生成 ----
  const outputs = [];
  const skipped = [];
  const missingImages = [];
  const usedNames = new Set();
  let totalTextLayers = 0;
  let totalIndexLayers = 0;
  let totalRasterized = 0;
  let totalSkippedLabels = 0;
  let missingCount = 0;
  let textOnlyPages = 0;
  const emittedWarnings = new Set(warnings);

  const resolvedOutDir = outDir ? path.resolve(String(outDir)) : null;
  if (resolvedOutDir) fs.mkdirSync(resolvedOutDir, { recursive: true });

  for (const file of selectedFiles) {
    const orig = file.original || parsed.files[file.fileIndex];
    const fullLabels = orig.labels;
    const matched = assignments[file.fileIndex]?.item || null;

    if (opts.ignoreNoLabelImg && fullLabels.length === 0) {
      skipped.push({ name: file.name, reason: 'no-label' });
      logs.push(`「${file.name}」没有 label，已按 ignoreNoLabelImg 跳过`);
      continue;
    }

    let image = null;
    let missingImage = false;
    let imageSha256 = null;
    if (matched) {
      try {
        const bytes = readImageBytes(ctx, matched);
        // task-313：原图文件 sha256 → 涂白缓存 key（与 export-browser 预计算一致）
        try { imageSha256 = crypto.createHash('sha256').update(bytes).digest('hex'); } catch { imageSha256 = null; }
        image = bufferFromRead(bytes, matched.rel || matched.name);
      } catch (e) {
        warnings.push(`「${file.name}」图源解码失败，已跳过：${e.message}`);
        skipped.push({ name: file.name, reason: 'image-decode', error: e.message });
        missingCount++;
        missingImages.push(file.name);
        continue;
      }
    } else {
      missingImage = true;
      missingCount++;
      missingImages.push(file.name);
      if (opts.textOnly) {
        const tw = opts.width > 0 ? Math.round(opts.width) : FALLBACK_TEXT_ONLY.width;
        const th = opts.height > 0 ? Math.round(opts.height) : FALLBACK_TEXT_ONLY.height;
        image = makeBlankImage(tw, th, [255, 255, 255, 255]);
        textOnlyPages++;
        warnings.push(`「${file.name}」缺少图源：textOnly 模式用 ${tw}×${th} 空白画布（白色）生成`);
        logs.push(`「${file.name}」无图 → textOnly ${tw}×${th}`);
      } else {
        warnings.push(`「${file.name}」缺少图源，已跳过（可用 textOnly:true 仅文字生成，或 match:'order' 按顺序匹配）`);
        skipped.push({ name: file.name, reason: 'missing-image' });
        logs.push(`「${file.name}」缺少图源，已跳过`);
        continue;
      }
    }

    let built;
    if (multiLangs.length >= 2) {
      // ---- 多语言：把每个语言在该页的 labels 合并 → 顶层语言组 ----
      /** 每个语言：该页的 labels（按文件名匹配；缺 → 空）与分组顺序（该语言的 groups） */
      const langInputs = [];
      for (const item of multiLangs) {
        const lp = item.candidate.parsed;
        if (!lp) continue;
        const pageFile = (lp.files || []).find((f) => f.name === file.name) || null;
        langInputs.push({
          code: item.code,
          groupName: item.code,
          labels: pageFile ? pageFile.labels : [],
          groupOrder: lp.groups || parsed.groups || [],
        });
      }
      const combined = combineLanguageLabels(langInputs);
      if (!combined) {
        warnings.push(`「${file.name}」多语言 PSD：各语言均无有效标签页，已跳过`);
        skipped.push({ name: file.name, reason: 'no-labels' });
        continue;
      }
      try {
        built = buildPagePsd({
          image,
          labels: combined.labels,
          allLabels: combined.labels,
          groupOrder: combined.groupOrder,
          options: { ...opts, langGroupLabels: true, langBreakGroups: combined.langBreakGroups, whitenCacheImageSha256: imageSha256 },
          pageName: file.name,
        });
      } catch (e) {
        warnings.push(`「${file.name}」生成 PSD 失败，已跳过：${e.message}`);
        skipped.push({ name: file.name, reason: 'build-error', error: e.message });
        continue;
      }
    } else {
      try {
        built = buildPagePsd({
          image,
          labels: file.labels,
          allLabels: fullLabels,
          groupOrder: parsed.groups,
          options: { ...opts, whitenCacheImageSha256: imageSha256 },
          pageName: file.name,
        });
      } catch (e) {
        warnings.push(`「${file.name}」生成 PSD 失败，已跳过：${e.message}`);
        skipped.push({ name: file.name, reason: 'build-error', error: e.message });
        continue;
      }
    }
    for (const w of built.warnings) {
      if (!warnings.includes(w)) warnings.push(w);
      emittedWarnings.add(w);
    }

    const outName = uniqueName(sanitizeOutputBase(file.name), usedNames);
    let psdPath = null;
    if (resolvedOutDir) {
      psdPath = path.join(resolvedOutDir, outName);
      fs.writeFileSync(psdPath, built.buffer);
    }

    const out = {
      file: outName,
      name: file.name,
      psdPath,
      width: built.width,
      height: built.height,
      textLayers: built.textLayers,
      indexLayers: built.indexLayers,
      rasterizedLayers: built.rasterizedLayers,
      layerCount: built.layerCount,
      skippedLabels: built.skippedLabels,
      skipped: built.skippedLabels,
      missingImage,
      groups: built.groups,
      ...(multiLangs.length >= 2 ? { languages: multiLangs.map((l) => l.code), langGroups: built.langGroups || built.groups } : {}),
      fontsUsed: built.fontsUsed,
      overlay: built.overlay,
      warnings: built.warnings,
    };
    if (opts.returnBuffers || !resolvedOutDir) {
      // 非枚举：直接访问 output.buffer 可用；JSON.stringify 不会把它变成巨型数组
      Object.defineProperty(out, 'buffer', { value: built.buffer, enumerable: false, configurable: true });
    }
    outputs.push(out);

    totalTextLayers += built.textLayers;
    totalIndexLayers += built.indexLayers;
    totalRasterized += built.rasterizedLayers;
    totalSkippedLabels += built.skippedLabels;
    logs.push(
      `「${file.name}」→ ${outName}：${built.width}×${built.height}，文字层 ${built.textLayers}，序号层 ${built.indexLayers}，跳过空框 ${built.skippedLabels}，字体 ${Object.keys(built.fontsUsed).join('/') || '-'}`
    );
  }

  const dedupWarnings = dedupe(warnings);
  const result = {
    ok: outputs.length > 0,
    outputs,
    pages: outputs,
    stats: {
      pages: outputs.length,
      textLayers: totalTextLayers,
      indexLayers: totalIndexLayers,
      rasterizedLayers: totalRasterized,
      skippedLabels: totalSkippedLabels,
      missingImages: missingCount,
      skippedFiles: skipped.length,
      textOnlyPages,
      selectedFiles: selectedFiles.length,
      selectedLabels: totalSelectedLabels,
      fileCount: parsed.files.length,
      labelCount: parsed.files.reduce((a, f) => a + f.labels.length, 0),
      imageCount: ctx.pool.length,
      languageCount: ctx.candidates.length,
    },
    warnings: dedupWarnings,
    logs,
    missingImages,
    skipped,
    language: ctx.active.code,
    // task-287：多语言时 = 实际合并的语言 code 列表（≥2）；单语言 = []
    languages: multiLangs.length >= 2 ? multiLangs.map((l) => l.code) : [],
    outDir: resolvedOutDir,
  };
  return result;
}

/**
 * 兼容别名：generate({input, options, outDir}) / generate(input, options, outDir)。
 * @returns 同 generatePages
 */
export async function generate(arg1, arg2 = {}, arg3 = null) {
  if (typeof arg1 === 'string') return generatePages(arg1, arg2, arg3);
  const { input, source, options, outDir } = arg1 || {};
  return generatePages(input ?? source, options ?? {}, outDir ?? null);
}

/** 生成到指定目录（outDir 必填）。 */
export async function generateToDir(input, options = {}, outDir) {
  if (!outDir) throw new InputError('generateToDir 需要 outDir 参数');
  return generatePages(input, options, outDir);
}

/** 把 Result 变成可安全 JSON.stringify 的摘要（buffer 已是非枚举，通常不需要）。 */
export function summarizeResult(result) {
  return {
    ok: result.ok,
    outputs: result.outputs.map((o) => ({ ...o })),
    pages: result.outputs.map((o) => ({ ...o })),
    stats: result.stats,
    warnings: result.warnings,
    logs: result.logs,
    missingImages: result.missingImages,
    skipped: result.skipped,
    language: result.language,
    languages: result.languages || [],
    outDir: result.outDir,
  };
}

export default {
  VERSION,
  parseText,
  loadInput,
  generatePages,
  generate,
  generateToDir,
  normalizeOptions,
  psdOptionsFromUi,
  buildPagePsd,
  combineLanguageLabels,
  splitLangGroupName,
  readPsd,
  writePsdBuffer,
  summarizeResult,
};
