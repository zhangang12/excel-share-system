"""主入口"""
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select, text

from .config import settings
from .database import Base, engine, SessionLocal
from . import models  # noqa: F401
from .seed import seed
from .data_migration import run_all as run_data_migrations, ensure_schema_columns, ensure_indexes
from .routers import (
    auth_router, admin_router, projects_router, datasheets_router,
    excel_router, overview_router, field_perm_router, ws_router,
    attachments_router, messages_router, orders_router, sales_router,
    logistics_router, collab_router, downstream_router,
    aftersales_router, finance_router, feedback_router, reports_router,
    warehouse_router, export_router, user_feedback_router,
    produce_router, quality_router, leads_router, purchase_mgmt_router, oa_router,
    hr_router, management_todo_router, personal_todo_router, agent_router, desktop_router,
    speech_router, pipeline_router,
)
from .errors import register_exception_handlers
from .database import get_db
from .deps import require_admin_or_manager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("main")

# ===== 🆕 桌面客户端在线统计：进程内节流状态 =====
# device_id -> 上次写库的 monotonic 时间；60 秒内同设备重复请求直接跳过，
# 避免桌面客户端每个 API 请求都写一次库。多 worker 部署时每进程各自节流，足够用。
_desktop_last_write: dict[str, float] = {}
_DESKTOP_THROTTLE_SEC = 60.0


async def _upsert_desktop_client(device_id: str, version: str, username: str | None):
    """按 device_id upsert desktop_clients（统计中间件调用；独立会话，用完即关）。"""
    async with SessionLocal() as db:
        row = (await db.execute(
            select(models.DesktopClient).where(models.DesktopClient.device_id == device_id)
        )).scalar_one_or_none()
        now = datetime.now(timezone.utc)
        if row is None:
            db.add(models.DesktopClient(device_id=device_id, version=version,
                                        username=username, last_seen=now))
        else:
            row.version = version
            row.username = username
            row.last_seen = now
        await db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio
    from .overdue import overdue_scheduler
    # 🆕 生产用 --workers 4：4 个进程各自独立跑一遍启动流程。ensure_schema_columns 是
    # "先查列是否存在、不存在再 ALTER TABLE ADD COLUMN"，seed 是"先查角色/用户是否存在、
    # 不存在再 INSERT"——两者都不是原子操作。4 个 worker 几乎同时启动时会一起判定"不存在"，
    # 然后一起执行 ALTER/INSERT，后面几个必然撞上 DuplicateColumn/UniqueViolation 并抛出未捕获
    # 异常，导致该 worker 进程启动失败退出——外部表现就是 nginx 间歇性 502（只有落在挂掉的
    # worker 上的请求出错，其余 worker 正常，所以是部分请求偶发，不是整站瘫痪）。
    # 用 Postgres 会话级 advisory lock 把这段串行化：同一时刻只有一个 worker 在跑，
    # 其余 worker 排队等它跑完，等到自己时该加的列/该建的角色都已存在，直接跳过，无竞态。
    lock_conn = None
    if engine.dialect.name == "postgresql":
        lock_conn = await engine.connect()
        await lock_conn.execute(text("SELECT pg_advisory_lock(872193641)"))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await ensure_schema_columns(engine)  # 🆕 v3：给存量表补新增列（幂等）
        await ensure_indexes(engine)         # 🆕 给存量表补 index=True 却没建的索引（幂等）
        async with SessionLocal() as db:
            await seed(db)
            await run_data_migrations(db)
    finally:
        if lock_conn is not None:
            await lock_conn.execute(text("SELECT pg_advisory_unlock(872193641)"))
            await lock_conn.close()
    files_path = Path(settings.files_dir).resolve()
    log.info("启动完成 · DB=%s · 文件目录=%s (可写=%s)",
             settings.database_url.split("@")[-1], files_path,
             os.access(files_path, os.W_OK))
    task = asyncio.create_task(overdue_scheduler())  # 🆕 v3 M15 逾期每日提醒
    # 🆕 智能体每日简报：每天中国时间 8 点推「今天该管的 3 件事」
    #    收件人在 app_settings.agent_briefing_users，默认空 = 不推，不会一上线就全员轰炸
    from .agent.daily import briefing_scheduler
    task2 = asyncio.create_task(briefing_scheduler())
    yield
    task2.cancel()
    task.cancel()
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        version="2.0.0",
        description="类飞书多维表格的项目进度管理系统",
        lifespan=lifespan,
    )

    # 手机 APP 的来源。Capacitor 把前端包放在本地，页面 origin 是 localhost，
    # 而 API 在服务器上 —— 对浏览器来说这是跨域，不放行的话 APP 里每个接口都失败，
    # 而手机上你还看不到控制台里那行 CORS 报错，排查起来极慢。
    #   http://localhost   Android（capacitor.config.ts 里 androidScheme=http）
    #   https://localhost  服务器上了 HTTPS 后切回 Capacitor 默认 scheme 时用
    #   capacitor://localhost  iOS 默认 scheme，先放着，做 iOS 时不用再改后端
    _app_origins = ["http://localhost", "https://localhost", "capacitor://localhost"]

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", *_app_origins],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # 🆕 反馈#425：登录续期靠响应头下发新令牌，跨域（H5/桌面端）时浏览器默认不让 JS 读自定义响应头，必须显式暴露
        expose_headers=["X-PMS-Refresh-Token"],
    )

    register_exception_handlers(app)

    # ===== 🆕 桌面客户端在线统计中间件 =====
    # 桌面客户端（Electron）所有 API 请求带 X-PMS-Client: desktop/<version> 等统计头，
    # 这里 upsert 到 desktop_clients 表供管理页展示在线版本分布。
    # 节流/会话/异常处理见模块级 _desktop_last_write / _upsert_desktop_client；
    # 写库异常只记日志，绝不影响业务请求。
    # 注意：本中间件在 add_middleware(CORSMiddleware) 之后注册（执行顺序更靠外），
    #   不改动 CORS 配置本身；OPTIONS 预检 / 无统计头的请求直接放行。
    @app.middleware("http")
    async def desktop_client_stats(request: Request, call_next):
        client = request.headers.get("x-pms-client", "")
        if request.method == "OPTIONS" or not client.startswith("desktop/"):
            return await call_next(request)
        try:
            device_id = (request.headers.get("x-pms-device") or "").strip()
            if device_id:
                now = time.monotonic()
                if now - _desktop_last_write.get(device_id, 0.0) >= _DESKTOP_THROTTLE_SEC:
                    _desktop_last_write[device_id] = now  # 先占位再写库，防并发重复 upsert
                    await _upsert_desktop_client(
                        device_id=device_id,
                        version=client[len("desktop/"):].strip() or "unknown",
                        username=(request.headers.get("x-pms-user") or "").strip() or None,
                    )
        except Exception:
            log.exception("桌面客户端统计写入失败（不影响业务请求）")
        return await call_next(request)

    app.include_router(auth_router.router)
    app.include_router(admin_router.router)
    app.include_router(projects_router.router)
    app.include_router(datasheets_router.router)
    app.include_router(excel_router.router)
    app.include_router(overview_router.router)
    app.include_router(field_perm_router.router)
    app.include_router(ws_router.router)
    # 🆕 v3 增量路由
    app.include_router(attachments_router.router)
    app.include_router(messages_router.router)
    app.include_router(orders_router.router)
    app.include_router(sales_router.router)
    app.include_router(logistics_router.router)
    app.include_router(collab_router.router)
    app.include_router(downstream_router.router)
    app.include_router(aftersales_router.router)
    app.include_router(finance_router.router)
    app.include_router(feedback_router.router)
    app.include_router(reports_router.router)
    app.include_router(warehouse_router.router)
    app.include_router(export_router.router)
    app.include_router(user_feedback_router.router)  # 🆕 用户反馈小助手
    app.include_router(produce_router.router)  # 🆕 生产部分组派发（钣金组/装配组）
    app.include_router(quality_router.router)
    app.include_router(leads_router.router)    # 🆕 销售线索跟踪
    app.include_router(purchase_mgmt_router.router)  # 🆕 采购管理模块
    app.include_router(oa_router.router)
    app.include_router(hr_router.router)   # 🆕 人事部一期  # 🆕 OA 审批模块
    app.include_router(management_todo_router.router)  # 🆕 管理层待办
    app.include_router(personal_todo_router.router)    # 🆕 #363/#381/#382 个人待办
    app.include_router(agent_router.router)  # 🆕 Agent 助手（只读问数 POC，admin/manager）
    app.include_router(desktop_router.router)  # 🆕 桌面客户端在线统计（只读，admin/manager）
    app.include_router(speech_router.router)   # 🆕 云端语音识别（阿里云一句话识别，配置留空=关）
    app.include_router(pipeline_router.router)  # 🆕 单台机器输送线可视化看板（PC置顶/大屏/H5置顶）
    # 🆕 客户端故障上报：不挂鉴权——升级失败/启动崩溃都发生在登录之前，
    #    要认证就永远收不到。防滥用在 router 内部（kind 白名单 + 64KB 截断 + 每设备每天 20 条）
    app.include_router(desktop_router.report_router)

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "app": settings.app_name, "version": "2.0.0"}

    # 🆕 v3 M15：逾期扫描手动/cron 触发（管理层）
    @app.post("/api/internal/overdue-scan")
    async def overdue_scan_now(
        current=Depends(require_admin_or_manager),
        db=Depends(get_db),
    ):
        from .overdue import scan_overdue
        return await scan_overdue(db)

    # 🆕 尾款到期提醒手动/cron 触发（管理层）：到期前14天起，每条台账只提醒一次
    @app.post("/api/internal/balance-due-scan")
    async def balance_due_scan_now(
        current=Depends(require_admin_or_manager),
        db=Depends(get_db),
    ):
        from .overdue import scan_balance_due
        return await scan_balance_due(db)

    # 🆕 管理层待办逾期/待回复扫描手动/cron 触发（管理层）
    @app.post("/api/internal/management-todo-scan")
    async def management_todo_scan_now(
        current=Depends(require_admin_or_manager),
        db=Depends(get_db),
    ):
        from .overdue import scan_management_todos
        return await scan_management_todos(db)

    # 🆕 采购到期未到货扫描手动/cron 触发（管理层）：预计到货已过且未收货 → 每日提醒
    @app.post("/api/internal/po-arrival-scan")
    async def po_arrival_scan_now(
        current=Depends(require_admin_or_manager),
        db=Depends(get_db),
    ):
        from .overdue import scan_po_arrival_overdue
        return await scan_po_arrival_overdue(db)

    # ===== 演示模式：托管前端静态资源 =====
    static_path = Path(settings.static_dir).resolve()
    if static_path.exists():
        # /assets, /favicon 等
        assets = static_path / "assets"
        if assets.exists():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

        @app.get("/")
        async def index():
            return FileResponse(static_path / "index.html")

        # SPA fallback：其它非 API 路径都返回 index.html，让 vue-router 接管
        @app.get("/{full_path:path}")
        async def spa(full_path: str):
            # 跳过 api / ws / docs / openapi
            for prefix in ("api/", "ws/", "docs", "openapi.json", "redoc"):
                if full_path.startswith(prefix):
                    return JSONResponse({"detail": "not found"}, status_code=404)
            f = static_path / full_path
            if f.is_file():
                return FileResponse(f)
            # 否则回到 SPA 入口
            return FileResponse(static_path / "index.html")

    return app


app = create_app()
