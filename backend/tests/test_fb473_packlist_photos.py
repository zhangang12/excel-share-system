"""#473 仓库备货图片独立于设计清单，上传、读取和移除沿用岗位权限。"""
import asyncio
import io
import os
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from PIL import Image

tmp = tempfile.TemporaryDirectory(prefix="fb473-")
os.environ["DATABASE_URL"] = os.getenv("FB473_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp.name}/test.db"
os.environ["FILES_DIR"] = f"{tmp.name}/files"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models
from app.database import Base, SessionLocal, engine
from app.main import app
from app.seed import seed


async def run():
    prefix = f"test473-{uuid4().hex[:7]}"
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        await seed(db)
        pids = {}
        for case, state in (("requested", "requested"), ("ready", "ready"), ("none", "none"),
                            ("without_photos", "requested")):
            p = models.Project(code=f"{prefix}-{case}", name="仓库备货图片测试")
            db.add(p)
            await db.flush()
            db.add(models.Shipment(project_id=p.id, packlist_status=state))
            pids[case] = p.id
        await db.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/") as c:
        async def login(username, password):
            r = await c.post("auth/login", json={"username": username, "password": password})
            r.raise_for_status()
            return {"Authorization": "Bearer " + r.json()["access_token"]}

        admin = await login("admin", "admin123")
        roles = {r["code"]: r["id"] for r in (await c.get("admin/roles", headers=admin)).json()}

        async def account(role):
            name = f"{prefix}-{role}"
            r = await c.post("admin/users", headers=admin, json={
                "username": name, "password": "test473", "role_ids": [roles[role]],
            })
            r.raise_for_status()
            return await login(name, "test473")

        warehouse = await account("warehouse")
        lead = await account("warehouse_lead")
        sales = await account("sales")
        image = io.BytesIO()
        Image.new("RGB", (8, 8), "green").save(image, format="PNG")
        content = image.getvalue()
        pid = pids["requested"]
        path = "wh/ship-list/pending"

        async def row(status, project_id):
            r = await c.get(path, headers=warehouse, params={"status": status})
            r.raise_for_status()
            return next(item for item in r.json() if item["project_id"] == project_id)

        async def upload(who, project_id, filename="备货照片.png", data=content):
            return await c.post("attachments", headers=who, files={"file": (filename, data)}, data={
                "biz_type": "wh_packlist_photo", "biz_id": project_id, "project_id": pids["none"],
            })

        assert (await row("requested", pid))["photos"] == []
        (await c.post(f"wh/ship-list/{pids['without_photos']}/ready", headers=warehouse)).raise_for_status()
        assert (await row("ready", pids["without_photos"]))["photos"] == []
        (await c.post(f"wh/ship-list/{pid}", headers=warehouse, files={"file": ("原清单.pdf", b"%PDF-1.5")})).raise_for_status()
        for who in (warehouse, lead, admin):
            (await c.get(path, headers=who)).raise_for_status()
            (await upload(who, pid)).raise_for_status()
        for name, raw in (("文件.pdf", b"%PDF"), ("伪图片.png", b"not a photo"), ("空图.jpg", b"")):
            assert (await upload(warehouse, pid, name, raw)).status_code == 400
        assert (await upload(warehouse, pids["none"])).status_code == 404
        assert (await c.get(path, headers=sales)).status_code == (await upload(sales, pid)).status_code == 403
        r = await row("requested", pid)
        assert [f["name"] for f in r["files"]] == ["原清单.pdf"]
        assert len(r["photos"]) == 3 and all(a["project_id"] == pid for a in r["photos"])
        original = r["photos"][-1]["id"]
        att = f"attachments/{original}"
        assert (await c.get(f"{att}/download", headers=lead)).content == content
        assert (await c.get(f"{att}/download", headers=sales)).status_code == 403
        assert (await c.get("attachments", headers=sales, params={"biz_type": "wh_packlist_photo", "biz_id": pid})).status_code == 403
        assert (await c.post("attachments/package", headers=sales, json={"attachment_ids": [original]})).status_code == 403
        (await c.post(f"wh/ship-list/{pid}/ready", headers=warehouse)).raise_for_status()
        assert len((await row("ready", pid))["photos"]) == 3
        assert (await row("ready", pids["ready"]))["photos"] == []
        (await upload(warehouse, pids["ready"])).raise_for_status()
        assert (await c.delete(att, headers=lead)).status_code == 403
        (await c.delete(att, headers=warehouse)).raise_for_status()
        assert (await c.get(f"{att}/download", headers=warehouse)).status_code == 404
        assert len((await row("all", pid))["photos"]) == 2
    await engine.dispose()
    print(f"PASSED #473 ({engine.dialect.name})")


if __name__ == "__main__":
    asyncio.run(run())
