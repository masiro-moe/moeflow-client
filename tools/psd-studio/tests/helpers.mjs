/** 测试公用工具：临时目录、合成图片/LabelPlus 文本、PSD 回读辅助。 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { PNG } from 'pngjs';
import jpeg from 'jpeg-js';
import AdmZip from 'adm-zip';
import agPsd from 'ag-psd';
import { readPsd } from '../lib/psd-builder.mjs';

let canvasStubReady = false;
/** 让 ag-psd 在 Node 里能解出 layer.imageData / composite imageData（不需要真 canvas）。 */
export function initCanvasStub() {
  if (canvasStubReady) return;
  agPsd.initializeCanvas(
    () => {
      throw new Error('tests 不需要 canvas（已用 imageData 模式）');
    },
    (width, height) => ({ width, height, data: new Uint8ClampedArray(width * height * 4) })
  );
  canvasStubReady = true;
}

/** 回读 PSD 并解码像素（layer.imageData / psd.imageData）。 */
export function readPsdRaw(buffer) {
  initCanvasStub();
  return readPsd(buffer, { useImageData: true, skipThumbnail: true });
}

export function tmpDir(t, prefix = 'psd-studio-test-') {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => {
    try {
      fs.rmSync(dir, { recursive: true, force: true });
    } catch { /* ignore */ }
  });
  return dir;
}

/** 生成一张纯色 PNG buffer。 */
export function makePng(width = 160, height = 240, rgba = [240, 240, 240, 255]) {
  const png = new PNG({ width, height });
  for (let i = 0; i < width * height; i++) {
    png.data[i * 4] = rgba[0];
    png.data[i * 4 + 1] = rgba[1];
    png.data[i * 4 + 2] = rgba[2];
    png.data[i * 4 + 3] = rgba[3];
  }
  return PNG.sync.write(png);
}

/** 在 PNG 上画矩形（返回新 buffer）。 */
export function drawRects(pngBuffer, rects) {
  const png = PNG.sync.read(pngBuffer);
  for (const r of rects) {
    for (let y = Math.max(0, r.y0); y < Math.min(png.height, r.y1); y++) {
      for (let x = Math.max(0, r.x0); x < Math.min(png.width, r.x1); x++) {
        const o = (y * png.width + x) * 4;
        png.data[o] = r.rgba[0];
        png.data[o + 1] = r.rgba[1];
        png.data[o + 2] = r.rgba[2];
        png.data[o + 3] = r.rgba[3] ?? 255;
      }
    }
  }
  return PNG.sync.write(png);
}

export function makeJpeg(width = 100, height = 80) {
  const data = Buffer.alloc(width * height * 4);
  for (let i = 0; i < width * height; i++) {
    data[i * 4] = 200;
    data[i * 4 + 1] = 120;
    data[i * 4 + 2] = 60;
    data[i * 4 + 3] = 255;
  }
  return Buffer.from(jpeg.encode({ data, width, height }, 85).data);
}

export const GROUPS = ['框内', '框外'];
export const COMMENT = 'PSD Studio 单元测试';

/**
 * 构造 LabelPlus 文本。
 * @param {{files: Array<{name:string, labels:Array<{x:number,y:number,g?:number,content:string}>}>, groups?:string[], comment?:string}} spec
 * @param {{withFonts?: boolean, fonts?: {meta?:object, files?:object}, fontsOnlyHeader?: boolean}} [opts]
 */
export function buildLabelPlus(spec, opts = {}) {
  const groups = spec.groups || GROUPS;
  const head = ['1,0', '-', ...groups, '-', spec.comment ?? COMMENT];
  const body = [];
  for (const f of spec.files) {
    body.push(`>>>>>>>>[${f.name}]<<<<<<<<`);
    f.labels.forEach((l, idx) => {
      const g = l.g === undefined ? 1 : l.g;
      body.push(`----------------[${idx + 1}]----------------[${l.x},${l.y},${g}]`);
      body.push(l.content ?? '');
    });
  }
  const standard = [...head, ...body, ''].join('\r\n');
  let fontsText = standard;
  if (opts.withFonts !== false) {
    const meta = { kind: 'meta', v: 1, lang: 'zh-CN', ...(opts.fonts?.meta || {}) };
    const lines = ['-', '#MOEFLOW-FONTS 1', JSON.stringify(meta)];
    for (const [name, recs] of Object.entries(opts.fonts?.files || {})) {
      lines.push(JSON.stringify({ kind: 'file', name, labels: recs }));
    }
    fontsText = [...head, ...lines, ...body, ''].join('\r\n');
  }
  return { standard, fonts: fontsText, body };
}

/** 把 projects（文件树）写进目录。keys 用 / 分隔。 */
export function writeTree(root, tree) {
  for (const [rel, content] of Object.entries(tree)) {
    const p = path.join(root, ...rel.split('/'));
    fs.mkdirSync(path.dirname(p), { recursive: true });
    fs.writeFileSync(p, content);
  }
  return root;
}

/** 把目录内容打到 zip 根（或加 wrapper 前缀）。 */
export function zipDir(srcDir, zipPath, { wrapper = '', entries } = {}) {
  const zip = new AdmZip();
  const walk = (cur, rel) => {
    for (const ent of fs.readdirSync(cur, { withFileTypes: true })) {
      const full = path.join(cur, ent.name);
      const r = rel ? `${rel}/${ent.name}` : ent.name;
      if (ent.isDirectory()) walk(full, r);
      else if (!entries || entries.includes(r)) zip.addFile(wrapper + r, fs.readFileSync(full));
    }
  };
  walk(srcDir, '');
  zip.writeZip(zipPath);
  return zipPath;
}

/** 回读 PSD（不解码像素）。 */
export function readBack(buffer) {
  return readPsd(buffer, { skipLayerImageData: true, skipCompositeImageData: true, skipThumbnail: true });
}

/** 深度优先展开层（含组）；返回 [{layer, depth, parent}]。 */
export function flattenLayers(psd) {
  const out = [];
  const walk = (layers, depth, parent) => {
    for (const l of layers || []) {
      out.push({ layer: l, depth, parent });
      if (l.children) walk(l.children, depth + 1, l);
    }
  };
  walk(psd.children, 0, null);
  return out;
}

export function findLayer(psd, name) {
  return flattenLayers(psd).find((x) => x.layer.name === name)?.layer || null;
}

export function textLayers(psd) {
  return flattenLayers(psd)
    .map((x) => x.layer)
    .filter((l) => l.text);
}

export function topLevelNames(psd) {
  return (psd.children || []).map((c) => c.name);
}

export const approx = (actual, expected, eps = 1e-6) => Math.abs(actual - expected) <= eps;
