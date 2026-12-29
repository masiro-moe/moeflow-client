/**
 * LabelPlus 文本解析器（标准版 / 带字体版 #MOEFLOW-FONTS 1 / .json）
 *
 * 解析规则尽量 1:1 复刻 PS-Script v1.8.1 `src/text_parser.ts::lpTextParser`：
 *  - 起始块：`1,0` / `-` / 分组名(CR 分隔) / `-` / 注释（可再跟 `-` 分隔的扩展块）
 *  - 文件行：`>>>>>>>>[name]<<<<<<<<`
 *  - 框行：  `----------------[i]----------------[x,y,groupIdx]`
 *  - 内容：  框行之后到下一条文件行/框行之间的所有行，以 "\r" 连接后 .trim()
 *  - 文件结尾若是框行（没有内容行）则该框不会被 PS 记录（这里同样不记录）
 *
 * 字体块（PLAN.md §1，冻结契约）在头部（第一个文件行之前）：
 *   #MOEFLOW-FONTS 1
 *   {"kind":"meta","v":1,"lang":"zh-CN"}
 *   {"kind":"file","name":"0001.jpg","labels":[{"i":1,"of":"...","ow":"H",...}]}
 * 它位于注释块之后，不改变原有任何行；PS-Script 的 parser 会忽略它（只处理上述两种行）。
 * 解析时把字体块从头部摘掉后再按原逻辑解析，因此 groups/comment 与标准版一致。
 *
 * 本文件不依赖 fs / npm 依赖，纯函数，方便 UI 直接 import。
 */

export class LabelPlusParseError extends Error {
  constructor(message, details = {}) {
    super(message);
    this.name = 'LabelPlusParseError';
    this.code = 'LABELPLUS_PARSE';
    Object.assign(this, details);
  }
}

export const FONTS_MARKER_RE = /^#MOEFLOW-FONTS\s+(\d+)\s*$/;

/** 按 \r\n / \n / \r 切行并去掉 BOM。 */
export function splitTextLines(text) {
  return String(text ?? '').replace(/^\uFEFF/, '').split(/\r\n|\n|\r/);
}

/**
 * 判断一行是 filehead / labelhead / unknown。与 PS-Script `judgeLineType` 同逻辑。
 * @returns {{type:'filehead',title:string}|{type:'labelhead',title:string,values:string[]}|{type:'unknown'}}
 */
export function judgeLineType(rawLine) {
  let str = String(rawLine ?? '').trim();
  if (str.substring(0, 6) === '>>>>>>') {
    const p = str.indexOf('>[');
    if (p < 0) return { type: 'unknown' };
    str = str.slice(2 + p);
    const index = str.search(/\]<{6,}$/);
    if (index < 0) return { type: 'unknown' };
    return { type: 'filehead', title: str.substring(0, index) };
  }
  if (str.substring(0, 6) === '------') {
    const p = str.indexOf('-[');
    if (p < 0) return { type: 'unknown' };
    str = str.slice(2 + p);
    let index = str.search(/\]-{6,}\[/);
    if (index < 0) return { type: 'unknown' };
    const title = str.substring(0, index);
    const p2 = str.indexOf('-[');
    if (p2 < 0) return { type: 'unknown' };
    str = str.slice(2 + p2);
    index = str.search(/\]$/);
    if (index < 0) return { type: 'unknown' };
    const values = str.substring(0, index).split(',');
    return { type: 'labelhead', title, values };
  }
  return { type: 'unknown' };
}

export function emptyFonts() {
  return { present: false, version: null, meta: {}, files: {}, warnings: [] };
}

function normFontString(v) {
  if (v === undefined || v === null) return null;
  const s = String(v);
  return s === '' ? null : s;
}

/** 字体 PostScript 名数组（ops/rps）：接受字符串或字符串数组；空 → null。 */
function normFontArray(v) {
  if (v === undefined || v === null) return null;
  const arr = Array.isArray(v) ? v : [v];
  const out = arr.map((x) => (x === undefined || x === null ? '' : String(x).trim())).filter((x) => x !== '');
  return out.length ? out : null;
}

/** task-305：字体标签里可带的「手动方向」（horizontal / vertical；其它 = null） */
export function normalizeLabelDirection(v) {
  const s = String(v ?? '').trim().toLowerCase();
  return s === 'horizontal' || s === 'vertical' ? s : null;
}

/** task-305：字体标签里可带的框 bbox（归一化 [l,t,r,b] 或 {left,top,right,bottom}；非法 = null） */
export function normalizeLabelBox(v) {
  if (v === undefined || v === null) return null;
  let arr = null;
  if (Array.isArray(v) && v.length === 4 && v.every((n) => typeof n === 'number' && Number.isFinite(n))) {
    arr = v;
  } else if (typeof v === 'object' && !Array.isArray(v)) {
    const nums = [v.left ?? v.l ?? v.x0, v.top ?? v.t ?? v.y0, v.right ?? v.r ?? v.x1, v.bottom ?? v.b ?? v.y1];
    if (nums.every((n) => typeof n === 'number' && Number.isFinite(n))) arr = nums;
  }
  if (!arr) return null;
  const [l, t, r, b] = arr;
  if (!(r > l) || !(b > t)) return null;
  return { left: l, top: t, right: r, bottom: b };
}

/**
 * task-306：字体标签里可带的框多边形（归一化 8 浮点 [x1,y1,…,x4,y4]；4 标量 bbox 也接受）。
 * 旧像素单位（任一坐标 >1.5）原样保留，由 whiten.mjs 按页面尺寸换算；非法 = null。
 */
export function normalizeLabelPoly(v) {
  if (v === undefined || v === null) return null;
  let nums = null;
  if (Array.isArray(v)) {
    if (v.length === 8 && v.every((n) => typeof n === 'number' && Number.isFinite(n))) {
      nums = v.slice();
    } else if (v.length === 4 && v.every((n) => typeof n === 'number' && Number.isFinite(n))) {
      const [l, t, r, b] = v;
      nums = [l, t, r, t, r, b, l, b];
    } else if (
      Array.isArray(v) &&
      v.length >= 3 &&
      v.every((p) => Array.isArray(p) && p.length >= 2 && Number.isFinite(Number(p[0])) && Number.isFinite(Number(p[1])))
    ) {
      nums = [];
      for (const p of v) nums.push(Number(p[0]), Number(p[1]));
    }
  } else if (typeof v === 'object') {
    const arr = [v.left ?? v.l ?? v.x0, v.top ?? v.t ?? v.y0, v.right ?? v.r ?? v.x1, v.bottom ?? v.b ?? v.y1];
    if (arr.every((n) => typeof n === 'number' && Number.isFinite(n))) {
      const [l, t, r, b] = arr;
      nums = [l, t, r, t, r, b, l, b];
    }
  }
  if (!nums || nums.length < 8 || nums.length % 2 !== 0) return null;
  return nums;
}

export function normalizeFontRecord(rec, fallbackIndex = null) {
  const iNum = rec && rec.i !== undefined && rec.i !== null && rec.i !== '' ? Number(rec.i) : fallbackIndex;
  const out = {
    i: Number.isFinite(iNum) ? iNum : fallbackIndex,
    of: normFontString(rec?.of),
    ow: normFontString(rec?.ow),
    ofk: normFontString(rec?.ofk),
    ops: normFontArray(rec?.ops),
    rf: normFontString(rec?.rf),
    rw: normFontString(rec?.rw),
    rfk: normFontString(rec?.rfk),
    rps: normFontArray(rec?.rps),
    rm: !!rec?.rm,
  };
  // task-305：可选的方向 / 框几何（嵌字模式「切换为横排/竖排」持久化 → 客户端 PSD 逐框方向）。
  // 仅当标签里带了才出现（旧标签 / 旧字体块字节不变）。
  const dir = normalizeLabelDirection(rec?.dir ?? rec?.direction ?? rec?.orientation ?? rec?.manualOrientation);
  if (dir) out.dir = dir;
  const box = normalizeLabelBox(rec?.box ?? rec?.bbox);
  if (box) out.box = box;
  // task-306：涂白用归一化多边形（来自 source.vertices_json；与 dir/box 各自独立、旧标签缺省不变）
  const poly = normalizeLabelPoly(rec?.poly ?? rec?.polygon ?? rec?.vertices);
  if (poly) out.poly = poly;
  // task-313：涂白缓存/调试用稳定框标识（slid/rank/position_type；缺省不写，旧标签不变）
  if (rec?.slid !== undefined && rec?.slid !== null && String(rec.slid).trim() !== '') {
    out.slid = String(rec.slid).trim();
  }
  for (const key of ['rank', 'position_type', 'positionType']) {
    const raw = rec?.[key];
    if (raw !== undefined && raw !== null && raw !== '' && Number.isFinite(Number(raw))) {
      out[key === 'positionType' ? 'position_type' : key] = Number(raw);
    }
  }
  return out;
}

/**
 * 解析字体块正文（`#MOEFLOW-FONTS` 之后的行）。
 * @param {string[]} lines
 * @param {number} version
 */
function parseFontBlockLines(lines, version) {
  const fonts = { present: true, version, meta: {}, files: {}, warnings: [] };
  if (version !== 1) {
    fonts.warnings.push(`不支持的 #MOEFLOW-FONTS 版本 ${version}（仅支持 1），已忽略字体块`);
    fonts.present = false;
    return fonts;
  }
  for (let k = 0; k < lines.length; k++) {
    const s = String(lines[k] ?? '').trim();
    if (!s) continue;
    if (s.startsWith('#')) {
      fonts.warnings.push(`字体块中出现未预期的标记行，已忽略：${s.slice(0, 60)}`);
      continue;
    }
    let obj;
    try {
      obj = JSON.parse(s);
    } catch (e) {
      fonts.warnings.push(`字体块 JSON 解析失败（已跳过该行）：${e.message}`);
      continue;
    }
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
      fonts.warnings.push('字体块中出现非对象 JSON，已跳过');
      continue;
    }
    let kind = obj.kind;
    if (!kind) {
      if (Array.isArray(obj.labels) || (typeof obj.name === 'string' && obj.labels)) kind = 'file';
      else if (obj.lang !== undefined || obj.v !== undefined) kind = 'meta';
    }
    if (kind === 'meta') {
      fonts.meta = {
        ...(obj.lang !== undefined ? { lang: obj.lang } : {}),
        ...(obj.v !== undefined ? { v: obj.v } : {}),
      };
      continue;
    }
    if (kind === 'file') {
      if (typeof obj.name !== 'string' || !obj.name) {
        fonts.warnings.push('字体块 file 记录缺少 name，已跳过');
        continue;
      }
      if (!Array.isArray(obj.labels)) {
        fonts.warnings.push(`字体块 file「${obj.name}」缺少 labels 数组，已跳过`);
        continue;
      }
      const recs = obj.labels.map((rec, idx) =>
        normalizeFontRecord(rec && typeof rec === 'object' ? rec : {}, idx + 1)
      );
      fonts.files[obj.name] = recs;
      continue;
    }
    fonts.warnings.push(`字体块中出现未知 kind=${String(kind)} 的记录，已跳过`);
  }
  return fonts;
}

/**
 * 从「第一个文件行之前」的行里摘出字体块。
 * @param {string[]} preLines
 * @returns {{fonts:object, lines:string[], warnings:string[]}}
 */
export function extractFontsBlock(preLines) {
  const lines = Array.isArray(preLines) ? preLines.slice() : [];
  let marker = -1;
  let version = null;
  for (let i = 0; i < lines.length; i++) {
    const m = FONTS_MARKER_RE.exec(String(lines[i] ?? '').trim());
    if (m) {
      marker = i;
      version = Number(m[1]);
      break;
    }
  }
  if (marker < 0) return { fonts: emptyFonts(), lines, warnings: [] };
  const fontLines = lines.slice(marker + 1);
  const kept = lines.slice(0, marker);
  const fonts = parseFontBlockLines(fontLines, version);
  return { fonts, lines: kept, warnings: fonts.warnings.slice() };
}

/** 只取字体块（用于独立的 `.fonts.txt` 与标准 txt 合并）。找不到时 present=false。 */
export function parseFontsOnly(text) {
  const lines = splitTextLines(text);
  if (lines.length && lines[lines.length - 1] === '' && /(?:\r\n|\n|\r)$/.test(String(text))) lines.pop();
  let firstFile = lines.length;
  for (let i = 0; i < lines.length; i++) {
    if (judgeLineType(lines[i]).type === 'filehead') { firstFile = i; break; }
  }
  if (firstFile === lines.length) {
    // 没有文件行：整个文本里找 marker
    const idx = lines.findIndex((l) => FONTS_MARKER_RE.test(String(l).trim()));
    if (idx >= 0) {
      const m = FONTS_MARKER_RE.exec(String(lines[idx]).trim());
      return parseFontBlockLines(lines.slice(idx + 1), Number(m[1]));
    }
    return emptyFonts();
  }
  return extractFontsBlock(lines.slice(0, firstFile)).fonts;
}

function parseStartBlocks(preLines) {
  // PS: notDealStr 每个 unknown 行前加 "\r"（首行也在最前面加 "\r"）；blocks[0] 的 parseInt 不受影响
  const str = '\r' + preLines.join('\r');
  const blocks = str.split('-');
  if (blocks.length < 3) {
    throw new LabelPlusParseError(
      'LabelPlus 文本头格式错误：缺少 `1,0` / `-` / 分组 / `-` / 注释 起始块（readStartBlocks fail）'
    );
  }
  const filehead = blocks[0].split(',');
  if (filehead.length < 2) {
    throw new LabelPlusParseError('LabelPlus 文本头格式错误：版本行应是 `1,0`（filehead format error）');
  }
  const firstVersion = parseInt(filehead[0], 10);
  const lastVersion = parseInt(filehead[1], 10);
  if (!Number.isFinite(firstVersion) || !Number.isFinite(lastVersion)) {
    throw new LabelPlusParseError('LabelPlus 文本头格式错误：版本号不是数字');
  }
  const groups = blocks[1].trim().split('\r').map((g) => g.trim());
  const comment = blocks[blocks.length - 1];
  return { version: { first: firstVersion, last: lastVersion }, groups, comment };
}

function attachFonts(files, fonts) {
  const warnings = [];
  if (!fonts.present) return warnings;
  for (const file of files) {
    const recs = fonts.files[file.name];
    if (!recs) continue;
    const byI = new Map();
    recs.forEach((rec, idx) => {
      const key = Number.isFinite(rec.i) ? rec.i : idx + 1;
      if (!byI.has(key)) byI.set(key, rec);
    });
    for (const label of file.labels) {
      const rec = byI.get(label.i) ?? null;
      label.font = rec ? { ...rec } : null;
    }
    if (recs.length !== file.labels.length) {
      warnings.push(`字体块：文件「${file.name}」有 ${recs.length} 条字体记录，与框数 ${file.labels.length} 不一致（按 i 关联）`);
    }
    for (const key of byI.keys()) {
      if (!Number.isInteger(key) || key < 1 || key > file.labels.length) {
        warnings.push(`字体块：文件「${file.name}」的字体记录 i=${key} 超出框号范围 1..${file.labels.length}`);
      }
    }
    file.fontsCount = recs.length;
  }
  for (const name of Object.keys(fonts.files)) {
    if (!files.some((f) => f.name === name)) {
      warnings.push(`字体块：文件「${name}」在正文中不存在，已忽略其字体记录`);
    }
  }
  return warnings;
}

/**
 * 把一份解析好的字体块合并进已解析的正文（用于「标准 .txt 内容 + .fonts.txt 字体块」）。
 * 若 fonts.present 为 true 则替换原 fonts 并重新关联到每个 label.font；否则保留原 fonts，只追加警告。
 * @param {object} parsed parseLabelText 的返回
 * @param {object} fonts parseFontsOnly / emptyFonts 的返回
 */
export function mergeFontsIntoParsed(parsed, fonts) {
  if (fonts && fonts.present) {
    parsed.fonts = fonts;
    parsed.meta = fonts.meta || {};
    for (const f of parsed.files) for (const l of f.labels) l.font = null;
    const fw = attachFonts(parsed.files, fonts);
    fonts.warnings = [...(fonts.warnings || []), ...fw];
    parsed.warnings = [...(parsed.warnings || []), ...(fonts.warnings || []).filter((w) => !(parsed.warnings || []).includes(w))];
    for (const f of parsed.files) f.fontsCount = Array.isArray(fonts.files[f.name]) ? fonts.files[f.name].length : 0;
  } else if (fonts && Array.isArray(fonts.warnings)) {
    for (const w of fonts.warnings) if (!parsed.warnings.includes(w)) parsed.warnings.push(w);
  }
  return parsed;
}

/**
 * 解析标准 / 带字体 LabelPlus 文本。
 * @param {string} text
 * @param {{sourceName?:string}} [options]
 * @returns {{groups:string[], comment:string, version:{first:number,last:number}, files:Array<{name:string,labels:Array,fontsCount?:number}>, images:Object, fonts:object, meta:object, warnings:string[]}}
 */
export function parseLabelText(text, options = {}) {
  const src = options.sourceName || '<text>';
  if (typeof text !== 'string') throw new LabelPlusParseError('LabelPlus 文本必须是字符串');
  const lines = splitTextLines(text);
  // ExtendScript 的 readln 循环不会读到文件末尾换行产生的「空行」
  if (lines.length && lines[lines.length - 1] === '' && /(?:\r\n|\n|\r)$/.test(text)) lines.pop();

  let firstFile = -1;
  for (let i = 0; i < lines.length; i++) {
    if (judgeLineType(lines[i]).type === 'filehead') { firstFile = i; break; }
  }
  if (firstFile < 0) {
    throw new LabelPlusParseError(`未找到文件行（>>>>>>>>[文件名]<<<<<<<<）：${src}`);
  }

  const extracted = extractFontsBlock(lines.slice(0, firstFile));
  const fonts = extracted.fonts;
  let header;
  try {
    header = parseStartBlocks(extracted.lines);
  } catch (e) {
    if (e instanceof LabelPlusParseError) e.message = `${e.message}（${src}）`;
    throw e;
  }

  const warnings = [...extracted.warnings];
  const files = [];
  const images = {};
  const firstType = judgeLineType(lines[firstFile]);
  let state = 'filehead';
  let nowFilename = firstType.title;
  let filenameList = [nowFilename];
  let labelData = {};
  labelData[nowFilename] = [];
  let notDealStr = '';
  let notDealLabelheadMsg = null;

  const pushLabel = () => {
    if (!notDealLabelheadMsg) return;
    const vals = notDealLabelheadMsg.values;
    const idx = Number.parseInt(vals[2], 10);
    const x = Number.parseFloat(vals[0]);
    const y = Number.parseFloat(vals[1]);
    if (!Number.isFinite(x) || !Number.isFinite(y)) {
      const where = `${src} 文件「${nowFilename}」框 #${notDealLabelheadMsg.title}`;
      throw new LabelPlusParseError(`框坐标不是数字：${where}（x=${JSON.stringify(vals[0])}, y=${JSON.stringify(vals[1])}）`);
    }
    const groupIndex = Number.isFinite(idx) ? idx : NaN;
    let group = header.groups[idx - 1];
    if (group === undefined) {
      group = '未分组';
      warnings.push(`${src} 文件「${nowFilename}」框 #${notDealLabelheadMsg.title} 的分组序号 ${vals[2]} 超出范围 1..${header.groups.length}，归入「未分组」`);
    }
    const i = Number.parseInt(notDealLabelheadMsg.title, 10);
    labelData[nowFilename].push({
      pos: labelData[nowFilename].length + 1,
      i: Number.isFinite(i) ? i : labelData[nowFilename].length + 1,
      x,
      y,
      group,
      groupIndex,
      contents: notDealStr.trim(),
      font: null,
    });
  };

  for (let k = firstFile + 1; k < lines.length; k++) {
    const lineStr = lines[k];
    const lineMsg = judgeLineType(lineStr);
    if (lineMsg.type === 'filehead') {
      if (state === 'context') pushLabel();
      labelData[lineMsg.title] = [];
      filenameList.push(lineMsg.title);
      nowFilename = lineMsg.title;
      notDealStr = '';
      state = 'filehead';
    } else if (lineMsg.type === 'labelhead') {
      if (state === 'filehead' || state === 'context') {
        if (state === 'context') pushLabel();
      }
      notDealStr = '';
      notDealLabelheadMsg = lineMsg;
      state = 'context';
    } else {
      notDealStr += '\r' + lineStr;
    }
  }
  // PS: `if (state == 'context' && lineMsg.type == 'unknown') push`
  if (state === 'context' && judgeLineType(lines[lines.length - 1]).type === 'unknown') pushLabel();

  const seen = new Set();
  for (const name of filenameList) {
    if (seen.has(name)) continue; // PS 的 filenameList 可能重复；最终 images 字典按 name 去重（后一次覆盖前一次）
    seen.add(name);
    files.push({ name, labels: labelData[name] || [] });
  }
  // 重复文件行：PS 的 labelData[name] 是最后一次覆盖的；以最终 labelData 为准
  for (const f of files) f.labels = labelData[f.name] || [];
  for (const f of files) {
    const recs = fonts.files[f.name];
    f.fontsCount = Array.isArray(recs) ? recs.length : 0;
    images[f.name] = f.labels;
  }
  const fw = attachFonts(files, fonts);
  fonts.warnings = [...(fonts.warnings || []), ...fw];
  warnings.push(...fw);

  const meta = fonts.meta || {};
  return {
    groups: header.groups,
    comment: header.comment,
    version: header.version,
    files,
    images,
    fonts,
    meta,
    warnings,
  };
}

/** 解析 LabelPlus .json 结构：`{path, groups, images}`（也兼容 `{files:[{name,labels}]}`）。 */
export function parseJsonLabelPlus(text, options = {}) {
  const src = options.sourceName || '<json>';
  let data;
  try {
    data = JSON.parse(String(text ?? '').replace(/^\uFEFF/, ''));
  } catch (e) {
    throw new LabelPlusParseError(`LabelPlus JSON 解析失败：${e.message}（${src}）`);
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new LabelPlusParseError(`LabelPlus JSON 顶层必须是对象：${src}`);
  }
  const warnings = [];
  const groups = Array.isArray(data.groups) ? data.groups.map((g) => String(g).trim()).filter((g) => g !== '') : [];

  const normalizeLabels = (fileLabel, arr, fileIndex, where) => {
    if (!Array.isArray(arr)) throw new LabelPlusParseError(`LabelPlus JSON：${where}.labels 必须是数组`);
    return arr.map((raw, idx) => {
      if (!raw || typeof raw !== 'object') throw new LabelPlusParseError(`LabelPlus JSON：${where} 第 ${idx + 1} 个框不是对象`);
      const lx = Number(raw.x);
      const ly = Number(raw.y);
      if (!Number.isFinite(lx) || !Number.isFinite(ly)) {
        throw new LabelPlusParseError(`LabelPlus JSON：${where} 第 ${idx + 1} 个框的 x/y 不是数字`);
      }
      let group = raw.group !== undefined && raw.group !== null ? String(raw.group) : (groups[0] ?? '');
      if (group !== '' && !groups.includes(group)) groups.push(group);
      const i = Number.isFinite(Number(raw.i)) ? Number(raw.i) : idx + 1;
      return {
        pos: idx + 1,
        i,
        x: lx,
        y: ly,
        group,
        groupIndex: groups.indexOf(group) + 1,
        contents: raw.contents === undefined || raw.contents === null ? '' : String(raw.contents),
        font: null,
      };
    });
  };

  const files = [];
  if (data.images && typeof data.images === 'object' && !Array.isArray(data.images)) {
    for (const [name, arr] of Object.entries(data.images)) {
      files.push({ name: String(name), labels: normalizeLabels(null, arr, files.length, `images[${JSON.stringify(name)}]`) });
    }
  } else if (Array.isArray(data.files)) {
    for (const f of data.files) {
      if (!f || typeof f !== 'object' || typeof f.name !== 'string') {
        throw new LabelPlusParseError('LabelPlus JSON：files 的每项必须有 name');
      }
      const arr = f.labels ?? f.images ?? [];
      files.push({ name: f.name, labels: normalizeLabels(f, arr, files.length, `files[${JSON.stringify(f.name)}]`) });
    }
  } else if (Array.isArray(data.labels)) {
    const name = String(data.name ?? data.path ?? 'page.json');
    files.push({ name, labels: normalizeLabels(null, data.labels, 0, 'root') });
  } else {
    throw new LabelPlusParseError(`LabelPlus JSON 缺少 images 或 files：${src}`);
  }

  const images = {};
  for (const f of files) images[f.name] = f.labels;

  let fonts = emptyFonts();
  if (data.fonts && typeof data.fonts === 'object') {
    fonts = {
      present: true,
      version: data.fonts.version ?? 1,
      meta: data.fonts.meta ?? {},
      files: {},
      warnings: [],
    };
    const srcFiles = data.fonts.files || {};
    for (const [name, recs] of Object.entries(srcFiles)) {
      if (Array.isArray(recs)) {
        fonts.files[name] = recs.map((rec, idx) => normalizeFontRecord(rec || {}, idx + 1));
      }
    }
  }
  const fw = attachFonts(files, fonts);
  fonts.warnings = fw;
  warnings.push(...fw);
  for (const f of files) f.fontsCount = Array.isArray(fonts.files[f.name]) ? fonts.files[f.name].length : 0;
  if (files.length === 0) warnings.push(`LabelPlus JSON 中没有任何文件/框：${src}`);

  return {
    groups,
    comment: typeof data.comment === 'string' ? data.comment : '',
    version: { first: 1, last: 0 },
    files,
    images,
    fonts,
    meta: fonts.meta || {},
    warnings,
  };
}

/** 自动判别 JSON / LabelPlus 文本。 */
export function parseText(text, options = {}) {
  const s = String(text ?? '');
  const cleaned = s.replace(/^\uFEFF/, '').trimStart();
  if (options.format === 'json' || (options.format !== 'labelplus' && cleaned.startsWith('{'))) {
    return parseJsonLabelPlus(s, options);
  }
  return parseLabelText(s, options);
}

/** 文件名去扩展名（与 PS-Script `stripFileSuffix` 同）。 */
export function stripFileSuffix(filename) {
  if (!filename) return '';
  const base = String(filename).replace(/\\/g, '/').split('/').pop();
  const idx = base.lastIndexOf('.');
  if (idx <= 0) return base;
  return base.substring(0, idx);
}

/** 取路径 basename（支持 / 与 \）。 */
export function baseName(p) {
  return String(p ?? '').replace(/\\/g, '/').split('/').pop();
}

/**
 * 把过滤白名单（数组或逗号分隔字符串）归一化；空 = 不过滤（null）。
 */
export function normalizeAllowlist(value) {
  if (value === undefined || value === null || value === '') return null;
  let arr;
  if (Array.isArray(value)) arr = value;
  else if (typeof value === 'string') arr = value.split(',');
  else if (value instanceof Set) arr = [...value];
  else arr = [value];
  arr = arr.map((v) => String(v).trim()).filter((v) => v !== '');
  return arr.length ? arr : null;
}

/**
 * 选择文件 / 分组。返回过滤后的文件视图（不改原对象）。
 * @param {{files:Array, groups:string[]}} parsed
 * @param {{selectedFiles?:any, selectedGroups?:any}} options
 */
export function selectFiles(parsed, options = {}) {
  const allowFiles = normalizeAllowlist(options.selectedFiles);
  const allowGroups = normalizeAllowlist(options.selectedGroups);
  const warnings = [];
  const fileNames = parsed.files.map((f) => f.name);
  if (allowFiles) {
    for (const n of allowFiles) {
      if (!fileNames.includes(n)) warnings.push(`所选文件「${n}」不在文本中，已忽略`);
    }
  }
  if (allowGroups) {
    for (const g of allowGroups) {
      if (!parsed.groups.includes(g)) warnings.push(`所选分组「${g}」不在文本的分组列表中，已忽略`);
    }
  }
  const files = [];
  let labelCount = 0;
  for (let fileIndex = 0; fileIndex < parsed.files.length; fileIndex++) {
    const f = parsed.files[fileIndex];
    if (allowFiles && !allowFiles.includes(f.name)) continue;
    const labels = allowGroups ? f.labels.filter((l) => allowGroups.includes(l.group)) : f.labels.slice();
    labelCount += labels.length;
    files.push({ name: f.name, fileIndex, labels, allLabelCount: f.labels.length, original: f });
  }
  return { files, labelCount, allowFiles, allowGroups, warnings };
}

/** 解析 `A->B|C->D`（与 PS-Script `textReplaceReader` 同规则）。 */
export function parseTextReplace(expr) {
  if (expr === undefined || expr === null || expr === '') return [];
  if (Array.isArray(expr)) {
    return expr.map((x) => {
      if (!x || typeof x !== 'object' || typeof x.from !== 'string' || x.from === '') {
        throw new Error('文本替换规则数组元素需为 {from, to}，且 from 非空');
      }
      return { from: x.from, to: x.to === undefined || x.to === null ? '' : String(x.to) };
    });
  }
  const str = String(expr);
  if (str === '') return [];
  const arr = [];
  for (const piece of str.split('|')) {
    if (piece === '') continue;
    const parts = piece.split('->');
    if (parts.length !== 2 || parts[0] === '') {
      throw new Error(`文本替换表达式格式错误：「${piece}」（应为 A->B|C->D，A 不能为空）`);
    }
    arr.push({ from: parts[0], to: parts[1] });
  }
  return arr;
}

/**
 * 按 PS-Script 逻辑替换文本：对每条规则，`while (text.indexOf(from) != -1) text = text.replace(from, to)`。
 * 若 to 自身包含 from（PS 会死循环），只替换一次并给出 warning。
 */
export function applyTextReplace(text, rules, warnings = []) {
  let out = String(text ?? '');
  for (const rule of rules || []) {
    const { from, to } = rule;
    if (!from) continue;
    if (to.includes(from)) {
      if (out.includes(from)) {
        out = out.replace(from, to);
        warnings.push(`文本替换规则「${from}->${to}」的替换文本包含原文，PS 原逻辑会死循环；这里只替换一次`);
      }
      continue;
    }
    let guard = 0;
    while (out.indexOf(from) !== -1) {
      out = out.replace(from, to);
      if (++guard > 100000) {
        warnings.push(`文本替换规则「${from}->${to}」迭代次数异常，已停止`);
        break;
      }
    }
  }
  return out;
}
