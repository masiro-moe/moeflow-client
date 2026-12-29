import test from 'node:test';
import assert from 'node:assert/strict';
import { PNG } from 'pngjs';
import {
  decodeImageBuffer,
  sniffImageFormat,
  makeBlankImage,
  parseHexColor,
  imageExtensionOf,
  isSupportedImageName,
  ImageDecodeError,
  IMAGE_EXTENSIONS,
} from '../lib/image.mjs';
import { makePng, makeJpeg } from './helpers.mjs';

test('PNG 解码：RGBA 尺寸 / 颜色 / alpha 保留', () => {
  const png = new PNG({ width: 3, height: 2 });
  const px = [
    [255, 0, 0, 255],
    [0, 255, 0, 128],
    [0, 0, 255, 0],
    [10, 20, 30, 255],
    [40, 50, 60, 255],
    [70, 80, 90, 255],
  ];
  px.forEach((c, i) => png.data.set(c, i * 4));
  const buf = PNG.sync.write(png);
  const d = decodeImageBuffer(buf, 'x.png');
  assert.equal(d.width, 3);
  assert.equal(d.height, 2);
  assert.equal(d.format, 'png');
  assert.ok(d.data instanceof Uint8ClampedArray);
  assert.equal(d.data.length, 3 * 2 * 4);
  assert.deepEqual(Array.from(d.data.slice(0, 4)), [255, 0, 0, 255]);
  assert.deepEqual(Array.from(d.data.slice(4, 8)), [0, 255, 0, 128]); // alpha 不被预乘/改写
  assert.deepEqual(Array.from(d.data.slice(8, 12)), [0, 0, 255, 0]);
  assert.deepEqual(Array.from(d.data.slice(12, 16)), [10, 20, 30, 255]);
});

test('JPEG 解码：尺寸 / 近似颜色 / 不透明', () => {
  const buf = makeJpeg(32, 24);
  const d = decodeImageBuffer(buf, 'x.jpg');
  assert.equal(d.width, 32);
  assert.equal(d.height, 24);
  assert.equal(d.format, 'jpeg');
  assert.equal(d.data.length, 32 * 24 * 4);
  const o = (10 * 32 + 10) * 4;
  assert.ok(Math.abs(d.data[o] - 200) < 12);
  assert.ok(Math.abs(d.data[o + 1] - 120) < 12);
  assert.ok(Math.abs(d.data[o + 2] - 60) < 12);
  assert.equal(d.data[o + 3], 255);
});

test('按魔数（而非扩展名）判断格式：PNG 内容命名为 .jpg 也能解', () => {
  const buf = makePng(5, 5, [1, 2, 3, 255]);
  assert.equal(sniffImageFormat(buf), 'png');
  const d = decodeImageBuffer(buf, 'wrong.jpg');
  assert.equal(d.format, 'png');
  assert.deepEqual(Array.from(d.data.slice(0, 4)), [1, 2, 3, 255]);
  assert.throws(() => decodeImageBuffer(Buffer.from('not an image'), 'x.png'), ImageDecodeError);
  assert.throws(() => decodeImageBuffer(Buffer.from('GIF89a....'), 'x.gif'), /不支持的图片格式/);
  assert.throws(() => decodeImageBuffer(Buffer.alloc(0), 'x.png'), ImageDecodeError);
});

test('makeBlankImage：尺寸/纯色/最小 1px', () => {
  const img = makeBlankImage(4, 3, [10, 20, 30, 255]);
  assert.equal(img.width, 4);
  assert.equal(img.height, 3);
  assert.equal(img.data.length, 48);
  assert.deepEqual(Array.from(img.data.slice(0, 4)), [10, 20, 30, 255]);
  assert.equal(img.format, 'blank');
  const img2 = makeBlankImage(0, -3);
  assert.equal(img2.width, 1);
  assert.equal(img2.height, 1);
  assert.equal(img2.data[3], 255); // 默认白底
});

test('parseHexColor：#rrggbb / rrggbb / #rgb / 空白；非法 → null', () => {
  assert.deepEqual(parseHexColor('#FF8000'), { r: 255, g: 128, b: 0 });
  assert.deepEqual(parseHexColor('ff8000'), { r: 255, g: 128, b: 0 });
  assert.deepEqual(parseHexColor('  #fff  '), { r: 255, g: 255, b: 255 });
  assert.deepEqual(parseHexColor('#000'), { r: 0, g: 0, b: 0 });
  assert.equal(parseHexColor('#12345'), null);
  assert.equal(parseHexColor('#zzzzzz'), null);
  assert.equal(parseHexColor(''), null);
  assert.equal(parseHexColor(null), null);
});

test('扩展名工具', () => {
  assert.deepEqual(IMAGE_EXTENSIONS, ['.png', '.jpg', '.jpeg']);
  assert.equal(imageExtensionOf('a/b/0001.PNG'), '.png');
  assert.equal(imageExtensionOf('noext'), '');
  assert.equal(isSupportedImageName('0001.jpeg'), true);
  assert.equal(isSupportedImageName('0001.webp'), false);
  assert.equal(isSupportedImageName('0001.psd'), false);
});
