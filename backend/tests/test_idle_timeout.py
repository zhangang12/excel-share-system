"""🆕 无操作自动退出个人配置接口测试：GET/PUT /api/auth/idle-timeout。
1. 未登录 401；
2. 未配置时默认返回 30 分钟；
3. 按账号独立保存（A 改 60、B 改 0 关闭，互不影响；已有 user_settings 其他 key 不受影响）；
4. 边界校验：-1 / 481 返回 422；0 / 1 / 480 返回 200；
5. 修改写入审计日志（action=set_idle_timeout）。
"""
import asyncio
import os
import sys
import tempfile

tmp = tempfile.mkdtemp(prefix="idletimeout")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp}/test.db"
os.environ["FILES_DIR"] = f"{tmp}/files"
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.getcwd())

from httpx import AsyncClient, ASGITransport
from sqlalchemy import select

from app.main import app
from app.database import engine, SessionLocal, Base
from app.seed import seed
from app.data_migration import run_all, ensure_schema_columns
from app import models

FAIL: list[str] = []


def chk(cond: bool, msg: str):
    if not cond:
        FAIL.append(msg)
        print("FAIL:", msg)


async def main():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await ensure_schema_columns(engine)
    async with SessionLocal() as db:
        await seed(db)
        await run_all(db)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        # 1. 未登录 401
        r = await c.get("/api/auth/idle-timeout")
        chk(r.status_code == 401, f"未登录 GET 401: {r.status_code}")
        r = await c.put("/api/auth/idle-timeout", json={"idle_logout_minutes": 15})
        chk(r.status_code == 401, f"未登录 PUT 401: {r.status_code}")

        # 登录 admin 与 manager
        tok_a = (await c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})).json()["access_token"]
        tok_m = (await c.post("/api/auth/login", json={"username": "manager", "password": "manager123"})).json()["access_token"]
        Ha = {"Authorization": f"Bearer {tok_a}"}
        Hm = {"Authorization": f"Bearer {tok_m}"}

        # 2. 默认 30 分钟
        r = await c.get("/api/auth/idle-timeout", headers=Ha)
        chk(r.status_code == 200 and r.json() == {"idle_logout_minutes": 30, "default_minutes": 30},
            f"默认 30 分钟: {r.status_code} {r.text}")

        # 写入一个无关的 user_settings key，验证保存 idle_logout_minutes 不会误删它
        async with SessionLocal() as db:
            u_admin = (await db.execute(select(models.User).where(models.User.username == "admin"))).scalar_one()
            db.add(models.UserSetting(user_id=u_admin.id, key="portal_tiles", value="[]"))
            await db.commit()

        # 3. 边界校验
        for bad in (-1, 481, 9999):
            r = await c.put("/api/auth/idle-timeout", headers=Ha, json={"idle_logout_minutes": bad})
            chk(r.status_code == 422, f"非法值 {bad} 应 422: {r.status_code}")

        for ok_v in (0, 1, 480, 60):
            r = await c.put("/api/auth/idle-timeout", headers=Ha, json={"idle_logout_minutes": ok_v})
            chk(r.status_code == 200 and r.json()["idle_logout_minutes"] == ok_v,
                f"合法值 {ok_v} 保存失败: {r.status_code} {r.text}")

        # 4. 账号隔离：admin=60，manager 改 0（关闭）互不影响
        r = await c.get("/api/auth/idle-timeout", headers=Hm)
        chk(r.json()["idle_logout_minutes"] == 30, f"manager 未改仍为默认 30: {r.json()}")
        r = await c.put("/api/auth/idle-timeout", headers=Hm, json={"idle_logout_minutes": 0})
        chk(r.status_code == 200 and r.json()["idle_logout_minutes"] == 0, f"manager 关闭: {r.text}")
        r = await c.get("/api/auth/idle-timeout", headers=Ha)
        chk(r.json()["idle_logout_minutes"] == 60, f"admin 仍为 60 不受影响: {r.json()}")

        # 5. 审计日志 + 保留已有 user_settings
        async with SessionLocal() as db:
            u_admin = (await db.execute(select(models.User).where(models.User.username == "admin"))).scalar_one()
            other = (await db.execute(select(models.UserSetting).where(
                models.UserSetting.user_id == u_admin.id,
                models.UserSetting.key == "portal_tiles",
            ))).scalar_one_or_none()
            chk(other is not None and other.value == "[]", f"其他 user_settings 保留: {other}")
            audits = (await db.execute(select(models.AuditLog).where(
                models.AuditLog.action == "set_idle_timeout",
            ))).scalars().all()
            chk(len(audits) >= 5, f"审计日志记录完整: {len(audits)}")

    await engine.dispose()
    if FAIL:
        print(f"\n{len(FAIL)} 项失败")
        sys.exit(1)
    print("PASSED")


asyncio.run(main())
