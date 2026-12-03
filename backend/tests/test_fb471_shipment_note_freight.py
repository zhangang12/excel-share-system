"""#471 发货备注与运费说明分别保存，已录零元和未录金额能区分。"""
import asyncio
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

tmp = TemporaryDirectory(prefix="fb471-")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp.name}/test.db"
os.environ["FILES_DIR"] = f"{tmp.name}/files"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from app import models
from app.auth import create_access_token
from app.database import Base, SessionLocal, engine
from app.main import app
from app.seed import seed


async def run():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        await seed(db)
        roles = {r.code: r.id for r in (await db.scalars(select(models.Role))).all()}
        writers = {}
        for role in ("logistics", "sales"):
            u = models.User(username=role, role_id=roles[role], password_hash="test")
            db.add(u)
            await db.flush()
            writers[role] = {"Authorization": "Bearer " + create_access_token(u.id)}
        project = models.Project(code="2026-471", name="物流验收")
        db.add(project)
        await db.flush()
        shipment = models.Shipment(project_id=project.id, status="shipped")
        db.add(shipment)
        await db.commit()
        path = f"/api/logistics/{shipment.id}"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers=writers["logistics"]) as client:
        async def board():
            response = await client.get("/api/logistics/board", params={"ship_status": "已发货"})
            assert response.status_code == 200
            return response.json()[0]

        row = await board()
        assert row["freight_cost"] is None and row["shipment_note"] is None
        freight = {"freight_cost": 0, "freight_payer": "到付", "freight_note": "承运商 A"}
        assert (await client.put(path + "/freight", json=freight)).status_code == 200
        note = {"shipment_note": " 联系收货人 "}
        assert (await client.put(path + "/note", json=note)).status_code == 200
        assert (await client.put(path + "/note", json={"shipment_note": "越权改写"},
                                 headers=writers["sales"])).status_code == 403
        row = await board()
        assert row["shipment_note"] == "联系收货人"
        assert all(row[field] == value for field, value in freight.items())
        freight.update(freight_cost=12.5, freight_payer="我方")
        assert (await client.put(path + "/freight", json=freight)).status_code == 200
        assert (await board())["shipment_note"] == "联系收货人"
        assert (await client.put(path + "/note", json={"shipment_note": ""})).status_code == 200
        row = await board()
        assert row["shipment_note"] is None
        assert all(row[field] == value for field, value in freight.items())
        assert (await client.put(path + "/freight", json={**freight, "freight_cost": -1})).status_code == 422
        assert (await board())["freight_cost"] == 12.5
        assert (await client.put(path + "/freight", json={**freight, "freight_cost": None})).status_code == 200
        assert (await board())["freight_cost"] is None
    await engine.dispose()
    print("PASS #471 已发货项目可维护备注、零运费单独存储、空值与正金额、拒绝越权和负金额")


if __name__ == "__main__":
    asyncio.run(run())
