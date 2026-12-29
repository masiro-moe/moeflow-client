import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildPagePsd,
  normalizeOptions,
  OptionError,
  pickLabelFont,
  resolveFontName,
  DEFAULT_OPTIONS,
  rasterAvailable,
} from '../lib/psd-builder.mjs';
import { parseLabelText } from '../lib/labelplus.mjs';
import { decodeImageBuffer } from '../lib/image.mjs';
import { buildLabelPlus, makePng, readBack, readPsdRaw, flattenLayers, textLayers } from './helpers.mjs';

const W = 900;
const H = 1200;

const LABELS = [
  { x: 0.1, y: 0.1, g: 1, content: 'ABC 你好！' },
  { x: 0.1, y: 0.2, g: 1, content: '第二框' },
  { x: 0.1, y: 0.3, g: 2, content: '框外 文字' },
  { x: 0.1, y: 0.4, g: 2, content: '' },
];
const FONTS = {
  files: {
    'a.png': [
      { i: 1, of: '黑体', ow: 'H', rf: '微软雅黑', rw: 'B' },
      { i: 2, of: '宋体', ow: 'R' },
      { i: 3, of: '黑体', ow: 'R' },
      { i: 4, of: '宋体', ow: 'R' },
    ],
  },
};

function fixture(t, { fonts = FONTS, labels = LABELS, spec } = {}) {
  const text = buildLabelPlus(spec || { files: [{ name: 'a.png', labels }] }, { fonts });
  return parseLabelText(text.fonts);
}

function img(w = W, h = H, rgba = [240, 240, 240, 255]) {
  return decodeImageBuffer(makePng(w, h, rgba));
}

function build(parsed, options, image = img()) {
  const labels = parsed.files[0].labels;
  return buildPagePsd({ image, labels, allLabels: labels, groupOrder: parsed.groups, options });
}

function reText(layer) {
  return layer.text?.text;
}

test('默认：分组/图层顺序/坐标/字号/颜色/antiAlias/行距/按框字体/光栅 bitmap/合成图', () => {
  const parsed = fixture();
  const built = build(parsed, {});
  assert.equal(built.width, W);
  assert.equal(built.height, H);
  assert.equal(built.textLayers, 3); // 空内容跳过
  assert.equal(built.skippedLabels, 1);
  assert.equal(built.rasterizedLayers, 3);
  assert.equal(built.layerCount, 4); // bg + 3 text
  assert.deepEqual(built.groups, ['框内', '框外']);
  assert.equal(built.effectivePpi, 72);
  assert.equal(built.autoFontSize, 10); // 900/90
  assert.deepEqual(built.fontsUsed, { MicrosoftYaHei: 1, SimSun: 1, SimHei: 1 });
  assert.equal(built.warnings.length, 0);

  const psd = readBack(built.buffer);
  assert.equal(psd.width, W);
  assert.equal(psd.height, H);
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '框内', '框外']);
  assert.equal(psd.children[0].text, undefined);
  assert.ok(psd.children[0].imageData === undefined || psd.children[0].imageData.width === W); // skipLayerImageData → undefined
  const inner = flattenLayers(psd).filter((x) => x.layer.text).map((x) => x.layer);
  assert.deepEqual(inner.map(reText), ['ABC 你好！', '第二框', '框外 文字']);

  const l1 = inner[0];
  assert.deepEqual(l1.text.transform, [1, 0, 0, 1, 90, 120]); // w*0.1, h*0.1
  assert.equal(l1.text.style.font.name, 'MicrosoftYaHei'); // rf → 别名
  assert.equal(l1.text.style.fontSize, 10);
  assert.equal(l1.text.style.fauxBold, true); // rw=B
  assert.deepEqual(l1.text.style.fillColor, { r: 0, g: 0, b: 0 });
  assert.equal(l1.text.antiAlias, 'smooth');
  assert.equal(l1.text.orientation, 'horizontal');
  assert.equal(l1.text.style.autoLeading, true);
  assert.equal(l1.text.style.leading, 0);
  assert.equal(l1.text.paragraphStyle.autoLeading, 1.2);
  assert.equal(l1.text.paragraphStyle.justification, 'left');
  assert.equal(l1.name, 'ABC 你好！');
  assert.equal(l1.text.text, 'ABC 你好！');

  assert.equal(inner[1].text.style.font.name, 'SimSun'); // of 宋体 → 别名 SimSun
  assert.equal(inner[1].text.style.fauxBold, undefined);
  assert.equal(inner[2].text.style.font.name, 'SimHei');
  assert.equal(inner[2].text.style.fauxBold, undefined);
  assert.deepEqual(inner[2].text.transform, [1, 0, 0, 1, 90, 360]);

  assert.equal(psd.imageResources.resolutionInfo.horizontalResolution, 72);
  assert.equal(psd.imageResources.resolutionInfo.horizontalResolutionUnit, 'PPI');

  // 光栅 bitmap：layer.left/top/right/bottom 非零 + imageData（readPsdRaw）+ composite 有文字像素
  assert.ok(l1.left >= 89 && l1.left <= 92, `left=${l1.left}`);
  assert.ok(l1.top < 120 && l1.bottom >= 118, `top=${l1.top} bottom=${l1.bottom}`);
  const raw = readPsdRaw(built.buffer);
  const rawInner = flattenLayers(raw).filter((x) => x.layer.text).map((x) => x.layer);
  assert.ok(rawInner[0].imageData);
  assert.equal(rawInner[0].imageData.width, rawInner[0].right - rawInner[0].left);
  assert.equal(rawInner[0].text.text, 'ABC 你好！'); // 仍有 text 块 → 可编辑 TEXT 层
  let nonBg = 0;
  const cd = raw.imageData;
  for (let i = 0; i < cd.data.length; i += 4) {
    if (cd.data[i] !== 240 || cd.data[i + 1] !== 240 || cd.data[i + 2] !== 240) nonBg++;
  }
  assert.ok(nonBg > 100, `composite 应包含文字 bitmap 像素，实际 ${nonBg}`);
  assert.deepEqual(built.textDetails[0].raster && { left: built.textDetails[0].raster.left, top: built.textDetails[0].raster.top }, {
    left: l1.left,
    top: l1.top,
  });
  assert.equal(built.textDetails[0].raster.family, 'Microsoft YaHei');
  assert.equal(built.textDetails[0].fontSource, 'replacement');
});

test('显式格式：fontSize / leading 150% / color / antiAlias 2(shharp) / textLeading 0 / 数字字符串归一化', () => {
  const parsed = fixture();
  const built = build(parsed, {
    fontSize: '18',
    textLeading: '150',
    textColor: '#FF0000',
    antiAlias: '2',
    ppi: '300',
  });
  const psd = readBack(built.buffer);
  const layers = textLayers(psd);
  assert.equal(layers.length, 3);
  assert.equal(layers[0].text.style.fontSize, 18); // 显式 pt 不随 ppi 变
  assert.equal(layers[0].text.paragraphStyle.autoLeading, 1.5);
  assert.deepEqual(layers[0].text.style.fillColor, { r: 255, g: 0, b: 0 });
  assert.equal(layers[0].text.antiAlias, 'sharp');
  assert.equal(psd.imageResources.resolutionInfo.horizontalResolution, 300);
  assert.equal(built.effectivePpi, 300);
  assert.equal(built.autoFontSize, null);
  assert.equal(built.textDetails[0].raster.top, layers[0].top);

  // textLeading 0 → 不设置 paragraphStyle.autoLeading（ag-psd 默认 1.2）
  const b0 = build(parsed, { textLeading: 0 });
  assert.equal(textLayers(readBack(b0.buffer))[0].text.paragraphStyle.autoLeading, 1.2);

  // antiAlias 0 = 不显式指定 → ag-psd 默认 'sharp'
  const bAa0 = build(parsed, { antiAlias: 0 });
  assert.equal(textLayers(readBack(bAa0.buffer))[0].text.antiAlias, 'sharp');

  // 颜色默认黑；''/null → 默认黑；3 位 hex
  assert.deepEqual(textLayers(readBack(build(parsed, {}).buffer))[0].text.style.fillColor, { r: 0, g: 0, b: 0 });
  assert.deepEqual(textLayers(readBack(build(parsed, { textColor: '' }).buffer))[0].text.style.fillColor, { r: 0, g: 0, b: 0 });
  assert.deepEqual(textLayers(readBack(build(parsed, { textColor: '#0f0' }).buffer))[0].text.style.fillColor, { r: 0, g: 255, b: 0 });
});

test('字号：自动 = min(w,h)/90 px 等效；ppi 只改分辨率元数据并换算 pt；显式 pt 原样', (t) => {
  const parsed = fixture();
  // 900×1200：min=900 → auto px=10pt@72
  const b72 = build(parsed, {});
  assert.equal(b72.autoFontSize, 10);
  assert.equal(b72.textDetails[0].fontSize, 10);
  // ppi=300：pt = 10*72/300 = 2.4；raster px 仍 = 10
  const b300 = build(parsed, { ppi: 300 });
  assert.equal(b300.autoFontSize, 2.4);
  const psd300 = readBack(b300.buffer);
  assert.equal(textLayers(psd300)[0].text.style.fontSize, 2.4);
  assert.equal(psd300.imageResources.resolutionInfo.horizontalResolution, 300);
  // raster bbox 与 72ppi 时一致（px 字号相同）
  assert.deepEqual(
    { l: b300.textDetails[0].raster.left, t: b300.textDetails[0].raster.top, r: b300.textDetails[0].raster.right, b: b300.textDetails[0].raster.bottom },
    { l: b72.textDetails[0].raster.left, t: b72.textDetails[0].raster.top, r: b72.textDetails[0].raster.right, b: b72.textDetails[0].raster.bottom }
  );

  // 横图 1000×500：min=500 → 5.56pt@72；ppi 96 → 5.56*72/96=4.17
  const p2 = fixture(t, {
    spec: { files: [{ name: 'a.png', labels: [{ x: 0.25, y: 0.4, g: 1, content: '文字' }] }] },
    fonts: { files: {} },
  });
  const landscape = img(1000, 500);
  const bL = build(p2, {}, landscape);
  assert.equal(bL.autoFontSize, 5.56);
  assert.deepEqual(bL.textDetails[0].transform, [1, 0, 0, 1, 250, 200]);
  const bL96 = build(p2, { ppi: 96 }, landscape);
  assert.equal(bL96.autoFontSize, 4.17);
  // 显式 12pt + ppi 96 → 仍 12pt
  assert.equal(build(p2, { ppi: 96, fontSize: 12 }, landscape).autoFontSize, null);
  assert.equal(build(p2, { ppi: 96, fontSize: 12 }, landscape).textDetails[0].fontSize, 12);
});

test('文本替换：ABC->abc|！->!；循环逻辑；不修改原 label；非法表达式抛 OptionError', () => {
  const parsed = fixture();
  const before = parsed.files[0].labels.map((l) => l.contents);
  const built = build(parsed, { textReplace: 'ABC->abc|！->!' });
  assert.deepEqual(built.textDetails.map((d) => d.text), ['abc 你好!', '第二框', '框外 文字']);
  assert.deepEqual(parsed.files[0].labels.map((l) => l.contents), before); // 源数据未被改
  assert.equal(textLayers(readBack(built.buffer))[0].text.text, 'abc 你好!');
  // 替换后变空内容 → 跳过
  const bEmpty = build(parsed, { textReplace: '第二框->' });
  assert.equal(bEmpty.skippedLabels, 2);
  assert.equal(bEmpty.textLayers, 2);
  // 非法表达式
  assert.throws(() => build(parsed, { textReplace: 'ABC' }), OptionError);
  assert.throws(() => build(parsed, { textReplace: '->x' }), OptionError);
  assert.throws(() => build(parsed, { textReplace: 'A->B->C' }), OptionError);
});

test('outputLabelIndex：Label 组 / ArialMT / 序号 = 原始框位 / 字号同正文；组过滤后仍保留原序号', () => {
  const parsed = fixture();
  const built = build(parsed, { outputLabelIndex: true, fontSize: 24 });
  assert.equal(built.indexLayers, 4); // 4 个 label（含空内容）
  assert.equal(built.rasterizedLayers, 3 + 4);
  const psd = readBack(built.buffer);
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '框内', '框外', 'Label']);
  const labelGroup = psd.children[3];
  assert.deepEqual(labelGroup.children.map((c) => c.name), ['1', '2', '3', '4']);
  assert.deepEqual(labelGroup.children.map((c) => c.text.text), ['1', '2', '3', '4']);
  for (const l of labelGroup.children) {
    assert.equal(l.text.style.font.name, 'ArialMT');
    assert.equal(l.text.style.fontSize, 24);
    assert.equal(l.text.orientation, 'horizontal');
    assert.equal(l.text.antiAlias, 'smooth');
  }
  assert.deepEqual(labelGroup.children[2].text.transform, [1, 0, 0, 1, 90, 360]);

  // 只选 框外（label 3、4）→ 序号层仍是 3/4（PS: label_info.index = 全量下标 j+1）
  const outer = parsed.files[0].labels.filter((l) => l.group === '框外');
  const bFiltered = buildPagePsd({
    image: img(),
    labels: outer,
    allLabels: parsed.files[0].labels,
    groupOrder: parsed.groups,
    options: { outputLabelIndex: true, fontSize: 24 },
  });
  assert.equal(bFiltered.textLayers, 1);
  assert.deepEqual(
    textLayers(readBack(bFiltered.buffer)).filter((l) => l.text.style.font.name === 'ArialMT').map((l) => l.text.text),
    ['3', '4']
  );
  assert.deepEqual(bFiltered.groups, ['框外']);

  // noLayerGroup + index：文字层平铺，但 Label 组仍存在（PS-Script 行为）
  const bFlat = build(parsed, { outputLabelIndex: true, noLayerGroup: true });
  const psdFlat = readBack(bFlat.buffer);
  assert.deepEqual(psdFlat.children.map((c) => c.name), ['bg', 'ABC 你好！', '第二框', '框外 文字', 'Label']);
  assert.deepEqual(psdFlat.children[4].children.map((c) => c.text.text), ['1', '2', '3', '4']);
});

test('noLayerGroup：文字层平铺（按文件顺序 bottom→top），不产生分组', () => {
  const parsed = fixture();
  const built = build(parsed, { noLayerGroup: true });
  assert.deepEqual(built.groups, []);
  const psd = readBack(built.buffer);
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', 'ABC 你好！', '第二框', '框外 文字']);
  assert.ok(psd.children.slice(1).every((c) => c.text && !c.children));
  // 顺序 = 导入顺序
  assert.deepEqual(psd.children.slice(1).map((c) => c.text.text), ['ABC 你好！', '第二框', '框外 文字']);
});

test('按框字体：fontMode replace/original/global、useFontInfo:false、默认 SimSun、全局字体别名/自定义 fontMap', () => {
  const parsed = fixture();
  const names = (opts) => build(parsed, { fontSize: 12, ...opts }).textDetails.map((d) => [d.font, d.fontSource, d.fauxBold]);

  assert.deepEqual(names({}), [
    ['MicrosoftYaHei', 'replacement', true],
    ['SimSun', 'original', false],
    ['SimHei', 'original', false],
  ]);
  assert.deepEqual(names({ fontMode: 'original' }), [
    ['SimHei', 'original', true], // of 黑体 + ow H
    ['SimSun', 'original', false],
    ['SimHei', 'original', false],
  ]);
  assert.deepEqual(names({ fontMode: 'global', font: '楷体' }), [
    ['KaiTi', 'global', false],
    ['KaiTi', 'global', false],
    ['KaiTi', 'global', false],
  ]);
  assert.deepEqual(names({ useFontInfo: false, font: 'Arial' }), [
    ['ArialMT', 'global', false],
    ['ArialMT', 'global', false],
    ['ArialMT', 'global', false],
  ]);
  // 全局字体为空 + fontMode global → 默认 SimSun
  assert.deepEqual(names({ fontMode: 'global' }).map((x) => x[0]), ['SimSun', 'SimSun', 'SimSun']);
  // fontMap 自定义覆盖（对显示名 rf/of 生效）
  assert.equal(names({ fontMap: { 微软雅黑: 'MyYaHei', 宋体: 'MySong' } })[0][0], 'MyYaHei');
  assert.equal(names({ fontMap: { 宋体: 'MySong' } })[1][0], 'MySong');
  // fontWeightMode off → 不做 fauxBold
  assert.deepEqual(names({ fontWeightMode: 'off' }).map((x) => x[2]), [false, false, false]);

  assert.equal(resolveFontName('黑体'), 'SimHei');
  assert.equal(resolveFontName('微软雅黑'), 'MicrosoftYaHei');
  assert.equal(resolveFontName('Arial'), 'ArialMT');
  assert.equal(resolveFontName('SomePSName'), 'SomePSName');
  assert.equal(resolveFontName('黑体', { fontMap: { 黑体: 'Custom' } }), 'Custom');

  const f = pickLabelFont({ font: { of: '黑体', rf: '宋体', rw: 'B' } }, normalizeOptions({}));
  assert.equal(f.name, 'SimSun');
  assert.equal(f.source, 'replacement');
  assert.equal(f.fauxBold, true);
});

test('ops/rps（PostScript 名）优先于显示名 of/rf；没有则回退别名表', (t) => {
  const parsed = fixture(t, {
    fonts: {
      files: {
        'a.png': [
          { i: 1, of: '黑体W12', ops: ['STHeiti'], rf: '黑体', rps: ['STSong'], rw: 'R' },
          { i: 2, of: '宋体', ops: ['CustomSongPS'], ow: 'H' },
          { i: 3, of: '黑体', ow: 'R' },
        ],
      },
    },
  });
  const built = build(parsed, { fontSize: 12 });
  assert.deepEqual(built.textDetails.map((d) => d.font), ['STSong', 'CustomSongPS', 'SimHei']);
  assert.equal(built.textDetails[0].fauxBold, false);
  assert.equal(built.textDetails[1].fauxBold, true); // ops 取原文字体时 weight 仍用 ow
  // original 模式 → ops
  const original = build(parsed, { fontSize: 12, fontMode: 'original' });
  assert.equal(original.textDetails[0].font, 'STHeiti');
  assert.equal(original.textDetails[1].font, 'CustomSongPS');
  // 空 ops/rps 数组 → 回退 of/rf
  const parsed2 = fixture(t, {
    fonts: { files: { 'a.png': [{ i: 1, of: '黑体', ops: [], rf: '宋体', rps: [] }] } },
  });
  const b2 = build(parsed2, { fontSize: 12 });
  assert.equal(b2.textDetails[0].font, 'SimSun');
});

test('docTemplate：默认 no（自动字号+横排）；ps-zh = SimHei 18pt 竖排（实验）；ps-en = ArialMT 18pt 横排；auto/custom 按 no 处理', (t) => {
  const parsed = fixture();
  // 默认
  assert.ok(DEFAULT_OPTIONS.docTemplate === 'no');
  const bDef = build(parsed, {});
  assert.equal(bDef.textDetails[0].fontSize, 10);
  assert.equal(bDef.textDetails[0].font, 'MicrosoftYaHei');
  assert.equal(readBack(bDef.buffer).children.find((c) => c.children).children[0].text.orientation, 'horizontal');

  // ps-zh：预设全局字体 SimHei（per-box 字体仍优先 → 用无字体文本测试预设生效）
  const plain = fixture(t, { fonts: { files: {} } });
  const zh = build(plain, { docTemplate: 'ps-zh' });
  assert.equal(zh.textDetails[0].font, 'SimHei');
  assert.equal(zh.textDetails[0].fontSize, 18);
  assert.ok(zh.warnings.some((w) => w.includes('PS 中文默认模板')));
  assert.ok(zh.warnings.some((w) => w.includes('实验性')));
  const zhPsd = readBack(zh.buffer);
  const zhLayer = textLayers(zhPsd)[0];
  assert.equal(zhLayer.text.style.font.name, 'SimHei');
  assert.equal(zhLayer.text.style.fontSize, 18);
  assert.equal(zhLayer.text.orientation, 'vertical');
  assert.ok(zh.rasterizedLayers > 0);
  assert.ok(zh.textDetails[0].raster && zh.textDetails[0].raster.bottom > zh.textDetails[0].raster.top);

  const en = build(plain, { docTemplate: 'ps-en' });
  assert.equal(en.textDetails[0].font, 'ArialMT');
  assert.equal(en.textDetails[0].fontSize, 18);
  assert.equal(textLayers(readBack(en.buffer))[0].text.orientation, 'horizontal');
  assert.ok(en.warnings.some((w) => w.includes('PS 英文默认模板')));

  // 用户显式覆盖预设：fontSize / textDirection
  const zhOver = build(plain, { docTemplate: 'ps-zh', fontSize: 30, textDirection: 'horizontal', font: '楷体' });
  assert.equal(zhOver.textDetails[0].fontSize, 30);
  assert.equal(zhOver.textDetails[0].font, 'KaiTi');
  assert.equal(textLayers(readBack(zhOver.buffer))[0].text.orientation, 'horizontal');

  // auto / custom → 按 no 处理 + warning，仍是自动字号
  for (const dt of ['auto', 'custom']) {
    const b = build(parsed, { docTemplate: dt });
    assert.equal(b.textDetails[0].fontSize, 10);
    assert.ok(b.warnings.some((w) => w.includes('不支持 PS 文档模板')));
  }
  assert.throws(() => build(parsed, { docTemplate: 'weird' }), OptionError);
});

test('textDirection：keep/horizontal/vertical（实验性 warning）/PS 枚举数字；非法 → OptionError', () => {
  const parsed = fixture();
  // task-287：keep = 跟随项目（无框信息 → 横排兜底）
  assert.equal(readBack(build(parsed, { textDirection: 'keep' }).buffer).children[1].children[0].text.orientation, 'horizontal');
  assert.equal(readBack(build(parsed, { textDirection: 'horizontal' }).buffer).children[1].children[0].text.orientation, 'horizontal');
  const bv = build(parsed, { textDirection: 'vertical', fontSize: 24 });
  assert.ok(bv.warnings.some((w) => w.includes('竖排')));
  assert.equal(readBack(bv.buffer).children[1].children[0].text.orientation, 'vertical');
  assert.ok(bv.rasterizedLayers > 0);
  // 数字枚举 0/1/2（PS OptionTextDirection）
  assert.equal(readBack(build(parsed, { textDirection: 1 }).buffer).children[1].children[0].text.orientation, 'horizontal');
  assert.equal(readBack(build(parsed, { textDirection: 2 }).buffer).children[1].children[0].text.orientation, 'vertical');
  assert.throws(() => build(parsed, { textDirection: 'diagonal' }), OptionError);
});

test('task-287：keep（跟随项目）— 逐框按 bbox 像素宽高判定（高≥宽=竖排），与嵌字预览同规则；强制方向覆盖', () => {
  const parsed = fixture();
  const labels = parsed.files[0].labels.map((l, idx) => ({
    ...l,
    // 第 1 框：像素 100×300（竖）；第 2 框：像素 300×100（横）；第 3 框：像素 100×100（正方形→竖）
    bbox: [
      { left: 0.1, top: 0.1, right: 0.2, bottom: 0.4 },
      { left: 0.4, top: 0.1, right: 0.7, bottom: 0.2 },
      { left: 0.1, top: 0.6, right: 0.2, bottom: 0.7 },
    ][idx] || undefined,
  }));
  const built = buildPagePsd({ image: img(1000, 1000), labels, groupOrder: parsed.groups, options: { textDirection: 'keep', fontSize: 24 } });
  const psd = readBack(built.buffer);
  const text = textLayers(psd);
  assert.deepEqual(text.map((l) => l.text.orientation), ['vertical', 'horizontal', 'vertical']);
  assert.deepEqual(built.textDetails.map((d) => d.orientation), ['vertical', 'horizontal', 'vertical']);
  assert.equal(built.warnings.filter((w) => w.includes('竖排')).length, 1); // 实验性 warning 只一次
  // 强制横排：覆盖按框判定
  const forcedH = buildPagePsd({ image: img(1000, 1000), labels, groupOrder: parsed.groups, options: { textDirection: 'horizontal' } });
  assert.deepEqual(textLayers(readBack(forcedH.buffer)).map((l) => l.text.orientation), ['horizontal', 'horizontal', 'horizontal']);
  // 强制竖排：全部竖排
  const forcedV = buildPagePsd({ image: img(1000, 1000), labels, groupOrder: parsed.groups, options: { textDirection: 'vertical' } });
  assert.deepEqual(textLayers(readBack(forcedV.buffer)).map((l) => l.text.orientation), ['vertical', 'vertical', 'vertical']);
  // 无框 → 横排兜底（旧行为）
  const noBox = buildPagePsd({ image: img(1000, 1000), labels: parsed.files[0].labels, groupOrder: parsed.groups, options: { textDirection: 'keep' } });
  assert.deepEqual(textLayers(readBack(noBox.buffer)).map((l) => l.text.orientation), ['horizontal', 'horizontal', 'horizontal']);
});

test('task-305：手动方向（label.manualOrientation / orientation / textDirection / font.dir）在 keep 时优先；强制方向仍覆盖；font.box 作为 bbox 来源', () => {
  const parsed = fixture();
  const labels = parsed.files[0].labels.map((l, idx) => ({
    ...l,
    // 三框 bbox 都是「竖」（100×300 px）→ 自动 keep 应为 vertical；手动 horizontal 覆盖之
    bbox: { left: 0.1, top: 0.1, right: 0.2, bottom: 0.4 },
  }));
  labels[0].manualOrientation = 'horizontal';
  labels[1].orientation = 'horizontal';
  labels[2].textDirection = 'horizontal';
  const built = buildPagePsd({ image: img(1000, 1000), labels, groupOrder: parsed.groups, options: { textDirection: 'keep', fontSize: 24 } });
  assert.deepEqual(textLayers(readBack(built.buffer)).map((l) => l.text.orientation), ['horizontal', 'horizontal', 'horizontal']);
  assert.deepEqual(built.textDetails.map((d) => d.orientation), ['horizontal', 'horizontal', 'horizontal']);

  // 反向：bbox 横（300×100）但手动 vertical
  const labelsV = parsed.files[0].labels.map((l) => ({
    ...l,
    bbox: { left: 0.4, top: 0.1, right: 0.7, bottom: 0.2 },
    manualOrientation: 'vertical',
  }));
  const builtV = buildPagePsd({ image: img(1000, 1000), labels: labelsV, groupOrder: parsed.groups, options: { textDirection: 'keep', fontSize: 24 } });
  assert.deepEqual(textLayers(readBack(builtV.buffer)).map((l) => l.text.orientation), ['vertical', 'vertical', 'vertical']);
  assert.equal(builtV.warnings.filter((w) => w.includes('竖排')).length, 1);

  // 强制 horizontal / vertical 仍覆盖手动值
  const forcedH = buildPagePsd({ image: img(1000, 1000), labels: labelsV, groupOrder: parsed.groups, options: { textDirection: 'horizontal' } });
  assert.deepEqual(textLayers(readBack(forcedH.buffer)).map((l) => l.text.orientation), ['horizontal', 'horizontal', 'horizontal']);
  const forcedV = buildPagePsd({ image: img(1000, 1000), labels: parsed.files[0].labels.map((l) => ({ ...l, bbox: { left: 0.1, top: 0.1, right: 0.5, bottom: 0.2 }, manualOrientation: 'horizontal' })), groupOrder: parsed.groups, options: { textDirection: 'vertical' } });
  assert.deepEqual(textLayers(readBack(forcedV.buffer)).map((l) => l.text.orientation), ['vertical', 'vertical', 'vertical']);

  // font.box（#MOEFLOW-FONTS 标签的 box：[l,t,r,b]）+ font.dir（无 bbox 的 LabelPlus 标签）：
  // 框 1 高>宽 → 竖；框 2 宽>高 → 横；框 3 手动 dir=horizontal（即使 box 是高框）
  const fontLabels = parsed.files[0].labels.map((l, idx) => ({
    ...l,
    font: [
      { i: 1, box: [0.1, 0.1, 0.2, 0.4] },
      { i: 2, box: [0.4, 0.1, 0.7, 0.2] },
      { i: 3, dir: 'horizontal', box: [0.1, 0.6, 0.2, 0.9] },
    ][idx],
  }));
  const builtF = buildPagePsd({ image: img(1000, 1000), labels: fontLabels, groupOrder: parsed.groups, options: { textDirection: 'keep', fontSize: 24 } });
  assert.deepEqual(textLayers(readBack(builtF.buffer)).map((l) => l.text.orientation), ['vertical', 'horizontal', 'horizontal']);
  assert.deepEqual(builtF.textDetails.map((d) => d.orientation), ['vertical', 'horizontal', 'horizontal']);
});

test('task-287：字距 letterSpacing（0 / +25 / -25）写入 style.tracking；0 不写（回读 0）；非法 → OptionError', () => {
  const parsed = fixture();
  for (const tracking of [25, -25]) {
    const built = build(parsed, { letterSpacing: tracking, fontSize: 24 });
    const text = textLayers(readBack(built.buffer));
    assert.equal(text.length, 3);
    for (const layer of text) assert.equal(layer.text.style.tracking, tracking);
    assert.ok(built.textDetails.every((d) => d.tracking === tracking));
  }
  const zero = build(parsed, { letterSpacing: 0 });
  for (const layer of textLayers(readBack(zero.buffer))) assert.equal(layer.text.style.tracking ?? 0, 0);
  assert.equal(normalizeOptions({}).letterSpacing, 0);
  assert.equal(normalizeOptions({ letterSpacing: '+25' }).letterSpacing, 25);
  assert.equal(normalizeOptions({ letterSpacing: '-25' }).letterSpacing, -25);
  assert.equal(normalizeOptions({ tracking: 25 }).letterSpacing, 25); // 别名
  for (const bad of [{ letterSpacing: 50 }, { letterSpacing: 1 }, { letterSpacing: 'abc' }, { letterSpacing: 10.5 }]) {
    assert.throws(() => normalizeOptions(bad), OptionError, JSON.stringify(bad));
  }
});

test('rasterText：false → 无 bitmap（bounds=0、composite 无字）；未知字体 → 回退光栅 + warning；font 名保留', () => {
  const parsed = fixture();
  assert.equal(rasterAvailable(), true); // @napi-rs/canvas 已装
  const off = build(parsed, { rasterText: false });
  assert.equal(off.rasterizedLayers, 0);
  assert.equal(off.textDetails[0].raster, null);
  const psdOff = readBack(off.buffer);
  const l0 = textLayers(psdOff)[0];
  assert.equal(l0.left, 0);
  assert.equal(l0.right, 0);
  assert.equal(l0.text.text, 'ABC 你好！'); // text 块仍在
  const rawOff = readPsdRaw(off.buffer);
  assert.equal(flattenLayers(rawOff).find((x) => x.layer.text && x.layer.text.text === 'ABC 你好！').layer.imageData, undefined);
  let nonBg = 0;
  for (let i = 0; i < rawOff.imageData.data.length; i += 4) {
    if (rawOff.imageData.data[i] !== 240 || rawOff.imageData.data[i + 1] !== 240 || rawOff.imageData.data[i + 2] !== 240) nonBg++;
  }
  assert.equal(nonBg, 0); // 无 overlay 时 composite 就是背景

  // 未知字体：text 层仍用该名字，光栅回退到本机字体 + warning
  const unknown = build(parsed, { fontSize: 20, fontMode: 'global', font: '不存在的字体XYZ' });
  assert.equal(unknown.textDetails[0].font, '不存在的字体XYZ');
  assert.ok(unknown.rasterizedLayers > 0);
  assert.ok(unknown.warnings.some((w) => w.includes('回退字体')));
  assert.equal(textLayers(readBack(unknown.buffer))[0].text.style.font.name, '不存在的字体XYZ');

  // rasterFontMap：指定不存在的 family → warning，但回退内置候选照常
  const mapped = build(parsed, { fontSize: 20, rasterFontMap: { MicrosoftYaHei: 'NoSuchFamilyQQ' } });
  assert.ok(mapped.rasterizedLayers > 0);
  assert.ok(mapped.warnings.some((w) => w.includes('rasterFontMap')));
});

test('选项校验与归一化：非法值 → OptionError；数字/布尔字符串归一', () => {
  assert.equal(normalizeOptions({}).antiAlias, 5);
  assert.equal(normalizeOptions({}).textLeading, 120);
  assert.equal(normalizeOptions({}).textColor, '#000000');
  assert.equal(normalizeOptions({}).fontSize, 0);
  assert.equal(normalizeOptions({}).ppi, 0);
  assert.equal(normalizeOptions({}).textDirection, 'keep');
  assert.equal(normalizeOptions({}).docTemplate, 'no');
  assert.equal(normalizeOptions({}).fontMode, 'replace');
  assert.equal(normalizeOptions({}).rasterText, true);
  assert.equal(normalizeOptions({}).outputLabelIndex, false);
  const o = normalizeOptions({ fontSize: '18', textLeading: '150', antiAlias: '2', ppi: '300', outputLabelIndex: 'true', noLayerGroup: 'false', useFontInfo: 'false', textColor: '#abc' });
  assert.equal(o.fontSize, 18);
  assert.equal(o.textLeading, 150);
  assert.equal(o.antiAlias, 2);
  assert.equal(o.ppi, 300);
  assert.equal(o.outputLabelIndex, true);
  assert.equal(o.noLayerGroup, false);
  assert.equal(o.fontMode, 'global');
  assert.equal(o.textColor, '#AABBCC');
  assert.equal(normalizeOptions({ antiAlias: 'smooth' }).antiAlias, 5);
  assert.equal(normalizeOptions({ antiAlias: '平滑' }).antiAlias, 5);
  assert.equal(normalizeOptions({ textDirection: '竖排' }).textDirection, 'vertical');
  assert.equal(normalizeOptions(o).textColor, '#AABBCC'); // 已归一化对象直接返回

  for (const bad of [
    { antiAlias: 9 }, { antiAlias: 'nope' }, { textDirection: 'diag' }, { textColor: '#12' }, { fontSize: -1 },
    { ppi: -1 }, { textLeading: -1 }, { docTemplate: 'weird' }, { fontMode: 'weird' }, { dialogOverlayTolerance: 300 },
    { match: 'weird' }, { fontWeightMode: 'weird' }, { textReplace: 'bad' }, { fontSize: 'abc' },
  ]) {
    assert.throws(() => normalizeOptions(bad), OptionError, JSON.stringify(bad));
  }
});
