/**
 * 输入装载：把 单个 txt / .fonts.txt / .json、完整 zip、或目录（images/ + translations/ + project.json）
 * 变成「摘要（JSON 可序列化） + 内部解析结果」。
 *
 * 支持：
 *  - 标准 LabelPlus 文本、带字体版（#MOEFLOW-FONTS 1）、LabelPlus JSON
 *  - zip 多语言：translations/<code>.txt + translations/<code>.fonts.txt，旧 translations.txt / translations.fonts.txt
 *  - zip 内 images/*（按相对路径 / basename 匹配；也支持按顺序）；外置图源 imagesDir
 *  - 标准 txt + 同目录同名 .fonts.txt（或显式 fontsPath）自动合并
 */
import fs from 'node:fs';
import path from 'node:path';
import AdmZip from 'adm-zip';
import {
  parseText,
  parseLabelText,
  parseFontsOnly,
  mergeFontsIntoParsed,
  emptyFonts,
  normalizeAllowlist,
  stripFileSuffix,
  baseName,
} from './labelplus.mjs';
import {
  computeImageAssignments,
  listImagesInDirectory,
  normalizeImageSuffix,
  normalizeRelPath,
} from './image-match.mjs';
import { isSupportedImageName, IMAGE_EXTENSIONS } from './image.mjs';

export class InputError extends Error {
  constructor(message, details = {}) {
    super(message);
    this.name = 'InputError';
    this.code = 'INPUT';
    Object.assign(this, details);
  }
}

const IMAGE_DIR_NAMES = ['images', 'image', 'img', 'source', '图源'];
const TRANSLATION_DIR_NAMES = ['translations', 'translation', 'texts', 'text'];
const IGNORED_TXT_NAMES = new Set(['errors.txt', 'readme.txt', 'notice.txt', 'changelog.txt', 'license.txt', 'licence.txt']);

function isDir(p) {
  try {
    return fs.statSync(p).isDirectory();
  } catch {
    return false;
  }
}
function isFile(p) {
  try {
    return fs.statSync(p).isFile();
  } catch {
    return false;
  }
}

function safeDecodeURI(s) {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
}

function normProjectLanguages(project) {
  const out = [];
  const push = (code, name) => {
    code = code === undefined || code === null ? '' : String(code);
    if (!code) return;
    if (out.some((x) => x.code === code)) return;
    out.push({ code, name: name ? String(name) : '' });
  };
  if (project && Array.isArray(project.output_languages)) {
    for (const l of project.output_languages) {
      if (l && typeof l === 'object') push(l.code, l.name);
      else push(l, '');
    }
  }
  if (project && typeof project.output_language === 'string') push(project.output_language, '');
  return out;
}

/** 从 `.fonts.txt` / `.txt` 文件名推导语言码（去扩展名）；generic 名字返回 null。 */
function codeFromTxtFileName(fileName) {
  let stem = String(fileName);
  if (/\.fonts\.txt$/i.test(stem)) stem = stem.replace(/\.fonts\.txt$/i, '');
  else if (/\.txt$/i.test(stem)) stem = stem.replace(/\.txt$/i, '');
  else stem = stem.replace(/\.[^.]+$/, '');
  stem = stem.trim();
  if (!stem) return null;
  if (['translations', 'translation', 'texts', 'text', 'labelplus', 'default'].includes(stem.toLowerCase())) return null;
  return stem;
}

function pathCodeFromRel(rel) {
  const base = baseName(rel);
  return codeFromTxtFileName(base);
}

/** 解析候选文本 + 可选独立字体块。 */
function buildParsedCandidate(text, fontsText, sourceName) {
  let parsed;
  let extraWarnings = [];
  if (fontsText !== null && fontsText !== undefined && fontsText !== text) {
    parsed = parseText(text, { sourceName, format: 'labelplus' });
    const fonts = parseFontsOnly(fontsText);
    if (fonts.present) {
      mergeFontsIntoParsed(parsed, fonts);
    } else {
      extraWarnings = fonts.warnings || [];
      if (!extraWarnings.length) extraWarnings = ['字体文件里没有找到 #MOEFLOW-FONTS 1 字体块'];
      // 标准 txt 自己若有内联字体块，保留（buildParsed 已解析）；否则保持空
      parsed.warnings = [...parsed.warnings, ...extraWarnings];
    }
  } else {
    parsed = parseText(text, { sourceName });
  }
  return { parsed, warnings: extraWarnings };
}

function countFontRecords(parsed) {
  let n = 0;
  for (const f of parsed.files) n += f.labels.filter((l) => l.font).length;
  return n;
}

function summarizeParsed(parsed) {
  const hasFonts = !!(parsed.fonts && parsed.fonts.present && (Object.keys(parsed.fonts.files || {}).length > 0 || countFontRecords(parsed) > 0));
  return {
    hasFonts,
    fontsCount: countFontRecords(parsed),
    fileCount: parsed.files.length,
    labelCount: parsed.files.reduce((a, f) => a + f.labels.length, 0),
  };
}

function detectImagesDirForText(txtPath, explicit) {
  if (explicit) {
    const p = path.resolve(String(explicit));
    if (isDir(p)) return p;
    throw new InputError(`imagesDir 不存在或不是目录：${p}`);
  }
  const dir = path.dirname(txtPath);
  for (const n of IMAGE_DIR_NAMES) {
    const p = path.join(dir, n);
    if (isDir(p)) return p;
  }
  if (TRANSLATION_DIR_NAMES.includes(path.basename(dir).toLowerCase())) {
    const parent = path.dirname(dir);
    for (const n of IMAGE_DIR_NAMES) {
      const p = path.join(parent, n);
      if (isDir(p)) return p;
    }
    if (parent !== dir) {
      try {
        if (fs.readdirSync(parent).some((f) => isSupportedImageName(f))) return parent;
      } catch { /* ignore */ }
    }
  }
  try {
    if (fs.readdirSync(dir).some((f) => isSupportedImageName(f))) return dir;
  } catch { /* ignore */ }
  const parent = path.dirname(dir);
  if (parent !== dir) {
    for (const n of IMAGE_DIR_NAMES) {
      const p = path.join(parent, n);
      if (isDir(p)) return p;
    }
  }
  return null;
}

function makeExternalPool(imagesDir) {
  return listImagesInDirectory(imagesDir).map((it) => ({
    rel: it.rel,
    abs: it.abs,
    name: baseName(it.rel),
  }));
}

function buildFileSummaryEntry(file, parsed, active, imageInfo) {
  const presentGroups = [];
  for (const l of file.labels) if (!presentGroups.includes(l.group)) presentGroups.push(l.group);
  return {
    name: file.name,
    txtFile: active.textPath,
    hasFonts: file.labels.some((l) => l.font) || !!(parsed.fonts.files && parsed.fonts.files[file.name]),
    labelCount: file.labels.length,
    groups: presentGroups,
    fontsCount: Array.isArray(parsed.fonts.files?.[file.name]) ? parsed.fonts.files[file.name].length : 0,
    image: imageInfo
      ? {
          matchedFile: imageInfo.matchedFile,
          source: imageInfo.source,
          ...(imageInfo.path ? { path: imageInfo.path } : {}),
          ...(imageInfo.entry ? { entry: imageInfo.entry } : {}),
        }
      : null,
    missingImage: !imageInfo,
  };
}

function summarizeGroups(parsed) {
  const map = new Map();
  parsed.groups.forEach((g, idx) => {
    if (!map.has(g)) map.set(g, { name: g, index: idx + 1, labelCount: 0 });
  });
  for (const f of parsed.files) {
    for (const l of f.labels) {
      if (!map.has(l.group)) map.set(l.group, { name: l.group, index: map.size + 1, labelCount: 0 });
      map.get(l.group).labelCount++;
    }
  }
  return [...map.values()];
}

function dedupeWarnings(arr) {
  const seen = new Set();
  const out = [];
  for (const w of arr) {
    if (!w || seen.has(w)) continue;
    seen.add(w);
    out.push(String(w));
  }
  return out;
}

function pickActiveCandidate(candidates, options, project) {
  const requested =
    (options.lang && String(options.lang)) ||
    (normalizeAllowlist(options.selectedLanguages) || [])[0] ||
    '';
  if (requested !== '') {
    const hit = candidates.find((c) => c.code === requested);
    if (!hit) {
      throw new InputError(
        `找不到语言「${requested}」。可用语言：${candidates.map((c) => c.code).join('、') || '(无)'}`,
        { code: 'LANG_NOT_FOUND', available: candidates.map((c) => c.code) }
      );
    }
    if (hit.error) throw new InputError(`语言「${requested}」的文本解析失败：${hit.error}`, { code: 'PARSE', cause: hit.error });
    return hit;
  }
  const projCodes = normProjectLanguages(project).map((l) => l.code);
  for (const code of projCodes) {
    const hit = candidates.find((c) => c.code === code && !c.error);
    if (hit) return hit;
  }
  const ok = candidates.filter((c) => !c.error);
  if (!ok.length) {
    const firstErr = candidates[0]?.error || '未知错误';
    throw new InputError(`所有候选文本都解析失败：${firstErr}`, { code: 'PARSE' });
  }
  // 默认：优先带字体版（有 per-box 字体信息）
  return ok.find((c) => c.hasFonts) || ok[0];
}

function languagePublic(candidates, active) {
  return candidates.map((c) => ({
    code: c.code,
    label: c.label || c.code,
    textPath: c.textPath,
    fontsPath: c.fontsPath || null,
    fileCount: c.fileCount,
    labelCount: c.labelCount,
    fontsCount: c.fontsCount,
    hasFonts: c.hasFonts,
    available: !c.error,
    ...(c.error ? { error: c.error } : {}),
    default: active ? c.code === active.code : false,
  }));
}

function titleFromAbs(abs, fallback) {
  const b = baseName(abs);
  let t = b.replace(/\.zip$/i, '').replace(/\.fonts\.txt$/i, '').replace(/\.txt$/i, '').replace(/\.json$/i, '');
  if (!t || ['translations', 'translation', 'default'].includes(t.toLowerCase())) return fallback || b || 'psd-studio';
  return t;
}

// ---------------------------------------------------------------------------
// 单文件（.txt / .fonts.txt / .json）
// ---------------------------------------------------------------------------
async function loadSingleFile(abs, options) {
  let text;
  try {
    text = await fs.promises.readFile(abs, 'utf8');
  } catch (e) {
    throw new InputError(`无法读取文本文件：${abs}（${e.message}）`);
  }
  const base = baseName(abs);
  const isJson = /\.json$/i.test(base);
  let refText = abs;
  let refFonts = null;
  let fontsText = null;
  if (!isJson) {
    if (/\.fonts\.txt$/i.test(base)) {
      const std = abs.replace(/\.fonts\.txt$/i, '.txt');
      if (std !== abs && isFile(std)) {
        refText = std;
        refFonts = abs;
        fontsText = text;
        text = await fs.promises.readFile(std, 'utf8');
      } else {
        refFonts = abs; // 只有带字体文件：内容+字体都从这里读
      }
    } else if (/\.txt$/i.test(base)) {
      const sibling = abs.replace(/\.txt$/i, '.fonts.txt');
      if (sibling !== abs && isFile(sibling)) {
        refFonts = sibling;
        fontsText = await fs.promises.readFile(sibling, 'utf8');
      }
    }
    if (options.fontsPath) {
      const fp = path.resolve(String(options.fontsPath));
      if (!isFile(fp)) throw new InputError(`fontsPath 不存在：${fp}`);
      refFonts = fp;
      fontsText = await fs.promises.readFile(fp, 'utf8');
    }
  }

  const parsed = isJson
    ? parseText(text, { sourceName: abs, format: 'json' })
    : buildParsedCandidate(text, fontsText, abs).parsed;
  if (refFonts && !isJson && fontsText !== null && !parsed.fonts.present && refFonts !== refText) {
    // buildParsedCandidate 在没有字体块时已经给出 warning；保留即可
  }

  const stats = summarizeParsed(parsed);
  let code =
    (options.lang && String(options.lang)) ||
    (parsed.meta && parsed.meta.lang && String(parsed.meta.lang)) ||
    (() => {
      const baseNoExt = base.replace(/\.fonts\.txt$/i, '').replace(/\.txt$/i, '').replace(/\.json$/i, '');
      return ['translations', 'translation', 'default', 'text'].includes(baseNoExt.toLowerCase()) ? 'default' : baseNoExt;
    })();
  const cand = {
    code,
    label: code,
    textPath: refText,
    fontsPath: refFonts && refFonts !== refText ? refFonts : null,
    hasFonts: stats.hasFonts,
    fileCount: stats.fileCount,
    labelCount: stats.labelCount,
    fontsCount: stats.fontsCount,
    parsed,
    error: null,
  };

  const imagesDir = detectImagesDirForText(refText, options.imagesDir);
  const pool = imagesDir ? makeExternalPool(imagesDir) : [];
  const active = cand;

  return {
    source: abs,
    kind: isJson ? 'json' : /\.fonts\.txt$/i.test(base) ? 'fonts' : 'txt',
    title: titleFromAbs(abs, 'psd-studio'),
    inputFile: abs,
    imagesDir,
    project: null,
    candidates: [cand],
    active,
    pool,
    poolSource: 'external',
    loadKind: 'file',
  };
}

// ---------------------------------------------------------------------------
// zip
// ---------------------------------------------------------------------------
function readZipEntry(zip, entryName) {
  const entry = zip.getEntry(entryName);
  if (!entry) throw new InputError(`zip 中找不到条目：${entryName}`);
  const data = entry.getData();
  return data.toString('utf8');
}

function findZipProject(zip, entryNames) {
  const candidates = entryNames.filter((n) => n === 'project.json' || n.endsWith('/project.json'));
  candidates.sort((a, b) => a.length - b.length);
  for (const n of candidates) {
    try {
      return { name: n, data: JSON.parse(readZipEntry(zip, n)) };
    } catch { /* try next */ }
  }
  return { name: null, data: null };
}

async function loadZip(abs, options) {
  let zip;
  try {
    zip = new AdmZip(abs);
  } catch (e) {
    throw new InputError(`无法读取 zip 文件：${abs}（${e.message}）`);
  }
  const entryNames = [];
  for (const e of zip.getEntries()) {
    if (e.isDirectory) continue;
    const name = normalizeRelPath(e.entryName);
    if (!name) continue;
    if (name.startsWith('__MACOSX/') || baseName(name).startsWith('._')) continue;
    entryNames.push(name);
  }
  const projectHit = findZipProject(zip, entryNames);

  // ---- 文本候选 ----
  const candMap = new Map(); // code -> {std?, fonts?}
  const add = (code, kind, name) => {
    if (!candMap.has(code)) candMap.set(code, { std: null, fonts: null });
    const c = candMap.get(code);
    if (kind === 'fonts') c.fonts = c.fonts || name;
    else c.std = c.std || name;
  };

  let foundTranslations = false;
  for (const name of entryNames) {
    const bn = baseName(name);
    let m = /(?:^|\/)translations\/([^/]+)\.fonts\.txt$/i.exec(name);
    if (m) {
      add(safeDecodeURI(m[1]), 'fonts', name);
      foundTranslations = true;
      continue;
    }
    m = /(?:^|\/)translations\/([^/]+)\.txt$/i.exec(name);
    if (m) {
      add(safeDecodeURI(m[1]), 'std', name);
      foundTranslations = true;
      continue;
    }
    if (/(?:^|\/)translations\.fonts\.txt$/i.test(name)) {
      add('__legacy__', 'fonts', name);
      foundTranslations = true;
      continue;
    }
    if (/(?:^|\/)translations\.txt$/i.test(name)) {
      add('__legacy__', 'std', name);
      foundTranslations = true;
      continue;
    }
  }
  if (!foundTranslations) {
    // 没有 translations/ 目录：兜底把 zip 里的 .txt 当候选（排除 errors/readme 等）
    for (const name of entryNames) {
      const bn = baseName(name);
      if (!/\.txt$/i.test(bn)) continue;
      if (IGNORED_TXT_NAMES.has(bn.toLowerCase())) continue;
      let kind = 'std';
      let stemName = bn;
      if (/\.fonts\.txt$/i.test(bn)) {
        kind = 'fonts';
        stemName = bn.replace(/\.fonts\.txt$/i, '');
      } else {
        stemName = bn.replace(/\.txt$/i, '');
      }
      const code = codeFromTxtFileName(stemName + '.txt') || 'default';
      add(code, kind, name);
    }
  }

  if (candMap.size === 0) {
    throw new InputError(
      `zip 中未找到 LabelPlus 文本（应含 translations/<code>.txt 或 translations.txt）：${abs}`,
      { code: 'NO_TEXT' }
    );
  }

  // ---- 图源池 ----
  const imageEntries = entryNames.filter((n) => isSupportedImageName(n));
  // 选 images/ 目录前缀（若存在）
  const imageDirSet = new Map(); // prefix -> rel[]
  for (const n of imageEntries) {
    let start = -1;
    if (n.startsWith('images/')) start = 0;
    else {
      const k = n.lastIndexOf('/images/');
      if (k >= 0) start = k + 1;
    }
    if (start < 0) continue;
    const prefix = n.slice(0, start);
    const rel = n.slice(start + 'images/'.length);
    if (!rel) continue;
    if (!imageDirSet.has(prefix)) imageDirSet.set(prefix, []);
    imageDirSet.get(prefix).push({ rel, entry: n });
  }
  let pool = [];
  let poolPrefix = '';
  if (imageDirSet.size > 0) {
    let best = null;
    for (const [prefix, arr] of imageDirSet) {
      if (!best || arr.length > best.arr.length || (arr.length === best.arr.length && prefix.length < best.prefix.length)) {
        best = { prefix, arr };
      }
    }
    poolPrefix = best.prefix;
    pool = best.arr.map((x) => ({ rel: x.rel, entry: x.entry, name: baseName(x.rel) }));
  } else {
    pool = imageEntries.map((n) => ({ rel: n, entry: n, name: baseName(n) }));
  }
  pool.sort((a, b) => (a.rel < b.rel ? -1 : a.rel > b.rel ? 1 : 0));

  // ---- 逐个候选解析 ----
  const projLangs = normProjectLanguages(projectHit.data);
  const projLangByCode = new Map(projLangs.map((l) => [l.code, l.name]));
  const orderedCodes = [];
  for (const l of projLangs) if (candMap.has(l.code)) orderedCodes.push(l.code);
  for (const code of candMap.keys()) if (!orderedCodes.includes(code)) orderedCodes.push(code);

  // 解析 legacy 的 code 替换：__legacy__ → project.output_language 或 output_languages[0] 或 'default'
  if (candMap.has('__legacy__')) {
    const legacy = candMap.get('__legacy__');
    candMap.delete('__legacy__');
    let code = (projectHit.data && projectHit.data.output_language) || projLangs[0]?.code || 'default';
    if (!candMap.has(code)) {
      candMap.set(code, legacy);
      if (!orderedCodes.includes(code)) orderedCodes.push(code);
    } else {
      const ex = candMap.get(code);
      ex.std = ex.std || legacy.std;
      ex.fonts = ex.fonts || legacy.fonts;
    }
    const li = orderedCodes.indexOf('__legacy__');
    if (li >= 0) orderedCodes.splice(li, 1);
    if (!orderedCodes.includes(code)) orderedCodes.unshift(code);
  }

  const candidates = [];
  for (const code of orderedCodes) {
    const c = candMap.get(code);
    if (!c) continue;
    const textName = c.std || c.fonts;
    const fontsName = c.fonts && c.fonts !== textName ? c.fonts : null;
    let parsed = null;
    let error = null;
    let stats = { hasFonts: false, fontsCount: 0, fileCount: 0, labelCount: 0 };
    try {
      const text = readZipEntry(zip, textName);
      const fontsText = fontsName ? readZipEntry(zip, fontsName) : null;
      parsed = buildParsedCandidate(text, fontsText, `${abs}!/${textName}`).parsed;
      stats = summarizeParsed(parsed);
    } catch (e) {
      error = e.message;
    }
    candidates.push({
      code,
      label: projLangByCode.get(code) || code,
      textPath: textName,
      fontsPath: fontsName,
      hasFonts: stats.hasFonts,
      fileCount: stats.fileCount,
      labelCount: stats.labelCount,
      fontsCount: stats.fontsCount,
      parsed,
      error,
    });
  }

  const active = pickActiveCandidate(candidates, options, projectHit.data);
  return {
    source: abs,
    kind: 'zip',
    title: (projectHit.data && typeof projectHit.data.name === 'string' && projectHit.data.name) || titleFromAbs(abs, 'psd-studio'),
    inputFile: abs,
    imagesDir: null,
    project: projectHit.data,
    candidates,
    active,
    pool,
    poolSource: 'zip',
    loadKind: 'zip',
    zip,
    poolPrefix,
  };
}

// ---------------------------------------------------------------------------
// 目录（散装项目：images/ + translations/ + project.json；或 txt + images/）
// ---------------------------------------------------------------------------
function listDirFiles(dir, suffixRe) {
  let names;
  try {
    names = fs.readdirSync(dir, { withFileTypes: true });
  } catch {
    return [];
  }
  return names
    .filter((e) => e.isFile() && suffixRe.test(e.name))
    .map((e) => e.name)
    .sort();
}

async function loadDirectory(abs, options) {
  let project = null;
  const projectPath = path.join(abs, 'project.json');
  if (isFile(projectPath)) {
    try {
      project = JSON.parse(fs.readFileSync(projectPath, 'utf8'));
    } catch { /* ignore */ }
  }
  const projLangs = normProjectLanguages(project);
  const projLangByCode = new Map(projLangs.map((l) => [l.code, l.name]));

  // 找 translations 目录（含 txt）；否则用根目录 txt
  let txtDir = null;
  for (const name of TRANSLATION_DIR_NAMES) {
    const d = path.join(abs, name);
    if (isDir(d) && listDirFiles(d, /\.txt$/i).some((n) => !IGNORED_TXT_NAMES.has(n.toLowerCase()))) {
      txtDir = d;
      break;
    }
  }
  const scanDir = txtDir || abs;
  const txtFiles = listDirFiles(scanDir, /\.txt$/i).filter((n) => !IGNORED_TXT_NAMES.has(n.toLowerCase()));
  const map = new Map();
  for (const fn of txtFiles) {
    const isFonts = /\.fonts\.txt$/i.test(fn);
    const code = codeFromTxtFileName(fn);
    const key = code === null ? '__generic__' : code;
    if (!map.has(key)) map.set(key, { std: null, fonts: null });
    const c = map.get(key);
    if (isFonts) c.fonts = c.fonts || fn;
    else c.std = c.std || fn;
  }
  if (map.size === 0) {
    throw new InputError(`目录中没有找到 LabelPlus 文本（*.txt / translations/*.txt）：${abs}`, { code: 'NO_TEXT' });
  }
  if (map.has('__generic__')) {
    const g = map.get('__generic__');
    map.delete('__generic__');
    let code = (project && project.output_language) || projLangs[0]?.code || 'default';
    if (!map.has(code)) map.set(code, g);
    else {
      const ex = map.get(code);
      ex.std = ex.std || g.std;
      ex.fonts = ex.fonts || g.fonts;
    }
  }
  const orderedCodes = [];
  for (const l of projLangs) if (map.has(l.code)) orderedCodes.push(l.code);
  for (const code of map.keys()) if (!orderedCodes.includes(code)) orderedCodes.push(code);

  const candidates = [];
  for (const code of orderedCodes) {
    const c = map.get(code);
    const textName = c.std || c.fonts;
    const textAbs = path.join(scanDir, textName);
    const fontsAbs = c.fonts && c.fonts !== textName ? path.join(scanDir, c.fonts) : null;
    let parsed = null;
    let error = null;
    let stats = { hasFonts: false, fontsCount: 0, fileCount: 0, labelCount: 0 };
    try {
      const text = fs.readFileSync(textAbs, 'utf8');
      const fontsText = fontsAbs ? fs.readFileSync(fontsAbs, 'utf8') : null;
      parsed = buildParsedCandidate(text, fontsText, textAbs).parsed;
      stats = summarizeParsed(parsed);
    } catch (e) {
      error = e.message;
    }
    candidates.push({
      code,
      label: projLangByCode.get(code) || code,
      textPath: textAbs,
      fontsPath: fontsAbs,
      hasFonts: stats.hasFonts,
      fileCount: stats.fileCount,
      labelCount: stats.labelCount,
      fontsCount: stats.fontsCount,
      parsed,
      error,
    });
  }
  const active = pickActiveCandidate(candidates, options, project);

  // 图源目录
  let imagesDir = null;
  if (options.imagesDir) {
    const p = path.resolve(String(options.imagesDir));
    if (!isDir(p)) throw new InputError(`imagesDir 不存在或不是目录：${p}`);
    imagesDir = p;
  } else {
    for (const n of IMAGE_DIR_NAMES) {
      const p = path.join(abs, n);
      if (isDir(p) && fs.readdirSync(p).length > 0) {
        imagesDir = p;
        break;
      }
    }
    if (!imagesDir) {
      if (fs.readdirSync(abs).some((f) => isSupportedImageName(f))) imagesDir = abs;
      else if (txtDir) {
        // 在项目根（txtDir 的父目录）找 images/
        for (const n of IMAGE_DIR_NAMES) {
          const p = path.join(abs, n);
          if (isDir(p)) {
            imagesDir = p;
            break;
          }
        }
      }
    }
  }
  const pool = imagesDir ? makeExternalPool(imagesDir) : [];

  return {
    source: abs,
    kind: 'directory',
    title: (project && typeof project.name === 'string' && project.name) || path.basename(abs),
    inputFile: active.textPath,
    imagesDir,
    project,
    candidates,
    active,
    pool,
    poolSource: 'external',
    loadKind: 'directory',
  };
}

// ---------------------------------------------------------------------------
// 汇总（把内部 context 变成摘要 + 计算图源匹配）
// ---------------------------------------------------------------------------
function buildSummary(ctx, options) {
  const active = ctx.active;
  const parsed = active.parsed;
  const warnings = [];
  warnings.push(...(parsed?.warnings || []));
  const match = options.match || 'auto';
  const imageSuffix = normalizeImageSuffix(options.imageSuffix || '');
  const fileObjs = parsed ? parsed.files : [];

  const { assignments, warnings: matchWarnings, autoOrdered } = computeImageAssignments(fileObjs, ctx.pool, {
    match,
    imageSuffix,
  });
  warnings.push(...matchWarnings);
  if (ctx.pool.length === 0) {
    warnings.push(
      ctx.kind === 'zip'
        ? 'zip 中未找到图片（应在 images/ 下）；生成时可选择 textOnly 模式（仅文字）或跳过缺图页面'
        : '未找到图源图片（可用 imagesDir 指定目录，或把图片放在 txt 同级的 images/ 目录）；生成时可选择 textOnly 模式（仅文字）或跳过缺图页面'
    );
  }

  const files = [];
  const missingImages = [];
  let matchedImages = 0;
  for (let i = 0; i < fileObjs.length; i++) {
    const f = fileObjs[i];
    const a = assignments[i]?.item || null;
    let imageInfo = null;
    if (a) {
      matchedImages++;
      imageInfo = {
        matchedFile: a.rel,
        source: ctx.poolSource === 'zip' ? 'zip' : 'external',
        ...(a.abs ? { path: a.abs } : {}),
        ...(a.entry ? { entry: a.entry } : {}),
      };
    } else {
      missingImages.push(f.name);
    }
    files.push(buildFileSummaryEntry(f, parsed, active, imageInfo));
  }

  const groups = summarizeGroups(parsed || { groups: [], files: [] });
  const languages = languagePublic(ctx.candidates, active);

  return {
    source: ctx.source,
    kind: ctx.kind,
    title: ctx.title,
    inputFile: ctx.inputFile,
    imagesDir: ctx.imagesDir || null,
    languages,
    activeLanguage: active.code,
    files,
    groups,
    images: ctx.pool.map((p) => p.rel),
    fileCount: files.length,
    labelCount: files.reduce((a, f) => a + f.labelCount, 0),
    imageCount: ctx.pool.length,
    matchedImages,
    missingImages,
    warnings: dedupeWarnings(warnings),
    loadOptions: {
      lang: active.code,
      imagesDir: ctx.imagesDir || '',
      fontsPath: options.fontsPath ? path.resolve(String(options.fontsPath)) : '',
      match,
      imageSuffix,
    },
    autoOrdered,
  };
}

/**
 * 内部：载入 + 解析 + 匹配（返回上下文，含 parsed 与图源池）。
 * @param {string} source 输入路径（txt / .fonts.txt / .json / .zip / 目录）
 * @param {object} [options]
 */
export async function loadSource(source, options = {}) {
  if (typeof source !== 'string' || source.trim() === '') {
    throw new InputError('source 必须是文件或目录路径');
  }
  const abs = path.resolve(source);
  let st;
  try {
    st = await fs.promises.stat(abs);
  } catch {
    throw new InputError(`输入不存在：${abs}`);
  }
  let ctx;
  if (st.isDirectory()) ctx = await loadDirectory(abs, options);
  else if (/\.zip$/i.test(abs)) ctx = await loadZip(abs, options);
  else ctx = await loadSingleFile(abs, options);
  ctx.options = options;
  return ctx;
}

/**
 * 读取输入并返回 JSON 可序列化的摘要（给 UI / CLI 预览用）。
 * @param {string} source
 * @param {{lang?:string, selectedLanguages?:any, imagesDir?:string, fontsPath?:string, match?:string, imageSuffix?:string}} [options]
 */
export async function loadInput(source, options = {}) {
  const ctx = await loadSource(source, options);
  return buildSummary(ctx, options);
}

export { IMAGE_EXTENSIONS, normalizeAllowlist };
