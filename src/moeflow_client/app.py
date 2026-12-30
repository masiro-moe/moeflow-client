"""FastAPI 应用工厂：本地工作区 API + 极简页面 + `/api` / `/storage` 反代。

    create_app(data_dir=..., local_token=None, server_url=..., ...) -> FastAPI

* `data_dir` 缺省取环境变量 `MOEFLOW_CLIENT_DATA_DIR`，再缺省
  `%LOCALAPPDATA%\\MoeFlow`（与离线工作区 §1.3 的布局同一根）。
* **不装 CORS 中间件**：页面从本地 FastAPI 加载，同源 → 零 CORS（决策 §L1.4）。
* 线上服务器地址来自 `config.toml` / 环境变量（见 `config.py`）；**未配置时
  `/api` 与 `/storage` 返回 501 `PROXY_OFFLINE`**，P0 的"全程离线可断言"保留。
"""

from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import APP_NAME, __version__
from .api import (
    automation,
    automation_whiten,
    boxes,
    client_data,
    detect,
    export_browser,
    exports,
    files,
    font_recognition,
    limits,
    llm,
    llm_profiles,
    local_ebooks,
    local_fonts,
    ocr,
    project_ops,
    proxy,
    server as server_api,
    term_library,
    translations,
    typeset_fonts,
    upload,
    v1compat,
    workspace,
)
from .automation.presets import FlowPresetStore
from .automation.step_configs import StepConfigStore
from .config import ServerConfig, resolve_server_config
from .db import SCHEMA_VERSION, Database, now_ms
from .detect.engine import ComicDetector
from .detect.settings import DetectSettingsStore
from .detect.tasks import DetectTaskManager
from .errors import ApiError, install_error_handlers
from .generative_settings import GenerativeSettingsStore
from .llm.profiles import ProfileStore
from .llm.secrets import create_secret_store
from .llm.service import LlmService
from .models import API_PREFIX, HealthResponse
from .ocr import get_engine as get_ocr_engine
from .ocr.settings import OcrSettingsStore
from .server_session import ServerSessionManager
from .storage import StorageManager
from .upload.manager import UploadManager
from .upload.manual_sync import ManualSyncManager
from .upload.online_workspace import OnlineOutboxWorker, OnlineProvider, router as online_workspace_router
from .upload.online_bridge import lookup_router as online_lookup_router, router as online_bridge_router
from .upload.online_actions import router as online_actions_router
from .upload.pull_sync import PullSyncManager, router as pull_sync_router
from .upload.throttle import configure_automation_throttle, get_automation_throttle

__all__ = ["Settings", "create_app", "default_data_dir", "resolve_settings"]

logger = logging.getLogger("moeflow_client")

STATIC_DIR = Path(__file__).with_name("static")
INDEX_HTML = STATIC_DIR / "index.html"
#: frontend-v2 build 的安装位置（由 `scripts/install_frontend_v2.py` 写入）
WEB_DIR = STATIC_DIR / "web"
WEB_INDEX = WEB_DIR / "index.html"
WEB_PREFIX = "/ui"
ENV_DATA_DIR = "MOEFLOW_CLIENT_DATA_DIR"
ENV_LOCAL_TOKEN = "MOEFLOW_LOCAL_TOKEN"

#: 客户端页面 HTML 文档的响应头。
#:
#: **Referrer-Policy: no-referrer** 是线上图片加载的硬要求：WebView 的 origin 是
#: `http://127.0.0.1:<port>`，在线项目的图片/头像等由线上接口返回**绝对 storage 地址**
#: （线上存储域名由服务器配置决定，客户端源码不写死）。若文档把本地 origin 作为
#: Referer 发出去，生产 Cloudflare 热链保护会直接返回 403（HTML），图片在 `<img>`
#: 里表现为裂图。
#: 只对客户端本地托管的 HTML 文档生效；网页版由线上 nginx 提供，不受影响。
#: `/storage` 反代也会剥掉 Referer/Origin（见 `api/proxy.py`），两层独立兜底。
HTML_DOCUMENT_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_path: Path
    local_token: str | None = None
    server: ServerConfig = field(default_factory=ServerConfig)


def default_data_dir() -> Path:
    """默认工作区根目录（离线工作区 §1.3）。"""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "MoeFlow"
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "moeflow"


def resolve_settings(
    data_dir: str | Path | None = None,
    local_token: str | None = None,
    *,
    server_url: str | None = None,
    server_token: str | None = None,
    server_api_prefix: str | None = None,
    server_timeout_s: float | str | None = None,
) -> Settings:
    if data_dir is None or str(data_dir).strip() == "":
        env_dir = os.environ.get(ENV_DATA_DIR, "").strip()
        root = Path(env_dir) if env_dir else default_data_dir()
    else:
        root = Path(data_dir)
    root = root.expanduser().resolve()
    if local_token is None:
        local_token = os.environ.get(ENV_LOCAL_TOKEN) or None
    server = resolve_server_config(
        root,
        url=server_url,
        token=server_token,
        api_prefix=server_api_prefix,
        timeout_s=server_timeout_s,
    )
    return Settings(data_dir=root, db_path=root / "app.db", local_token=local_token, server=server)


def create_app(
    *,
    data_dir: str | Path | None = None,
    local_token: str | None = None,
    title: str = APP_NAME,
    server_url: str | None = None,
    server_token: str | None = None,
    server_api_prefix: str | None = None,
    server_timeout_s: float | str | None = None,
    proxy_transport: httpx.AsyncBaseTransport | None = None,
    upload_transport: httpx.BaseTransport | None = None,
    server_transport: httpx.BaseTransport | None = None,
    llm_transport: httpx.AsyncBaseTransport | None = None,
    detect_model_path: str | Path | None = None,
    detect_workers: int = 1,
    auto_start_workers: bool = False,
) -> FastAPI:
    settings = resolve_settings(
        data_dir,
        local_token,
        server_url=server_url,
        server_token=server_token,
        server_api_prefix=server_api_prefix,
        server_timeout_s=server_timeout_s,
    )

    storage = StorageManager(settings.data_dir)
    storage.ensure()
    db = Database(settings.db_path)
    db.set_meta("workspace_root", str(settings.data_dir))
    db.set_meta("app_version", __version__)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("Moeflow 本地工作区就绪: %s", settings.data_dir)
        try:
            yield
        finally:
            client = getattr(app.state, "proxy_client", None)
            if client is not None:  # pragma: no cover - 关停路径
                await client.aclose()
            detect_tasks = getattr(app.state, "detect_tasks", None)
            if detect_tasks is not None:  # pragma: no cover - 关停路径
                detect_tasks.shutdown(wait=False)
            automation_mgr = getattr(app.state, "automation", None)
            if automation_mgr is not None:  # pragma: no cover - 关停路径
                automation_mgr.shutdown(wait=False)
                whiten_jobs = getattr(automation_mgr, "whiten_prepare_jobs", None)
                if whiten_jobs is not None:
                    whiten_jobs.shutdown(wait=False)
            manual_sync = getattr(app.state, "manual_sync", None)
            if manual_sync is not None:  # pragma: no cover - 关停路径
                manual_sync.stop(timeout=1.0)
            pull_sync_mgr = getattr(app.state, "pull_sync", None)
            if pull_sync_mgr is not None:  # pragma: no cover - 关停路径
                pull_sync_mgr.stop(timeout=1.5)
            online_outbox = getattr(app.state, "online_outbox", None)
            if online_outbox is not None:  # pragma: no cover - 关停路径
                online_outbox.stop(timeout=1.0)
            online_provider = getattr(app.state, "online_provider", None)
            if online_provider is not None:  # pragma: no cover - 关停路径
                online_provider.close()
            term_sync_worker = getattr(app.state, "term_sync_worker", None)
            if term_sync_worker is not None:  # pragma: no cover - 关停路径
                term_sync_worker.stop()
            if getattr(app.state, "online_throttle_owned", False):
                get_automation_throttle().stop(timeout=1.0)
            app.state.db.close()

    app = FastAPI(
        title=f"{title} · 本地工作区",
        version=__version__,
        description=(
            "P0 离线工作区 + P1 双通道：建项目 / 导入图片 / 画框 / 保存 / 重启仍在。\n\n"
            "`/local/v1/*` = 本地实现；`/api/*`、`/storage/*` = 反代线上（未配置时 501）。"
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.storage = storage
    app.state.local_token = settings.local_token
    app.state.server = settings.server
    # 流程预设（task-124）：`data_dir/flow_presets.json`（懒加载；首次访问 seed 默认预设；坏文件回退）
    app.state.flow_presets = FlowPresetStore(settings.data_dir)
    # 步骤配置（task-133）：`data_dir/step_configs.json`（每步多套 + 默认；首次访问 seed；坏文件回退）
    app.state.step_configs = StepConfigStore(settings.data_dir)
    # 反代用的 HTTP 客户端：**测试时注入 transport（mock 上游，零网络）**；
    # 真跑时 transport=None → httpx 用真实网络栈。
    # `trust_env=False`：反代只打配置里的那一个上游，不跟随系统代理环境变量
    # （代理环境变量在开发机/CI 上经常是坏的，会让"配置了服务器却连不上"变得难查）。
    app.state.proxy_transport = proxy_transport
    # task-46：术语同步复用上传通道的 transport（测试注入 mock 上游时同一份；真跑为 None）
    app.state.upload_transport = upload_transport
    app.state.proxy_client = httpx.AsyncClient(
        transport=proxy_transport,
        timeout=httpx.Timeout(settings.server.timeout_s),
        follow_redirects=False,
        trust_env=False,
    )
    # 上传编排：同样可注入 transport（测试里 = mock 服务端，零网络）
    app.state.upload_manager = UploadManager(
        db=db,
        storage=storage,
        data_dir=str(settings.data_dir),
        server=settings.server,
        transport=upload_transport,
    )
    # task-291：镜像后「手动修改即时上推」——outbox + 去抖 + 串行 worker（只对人工手动改动）
    app.state.manual_sync = ManualSyncManager(
        db=db,
        data_dir=str(settings.data_dir),
        server=settings.server,
        storage=storage,
        transport=upload_transport,
    )
    app.state.upload_manager.manual_sync = app.state.manual_sync
    # task-300：上传成功项目 = 本地项目列表可见（uploaded_local）+ 在线项目同一份（online_project_map/…）。
    # 建表（online_* 映射表 + project.uploaded_local 列，add-only）并回填历史成功上传的 journal（幂等，不抢映射）。
    try:
        from .upload.project_map import backfill_uploaded_projects  # noqa: PLC0415

        app.state.upload_backfill = backfill_uploaded_projects(db, settings.data_dir)
    except Exception:  # noqa: BLE001 - 回填失败不阻断启动
        logger.exception("task-300 启动回填上传项目映射失败（继续启动）")
    if auto_start_workers:
        app.state.manual_sync.start()
    # task-292：在线项目自动化产物 outbox（SQLite online_outbox + upload/throttle 限速上推）+ 限速配置
    configure_automation_throttle(data_dir=settings.data_dir)
    if auto_start_workers:
        app.state.online_provider = OnlineProvider(app=app, transport=upload_transport)
        app.state.online_outbox = OnlineOutboxWorker(db, provider=app.state.online_provider)
        app.state.online_outbox.recover_inflight()
        app.state.online_outbox.start()
        # task-46：术语库后台同步 worker（低频轮询 pending outbox；未登录/未绑定时空转不报错）
        try:
            from .terms.sync import TermSyncWorker  # noqa: PLC0415

            def _term_sync_client_factory():
                factory = getattr(app.state, "term_sync_client_factory", None)
                if callable(factory):
                    return factory()
                cfg = getattr(app.state, "server", None)
                if cfg is None or not getattr(cfg, "configured", False) or not getattr(cfg, "token", None):
                    return None
                from .upload.server import ServerClient  # noqa: PLC0415

                return ServerClient(cfg, transport=getattr(app.state, "upload_transport", None))

            app.state.term_sync_worker = TermSyncWorker(
                db,
                settings.data_dir,
                client_factory=_term_sync_client_factory,
                interval_s=3.0,
                # task-66：每 60s 拉一次线上术语修改（本地 clean 时覆盖；dirty/冲突不覆盖）
                pull_interval_s=60.0,
            )
            app.state.term_sync_worker.start()
        except Exception:  # noqa: BLE001 - worker 启动失败不影响主流程
            logger.exception("task-46 术语同步 worker 启动失败（可手动 POST /local/v1/terms/sync）")
    # task-293：本地镜像/自动化脏行桥接需要访问线上（即使后台 worker 未启动，也提供只读 provider 依赖）
    if getattr(app.state, "online_provider", None) is None:
        app.state.online_provider = OnlineProvider(app=app, transport=upload_transport)
    # -- P2 两条纯本地通道（与线上服务器无关）------------------------------
    # LLM（P0 模型商管理）：
    #   * Key → secrets.json（独立文件、只写不读、可替换 SecretStore / 预留 DPAPI）；
    #   * profiles → llm_profiles.json（多配置 / 别名 / 勾选模型 / 视觉标记）；
    #   * `[llm]` 段在 config.toml 里保留做兼容（老 `/llm/*` 接口与老测试）。
    #   `trust_env=False` + 独立 transport ⇒ 不经过 /api 反代，配置与 Key 不上传。
    app.state.secrets = create_secret_store(settings.data_dir)
    # 服务器账号会话（task-188）：登录 / 校验 / 退出；token 走同一套加密 SecretStore。
    # 登录成功后把最新 ServerConfig 同步给反代与上传管理器（不重启生效）。
    app.state.server_session = ServerSessionManager(
        data_dir=settings.data_dir,
        server=settings.server,
        secrets=app.state.secrets,
        transport=server_transport if server_transport is not None else upload_transport,
    )

    def _apply_server_config(cfg: ServerConfig) -> None:
        app.state.server = cfg
        upload_manager = getattr(app.state, "upload_manager", None)
        if upload_manager is not None:
            upload_manager.server = cfg
            manual_sync = getattr(app.state, "manual_sync", None)
            if manual_sync is not None:
                manual_sync.server = cfg
            pull_sync_mgr = getattr(app.state, "pull_sync", None)
            if pull_sync_mgr is not None:
                pull_sync_mgr.server = cfg

    app.state.server_session.on_change = _apply_server_config
    _apply_server_config(app.state.server_session.config())
    # task-296：双向实时同步 —— 下行 pull daemon（mirrored 绑定项目：线上修改向本地覆盖，LWW）
    # 必须在 _apply_server_config 之后创建并启动：server 配置含登录会话 token（否则首轮 401 并被退避）。
    app.state.pull_sync = PullSyncManager(db=db, data_dir=str(settings.data_dir), server=app.state.server, transport=upload_transport)
    if auto_start_workers:
        app.state.pull_sync.start()

    app.state.llm_profiles = ProfileStore(settings.data_dir, app.state.secrets)
    app.state.llm = LlmService(
        settings.data_dir,
        transport=llm_transport,
        secrets=app.state.secrets,
        profiles=app.state.llm_profiles,
        db=db,
    )
    # 框选：onnxruntime CPU；模型缺失/缺依赖时如实不可用，不影响客户端启动
    # task-135：框选设置（设备 / CPU 线程 / 并发路数）→ 启动时应用到 detector / task manager
    app.state.detect_settings = DetectSettingsStore(settings.data_dir)
    detect_cfg = app.state.detect_settings.get()
    app.state.detector = ComicDetector(detect_model_path)
    app.state.detector.apply_settings(
        device=detect_cfg["device"],
        threads=detect_cfg["cpu_threads"],
        score_threshold=detect_cfg["score_threshold"],
    )
    app.state.detect_tasks = DetectTaskManager(
        max_workers=detect_workers, concurrency=detect_cfg["concurrency"]
    )
    # 本地 OCR（task-216）：PP-OCRv6 medium（det+rec），CPU 全核 / DirectML 两种模式。
    # 惰性加载：这里只读设置并 apply，不建会话；模型缺失/缺依赖 → available=false 如实报告。
    app.state.ocr_settings = OcrSettingsStore(settings.data_dir)
    ocr_cfg = app.state.ocr_settings.get()
    app.state.ocr_engine = get_ocr_engine()
    app.state.ocr_engine.apply_settings(
        device=ocr_cfg["device"],
        hybrid_ratio=ocr_cfg.get("hybrid_ratio", 3.5),
        threads=ocr_cfg["cpu_threads"],
        filter_ruby=bool(ocr_cfg.get("filter_ruby", True)),
        parallel_workers=ocr_cfg.get("parallel_workers"),
        cpu_reserved_p_cores=ocr_cfg.get("cpu_reserved_p_cores", 0),
        allow_e_cores=bool(ocr_cfg.get("allow_e_cores", False)),
        # task-73：NPU 开关持久化 → 启动时应用（关闭后重启仍不启用 NPU 池）；npu_weight/ratio_source 一并恢复
        npu_enabled=bool(ocr_cfg.get("npu_enabled", True)),
        npu_weight=float(ocr_cfg.get("npu_weight", 2.0)),
        ratio_source=str(ocr_cfg.get("ratio_source", "default")),
    )
    # R31：生成式修图算力设置（设备 / CPU 线程数）→ `data_dir/generative_settings.json`。
    # 惰性加载：这里只初始化存储，不建 LaMa 会话；生成时由 whiten_generative 读取/应用。
    app.state.generative_settings = GenerativeSettingsStore(settings.data_dir)
    # 自动化流水线（task-118）：内存 run 注册表 + 单工作线程；复用 detector / llm / storage / db
    app.state.automation = automation.AutomationManager(
        db=db,
        storage=storage,
        llm=app.state.llm,
        detector=app.state.detector,
    )

    install_error_handlers(app)

    # -- 本地 token（离线工作区 §7.1 的 `X-MoeFlow-Local`）------------------
    @app.middleware("http")
    async def _local_token_guard(request: Request, call_next):
        token: str | None = app.state.local_token
        if not token or not request.url.path.startswith(API_PREFIX):
            return await call_next(request)
        supplied = request.headers.get("X-MoeFlow-Local") or request.cookies.get("moeflow_local")
        if not supplied:
            return JSONResponse(
                status_code=401,
                content={
                    "code": "LOCAL_TOKEN_MISSING",
                    "message": "缺少本地令牌：请在请求头带 X-MoeFlow-Local（P0 默认不启用，仅 API 直连时用）",
                },
            )
        if not hmac.compare_digest(supplied, token):
            return JSONResponse(
                status_code=403,
                content={"code": "LOCAL_TOKEN_INVALID", "message": "本地令牌不匹配"},
            )
        return await call_next(request)

    # -- 路由 --------------------------------------------------------------
    app.include_router(workspace.router, prefix=API_PREFIX)
    app.include_router(files.router, prefix=API_PREFIX)
    # Round24：本地数据目录可修改（`/local/v1/client/data-directory`，指针在包根；启动迁移见 __main__）
    app.include_router(client_data.router, prefix=API_PREFIX)
    app.include_router(boxes.router, prefix=API_PREFIX)
    app.include_router(translations.router, prefix=API_PREFIX)
    app.include_router(upload.router, prefix=API_PREFIX)
    # 服务器账号会话（task-188）：`/local/v1/server/session|login|logout|captcha|destinations`
    app.include_router(server_api.router, prefix=API_PREFIX)
    app.include_router(llm.router, prefix=API_PREFIX)
    # P0 模型商管理：/llm/providers|profiles|models（Key 只写不读；配置只存本地）
    app.include_router(llm_profiles.router, prefix=API_PREFIX)
    app.include_router(detect.router, prefix=API_PREFIX)
    # 本地文字识别（task-216）：`GET /local/v1/ocr/health|settings`、`PUT /local/v1/ocr/settings`
    app.include_router(ocr.router, prefix=API_PREFIX)
    # 字体识别（task-255）：`/local/v1/fonts/recognize`（原文 + 框选画面 → Gakusan / Gakusan Kana 候选）
    app.include_router(font_recognition.router, prefix=API_PREFIX)
    # 客户端本地字库管理（task-164；`/teams/local-team/fonts|font-schemes`、`/client/font-directory`）
    # 注册在 v1compat 之前（原 v1compat 的字体空 stub 已移除）
    app.include_router(local_fonts.router, prefix=API_PREFIX)
    # 客户端本地 EPUB/PDF 导入（task-190；`/teams/local-team/ebooks/inspect|{token}:import|{token}`）
    # 与线上 ebook 端点同契约（根路径 /local/v1）；注册在 v1compat 之前
    app.include_router(local_ebooks.router, prefix=API_PREFIX)
    # task-247：本地项目维护（清空标注/译文/字体配置/原文 + 删除项目；路径与 v1compat 同根）
    app.include_router(project_ops.router, prefix=API_PREFIX)
    # 与线上 `/v1` 同构的本地端点（CLIENT_MODE 主界面直接消费；路径逐段同构）
    app.include_router(v1compat.router, prefix=API_PREFIX)
    # 本地导出 + 导出原文（task-85；`/projects/{pid}/outputs` 与 `/exports/{oid}/{name}`）
    app.include_router(exports.router, prefix=API_PREFIX)
    # 导出浏览后端（task-313）：涂白预计算缓存/status/overlay/clear（`/export-browser/whiten/...`）
    app.include_router(export_browser.router, prefix=API_PREFIX)
    # 本地单项目限额（task-92；`GET/PUT /limits` → config.toml 的 `[limits]` 段）
    app.include_router(limits.router, prefix=API_PREFIX)
    # 本地自动化流水线（task-118；`/automation/options|runs`）
    app.include_router(automation.router, prefix=API_PREFIX)
    # 自动化涂白/生成式准备（`/automation/whiten/page|prepare|prepare/jobs/...`）
    app.include_router(automation_whiten.router, prefix=API_PREFIX)
    # 嵌字字体数据集（task-151；`/projects/{pid}/typeset-fonts` GET/PUT，与 web `/v1` 同契约）
    app.include_router(typeset_fonts.router, prefix=API_PREFIX)
    # 本地术语库（task-46）：A/B/C 镜像线上 v1 + D 候选 + 同步/上下文/映射/冲突
    app.include_router(term_library.router, prefix=API_PREFIX)
    # task-292：在线项目自动化产物 outbox（/local/v1/online/...）
    app.include_router(online_workspace_router, prefix=API_PREFIX)
    # task-293：在线项目本地镜像 + 本地自动化脏行 → 在线限速 outbox 桥接（/local/v1/online/...）
    app.include_router(online_bridge_router, prefix=API_PREFIX)
    app.include_router(online_actions_router, prefix=API_PREFIX)
    app.include_router(pull_sync_router, prefix=API_PREFIX)
    app.include_router(online_lookup_router, prefix=API_PREFIX)
    app.include_router(proxy.router)

    def _local_llm_profiles_summary() -> dict:
        """健康检查里的 profile 摘要（**不触发迁移**；未访问过 profiles 时 total=0）。

        只输出计数/位置；**绝不包含 Key 或明文配置**。
        """
        try:
            profiles = app.state.llm_profiles
            if not profiles.path.is_file():
                info: dict[str, object] = {
                    "total": 0,
                    "checked_models": 0,
                    "store": "llm_profiles.json",
                    "migrated_from": None,
                }
            else:
                info = profiles.summary()
            return {
                "profiles": info,
                "key_store": getattr(app.state.secrets, "backend", "unknown"),
                "key_encrypted": bool(getattr(app.state.secrets, "encrypted", False)),
            }
        except Exception:  # noqa: BLE001 - health 永不因摘要失败
            return {"profiles": {"total": 0}, "key_store": "unknown", "key_encrypted": False}

    @app.get(f"{API_PREFIX}/health", response_model=HealthResponse, tags=["health"])
    def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            app=APP_NAME,
            version=__version__,
            schema_version=db.schema_version,
            offline=not app.state.server.configured,
            data_dir=str(settings.data_dir),
            db_path=str(settings.db_path),
            storage_dir=str(storage.storage_dir),
            cache_dir=str(storage.cache_dir),
            counts=db.stats(),
            storage=storage.storage_stats(),
            cache=storage.cache_stats(),
            server=app.state.server.safe_summary(),
            frontend={
                "p0_index": INDEX_HTML.is_file(),
                "frontend_v2_installed": WEB_INDEX.is_file(),
                "frontend_v2_path": WEB_PREFIX if WEB_INDEX.is_file() else None,
            },
            local={
                # 前端用 `local.llm` / `local.detect` 判断"这是桌面客户端"并显示本地页
                "llm": {
                    **app.state.llm.config.safe_dict(),
                    **_local_llm_profiles_summary(),
                },
                "detect": {
                    key: value
                    for key, value in app.state.detector.describe().items()
                    if key in {"available", "model_present", "onnxruntime", "threads", "model_path"}
                },
            },
            pid=os.getpid(),
            time=now_ms(),
        )

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        if not INDEX_HTML.is_file():  # pragma: no cover - 打包缺文件才会发生
            raise ApiError(500, "INDEX_MISSING", f"前端页面缺失: {INDEX_HTML}")
        return FileResponse(
            INDEX_HTML,
            media_type="text/html; charset=utf-8",
            headers=dict(HTML_DOCUMENT_HEADERS),
        )

    # -- frontend-v2（可选安装）：`/ui/…` 由本地 FastAPI 托管 --------------
    #
    # ⚠ build 产物里除了 index.html 的 `/ui/…`，还有**根绝对** `/assets/…`：
    #   * `__vite__mapDeps` 预加载（i18n chunk / css）；
    #   * 散落在业务代码里的图片（`/assets/default-user-avatar-….jpg` 等）。
    # Vite 的 base 是 `/`，而我们不方便改 frontend-v2（硬约束），所以**同一份
    # 文件同时挂在 `/ui/assets` 和根 `/assets`** —— 不用改产物、也不会白屏。
    if (WEB_DIR / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=str(WEB_DIR / "assets")), name="web-assets")
    if (WEB_DIR / "static").is_dir():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="web-static")

    @app.get("/moeflow-runtime-config.json", include_in_schema=False)
    def runtime_config() -> JSONResponse:
        """给 frontend-v2 的运行时配置（它按根绝对路径取这个文件）。

        `baseURL` 固定 `/api/`：桌面端只有一个 origin，线上接口一律走本地反代，
        这样前端代码里不会出现任何写死的域名（`client技术路线 §2.2.1`）。
        """
        return JSONResponse(
            content={
                "baseURL": "/api/",
                "moeflowCompanion": {"gradioUrl": None},
                # 桌面客户端标记（网页版没有 `/local/v1`，这个文件也不存在）：
                # 前端据此显示"本地 LLM 设置 / CPU 框选"页，网页版永不显示。
                "client": {
                    "localV1": API_PREFIX,
                    "name": APP_NAME,
                    "version": __version__,
                },
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get(WEB_PREFIX, include_in_schema=False)
    def web_root() -> RedirectResponse:
        return RedirectResponse(f"{WEB_PREFIX}/", status_code=307)

    @app.get(f"{WEB_PREFIX}/{{rest:path}}", include_in_schema=False)
    def web_static(rest: str) -> FileResponse:
        """托管 build 产物；SPA 深链接回落到 index.html（浏览器刷新不 404）。"""
        if not WEB_INDEX.is_file():
            raise ApiError(
                503,
                "FRONTEND_V2_NOT_INSTALLED",
                "frontend-v2 未安装；运行 scripts/install_frontend_v2.py 后重启客户端",
                path=f"{WEB_PREFIX}/{rest}",
            )
        web_root_dir = WEB_DIR.resolve()
        candidate = (WEB_DIR / rest).resolve()
        if web_root_dir in candidate.parents and candidate.is_file():
            # 客户端托管的 HTML 文档（index.html 等）同样禁用 Referer；JS/CSS/图片等
            # 静态资源保持原样（不需要改它们的 Referrer-Policy）。
            if candidate.suffix.lower() in {".html", ".htm"}:
                return FileResponse(
                    candidate,
                    media_type="text/html; charset=utf-8",
                    headers=dict(HTML_DOCUMENT_HEADERS),
                )
            media_type = None  # 交给 FileResponse 按扩展名推断
            return FileResponse(candidate, media_type=media_type)
        # 带扩展名的资源（assets/…、static/…）缺失时必须 404：
        # 回落 index.html 会让"少了一个 chunk"变成"200 但内容是 HTML"的静默坏数据
        if rest.startswith(("assets/", "static/")) or "." in Path(rest).name:
            raise ApiError(
                404,
                "WEB_ASSET_NOT_FOUND",
                f"frontend-v2 静态资源不存在: {rest}（build 可能已更新，重跑安装脚本）",
                path=f"{WEB_PREFIX}/{rest}",
            )
        return FileResponse(
            WEB_INDEX,
            media_type="text/html; charset=utf-8",
            headers=dict(HTML_DOCUMENT_HEADERS),
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    logger.debug("FastAPI app 构建完成 (schema v%s, db=%s)", SCHEMA_VERSION, settings.db_path)
    return app
