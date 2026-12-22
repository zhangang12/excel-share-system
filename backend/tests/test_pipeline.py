"""单台机器输送线看板：7站聚合/停留红黄绿/部门汇总/置顶规则/卡点打卡与抛球/催办去重/阈值配置/每日汇总推送。"""
import asyncio
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone

tmp = tempfile.mkdtemp(prefix="pipetest")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp}/test.db"
os.environ["FILES_DIR"] = f"{tmp}/files"
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.getcwd())
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app import models
from app.data_migration import ensure_schema_columns, run_all
from app.database import Base, SessionLocal, engine
from app.main import app
from app.overdue import scan_pipeline_alerts
from app.seed import seed

FAIL = []


def chk(cond: bool, msg: str):
    if cond:
        print("  PASS", msg)
    else:
        FAIL.append(msg)
        print("  FAIL:", msg)


async def run_suite():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await ensure_schema_columns(engine)
    async with SessionLocal() as db:
        await seed(db)
        await run_all(db)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        H_admin = {"Authorization": f"Bearer {r.json()['access_token']}"}
        rid = {x["code"]: x["id"] for x in (await c.get("/api/admin/roles", headers=H_admin)).json()}

        async def mk(u: str, rc: str, fn: str) -> int:
            res = await c.post("/api/admin/users", headers=H_admin, json={
                "username": u, "password": "pass123", "full_name": fn, "role_id": rid[rc],
            })
            assert res.status_code == 200, res.text
            return res.json()["id"]

        uid_des = await mk("des1", "designer", "宫振兴")
        uid_buy = await mk("buy1", "buyer", "王芹")
        uid_pm = await mk("pm1", "pm_lead", "夏锟")
        uid_ele = await mk("ele1", "electrician", "宋朴")
        uid_mgr = await mk("mgr1", "manager", "赵仁辉")

        async def login(u: str):
            res = await c.post("/api/auth/login", json={"username": u, "password": "pass123"})
            assert res.status_code == 200, res.text
            return {"Authorization": f"Bearer {res.json()['access_token']}"}

        H_des = await login("des1")
        H_buy = await login("buy1")
        H_pm = await login("pm1")
        H_mgr = await login("mgr1")

        # 1) 全员自动拥有 pipeline 菜单
        m_pm = (await c.get("/api/auth/menus", headers=H_pm)).json()
        chk("pipeline" in [x["key"] for x in m_pm["menus"]], "普通部门负责人自动具备 pipeline 菜单")

        # 2) 造两台在制机器：
        #    A: 2026-131A 设计已完成，采购超 4 天（红灯·王芹），生产 2.5 天（绿/黄），电工 0.5 天（绿）
        #    B: 2026-134  设计待接单 1.5 天（黄灯·宫振兴），采购/生产等设计（灰）
        now = datetime.now(timezone.utc)
        async with SessionLocal() as db:
            sup = models.Supplier(name="测试减速机厂", category="标准件")
            db.add(sup)
            await db.flush()

            pA = models.Project(code="2026-131A", name="100L双行星混合机", status="进行中", extra={"__o__交货日期": "2026-12-30"})
            pB = models.Project(code="2026-134", name="200kg配液系统", status="进行中", extra={"__o__交货日期": "2027-01-08"})
            pSpare = models.Project(code="2026-备01", name="5L备机", status="进行中", extra={"__spare__": True})
            pDone = models.Project(code="2026-001", name="已完工设备", status="已完成")
            db.add_all([pA, pB, pSpare, pDone])
            await db.flush()
            pidA, pidB = pA.id, pB.id
            db.add(models.SalesLedger(
                project_id=pidA, sales_uid=uid_mgr, customer="保密客户", amount=999999,
                created_at=now - timedelta(days=15),
            ))

            # pA: design done, produce in_progress(dispatched), electric in_progress, purchase open 4.2d
            db.add_all([
                models.DeptOrder(
                    project_id=pidA, dept="design", status="done", worker_id=uid_des,
                    start_date=(now - timedelta(days=8)).strftime("%Y-%m-%d"),
                    done_date=(now - timedelta(days=5)).strftime("%Y-%m-%d"),
                    created_at=now - timedelta(days=9),
                ),
                models.DeptOrder(
                    project_id=pidA, dept="produce", status="in_progress",
                    created_at=now - timedelta(days=4),
                ),
                models.DeptOrder(
                    project_id=pidA, dept="electric", status="in_progress", worker_id=uid_ele,
                    start_date=now.strftime("%Y-%m-%d"),
                    created_at=now - timedelta(hours=12),
                ),
            ])
            await db.flush()
            prodA = (await db.execute(
                select(models.DeptOrder).where(
                    models.DeptOrder.project_id == pidA, models.DeptOrder.dept == "produce"
                )
            )).scalar_one()
            db.add(models.ProduceGroupTask(
                order_id=prodA.id, project_id=pidA, group="assembly", status="dispatched",
                worker_id=uid_pm, created_at=now - timedelta(days=2),
            ))
            db.add(models.PurchaseItem(
                supplier_id=sup.id, project_code="2026-131A", item_name="行星减速机",
                buyer_id=uid_buy, delivery_date=(now - timedelta(days=11)).strftime("%Y-%m-%d"),
                created_at=now - timedelta(days=11, hours=5),
            ))

            # pB: design assigned 1.5 days ago (design_wait yellow=1.0, red=2.0 -> warn)
            db.add(models.DeptOrder(
                project_id=pidB, dept="design", status="assigned", worker_id=uid_des,
                created_at=now - timedelta(days=1, hours=12),
            ))
            db.add(models.DeptOrder(
                project_id=pidB, dept="produce", status="pending_assign",
                created_at=now - timedelta(days=1, hours=12),
            ))
            await db.commit()

        # 3) 管理层拉看板：默认排除备机仅含正式进行中(2台)，include_spare=true 才含备机(3台)
        b_mgr = (await c.get("/api/pipeline/board", headers=H_mgr)).json()
        chk(len(b_mgr["items"]) == 2, f"看板默认排除备机仅含正式进行中 2 台（实际 {len(b_mgr['items'])}）")
        b_sp = (await c.get("/api/pipeline/board?include_spare=true", headers=H_mgr)).json()
        chk(len(b_sp["items"]) == 3, f"勾选含备机后返回 3 台（实际 {len(b_sp['items'])}）")
        chk(b_mgr["items"][0]["code"] == "2026-131A" and b_mgr["items"][0]["level"] == "bad", "红灯 2026-131A 排第 1")
        st_ord_A = b_mgr["items"][0]["stages"][0]
        chk(st_ord_A["key"] == "order" and st_ord_A["days"] is not None and 14.5 <= st_ord_A["days"] <= 15.5,
            f"#483 下单列按销售下单时间算总历时（实际 {st_ord_A['days']} 天）")
        chk(bool(b_mgr["items"][0]["order_date"]), "返回销售下单日期 order_date")
        chk(b_mgr["items"][0]["blocker_stage"] == "purchase" and b_mgr["items"][0]["blocker_owner"] == "王芹", "主卡点识别为采购·王芹")
        chk(b_mgr["items"][1]["code"] == "2026-134" and b_mgr["items"][1]["level"] == "warn", "黄灯 2026-134 排第 2")
        # pB 的生产在设计未完未推图时应为 idle(等设计) 不背锅
        st_prod_B = next(s for s in b_mgr["items"][1]["stages"] if s["key"] == "produce")
        chk(st_prod_B["state"] == "idle" and st_prod_B["owner"] == "等设计", "设计未推图时生产显示等设计不背锅")
        chk(b_mgr["pinned"]["code"] == "2026-131A", "管理层 pinned 为全厂最急第 1 台")
        chk(b_mgr["counts"]["bad"] == 1 and b_mgr["counts"]["warn"] == 1, "红黄灯汇总计数准确")

        # 4) 采购员王芹视角：pinned 是自己手里红灯 2026-131A，mine_counts.bad=1
        b_buy = (await c.get("/api/pipeline/board", headers=H_buy)).json()
        chk(b_buy["pinned"] is not None and b_buy["pinned"]["code"] == "2026-131A", "采购员置顶为自己手里的 2026-131A")
        chk(b_buy["mine_counts"]["bad"] == 1, "采购员 mine_counts.bad = 1")

        # 5) 设计师宫振兴视角：pinned 是自己手里黄灯 2026-134
        b_des = (await c.get("/api/pipeline/board", headers=H_des)).json()
        chk(b_des["pinned"] is not None and b_des["pinned"]["code"] == "2026-134", "设计师置顶为自己手里的 2026-134")

        # 6) 卡点说明打卡：先填本部门承诺日，再改为被上游卡住（检验通知发给上游）
        r_self = await c.post(f"/api/pipeline/{pidA}/note", headers=H_buy, json={
            "stage": "purchase", "kind": "self", "promised_date": "2026-12-25", "note": "减速机已在途",
        })
        chk(r_self.status_code == 200 and r_self.json()["promised_date"] == "2026-12-25", "提交本部门承诺日成功")

        r_up = await c.post(f"/api/pipeline/{pidA}/note", headers=H_pm, json={
            "stage": "produce", "kind": "upstream", "upstream_stage": "design", "note": "等设计改图：搅拌桨长度",
        })
        chk(r_up.status_code == 200 and r_up.json()["upstream_label"] == "设计", "提交被上游卡住成功")

        # 确认上游设计师收到站内消息
        async with SessionLocal() as db:
            msgs = (await db.execute(
                select(models.Message).where(
                    models.Message.to_user_id == uid_des, models.Message.biz_type == "pipeline"
                )
            )).scalars().all()
            chk(len(msgs) == 1 and "搅拌桨长度" in msgs[0].text, "被上游卡住自动推送通知给上游负责人")

        # 7) 催办 + 30 分钟防重复刷屏
        r_u1 = await c.post(f"/api/pipeline/{pidA}/urge", headers=H_mgr, json={"stage": "purchase"})
        chk(r_u1.status_code == 200 and "已通过站内和企微催办" in r_u1.json()["message"], "首次催办成功")
        r_u2 = await c.post(f"/api/pipeline/{pidA}/urge", headers=H_mgr, json={"stage": "purchase"})
        chk(r_u2.status_code == 200 and "30 分钟内已催办" in r_u2.json()["message"], "30分钟内重复催办自动防刷")

        # 8) 阈值配置权限与生效
        r_c_forb = await c.put("/api/pipeline/config", headers=H_buy, json={
            "thresholds": {"purchase": {"yellow": 5, "red": 10}},
        })
        chk(r_c_forb.status_code == 403, "非管理层改阈值被 403 拦截")
        r_c_bad = await c.put("/api/pipeline/config", headers=H_mgr, json={
            "thresholds": {"purchase": {"yellow": 5, "red": 3}},
        })
        chk(r_c_bad.status_code == 400, "红灯<=黄灯返回 400")
        r_c_ok = await c.put("/api/pipeline/config", headers=H_mgr, json={
            "thresholds": {"purchase": {"yellow": 12, "red": 15}},
        })
        chk(r_c_ok.status_code == 200, "管理层修改阈值成功")
        b_after = (await c.get("/api/pipeline/board", headers=H_mgr)).json()
        pA_after = next(x for x in b_after["items"] if x["code"] == "2026-131A")
        st_po_after = next(s for s in pA_after["stages"] if s["key"] == "purchase")
        chk(st_po_after["state"] == "ok", "阈值调宽到 12/15 天后 11 天采购自动变绿")

        # 恢复阈值后测定时汇总推送 & 幂等
        await c.put("/api/pipeline/config", headers=H_mgr, json={
            "thresholds": {"purchase": {"yellow": 5, "red": 10}},
        })
        async with SessionLocal() as db:
            s1 = await scan_pipeline_alerts(db, force=True)
            s2 = await scan_pipeline_alerts(db, force=True)
            chk(s1["notified"] >= 2, f"每日汇总推送生效（首次推 {s1['notified']} 条）")
            chk(s2["notified"] == 0, f"当日重复扫描幂等去重（二次推 {s2['notified']} 条）")

    shutil.rmtree(tmp, ignore_errors=True)
    if FAIL:
        raise AssertionError(f"失败 {len(FAIL)} 项: {FAIL}")


def test_pipeline():
    asyncio.run(run_suite())


if __name__ == "__main__":
    test_pipeline()
    print("ALL PIPELINE TESTS PASSED")
