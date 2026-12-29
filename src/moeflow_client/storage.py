"""文件区管理：`storage\\`（权威原图，**不可清**）vs `cache\\`（可 LRU 清）。

依据 `13-desktop/离线工作区与上传同步.md` §1.3：

    %LOCALAPPDATA%\\MoeFlow\\
    ├─ storage\\<sha256前2>\\<sha256>.<ext>     # 本地工作区的权威原图，永不被 LRU 清
    ├─ cache\\images\\<sha256前2>\\<sha256>.<ext>  # 在线项目的缓存图，LRU 可清
    ├─ projects\\<pid>\\...                      # 派生物（缩略图 / jobs / exports）
    └─ logs\\  backups\\

三条设计点：
1. **内容寻址**：同一页重复导入 / 多项目复用零拷贝；上传前可用 sha256 断言"传上去
   的就是本地这张"；`.mfp` 备份包天然去重。
2. **原图与缓存图分目录**：P0 只写 `storage\\`；`cache\\` 只在健康检查里确认存在，
   防止将来有人把权威原图塞进会被清理的目录。
3. `sha256` 一律按 64 位小写 hex 校验后才拼路径（防路径穿越）。
"""

from __future__ import annotations

import hashlib
import io
import os
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, UnidentifiedImageError

__all__ = [
    "MAX_IMAGE_BYTES",
    "ImageDecodeError",
    "ImageInfo",
    "ImageTooLargeError",
    "StorageManager",
    "inspect_image_bytes",
    "sanitize_filename",
]

# 图片格式 → 落盘扩展名 / MIME
FORMAT_EXT = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
    "BMP": ("bmp", "image/bmp"),
    "GIF": ("gif", "image/gif"),
    "TIFF": ("tif", "image/tiff"),
}
ALLOWED_SUFFIXES = frozenset({"png", "jpg", "jpeg", "jpe", "jfif", "webp", "bmp", "gif", "tif", "tiff"})
# 落盘扩展名 → MIME（读原图时用）
EXT_CONTENT_TYPE = {ext: content_type for ext, content_type in FORMAT_EXT.values()}

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ILLEGAL_FILENAME_CHARS = re.compile(r'[\x00-\x1f<>:"|?*]')


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# 单张图片上限：默认 64 MiB（P0 只在本地导入，不做服务端配额；配额闸门在上传时判）
MAX_IMAGE_BYTES = max(1, _env_int("MOEFLOW_MAX_IMAGE_MB", 64)) * 1024 * 1024
MAX_IMAGE_DIMENSION = 100_000


class ImageDecodeError(ValueError):
    """图片无法解码 / 格式不支持。"""


class ImageTooLargeError(ImageDecodeError):
    """图片体积或像素尺寸超上限。"""


@dataclass(frozen=True)
class ImageInfo:
    ext: str
    content_type: str
    width: int
    height: int
    size_bytes: int
    sha256: str


def inspect_image_bytes(data: bytes) -> ImageInfo:
    """用 Pillow 真解码校验图片，返回权威的扩展名 / 尺寸 / sha256。

    **以内容为准，不以文件名为准**（防"改名冒充"）；扩展名来自解码出的真实格式。
    """
    if not data:
        raise ImageDecodeError("空文件")
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageTooLargeError(f"文件 {len(data)} 字节超过上限 {MAX_IMAGE_BYTES} 字节")
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = (im.format or "").upper()
            width, height = im.size
            im.load()  # 真正解码一遍，截断/损坏文件在这里暴露
    except Image.DecompressionBombError as exc:  # pragma: no cover - 极端大图
        raise ImageTooLargeError(f"图片像素数超上限: {exc}") from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise ImageDecodeError(f"图片解码失败: {exc}") from exc

    if fmt not in FORMAT_EXT:
        raise ImageDecodeError(f"不支持的图片格式: {fmt or 'unknown'}")
    if width <= 0 or height <= 0:
        raise ImageDecodeError(f"非法图片尺寸: {width}x{height}")
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        raise ImageTooLargeError(f"图片尺寸 {width}x{height} 超过上限 {MAX_IMAGE_DIMENSION}")

    ext, content_type = FORMAT_EXT[fmt]
    return ImageInfo(
        ext=ext,
        content_type=content_type,
        width=width,
        height=height,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def sanitize_filename(name: str | None, *, fallback: str = "image") -> str:
    """取 basename、去掉路径分隔符与 Windows 非法字符，防路径穿越。"""
    raw = (name or "").replace("\\", "/").split("/")[-1]
    raw = _ILLEGAL_FILENAME_CHARS.sub("_", raw).strip().strip(".").strip()
    raw = raw[:180]
    if not raw:
        raw = fallback
    if raw.upper() in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"COM\d|LPT\d", raw.upper()):
        raw = f"_{raw}"
    return raw


def file_size_kb(size_bytes: int) -> int:
    """字节 → KB（向上取整，最小 1）——与服务端 `file.file_size_kb` 同口径。"""
    return max(1, -(-int(size_bytes) // 1024))


def _assert_sha(sha256: str) -> str:
    if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
        raise ValueError(f"非法 sha256: {sha256!r}")
    return sha256


def _assert_ext(ext: str) -> str:
    if not isinstance(ext, str) or not re.fullmatch(r"[a-z0-9]{1,8}", ext):
        raise ValueError(f"非法扩展名: {ext!r}")
    return ext


class StorageManager:
    """文件区布局：只负责"字节放哪里"，业务状态一律在 SQLite。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.storage_dir = self.root / "storage"
        self.cache_dir = self.root / "cache"
        self.cache_images_dir = self.cache_dir / "images"
        self.projects_dir = self.root / "projects"
        self.logs_dir = self.root / "logs"
        self.backups_dir = self.root / "backups"

    def ensure(self) -> None:
        for path in (
            self.root,
            self.storage_dir,
            self.cache_dir,
            self.cache_images_dir,
            self.projects_dir,
            self.logs_dir,
            self.backups_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    # -- 路径 --------------------------------------------------------------
    def rel_blob_path(self, sha256: str, ext: str, *, origin: str = "local") -> str:
        """相对工作区根目录的 POSIX 风格路径（与 db 视图 `file_blob` 一致）。"""
        sha = _assert_sha(sha256)
        suffix = _assert_ext(ext)
        stable = f"{sha[:2]}/{sha}.{suffix}"
        return f"storage/{stable}" if origin == "local" else f"cache/images/{stable}"

    def blob_path(self, sha256: str, ext: str, *, origin: str = "local") -> Path:
        rel = self.rel_blob_path(sha256, ext, origin=origin)
        path = (self.root / rel).resolve()
        root = self.root.resolve()
        if root not in path.parents:  # 双保险：绝不越出工作区
            raise ValueError(f"blob 路径越界: {path}")
        return path

    # -- 写入 / 读取 -------------------------------------------------------
    def put_image(self, data: bytes, sha256: str, ext: str) -> Path:
        """内容寻址落盘（原子写）；已存在且大小一致则直接复用（零拷贝）。"""
        sha = _assert_sha(sha256)
        if hashlib.sha256(data).hexdigest() != sha:  # pragma: no cover - 调用方已算过
            raise ValueError("sha256 与数据不一致，拒绝落盘")
        path = self.blob_path(sha, ext)
        if path.exists() and path.stat().st_size == len(data):
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return path

    def read_image(self, sha256: str, ext: str) -> bytes:
        return self.blob_path(sha256, ext).read_bytes()

    def has_image(self, sha256: str, ext: str) -> bool:
        return self.blob_path(sha256, ext).is_file()

    def remove_image(self, sha256: str, ext: str) -> bool:
        path = self.blob_path(sha256, ext)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True

    # -- 统计 --------------------------------------------------------------
    @staticmethod
    def _dir_stats(path: Path) -> dict[str, int]:
        files = 0
        total = 0
        if path.exists():
            for p in path.rglob("*"):
                if p.is_file() and not p.name.endswith(".tmp"):
                    files += 1
                    try:
                        total += p.stat().st_size
                    except OSError:  # pragma: no cover - 文件正在被删
                        continue
        return {"files": files, "bytes": total}

    def storage_stats(self) -> dict[str, int]:
        return self._dir_stats(self.storage_dir)

    def cache_stats(self) -> dict[str, int]:
        return self._dir_stats(self.cache_dir)