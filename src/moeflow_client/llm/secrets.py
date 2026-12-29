"""本地密钥存储：Windows **DPAPI** 加密，独立于 `config.toml` 正文，**只写不读**。

用户要求（2026-12-22 拍板 + 《调研-补充》§5）：API Key 输入后**无法再查看，只能覆盖**；
**不要写进 `config.toml` 正文**；并对落盘 key **加密**。结论（`llm-analyst` 本机实测）：
用 **Windows DPAPI**（`ctypes` 调 `crypt32.CryptProtectData/CryptUnprotectData`，零新依赖）。

落盘形态（`<data_dir>/secrets.json`，独立文件；导出/同步不带）：

    {
      "version": 2,
      "backend": "dpapi",
      "encrypted": true,
      "entries": {
        "profile:lp_...": {"api_key_enc": "dpapi:<base64>", "last4": "abcd", "updated_at": 0}
      }
    }

硬规则：
* `api_key_enc = "dpapi:<base64>"`；**不写明文**；`last4` 单独存（显示掩码无需解密）；
* 解密只在**发请求前**做（`read()`），明文不缓存到全局/日志/异常/API 响应；
* 解密失败（换用户/换机器/文件被改）→ **视为未配置 + 提示重填，不自动清**（保留 enc 供排查）；
* DPAPI 调用失败 / 非 Windows 且强制 dpapi → **报错，不降级明文**；
* 非 Windows（未来支持）→ 显式 `MOEFLOW_SECRET_STORE=file` 明文 + 0600 兜底（`encrypted=false`，
  health 里明示），默认在 Windows 上就是 dpapi；
* 允许读取旧版明文 entries / 旧 `[llm]` 内联 key 并在首次加载时**迁移为 DPAPI 密文**；
* 威胁边界：DPAPI 只防"文件被拷走/其他用户/备份外流"，**不防同用户恶意程序**
  （能调 `CryptUnprotectData` 的进程同样能解密）。

可替换接口：`SecretStore`（`read / describe / set / delete`）——换成 keyring 等只改
`create_secret_store()`，业务代码不动。
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from ..db import now_ms

__all__ = [
    "ENV_SECRET_STORE",
    "LEGACY_SECRET_REF",
    "PROFILE_SECRET_REF_PREFIX",
    "SECRETS_FILE_NAME",
    "DpapiSecretStore",
    "FileSecretStore",
    "SecretError",
    "SecretRead",
    "SecretStore",
    "SUPPORTED_BACKENDS",
    "create_secret_store",
    "mask_secret",
    "profile_secret_ref",
]

SECRETS_FILE_NAME = "secrets.json"
ENV_SECRET_STORE = "MOEFLOW_SECRET_STORE"
#: 老 `[llm]` 单配置的 key 条目（兼容 `/llm/config`；迁移时复制给第一个 profile）
LEGACY_SECRET_REF = "legacy"
#: profile 的 key 条目前缀：`profile:<lp_...>`
PROFILE_SECRET_REF_PREFIX = "profile:"
SUPPORTED_BACKENDS = ("dpapi", "file")
#: DPAPI 固定附加熵（弱绑定到本应用；非机密）
_DPAPI_ENTROPY = b"moeflow-client:llm-key:v1"
_DPAPI_PREFIX = "dpapi:"
_PLAIN_PREFIX = "plain:"


def profile_secret_ref(profile_id: str) -> str:
    """profile 的 key ref。"""
    return f"{PROFILE_SECRET_REF_PREFIX}{profile_id}"


def mask_secret(value: str | None, last4: str | None = None) -> str | None:
    """脱敏：只保留末 4 位（`…abcd`）；空值 → None。"""
    tail = (last4 or "").strip()
    if not tail and value:
        text = str(value)
        tail = text[-4:] if len(text) >= 4 else text[-1:]
    if not tail:
        return None
    return "…" + tail[-4:]


class SecretError(RuntimeError):
    """密钥存储读写 / 加解密失败（**绝不携带明文**）。"""


@dataclass(frozen=True)
class SecretRead:
    """一次读取的结果（`error` 非空时 `value=None`，且**不自动删除**存储条目）。"""

    value: str | None
    present: bool
    last4: str | None = None
    error: str | None = None  # decrypt_failed | unavailable | empty


class SecretStore(ABC):
    """密钥存储接口：`ref → 密文`；明文只在 `read()` 时短暂出现。"""

    backend: str = "abstract"
    encrypted: bool = False

    # -- 子类实现 ----------------------------------------------------------
    @abstractmethod
    def _load(self) -> dict[str, dict[str, str]]:
        """读 entries（归一化成 `{ref: {"api_key_enc","last4"}}`）。"""

    @abstractmethod
    def _save(self, entries: dict[str, dict[str, str]]) -> None:
        """原子写 entries（并收紧文件权限）。"""

    @abstractmethod
    def _protect(self, value: str) -> str:
        """明文 → `api_key_enc` 字符串（`dpapi:` / `plain:`）。"""

    @abstractmethod
    def _unprotect(self, encrypted: str) -> str:
        """`api_key_enc` → 明文；失败抛 `SecretError`（不丢信息）。"""

    # -- 对外接口 ----------------------------------------------------------
    def read(self, ref: str) -> SecretRead:
        """取明文（**只在发请求前调用**）；解密失败 → `value=None, present=True, error=...`。"""
        entries = self._load()
        entry = entries.get(ref)
        if entry is None:
            return SecretRead(None, False, None, None)
        last4 = entry.get("last4") or None
        encoded = entry.get("api_key_enc") or ""
        if not encoded:
            return SecretRead(None, True, last4, "empty")
        try:
            value = self._unprotect(encoded)
        except SecretError:
            return SecretRead(None, True, last4, "decrypt_failed")
        except Exception:  # noqa: BLE001 - 任何底层异常都按"解不开"处理，不外泄
            return SecretRead(None, True, last4, "decrypt_failed")
        if not value:
            return SecretRead(None, True, last4, "empty")
        return SecretRead(value, True, last4 or value[-4:], None)

    def get(self, ref: str) -> str | None:
        return self.read(ref).value

    def describe(self, ref: str) -> dict[str, object]:
        """安全描述（**不返回明文**）：`configured` 仅在能成功解密时为 True。

        说明：`last4` 来自单独存的 last4（显示掩码本身无需解密）；这里为如实反映
        "DPAPI 失败 → configured=false" 会做一次解密并立刻丢弃结果。
        """
        result = self.read(ref)
        return {
            "configured": result.value is not None,
            "stored": result.present,
            "last4": result.last4,
            "masked": mask_secret(None, result.last4),
            "error": result.error,
        }

    def preview(self, ref: str) -> str | None:
        """掩码预览：**只读 last4**，不触发解密。"""
        entry = self._load().get(ref)
        if entry is None:
            return None
        return mask_secret(None, entry.get("last4"))

    def has(self, ref: str) -> bool:
        """**可用**（能解密）即 True；解密失败按未配置处理。"""
        return self.read(ref).value is not None

    def set(self, ref: str, value: str) -> None:
        """写入/覆盖（加密后落盘）；加密失败抛 `SecretError`（**不降级明文**）。"""
        if not ref or not value:
            raise SecretError("密钥 ref / value 不能为空")
        text = str(value)
        encoded = self._protect(text)
        entries = self._load()
        entries[ref] = {
            "api_key_enc": encoded,
            "last4": text[-4:],
            "updated_at": str(now_ms()),
        }
        self._save(entries)

    def delete(self, ref: str) -> bool:
        entries = self._load()
        if ref not in entries:
            return False
        del entries[ref]
        self._save(entries)
        return True

    def __repr__(self) -> str:  # pragma: no cover - 防误打印明文
        return f"<{type(self).__name__} backend={self.backend} encrypted={self.encrypted}>"


# ---------------------------------------------------------------------------
# 文件读写（公共）
# ---------------------------------------------------------------------------
class _JsonSecretStore(SecretStore):
    """`<data_dir>/secrets.json` 读写 + 权限收紧（子类只需实现加解密）。"""

    def __init__(self, data_dir: str | Path, *, filename: str = SECRETS_FILE_NAME):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / filename
        self._lock = threading.RLock()

    # -- 文件 --------------------------------------------------------------
    def _read_document(self) -> dict[str, object]:
        if not self.path.is_file():
            return {}
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SecretError(f"密钥文件无法读取/解析: {self.path.name}") from exc
        if not isinstance(document, dict):
            raise SecretError(f"密钥文件格式非法: {self.path.name}")
        return document

    def _load(self) -> dict[str, dict[str, str]]:
        with self._lock:
            document = self._read_document()
            raw = document.get("entries") if isinstance(document.get("entries"), dict) else {}
            entries: dict[str, dict[str, str]] = {}
            for ref, value in raw.items():  # type: ignore[union-attr]
                if isinstance(value, str):
                    # v1 明文条目（或外部手写）→ 归一化成 "plain:" 编码，交给子类迁移/加密
                    encoded = _PLAIN_PREFIX + base64.b64encode(value.encode("utf-8")).decode("ascii")
                    entries[str(ref)] = {"api_key_enc": encoded, "last4": value[-4:]}
                elif isinstance(value, dict) and value.get("api_key_enc"):
                    entries[str(ref)] = {
                        "api_key_enc": str(value.get("api_key_enc")),
                        "last4": str(value.get("last4") or ""),
                        **(
                            {"updated_at": str(value.get("updated_at"))}
                            if value.get("updated_at") is not None
                            else {}
                        ),
                    }
            return entries

    def _save(self, entries: dict[str, dict[str, str]]) -> None:
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 2,
                "backend": self.backend,
                "encrypted": bool(self.encrypted),
                "updated_at": now_ms(),
                "entries": entries,
            }
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
            self._harden_permissions()

    def _harden_permissions(self) -> None:
        """尽力收紧文件权限：POSIX 0600；Windows 用 icacls 去掉继承（失败静默，DPAPI 已兜底）。"""
        try:
            if os.name == "nt":
                user = os.environ.get("USERNAME") or ""
                if user:
                    subprocess.run(
                        [
                            "icacls",
                            str(self.path),
                            "/inheritance:r",
                            "/grant:r",
                            f"{user}:F",
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        check=False,
                    )
            else:
                os.chmod(self.path, 0o600)
        except Exception:  # noqa: BLE001 - 权限收紧失败不影响功能（DPAPI 是主保护）
            pass


# ---------------------------------------------------------------------------
# Windows DPAPI 后端（ctypes；零新依赖）
# ---------------------------------------------------------------------------
def _dpapi_transform(data: bytes, *, protect: bool) -> bytes:
    """调 `CryptProtectData` / `CryptUnprotectData`；失败抛 `SecretError`（不含明文）。"""
    if os.name != "nt":  # pragma: no cover - 仅 Windows
        raise SecretError("Windows DPAPI 仅支持 Windows")
    import ctypes
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    def _make_blob(payload: bytes) -> tuple[_DataBlob, ctypes.Array]:
        buffer = ctypes.create_string_buffer(payload, len(payload))
        return _DataBlob(len(payload), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except OSError as exc:  # pragma: no cover - 系统异常
        raise SecretError("无法加载 crypt32.dll（DPAPI 不可用）") from exc

    _blob_ptr = ctypes.POINTER(_DataBlob)
    crypt32.CryptProtectData.argtypes = [
        _blob_ptr,
        wintypes.LPCWSTR,
        _blob_ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        _blob_ptr,
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        _blob_ptr,
        ctypes.POINTER(wintypes.LPWSTR),
        _blob_ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        _blob_ptr,
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    data_blob, data_buffer = _make_blob(data)
    entropy_blob, entropy_buffer = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DataBlob()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x1：不弹 UI（桌面无人值守）；不加 LOCAL_MACHINE（保持"当前用户+本机"）
    flags = 0x1
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(data_blob),
            "moeflow-client llm api key",
            ctypes.byref(entropy_blob),
            None,
            None,
            flags,
            ctypes.byref(out_blob),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(data_blob),
            None,
            ctypes.byref(entropy_blob),
            None,
            None,
            flags,
            ctypes.byref(out_blob),
        )
    # 保持 buffer 引用存活（防 GC）
    _ = (data_buffer, entropy_buffer)
    if not ok:
        error_code = ctypes.get_last_error()
        raise SecretError(
            f"DPAPI {'加密' if protect else '解密'}失败（WinError {error_code}）"
        )
    try:
        if not out_blob.pbData or not out_blob.cbData:
            raise SecretError("DPAPI 返回空结果")
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


class DpapiSecretStore(_JsonSecretStore):
    """Windows DPAPI 加密存储：`api_key_enc = "dpapi:<base64>"`。

    * `backend="dpapi"`, `encrypted=True`；
    * 读旧明文条目时**立即加密迁移**（写回文件），不保留明文；
    * 解密失败 → `read()` 返回 `error="decrypt_failed"`（不删除、不报 500）；
    * 加密失败 → `set()` 抛 `SecretError`（**绝不降级写明文**）。
    """

    backend = "dpapi"
    encrypted = True

    def __init__(self, data_dir: str | Path, *, filename: str = SECRETS_FILE_NAME):
        if os.name != "nt":  # pragma: no cover - 仅 Windows
            raise SecretError(
                "DPAPI 密钥后端仅支持 Windows；非 Windows 请显式设置 MOEFLOW_SECRET_STORE=file（明文 + 0600 兜底）"
            )
        super().__init__(data_dir, filename=filename)

    def _protect(self, value: str) -> str:
        encrypted = _dpapi_transform(value.encode("utf-8"), protect=True)
        return _DPAPI_PREFIX + base64.b64encode(encrypted).decode("ascii")

    def _unprotect(self, encrypted: str) -> str:
        if encrypted.startswith(_PLAIN_PREFIX):
            raise SecretError("旧明文条目尚未迁移（将由 _load 迁移为 DPAPI）")
        if not encrypted.startswith(_DPAPI_PREFIX):
            raise SecretError("不认识的密钥编码格式")
        try:
            raw = base64.b64decode(encrypted[len(_DPAPI_PREFIX) :], validate=True)
        except Exception as exc:  # noqa: BLE001
            raise SecretError("DPAPI 密文 base64 非法") from exc
        return _dpapi_transform(raw, protect=False).decode("utf-8")

    def _load(self) -> dict[str, dict[str, str]]:
        entries = super()._load()
        # 迁移：旧明文条目（`plain:`）→ DPAPI 密文并写回（失败则抛错，不降级明文）
        plain_refs = [
            ref for ref, entry in entries.items() if str(entry.get("api_key_enc", "")).startswith(_PLAIN_PREFIX)
        ]
        if plain_refs:
            with self._lock:
                for ref in plain_refs:
                    entry = entries[ref]
                    try:
                        value = base64.b64decode(
                            entry["api_key_enc"][len(_PLAIN_PREFIX) :], validate=True
                        ).decode("utf-8")
                    except Exception as exc:  # noqa: BLE001
                        raise SecretError("旧明文密钥条目无法解析") from exc
                    entries[ref] = {
                        "api_key_enc": self._protect(value),
                        "last4": value[-4:],
                        "updated_at": str(now_ms()),
                    }
                self._save(entries)
        return entries


# ---------------------------------------------------------------------------
# 明文文件后端（非 Windows / 显式兜底；`encrypted=false`）
# ---------------------------------------------------------------------------
class FileSecretStore(_JsonSecretStore):
    """非 Windows 兜底：`plain:<base64>` + 0600（`encrypted=false`；明示，不假装加密）。

    仅在非 Windows 默认 / `MOEFLOW_SECRET_STORE=file` 显式选择时使用；Windows 默认是 DPAPI。
    """

    backend = "file"
    encrypted = False

    def _protect(self, value: str) -> str:
        return _PLAIN_PREFIX + base64.b64encode(value.encode("utf-8")).decode("ascii")

    def _unprotect(self, encrypted: str) -> str:
        if not encrypted.startswith(_PLAIN_PREFIX):
            raise SecretError("file 后端的条目应以 plain: 开头")
        try:
            return base64.b64decode(encrypted[len(_PLAIN_PREFIX) :], validate=True).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise SecretError("密钥条目无法解码") from exc


def create_secret_store(
    data_dir: str | Path,
    *,
    backend: str | None = None,
    filename: str = SECRETS_FILE_NAME,
) -> SecretStore:
    """创建密钥存储后端。

    * 默认：Windows → `dpapi`（加密）；非 Windows → `file`（明文 + 0600 兜底，明示）；
    * `MOEFLOW_SECRET_STORE=file` 可显式指定明文兜底（测试/排障）；
    * 非 Windows 强制 `dpapi` → **报错，不降级明文**。
    """
    default_backend = "dpapi" if os.name == "nt" else "file"
    chosen = (backend or os.environ.get(ENV_SECRET_STORE) or default_backend).strip().lower()
    if chosen == "dpapi":
        return DpapiSecretStore(data_dir, filename=filename)
    if chosen == "file":
        return FileSecretStore(data_dir, filename=filename)
    raise SecretError(f"未知的密钥存储后端: {chosen!r}（可选: {', '.join(SUPPORTED_BACKENDS)}）")