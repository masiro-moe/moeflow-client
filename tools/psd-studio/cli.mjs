#!/usr/bin/env node
/**
 * psd-studio CLI：拖入（命令行传入）LabelPlus txt / 带字体 txt / zip / 目录 → 输出 PSD。
 *
 * 用法：
 *   node cli.mjs <input> --out <dir> [options]
 *   node cli.mjs <input> --analyze          # 只看输入摘要（不生成）
 *   node cli.mjs --help
 *
 * 常见选项：
 *   --lang zh-CN                 zip 多语言时选择语言
 *   --font "微软雅黑"             全局字体（字体族/PostScript 名；不传=按框字体信息→默认 SimSun）
 *   --font-size 18               pt；0/不传=自动（min(w,h)/90 px 等效；按 PPI 换算成 pt）
 *   --leading 120                自动行距 %（0=不设置）
 *   --tracking 0|25|-25          字距 tracking（PS 1/1000 em；默认 0 = 不写 style.tracking）
 *   --direction keep|horizontal|vertical   keep（默认）= 跟随项目：逐框按 bbox 像素宽高（高≥宽=竖排）
 *   --color '#000000'            文字颜色
 *   --antialias 5                0=关 1=无 2=锐利 3=犀利 4=浑厚 5=平滑
 *   --ppi 300                    只改分辨率元数据（不重采样）；0=按 72dpi
 *   --replace 'A->B|C->D'        文本替换（同 PS-Script 循环规则）
 *   --auto-whiten                启用涂白（Safe 每框独立层；--whiten-algo hybrid = 固定 2 层；old --overlay-groups 也迁移为它）
 *   --whiten-algo bubble|text|hybrid  涂白算法（hybrid 处理全部 label，固定「整泡 hybrid-b」+「仅文字 hybrid-a/n」2 层）
 *   --no-whiten-solid-bg         关闭纯色底涂白（默认开：非白纯色底黑底/暗底擦字回填底色）
 *   --whiten-texture-auto / --no-whiten-texture-auto  网点/半透明框自动修复（实验性；默认开：S1 只擦字保留底纹）
 *   --whiten-auto-outside / --no-whiten-auto-outside  框外自动注记（默认 auto：solidBg 或 textureAuto 开启时生效）
 *   --whiten-experimental        pattern-bubble 整泡白填（实验性；默认关）
 *   --whiten-export-all / --no-whiten-export-all  R26：导出全部已生成涂白层（默认开，隐藏层保留 hidden 状态）/ 只导出当前可见层
 *   --whiten-state-map <file>    R26/R27：导出浏览 whiten state 计划（pageName → {state, generativeLayers, hybridLayers}）；
 *                                按 state 排层/可见性（Safe + hybrid 方法层 + 生成式层）
 *   --no-font-info               不用带字体 txt 的按框字体（等价 --font-mode global）
 *   --font-mode replace|original|global
 *   --no-layer-group             文字层不平铺组
 *   --index                      输出序号文本层（Arial，Label 组）
 *   --files a,b / --groups 框内,框外   选择文件/分组
 *   --match auto|name|order      外置图源匹配（zip 内按名）
 *   --image-suffix .png          替换图源后缀
 *   --images-dir <dir>           外置图源目录
 *   --fonts-path <file>          显式指定 .fonts.txt
 *   --text-only --width 1000 --height 1500   无图页用空白画布生成文字
 *   --strict                     缺图直接失败
 *   --font-map '黑体=SimHei|...'  显示名→PS 字体名 自定义映射
 *   --no-weight                  B/H 字重不用 fauxBold 近似
 *   --json                       只输出 JSON 结果（机读）
 */
import fs from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import {
  VERSION,
  loadInput,
  generatePages,
  summarizeResult,
  parseText,
  DEFAULT_OPTIONS,
  normalizeOptions,
  pickLabelFont,
} from './lib/index.mjs';

const HELP = `psd-studio CLI v${VERSION}
把 LabelPlus 文本 / 带字体文本 / 完整 zip / 项目目录 → 每个图片页一个 PSD（背景图 + 分组文字层）。

用法：
  node cli.mjs <input> --out <dir> [options]
  node cli.mjs <input> --analyze
  node cli.mjs --help

<input> 可以是 .txt / .fonts.txt / .json / .zip / 目录（images/ + translations/ + project.json）
--out 默认 ./psd-out

选项：
  --lang <code>                zip 多语言时选语言（默认：project.json 的语言或带字体版）
  --languages <a,b>            多语言：≥2 个语言 code → 一份 PSD 里每语言一个顶层大组（框内/框外仍分组）
  --font <name>                全局字体（显示名/PostScript 名；不传=按框字体→SimSun）
  --font-size <pt>             字号 pt；0=自动（min(w,h)/90 px，按有效 PPI 换算为 pt）
  --leading <pct>              自动行距百分比（默认 120；0=不设置）
  --tracking <n>               字距 tracking（PS 1/1000 em：0 | 25 | -25；默认 0 = 不写 style.tracking）
  --direction <d>              keep | horizontal | vertical（keep 默认 = 跟随项目：逐框按 bbox 像素宽高判定，高≥宽=竖排；vertical 实验性）
  --color <#RRGGBB>            文字颜色（默认 #000000）
  --antialias <0-5>            0=关 1=无 2=锐利 3=犀利 4=浑厚 5=平滑（默认 5）
  --ppi <n>                    分辨率元数据（默认 0→72dpi；不重采样）
  --replace <expr>             文本替换 A->B|C->D（可重复 / 用 | 分隔）
  --auto-whiten                启用涂白（默认关；SafeBubble/SafeText 每框一层；hybrid=固定 2 层）
  --whiten-algo bubble|text|hybrid  涂白算法（默认 bubble：SafeBubble 失败回退 SafeText；text=仅文字；
                               hybrid=混合引擎：固定 2 层「整泡 hybrid-b」+「仅文字 hybrid-a/n」，处理全部 label，
                               在「涂白」组内、bg 之上文字组之下；仅 --auto-whiten 时生效）
  --whiten-range <g1,g2>       涂白范围分组名（默认 框内；框外需显式；仅 bubble/text 生效，hybrid 忽略）
  --whiten-fill bubble|white   涂白层填充（默认 bubble=气泡底色众数色；white=纯白；仅 bubble/text 生效，hybrid 忽略）
  --whiten-mode singleGroup|perBox  图层分组（默认 singleGroup=全部涂白一个「涂白」组；perBox=每框与文字同组；
                               hybrid 不适用：固定 2 层 singleGroup，传 perBox 会 warning 并忽略）
  --whiten-contract <pt>       描边保护内缩 pt（默认 2pt；按 effPpi 换算 px；0=不内缩；hybrid 忽略）
  --whiten-seed-pad <px>       仅找背景种子的 ROI 外扩 px（默认 4；从不直接填充 ROI；hybrid 忽略）
  --whiten-solid-bg            纯色底涂白（默认开）：非白纯色底（黑底/暗底等）擦字回填底色；D1 白字（hybrid 忽略）
  --no-whiten-solid-bg         关闭纯色底涂白（加 --auto-whiten 时生效；hybrid 忽略）
  --whiten-texture-auto        网点/半透明框自动修复（实验性；默认开）：自动执行 S1 ink-only-patch，只擦字、保留网点/底纹，不整泡填白（hybrid 忽略）
  --no-whiten-texture-auto     关闭网点/半透明框自动修复（加 --auto-whiten 时生效；hybrid 忽略）
  --whiten-auto-outside        框外自动注记（实验性；默认 auto：solidBg 或 textureAuto 开启时生效）：仅对范围外框外目标尝试 D1/平涂/S1，不整泡填白、不跑 SafeText（hybrid 忽略）
  --no-whiten-auto-outside     关闭框外自动注记（默认 auto；显式关闭后框外 label 完全复旧、不成为 target；hybrid 忽略）
  --whiten-experimental        网点/透明气泡整泡白填（实验性；pattern-bubble）：闭合网点/透明气泡整泡净色填充；默认关（hybrid 忽略）
  --whiten-cache-dir <dir>     涂白预计算缓存目录（export-browser；命中复用，miss 现算并写回；仅 Safe 生效，hybrid 不读不写）
  --whiten-export-all          导出全部已生成涂白层（R26；默认开）：包含当前隐藏层，PSD 保留 hidden 状态
  --no-whiten-export-all       只导出当前可见涂白层（R26；隐藏层不写入 PSD）
  --whiten-state-map <file>    R26/R27：导出浏览 whiten state 计划 JSON（pageName → {state, generativeLayers, hybridLayers}）
                               → 按界面顺序/可见性导出「涂白」组（Safe 层 + hybrid 方法层 + 生成式层）
  --overlay-groups <g1,g2>     旧选项：自动等同于 --auto-whiten --whiten-range <g1,g2>（新安全算法）
  --overlay-tolerance <n>      涂白容差 0..255（默认 16；也用于 SafeBubble/SafeText）
  --font-mode <m>              replace | original | global（默认 replace：rf→of→全局→默认）
  --no-font-info               等价 --font-mode global
  --no-layer-group             不按分组建组（文字层平铺）
  --index                      输出序号文本层（Arial，Label 组）
  --files <a,b>                只导入指定文件（label 文件 name，精确匹配）
  --groups <框内,框外>          只导入指定分组
  --match <m>                  auto | name | order（外置图源；默认 auto）
  --image-suffix <.png>        替换图源后缀
  --images-dir <dir>           外置图源目录
  --fonts-path <file>          显式 .fonts.txt（与标准 txt 合并）
  --text-only                  缺图页用空白画布生成文字层
  --width <px> --height <px>   text-only 空白画布尺寸（默认 1000×1500）
  --strict                     缺图直接报错退出
  --font-map '名=PS名|名2=PS名2'  自定义字体映射（覆盖内置别名）
  --no-weight                  不用 fauxBold 近似 B/H 字重
  --doc-template <no|auto|custom>  （模板暂不支持；auto/custom 按 no 处理并警告）
  --analyze                    只打印输入摘要（不生成）
  --json                       机读：stdout 只输出 JSON 结果
  --quiet                      少打印
  --help, -h                   帮助；--version 版本

退出码：0 成功（至少生成 1 个 PSD）；1 参数/解析/生成失败或无任何 PSD。
`;

function parseArgs(argv) {
  const flags = {};
  const positionals = [];
  const BOOL_FLAGS = new Set([
    'no-font-info', 'no-layer-group', 'index', 'text-only', 'strict', 'no-weight',
    'analyze', 'json', 'quiet', 'help', 'version', 'dry-run', 'auto-whiten', 'whiten-experimental',
    'whiten-solid-bg', 'no-whiten-solid-bg', 'whiten-texture-auto', 'no-whiten-texture-auto',
    'whiten-auto-outside', 'no-whiten-auto-outside',
    'whiten-export-all', 'no-whiten-export-all',
  ]);
  const VALUE_FLAGS = new Set([
    'out', 'lang', 'languages', 'font', 'font-size', 'leading', 'text-leading', 'tracking', 'direction', 'color', 'antialias', 'anti-alias',
    'ppi', 'replace', 'overlay-groups', 'overlay-tolerance', 'font-mode', 'files', 'groups', 'match',
    'whiten-mode', 'whiten-layer-mode', 'whiten-algo', 'whiten-fill', 'whiten-range', 'whiten-contract', 'whiten-seed-pad', 'whiten-cache-dir',
    'whiten-state-map',
    'image-suffix', 'images-dir', 'fonts-path', 'width', 'height', 'font-map', 'doc-template', 'default-font',
  ]);
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--') {
      positionals.push(...argv.slice(i + 1));
      break;
    }
    if (a === '-h') { flags.help = true; continue; }
    if (a === '-o' || a === '-i') { flags.out = argv[++i]; continue; }
    if (!a.startsWith('--')) {
      positionals.push(a);
      continue;
    }
    let key;
    let val;
    const eq = a.indexOf('=');
    if (eq >= 0) {
      key = a.slice(2, eq);
      val = a.slice(eq + 1);
    } else {
      key = a.slice(2);
    }
    if (BOOL_FLAGS.has(key)) {
      if (val !== undefined) throw new Error(`--${key} 是开关，不接受值`);
      flags[key] = true;
      continue;
    }
    if (!VALUE_FLAGS.has(key)) throw new Error(`未知选项 --${key}（用 --help 看用法）`);
    if (val === undefined) {
      val = argv[++i];
      if (val === undefined || (val.startsWith('--') && val !== '--')) throw new Error(`选项 --${key} 缺少值`);
    }
    if (key === 'replace' && flags.replace) flags.replace = flags.replace + '|' + val;
    else flags[key] = val;
  }
  return { flags, positionals };
}

function parseNum(v, name) {
  const n = Number(v);
  if (!Number.isFinite(n)) throw new Error(`--${name} 需要数字，收到 ${JSON.stringify(v)}`);
  return n;
}

function parseFontMap(s) {
  if (!s) return null;
  const out = {};
  for (const piece of String(s).split('|')) {
    if (!piece.trim()) continue;
    const m = /^(.*?)=(.*)$/.exec(piece);
    if (!m || !m[1].trim()) throw new Error(`--font-map 格式应为 '显示名=PS名|显示名2=PS名2'，收到：${piece}`);
    out[m[1].trim()] = m[2].trim();
  }
  return Object.keys(out).length ? out : null;
}

function buildOptions(flags) {
  const o = {};
  // task-231：`--lang` 必须进 options —— generatePages() 只认 options.lang（之前漏了这行，
  // 生成模式会无视 --lang 回退到 project.json 的第一个语言；--analyze 走 loadInput 不受影响）
  if (flags.lang !== undefined) o.lang = flags.lang;
  if (flags.font !== undefined) o.font = flags.font;
  if (flags['font-size'] !== undefined) o.fontSize = parseNum(flags['font-size'], 'font-size');
  if (flags.leading !== undefined) o.textLeading = parseNum(flags.leading, 'leading');
  if (flags['text-leading'] !== undefined) o.textLeading = parseNum(flags['text-leading'], 'text-leading');
  // task-287：--tracking 0|25|-25（也接受 "+25"）→ letterSpacing（PS 1/1000 em）
  if (flags.tracking !== undefined) {
    const track = flags.tracking === '0' ? 0 : Number(flags.tracking);
    if (!Number.isFinite(track)) throw new Error(`--tracking 需要数字（0 | 25 | -25），收到 ${JSON.stringify(flags.tracking)}`);
    o.letterSpacing = track;
  }
  if (flags.direction !== undefined) o.textDirection = flags.direction;
  if (flags.color !== undefined) o.textColor = flags.color;
  if (flags.antialias !== undefined) o.antiAlias = flags.antialias;
  if (flags['anti-alias'] !== undefined) o.antiAlias = flags['anti-alias'];
  if (flags.ppi !== undefined) o.ppi = parseNum(flags.ppi, 'ppi');
  if (flags.replace !== undefined) o.textReplace = flags.replace;
  // task-306：安全涂白。旧的 --overlay-groups 迁移为 autoWhiten=true + whitenRange（新安全算法）；
  // 旧的 --overlay-tolerance = whitenTolerance（默认 16）。
  if (flags['overlay-groups'] !== undefined) {
    o.autoWhiten = true;
    if (flags['whiten-range'] === undefined) o.whitenRange = flags['overlay-groups'];
  }
  if (flags['overlay-tolerance'] !== undefined) o.whitenTolerance = parseNum(flags['overlay-tolerance'], 'overlay-tolerance');
  if (flags['auto-whiten']) o.autoWhiten = true;
  if (flags['whiten-solid-bg']) o.whitenSolidBg = true;
  if (flags['no-whiten-solid-bg']) o.whitenSolidBg = false;
  // R25：网点/半透明框自动修复（S1 ink-only-patch；默认开，可 --no-whiten-texture-auto 关闭）。
  // 旧 --whiten-experimental 保持不变 = pattern-bubble 整泡白填实验（默认关），两者独立。
  if (flags['whiten-texture-auto']) o.whitenTextureAuto = true;
  if (flags['no-whiten-texture-auto']) o.whitenTextureAuto = false;
  // R25 追加：框外自动注记（默认 auto = null；由 solidBg||textureAuto 解析）；显式开关可强制 on/off。
  if (flags['whiten-auto-outside']) o.whitenAutoOutside = true;
  if (flags['no-whiten-auto-outside']) o.whitenAutoOutside = false;
  if (flags['whiten-experimental']) o.whitenExperimental = true;
  if (flags['whiten-range'] !== undefined) o.whitenRange = flags['whiten-range'];
  if (flags['whiten-algo'] !== undefined) o.whitenAlgorithm = flags['whiten-algo'];
  if (flags['whiten-fill'] !== undefined) o.whitenFill = flags['whiten-fill'];
  if (flags['whiten-mode'] !== undefined) o.whitenLayerMode = flags['whiten-mode'];
  if (flags['whiten-layer-mode'] !== undefined) o.whitenLayerMode = flags['whiten-layer-mode'];
  if (flags['whiten-contract'] !== undefined) o.whitenContract = parseNum(flags['whiten-contract'], 'whiten-contract');
  if (flags['whiten-seed-pad'] !== undefined) o.whitenSeedPad = parseNum(flags['whiten-seed-pad'], 'whiten-seed-pad');
  if (flags['whiten-cache-dir'] !== undefined) o.whitenCacheDir = flags['whiten-cache-dir'];
  // R26（task-98）：导出浏览图层管理 state → PSD（顺序/可见性/全量/生成式层）
  if (flags['whiten-export-all']) o.whitenExportAll = true;
  if (flags['no-whiten-export-all']) o.whitenExportAll = false;
  if (flags['whiten-state-map'] !== undefined) {
    let raw;
    try {
      raw = JSON.parse(fs.readFileSync(flags['whiten-state-map'], 'utf8'));
    } catch (e) {
      throw new Error(`--whiten-state-map 读取/解析失败：${e && e.message ? e.message : e}`);
    }
    const pages = raw && typeof raw === 'object' && raw.pages && typeof raw.pages === 'object' ? raw.pages : raw;
    if (!pages || typeof pages !== 'object' || Array.isArray(pages)) {
      throw new Error('--whiten-state-map 需要 JSON 对象（{pages:{<pageName>:{state,generativeLayers,hybridLayers}}}）');
    }
    o.whitenStateByPage = pages;
  }
  // task-287：--languages zh-CN,en-US（≥2 个 → 一份 PSD 多语言顶层组；单个 → 单语言）
  if (flags.languages !== undefined) {
    const list = String(flags.languages).split(',').map((s) => s.trim()).filter(Boolean);
    if (list.length === 1) o.lang = list[0];
    else o.selectedLanguages = list;
  }
  if (flags['font-mode'] !== undefined) o.fontMode = flags['font-mode'];
  if (flags['no-font-info']) o.useFontInfo = false;
  if (flags['no-layer-group']) o.noLayerGroup = true;
  if (flags.index) o.outputLabelIndex = true;
  if (flags.files !== undefined) o.selectedFiles = flags.files;
  if (flags.groups !== undefined) o.selectedGroups = flags.groups;
  if (flags.match !== undefined) o.match = flags.match;
  if (flags['image-suffix'] !== undefined) o.imageSuffix = flags['image-suffix'];
  if (flags['images-dir'] !== undefined) o.imagesDir = flags['images-dir'];
  if (flags['fonts-path'] !== undefined) o.fontsPath = flags['fonts-path'];
  if (flags['text-only']) o.textOnly = true;
  if (flags.width !== undefined) o.width = parseNum(flags.width, 'width');
  if (flags.height !== undefined) o.height = parseNum(flags.height, 'height');
  if (flags.strict) o.strictMissingImages = true;
  if (flags['font-map'] !== undefined) o.fontMap = parseFontMap(flags['font-map']);
  if (flags['no-weight']) o.fontWeightMode = 'off';
  if (flags['doc-template'] !== undefined) o.docTemplate = flags['doc-template'];
  if (flags['default-font'] !== undefined) o.defaultFont = flags['default-font'];
  return o;
}

function fmtFixed(n, digits = 2) {
  return Number.isFinite(n) ? String(Math.round(n * 10 ** digits) / 10 ** digits) : String(n);
}

async function main() {
  let parsed;
  try {
    parsed = parseArgs(process.argv.slice(2));
  } catch (e) {
    console.error(`参数错误：${e.message}\n\n${HELP}`);
    process.exitCode = 1;
    return;
  }
  const { flags, positionals } = parsed;
  if (flags.help) {
    console.log(HELP);
    return;
  }
  if (flags.version) {
    console.log(`psd-studio CLI v${VERSION}`);
    return;
  }
  if (positionals.length === 0) {
    console.error(`缺少输入文件/目录。\n\n${HELP}`);
    process.exitCode = 1;
    return;
  }
  if (positionals.length > 1) {
    console.error(`只能给一个输入（收到 ${positionals.length} 个）：${positionals.join(' ')}`);
    process.exitCode = 1;
    return;
  }
  const inputPath = path.resolve(positionals[0]);
  const jsonMode = !!flags.json;
  const quiet = !!flags.quiet || jsonMode;
  const say = (...args) => { if (!quiet) console.log(...args); };

  let options;
  try {
    options = buildOptions(flags);
  } catch (e) {
    console.error(`参数错误：${e.message}`);
    process.exitCode = 1;
    return;
  }

  // 输出目录（非 analyze）
  let outDir = null;
  if (!flags.analyze && !flags['dry-run']) {
    outDir = path.resolve(flags.out || path.join(process.cwd(), 'psd-out'));
  }

  // ---------- analyze ----------
  if (flags.analyze || flags['dry-run']) {
    try {
      const summary = await loadInput(inputPath, {
        lang: flags.lang || undefined,
        imagesDir: flags['images-dir'] || undefined,
        fontsPath: flags['fonts-path'] || undefined,
        match: flags.match || 'auto',
        imageSuffix: flags['image-suffix'] || '',
      });
      if (jsonMode) {
        console.log(JSON.stringify(summary, null, 2));
      } else {
        console.log(`输入：${summary.source}（${summary.kind}）`);
        console.log(`标题：${summary.title}`);
        console.log(`语言：${summary.languages.map((l) => `${l.code}${l.hasFonts ? '（带字体）' : ''}${l.default ? '[默认]' : ''}`).join('  ')}`);
        console.log(`文件 ${summary.fileCount} 个 / 框 ${summary.labelCount} 个 / 图源 ${summary.imageCount} 张 / 已匹配 ${summary.matchedImages}`);
        for (const f of summary.files) {
          const img = f.image ? f.image.matchedFile : '缺图';
          console.log(`  - ${f.name}：${f.labelCount} 框，分组 ${f.groups.join('/') || '-'}，图源 ${img}${f.hasFonts ? `，字体 ${f.fontsCount} 条` : ''}`);
        }
        console.log(`分组：${summary.groups.map((g) => `${g.name}(${g.labelCount})`).join('  ')}`);
        if (summary.warnings.length) {
          console.log('警告：');
          for (const w of summary.warnings) console.log(`  ! ${w}`);
        }
      }
      process.exitCode = 0;
    } catch (e) {
      console.error(`分析失败：${e.message}`);
      process.exitCode = 1;
    }
    return;
  }

  // ---------- generate ----------
  try {
    say(`psd-studio CLI v${VERSION}`);
    say(`输入：${inputPath}`);
    say(`输出：${outDir}`);
    const result = await generatePages(inputPath, options, outDir);
    if (!result.ok) {
      process.exitCode = 1;
    }
    if (jsonMode) {
      console.log(JSON.stringify(summarizeResult(result), null, 2));
    } else {
      console.log(`语言：${result.language}`);
      for (const o of result.outputs) {
        console.log(
          `  ✓ ${o.file}  ${o.width}×${o.height}  文字层 ${o.textLayers}${o.indexLayers ? ` + 序号 ${o.indexLayers}` : ''}${o.skippedLabels ? `，跳过空框 ${o.skippedLabels}` : ''}${o.missingImage ? '（无图·textOnly）' : ''}`
        );
      }
      if (result.skipped.length) {
        console.log('跳过：');
        for (const s of result.skipped) console.log(`  - ${s.name}：${s.reason}${s.error ? `（${s.error}）` : ''}`);
      }
      if (result.warnings.length) {
        console.log('警告：');
        for (const w of result.warnings) console.log(`  ! ${w}`);
      }
      const st = result.stats;
      console.log(
        `完成：生成 ${st.pages} 个 PSD（文字层 ${st.textLayers}，序号层 ${st.indexLayers}，跳过空框 ${st.skippedLabels}，缺图 ${st.missingImages}，跳过文件 ${st.skippedFiles}）`
      );
      console.log(`输出目录：${result.outDir}`);
      if (!result.ok) console.error('未生成任何 PSD（请检查上面的警告 / 图源匹配）');
    }
  } catch (e) {
    if (jsonMode) {
      console.log(JSON.stringify({ ok: false, error: e.message, code: e.code || null }));
    } else {
      console.error(`生成失败：${e.message}`);
      if (e.missing) console.error(`缺少图源：${e.missing.join('、')}`);
    }
    process.exitCode = 1;
  }
}

main().catch((e) => {
  console.error(`未处理错误：${e && e.stack ? e.stack : e}`);
  process.exitCode = 1;
});
