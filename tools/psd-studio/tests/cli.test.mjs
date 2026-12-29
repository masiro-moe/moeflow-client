import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { buildLabelPlus, makePng, tmpDir, writeTree, zipDir, readBack, flattenLayers, textLayers } from './helpers.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CLI = path.resolve(HERE, '..', 'cli.mjs');

function runCli(args, opts = {}) {
  const r = spawnSync(process.execPath, [CLI, ...args], {
    encoding: 'utf8',
    timeout: 120000,
    cwd: opts.cwd || process.cwd(),
    env: { ...process.env },
  });
  return { code: r.status, stdout: r.stdout || '', stderr: r.stderr || '' };
}

const SPEC = {
  files: [
    {
      name: '0001.png',
      labels: [
        { x: 0.3, y: 0.2, g: 1, content: 'ABC 你好' },
        { x: 0.5, y: 0.5, g: 1, content: '第二框' },
        { x: 0.1, y: 0.8, g: 2, content: '框外文字' },
        { x: 0.7, y: 0.9, g: 2, content: '' },
      ],
    },
    { name: '0002.png', labels: [{ x: 0.4, y: 0.4, g: 1, content: '第二页' }] },
  ],
};
const FONTS = {
  meta: { lang: 'zh-CN' },
  files: {
    '0001.png': [
      { i: 1, of: '黑体', ow: 'H', rf: '微软雅黑', rw: 'B' },
      { i: 3, of: '宋体', ow: 'R' },
    ],
    '0002.png': [{ i: 1, of: '楷体', ow: 'R' }],
  },
};

function fixture(t) {
  const root = tmpDir(t, 'psd-studio-cli-');
  const pkg = path.join(root, 'pkg');
  const zh = buildLabelPlus(SPEC, { fonts: FONTS });
  writeTree(pkg, {
    'images/0001.png': makePng(200, 300),
    'images/0002.png': makePng(200, 300),
    'translations/zh-CN.txt': zh.standard,
    'translations/zh-CN.fonts.txt': zh.fonts,
    'project.json': JSON.stringify({ name: 'CLI 测试', output_languages: [{ code: 'zh-CN', name: '简体中文' }] }),
  });
  const zip = zipDir(pkg, path.join(root, 'pkg.zip'));
  return { root, pkg, zip };
}

test('CLI --help / --version / 无参数', () => {
  const h = runCli(['--help']);
  assert.equal(h.code, 0);
  assert.match(h.stdout, /psd-studio CLI/);
  assert.match(h.stdout, /--overlay-groups/);
  assert.match(h.stdout, /--font-mode/);
  // R19/R25：纯色底涂白（默认开，可 --no-… 关闭）、网点/半透明框自动修复（默认开）、pattern-bubble 实验（默认关）
  assert.match(h.stdout, /--whiten-solid-bg/);
  assert.match(h.stdout, /--no-whiten-solid-bg/);
  assert.match(h.stdout, /--whiten-texture-auto/);
  assert.match(h.stdout, /--no-whiten-texture-auto/);
  assert.match(h.stdout, /S1 ink-only-patch/);
  assert.match(h.stdout, /--whiten-auto-outside/);
  assert.match(h.stdout, /--no-whiten-auto-outside/);
  assert.match(h.stdout, /框外自动注记/);
  assert.match(h.stdout, /--whiten-experimental/);
  assert.match(h.stdout, /整泡白填（实验性；pattern-bubble）/);
  const v = runCli(['--version']);
  assert.equal(v.code, 0);
  assert.match(v.stdout, /psd-studio CLI v/);
  const none = runCli([]);
  assert.equal(none.code, 1);
  assert.match(none.stderr, /缺少输入/);
});

test('CLI 生成 zip → 输出 PSD + 统计 + 选项生效', (t) => {
  const { root, zip } = fixture(t);
  const out = path.join(root, 'out');
  const r = runCli([zip, '--out', out, '--font-size', '24', '--leading', '140', '--color', '#112233', '--antialias', '3', '--replace', 'ABC->abc', '--index']);
  assert.equal(r.code, 0, r.stderr + r.stdout);
  assert.match(r.stdout, /完成：生成 2 个 PSD/);
  assert.match(r.stdout, /0001\.psd/);
  assert.match(r.stdout, /0002\.psd/);
  assert.match(r.stdout, /输出目录：/);
  assert.deepEqual(fs.readdirSync(out).sort(), ['0001.psd', '0002.psd']);

  const psd = readBack(fs.readFileSync(path.join(out, '0001.psd')));
  const layers = textLayers(psd);
  const main = layers.filter((l) => l.text.style.font.name !== 'ArialMT');
  assert.deepEqual(main.map((l) => l.text.text), ['abc 你好', '第二框', '框外文字']);
  assert.equal(main[0].text.style.fontSize, 24);
  assert.equal(main[0].text.paragraphStyle.autoLeading, 1.4);
  // PSD 颜色描述符经 RGB→HSB→RGB 有微小浮点误差，按近似比较
  const fc = main[0].text.style.fillColor;
  assert.ok(Math.abs(fc.r - 17) < 0.01 && Math.abs(fc.g - 34) < 0.01 && Math.abs(fc.b - 51) < 0.01, JSON.stringify(fc));
  assert.equal(main[0].text.antiAlias, 'crisp'); // 3 → 犀利
  assert.equal(main[0].text.style.font.name, 'MicrosoftYaHei');
  // 序号层
  const idx = layers.filter((l) => l.text.style.font.name === 'ArialMT');
  assert.equal(idx.length, 4);
  assert.deepEqual(idx.map((l) => l.text.text), ['1', '2', '3', '4']);
  assert.equal(idx[0].text.style.fontSize, 24);
  assert.equal(psd.children.at(-1).name, 'Label');
});

test('CLI --analyze --json / --json 生成（机读）', (t) => {
  const { zip } = fixture(t);
  const a = runCli([zip, '--analyze', '--json']);
  assert.equal(a.code, 0, a.stderr);
  const summary = JSON.parse(a.stdout);
  assert.equal(summary.kind, 'zip');
  assert.equal(summary.activeLanguage, 'zh-CN');
  assert.equal(summary.matchedImages, 2);
  assert.equal(summary.fileCount, 2);
  assert.equal(summary.labelCount, 5);
  assert.equal(summary.languages[0].hasFonts, true);

  const out = path.join(path.dirname(zip), 'json-out');
  const g = runCli([zip, '--out', out, '--json', '--font-size', '14']);
  assert.equal(g.code, 0, g.stderr);
  const result = JSON.parse(g.stdout);
  assert.equal(result.ok, true);
  assert.equal(result.stats.pages, 2);
  assert.deepEqual(result.outputs.map((o) => o.file), ['0001.psd', '0002.psd']);
  assert.ok(result.outputs.every((o) => fs.existsSync(o.psdPath)));
  assert.equal('buffer' in result.outputs[0], false);
  assert.equal(result.stats.textLayers, 4);
  assert.equal(result.stats.indexLayers, 0);
  assert.equal(result.stats.rasterizedLayers, 4);
});

test('CLI 过滤：--lang / --files / --groups / --no-font-info / --font-mode / --no-layer-group', (t) => {
  const { root, zip } = fixture(t);
  const out1 = path.join(root, 'o1');
  const r1 = runCli([zip, '--out', out1, '--lang', 'zh-CN', '--files', '0002.png', '--groups', '框内', '--font-size', '12', '--no-font-info', '--font', 'Arial', '--no-layer-group']);
  assert.equal(r1.code, 0, r1.stderr + r1.stdout);
  assert.deepEqual(fs.readdirSync(out1), ['0002.psd']);
  const psd1 = readBack(fs.readFileSync(path.join(out1, '0002.psd')));
  assert.deepEqual(psd1.children.map((c) => c.name), ['bg', '第二页']); // 平铺
  assert.equal(textLayers(psd1)[0].text.text, '第二页');
  assert.equal(textLayers(psd1)[0].text.style.font.name, 'ArialMT');

  // --font-mode original → of 为准（0002 i1: of 楷体 → KaiTi）
  const r2 = runCli([zip, '--out', path.join(root, 'o2'), '--font-mode', 'original', '--font-size', '12']);
  assert.equal(r2.code, 0, r2.stderr);
  const psd2 = readBack(fs.readFileSync(path.join(root, 'o2', '0002.psd')));
  assert.equal(textLayers(psd2)[0].text.style.font.name, 'KaiTi');

  // --font-map：显示名 → 自定义 PS 名（0001 i1 rf 微软雅黑）
  const r3 = runCli([zip, '--out', path.join(root, 'o3'), '--font-map', '微软雅黑=MyCustomPS', '--font-size', '12']);
  assert.equal(r3.code, 0, r3.stderr);
  const psd3 = readBack(fs.readFileSync(path.join(root, 'o3', '0001.psd')));
  assert.equal(textLayers(psd3)[0].text.style.font.name, 'MyCustomPS');

  // --font 全局 + --font-mode global
  const r4 = runCli([zip, '--out', path.join(root, 'o4'), '--font-mode', 'global', '--font', '楷体', '--font-size', '12']);
  assert.equal(r4.code, 0, r4.stderr);
  const psd4 = readBack(fs.readFileSync(path.join(root, 'o4', '0001.psd')));
  assert.ok(textLayers(psd4).every((l) => l.text.style.font.name === 'KaiTi'));
});

test('CLI 无图：--text-only 生成空白画布；默认跳过并以退出码 1 结束', (t) => {
  const root = tmpDir(t, 'psd-studio-cli-');
  writeTree(root, {
    'zh-CN.txt': buildLabelPlus(SPEC, { withFonts: false }).standard,
  });
  const txt = path.join(root, 'zh-CN.txt');

  const r0 = runCli([txt, '--out', path.join(root, 'none')]);
  assert.equal(r0.code, 1);
  assert.match(r0.stdout + r0.stderr, /缺少图源/);
  assert.equal(fs.existsSync(path.join(root, 'none')) ? fs.readdirSync(path.join(root, 'none')).length : 0, 0);

  const out = path.join(root, 'textonly');
  const r1 = runCli([txt, '--out', out, '--text-only', '--width', '640', '--height', '480', '--font-size', '18']);
  assert.equal(r1.code, 0, r1.stderr + r1.stdout);
  assert.deepEqual(fs.readdirSync(out).sort(), ['0001.psd', '0002.psd']);
  const psd = readBack(fs.readFileSync(path.join(out, '0001.psd')));
  assert.equal(psd.width, 640);
  assert.equal(psd.height, 480);
  assert.equal(textLayers(psd).length, 3);

  // --strict → 缺图直接失败
  const r2 = runCli([txt, '--out', path.join(root, 'strict'), '--strict']);
  assert.equal(r2.code, 1);
  assert.match(r2.stderr + r2.stdout, /缺少图源/);
});

test('CLI 错误处理：未知选项 / 坏参数 / 输入不存在 / 坏文本 → exit 1 + 清晰错误', (t) => {
  const { zip } = fixture(t);
  let r = runCli([zip, '--nope']);
  assert.equal(r.code, 1);
  assert.match(r.stderr, /未知选项 --nope/);
  r = runCli([zip, '--font-size', 'abc']);
  assert.equal(r.code, 1);
  assert.match(r.stderr, /font-size/);
  r = runCli([zip, '--antialias', '9']);
  assert.equal(r.code, 1);
  assert.match(r.stderr, /生成失败|antiAlias/);
  r = runCli([path.join(path.dirname(zip), 'nope.zip'), '--out', path.join(path.dirname(zip), 'x')]);
  assert.equal(r.code, 1);
  assert.match(r.stderr, /生成失败/);
  r = runCli([zip, '--out', path.join(path.dirname(zip), 'x'), '--replace', 'BAD']);
  assert.equal(r.code, 1);
  assert.match(r.stderr, /textReplace|替换/);
  r = runCli([]);
  assert.equal(r.code, 1);
});

test('CLI 样例包 samples/demo.zip（如有）可端到端生成', (t) => {
  const demoZip = path.resolve(HERE, '..', 'samples', 'demo.zip');
  if (!fs.existsSync(demoZip)) {
    t.skip('samples/demo.zip 不存在（先跑 node samples/make-demo.mjs）');
    return;
  }
  const out = path.join(tmpDir(t, 'psd-studio-cli-demo-'), 'out');
  const r = runCli([demoZip, '--out', out, '--overlay-groups', '框内', '--index', '--font-size', '28']);
  assert.equal(r.code, 0, r.stderr + r.stdout);
  assert.deepEqual(fs.readdirSync(out).sort(), ['0001.psd', '0002.psd']);
  const psd = readBack(fs.readFileSync(path.join(out, '0001.psd')));
  // task-306：--overlay-groups 迁移为新安全涂白（autoWhiten）；samples/demo 的标签没有框多边形
  // （无 poly/box 几何）→ 按安全约束 skip+warning，不再回退旧单点 dialog-overlay/整框填充。
  assert.deepEqual(psd.children.map((c) => c.name), ['bg', '框内', '框外', 'Label']);
  assert.equal(psd.width, 800);
  assert.equal(psd.height, 1200);
  assert.equal(textLayers(psd).length, 7); // 3 正文 + 4 序号
});

test('R19/R25：CLI 接受 --whiten-solid-bg / --no-whiten-solid-bg / --whiten-texture-auto / --no-whiten-texture-auto / --whiten-experimental', (t) => {
  const { root, zip } = fixture(t);
  const outOn = path.join(root, 'out-whiten-solid-on');
  const rOn = runCli([zip, '--out', outOn, '--auto-whiten', '--whiten-solid-bg', '--whiten-texture-auto', '--whiten-auto-outside', '--whiten-experimental', '--json']);
  assert.equal(rOn.code, 0, rOn.stderr + rOn.stdout);
  const jOn = JSON.parse(rOn.stdout);
  assert.equal(jOn.ok, true);
  // 样例标签无 frame 几何 → 仍可正常生成（安全涂白 skip + warning），CLI 参数被接受
  const psdOn = readBack(fs.readFileSync(path.join(outOn, '0001.psd')));
  assert.equal(psdOn.children[0].name, 'bg');

  const outOff = path.join(root, 'out-whiten-solid-off');
  const rOff = runCli([zip, '--out', outOff, '--auto-whiten', '--no-whiten-solid-bg', '--no-whiten-texture-auto', '--no-whiten-auto-outside', '--json']);
  assert.equal(rOff.code, 0, rOff.stderr + rOff.stdout);
  assert.equal(JSON.parse(rOff.stdout).ok, true);
  const psdOff = readBack(fs.readFileSync(path.join(outOff, '0001.psd')));
  assert.equal(psdOff.children[0].name, 'bg');

  // 非法布尔值不接受（--whiten-solid-bg 是开关）
  const rBad = runCli([zip, '--out', path.join(root, 'out-whiten-solid-bad'), '--whiten-solid-bg=false']);
  assert.equal(rBad.code, 1);
  assert.match(rBad.stderr, /--whiten-solid-bg 是开关/);
  // R25：新开关同样只接受开关（不接受 =false 值）；旧 --whiten-experimental 仍独立可用
  const rBadTex = runCli([zip, '--out', path.join(root, 'out-whiten-texture-bad'), '--whiten-texture-auto=false']);
  assert.equal(rBadTex.code, 1);
  assert.match(rBadTex.stderr, /--whiten-texture-auto 是开关/);
  const rBadNoTex = runCli([zip, '--out', path.join(root, 'out-whiten-notex-bad'), '--no-whiten-texture-auto=false']);
  assert.equal(rBadNoTex.code, 1);
  assert.match(rBadNoTex.stderr, /--no-whiten-texture-auto 是开关/);
  const rBadAutoOut = runCli([zip, '--out', path.join(root, 'out-whiten-auto-out-bad'), '--no-whiten-auto-outside=false']);
  assert.equal(rBadAutoOut.code, 1);
  assert.match(rBadAutoOut.stderr, /--no-whiten-auto-outside 是开关/);
});

// ---------------------------------------------------------------------------
// task-287：--tracking / --languages
// ---------------------------------------------------------------------------
test('task-287：CLI --tracking 25 → style.tracking=25；-25 → -25；--languages 多语言 → 顶层语言组', (t) => {
  const { root, pkg } = fixture(t);
  // 再加一个 en-US 语言文件
  const en = buildLabelPlus(SPEC, { withFonts: false });
  fs.writeFileSync(path.join(pkg, 'translations', 'en-US.txt'), en.standard, 'utf8');
  fs.writeFileSync(
    path.join(pkg, 'project.json'),
    JSON.stringify({ name: 'CLI 测试', output_languages: [{ code: 'zh-CN', name: '简体中文' }, { code: 'en-US', name: 'English' }] }),
    'utf8'
  );
  const zip = zipDir(pkg, path.join(root, 'pkg2.zip'));

  const out1 = path.join(root, 'out-tracking');
  const r1 = runCli([zip, '--out', out1, '--lang', 'zh-CN', '--tracking', '25', '--json']);
  assert.equal(r1.code, 0, r1.stderr);
  const psd1 = readBack(fs.readFileSync(path.join(out1, '0001.psd')));
  for (const l of textLayers(psd1)) assert.equal(l.text.style.tracking, 25);

  const out2 = path.join(root, 'out-neg');
  const r2 = runCli([zip, '--out', out2, '--lang', 'zh-CN', '--tracking=-25', '--json']);
  assert.equal(r2.code, 0, r2.stderr);
  for (const l of textLayers(readBack(fs.readFileSync(path.join(out2, '0001.psd'))))) assert.equal(l.text.style.tracking, -25);

  // 非法 tracking → 退出码 1
  const rBad = runCli([zip, '--out', path.join(root, 'out-bad'), '--tracking', '50', '--json']);
  assert.notEqual(rBad.code, 0);

  // --languages 多语言
  const out3 = path.join(root, 'out-multi');
  const r3 = runCli([zip, '--out', out3, '--languages', 'zh-CN,en-US', '--json']);
  assert.equal(r3.code, 0, r3.stderr);
  const json = JSON.parse(r3.stdout);
  assert.deepEqual(json.languages, ['zh-CN', 'en-US']);
  const psd3 = readBack(fs.readFileSync(path.join(out3, '0001.psd')));
  const topGroups = psd3.children.filter((c) => c.children && c.name !== 'Label').map((c) => c.name);
  assert.deepEqual(topGroups, ['zh-CN', 'en-US']);
  assert.deepEqual(psd3.children.find((c) => c.name === 'zh-CN').children.map((c) => c.name), ['框内', '框外']);
});
