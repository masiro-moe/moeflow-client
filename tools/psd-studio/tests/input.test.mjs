import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import AdmZip from 'adm-zip';
import { loadInput, loadSource, generatePages, generate, generateToDir, InputError, readPsd } from '../lib/index.mjs';
import { computeImageAssignments, normalizeImageSuffix, listImagesInDirectory } from '../lib/image-match.mjs';
import { buildLabelPlus, makePng, drawRects, tmpDir, writeTree, zipDir, readBack, flattenLayers, textLayers } from './helpers.mjs';

const SPEC = {
  files: [
    {
      name: '0001.png',
      labels: [
        { x: 0.3, y: 0.2, g: 1, content: '你好' },
        { x: 0.5, y: 0.5, g: 1, content: '第二框' },
        { x: 0.1, y: 0.8, g: 2, content: '' },
        { x: 0.7, y: 0.9, g: 2, content: '框外' },
      ],
    },
    { name: '0002.png', labels: [{ x: 0.4, y: 0.4, g: 1, content: '第二页' }] },
  ],
};
const ZH_FONTS = {
  meta: { lang: 'zh-CN' },
  files: {
    '0001.png': [
      { i: 1, of: '黑体', ow: 'H', rf: '微软雅黑', rw: 'B' },
      { i: 2, of: '宋体', ow: 'R' },
      { i: 3, of: '宋体', ow: 'R' },
      { i: 4, of: '宋体', ow: 'R' },
    ],
    '0002.png': [{ i: 1, of: '楷体', ow: 'R' }],
  },
};

function makePkg(t, { images, withEn = true, project = true, wrapper = '' } = {}) {
  const root = tmpDir(t);
  const dir = path.join(root, 'pkg');
  const png = images || makePng(200, 300);
  const zh = buildLabelPlus(SPEC, { fonts: ZH_FONTS });
  const en = buildLabelPlus(SPEC, { withFonts: false });
  const tree = {
    'images/0001.png': png,
    'images/0002.png': png,
    'translations/zh-CN.txt': zh.standard,
    'translations/zh-CN.fonts.txt': zh.fonts,
    'errors.txt': 'ok',
  };
  if (withEn) tree['translations/en-US.txt'] = en.standard;
  if (project) {
    tree['project.json'] = JSON.stringify({
      name: '测试项目',
      source_language: 'ja',
      output_language: null,
      output_languages: [
        { id: 't1', code: 'zh-CN', name: '简体中文' },
        { id: 't2', code: 'en-US', name: 'English' },
      ],
    });
  }
  writeTree(dir, tree);
  const zip = zipDir(dir, path.join(root, 'pkg.zip'), { wrapper });
  return { root, dir, zip, png, zh, en };
}

// ---------------------------------------------------------------------------
// 单文件 txt / .fonts.txt
// ---------------------------------------------------------------------------
test('单个 .fonts.txt：自动并上同名标准 txt 内容；字体按 i 关联；外置 images/ 自动匹配', async (t) => {
  const root = tmpDir(t);
  const png = makePng(200, 300);
  writeTree(root, {
    'images/0001.png': png,
    'images/0002.png': png,
    'zh-CN.txt': buildLabelPlus(SPEC).standard,
    'zh-CN.fonts.txt': buildLabelPlus(SPEC, { fonts: ZH_FONTS }).fonts,
  });
  const s = await loadInput(path.join(root, 'zh-CN.fonts.txt'));
  assert.equal(s.kind, 'fonts');
  assert.equal(s.activeLanguage, 'zh-CN');
  assert.equal(s.fileCount, 2);
  assert.equal(s.labelCount, 5);
  assert.equal(s.imageCount, 2);
  assert.equal(s.matchedImages, 2);
  assert.deepEqual(s.missingImages, []);
  assert.equal(s.languages.length, 1);
  assert.equal(s.languages[0].hasFonts, true);
  assert.equal(s.languages[0].fontsPath, path.join(root, 'zh-CN.fonts.txt'));
  assert.equal(s.languages[0].textPath, path.join(root, 'zh-CN.txt'));
  assert.equal(s.files[0].hasFonts, true);
  assert.equal(s.files[0].fontsCount, 4);
  assert.equal(s.files[1].fontsCount, 1);
  assert.deepEqual(s.files[0].groups, ['框内', '框外']);
  assert.equal(s.files[0].image.matchedFile, '0001.png');
  assert.equal(s.files[0].image.source, 'external');
  assert.equal(s.files[0].image.path, path.join(root, 'images', '0001.png'));
  assert.deepEqual(s.groups, [
    { name: '框内', index: 1, labelCount: 3 },
    { name: '框外', index: 2, labelCount: 2 },
  ]);
  assert.equal(s.imagesDir, path.join(root, 'images'));
  assert.deepEqual(s.images, ['0001.png', '0002.png']);
  // 可 JSON 序列化（UI 摘要）
  assert.equal(JSON.parse(JSON.stringify(s)).fileCount, 2);

  // 选标准 txt 也会自动并同目录 .fonts.txt
  const s2 = await loadInput(path.join(root, 'zh-CN.txt'));
  assert.equal(s2.languages[0].hasFonts, true);
  assert.equal(s2.files[0].hasFonts, true);

  // 只有标准 txt（删掉 .fonts.txt）→ 无字体
  fs.rmSync(path.join(root, 'zh-CN.fonts.txt'));
  const s3 = await loadInput(path.join(root, 'zh-CN.txt'));
  assert.equal(s3.languages[0].hasFonts, false);
  assert.equal(s3.files[0].fontsCount, 0);
});

test('单个 .txt：无图源 → warnings + missingImages；imagesDir 显式指定；textOnly 生成空白画布', async (t) => {
  const root = tmpDir(t);
  const { standard } = buildLabelPlus(SPEC);
  writeTree(root, { 'zh-CN.txt': standard });
  const s = await loadInput(path.join(root, 'zh-CN.txt'));
  assert.equal(s.imageCount, 0);
  assert.equal(s.matchedImages, 0);
  assert.deepEqual(s.missingImages, ['0001.png', '0002.png']);
  assert.ok(s.warnings.some((w) => w.includes('未找到图源')));
  assert.equal(s.files[0].image, null);
  assert.equal(s.files[0].missingImage, true);

  // 默认缺图 → 跳过，outputs 空，ok:false
  const out1 = path.join(root, 'out1');
  const r1 = await generatePages(s, {}, out1);
  assert.equal(r1.ok, false);
  assert.equal(r1.outputs.length, 0);
  assert.equal(r1.stats.missingImages, 2);
  assert.equal(r1.skipped.length, 2);
  assert.ok(r1.skipped.every((x) => x.reason === 'missing-image'));
  assert.equal(fs.existsSync(out1) ? fs.readdirSync(out1).length : 0, 0);

  // textOnly：默认 1000×1500 空白画布
  const out2 = path.join(root, 'out2');
  const r2 = await generatePages(s, { textOnly: true }, out2);
  assert.equal(r2.ok, true);
  assert.equal(r2.outputs.length, 2);
  assert.equal(r2.outputs[0].width, 1000);
  assert.equal(r2.outputs[0].height, 1500);
  assert.equal(r2.outputs[0].missingImage, true);
  assert.equal(r2.stats.textOnlyPages, 2);
  assert.equal(r2.outputs[0].textLayers, 3); // 框内2 + 框外1；空内容跳过

  // textOnly + 自定义尺寸
  const r3 = await generatePages(s, { textOnly: true, width: 640, height: 480 });
  assert.equal(r3.outputs[0].width, 640);
  assert.equal(r3.outputs[0].height, 480);
  assert.ok(r3.outputs[0].buffer && Buffer.isBuffer(r3.outputs[0].buffer));
  assert.equal('buffer' in r3.outputs[0], true);
  // buffer 是非枚举属性 → JSON.stringify 不炸
  assert.ok(JSON.stringify(r3.outputs[0]).length < 1000);

  // strictMissingImages → 抛错（带 missing 列表）
  await assert.rejects(
    () => generatePages(s, { strictMissingImages: true }),
    (e) => e.code === 'MISSING_IMAGE' && e.missing.length === 2 && /缺少图源/.test(e.message)
  );

  // 显式 imagesDir
  const imagesDir = path.join(root, 'my-images');
  fs.mkdirSync(imagesDir);
  fs.writeFileSync(path.join(imagesDir, '0001.png'), makePng(120, 180));
  fs.writeFileSync(path.join(imagesDir, '0002.png'), makePng(120, 180));
  const s2 = await loadInput(path.join(root, 'zh-CN.txt'), { imagesDir });
  assert.equal(s2.matchedImages, 2);
  assert.equal(s2.imagesDir, imagesDir);
});

test('目录输入：translations/ + images/ + project.json；默认语言/选语言', async (t) => {
  const { dir } = makePkg(t);
  const s = await loadInput(dir);
  assert.equal(s.kind, 'directory');
  assert.equal(s.title, '测试项目');
  assert.equal(s.activeLanguage, 'zh-CN');
  assert.deepEqual(s.languages.map((l) => l.code), ['zh-CN', 'en-US']);
  assert.equal(s.languages[0].label, '简体中文');
  assert.equal(s.languages[0].default, true);
  assert.equal(s.languages[0].hasFonts, true);
  assert.equal(s.languages[1].hasFonts, false);
  assert.equal(s.matchedImages, 2);
  assert.equal(s.files[0].hasFonts, true);
  assert.ok(s.files[0].txtFile.endsWith('zh-CN.txt'));

  const en = await loadInput(dir, { lang: 'en-US' });
  assert.equal(en.activeLanguage, 'en-US');
  assert.equal(en.files[0].hasFonts, false);
  assert.equal(en.languages.find((l) => l.default).code, 'en-US');

  const viaSelected = await loadInput(dir, { selectedLanguages: ['en-US'] });
  assert.equal(viaSelected.activeLanguage, 'en-US');

  await assert.rejects(() => loadInput(dir, { lang: 'xx-XX' }), (e) => e.code === 'LANG_NOT_FOUND' && /可用语言/.test(e.message));

  // 直接选 translations/zh-CN.txt 也能在外置图源里找 images（父目录探测）
  const sTxt = await loadInput(path.join(dir, 'translations', 'zh-CN.txt'));
  assert.equal(sTxt.matchedImages, 2);
  assert.equal(sTxt.activeLanguage, 'zh-CN');
  assert.ok(sTxt.files[0].hasFonts);
});

test('zip 输入：多语言候选、默认 zh-CN（带字体）、图源匹配、过滤', async (t) => {
  const { zip } = makePkg(t);
  const s = await loadInput(zip);
  assert.equal(s.kind, 'zip');
  assert.equal(s.title, '测试项目');
  assert.equal(s.activeLanguage, 'zh-CN');
  assert.deepEqual(s.languages.map((l) => l.code), ['zh-CN', 'en-US']);
  assert.equal(s.languages[0].textPath, 'translations/zh-CN.txt');
  assert.equal(s.languages[0].fontsPath, 'translations/zh-CN.fonts.txt');
  assert.equal(s.languages[0].hasFonts, true);
  assert.equal(s.languages[1].fontsPath, null);
  assert.equal(s.languages[1].hasFonts, false);
  assert.equal(s.matchedImages, 2);
  assert.equal(s.files[0].image.entry, 'images/0001.png');
  assert.equal(s.files[0].image.source, 'zip');
  assert.deepEqual(s.images, ['0001.png', '0002.png']);
  assert.deepEqual(s.warnings, []);

  // 生成（默认 options）：2 页
  const out = path.join(path.dirname(zip), 'out');
  const r = await generatePages(s, {}, out);
  assert.equal(r.ok, true);
  assert.equal(r.outputs.length, 2);
  assert.deepEqual(r.outputs.map((o) => o.file), ['0001.psd', '0002.psd']);
  assert.deepEqual(r.outputs.map((o) => o.textLayers), [3, 1]); // 0001: 你好/第二框/框外 (空内容跳过)
  assert.equal(r.stats.skippedLabels, 1);
  assert.equal(r.stats.textLayers, 4);
  assert.equal(r.stats.pages, 2);
  assert.equal(r.language, 'zh-CN');
  for (let oi = 0; oi < r.outputs.length; oi++) {
    const o = r.outputs[oi];
    assert.ok(fs.existsSync(o.psdPath));
    assert.equal(o.psdPath, path.join(out, o.file));
    const psd = readBack(fs.readFileSync(o.psdPath));
    assert.equal(psd.width, 200);
    assert.equal(psd.height, 300);
    const tl = textLayers(psd);
    assert.equal(tl.length, oi === 0 ? 3 : 1);
  }
  // 第一页的组 & 字体
  const p1 = readBack(fs.readFileSync(r.outputs[0].psdPath));
  assert.deepEqual(p1.children.map((c) => c.name), ['bg', '框内', '框外']);
  const t1 = flattenLayers(p1).filter((x) => x.layer.text).map((x) => x.layer);
  assert.deepEqual(t1.map((l) => l.text.text), ['你好', '第二框', '框外']);
  // 1st: rf=微软雅黑 → MicrosoftYaHei, rw=B → fauxBold; 2nd: no font record → default SimSun; 3rd 框外 空内容跳过
  assert.equal(t1[0].text.style.font.name, 'MicrosoftYaHei');
  assert.equal(t1[0].text.style.fauxBold, true);
  assert.equal(t1[1].text.style.font.name, 'SimSun');

  // lang=en-US → 字体默认 SimSun（无字体块），内容相同
  const outEn = path.join(path.dirname(zip), 'out-en');
  const rEn = await generatePages(s, { lang: 'en-US' }, outEn);
  assert.equal(rEn.language, 'en-US');
  assert.equal(rEn.stats.pages, 2);
  const pEn = readBack(fs.readFileSync(rEn.outputs[0].psdPath));
  const tEn = flattenLayers(pEn).filter((x) => x.layer.text).map((x) => x.layer);
  assert.equal(tEn[0].text.style.font.name, 'SimSun');
  assert.equal(tEn[0].text.style.fauxBold, undefined);

  // selectedFiles 过滤
  const rFiles = await generatePages(s, { selectedFiles: ['0002.png'] });
  assert.equal(rFiles.outputs.length, 1);
  assert.equal(rFiles.outputs[0].name, '0002.png');
  assert.equal(rFiles.stats.selectedFiles, 1);

  // selectedGroups 过滤：只 框内（0001:2, 0002:1）
  const rGroups = await generatePages(s, { selectedGroups: ['框内'] });
  assert.equal(rGroups.stats.textLayers, 3);
  assert.equal(rGroups.stats.skippedLabels, 0);
  const pg = readBack(rGroups.outputs[0].buffer);
  assert.deepEqual(pg.children.map((c) => c.name), ['bg', '框内']);
  const tg = flattenLayers(pg).filter((x) => x.layer.text).map((x) => x.layer.text.text);
  assert.deepEqual(tg, ['你好', '第二框']);

  // 所选分组在文件里没有 label：仍出背景页
  const rBg = await generatePages(s, { selectedGroups: ['框外'], selectedFiles: ['0002.png'] });
  assert.equal(rBg.stats.textLayers, 0);
  assert.equal(rBg.outputs.length, 1);
  const pBg = readBack(rBg.outputs[0].buffer);
  assert.deepEqual(pBg.children.map((c) => c.name), ['bg']);

  // selectedFiles 不存在 → warning，不生成
  const rNone = await generatePages(s, { selectedFiles: ['不存在.png'] });
  assert.equal(rNone.outputs.length, 0);
  assert.ok(rNone.warnings.some((w) => w.includes('不存在.png')));

  // 不存在的语言
  await assert.rejects(() => generatePages(s, { lang: 'xx' }), (e) => e.code === 'LANG_NOT_FOUND');

  // ignoreNoLabelImg：0001 全空内容/过滤后无 label → 跳过（此时无 label 的页）
  // 用 selectedGroups 让 0001 无匹配 label；ignoreNoLabelImg 是按全量 label 数（4）判断，不会跳过 → 仍出背景页
  const rIgn = await generatePages(s, { selectedGroups: ['框内'], ignoreNoLabelImg: true });
  assert.equal(rIgn.outputs.length, 2);
});

test('zip：老版本 translations.txt / translations.fonts.txt；wrapper 目录；未匹配图源', async (t) => {
  const root = tmpDir(t);
  const dir = path.join(root, 'pkg');
  const { standard, fonts } = buildLabelPlus(
    { files: [{ name: 'a.png', labels: [{ x: 0.2, y: 0.2, g: 1, content: 'A' }] }, { name: 'b.jpg', labels: [{ x: 0.4, y: 0.4, g: 1, content: 'B' }] }] },
    { fonts: { files: { 'a.png': [{ i: 1, of: '黑体', rf: '宋体' }] } } }
  );
  writeTree(dir, {
    'images/a.png': makePng(100, 120),
    'images/b.jpg': makePng(100, 120), // 内容其实是 png（按魔数解码），b.jpg 名字扩展名用于匹配测试
    'translations.txt': standard,
    'translations.fonts.txt': fonts,
    'project.json': JSON.stringify({ output_language: 'ja', output_languages: [{ code: 'ja', name: '日本語' }] }),
  });
  const zip = zipDir(dir, path.join(root, 'legacy.zip'), { wrapper: 'pkg/' });
  const s = await loadInput(zip);
  assert.equal(s.kind, 'zip');
  assert.equal(s.activeLanguage, 'ja');
  assert.equal(s.languages[0].hasFonts, true);
  assert.equal(s.languages[0].textPath, 'pkg/translations.txt');
  assert.equal(s.languages[0].fontsPath, 'pkg/translations.fonts.txt');
  // 图源在 pkg/images/ → rel 相对 images/
  assert.equal(s.matchedImages, 2);
  assert.deepEqual(s.files.map((f) => f.image?.matchedFile), ['a.png', 'b.jpg']);

  // b.jpg 的图片内容其实是 PNG（魔数优先），能解码
  const r = await generatePages(s);
  assert.equal(r.outputs.length, 2);
  assert.equal(r.outputs[1].width, 100);

  // zip 里只有部分图源 → 0002 缺图警告
  const zip2dir = path.join(root, 'partial');
  const dir2 = path.join(root, 'pkg2');
  writeTree(dir2, {
    'images/a.png': makePng(100, 120),
    'translations.txt': standard,
    'project.json': JSON.stringify({ output_language: 'ja' }),
  });
  fs.mkdirSync(zip2dir, { recursive: true });
  const zip2 = zipDir(dir2, path.join(zip2dir, 'partial.zip'));
  const s2 = await loadInput(zip2);
  assert.deepEqual(s2.missingImages, ['b.jpg']);
  assert.equal(s2.matchedImages, 1);
  const r2 = await generatePages(s2, {});
  assert.equal(r2.outputs.length, 1);
  assert.ok(r2.warnings.some((w) => w.includes('缺少图源') && w.includes('b.jpg')));
});

test('自动按顺序回退（autoOrdered）：文件名全对不上时 auto 按序匹配 + 警告；name 模式不匹配；order 显式', async (t) => {
  const root = tmpDir(t);
  writeTree(root, {
    'images/page_01.png': makePng(100, 120),
    'images/page_02.png': makePng(100, 120),
    'zh-CN.txt': buildLabelPlus(SPEC, { withFonts: false }).standard,
  });
  const txt = path.join(root, 'zh-CN.txt');

  // auto：一条文件名都对不上 → 自动按序 + autoOrdered + warning
  const sAuto = await loadInput(txt);
  assert.equal(sAuto.matchedImages, 2);
  assert.equal(sAuto.autoOrdered, true);
  assert.ok(sAuto.warnings.some((w) => w.includes('自动按顺序匹配')));
  assert.deepEqual(sAuto.files.map((f) => f.image.matchedFile), ['page_01.png', 'page_02.png']);

  // name：不匹配
  const sName = await loadInput(txt, { match: 'name' });
  assert.equal(sName.matchedImages, 0);
  assert.deepEqual(sName.missingImages, ['0001.png', '0002.png']);

  // order：显式按顺序
  const sOrder = await loadInput(txt, { match: 'order' });
  assert.equal(sOrder.matchedImages, 2);
  assert.equal(sOrder.autoOrdered, false);
  assert.deepEqual(sOrder.files.map((f) => f.image.matchedFile), ['page_01.png', 'page_02.png']);

  // 部分文件名能匹配时，auto 不按序回退剩下那些
  fs.copyFileSync(path.join(root, 'images', 'page_01.png'), path.join(root, 'images', '0001.png'));
  const sPartial = await loadInput(txt, { match: 'auto' });
  assert.equal(sPartial.matchedImages, 1);
  assert.equal(sPartial.autoOrdered, false);
  assert.deepEqual(sPartial.missingImages, ['0002.png']);
});

test('computeImageAssignments：同名歧义 / 后缀 / 顺序 / 大小写 / imageSuffix', () => {
  const names = (...n) => n.map((x) => ({ name: x }));
  // 后缀：label 0001.jpg，图源 0001.png → PS resolveImageFileName 的「试其它后缀」
  let a = computeImageAssignments(names('0001.jpg'), [{ rel: '0001.png' }], {});
  assert.equal(a.assignments[0].item.rel, '0001.png');
  assert.equal(a.assignments[0].how, 'name');
  // 替换后缀
  a = computeImageAssignments(names('0001.jpg'), [{ rel: '0001.webp' }], { imageSuffix: 'webp' });
  assert.equal(a.assignments[0].item.rel, '0001.webp');
  // imageSuffix 规范：不带点也能用
  assert.equal(normalizeImageSuffix('png'), '.png');
  assert.equal(normalizeImageSuffix('.jpg'), '.jpg');
  assert.equal(normalizeImageSuffix(''), '');
  // 子目录同名：label 只写 basename → 唯一则取；多个 → 警告 + 取第一个
  a = computeImageAssignments(names('0001.png'), [{ rel: 'ch1/0001.png' }, { rel: 'ch2/0001.png' }], {});
  assert.equal(a.assignments[0].item.rel, 'ch1/0001.png');
  assert.ok(a.warnings.some((w) => w.includes('歧义')));
  // label 带路径 → 精确 rel
  a = computeImageAssignments(names('ch2/0001.png'), [{ rel: 'ch1/0001.png' }, { rel: 'ch2/0001.png' }], {});
  assert.equal(a.assignments[0].item.rel, 'ch2/0001.png');
  assert.equal(a.warnings.length, 0);
  // 顺序：第 k 个 label 文件 ↔ 排序后第 k 张图
  a = computeImageAssignments(names('x.jpg', 'y.jpg'), [{ rel: 'b.png' }, { rel: 'a.png' }], { match: 'order' });
  assert.equal(a.assignments[0].item.rel, 'b.png'); // 用传入 pool 的顺序（调用方排序）
  assert.equal(a.assignments[1].item.rel, 'a.png');
  // 图源不足 → 缺 + warning
  a = computeImageAssignments(names('x.jpg', 'y.jpg'), [{ rel: 'a.png' }], { match: 'order' });
  assert.equal(a.assignments[1].item, null);
  assert.ok(a.warnings.some((w) => w.includes('按顺序')));
  // 大小写不敏感
  a = computeImageAssignments(names('A.PNG'), [{ rel: 'a.png' }], {});
  assert.equal(a.assignments[0].item.rel, 'a.png');
  // 未知 match → warning + auto
  a = computeImageAssignments(names('a.png'), [{ rel: 'a.png' }], { match: 'zzz' });
  assert.equal(a.assignments[0].item.rel, 'a.png');
  assert.ok(a.warnings.some((w) => w.includes('未知的图片匹配模式')));
});

test('ignoreNoLabelImg：无 label 的图默认出背景页；开启后跳过', async (t) => {
  const root = tmpDir(t);
  writeTree(root, {
    'images/empty.png': makePng(120, 160),
    'images/full.png': makePng(120, 160),
    'zh-CN.txt': [
      '1,0', '-', '框内', '框外', '-', 'c',
      '>>>>>>>>[empty.png]<<<<<<<<',
      '>>>>>>>>[full.png]<<<<<<<<',
      '----------------[1]----------------[0.2,0.2,1]',
      '有文字',
      '',
    ].join('\r\n'),
  });
  const s = await loadInput(path.join(root, 'zh-CN.txt'));
  assert.equal(s.fileCount, 2);
  assert.equal(s.files[0].labelCount, 0);
  const r = await generatePages(s, {});
  assert.equal(r.outputs.length, 2);
  assert.equal(r.outputs[0].textLayers, 0);
  assert.equal(r.outputs[1].textLayers, 1);
  const r2 = await generatePages(s, { ignoreNoLabelImg: true });
  assert.equal(r2.outputs.length, 1);
  assert.equal(r2.outputs[0].name, 'full.png');
  assert.deepEqual(r2.skipped, [{ name: 'empty.png', reason: 'no-label' }]);
  assert.equal(r2.stats.skippedFiles, 1);
  // 忽略无 label 图时，缺图的无 label 图也不报缺图（PS 顺序：先 ignore 再 resolve）
  fs.rmSync(path.join(root, 'images', 'empty.png'));
  fs.rmSync(path.join(root, 'images', 'full.png'));
  const s2 = await loadInput(path.join(root, 'zh-CN.txt'));
  const r3 = await generatePages(s2, { ignoreNoLabelImg: true });
  assert.equal(r3.outputs.length, 0);
  assert.equal(r3.stats.missingImages, 1);
  assert.deepEqual(r3.missingImages, ['full.png']); // 无 label 的 empty.png 不报缺图
  assert.deepEqual(r3.skipped, [
    { name: 'empty.png', reason: 'no-label' },
    { name: 'full.png', reason: 'missing-image' },
  ]);
  await assert.rejects(
    () => generatePages(s2, { ignoreNoLabelImg: true, strictMissingImages: true }),
    (e) => e.code === 'MISSING_IMAGE' && e.missing.length === 1 && e.missing[0] === 'full.png'
  );
});

test('坏图片 / 坏 zip / 无文本 zip / 输入不存在 → 明确错误', async (t) => {
  const root = tmpDir(t);
  // 坏图片 → 跳过该页 + warning
  writeTree(root, {
    'images/0001.png': Buffer.from('this is not a png'),
    'images/0002.png': makePng(90, 90),
    'zh-CN.txt': buildLabelPlus(SPEC, { withFonts: false }).standard,
  });
  const s = await loadInput(path.join(root, 'zh-CN.txt'));
  assert.equal(s.matchedImages, 2);
  const r = await generatePages(s, {});
  assert.equal(r.outputs.length, 1);
  assert.equal(r.outputs[0].name, '0002.png');
  assert.ok(r.warnings.some((w) => w.includes('解码失败')));
  assert.equal(r.skipped[0].reason, 'image-decode');

  // 无文本 zip
  const zip = new AdmZip();
  zip.addFile('images/a.png', makePng(10, 10));
  zip.writeZip(path.join(root, 'notext.zip'));
  await assert.rejects(() => loadInput(path.join(root, 'notext.zip')), (e) => e.code === 'NO_TEXT');

  // 输入不存在
  await assert.rejects(() => loadInput(path.join(root, 'nope.zip')), InputError);
  await assert.rejects(() => generatePages(path.join(root, 'nope.txt')), InputError);

  // 空目录
  const empty = path.join(root, 'empty');
  fs.mkdirSync(empty);
  await assert.rejects(() => loadInput(empty), (e) => e.code === 'NO_TEXT');

  // 坏文本（无起始块）
  const bad = path.join(root, 'bad.txt');
  fs.writeFileSync(bad, '>>>>>>>>[a.png]<<<<<<<<\r\n----------------[1]----------------[0.1,0.2,1]\r\nhi\r\n');
  await assert.rejects(() => loadInput(bad), /起始块|格式错误/);
  await assert.rejects(() => generatePages(bad), /起始块|格式错误/);
});

test('generate 别名 / generateToDir / 摘要结果 / 输出文件名冲突处理', async (t) => {
  const { zip } = makePkg(t);
  const out = path.join(path.dirname(zip), 'g');
  const r = await generate({ input: zip, options: {}, outDir: out });
  assert.equal(r.outputs.length, 2);
  const r2 = await generateToDir(zip, {}, path.join(path.dirname(zip), 'g2'));
  assert.equal(r2.outputs.length, 2);
  await assert.rejects(() => generateToDir(zip, {}, null || ''), /outDir/);

  // 两个 label 文件 basename 相同（不同目录）→ 输出名去重
  const root = tmpDir(t);
  writeTree(root, {
    'images/a/0001.png': makePng(60, 80),
    'images/b/0001.png': makePng(60, 80),
    'zh-CN.txt': buildLabelPlus({
      files: [
        { name: 'a/0001.png', labels: [{ x: 0.2, y: 0.2, g: 1, content: 'A' }] },
        { name: 'b/0001.png', labels: [{ x: 0.3, y: 0.3, g: 1, content: 'B' }] },
      ],
    }, { withFonts: false }).standard,
  });
  const s = await loadInput(path.join(root, 'zh-CN.txt'));
  assert.equal(s.matchedImages, 2);
  const out3 = path.join(root, 'out');
  const r3 = await generatePages(s, {}, out3);
  assert.equal(r3.outputs.length, 2);
  assert.deepEqual(r3.outputs.map((o) => o.file), ['0001.psd', '0001-2.psd']);
  assert.ok(fs.existsSync(path.join(out3, '0001.psd')));
  assert.ok(fs.existsSync(path.join(out3, '0001-2.psd')));

  // 结果里 buffer 不是可枚举字段（UI 可直接 JSON）
  assert.equal(Object.keys(r3.outputs[0]).includes('buffer'), false);
  assert.ok(JSON.stringify(r3).length < 20000);
});

test('listImagesInDirectory：递归 + 排序 + 只列 png/jpg/jpeg', (t) => {
  const root = tmpDir(t);
  writeTree(root, {
    'b.png': makePng(10, 10),
    'a.jpg': makePng(10, 10),
    'sub/c.jpeg': makePng(10, 10),
    'd.webp': Buffer.from('RIFFxxxxWEBP'),
    'note.txt': 'x',
  });
  const list = listImagesInDirectory(root);
  assert.deepEqual(list.map((x) => x.rel), ['a.jpg', 'b.png', 'sub/c.jpeg']);
  assert.ok(list.every((x) => path.isAbsolute(x.abs)));
});

// ---------------------------------------------------------------------------
// task-287：多语言（一份 PSD：每语言一个顶层大组）
// ---------------------------------------------------------------------------
test('task-287：selectedLanguages ≥2 → 一份 PSD 多语言顶层组（zh-CN / en-US 各一个大组，组内仍 框内/框外）', async (t) => {
  const { zip } = makePkg(t);
  const out = tmpDir(t, 'psd-multi-');
  const r = await generatePages(zip, { selectedLanguages: ['zh-CN', 'en-US'], fontSize: 14 }, out);
  assert.equal(r.ok, true);
  assert.equal(r.outputs.length, 2); // 每页 1 个 PSD（不是每语言一份）
  assert.deepEqual(r.languages, ['zh-CN', 'en-US']);
  // 落盘模式（outDir）下 outputs 不带 buffer → 从磁盘读回（真实产物）
  const fsBuf = fs.readFileSync(path.join(out, '0001.psd'));
  const psd = readBack(fsBuf);
  assert.equal(psd.children[0].name, 'bg');
  const topGroups = psd.children.filter((c) => c.children && c.name !== 'Label').map((c) => c.name);
  assert.deepEqual(topGroups, ['zh-CN', 'en-US']);
  const zhGroup = psd.children.find((c) => c.name === 'zh-CN');
  const enGroup = psd.children.find((c) => c.name === 'en-US');
  // 语言组内部仍是 框内 / 框外 两层
  assert.deepEqual(zhGroup.children.map((c) => c.name), ['框内', '框外']);
  assert.deepEqual(enGroup.children.map((c) => c.name), ['框内', '框外']);
  // 两个语言的文字层都在同一 PSD 里，文字内容相同（fixture 的 en 与 zh 内容相同）
  const zhTexts = zhGroup.children.flatMap((g) => g.children.map((l) => l.text.text));
  const enTexts = enGroup.children.flatMap((g) => g.children.map((l) => l.text.text));
  assert.ok(zhTexts.length > 0);
  assert.deepEqual(zhTexts, enTexts);
  // 文字层仍是可编辑 TEXT 层（含 style）
  assert.equal(zhGroup.children[0].children[0].text.style.font.name, 'MicrosoftYaHei');
  // 顶层大组里的所有文字层不混到另一个语言组
  assert.ok(zhGroup.children.every((g) => Array.isArray(g.children)));
  // 磁盘上每页一个 .psd
  assert.ok(fs.existsSync(path.join(out, '0001.psd')));
  assert.ok(fs.existsSync(path.join(out, '0002.psd')));
  // 单语言（--lang 语义）仍是旧结构（bg → 框内 → 框外）
  const single = await generatePages(zip, { lang: 'zh-CN' }, null);
  const singlePsd = readBack(single.outputs[0].buffer);
  assert.deepEqual(singlePsd.children.map((c) => c.name), ['bg', '框内', '框外']);
  assert.deepEqual(single.languages, []);
});

test('task-287：多语言 + 字距/方向跟随项目/noLayerGroup 等选项一起生效', async (t) => {
  const { zip } = makePkg(t);
  const r = await generatePages(zip, { selectedLanguages: ['zh-CN', 'en-US'], letterSpacing: 25, textDirection: 'horizontal' }, null);
  const psd = readBack(r.outputs[0].buffer);
  for (const lang of ['zh-CN', 'en-US']) {
    const grp = psd.children.find((c) => c.name === lang);
    assert.ok(grp, lang);
    for (const inner of grp.children) {
      for (const layer of inner.children) {
        assert.equal(layer.text.style.tracking, 25);
        assert.equal(layer.text.orientation, 'horizontal');
      }
    }
  }
});