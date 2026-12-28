"""🆕 2026-07-27：单表导入 POST /api/datasheets/{did}/import-excel（设计部五表逐张上传）。
1. 只替换目标表：字段/行重建，同项目其他表（钣金装配）字段 id/行数据完全不动；
2. datasheet 本身 id/name/sort_order 保留，header_lines 更新，imported_at 更新；
3. 进度列空白自动填「进行中」，Excel 已填值保留不覆盖；
4. 模板对齐按目标表名（文件内 sheet 名叫 Sheet1 也按「标准件清单」模板排）；
5. 权限：未登录 401 / 无项目编辑权 403 / datasheet 不存在 404。
"""
import asyncio, os, sys, tempfile
from io import BytesIO

tmp = tempfile.mkdtemp(prefix="impsingle")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp}/test.db"
os.environ["FILES_DIR"] = f"{tmp}/files"
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.getcwd())

from openpyxl import Workbook
from sqlalchemy import select
from httpx import AsyncClient, ASGITransport
from app.main import app
from app.database import engine, SessionLocal, Base
from app.seed import seed
from app.data_migration import run_all, ensure_schema_columns
from app import models

FAIL = []
def chk(c, m):
    if not c: FAIL.append(m); print("FAIL:", m)

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# 标准件清单模板列序（map_excel_to_template 按位置映射，进度在第 9 列）
STD_HEADERS = ['项目', '规格型号', '数量', '材质', '品牌', '采购负责人', '订购日期', '到货日期', '进度']
BJ_HEADERS = ['名称', '图纸名称', '编号', '工艺1', '工艺1发出日期', '工艺1完成日期',
              '工艺2', '工艺2发出日期', '工艺2完成日期', '进度', '负责人签字', '备注', '库位']


def make_full_xlsx() -> bytes:
    """整导用：钣金装配 2 行 + 标准件清单 2 行（均无项目头）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "钣金装配"
    ws.append(BJ_HEADERS)
    ws.append(['A件', 'B01', 'X1', '', '', '', '', '', '', '完成', '', '', ''])
    ws.append(['B件', 'B02', 'X2', '', '', '', '', '', '', '', '', '', ''])
    ws2 = wb.create_sheet("标准件清单")
    ws2.append(STD_HEADERS)
    ws2.append(['旧件A', 'X', 1, '', '', '', '', '', '完成'])
    ws2.append(['旧件B', 'Y', 2, '', '', '', '', '', ''])
    bio = BytesIO()
    wb.save(bio)
    return bio.getvalue()


def make_single_xlsx() -> bytes:
    """单表导入用：sheet 名故意叫 Sheet1（验证按目标表名对齐模板），
    带 2 行项目头（验证 header_lines 更新）；进度列 完成/空白/None 三态。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(['同辉机械项目管理系统'])
    ws.append(['项目编号：IMP-S01'])
    ws.append(STD_HEADERS)
    ws.append(['螺栓M8', '8.8级', 100, '', '', '', '', '', '完成'])
    ws.append(['螺母M8', '8.8级', 50, '', '', '', '', '', ''])
    ws.append(['垫片', '标准', 200, '', '', '', '', '', None])
    bio = BytesIO()
    wb.save(bio)
    return bio.getvalue()


async def main():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await ensure_schema_columns(engine)
    async with SessionLocal() as db:
        await seed(db); await run_all(db)
        p = models.Project(code="IMP-S01", name="单表导入测试", status="进行中")
        db.add(p)
        await db.commit()
        pid = p.id

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        H = {"Authorization": f"Bearer {(await c.post('/api/auth/login', json={'username':'admin','password':'admin123'})).json()['access_token']}"}

        # ===== 0. 先整导（钣金装配 + 标准件清单）=====
        r = await c.post(f"/api/projects/{pid}/import-excel", headers=H,
                         files={"file": ("五表.xlsx", make_full_xlsx(), XLSX_MIME)})
        chk(r.status_code == 200, f"整导成功: {r.status_code} {r.text[:200]}")

        async with SessionLocal() as db:
            bj = (await db.execute(select(models.Datasheet).where(
                models.Datasheet.project_id == pid, models.Datasheet.name == "钣金装配"))).scalar_one()
            std = (await db.execute(select(models.Datasheet).where(
                models.Datasheet.project_id == pid, models.Datasheet.name == "标准件清单"))).scalar_one()
            bj_id = bj.id
            bj_fields = {f.id: f.name for f in (await db.execute(select(models.Field).where(
                models.Field.datasheet_id == bj.id))).scalars().all()}
            bj_recs = sorted(
                [tuple(sorted((r.values or {}).items())) for r in (await db.execute(
                    select(models.Record).where(models.Record.datasheet_id == bj.id))).scalars().all()]
            )
            std_id = std.id
            std_sort = std.sort_order
            std_old_imported_at = std.imported_at
            chk(std_old_imported_at is not None, "整导后标准件清单已有 imported_at")
            chk(std.header_lines is None, f"整导(无项目头)后 header_lines 为空: {std.header_lines!r}")

        # ===== 1. 权限：未登录 401 / 无编辑权 403 / 不存在 404 =====
        r = await c.post(f"/api/datasheets/{std_id}/import-excel",
                         files={"file": ("x.xlsx", make_single_xlsx(), XLSX_MIME)})
        chk(r.status_code == 401, f"未登录 401: {r.status_code}")
        rid = {x["code"]: x["id"] for x in (await c.get("/api/admin/roles", headers=H)).json()}
        r = await c.post("/api/admin/users", headers=H,
                         json={"username": "w1", "password": "pass123", "full_name": "w1", "role_id": rid["warehouse"]})
        assert r.status_code == 200, r.text
        Hw1 = {"Authorization": f"Bearer {(await c.post('/api/auth/login', json={'username':'w1','password':'pass123'})).json()['access_token']}"}
        # 系统默认给所有员工补 edit 成员关系（backfill_members_all_users_all_projects），
        # 把 w1 降为 view 成员 → user_can_edit_project=False → 403
        async with SessionLocal() as db:
            w1 = (await db.execute(select(models.User).where(models.User.username == "w1"))).scalar_one()
            m = (await db.execute(select(models.ProjectMember).where(
                models.ProjectMember.project_id == pid,
                models.ProjectMember.user_id == w1.id))).scalar_one()
            m.permission = "view"
            await db.commit()
        r = await c.post(f"/api/datasheets/{std_id}/import-excel", headers=Hw1,
                         files={"file": ("x.xlsx", make_single_xlsx(), XLSX_MIME)})
        chk(r.status_code == 403, f"只读成员无编辑权 403: {r.status_code} {r.text[:120]}")
        r = await c.post("/api/datasheets/999999/import-excel", headers=H,
                         files={"file": ("x.xlsx", make_single_xlsx(), XLSX_MIME)})
        chk(r.status_code == 404, f"datasheet 不存在 404: {r.status_code}")

        # ===== 2. 单表导入标准件清单 =====
        r = await c.post(f"/api/datasheets/{std_id}/import-excel", headers=H,
                         files={"file": ("标准件清单.xlsx", make_single_xlsx(), XLSX_MIME)})
        chk(r.status_code == 200, f"单表导入成功: {r.status_code} {r.text[:200]}")
        chk("标准件清单" in r.json().get("message", "") and "3" in r.json().get("message", ""),
            f"返回 message 带表名+行数: {r.json()}")

        async with SessionLocal() as db:
            std = (await db.execute(select(models.Datasheet).where(
                models.Datasheet.id == std_id))).scalar_one()
            # 2a. datasheet 本身保留 + imported_at/header_lines 更新
            chk(std.name == "标准件清单" and std.sort_order == std_sort,
                f"id/name/sort_order 保留: {std.id}/{std.name}/{std.sort_order}")
            chk(std.imported_at is not None and std.imported_at != std_old_imported_at,
                f"imported_at 更新: {std_old_imported_at} → {std.imported_at}")
            chk(std.header_lines is not None and "IMP-S01" in std.header_lines,
                f"header_lines 更新为项目头: {std.header_lines!r}")
            # 2b. 字段/行重建（SQLite 会复用刚删除的 rowid，不能比字段 id——
            #     用内容判定：行数据整体换新、字段按模板列序）
            fields = list((await db.execute(select(models.Field).where(
                models.Field.datasheet_id == std_id).order_by(models.Field.sort_order))).scalars().all())
            names = [f.name for f in fields]
            chk(names[0] == "项目" and "进度" in names and "预计到货" in names,
                f"按目标表名(标准件清单)模板对齐: {names}")
            pf = next(f for f in fields if f.name == "进度")
            xf = next(f for f in fields if f.name == "项目")
            recs = list((await db.execute(select(models.Record).where(
                models.Record.datasheet_id == std_id).order_by(models.Record.sort_order))).scalars().all())
            chk(len(recs) == 3, f"3 行入库: {len(recs)}")
            by_item = {r.values.get(str(xf.id)): (r.values.get(str(pf.id)) or "") for r in recs}
            chk(set(by_item) == {"螺栓M8", "螺母M8", "垫片"},
                f"旧行(旧件A/B)已替换为新行: {sorted(by_item)}")
            chk(by_item.get("螺栓M8") == "完成", f"已填值保留不覆盖: {by_item.get('螺栓M8')!r}")
            chk(by_item.get("螺母M8") == "进行中", f"空白填进行中(螺母): {by_item.get('螺母M8')!r}")
            chk(by_item.get("垫片") == "进行中", f"None 填进行中(垫片): {by_item.get('垫片')!r}")

            # ===== 3. 其他表（钣金装配）完全不动 =====
            bj_fields2 = {f.id: f.name for f in (await db.execute(select(models.Field).where(
                models.Field.datasheet_id == bj_id))).scalars().all()}
            bj_recs2 = sorted(
                [tuple(sorted((r.values or {}).items())) for r in (await db.execute(
                    select(models.Record).where(models.Record.datasheet_id == bj_id))).scalars().all()]
            )
            chk(bj_fields2 == bj_fields, "钣金装配字段 id/名称完全不动")
            chk(bj_recs2 == bj_recs, "钣金装配行数据完全不动")

        # ===== 4. 列表接口带出 imported_at（前端显示已导入日期）=====
        r = await c.get(f"/api/projects/{pid}/datasheets", headers=H)
        chk(r.status_code == 200, f"数据表列表: {r.status_code}")
        it = next((x for x in r.json() if x["name"] == "标准件清单"), None)
        chk(it is not None and it.get("imported") and it.get("imported_at"),
            f"列表返回 imported_at: {it}")

        # ===== 5. #488 多 sheet 工作簿上传到「外协加工」：自动匹配同名 sheet（不误取第 1 张钣金装配）=====
        from app.sheet_templates import SHEET_TEMPLATES, ELEC_PO_SHEET_NAME, ELEC_PO_COLUMNS
        async with SessionLocal() as db:
            wx_ds = models.Datasheet(project_id=pid, name="外协加工", sort_order=2)
            elec_ds = models.Datasheet(project_id=pid, name=ELEC_PO_SHEET_NAME, sort_order=100)
            db.add_all([wx_ds, elec_ds])
            await db.flush()
            wx_id, elec_id = wx_ds.id, elec_ds.id
            await db.commit()

        wb_multi = Workbook()
        ws_m0 = wb_multi.active
        ws_m0.title = "钣金装配"
        ws_m0.append(BJ_HEADERS)
        ws_m0.append(['误取件', 'BAD01', 'Z1', '', '', '', '', '', '', '', '', '', ''])
        ws_m1 = wb_multi.create_sheet("外协加工")
        ws_m1.append(['名称', '图纸名称', '数量', '采购负责人', '供应商', '发出日期', '到货日期', '进度'])
        ws_m1.append(['传动轴', 'DWG-WX-01', 6, '王芹', '精密机加厂', '2026-12-20', '', ''])
        ws_m1.append(['法兰盘', 'DWG-WX-02', 12, '王芹', '精密机加厂', '2026-12-20', '2026-12-26', '完成'])
        bio_multi = BytesIO()
        wb_multi.save(bio_multi)

        r = await c.post(f"/api/datasheets/{wx_id}/import-excel", headers=H,
                         files={"file": ("整本多表.xlsx", bio_multi.getvalue(), XLSX_MIME)})
        chk(r.status_code == 200, f"多 sheet 导入外协加工成功: {r.status_code} {r.text[:200]}")
        chk("自动匹配工作表" in r.json().get("message", "") and "外协加工" in r.json().get("message", ""),
            f"多 sheet 匹配提示正确: {r.json()}")
        async with SessionLocal() as db:
            wx_fields = list((await db.execute(select(models.Field).where(
                models.Field.datasheet_id == wx_id).order_by(models.Field.sort_order))).scalars().all())
            chk([f.name for f in wx_fields] == SHEET_TEMPLATES["外协加工"],
                f"外协加工列与模板一致(含数量): {[f.name for f in wx_fields]}")
            wx_by_name = {f.name: f for f in wx_fields}
            wx_recs = list((await db.execute(select(models.Record).where(
                models.Record.datasheet_id == wx_id).order_by(models.Record.sort_order))).scalars().all())
            chk(len(wx_recs) == 2, f"外协加工入库 2 行(非钣金装配 1 行): {len(wx_recs)}")
            chk(wx_recs[0].values.get(str(wx_by_name["名称"].id)) == "传动轴"
                and wx_recs[0].values.get(str(wx_by_name["数量"].id)) == 6
                and wx_recs[0].values.get(str(wx_by_name["进度"].id)) == "进行中",
                f"外协第1行字段值正确: {wx_recs[0].values}")
            chk(wx_recs[1].values.get(str(wx_by_name["进度"].id)) == "完成",
                f"外协第2行保留已完成: {wx_recs[1].values}")

        # ===== 6. #488 单表上传到「电工采购单」：别名列对齐到标准 12 列 ELEC_PO_COLUMNS =====
        wb_elec = Workbook()
        ws_e = wb_elec.active
        ws_e.title = "电工物料"
        ws_e.append(['同辉电工采购清单'])
        ws_e.append(['序号', '物料名称', '型号', '数量', '厂家', '备注'])
        ws_e.append([1, '西门子PLC', 'S7-1214C', 2, '西门子', '优先发货'])
        ws_e.append([2, '交流接触器', 'LC1D25', 8, '施耐德', ''])
        bio_elec = BytesIO()
        wb_elec.save(bio_elec)

        r = await c.post(f"/api/datasheets/{elec_id}/import-excel", headers=H,
                         files={"file": ("电工清单.xlsx", bio_elec.getvalue(), XLSX_MIME)})
        chk(r.status_code == 200, f"电工采购单导入成功: {r.status_code} {r.text[:200]}")
        async with SessionLocal() as db:
            efields = list((await db.execute(select(models.Field).where(
                models.Field.datasheet_id == elec_id).order_by(models.Field.sort_order))).scalars().all())
            chk([f.name for f in efields] == ELEC_PO_COLUMNS,
                f"电工采购单保持标准 12 列: {[f.name for f in efields]}")
            eby = {f.name: f for f in efields}
            chk(eby["数量"].type == "number", f"数量列类型 number: {eby['数量'].type}")
            chk(eby["订购日期"].type == "date" and eby["到货日期"].type == "date" and eby["预计到货"].type == "date",
                f"空日期列保持 date 类型: {eby['订购日期'].type}/{eby['到货日期'].type}/{eby['预计到货'].type}")
            erecs = list((await db.execute(select(models.Record).where(
                models.Record.datasheet_id == elec_id).order_by(models.Record.sort_order))).scalars().all())
            chk(len(erecs) == 2, f"电工采购单 2 行入库: {len(erecs)}")
            chk(erecs[0].values.get(str(eby["项目"].id)) == "西门子PLC"
                and erecs[0].values.get(str(eby["规格型号"].id)) == "S7-1214C"
                and erecs[0].values.get(str(eby["数量"].id)) == 2
                and erecs[0].values.get(str(eby["品牌"].id)) == "西门子"
                and erecs[0].values.get(str(eby["备注"].id)) == "优先发货"
                and erecs[0].values.get(str(eby["进度"].id)) == "进行中",
                f"电工第1行映射正确: {erecs[0].values}")

        # ===== 7. #488 单表重导保留按列名配置的 FieldPermission =====
        buyer_rid = rid["buyer"]
        async with SessionLocal() as db:
            std_fields = list((await db.execute(select(models.Field).where(
                models.Field.datasheet_id == std_id))).scalars().all())
            f_item = next(f for f in std_fields if f.name == "项目")
            f_buyer = next(f for f in std_fields if f.name == "采购负责人")
            db.add_all([
                models.FieldPermission(field_id=f_item.id, role_id=buyer_rid, can_view=True, can_edit=False),
                models.FieldPermission(field_id=f_buyer.id, role_id=buyer_rid, can_view=True, can_edit=True),
            ])
            await db.commit()
        r = await c.post(f"/api/datasheets/{std_id}/import-excel", headers=H,
                         files={"file": ("标准件重导.xlsx", make_single_xlsx(), XLSX_MIME)})
        chk(r.status_code == 200, f"标准件重导成功: {r.status_code}")
        async with SessionLocal() as db:
            std_fields2 = list((await db.execute(select(models.Field).where(
                models.Field.datasheet_id == std_id))).scalars().all())
            f_item2 = next(f for f in std_fields2 if f.name == "项目")
            f_buyer2 = next(f for f in std_fields2 if f.name == "采购负责人")
            p_item = (await db.execute(select(models.FieldPermission).where(
                models.FieldPermission.field_id == f_item2.id,
                models.FieldPermission.role_id == buyer_rid))).scalar_one_or_none()
            p_buyer = (await db.execute(select(models.FieldPermission).where(
                models.FieldPermission.field_id == f_buyer2.id,
                models.FieldPermission.role_id == buyer_rid))).scalar_one_or_none()
            chk(p_item is not None and p_item.can_view is True and p_item.can_edit is False,
                f"重导后「项目」字段权限保留: {p_item}")
            chk(p_buyer is not None and p_buyer.can_view is True and p_buyer.can_edit is True,
                f"重导后「采购负责人」字段权限保留: {p_buyer}")

    await engine.dispose()
    if FAIL:
        print(f"\n{len(FAIL)} 项失败"); sys.exit(1)
    print("PASSED")

asyncio.run(main())
