"""销售备机调用的余量、占用生命周期、权限、历史数据及并发。"""
import asyncio
from io import BytesIO
import os
from pathlib import Path
import sys
import tempfile
from uuid import uuid4

sandbox = tempfile.TemporaryDirectory(prefix="test-spare-calls-")
os.environ["DATABASE_URL"] = os.getenv("SPARE_CALL_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{sandbox.name}/test.db"
os.environ["FILES_DIR"] = sandbox.name + "/files"
os.chdir(Path(__file__).resolve().parents[1])
sys.path.insert(0, os.getcwd())

from openpyxl import Workbook, load_workbook
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select
from app import models
from app.auth import create_access_token
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.seed import seed


async def main():
    run = uuid4().hex[:8]
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        await seed(db)
        admin = await db.scalar(select(models.User.id).where(models.User.username=="admin"))
        def token(user_id):
            return {"Authorization": "Bearer " + create_access_token(user_id)}
        headers = {"admin": token(admin)}
        for user, role in (("seller", "sales"), ("other", "sales"), ("lead", "sales_lead"), ("warehouse", "warehouse")):
            rid = await db.scalar(select(models.Role.id).where(models.Role.code==role))
            u = models.User(username=f"{user}-{run}", password_hash="qa", role_id=rid)
            db.add(u)
            await db.flush()
            headers[user] = token(u.id)
        historic = {}
        for key, extra in {
            "legacy": {"__o__销售": "备机·设计", "__h__数量": "2套"},
            "old_decimal": {"__spare__": True, "__o__数量": 3.0},
            "unknown": {"__spare__": True, "__o__数量": "待核实"},
            "malformed": {"__spare__": True, "__o__数量": "1.5台"},
            "ordinary": {"__o__数量": "9台"},
            "shipped": {"__spare__": True, "__o__数量": "1台"},
        }.items():
            p = models.Project(code=f"{run}-{key}", name=key, extra=extra)
            db.add(p)
            await db.flush()
            historic[key] = p.id
        db.add(models.Shipment(project_id=historic["shipped"], status="shipped"))
        await db.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def api(method, path, user="admin", expected=200, **kwargs):
            r = await client.request(method, "/api/" + path, headers=headers[user], **kwargs)
            assert r.status_code == expected, (method, path, r.status_code, r.text)
            return r.json()
        async def options(user="seller", ledger=None):
            rows = await api("GET","sales/spare-options",user,params={"ledger_id":ledger} if ledger else {})
            return {r["project_id"]:r["available_qty"] for r in rows}
        async def order(code, source=None, n=0, user="seller", expected=200, **values):
            body = dict(code=f"{run}-{code}", name="销售机型", qty=3, **{"spare_project_id":source,"spare_qty":n})
            return await api("POST","sales/orders",user,expected,json={**body, **values})
        async def spare(name, qty):
            row = await api("POST","orders/spare",json={"name":name,"code":f"{run}-{name}","qty":qty})
            return row["project_id"]
        async def header_qty(pid, value, expected=200):
            await api("PUT",f"projects/{pid}/header-cell",expected=expected,json={"is_overview":True,"key":"数量","value":value})

        settings.sales_order_approval = False
        a, b = await spare("A",3), await spare("B",1)
        available = await options()
        defined = set(historic.values()) | {a,b}
        directory = (await api("GET","overview"))["rows"]
        # 相同的备机标志和历史范围；发货或数量无法确认的项目不开放调用。
        assert defined.intersection(available) == {r["id"] for r in directory if r["id"] in defined
                    and r["is_spare"] and r["shipment_status"]!="已发货"} - {historic["unknown"],historic["malformed"]}
        assert available[historic["legacy"]] == 2 and available[historic["old_decimal"]] == 3 and available[a] == 3
        await api("GET","sales/spare-options","warehouse",403)
        await order("ordinary",historic["ordinary"],1,expected=409)
        await order("unit",historic["legacy"],1,expected=400)
        await order("fraction",a,1.2,expected=422)
        await order("over",a,4,expected=400)
        await order("none",None,1,expected=400)
        await order("zero",a,0,expected=400)
        x = await order("current",a,2)
        assert (await options())[a] == 1 and x["order_state"] is None
        await order("current",a,2,expected=409)
        await order("insufficient",a,2,expected=409)
        await order("insufficient",None,0)  # 前次失败的项目和台账均回滚
        await header_qty(a, "1台",409)
        await header_qty(a, "3套",409)
        await api("POST",f"projects/{a}/void-spare",expected=409)
        await api("DELETE",f"projects/{a}",expected=409)
        xrow = next(r for r in (await api("GET","sales/ledger","seller"))["rows"] if r["id"]==x["ledger_id"])
        assert (xrow["spare_code"],xrow["spare_name"],xrow["spare_qty"],xrow["spare_unit"]) == (f"{run}-A","A",2,"台")

        for kind in ("spare", "project"):
            response = await client.get("/api/overview/export", headers=headers["admin"], params={"project_kind": kind})
            response.raise_for_status()
            ws = load_workbook(BytesIO(response.content), read_only=True).active
            table = list(ws.values)
            if kind == "spare":
                allocation_col = table[0].index("可调用数量")
                row = next(r for r in table[1:] if r[0] == f"{run}-A")
                assert type(row[allocation_col]) is int and row[allocation_col] == 1
            else:
                assert "可调用数量" not in table[0]

        async def import_book(sheets, expected=200):
            book = Workbook()
            book.remove(book.active)
            for title, rows in sheets:
                ws = book.create_sheet(title)
                for row in rows:
                    ws.append(row)
            stream = BytesIO()
            book.save(stream)
            filename = f"销售备机-{run}.xlsx"
            try:
                return await api("POST", "overview/import", expected=expected,
                                 files={"file": (filename, stream.getvalue())})
            finally:
                (Path(tempfile.gettempdir()) / ("_ovw_" + filename)).unlink(missing_ok=True)

        source_code = f"{run}-A"
        async with SessionLocal() as db:
            # 旧库可能只有一览数量字段，覆盖导入中没有数量列也要保留。
            source = await db.get(models.Project, a)
            source.extra = {k:v for k,v in source.extra.items() if k!="__h__数量"}
            await db.commit()
        await import_book([("设备", [["项目编号","设备名称"], [source_code,"导入备机"]])])
        assert (await options())[a] == 1
        async with SessionLocal() as db:
            assert (await db.get(models.Project, a)).extra["__o__数量"] == "3台"
        new_code = f"{run}-rollback"
        for bad in ("1台", "3套"):
            await import_book([("项目", [["项目编号","设备名称","数量"], [new_code, "整单回滚", "1台"],
                                      [source_code, "不应改名", bad]])], 409)
            async with SessionLocal() as db:
                assert not await db.scalar(select(models.Project.id).where(models.Project.code == new_code))
                assert (await db.get(models.Project, a)).name == "导入备机"
            assert (await options())[a] == 1
        await import_book([("设备", [["项目编号", "数量"], [source_code, "1台"]]),
                           ("复核", [["项目编号", "数量"], [source_code, "3.0"]])])
        assert (await options())[a] == 1
        await import_book([("设备", [["项目编号", "数量"], [source_code, "4台"]])])
        assert (await options())[a] == 2
        await header_qty(a, "3台")

        settings.sales_order_approval = True
        pending = await order("pending",a,1)
        lid = pending["ledger_id"]
        assert pending["order_state"]=="pending" and a not in await options()
        assert (await options(ledger=lid))[a]==1
        await api("GET","sales/spare-options","other",403,params={"ledger_id":lid})
        await api("POST",f"sales/ledger/{lid}/order-reject","lead",json={"reason":"改量"})
        assert (await options())[a]==1
        draft = {"name":"改量", "qty":2,"spare_project_id":b,"spare_qty":1}
        await api("PUT",f"sales/orders/{lid}/draft-resubmit","seller",json=draft)
        assert b not in await options() and (await options())[a]==1
        await api("PUT",f"sales/orders/{lid}/draft-resubmit","seller",json={"name":"兼容旧客户端","qty":2})
        assert b not in await options()
        await api("PUT",f"sales/orders/{lid}/draft-resubmit","seller",json={**draft,"spare_project_id":None,"spare_qty":0})
        assert (await options())[b]==1
        await api("PUT",f"sales/orders/{lid}/draft-resubmit","seller",json=draft)
        await api("POST",f"sales/ledger/{lid}/order-approve","lead")
        assert b not in await options()
        await api("POST",f"sales/ledger/{lid}/order-approve","lead",expected=400)
        await api("POST",f"sales/ledger/{lid}/void-apply","seller",json={"reason":"撤销"})
        assert b not in await options()
        await api("POST",f"sales/ledger/{lid}/void-approve","lead")
        assert (await options())[b]==1
        abandoned = await order("abandoned",b,1)
        await api("POST",f"sales/ledger/{abandoned['ledger_id']}/order-discard","seller")
        assert (await options())[b]==1
        await api("POST",f"sales/ledger/{abandoned['ledger_id']}/order-approve","lead",expected=409)

        settings.sales_order_approval = False
        async def race(key):
            return await client.post("/api/sales/orders",headers=headers["seller"],json={
                "code":f"{run}-race-{key}","name":"抢最后一台","spare_project_id":b,"spare_qty":1})
        attempts = await asyncio.gather(race("left"),race("right"))
        assert sorted(r.status_code for r in attempts)==[200,409],[(r.status_code,r.text[:200]) for r in attempts]
        assert b not in await options()
        winner = next(r.json() for r in attempts if r.is_success)
        async def ship(order):
            async with SessionLocal() as db:
                sid = await db.scalar(select(models.Shipment.id).where(models.Shipment.project_id == order["project_id"]))
            return await client.post(f"/api/logistics/{sid}/ship",headers=headers["admin"],
                                     data={"force":"true"},files={"file":("签收单.pdf",b"%PDF-1.4","application/pdf")})

        assert (await ship(winner)).is_success
        await api("POST",f"sales/ledger/{winner['ledger_id']}/void-apply",expected=400,json={"reason":"已发出"})
        await api("DELETE",f"projects/{winner['project_id']}")
        assert b not in await options()
        third = await spare("C",1)
        sale = await order("ship-void",third,1)
        shipped, voided = await asyncio.gather(
            ship(sale),
            client.post(f"/api/sales/ledger/{sale['ledger_id']}/void-apply",headers=headers["admin"],
                        json={"reason":"核对物流并发"}))
        assert sum(r.is_success for r in (shipped, voided)) == 1, (shipped.text, voided.text)
        if voided.is_success:
            assert shipped.status_code == 409 and (await options())[third] == 1
        else:
            assert voided.status_code == 400 and third not in await options()
        cancelled = await order("cancelled-shipping",a,1)
        await api("POST", f"sales/ledger/{cancelled['ledger_id']}/void-apply", json={"reason":"销售取消"})
        assert (await ship(cancelled)).status_code == 409
        await header_qty(a, "2台")
        assert a not in await options()
        await header_qty(a, "4台")
        assert (await options())[a]==2
        await api("POST",f"sales/ledger/{x['ledger_id']}/void-apply",json={"reason":"未发货作废"})
        await api("POST",f"projects/{a}/void-spare")
        assert a not in await options()
    print("PASSED",engine.dialect.name,flush=True)


async def run():
    try:
        await main()
    finally:
        await engine.dispose()
        sandbox.cleanup()


asyncio.run(run())
