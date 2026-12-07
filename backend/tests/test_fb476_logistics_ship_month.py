"""发货时间和发货月份使用同一个北京时间口径，覆盖跨月和跨年项目。"""
import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import tempfile

from httpx import ASGITransport, AsyncClient

tmp = tempfile.TemporaryDirectory(prefix="shipment-month-")
os.environ["DATABASE_URL"] = os.getenv("SHIP_MONTH_TEST_DB") or f"sqlite+aiosqlite:///{tmp.name}/test.db"
os.environ["FILES_DIR"] = f"{tmp.name}/files"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models
from app.database import Base, SessionLocal, engine
from app.main import app
from app.seed import seed


async def main():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        await seed(db)
        for code, status, stamp in (
            ("2025-QA476-A", "shipped", "2026-10-31T16:00:00+00:00"),
            ("2026-QA476-B", "shipped", "2026-11-30T15:59:59+00:00"),
            ("2026-QA476-C", "shipped", "2026-11-30T16:00:00+00:00"),
            ("2026-QA476-D", "pending", None),
            ("2026-QA476-E", "shipped", None),
        ):
            p = models.Project(code=code, name="发货月份测试")
            db.add(p)
            await db.flush()
            db.add(models.Shipment(project_id=p.id, status=status,
                                   shipped_at=datetime.fromisoformat(stamp) if stamp else None))
        await db.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api") as c:
        login = await c.post("auth/login", json={"username": "admin", "password": "admin123"})
        login.raise_for_status()
        c.headers["Authorization"] = "Bearer " + login.json()["access_token"]

        async def board(**params):
            r = await c.get("logistics/board", params=params)
            r.raise_for_status()
            return {row["code"]: row for row in r.json() if "QA476" in row["code"]}

        nov = await board(year="2026", ship_status="已发货", ship_month="2026-11")
        assert list(nov) == ["2026-QA476-B", "2025-QA476-A"]
        stamp = datetime.fromisoformat(nov["2025-QA476-A"]["shipped_at"])
        assert stamp.utcoffset() is not None and stamp.astimezone(timezone.utc).hour == 16
        assert list(await board(ship_month="2026-12")) == ["2026-QA476-C"]
        assert not await board(ship_status="未发货", ship_month="2026-11")
        pending = await board(year="2026", ship_status="未发货")
        assert list(pending) == ["2026-QA476-D"] and pending["2026-QA476-D"]["shipped_at"] is None
        old = await board(year="2026", proj_status="已完成")
        assert set(old) == {"2026-QA476-B", "2026-QA476-C", "2026-QA476-E"}
        assert old["2026-QA476-E"]["shipped_at"] is None
        assert (await c.get("logistics/board", params={"ship_month": "2026-13"})).status_code == 422
    await engine.dispose()
    print("PASS #476", engine.dialect.name)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        tmp.cleanup()
