/**
 * 图片解码：PNG (pngjs) / JPEG (jpeg-js) → RGBA PixelData。
 * 只支持 png / jpg / jpeg（webp/gif/tiff/psd 不在此列，遇到会明确报错）。
 */
import { PNG } from 'pngjs';
import jpeg from 'jpeg-js';

export class ImageDecodeError extends Error {
  constructor(message, details = {}) {
    super(message);
    this.name = 'ImageDecodeError';
    this.code = 'IMAGE_DECODE';
    Object.assign(this, details);
  }
}

export const IMAGE_EXTENSIONS = ['.png', '.jpg', '.jpeg'];
/** PhotoShop 的图源后缀全集（仅用于「按名匹配」时尝试；能解码的只有 IMAGE_EXTENSIONS 里的） */
export const KNOWN_IMAGE_SUFFIXES = ['.png', '.jpg', '.jpeg', '.jpe', '.jfif', '.webp', '.gif', '.bmp', '.tif', '.tiff', '.psd', '.psb'];

export function imageExtensionOf(name) {
  const m = /\.([a-z0-9]+)$/i.exec(String(name ?? ''));
  return m ? '.' + m[1].toLowerCase() : '';
}

export function isSupportedImageName(name) {
  return IMAGE_EXTENSIONS.includes(imageExtensionOf(name));
}

/** 从文件头魔数判断真实格式，避免只看扩展名被骗。 */
export function sniffImageFormat(buffer) {
  if (!buffer || buffer.length < 4) return null;
  if (buffer[0] === 0x89 && buffer[1] === 0x50 && buffer[2] === 0x4e && buffer[3] === 0x47) return 'png';
  if (buffer[0] === 0xff && buffer[1] === 0xd8 && buffer[2] === 0xff) return 'jpeg';
  if (buffer[0] === 0x47 && buffer[1] === 0x49 && buffer[2] === 0x46 && buffer[3] === 0x38) return 'gif';
  if (buffer[0] === 0x52 && buffer[1] === 0x49 && buffer[2] === 0x46 && buffer[3] === 0x46) return 'webp';
  if (buffer[0] === 0x42 && buffer[1] === 0x4d) return 'bmp';
  if (buffer[0] === 0x38 && buffer[1] === 0x42 && buffer[2] === 0x50 && buffer[3] === 0x53) return 'psd'; // 8BPS
  if (buffer[0] === 0x49 && buffer[1] === 0x49 && buffer[2] === 0x2a && buffer[3] === 0x00) return 'tiff';
  if (buffer[0] === 0x4d && buffer[1] === 0x4d && buffer[2] === 0x00 && buffer[3] === 0x2a) return 'tiff';
  return null;
}

/**
 * 解码 PNG/JPEG → `{width,height,data:Uint8ClampedArray RGBA}`（RGBA、行优先、非预乘，alpha 0-255）。
 * @param {Buffer|Uint8Array} buffer
 * @param {string} [name] 仅用于报错
 */
export function decodeImageBuffer(buffer, name = '') {
  const buf = Buffer.isBuffer(buffer) ? buffer : Buffer.from(buffer);
  if (!buf || buf.length === 0) throw new ImageDecodeError(`图片为空：${name || '(buffer)'}`);
  const magic = sniffImageFormat(buf);
  const ext = imageExtensionOf(name);
  let kind = magic;
  if (!kind) {
    if (ext === '.png') kind = 'png';
    else if (ext === '.jpg' || ext === '.jpeg' || ext === '.jpe' || ext === '.jfif') kind = 'jpeg';
  }
  if (kind === 'png') {
    let png;
    try {
      png = PNG.sync.read(buf);
    } catch (e) {
      throw new ImageDecodeError(`PNG 解码失败：${name || '(buffer)'}：${e.message}`);
    }
    if (!png || !png.width || !png.height || !png.data) throw new ImageDecodeError(`PNG 解码失败：${name || '(buffer)'}`);
    const data = new Uint8ClampedArray(png.width * png.height * 4);
    data.set(png.data);
    return { width: png.width, height: png.height, data, format: 'png' };
  }
  if (kind === 'jpeg') {
    let img;
    try {
      img = jpeg.decode(buf, { useTArray: true, formatAsRGBA: true, tolerantDecoding: true, maxMemoryUsageInMB: 1024 });
    } catch (e) {
      throw new ImageDecodeError(`JPEG 解码失败：${name || '(buffer)'}：${e.message}`);
    }
    if (!img || !img.width || !img.height || !img.data) throw new ImageDecodeError(`JPEG 解码失败：${name || '(buffer)'}`);
    const data = new Uint8ClampedArray(img.width * img.height * 4);
    data.set(img.data);
    return { width: img.width, height: img.height, data, format: 'jpeg' };
  }
  throw new ImageDecodeError(
    `不支持的图片格式${magic ? `（${magic}）` : ''}：${name || '(buffer)'}；目前仅支持 PNG / JPEG`
  );
}

/** 生成一张透明（或指定颜色）的画布，用于「无图/仅文字」模式。 */
export function makeBlankImage(width, height, rgba = [255, 255, 255, 255]) {
  const w = Math.max(1, Math.round(Number(width) || 0));
  const h = Math.max(1, Math.round(Number(height) || 0));
  const data = new Uint8ClampedArray(w * h * 4);
  for (let i = 0; i < w * h; i++) {
    data[i * 4] = rgba[0];
    data[i * 4 + 1] = rgba[1];
    data[i * 4 + 2] = rgba[2];
    data[i * 4 + 3] = rgba[3];
  }
  return { width: w, height: h, data, format: 'blank' };
}

/** 六位 hex → {r,g,b}；无效返回 null。支持 '#rrggbb' / 'rrggbb' / '#rgb'。 */
export function parseHexColor(input) {
  if (input === undefined || input === null) return null;
  let s = String(input).trim().replace(/^#/, '');
  if (/^[0-9a-fA-F]{3}$/.test(s)) s = s.split('').map((c) => c + c).join('');
  if (!/^[0-9a-fA-F]{6}$/.test(s)) return null;
  return {
    r: parseInt(s.substring(0, 2), 16),
    g: parseInt(s.substring(2, 4), 16),
    b: parseInt(s.substring(4, 6), 16),
  };
}
