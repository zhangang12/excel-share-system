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

            cn_today = (now + timedelta(hours=8)).date()
            pA = models.Project(
                code="2026-131A", name="100L双行星混合机", status="进行中",
                extra={"__o__交货日期": (cn_today + timedelta(days=10)).isoformat()},
            )
            pB = models.Project(
                code="2026-134", name="200kg配液系统", status="进行中",
                extra={"__o__交货日期": (cn_today + timedelta(days=20)).isoformat()},
            )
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
                buyer_id=uid_buy, delivery_date=(cn_today - timedelta(days=10)).isoformat(),
                created_at=now - timedelta(days=10, hours=5),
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

        # 9) 🆕 单台机器板块细分进度 /breakdown：
        #    给 pA 补齐标准件(1到货+1在途+1未下单)、不锈钢(2全到)、钣金装配(2完成+1工艺中+1未开)、
        #    设计图纸(CAD激光已推、外购附图已传待推)、电工清单+主板、质检+发货单(带敏感收货人)
        async with SessionLocal() as db:
            sup_id = (await db.execute(select(models.Supplier.id).limit(1))).scalar_one()
            doA = (await db.execute(
                select(models.DeptOrder).where(
                    models.DeptOrder.project_id == pidA, models.DeptOrder.dept == "design"
                )
            )).scalar_one()
            prodA = (await db.execute(
                select(models.DeptOrder).where(
                    models.DeptOrder.project_id == pidA, models.DeptOrder.dept == "produce"
                )
            )).scalar_one()
            eoA = (await db.execute(
                select(models.DeptOrder).where(
                    models.DeptOrder.project_id == pidA, models.DeptOrder.dept == "electric"
                )
            )).scalar_one()
            eoA.mainboard_done_flag = True
            eoA.done_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")

            # 钣金组任务（进行中）
            db.add(models.ProduceGroupTask(
                order_id=prodA.id, project_id=pidA, group="sheetmetal", status="dispatched",
                worker_id=uid_pm, due_date=(now + timedelta(days=5)).strftime("%Y-%m-%d"),
                created_at=now - timedelta(days=2),
            ))

            # 数据表：标准件清单、不锈钢原料下料单、钣金装配
            ds_std = models.Datasheet(project_id=pidA, name="标准件清单", imported_at=now - timedelta(days=6))
            ds_mat = models.Datasheet(project_id=pidA, name="不锈钢原料下料单", imported_at=now - timedelta(days=6))
            ds_sm = models.Datasheet(project_id=pidA, name="钣金装配", imported_at=now - timedelta(days=6))
            db.add_all([ds_std, ds_mat, ds_sm])
            await db.flush()

            f_std_nm = models.Field(datasheet_id=ds_std.id, name="项目", type="text")
            f_std_prog = models.Field(datasheet_id=ds_std.id, name="进度", type="text")
            f_mat_nm = models.Field(datasheet_id=ds_mat.id, name="材料类别", type="text")
            f_mat_arr = models.Field(datasheet_id=ds_mat.id, name="到料日期", type="date")
            f_sm_nm = models.Field(datasheet_id=ds_sm.id, name="名称", type="text")
            f_sm_p1 = models.Field(datasheet_id=ds_sm.id, name="工艺1发出日期", type="date")
            f_sm_prog = models.Field(datasheet_id=ds_sm.id, name="进度", type="text")
            db.add_all([f_std_nm, f_std_prog, f_mat_nm, f_mat_arr, f_sm_nm, f_sm_p1, f_sm_prog])
            await db.flush()

            r_std1 = models.Record(datasheet_id=ds_std.id, values={str(f_std_nm.id): "保密轴承A"})
            r_std2 = models.Record(datasheet_id=ds_std.id, values={str(f_std_nm.id): "保密密封件B"})
            r_std3 = models.Record(datasheet_id=ds_std.id, values={str(f_std_nm.id): "保密螺母C"})
            r_mat1 = models.Record(datasheet_id=ds_mat.id, values={str(f_mat_nm.id): "304板", str(f_mat_arr.id): "2026-12-20"})
            r_mat2 = models.Record(datasheet_id=ds_mat.id, values={str(f_mat_nm.id): "316管", str(f_mat_arr.id): "2026-12-21"})
            r_sm1 = models.Record(datasheet_id=ds_sm.id, values={str(f_sm_nm.id): "机架", str(f_sm_prog.id): "完成"})
            r_sm2 = models.Record(datasheet_id=ds_sm.id, values={str(f_sm_nm.id): "桶体", str(f_sm_prog.id): "完成"})
            r_sm3 = models.Record(datasheet_id=ds_sm.id, values={str(f_sm_nm.id): "上盖", str(f_sm_p1.id): "2026-12-22"})
            r_sm4 = models.Record(datasheet_id=ds_sm.id, values={str(f_sm_nm.id): "支架"})
            db.add_all([r_std1, r_std2, r_std3, r_mat1, r_mat2, r_sm1, r_sm2, r_sm3, r_sm4])
            await db.flush()

            # 标准件清单关联采购明细：r_std1 已到货，r_std2 已下单在途且超期，r_std3 未下单
            db.add_all([
                models.PurchaseItem(
                    supplier_id=sup_id, project_code="2026-131A", item_name="保密轴承A",
                    source_sheet_id=ds_std.id, source_record_id=r_std1.id,
                    buyer_id=uid_buy, delivery_date="2026-12-15", arrival_date="2026-12-19",
                    unit_price=8888, received_amount=8888,
                ),
                models.PurchaseItem(
                    supplier_id=sup_id, project_code="2026-131A", item_name="保密密封件B",
                    source_sheet_id=ds_std.id, source_record_id=r_std2.id,
                    buyer_id=uid_buy, delivery_date="2026-12-15",
                    expected_arrival=(now - timedelta(days=2)).strftime("%Y-%m-%d"),
                    unit_price=6666,
                ),
            ])

            # 设计图纸：CAD激光图纸已推，外购附图已传未推
            db.add_all([
                models.Attachment(
                    biz_type="order_start_output", biz_id=doA.id, kind="sheetpkg",
                    project_id=pidA, name="保密CAD图纸.dwg", path="x/1.dwg", pushed=True,
                ),
                models.Attachment(
                    biz_type="order_start_output", biz_id=doA.id, kind="outsource_img",
                    project_id=pidA, name="保密外购附图.pdf", path="x/2.pdf", pushed=False,
                ),
                models.Attachment(
                    biz_type="order_start_output", biz_id=eoA.id, kind="plist",
                    project_id=pidA, name="电器清单.xlsx", path="x/3.xlsx", pushed=True,
                ),
            ])

            # 发货单含敏感收货人信息（必须脱敏）
            db.add(models.Shipment(
                project_id=pidA, status="pending", packlist_status="requested",
                receiver_name="机密收货人张三", receiver_phone="13800138000",
                receiver_addr="机密工业园区88号",
            ))
            await db.commit()

        r_bd = await c.get(f"/api/pipeline/{pidA}/breakdown", headers=H_mgr)
        chk(r_bd.status_code == 200, f"GET /breakdown 返回 200（实际 {r_bd.status_code}）")
        bd = r_bd.json()
        bd_raw = r_bd.text
        sec_map = {s["key"]: s for s in bd["sections"]}
        chk(list(sec_map.keys()) == ["design", "purchase", "produce", "electric", "quality", "ship"],
            "细分接口返回全部 6 个执行板块")

        # 采购细分断言：标准件 1到/1在途/1未下(bad因超期)，不锈钢 2/2 齐套，其他采购 1在途(之前建的减速机散单)
        po_items_m = {x["key"]: x for x in sec_map["purchase"]["items"]}
        chk(po_items_m["standard"]["done"] == 1 and po_items_m["standard"]["in_progress"] == 1
            and po_items_m["standard"]["total"] == 3 and po_items_m["standard"]["state"] == "bad",
            f"标准件三态计数+超期红灯准确（实际 {po_items_m['standard']}）")
        chk(po_items_m["material"]["done"] == 2 and po_items_m["material"]["total"] == 2
            and po_items_m["material"]["state"] == "done" and po_items_m["material"]["pct"] == 100,
            "不锈钢原料 2/2 识别为已齐套 100%")
        chk("loose" in po_items_m and po_items_m["loose"]["total"] == 1 and po_items_m["loose"]["in_progress"] == 1,
            "未挂来源清单的采购明细自动归入其他采购兜底")

        # 生产细分断言：钣金组读钣金装配表 2/4(50% + 25% 工艺中)，封板组按需，装配组带备料提示
        pr_items_m = {x["key"]: x for x in sec_map["produce"]["items"]}
        chk(pr_items_m["sheetmetal"]["done"] == 2 and pr_items_m["sheetmetal"]["in_progress"] == 1
            and pr_items_m["sheetmetal"]["total"] == 4 and pr_items_m["sheetmetal"]["pct"] == 50,
            f"钣金组正确读取钣金装配表进度 2/4（实际 {pr_items_m['sheetmetal']}）")
        chk(pr_items_m["sealing"]["state"] == "na", "未派发封板组标为按需(na)")
        chk("标准件 1/3" in (pr_items_m["assembly"]["meta"] or ""), "装配组自动带出标准件备料齐套提示")

        # 设计细分断言：BOM 3/5，CAD激光已推，外购附图待推(warn)
        de_items_m = {x["key"]: x for x in sec_map["design"]["items"]}
        chk(de_items_m["bom_sheets"]["done"] == 3 and de_items_m["bom_sheets"]["total"] == 5, "设计 BOM 导入 3/5 准确")
        chk(de_items_m["sheetpkg"]["state"] == "done", "CAD激光图纸已推识别为 done")
        chk(de_items_m["outsource_img"]["state"] == "warn" and "待推" in de_items_m["outsource_img"]["summary"],
            "外购附图已传未推识别为 warn 提醒")

        # 电工/发货断言
        el_items_m = {x["key"]: x for x in sec_map["electric"]["items"]}
        chk(el_items_m["plist"]["state"] == "done" and el_items_m["mainboard"]["state"] == "done"
            and el_items_m["wiring"]["state"] == "ok", "电工三步流细分状态准确")
        sh_items_m = {x["key"]: x for x in sec_map["ship"]["items"]}
        chk(sh_items_m["packlist"]["in_progress"] == 1 and sh_items_m["receiver"]["state"] == "done",
            "发货仓库备货与收货信息状态准确")

        # 脱敏红线断言：任何敏感信息都不能出现在 breakdown JSON 里
        for secret in ("保密客户", "999999", "8888", "6666", "测试减速机厂", "保密轴承A", "保密CAD图纸", "机密收货人张三", "13800138000", "机密工业园区"):
            chk(secret not in bd_raw, f"脱敏校验：breakdown 不泄露「{secret}」")

        r_404 = await c.get("/api/pipeline/999999/breakdown", headers=H_mgr)
        chk(r_404.status_code == 404, "不存在的项目返回 404")

        # 10) 🆕 采购散单责任人/跨项目并单/纯费用单 + #485 编号排序 + #484 外协数量迁移与旧Excel导入兼容
        uid_buy2 = await mk("buy2", "buyer", "李新新")
        async with SessionLocal() as db:
            sup_id = (await db.execute(select(models.Supplier.id).limit(1))).scalar_one()
            # 给 pA 加：1) 王芹已到货散单；2) 李新新未到货散单；3) 王芹黑方管激光费(无到货日)；
            #         4) 跨项目挂在 pB 的不锈钢原料下料单但 project_code=2026-131A 的采购明细
            ds_pB_mat = models.Datasheet(project_id=pidB, name="不锈钢原料下料单")
            db.add(ds_pB_mat)
            await db.flush()
            # 把之前 pA 的散单置为已到货（王芹）
            old_loose = (await db.execute(
                select(models.PurchaseItem).where(
                    models.PurchaseItem.project_code == "2026-131A",
                    models.PurchaseItem.source_sheet_id.is_(None),
                )
            )).scalars().all()
            for x in old_loose:
                x.arrival_date = "2026-12-20"
            db.add_all([
                models.PurchaseItem(
                    supplier_id=sup_id, project_code="2026-131A", item_name="变频器",
                    buyer_id=uid_buy2, delivery_date="2026-12-24", expected_arrival="2026-12-26",
                ),
                models.PurchaseItem(
                    supplier_id=sup_id, project_code="2026-131A", item_name="黑方管激光费",
                    buyer_id=uid_buy, delivery_date="2026-12-23", paid_amount=330, received_amount=330,
                ),
                models.PurchaseItem(
                    supplier_id=sup_id, project_code="2026-131A", item_name="跨项目无缝管",
                    source_sheet_id=ds_pB_mat.id, buyer_id=uid_buy, delivery_date="2026-12-22",
                ),
            ])
            await db.commit()

        bd2 = (await c.get(f"/api/pipeline/{pidA}/breakdown", headers=H_mgr)).json()
        po2 = {x["key"]: x for x in next(s for s in bd2["sections"] if s["key"] == "purchase")["items"]}
        chk(po2["loose"]["label"] == "采购明细（散单）", "散单板块改名为「采购明细（散单）」")
        chk(po2["loose"]["owner"] == "李新新", f"散单负责人只从未到货明细取=李新新（实际 {po2['loose']['owner']}）")
        chk(po2["loose"]["in_progress"] == 1, f"纯费用单「黑方管激光费」不计入未到货在途（实际 in_progress={po2['loose']['in_progress']}）")
        chk(po2["material"]["total"] == 3 and po2["material"]["in_progress"] == 1,
            f"跨项目不锈钢并单自动归回「不锈钢原料」（实际 {po2['material']}）")

        # #485 编号自然排序
        from app.routers.sales_router import code_sort_key
        codes_in = ["2026-备01", "2026-116D", "2026-116-C2", "2026-116A", "2026-116-C1", "2026-116B", "2026-117"]
        codes_sorted = sorted(codes_in, key=code_sort_key)
        chk(codes_sorted == ["2026-116A", "2026-116B", "2026-116-C1", "2026-116-C2", "2026-116D", "2026-117", "2026-备01"],
            f"#485 编号排序支持 2026-116-C1/C2（实际 {codes_sorted}）")

        # #484 外协加工「数量」列：旧 Excel 无数量列不错位 + 新 Excel 含数量列正确映射 + 存量迁移回填
        from app.sheet_templates import map_excel_to_template
        from app.data_migration import add_qty_column_to_outsource_sheets
        hdr_old = ["序号", "名称", "图纸名称", "采购负责人", "供应商", "发出日期", "到货日期", "进度", "仓库", "备注"]
        f_old, r_old = map_excel_to_template("外协加工", hdr_old, [[1, "外协加工", "J01-轴", "李昌奇", "文枢", "2026-12-01", "", "进行中", "", ""]])
        chk(f_old[2] == "数量" and r_old[0][2] is None and r_old[0][3] == "李昌奇" and r_old[0][4] == "文枢",
            f"#484 旧版无数量列外协 Excel 导入零错位（实际 {r_old[0][:6]}）")
        hdr_new = ["序号", "名称", "图纸名称", "数量", "采购负责人", "供应商", "发出日期", "到货日期", "进度", "仓库", "备注"]
        f_new, r_new = map_excel_to_template("外协加工", hdr_new, [[1, "外协加工", "J01-轴", 4, "李昌奇", "文枢", "2026-12-01", "", "进行中", "", ""]])
        chk(r_new[0][2] == 4 and r_new[0][3] == "李昌奇", f"#484 新版含数量列外协 Excel 导入准确（实际 {r_new[0][:5]}）")

        async with SessionLocal() as db:
            sup_id = (await db.execute(select(models.Supplier.id).limit(1))).scalar_one()
            ds_out = models.Datasheet(project_id=pidA, name="外协加工")
            db.add(ds_out)
            await db.flush()
            legacy_cols = ["名称", "图纸名称", "采购负责人", "供应商", "发出日期", "到货日期", "进度", "仓库", "备注", "库位", "预计到货"]
            lf = {}
            for idx, nm in enumerate(legacy_cols):
                fld = models.Field(datasheet_id=ds_out.id, name=nm, type="text", sort_order=idx)
                db.add(fld)
                lf[nm] = fld
            await db.flush()
            rec_o = models.Record(datasheet_id=ds_out.id, values={str(lf["名称"].id): "外协加工", str(lf["图纸名称"].id): "J01-轴"})
            db.add(rec_o)
            await db.flush()
            db.add(models.PurchaseItem(
                supplier_id=sup_id, project_code="2026-131A", item_name="J01-轴",
                source_sheet_id=ds_out.id, source_record_id=rec_o.id, qty=6, buyer_id=uid_buy,
            ))
            await db.commit()
            mig_res = await add_qty_column_to_outsource_sheets(db)
            chk(mig_res["added"] == 1 and mig_res["backfilled"] == 1, f"#484 存量外协表迁移补数量列并回填采购数量（实际 {mig_res}）")
            flds_after = (await db.execute(
                select(models.Field).where(models.Field.datasheet_id == ds_out.id).order_by(models.Field.sort_order)
            )).scalars().all()
            names_after = [f.name for f in flds_after]
            chk(names_after[:4] == ["名称", "图纸名称", "数量", "采购负责人"], f"#484 补列后顺序正确（实际 {names_after[:4]}）")
            qty_f = next(f for f in flds_after if f.name == "数量")
            rec_after = (await db.execute(select(models.Record).where(models.Record.id == rec_o.id))).scalar_one()
            chk((rec_after.values or {}).get(str(qty_f.id)) == 6, f"#484 回填数量值=6（实际 {rec_after.values}）")

        # #489/#490 详单手动标「完成/到货日期」但关联采购明细未点仓库收货：/board 与 /breakdown 同口径同步为已完成；
        # 拆单部分到货（仅自动回写「已到货」）则保留在途，直到全到或人工改「完成」
        async with SessionLocal() as db:
            sup_id = (await db.execute(select(models.Supplier.id).limit(1))).scalar_one()
            pSync = models.Project(code="2026-199S", name="同步测试设备", status="进行中")
            db.add(pSync)
            await db.flush()
            pidS = pSync.id
            db.add(models.DeptOrder(project_id=pidS, dept="design", status="done", worker_id=uid_des))
            ds_s = models.Datasheet(project_id=pidS, name="外协加工")
            db.add(ds_s)
            await db.flush()
            sf_nm = models.Field(datasheet_id=ds_s.id, name="名称", type="text", sort_order=0)
            sf_arr = models.Field(datasheet_id=ds_s.id, name="到货日期", type="date", sort_order=1)
            sf_prog = models.Field(datasheet_id=ds_s.id, name="进度", type="text", sort_order=2)
            db.add_all([sf_nm, sf_arr, sf_prog])
            await db.flush()
            # 行1：手工标「完成」，PI 未收货；行2：手工填到货日期，PI 未收货
            rs1 = models.Record(datasheet_id=ds_s.id, values={str(sf_nm.id): "轴套A", str(sf_prog.id): "完成"})
            rs2 = models.Record(datasheet_id=ds_s.id, values={str(sf_nm.id): "法兰B", str(sf_arr.id): "2026-12-23"})
            db.add_all([rs1, rs2])
            await db.flush()
            db.add_all([
                models.PurchaseItem(
                    supplier_id=sup_id, project_code="2026-199S", item_name="轴套A",
                    source_sheet_id=ds_s.id, source_record_id=rs1.id, buyer_id=uid_buy,
                    delivery_date=(cn_today - timedelta(days=12)).isoformat(),
                ),
                models.PurchaseItem(
                    supplier_id=sup_id, project_code="2026-199S", item_name="法兰B",
                    source_sheet_id=ds_s.id, source_record_id=rs2.id, buyer_id=uid_buy,
                    delivery_date=(cn_today - timedelta(days=12)).isoformat(),
                ),
            ])
            await db.commit()

        bd_s = (await c.get(f"/api/pipeline/{pidS}/breakdown", headers=H_mgr)).json()
        psec_s = next(s for s in bd_s["sections"] if s["key"] == "purchase")
        out_s = next(x for x in psec_s["items"] if x["key"] == "outsource")
        chk(out_s["state"] == "done" and out_s["done"] == 2 and out_s["total"] == 2 and out_s["in_progress"] == 0,
            f"#489/#490 详单标完成/到货日期后 breakdown 同步齐套（实际 {out_s}）")
        board_s = (await c.get("/api/pipeline/board", headers=H_mgr)).json()
        item_s = next(x for x in board_s["items"] if x["project_id"] == pidS)
        st_po_s = next(st for st in item_s["stages"] if st["key"] == "purchase")
        chk(st_po_s["state"] == "done", f"#489/#490 /board 外层采购站同步齐套（实际 {st_po_s}）")

        # 拆单部分到货（行3：pi1 已到货回写「已到货」，pi2 未到货）→ 不被回写掩盖，仍计在途
        async with SessionLocal() as db:
            sup_id = (await db.execute(select(models.Supplier.id).limit(1))).scalar_one()
            rs3 = models.Record(datasheet_id=ds_s.id, values={str(sf_nm.id): "拆单件C", str(sf_prog.id): "已到货", str(sf_arr.id): "2026-12-24"})
            db.add(rs3)
            await db.flush()
            db.add_all([
                models.PurchaseItem(
                    supplier_id=sup_id, project_code="2026-199S", item_name="拆单件C-1",
                    source_sheet_id=ds_s.id, source_record_id=rs3.id, buyer_id=uid_buy,
                    delivery_date=(cn_today - timedelta(days=10)).isoformat(), arrival_date="2026-12-24",
                ),
                models.PurchaseItem(
                    supplier_id=sup_id, project_code="2026-199S", item_name="拆单件C-2",
                    source_sheet_id=ds_s.id, source_record_id=rs3.id, buyer_id=uid_buy,
                    delivery_date=(cn_today - timedelta(days=10)).isoformat(),
                ),
            ])
            await db.commit()
        bd_s2 = (await c.get(f"/api/pipeline/{pidS}/breakdown", headers=H_mgr)).json()
        out_s2 = next(x for x in next(s for s in bd_s2["sections"] if s["key"] == "purchase")["items"] if x["key"] == "outsource")
        chk(out_s2["done"] == 2 and out_s2["in_progress"] == 1 and out_s2["state"] != "done",
            f"#489/#490 拆单部分到货不因自动回写已到货而误判齐套（实际 {out_s2}）")

    shutil.rmtree(tmp, ignore_errors=True)
    if FAIL:
        raise AssertionError(f"失败 {len(FAIL)} 项: {FAIL}")


def test_pipeline():
    asyncio.run(run_suite())


if __name__ == "__main__":
    test_pipeline()
    print("ALL PIPELINE TESTS PASSED")
