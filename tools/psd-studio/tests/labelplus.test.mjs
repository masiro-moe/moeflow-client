import test from 'node:test';
import assert from 'node:assert/strict';
import {
  parseText,
  parseLabelText,
  parseJsonLabelPlus,
  parseFontsOnly,
  parseTextReplace,
  applyTextReplace,
  judgeLineType,
  stripFileSuffix,
  normalizeFontRecord,
  LabelPlusParseError,
} from '../lib/labelplus.mjs';
import { buildLabelPlus, GROUPS, COMMENT } from './helpers.mjs';

// ---------------------------------------------------------------------------
// 独立参照实现：PS-Script v1.8.1 src/text_parser.ts 的等价移植（用于回归「带字体版与标准版一致」）
// ---------------------------------------------------------------------------
function psRefParse(text) {
  const lines = String(text).split(/\r\n|\n|\r/);
  if (lines.length && lines[lines.length - 1] === '' && /(?:\r\n|\n|\r)$/.test(text)) lines.pop();
  function judge(str) {
    let index = 0;
    const result = { Type: 'unknown', Title: '', Values: [''] };
    str = str.trim();
    if (str.substring(0, 6) === '>>>>>>') {
      str = str.slice(2 + str.indexOf('>['));
      if ((index = str.search(/\]<{6,}$/)) < 0) return result;
      result.Title = str.substring(0, index);
      result.Type = 'filehead';
    } else if (str.substring(0, 6) === '------') {
      str = str.slice(2 + str.indexOf('>['.replace('>', '-')));
      if ((index = str.search(/\]-{6,}\[/)) < 0) return result;
      result.Title = str.substring(0, index);
      str = str.slice(2 + str.indexOf('-['));
      if ((index = str.search(/\]$/)) < 0) return result;
      str = str.substring(0, index);
      result.Values = str.split(',');
      result.Type = 'labelhead';
    }
    return result;
  }
  function readStartBlocks(str) {
    const blocks = str.split('-');
    if (blocks.length < 3) return null;
    const filehead = blocks[0].split(',');
    if (filehead.length < 2) return null;
    const groups = blocks[1].trim().split('\r').map((g) => g.trim());
    return { Groups: groups, Comment: blocks[blocks.length - 1] };
  }
  let state = 'start';
  let notDealStr = '';
  let notDealLabelheadMsg = null;
  let nowFilename = '';
  const labelData = {};
  const filenameList = [];
  let groupData;
  let lineMsg = {};
  for (let i = 0; i < lines.length; i++) {
    const lineStr = lines[i];
    lineMsg = judge(lineStr);
    if (lineMsg.Type === 'filehead') {
      if (state === 'start') {
        const result = readStartBlocks(notDealStr);
        if (!result) return null;
        groupData = result.Groups;
      } else if (state === 'context') {
        labelData[nowFilename].push({ head: notDealLabelheadMsg.Values, str: notDealStr.trim() });
      }
      labelData[lineMsg.Title] = [];
      filenameList.push(lineMsg.Title);
      nowFilename = lineMsg.Title;
      notDealStr = '';
      state = 'filehead';
    } else if (lineMsg.Type === 'labelhead') {
      if (state === 'start') return null;
      if (state === 'context') labelData[nowFilename].push({ head: notDealLabelheadMsg.Values, str: notDealStr.trim() });
      notDealStr = '';
      notDealLabelheadMsg = lineMsg;
      state = 'context';
    } else {
      notDealStr += '\r' + lineStr;
    }
  }
  if (state === 'context' && lineMsg.Type === 'unknown') {
    labelData[nowFilename].push({ head: notDealLabelheadMsg.Values, str: notDealStr.trim() });
  }
  const out = { groups: groupData, images: {} };
  for (const fn of filenameList) {
    out.images[fn] = labelData[fn].map((d) => ({
      x: Number(d.head[0]),
      y: Number(d.head[1]),
      group: groupData[d.head[2] - 1],
      contents: d.str,
    }));
  }
  return out;
}

function coreOf(parsed) {
  return {
    groups: parsed.groups,
    images: Object.fromEntries(
      parsed.files.map((f) => [
        f.name,
        f.labels.map((l) => ({ x: l.x, y: l.y, group: l.group, contents: l.contents })),
      ])
    ),
  };
}

const SPEC = {
  files: [
    {
      name: '0001.jpg',
      labels: [
        { x: 0.1, y: 0.2, g: 1, content: '  第一行  \r\n第二行  ' },
        { x: 0.5, y: 0.6, g: 2, content: '框外文字' },
        { x: 0.3, y: 0.7, g: 1, content: '' },
        { x: 0.8, y: 0.9, g: 2, content: '末尾' },
      ],
    },
    { name: 'sub/0002.jpg', labels: [{ x: 0.25, y: 0.35, g: 1, content: '第二页\n换行用 LF' }] },
  ],
};

test('标准 LabelPlus：groups / comment / files / label 字段 / 内容 trim', () => {
  const { standard } = buildLabelPlus(SPEC);
  const p = parseLabelText(standard);
  assert.deepEqual(p.groups, GROUPS);
  assert.equal(p.comment.trim(), COMMENT);
  assert.deepEqual(p.files.map((f) => f.name), ['0001.jpg', 'sub/0002.jpg']);
  const a = p.files[0].labels;
  assert.equal(a.length, 4);
  assert.equal(a[0].x, 0.1);
  assert.equal(a[0].y, 0.2);
  assert.equal(a[0].group, '框内');
  assert.equal(a[0].groupIndex, 1);
  assert.equal(a[0].i, 1);
  assert.equal(a[0].pos, 1);
  // PS: 累积 "\r"+line, 最后 .trim() → 首行前导空白/末行尾随空白去掉，中间行尾随保留
  assert.equal(a[0].contents, '第一行  \r第二行');
  assert.equal(a[1].contents, '框外文字');
  assert.equal(a[2].contents, '');
  assert.equal(a[3].contents, '末尾');
  // 内容里的 LF 也按行切分，再以 PS 的 "\r" 连接（PS readln 同样如此）
  assert.equal(p.files[1].labels[0].contents, '第二页\r换行用 LF');
  assert.equal(p.fonts.present, false);
  assert.equal(p.files[0].labels.every((l) => l.font === null), true);
});

test('LF 换行与 CRLF 结果一致；BOM 可处理', () => {
  const { standard } = buildLabelPlus(SPEC);
  const lf = '\uFEFF' + standard.replace(/\r\n/g, '\n');
  const p = parseLabelText(lf);
  assert.deepEqual(coreOf(p), coreOf(parseLabelText(standard)));
});

test('独立复刻的 PS-Script parser：标准版结果完全一致', () => {
  const { standard } = buildLabelPlus(SPEC);
  const ours = coreOf(parseLabelText(standard));
  const ref = psRefParse(standard);
  assert.deepEqual(ours.groups, ref.groups);
  assert.deepEqual(ours.images, ref.images);
});

test('带字体版：原有行不变 → groups/labels/contents 与标准版完全一致；字体按 i 关联', () => {
  const fonts = {
    meta: { lang: 'zh-CN' },
    files: {
      '0001.jpg': [
        { i: 1, of: '黑体', ow: 'H', ofk: 'simhei', ops: ['SimHei'], rf: '微软雅黑', rw: 'B', rfk: 'microsoft_yahei', rps: ['MicrosoftYaHei-Bold'], rm: true },
        { i: 2, of: '宋体', ow: 'R' },
        { i: 3, of: '黑体', ow: 'R' },
        // i=4 无记录 → 全局/默认
      ],
      'sub/0002.jpg': [{ i: 1, rf: '黑体', rw: 'H' }],
    },
  };
  const { standard, fonts: fontsText } = buildLabelPlus(SPEC, { fonts });
  const pStd = parseLabelText(standard);
  const pFonts = parseLabelText(fontsText);
  assert.deepEqual(coreOf(pFonts), coreOf(pStd));
  assert.equal(pFonts.fonts.present, true);
  assert.equal(pFonts.fonts.version, 1);
  assert.equal(pFonts.fonts.meta.lang, 'zh-CN');
  assert.equal(pFonts.meta.lang, 'zh-CN');
  assert.equal(pFonts.files[0].labels[0].font.of, '黑体');
  assert.equal(pFonts.files[0].labels[0].font.ow, 'H');
  assert.deepEqual(pFonts.files[0].labels[0].font.ops, ['SimHei']);
  assert.deepEqual(pFonts.files[0].labels[0].font.rps, ['MicrosoftYaHei-Bold']);
  assert.equal(pFonts.files[0].labels[0].font.rm, true);
  assert.equal(pFonts.files[0].labels[0].font.rfk, 'microsoft_yahei');
  assert.equal(pFonts.files[0].labels[1].font.rf, null);
  assert.equal(pFonts.files[0].labels[3].font, null);
  assert.equal(pFonts.files[1].labels[0].font.rf, '黑体');
  assert.deepEqual(pFonts.files[0].labels.map((l) => l.contents), pStd.files[0].labels.map((l) => l.contents));
  // 字体块绝不能污染正文
  for (const f of pFonts.files) for (const l of f.labels) assert.ok(!l.contents.includes('MOEFLOW'));
  // 独立 PS parser 也能正常吃带字体文本
  const ref = psRefParse(fontsText);
  assert.deepEqual(ref.groups, GROUPS);
  assert.deepEqual(ref.images, coreOf(pStd).images);
});

test('带字体版：无字体字段的记录 → {i} 不影响；parseFontsOnly 单独解析', () => {
  const { fonts: fontsText } = buildLabelPlus(SPEC, {
    fonts: { files: { '0001.jpg': [{ i: 1, of: '黑体' }, { i: 2 }] } },
  });
  const fo = parseFontsOnly(fontsText);
  assert.equal(fo.present, true);
  assert.equal(fo.files['0001.jpg'].length, 2);
  assert.equal(fo.files['0001.jpg'][1].of, null);
  assert.equal(fo.files['0001.jpg'][1].rf, null);
  assert.equal(fo.warnings.length, 0);
  // 没有 #MOEFLOW-FONTS 的标准文本
  const std = buildLabelPlus(SPEC).standard;
  const none = parseFontsOnly(std);
  assert.equal(none.present, false);
  assert.deepEqual(none.files, {});
});

test('字体块：条数不一致 / i 越界 / 未知文件 / 未知 kind / 坏 JSON / 未知版本 → warnings 不崩', () => {
  const { standard } = buildLabelPlus(SPEC);
  const lines = standard.split('\r\n');
  const fi = lines.findIndex((l) => l.startsWith('>>>>>>>>'));
  const mk = (fontLines, marker = '#MOEFLOW-FONTS 1') => {
    const out = [...lines.slice(0, fi), '-', marker, ...fontLines, ...lines.slice(fi)];
    return out.join('\r\n');
  };
  // 条数不一致 + 越界 + 未知文件
  let p = parseLabelText(
    mk([
      '{"kind":"meta","lang":"zh-CN"}',
      '{"kind":"file","name":"0001.jpg","labels":[{"i":1,"of":"黑体"},{"i":9,"of":"宋体"}]}',
      '{"kind":"file","name":"不存在.jpg","labels":[]}',
      '{"kind":"weird"}',
    ])
  );
  assert.equal(p.fonts.present, true);
  assert.equal(p.files[0].labels[0].font.of, '黑体');
  assert.equal(p.files[1].labels[0].font, null);
  assert.ok(p.warnings.some((w) => w.includes('不一致')));
  assert.ok(p.warnings.some((w) => w.includes('超出框号范围')));
  assert.ok(p.warnings.some((w) => w.includes('不存在.jpg')));
  assert.ok(p.warnings.some((w) => w.includes('未知 kind')));
  // 坏 JSON 行：跳过 + warning，其余照常
  p = parseLabelText(mk(['{bad json', '{"kind":"file","name":"0001.jpg","labels":[{"i":1,"of":"黑体"}]}']));
  assert.equal(p.fonts.present, true);
  assert.equal(p.files[0].labels[0].font.of, '黑体');
  assert.ok(p.warnings.some((w) => w.includes('JSON 解析失败')));
  // 未知版本 → 忽略字体块 + warning；正文仍可解析
  p = parseLabelText(mk(['{"kind":"meta","lang":"zh-CN"}'], '#MOEFLOW-FONTS 2'));
  assert.equal(p.fonts.present, false);
  assert.ok(p.warnings.some((w) => w.includes('版本 2')));
  assert.equal(p.files[0].labels.length, 4);
  // 缺 i 的记录按数组位置兜底
  p = parseLabelText(mk(['{"kind":"file","name":"0001.jpg","labels":[{"of":"黑体"},{"of":"宋体"}]}']));
  assert.equal(p.files[0].labels[0].font.of, '黑体');
  assert.equal(p.files[0].labels[1].font.of, '宋体');
  assert.equal(p.files[0].labels[1].font.i, 2);
});

test('normalizeFontRecord：ops/rps 接受字符串/数组，空 → null；rm 布尔化', () => {
  const r = normalizeFontRecord({ i: 3, of: 'A', ops: 'PSName', rps: ['B', '', 'C'], rm: 1, extra: 1 });
  assert.deepEqual(r.ops, ['PSName']);
  assert.deepEqual(r.rps, ['B', 'C']);
  assert.equal(r.rm, true);
  assert.equal(r.i, 3);
  assert.deepEqual(normalizeFontRecord({}, 5).ops, null);
  assert.equal(normalizeFontRecord({}, 5).i, 5);
});

test('JSON LabelPlus：{path, groups, images}；group 自动补入；pos/i/index', () => {
  const json = {
    path: 'x.json',
    groups: ['框内', '框外'],
    images: {
      'a.png': [
        { x: 0.1, y: 0.2, group: '框内', contents: '你好\r\n世界' },
        { x: 0.3, y: 0.4, group: '新分组', contents: '' },
      ],
      'b.png': [{ x: 0.5, y: 0.6, group: '框外', contents: 'x' }],
    },
  };
  const p = parseJsonLabelPlus(JSON.stringify(json), { sourceName: 'x.json' });
  assert.deepEqual(p.files.map((f) => f.name), ['a.png', 'b.png']);
  assert.deepEqual(p.groups, ['框内', '框外', '新分组']);
  assert.equal(p.files[0].labels[0].contents, '你好\r\n世界');
  assert.equal(p.files[0].labels[0].pos, 1);
  assert.equal(p.files[0].labels[1].pos, 2);
  assert.equal(p.files[0].labels[1].groupIndex, 3);
  assert.equal(p.files[0].labels[1].x, 0.3);
  assert.equal(p.fonts.present, false);

  // auto 判别
  const viaParseText = parseText('  ' + JSON.stringify(json));
  assert.equal(viaParseText.files.length, 2);
  // files 数组形式
  const p2 = parseJsonLabelPlus(JSON.stringify({ groups: ['G'], files: [{ name: 'n.png', labels: [{ x: 1, y: 2, group: 'G', contents: 't' }] }] }));
  assert.equal(p2.files[0].labels[0].contents, 't');
  assert.equal(p2.files[0].labels[0].x, 1);
});

test('异常：无文件行 / 缺起始块 / 坐标非数字 → LabelPlusParseError', () => {
  assert.throws(() => parseLabelText(''), LabelPlusParseError);
  assert.throws(() => parseLabelText('1,0\r\n-\r\n框内\r\n-\r\nc\r\n'), LabelPlusParseError); // 没 filehead
  assert.throws(() => parseLabelText('>>>>>>>>[a.png]<<<<<<<<\r\n----------------[1]----------------[0.1,0.2,1]\r\nhi\r\n'), LabelPlusParseError); // 没起始块
  assert.throws(
    () => parseLabelText('1,0\r\n-\r\n框内\r\n-\r\nc\r\n>>>>>>>>[a.png]<<<<<<<<\r\n----------------[1]----------------[x,0.2,1]\r\nhi\r\n'),
    /坐标不是数字/
  );
  assert.throws(() => parseJsonLabelPlus('{bad'), LabelPlusParseError);
  // 未知分组序号 → 归入 未分组 + warning（不崩）
  const p = parseLabelText('1,0\r\n-\r\n框内\r\n-\r\nc\r\n>>>>>>>>[a.png]<<<<<<<<\r\n----------------[1]----------------[0.1,0.2,9]\r\nhi\r\n');
  assert.equal(p.files[0].labels[0].group, '未分组');
  assert.ok(p.warnings.some((w) => w.includes('超出范围')));
});

test('结尾语义与 PS 一致：框行在 EOF（无内容行）不产生 label；空行算一条空内容', () => {
  const base = '1,0\r\n-\r\n框内\r\n-\r\nc\r\n>>>>>>>>[a.png]<<<<<<<<\r\n';
  const lh = '----------------[1]----------------[0.1,0.2,1]\r\n';
  const atEof = base + lh;
  const withContent = base + lh + '文字\r\n';
  const withEmptyLine = base + lh + '\r\n';
  const withBlankThenNext = base + lh + '\r\n----------------[2]----------------[0.2,0.3,1]\r\nsecond\r\n';
  // 与独立 PS 复刻对比（PS: 末尾是 labelhead 时不会 push）
  for (const t of [atEof, withContent, withEmptyLine, withBlankThenNext]) {
    const ours = parseLabelText(t);
    const ref = psRefParse(t);
    assert.equal(ours.files[0].labels.length, ref.images['a.png'].length, JSON.stringify(t.slice(-40)));
    assert.deepEqual(coreOf(ours).images, ref.images);
  }
  assert.equal(parseLabelText(atEof).files[0].labels.length, 0);
  assert.equal(parseLabelText(withContent).files[0].labels[0].contents, '文字');
  assert.equal(parseLabelText(withEmptyLine).files[0].labels.length, 1);
  assert.equal(parseLabelText(withEmptyLine).files[0].labels[0].contents, '');
  assert.equal(parseLabelText(withBlankThenNext).files[0].labels.length, 2);
  assert.equal(parseLabelText(withBlankThenNext).files[0].labels[0].contents, '');
  assert.equal(parseLabelText(withBlankThenNext).files[0].labels[1].contents, 'second');
});

test('重复文件行：与 PS 一样后者覆盖前者（不产生重复 key）', () => {
  const t = '1,0\r\n-\r\n框内\r\n-\r\nc\r\n>>>>>>>>[a.png]<<<<<<<<\r\n----------------[1]----------------[0.1,0.2,1]\r\n第一\r\n>>>>>>>>[a.png]<<<<<<<<\r\n----------------[1]----------------[0.3,0.4,1]\r\n第二\r\n';
  const p = parseLabelText(t);
  assert.equal(p.files.length, 1);
  assert.equal(p.files[0].labels[0].contents, '第二');
  assert.deepEqual(coreOf(p).images, psRefParse(t).images);
});

test('judgeLineType / stripFileSuffix', () => {
  assert.deepEqual(judgeLineType('  >>>>>>>>[a b.jpg]<<<<<<<<  '), { type: 'filehead', title: 'a b.jpg' });
  assert.equal(judgeLineType('>>>>>>>>[a.jpg]<<<').type, 'unknown');
  assert.deepEqual(judgeLineType('----------------[7]----------------[0.1,0.2,2]'), {
    type: 'labelhead', title: '7', values: ['0.1', '0.2', '2'],
  });
  assert.equal(judgeLineType('------[7]------[0.1,0.2,2]').type, 'labelhead');
  assert.equal(judgeLineType('普通文本').type, 'unknown');
  assert.equal(stripFileSuffix('0001.jpg'), '0001');
  assert.equal(stripFileSuffix('a/b.c/d'), 'd');
  assert.equal(stripFileSuffix('.hidden'), '.hidden'.slice(0, 0) || '.hidden');
  assert.equal(stripFileSuffix('noext'), 'noext');
});

test('文本替换：parseTextReplace 同 PS 逻辑；applyTextReplace while 循环', () => {
  assert.deepEqual(parseTextReplace('A->B|C->D'), [{ from: 'A', to: 'B' }, { from: 'C', to: 'D' }]);
  assert.deepEqual(parseTextReplace(''), []);
  assert.deepEqual(parseTextReplace('A->| ->x'), [{ from: 'A', to: '' }, { from: ' ', to: 'x' }]);
  assert.throws(() => parseTextReplace('A-B'), /格式错误/);
  assert.throws(() => parseTextReplace('->B'), /格式错误/);
  assert.throws(() => parseTextReplace('A->B->C'), /格式错误/);

  const warnings = [];
  assert.equal(applyTextReplace('aaa', [{ from: 'aa', to: 'b' }], warnings), 'ba'); // while: aaa→ba→? 'ba' 无 'aa'
  assert.equal(applyTextReplace('aaaa', [{ from: 'aa', to: 'b' }], warnings), 'bb');
  assert.equal(applyTextReplace('！？', [{ from: '！', to: '!' }, { from: '？', to: '?' }], warnings), '!?');
  assert.equal(applyTextReplace('A C', [{ from: 'A', to: 'B' }, { from: 'C', to: 'D' }], warnings), 'B D');
  // 替换文本包含原文：PS 会死循环 → 我们只替换一次 + warning
  const w2 = [];
  assert.equal(applyTextReplace('a a', [{ from: 'a', to: 'aa' }], w2), 'aa a');
  assert.equal(w2.length, 1);
  // to 为空 = 删除
  assert.equal(applyTextReplace('x--y', [{ from: '-', to: '' }]), 'xy');
});

test('parseText 自动区分 JSON / LabelPlus', () => {
  assert.equal(parseText('{"groups":[],"images":{}}').files.length, 0);
  assert.throws(() => parseText('hello'), LabelPlusParseError);
  const { standard, fonts } = buildLabelPlus(SPEC);
  assert.equal(parseText(standard).files.length, 2);
  assert.equal(parseText(fonts).fonts.present, true);
});

test('task-305：normalizeFontRecord / 带字体 LabelPlus 保留可选 dir / box（手动横竖排 + 框 bbox）', () => {
  // 旧记录（无 dir/box）→ 输出完全同旧（不多出字段）
  const old = normalizeFontRecord({ i: 1, of: '宋体', ow: 'R', ofk: 'simsun' });
  assert.equal('dir' in old, false);
  assert.equal('box' in old, false);
  // 新记录：dir 归一（horizontal/vertical；其它忽略）；box 接受 [l,t,r,b] 或 {left,...}
  const rec = normalizeFontRecord({ i: 2, dir: 'Horizontal', box: [0.1, 0.2, 0.5, 0.4] });
  assert.equal(rec.dir, 'horizontal');
  assert.deepEqual(rec.box, { left: 0.1, top: 0.2, right: 0.5, bottom: 0.4 });
  const rec2 = normalizeFontRecord({ i: 3, direction: 'vertical', bbox: { left: 0.2, top: 0.3, right: 0.4, bottom: 0.9 } });
  assert.equal(rec2.dir, 'vertical');
  assert.deepEqual(rec2.box, { left: 0.2, top: 0.3, right: 0.4, bottom: 0.9 });
  // 非法 dir / box → 忽略（不写）
  const bad = normalizeFontRecord({ i: 4, dir: 'diagonal', box: [0.1, 0.2, 0.1, 0.4] });
  assert.equal('dir' in bad, false);
  assert.equal('box' in bad, false);

  // 端到端：fonts.txt 里的 labels 带 dir/box → parseText → font.dir / font.box
  const fileName = SPEC.files[0].name;
  const { fonts } = buildLabelPlus(SPEC, {
    fonts: {
      files: {
        [fileName]: [
          { i: 1, of: '宋体', dir: 'horizontal', box: [0.1, 0.1, 0.5, 0.2] },
          { i: 2, of: '黑体', box: [0.2, 0.2, 0.4, 0.6] },
          { i: 3, of: '楷体' },
        ],
      },
    },
  });
  const parsed = parseText(fonts);
  const labels = parsed.files[0].labels;
  // 第 1 条：手动 horizontal；第 2 条：按 box 竖（高>宽）；第 3 条：无 → null
  assert.equal(labels[0].font.dir, 'horizontal');
  assert.deepEqual(labels[0].font.box, { left: 0.1, top: 0.1, right: 0.5, bottom: 0.2 });
  assert.equal(labels[1].font.dir ?? null, null);
  assert.deepEqual(labels[1].font.box, { left: 0.2, top: 0.2, right: 0.4, bottom: 0.6 });
  assert.equal(labels[2]?.font?.box ?? null, null);
});
