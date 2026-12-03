"""#469 仓库从收货行只读查看采购生成的正式采购单，兼岗仍按入口隔离。"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sandbox = tempfile.TemporaryDirectory(prefix="fb469-")
os.environ["DATABASE_URL"] = os.getenv("FB469_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{sandbox.name}/test.db"
os.environ["FILES_DIR"] = f"{sandbox.name}/files"
os.chdir(Path(__file__).resolve().parents[1])
sys.path.insert(0, os.getcwd())

from httpx import ASGITransport, AsyncClient
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import PurchaseItem
from app.routers import purchase_mgmt_router as purchase
from app.seed import seed

BASE = "/api/purchase-mgmt"


async def run():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        await seed(db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def login(name, password):
            r = await client.post("/api/auth/login", json={"username": name, "password": password})
            r.raise_for_status()
            return {"Authorization": "Bearer " + r.json()["access_token"]}

        admin = await login("admin", "admin123")
        roles = {r["code"]: r["id"] for r in (await client.get("/api/admin/roles", headers=admin)).json()}

        async def account(name, *codes):
            r = await client.post("/api/admin/users", headers=admin, json={
                "username": name, "password": "test469", "role_ids": [roles[code] for code in codes],
            })
            r.raise_for_status()
            return await login(name, "test469")

        wh = await account("fb469wh", "warehouse")
        both = await account("fb469both", "warehouse", "buyer")
        buyer = await account("fb469buyer", "buyer")
        lead = await account("fb469lead", "warehouse_lead")

        async def create_order(supplier_name, names):
            s = await client.post(BASE + "/suppliers", headers=buyer, json={"name": supplier_name})
            s.raise_for_status()
            body = {"supplier_id": s.json()["id"], "delivery_date": "2026-12-03",
                    "lines": [{"item_name": n, "qty": 1, "unit_price": 12} for n in names]}
            r = await client.post(BASE + "/orders", headers=buyer, json=body)
            r.raise_for_status()
            return body, r.json()

        body, rows = await create_order("测试精密机械厂", ["丝杆", "导轨"])
        _, other = await create_order("测试电气厂", ["电机"])
        po, sid = rows[0]["po_no"], rows[0]["supplier_id"]
        # 历史跨供应商重号，且同单部分已收。采购单必须完整、抬头准确。
        async with SessionLocal() as db:
            (await db.get(PurchaseItem, rows[1]["id"])).arrival_date = "2026-12-03"
            (await db.get(PurchaseItem, other[0]["id"])).po_no = po
            await db.commit()

        url = f"{BASE}/receiving/orders/{po}/pdf"
        for user in (wh, both, lead):
            lists = []
            for received in (False, True):
                result = await client.get(BASE + "/receiving", headers=user, params={"po_no": po, "received": received})
                result.raise_for_status()
                lists.extend(result.json())
            for supplier in (sid, other[0]["supplier_id"]):
                with patch.object(purchase, "_render_po_pdf", wraps=purchase._render_po_pdf) as printer:
                    pdf = await client.get(url, params={"supplier_id": supplier}, headers=user)
                    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-"), pdf.text[:50]
                    selected_rows = printer.call_args.args[2]
                    visible = {r["id"] for r in lists if r["po_no"] == po and r["supplier_id"] == supplier}
                    assert {row.id for row in selected_rows} == visible
                    assert len(visible) == (2 if supplier == sid else 1)
        # 历史导入单的单号可含斜杠。
        async with SessionLocal() as db:
            (await db.get(PurchaseItem, other[0]["id"])).po_no = "HIST/069"
            await db.commit()
        historical = await client.get(BASE + "/receiving/orders/HIST%2F069/pdf",
                                      params={"supplier_id": other[0]["supplier_id"]}, headers=wh)
        assert historical.status_code == 200 and historical.content.startswith(b"%PDF-")
        assert (await client.get(url, params={"supplier_id": sid}, headers=buyer)).status_code == 403
        assert (await client.get(url, params={"supplier_id": 999999}, headers=wh)).status_code == 404
        assert (await client.get(f"{BASE}/orders/{po}/pdf", headers=both)).status_code == 404
        assert (await client.get(f"{BASE}/orders/{po}", headers=wh)).status_code == 403
        assert (await client.post(BASE + "/orders", headers=wh, json=body)).status_code == 403
        assert (await client.post(BASE + "/items/batch-reconcile", headers=wh, json={})).status_code == 403
    await engine.dispose()
    print(f"PASSED #469 ({engine.dialect.name}) 正式下单、仓库及兼岗预览、整单跨收货状态、同号不同供应商、采购行级及写权限")


if __name__ == "__main__":
    asyncio.run(run())
