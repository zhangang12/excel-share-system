"""#477–479 外协资料随电工任务转交，访问范围与工作台列表一致。"""
import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

tmp = TemporaryDirectory(prefix="electric-files-")
os.environ["DATABASE_URL"] = os.getenv("FB479_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp.name}/test.db"
os.environ["FILES_DIR"] = f"{tmp.name}/files"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models
from app.auth import create_access_token
from app.database import Base, SessionLocal, engine
from app.dept_config import OUTSOURCE_WORKERS
from app.main import app
from app.seed import seed


async def main():
    prefix = f"test479-{uuid4().hex[:7]}"
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        await seed(db)
        roles = {r.code: r.id for r in await db.scalars(select(models.Role))}
        admin = await db.scalar(select(models.User).where(models.User.username == "admin"))
        users = {"admin": admin.id}
        for name, role in [("lead", "electric_lead"), ("external", "electrician"),
                           ("internal", "electrician"), ("sales", "sales")]:
            user = models.User(username=f"{prefix}-{name}", password_hash="test", role_id=roles[role])
            db.add(user)
            await db.flush()
            users[name] = user.id
        OUTSOURCE_WORKERS["electric"] = [f"{prefix}-external"]
        orders = {}
        for name, state in [("外协", "in_progress"), ("厂内", "assigned"), ("作废", "voided"),
                            ("已完成", "done"), ("待分派", "pending_assign"), ("待接单", "assigned"),
                            ("已删除", "assigned"), ("调货", "assigned"), ("跨部门", "assigned")]:
            project = models.Project(code=f"{prefix}-{name}", name=name, is_deleted=name == "已删除")
            db.add(project)
            await db.flush()
            if name == "调货":
                db.add(models.SalesLedger(project_id=project.id, order_type="调货订单"))
            worker = users["internal"] if name == "厂内" else users["external"]
            order = models.DeptOrder(dept="design" if name == "跨部门" else "electric", status=state,
                                     worker_id=None if name == "待分派" else worker, project_id=project.id)
            db.add(order)
            await db.flush()
            orders[name] = order
        await db.commit()

    headers = {name: {"Authorization": "Bearer " + create_access_token(uid)} for name, uid in users.items()}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/") as c:
        async def upload(who, name, raw=b"file"):
            return await c.post("attachments", headers=headers[who], files={"file": ("外协资料.pdf", raw)},
                                data={"biz_type": "electric_outsource", "biz_id": orders[name].id,
                                      "project_id": orders["厂内"].project_id, "kind": "circuit"})

        async def listed(who):
            response = await c.get("orders", headers=headers[who], params={"dept": "electric", "limit": 500})
            response.raise_for_status()
            return {row["id"]: row for row in response.json()}

        lead = headers["lead"]
        opts = (await c.get("orders/options?dept=electric", headers=lead)).json()
        assert [u["id"] for u in opts["outsource_workers"]] == [users["external"]]
        for name in ["厂内", "待分派", "作废", "已删除", "调货", "跨部门"]:
            assert (await upload("admin", name)).status_code in (404, 409), name
        for who in ["sales", "internal", "external"]:
            assert (await upload(who, "外协")).status_code == 403
        assert (await upload("lead", "外协", b"")).status_code == 400
        for name in ["待接单", "已完成"]:
            (await upload("admin", name)).raise_for_status()
        order = orders["外协"]
        result = await upload("lead", "外协")
        result.raise_for_status()
        file = result.json()
        assert file["project_id"] == order.project_id and file["kind"] is None
        row = (await listed("lead"))[order.id]
        assert row["status"] == "in_progress" and row["outsource_files"] == [file]
        assert not row["has_circuit"] and not row["start_files"] and not row["output_files"]
        assert not row["input_files"]
        att = f"attachments/{file['id']}"
        assert (await c.get("attachments?biz_type=electric_outsource", headers=lead)).status_code == 400

        async def check_read(who):
            visible = order.id in await listed(who)
            params = {"biz_type": "electric_outsource", "biz_id": order.id}
            h = headers[who]
            listing = await c.get("attachments", params=params, headers=h)
            download = await c.get(f"{att}/download", headers=h)
            package = await c.post("attachments/package", headers=h, json={"attachment_ids": [file["id"]]})
            assert all(response.is_success == visible for response in (listing, download, package)), who
            if visible:
                assert download.content == b"file" and listing.json() == [file]

        for who in ["external", "internal", "lead", "admin"]:
            await check_read(who)
        assert (await c.get(f"{att}/download", headers=headers["sales"])).status_code == 403
        assert (await c.delete(att, headers=headers["external"])).status_code == 403
        (await c.post(f"orders/{order.id}/reassign", headers=lead, json={"worker_id": users["internal"]})).raise_for_status()
        await check_read("external")
        await check_read("internal")
        assert (await upload("lead", "外协")).status_code == 409
        (await c.delete(f"orders/{order.id}", headers=headers["admin"])).raise_for_status()
        async with SessionLocal() as db:
            assert await db.get(models.Attachment, file["id"]) is None
    print("PASS #477–479", engine.dialect.name)


async def run():
    try:
        await main()
    finally:
        await engine.dispose()
        tmp.cleanup()


if __name__ == "__main__":
    asyncio.run(run())
