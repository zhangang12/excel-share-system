"""#475 设计任务按实际完成月份筛选，跨月、跨年保留，并服从原有岗位和负责人范围。"""
import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

tmp = TemporaryDirectory(prefix="design-completion-month-")
os.environ["DATABASE_URL"] = os.getenv("FB475_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp.name}/test.db"
os.environ["FILES_DIR"] = f"{tmp.name}/files"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models
from app.auth import create_access_token
from app.database import Base, engine, SessionLocal
from app.main import app
from app.seed import seed


async def main():
    suffix = uuid4().hex[:6]
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        await seed(db)
        admin = await db.scalar(select(models.User).where(models.User.username == "admin"))
        role = await db.scalar(select(models.Role).where(models.Role.code == "designer"))
        designers = [models.User(username=f"designer-{who}-{suffix}", password_hash="test",
                                 role_id=role.id, full_name=f"设计员{who}") for who in ("甲", "乙")]
        db.add_all(designers)
        await db.flush()
        first, second = [d.id for d in designers]
        cases = [
            # 编号年度、行名、状态、接单时间、实际完成日、负责人
            (2026, "跨月完成", "done", "2026-10-31", "2026-11-01", first),
            (2025, "跨年完成", "done", "2025-12-29", "2026-11-30", first),
            (2026, "下月完成", "done", "2026-11-09", "2026-12-01", first),
            (2026, "仍在制图", "in_progress", "2026-11-05", None, first),
            (2026, "缺完成日", "done", "2026-11-15", None, first),
            (2026, "同事完成", "done", "2026-11-02", "2026-11-03", second),
        ]
        ids = {}
        for i, (year, name, status, started, done, worker) in enumerate(cases):
            project = models.Project(code=f"{year}-475-{suffix}-{i}", name=name)
            db.add(project)
            await db.flush()
            row = models.DeptOrder(project_id=project.id, dept="design", status=status, worker_id=worker,
                                   start_date=started, done_date=done)
            db.add(row)
            await db.flush()
            ids[name] = row.id
        await db.commit()
        admin_id = admin.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def listed(who, **params):
            headers = {"Authorization": "Bearer " + create_access_token(who)}
            resp = await client.get("/api/orders", params={"dept": "design", **params}, headers=headers)
            resp.raise_for_status()
            seen = {order["id"] for order in resp.json()}
            return {name for name, oid in ids.items() if oid in seen}

        november = {"done_month": "2026-11"}
        assert await listed(admin_id, **november) == {"跨月完成", "跨年完成", "同事完成"}
        assert await listed(admin_id, worker_id=first, **november) == {"跨月完成", "跨年完成"}
        assert await listed(first, worker_id=second, **november) == {"跨月完成", "跨年完成"}
        assert await listed(admin_id, done_month="2026-12") == {"下月完成"}
        assert await listed(admin_id, year="2026", month="2026-11", worker_id=first) == {"下月完成", "仍在制图", "缺完成日"}
        assert "仍在制图" in await listed(first, year="2026")
    print("PASS #475", engine.dialect.name)


async def run():
    try:
        await main()
    finally:
        await engine.dispose()
        tmp.cleanup()


if __name__ == "__main__":
    asyncio.run(run())
