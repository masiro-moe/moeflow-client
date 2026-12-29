/**
 * 图源匹配：PS-Script 的三种模式
 *  - auto / name : 按文件名（原名 → 兼容后缀 → 替换后缀），对应插件默认；
 *  - order       : 按顺序（第 k 个 label 文件 ↔ 排序后第 k 个图源），对应「按顺序匹配图片」；
 *  - imageSuffix : 替换图源后缀（如 .png），对应「替换图源后缀」。
 */
import fs from 'node:fs';
import path from 'node:path';
import { KNOWN_IMAGE_SUFFIXES, IMAGE_EXTENSIONS, imageExtensionOf, isSupportedImageName } from './image.mjs';

export function normalizeRelPath(p) {
  return String(p ?? '').replace(/\\/g, '/').replace(/^\.\//, '').replace(/\/{2,}/g, '/');
}

export function stripExt(name) {
  const s = normalizeRelPath(name);
  const idx = s.lastIndexOf('.');
  return idx > 0 ? s.slice(0, idx) : s;
}

export function normalizeImageSuffix(suffix) {
  let s = String(suffix ?? '').trim();
  if (s === '' || s.startsWith('.')) return s;
  return '.' + s;
}

/** 列出目录下所有可解码图片（递归），返回 `{rel, abs}`，按 rel 的 UTF-16 码点序排序（PS 用 Array.sort） */
export function listImagesInDirectory(dir) {
  const out = [];
  const root = path.resolve(dir);
  const walk = (cur) => {
    let entries;
    try {
      entries = fs.readdirSync(cur, { withFileTypes: true });
    } catch {
      return;
    }
    for (const ent of entries) {
      if (ent.name === '.' || ent.name === '..') continue;
      const full = path.join(cur, ent.name);
      if (ent.isDirectory()) {
        walk(full);
      } else if (ent.isFile() && isSupportedImageName(ent.name)) {
        out.push({ rel: normalizeRelPath(path.relative(root, full)), abs: full });
      }
    }
  };
  walk(root);
  out.sort((a, b) => (a.rel < b.rel ? -1 : a.rel > b.rel ? 1 : 0));
  return out;
}

function poolItemNames(pool) {
  return pool.map((p) => (typeof p === 'string' ? { rel: normalizeRelPath(p), abs: null } : p));
}

function findUnique(list, warnings, label) {
  if (list.length === 0) return null;
  if (list.length > 1) {
    warnings.push(`图源文件名有歧义（${label}）：${list.map((x) => x.rel).slice(0, 5).join(' / ')}；取排序第一个`);
  }
  return list[0];
}

/** 按文件名解析（名字/generic 后缀/替换后缀/case-insensitive）。 */
export function resolveByName(name, pool, { imageSuffix = '', warnings = [] } = {}) {
  const items = poolItemNames(pool);
  const nm = normalizeRelPath(name);
  const baseNameOf = (p) => p.slice(p.lastIndexOf('/') + 1);
  const targetBase = baseNameOf(nm);
  const targetDir = nm.includes('/') ? nm.slice(0, nm.lastIndexOf('/')) : '';
  const lower = (s) => s.toLowerCase();

  const steps = [];
  // 1) rel 完全一致
  steps.push(() => items.filter((p) => p.rel === nm));
  // 2) basename 完全一致（label 通常只写文件名）
  steps.push(() => items.filter((p) => baseNameOf(p.rel) === targetBase));
  // 3) pool 只有 basename（扁平池），label 带路径
  steps.push(() => items.filter((p) => p.rel === targetBase));
  // 4) rel 忽略大小写
  steps.push(() => items.filter((p) => lower(p.rel) === lower(nm)));
  steps.push(() => items.filter((p) => lower(baseNameOf(p.rel)) === lower(targetBase)));

  const base = stripExt(nm);
  const baseBase = baseNameOf(base);
  const dirPrefix = targetDir ? targetDir + '/' : '';
  // 5) PS resolveImageFileName：去掉原后缀，依次试已知图片后缀
  for (const suf of KNOWN_IMAGE_SUFFIXES) {
    const cand = base + suf; // 保留 label 的目录
    const candBase = baseBase + suf;
    steps.push(() => items.filter((p) => p.rel === cand || p.rel === candBase || baseNameOf(p.rel) === candBase));
  }
  // 6) 显式替换图源后缀
  if (imageSuffix) {
    const cand = base + imageSuffix;
    const candBase = baseBase + imageSuffix;
    steps.push(() => items.filter((p) => p.rel === cand || p.rel === candBase || baseNameOf(p.rel) === candBase));
  }
  for (const step of steps) {
    const f = findUnique(step(), warnings, nm);
    if (f) return f;
  }
  // 同目录 + 忽略大小写 + 替换后缀
  if (imageSuffix) {
    for (const suf of KNOWN_IMAGE_SUFFIXES) {
      const f = findUnique(
        items.filter((p) => lower(baseNameOf(p.rel)) === lower(baseBase + suf)),
        warnings,
        nm
      );
      if (f) return f;
    }
  }
  void dirPrefix;
  return null;
}

/**
 * 为一组 label 文件计算图源匹配。
 * @param {Array<{name:string}>} files 全部 label 文件（order 模式按此数组下标）
 * @param {Array<string|{rel:string,abs?:string}>} pool 排序后的图源池
 * @param {{match?:string, imageSuffix?:string}} options
 * @returns {{assignments:Array<{item:object|null, how:string}>, warnings:string[], autoOrdered:boolean}}
 */
export function computeImageAssignments(files, pool, options = {}) {
  const match = options.match || 'auto';
  const imageSuffix = normalizeImageSuffix(options.imageSuffix || '');
  const warnings = [];
  const items = poolItemNames(pool);
  let mode = match;
  if (!['auto', 'name', 'order'].includes(mode)) {
    warnings.push(`未知的图片匹配模式 ${JSON.stringify(match)}，已按 auto 处理`);
    mode = 'auto';
  }
  const assignments = files.map(() => ({ item: null, how: '' }));
  if (mode === 'order') {
    if (files.length > items.length) {
      warnings.push(`按顺序匹配：label 文件 ${files.length} 个，但图源只有 ${items.length} 个；多出的 ${files.length - items.length} 个将缺图`);
    }
    for (let i = 0; i < files.length; i++) {
      if (i < items.length) assignments[i] = { item: items[i], how: 'order' };
    }
    return { assignments, warnings, autoOrdered: false, mode };
  }
  let matched = 0;
  for (let i = 0; i < files.length; i++) {
    const hit = resolveByName(files[i].name, items, { imageSuffix, warnings });
    if (hit) {
      assignments[i] = { item: hit, how: 'name' };
      matched++;
    }
  }
  let autoOrdered = false;
  if (mode === 'auto' && matched === 0 && files.length > 0 && items.length > 0) {
    // 一条文件名都没对上：自动退回「按顺序」，并明确警告（PS 插件需要用户手动勾选，这里做成便利回退）
    autoOrdered = true;
    warnings.push(
      `按文件名未匹配到任何图源（共 ${files.length} 个 label 文件 / ${items.length} 张图）；已自动按顺序匹配，请核对是否对应正确（可用 match:'order' 显式指定或 selectedFiles 重选）`
    );
    for (let i = 0; i < files.length; i++) {
      if (i < items.length && !assignments[i].item) assignments[i] = { item: items[i], how: 'order-fallback' };
    }
  }
  return { assignments, warnings, autoOrdered, mode };
}

export { IMAGE_EXTENSIONS, imageExtensionOf };
