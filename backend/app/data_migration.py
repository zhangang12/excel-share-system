"""存量数据迁移：启动时一次性运行，所有函数必须幂等。

这里只处理"业务规则变更带来的存量数据修正"，
不做 schema 改动（schema 由 Base.metadata.create_all 负责）。
"""
import json
import logging
import re
from sqlalchemy import func, select, inspect, text, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession, AsyncEngine

from . import models
from .production_quality import completed_assembly_conditions

log = logging.getLogger("data_migration")


# ---------- 🆕 v3 schema 补列（create_all 只建新表、不给已有表加列） ----------
# 表名 -> [(列名, DDL 类型片段)]；ADD COLUMN 在 SQLite 与 PostgreSQL 均支持，幂等：已存在跳过
_NEW_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "roles": [("can_push", "BOOLEAN DEFAULT FALSE")],
    # 🆕 助手问答日志的分析维度。原来只能查责（谁问了什么），分析不动 ——
    #    看不出多轮里问了几遍、有没有被中途放弃、明细是不是被截断了。
    #    存量行这些列为 NULL，统计时要按 NULL 排除，别当成 0。
    "agent_chat_logs": [("session_id", "VARCHAR(36)"), ("turn", "INTEGER"),
                        ("outcome", "VARCHAR(16)"), ("tool_rounds", "INTEGER"),
                        ("result_count", "INTEGER"), ("result_shown", "INTEGER"),
                        ("rendered", "BOOLEAN"), ("answer_chars", "INTEGER")],
    "employee_salary_monthly": [("personal_tax", "FLOAT DEFAULT 0")],  # 🆕 #248 个税扣款
    "management_todos": [("due_date", "VARCHAR(10)")],                 # 🆕 #251 管理层设定的截止日期
    "users": [("wxid", "VARCHAR(64)"), ("can_export", "BOOLEAN DEFAULT FALSE"),
              ("hidden_tabs", "JSON"),   # 🆕 #7 按账号隐藏的二级菜单tab
              ("grant_menus", "JSON"),   # 🆕 反馈#268 按账号额外开通的管理组菜单(字典设置)
              ("menus", "JSON"),         # 🆕 一级菜单按账号配置(角色矩阵废除,存量由 backfill_user_menus 回填)
              ("deputy_uid", "INTEGER")],  # 🆕 审批代理人(OA 审批链指定到人后，本人不在时的兜底)
    # 🆕 OA 审批链「指定到人」：配置层 + 在途单快照。
    #   activated_at 记这一步是什么时候轮到的——代理人要"本人 N 天没处理才接手"，得从这天起算。
    #   存量行为 NULL：配置层 NULL = 仍按角色审批（老行为不变）；
    #   在途单的 activated_at 为 NULL 时按「无限久以前」处理会让代理人立刻接手，
    #   所以判定处必须把 NULL 当成"还没开始计时"，见 oa_router._deputy_can_act。
    "oa_approval_steps": [("approver_user_id", "INTEGER")],
    # 🆕 部门 → 成本科目（销售成本/售后成本/制造费用/管理费用）
    "departments": [("cost_center", "VARCHAR(16)")],
    # ⚠️ activated_at 必须是 **TIMESTAMPTZ**：模型声明的是 DateTime(timezone=True)，
    #    写进去的是带时区的 UTC 值。建成不带时区的 TIMESTAMP 的话，Postgres 会按
    #    会话时区做一次转换，代理人那 3 天的门槛就会整体偏掉时区差（Asia/Shanghai 差 8 小时）。
    #    已经建成不带时区的库由下面 _WIDEN_COLUMNS 里那条 ALTER 修正。
    "oa_request_steps": [("approver_user_id", "INTEGER"), ("activated_at", "TIMESTAMPTZ")],
    "datasheets": [
        ("imported_at", "TIMESTAMP"),       # P-16 四表导入标记
        ("done_flag", "BOOLEAN DEFAULT FALSE"),  # §十七 装配前置完成标记
        ("done_at", "TIMESTAMP"),
    ],
    "attachments": [("kind", "VARCHAR(32)"),      # 附件业务内细分
                    ("pushed", "BOOLEAN DEFAULT TRUE"),   # 🆕 #303 上传与推送分离(存量=已推送,行为不变)
                    ("pushed_at", "TIMESTAMP")],  # 🆕 #338 推送时间(下游排序用)；存量见 backfill_attachment_pushed_at
    "wh_materials": [("material_grade", "VARCHAR(32)"), ("custom_values", "JSON"),
                     ("unit_price", "FLOAT"),   # 🆕 材质（字典管理）+ 自定义字段值 + 需求三 参考单价
                     # ⚠️ 同上：category_id 原来另起了一个 "wh_materials" 键，被覆盖掉了
                     ("category_id", "INTEGER")],               # 🆕 物料编码分类(细分类叶子)
    "produce_group_tasks": [
        ("worker_id", "INTEGER"), ("due_date", "VARCHAR(10)"),
        ("quality_queued", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("quality_done_at", "TIMESTAMPTZ"), ("quality_done_by", "INTEGER"),
    ],
    "dept_orders": [
        ("design_done_flag",   "BOOLEAN DEFAULT FALSE"),  # 🆕 设计完成第一步标记
        ("electric_done_flag", "BOOLEAN DEFAULT FALSE"),  # 电工三步流第二步：电路完成
        ("ship_prep_done",     "BOOLEAN DEFAULT FALSE"),  # 🆕 #5 设计部发货准备完成标记
        # 🆕 电工部三步流：主板完成（结考核）+ 电路完成日
        #   存量单子 mainboard_done_flag 默认 FALSE，见 backfill_electric_mainboard
        ("mainboard_done_flag", "BOOLEAN DEFAULT FALSE"),
        ("wire_done_date",      "VARCHAR(10)"),
    ],
    # 🆕 #395 财务标记已付款时的备注 + 付款时间（回单走 attachments/oa_request，不占列）
    "oa_requests": [("pay_note", "TEXT"), ("pay_at", "TIMESTAMPTZ")],
    "aftersales": [("reject_reason", "TEXT"),
                   ("kind", "VARCHAR(16) DEFAULT 'aftersales'"),
                   ("project_name", "VARCHAR(128)"),  # 🆕 #98 驳回原因 + 需求一 登记类型 + #158 历史项目名
                   # 🆕 售后登记自带报销：审批通过后的报销支腿(刻意不并进 status，见 models.AfterSales)
                   # ⚠️ 必须并进这一条，不能另起一个 "aftersales" 键——
                   #    dict 字面量里重复的键后者覆盖前者，另起的那条会被静默丢掉、列压根不会补。
                   ("pay_status", "VARCHAR(16)"), ("pay_note", "TEXT"),
                   ("pay_by", "INTEGER"), ("pay_at", "TIMESTAMPTZ"),
                   # 🆕 反馈#444 出差出发/结束时间（北京时间「YYYY-MM-DD HH:MM」）
                   ("trip_start", "VARCHAR(16)"), ("trip_end", "VARCHAR(16)")],
    # 🆕 反馈#445 费用行多张发票 / 几行共用发票 / 没发票附付款记录
    "aftersales_items": [("invoice_file_ids", "JSON"), ("pay_proof_file_ids", "JSON")],
    "suppliers": [("created_by", "INTEGER")],      # 🆕 需求五 建档采购员（谁建谁看）
    "user_feedback": [                             # 🆕 系统回信（处理意见回复）
        ("reply", "TEXT"),
        ("replied_at", "TIMESTAMP"),
        ("replied_by", "INTEGER"),
        ("reply_read", "BOOLEAN DEFAULT FALSE"),
    ],
    "sales_ledger": [                              # 🆕 预付/发货前付收款批注(支持插入时间戳)
        ("prepay_note", "TEXT"),
        ("before_ship_note", "TEXT"),
        ("balance_note", "TEXT"),                  # 🆕 反馈#233 尾款到账批注
        ("balance_contract", "FLOAT"),             # 🆕 #332 清零前的合同尾款额（删批注可回填）

        ("invoice_batch_id", "INTEGER"),           # 🆕 合并开票批次号(同客户多项目合并)
        ("void_state", "VARCHAR(20)"),             # 🆕 订单作废流: applying/voided
        ("void_reason", "TEXT"),                   # 🆕 作废原因
        ("order_state", "VARCHAR(20)"),            # 🆕 下单审批流: pending/draft
        ("order_type", "VARCHAR(16)"),             # 🆕 调货订单 / 工厂制作订单
    ],
    "shipments": [                                 # 🆕 发货清单：设计推送仓库→仓库备货完成→物流可见
        ("packlist_status", "VARCHAR(16) DEFAULT 'none'"),
        ("packlist_requested_at", "TIMESTAMP"),
        ("packlist_requested_by", "INTEGER"),
        ("packlist_ready_at", "TIMESTAMP"),
        ("packlist_ready_by", "INTEGER"),
        ("receiver_company", "VARCHAR(128)"),   # 🆕 收货单位
        ("freight_cost", "FLOAT"),              # 🆕 #201 物料运输费
        ("freight_payer", "VARCHAR(8)"),        # 🆕 #201 我方/到付
        ("freight_note", "VARCHAR(128)"),
        ("shipment_note", "TEXT"),
    ],
    "attendance_monthly": [                     # 🆕 #239 迟到/早退/缺卡次数(是否全勤由三者+请假/出勤自动推导)
        ("late_count", "INTEGER DEFAULT 0"),
        ("early_leave_count", "INTEGER DEFAULT 0"),
        ("missing_card_count", "INTEGER DEFAULT 0"),
    ],
    "employees": [
        ("emp_no", "VARCHAR(16)"),              # 🆕 #202 企业工号(自增,离职不回收)
        ("emergency_contact_phone", "VARCHAR(32)"),  # 🆕 紧急联系人电话
    ],
    "purchase_items": [                            # 🆕 采购单号（同一供应商多零件行共享一个采购单）
        ("po_no", "VARCHAR(32)"),
        ("arrival_date", "VARCHAR(10)"),           # 🆕 到货日期（仓库收货填）
        ("payment_method", "VARCHAR(16)"),         # 🆕 付款方式
        ("prepay_ratio", "FLOAT"),                 # 🆕 预付比例(%)，仅现金预付/对公预付时有意义
        ("source_sheet_id", "INTEGER"),            # 🆕 来源数据表（清单→采购单）
        ("source_record_id", "INTEGER"),           # 🆕 来源行
        ("brand", "VARCHAR(64)"),                  # 🆕 品牌（下单时逐行选/填）
        ("material_grade", "TEXT"),                # #463 下单时的材质
        ("custom_values", "JSON"),                 # 🆕 R6 自定义字段值（存量行为空）
        ("invoice_no", "VARCHAR(64)"),             # 🆕 需求十三 开票号
        # ⚠️ 下面三列原来另起了一个 "purchase_items" 键——dict 字面量里重复的键
        #    后者覆盖前者，**上面这一整批列当时其实压根没被补过**。生产上它们碰巧
        #    都在（是重复键出现之前补的），但拿旧备份恢复一次就会缺列炸掉。
        #    已合并；`tests/test_schema_columns_no_dup.py` 会盯着不让再出现重复键。
        ("is_stock", "BOOLEAN DEFAULT TRUE"),      # 🆕 备货标记(存量默认只入库,保持旧行为)
        ("stock_location", "VARCHAR(64)"),         # 🆕 库位(采购下单填,收货按此入库)
        ("expected_arrival", "VARCHAR(10)"),       # 🆕 预计到货日期(采购下单填,选填;到期未到货每日提醒)
        ("invoice_date", "VARCHAR(10)"),           # 🆕 开票日期（模型原始列，补登记防存量库缺列）
        ("is_kit", "BOOLEAN DEFAULT FALSE"),       # 🆕 成套采购：是否成套明细
        ("kit_parts", "JSON"),                     # 🆕 成套采购：套内零件清单(BOM,描述性)
    ],
    "payment_requests": [
        ("pay_voucher_file_id", "INTEGER"),        # 🆕 付款凭证附件
        ("reject_stage", "VARCHAR(16)"),           # 🆕 驳回环节 approve/withdraw/pay
        ("rejected_by", "INTEGER"),                # 🆕 驳回人（不复用审批人字段）
        ("rejected_at", "TIMESTAMP"),
        ("bank_account_id", "INTEGER"),            # 🆕 #426 指定收款账号（空=默认）
        ("paid_bank_name", "VARCHAR(128)"),        # 🆕 #426 付款时实际账号快照
        ("paid_bank_account", "VARCHAR(64)"),
    ],
    "purchase_requests": [
        ("buyer_id", "INTEGER"),                   # 🆕 #2 采购申请指定采购员（存量表补列）
        ("need_date", "VARCHAR(10)"),              # 🆕 #401 需求时间（采购据此排期/凑单）
    ],
    "wh_txns": [                                   # 🆕 库存金额/成本 + 采购收货自动入库来源
        ("unit_price", "FLOAT"),
        ("amount", "FLOAT"),
        ("purchase_item_id", "INTEGER"),
        ("location", "VARCHAR(64)"),        # 🆕 库位(入=放到哪/出=从哪领)
    ],
}


# 表名 -> [(列名, 新类型)]：存量列类型不够长，需要真的 ALTER TYPE（跟"补新列"不是一回事）。
# 只有 Postgres 需要跑——SQLite 本来就不检查 VARCHAR 长度，字符串多长都能塞进去，
# 这也是 supplier_category(17字符) 超过 VARCHAR(16) 这个 bug 在沙箱(SQLite)里一直没暴露的原因。
_WIDEN_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "material_dict": [("dtype", "VARCHAR(32)")],
}

# #158：存量 PG 库把这些列的 NOT NULL 去掉（SQLite 无需，create_all 已按模型建为可空）。幂等。
_DROP_NOTNULL: dict[str, list[str]] = {
    "aftersales": ["project_id"],   # 以往项目允许只填名称，project_id 置空
}


async def ensure_schema_columns(engine: AsyncEngine) -> int:
    """启动时在 create_all 之后、seed 之前运行：给存量表补新增列/放宽列类型。幂等。"""
    added = 0

    def _existing_cols(sync_conn, table: str) -> set[str]:
        insp = inspect(sync_conn)
        if table not in insp.get_table_names():
            return set()
        return {c["name"] for c in insp.get_columns(table)}

    async with engine.begin() as conn:
        for table, cols in _NEW_COLUMNS.items():
            existing = await conn.run_sync(_existing_cols, table)
            if not existing:
                continue  # 表还不存在（全新库），create_all 已含新列
            for col, ddl in cols:
                if col in existing:
                    continue
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                added += 1
                log.info("[ensure_schema_columns] %s.%s 已补列", table, col)
        if engine.dialect.name == "postgresql":
            for table, cols in _WIDEN_COLUMNS.items():
                existing = await conn.run_sync(_existing_cols, table)
                if not existing:
                    continue
                for col, new_type in cols:
                    if col not in existing:
                        continue
                    await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE {new_type}"))
                    log.info("[ensure_schema_columns] %s.%s 类型已放宽为 %s", table, col, new_type)
            for table, cols in _DROP_NOTNULL.items():
                existing = await conn.run_sync(_existing_cols, table)
                if not existing:
                    continue
                for col in cols:
                    if col not in existing:
                        continue
                    await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {col} DROP NOT NULL"))
                    log.info("[ensure_schema_columns] %s.%s 已去除 NOT NULL", table, col)
    return added


async def ensure_indexes(engine: AsyncEngine) -> int:
    """给**存量表**补上模型里声明了 index=True、库里却没有的索引。幂等。

    为什么需要：`Base.metadata.create_all` 只对**还不存在的表**建索引。给一张已经上线的
    表新加 `index=True`，本地全新库跑出来一切正常（表是新建的），生产上那张表早就存在，
    索引**永远不会被创建**——代码里写着有索引，线上其实全是顺序扫描，而且没有任何报错。
    2026-08-15 查仓库性能时发现生产上这样缺了 23 个，包括 purchase_items.source_sheet_id
    （物料需求每张清单都要按它查一次）和 wh_txns.purchase_item_id。

    ⚠️ 逐个索引单开事务 + 各自 try：某一条建失败（最典型是**唯一索引撞上存量重复数据**）
       只跳过它并告警，不能把整个启动流程带崩——启动挂了就是全站 502。
    """
    from sqlalchemy import inspect as sa_inspect
    from .database import Base
    from . import models  # noqa: F401  确保所有表都已注册到 metadata

    def _missing(sync_conn) -> list:
        insp = sa_inspect(sync_conn)
        have_tables = set(insp.get_table_names())
        out = []
        for t in Base.metadata.sorted_tables:
            if t.name not in have_tables:
                continue   # 全新表，create_all 已经带上索引了
            # 已有的"列组合"——唯一约束/主键也能顶替单列索引的作用，别重复建
            covered = {tuple(i["column_names"]) for i in insp.get_indexes(t.name)}
            covered.add(tuple(insp.get_pk_constraint(t.name).get("constrained_columns") or []))
            for uc in insp.get_unique_constraints(t.name):
                covered.add(tuple(uc["column_names"]))
            for ix in t.indexes:
                if tuple(c.name for c in ix.columns) not in covered:
                    out.append(ix)
        return out

    async with engine.connect() as conn:
        missing = await conn.run_sync(_missing)
    created = 0
    for ix in missing:
        try:
            async with engine.begin() as conn:
                await conn.run_sync(lambda sc, _ix=ix: _ix.create(sc, checkfirst=True))
            created += 1
            log.info("[ensure_indexes] 已补索引 %s", ix.name)
        except Exception as e:   # noqa: BLE001  单个索引失败不能影响启动
            log.warning("[ensure_indexes] 补索引 %s 失败（跳过）：%s", ix.name, e)
    if created:
        log.info("[ensure_indexes] 共补建 %d 个索引", created)
    return created



async def fix_oa_activated_at_tz(db: AsyncSession) -> dict:
    """把 oa_request_steps.activated_at 从「不带时区」改成 TIMESTAMPTZ（仅 Postgres）。

    为什么要单独写而不塞进 _WIDEN_COLUMNS：那个字典**每次启动都无条件执行 ALTER**。
    `USING activated_at AT TIME ZONE 'UTC'` 对已经是 timestamptz 的列再跑一次，
    会先把它当本地时间摘成 naive、再按会话时区读回去——**每启动一次就整体挪一个时区差**。
    所以这里必须先查当前类型，只有确实是 without time zone 才动。

    背景：首版补列的 DDL 写的是 TIMESTAMP，而模型声明的是 DateTime(timezone=True)。
    写进去的是带时区的 UTC 值，列不带时区的话代理人那 3 天门槛会整体偏一个时区差
    （Asia/Shanghai 差 8 小时）。
    """
    if db.bind is None or db.bind.dialect.name != "postgresql":
        return {"altered": 0, "reason": "非 Postgres，create_all 已按模型建对"}
    r = await db.execute(text(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name='oa_request_steps' AND column_name='activated_at'"))
    row = r.first()
    if not row:
        return {"altered": 0, "reason": "列还不存在"}
    if row[0] != "timestamp without time zone":
        return {"altered": 0, "reason": f"已是 {row[0]}，不动"}
    await db.execute(text(
        "ALTER TABLE oa_request_steps ALTER COLUMN activated_at "
        "TYPE TIMESTAMPTZ USING activated_at AT TIME ZONE 'UTC'"))
    await db.commit()
    log.info("[fix_oa_activated_at_tz] activated_at 已改为 TIMESTAMPTZ（存量值按 UTC 解释）")
    return {"altered": 1}



async def split_payment_doc_type(db: AsyncSession) -> dict:
    """把旧的「付款申请」拆成对公/现金两类，并**把审批链复制过去**。

    反馈 2026-08-07（杨坛）：「OA审批里面的付款申请分成两个：对公付款申请和现金付款申请，
    因为涉及到的付款审批流程不一样」。

    ⚠️ 光加两个单据类型是不够的：新类型没有审批链，一提交就被
       「尚未配置审批流程」挡住——功能上线即不可用。所以要把旧 payment 的链
       复制到两个新类型（只在新类型还没有链时复制），让两边立刻能用，
       杨坛再去把现金那条改成他要的短流程。
    ⚠️ 旧的 payment **停用不删**：在途的旧单还要走完，删了历史单据就没了类型名。
    """
    old = (await db.execute(select(models.OaDocTypeDict)
                            .where(models.OaDocTypeDict.key == "payment"))).scalar_one_or_none()
    if not old:
        return {"skipped": "没有旧的 payment 类型"}

    copied = 0
    for new_key in ("payment_public", "payment_cash"):
        exists_new = (await db.execute(select(func.count(models.OaApprovalStep.id))
                                       .where(models.OaApprovalStep.doc_type == new_key))).scalar() or 0
        if exists_new:
            continue
        steps = list((await db.execute(select(models.OaApprovalStep)
                                       .where(models.OaApprovalStep.doc_type == "payment"))).scalars().all())
        for st in steps:
            db.add(models.OaApprovalStep(
                department_id=st.department_id, doc_type=new_key, step_order=st.step_order,
                approver_role=st.approver_role, approver_user_id=st.approver_user_id,
                step_label=st.step_label, enabled=st.enabled))
            copied += 1

    disabled = False
    if old.enabled:
        old.enabled = False       # 停用不删：在途旧单要走完，历史单据也要留着类型名
        disabled = True
    if copied or disabled:
        await db.commit()
        log.info("[split_payment_doc_type] 复制审批链 %d 条到对公/现金；旧 payment 已停用=%s",
                 copied, disabled)
    return {"copied": copied, "old_disabled": disabled}


async def backfill_empty_project_members(db: AsyncSession) -> int:
    """对"还没添加任何成员的活跃项目"，回填全员 edit 权限。

    - 候选用户：is_active=true 且 role 不是 admin/manager
      （admin/manager 在权限层自动拥有所有项目，不需要塞 member 列表）
    - 已有成员的项目保持不动（尊重已做的精细化配置）
    - 已软删的项目跳过（这些会被另一个 migration 清掉）
    - 幂等：再次运行不会重复添加
    """
    res = await db.execute(
        select(models.User).join(models.Role).where(
            models.User.is_active == True,
            models.Role.code.notin_(("admin", "manager")),
        )
    )
    candidates = res.scalars().all()
    if not candidates:
        return 0

    res = await db.execute(
        select(models.Project).where(models.Project.is_deleted == False)
    )
    projects = res.scalars().all()
    if not projects:
        return 0

    # 已经有任何成员的项目集合
    res = await db.execute(select(models.ProjectMember.project_id).distinct())
    projects_with_members = {r[0] for r in res.all()}

    empty_projects = [p for p in projects if p.id not in projects_with_members]
    if not empty_projects:
        return 0

    added = 0
    for p in empty_projects:
        for u in candidates:
            db.add(models.ProjectMember(
                project_id=p.id, user_id=u.id, permission="edit"
            ))
            added += 1

    await db.commit()
    log.info(
        "[backfill_empty_project_members] 回填 %d 条 (无成员项目 %d 个 × 候选用户 %d 个)",
        added, len(empty_projects), len(candidates),
    )
    return added


async def backfill_members_all_users_all_projects(db: AsyncSession) -> dict:
    """确保每个 active 非 admin/manager 用户都是每个 active 项目的成员。

    修复「项目先建好、用户后创建」导致的新用户缺存量项目权限问题。
    比 backfill_empty_project_members 更彻底（后者只处理 0 成员的项目，
    无法把后建的用户补进已有成员的项目）。

    - 已存在的 (项目,用户) 成员关系不动（尊重已配置的 view/edit）
    - 只新增缺失的，权限默认 edit
    - 幂等：补齐后再次运行命中不到缺失项
    """
    res = await db.execute(
        select(models.User.id).join(models.Role).where(
            models.User.is_active == True,
            models.Role.code.notin_(("admin", "manager")),
        )
    )
    user_ids = [r[0] for r in res.all()]
    res = await db.execute(
        select(models.Project.id).where(models.Project.is_deleted == False)
    )
    pids = [r[0] for r in res.all()]
    if not user_ids or not pids:
        return {"added": 0}

    res = await db.execute(
        select(models.ProjectMember.project_id, models.ProjectMember.user_id)
    )
    existing = {(p, u) for p, u in res.all()}

    added = 0
    for pid in pids:
        for uid in user_ids:
            if (pid, uid) in existing:
                continue
            db.add(models.ProjectMember(
                project_id=pid, user_id=uid, permission="edit"
            ))
            added += 1

    if added:
        await db.commit()
        log.info(
            "[backfill_members_all_users_all_projects] 补 %d 条成员关系"
            "（%d 用户 × %d 项目 全覆盖）",
            added, len(user_ids), len(pids),
        )
    return {"added": added}


async def cleanup_deleted_project_data(db: AsyncSession) -> dict:
    """清理软删项目（is_deleted=true）挂着的孤儿数据。

    - 项目本身保留（is_deleted=true 是审计追溯需要）
    - 显式删整条链：datasheets / fields / records / field_permissions / project_members
    - 幂等：没有孤儿数据时是空操作
    """
    # 避免循环 import：函数内 import
    from .routers.projects_router import _purge_project_derived_data

    res = await db.execute(
        select(models.Project.id).where(models.Project.is_deleted == True)
    )
    deleted_pids = [r[0] for r in res.all()]
    if not deleted_pids:
        return {"projects": 0}

    counts = await _purge_project_derived_data(db, deleted_pids)
    await db.commit()

    if any(counts.values()):
        log.info(
            "[cleanup_deleted_project_data] 清理 %d 个软删项目的孤儿数据：%s",
            len(deleted_pids), counts,
        )
    return {"projects": len(deleted_pids), **counts}


async def cleanup_rownum_fields(db: AsyncSession) -> dict:
    """清理存量数据中"序号"字段（与表格自带 # 列重复）。

    严格条件 —— 同时满足才删，避免误伤业务数据：
    1. 字段名 ∈ {"序号", "#", "No", "No.", "序", "行号", "Index"}（大小写不敏感）
    2. 该字段在所有 records 里的值是 1, 2, 3, ..., n 连续整数（允许空）

    删除字段时连带 field_permissions 一起清掉；records.values 里的对应 key
    保留（前端按 field.id 取值，字段已不存在就不显示，无害）。
    """
    from .routers.excel_router import ROWNUM_FIELD_NAMES, _is_rownum_column

    res = await db.execute(select(models.Field))
    all_fields = res.scalars().all()
    candidates = [
        f for f in all_fields
        if (f.name or "").strip().lower() in ROWNUM_FIELD_NAMES
    ]
    if not candidates:
        return {"deleted": 0, "kept": 0}

    # 拉所有相关 record 的 values，判断各 candidate 的列值
    from sqlalchemy import delete as sql_delete
    ds_ids = list({f.datasheet_id for f in candidates})
    res = await db.execute(
        select(models.Record).where(models.Record.datasheet_id.in_(ds_ids))
    )
    records_by_ds: dict[int, list[models.Record]] = {}
    for r in res.scalars().all():
        records_by_ds.setdefault(r.datasheet_id, []).append(r)
    for rs in records_by_ds.values():
        rs.sort(key=lambda r: (r.sort_order, r.id))

    to_delete_field_ids: list[int] = []
    kept = 0
    for f in candidates:
        rs = records_by_ds.get(f.datasheet_id, [])
        col_values = [(r.values or {}).get(str(f.id)) for r in rs]
        if _is_rownum_column(col_values):
            to_delete_field_ids.append(f.id)
        else:
            kept += 1

    if to_delete_field_ids:
        await db.execute(sql_delete(models.FieldPermission).where(
            models.FieldPermission.field_id.in_(to_delete_field_ids)
        ))
        await db.execute(sql_delete(models.Field).where(
            models.Field.id.in_(to_delete_field_ids)
        ))
        await db.commit()
        log.info(
            "[cleanup_rownum_fields] 删除 %d 个冗余的'序号'字段（%d 个保留为业务数据）",
            len(to_delete_field_ids), kept,
        )

    return {"deleted": len(to_delete_field_ids), "kept": kept}


async def backfill_project_header_from_datasheets(db: AsyncSession) -> int:
    """从老项目的 datasheet.header_lines 解析"项目头"字段，回填到 Project.extra。

    项目头列：数量 / 制表日期 / 销售 / 设计师 / 电器 / 下单日期 / 交货日期
    （项目编号、设备名称已经在 Project.code/name；货期/已过/倒计时是派生不存）

    规则：
    - 只处理还没有任何 __h__* key 的项目（防止覆盖手填值）
    - 用项目的第一个 datasheet 的 header_lines（项目内各 sheet 头一致）
    - header_lines 是 JSON 字符串 list[list[str]]：[公司标题, 表头行, 值行, ...]
    - 按列名精确匹配（trim）；找不到的列留空
    """
    from .routers.projects_router import HEADER_KEY_PREFIX

    HEADER_FIELDS = ['数量', '制表日期', '销售', '设计师', '电器', '下单日期', '交货日期']

    res = await db.execute(
        select(models.Project).where(models.Project.is_deleted == False)
    )
    projects = res.scalars().all()
    if not projects:
        return 0

    updated_count = 0
    cells_added = 0

    for p in projects:
        extra = dict(p.extra or {})
        # 已有任何 __h__* key 的项目，认为已迁移过 / 用户已手填 → 跳过
        if any(isinstance(k, str) and k.startswith(HEADER_KEY_PREFIX) for k in extra.keys()):
            continue

        # 找该项目的第一个 datasheet（按 sort_order）
        res = await db.execute(
            select(models.Datasheet).where(models.Datasheet.project_id == p.id)
            .order_by(models.Datasheet.sort_order, models.Datasheet.id).limit(1)
        )
        d = res.scalar_one_or_none()
        if not d or not d.header_lines:
            continue

        try:
            lines = json.loads(d.header_lines)
        except Exception:
            continue
        if not isinstance(lines, list) or len(lines) < 3:
            continue
        header_row = lines[1] if isinstance(lines[1], list) else []
        value_row = lines[2] if isinstance(lines[2], list) else []
        if not header_row or not value_row:
            continue

        # 表头列名 → 列索引
        col_idx_by_name: dict[str, int] = {}
        for i, h in enumerate(header_row):
            name = str(h or '').strip()
            if name and name not in col_idx_by_name:
                col_idx_by_name[name] = i

        added_for_this_project = 0
        for fname in HEADER_FIELDS:
            i = col_idx_by_name.get(fname)
            if i is None or i >= len(value_row):
                continue
            v = value_row[i]
            v_str = str(v).strip() if v is not None else ''
            if v_str and v_str not in ('-', '/'):  # 空值或占位符跳过
                extra[f'{HEADER_KEY_PREFIX}{fname}'] = v_str
                added_for_this_project += 1

        if added_for_this_project > 0:
            p.extra = extra
            updated_count += 1
            cells_added += added_for_this_project

    if updated_count:
        await db.commit()
        log.info(
            "[backfill_project_header_from_datasheets] 从 datasheet.header_lines 回填了 "
            "%d 个项目 / 共 %d 个字段",
            updated_count, cells_added,
        )
    return updated_count


async def cleanup_filler_columns(db: AsyncSession) -> dict:
    """清理存量数据中"列N"格式的空白填充列。

    背景：早期导入时 Excel 文件本身宽度大（如 35 列）但用户只填了前
    N 列；或合并单元格被错误填充塞进了表头位置 → 后面会被 fallback
    成"列N"自动命名。这些字段不仅撑宽表格，还会让 align_known_sheet_*
    数据迁移按位置重命名时整体错位。

    判定条件 —— 满足任一即删（更激进，因为这些字段本就来自空标头位置）：
    1. 字段名匹配 ^列\\d+$（系统自动 fallback 命名）
    2. 即使该字段有数据（可能是合并单元格脏数据），也删除：
       原因是 fallback 名说明 Excel 那位置原本没有列名，
       字段意义不明确，数据可能是错位/合并填充导致的副产物
    """
    import re as _re
    from sqlalchemy import delete as sql_delete
    FALLBACK_RE = _re.compile(r'^列\d+$')

    res = await db.execute(select(models.Field))
    all_fields = res.scalars().all()
    candidates = [f for f in all_fields if FALLBACK_RE.match((f.name or '').strip())]
    if not candidates:
        return {"deleted": 0, "with_data": 0}

    # 统计有数据的"列N"字段数（仅供日志，全部都删）
    ds_ids = list({f.datasheet_id for f in candidates})
    res = await db.execute(
        select(models.Record).where(models.Record.datasheet_id.in_(ds_ids))
    )
    records_by_ds: dict[int, list] = {}
    for r in res.scalars().all():
        records_by_ds.setdefault(r.datasheet_id, []).append(r)

    with_data = 0
    to_delete: list[int] = [f.id for f in candidates]
    for f in candidates:
        rs = records_by_ds.get(f.datasheet_id, [])
        for r in rs:
            v = (r.values or {}).get(str(f.id))
            if v not in (None, '', '-'):
                with_data += 1
                break

    await db.execute(sql_delete(models.FieldPermission).where(
        models.FieldPermission.field_id.in_(to_delete)
    ))
    await db.execute(sql_delete(models.Field).where(
        models.Field.id.in_(to_delete)
    ))
    await db.commit()
    log.info(
        '[cleanup_filler_columns] 删除 %d 个"列N"空白填充列（其中 %d 个含数据但来自空标头位置，删除以避免后续 align 错位）',
        len(to_delete), with_data,
    )
    return {"deleted": len(to_delete), "with_data": with_data}


async def rename_known_sheets_v3(db: AsyncSession) -> dict:
    """🆕 2026-06-19 存量数据表改名：外协外购→外协加工、原料下料单→不锈钢原料下料单
    （仅改 datasheet.name，字段/记录不动）。必须在 migrate_sheet_template_v2/align/cleanup 之前跑，
    使后续按新模板名(SHEET_TEMPLATES)对齐时能命中。幂等：旧名不存在则空操作。"""
    from sqlalchemy import update as _upd
    RENAME = {'外协外购': '外协加工', '原料下料单': '不锈钢原料下料单'}
    renamed = 0
    for old, new in RENAME.items():
        res = await db.execute(
            _upd(models.Datasheet).where(models.Datasheet.name == old).values(name=new))
        renamed += res.rowcount or 0
    if renamed:
        await db.commit()
        log.info("[rename_known_sheets_v3] 存量数据表改名 %d 张", renamed)
    return {"renamed": renamed}


async def migrate_sheet_template_v2(db: AsyncSession) -> dict:
    """把存量数据表迁移到「模板 v2」：钣金装配字段改名 + 钣金装配/外协外购补「备注」列。

    必须在 align_known_sheet_fields_to_template / cleanup_misaligned_known_sheets
    之前运行，否则旧字段名与新模板不一致会被 cleanup 当成错位整表清空（丢数据）。

    1. 钣金装配字段改名（按 field.id 改 name，records 按 id 取值，数据不丢）：
       钣金/钳工→工艺1、钣金发出日期→工艺1发出日期、钣金完成日期→工艺1完成日期、
       封板/抛光→工艺2、封板发出日期→工艺2发出日期、封板完成日期→工艺2完成日期
    2. 钣金装配 / 外协外购：若缺「备注」字段则补一个（放末尾）

    幂等：改完名 / 补完列后再次运行命中不到旧名 / 已有备注，空操作。
    """
    RENAME_MAP = {
        '钣金/钳工': '工艺1',
        '钣金发出日期': '工艺1发出日期',
        '钣金完成日期': '工艺1完成日期',
        '封板/抛光': '工艺2',
        '封板发出日期': '工艺2发出日期',
        '封板完成日期': '工艺2完成日期',
    }
    ADD_REMARK_SHEETS = {'钣金装配', '外协加工'}  # 2026-06-19 外协外购→外协加工(rename 在前)

    res = await db.execute(select(models.Datasheet))
    datasheets = res.scalars().all()
    renamed = 0
    remark_added = 0

    for d in datasheets:
        if d.name not in ('钣金装配', '外协加工'):
            continue
        res = await db.execute(
            select(models.Field).where(models.Field.datasheet_id == d.id)
        )
        fields = list(res.scalars().all())

        # 1) 改名（仅钣金装配会命中 RENAME_MAP）
        for f in fields:
            new_name = RENAME_MAP.get((f.name or '').strip())
            if new_name and f.name != new_name:
                f.name = new_name
                renamed += 1

        # 2) 补「备注」列
        if d.name in ADD_REMARK_SHEETS:
            names = {(f.name or '').strip() for f in fields}
            if '备注' not in names:
                max_order = max((f.sort_order for f in fields), default=-1)
                db.add(models.Field(
                    datasheet_id=d.id, name='备注', type='text',
                    sort_order=max_order + 1,
                ))
                remark_added += 1

    if renamed or remark_added:
        await db.commit()
        log.info(
            "[migrate_sheet_template_v2] 钣金装配改名 %d 个字段；补「备注」列 %d 张表",
            renamed, remark_added,
        )
    return {"renamed": renamed, "remark_added": remark_added}


async def align_known_sheet_fields_to_template(db: AsyncSession) -> dict:
    """对已知 sheet 类型的所有 datasheet，安全地确认字段名与模板一致。

    安全策略（重要 —— 避免历史 bug 扩散）：
    - 只对"字段名已经在模板里"的字段，按其在模板里的位置移动 sort_order
    - 不强行按位置重命名 —— 因为如果之前有"列N"等错位字段，按位置
      重命名会把"采购负责人"改成"订购日期"等，错位扩散
    - 字段名不在模板里的（如"列N"、旧数据"完成日期"），保留原状，
      留给 cleanup_misaligned_known_sheets 处理
    """
    from .sheet_templates import SHEET_TEMPLATES, resolve_sheet_template

    res = await db.execute(select(models.Datasheet))
    datasheets = res.scalars().all()
    targets = [d for d in datasheets if d.name in SHEET_TEMPLATES]
    if not targets:
        return {"datasheets": 0, "reordered_fields": 0}

    reordered = 0
    for d in targets:
        res = await db.execute(
            select(models.Field).where(models.Field.datasheet_id == d.id)
        )
        fields = list(res.scalars().all())
        # 🆕 按字段集合选模板：存量(历史形态)按历史模板排、新建按当前模板排，避免把老表打乱
        field_set = {(f.name or '').strip() for f in fields}
        template = resolve_sheet_template(d.name, field_set) or SHEET_TEMPLATES[d.name]
        tpl_idx = {name: i for i, name in enumerate(template)}
        # 按模板顺序重设 sort_order：字段名在模板里的，按模板下标排序；
        # 不在模板里的，放到最后（保留但不参与模板）
        for f in fields:
            target_order = tpl_idx.get((f.name or '').strip())
            if target_order is not None and f.sort_order != target_order:
                f.sort_order = target_order
                reordered += 1

    if reordered:
        await db.commit()
        log.info(
            "[align_known_sheet_fields_to_template] 重排了 %d 个字段的顺序（仅对模板内的字段名）",
            reordered,
        )
    return {"datasheets": len(targets), "reordered_fields": reordered}


def _tpl_field_type(name: str) -> str:
    """与 projects_router._template_field_type 同源：按字段名推断模板字段类型，
    使重建的已知 sheet 字段（进度=select/日期=date/数量=number）与新建项目一致。"""
    n = (name or '').strip()
    if n == '进度':
        return 'select'
    if n.endswith('日期') or n == '预计到货':
        return 'date'
    if n == '数量':
        return 'number'
    return 'text'


def _tpl_field_config(name: str):
    """进度列预置「完成/进行中」选项（与 _create_sheet_with_fields 一致）。"""
    if (name or '').strip() == '进度':
        return json.dumps({'options': ['完成', '进行中']}, ensure_ascii=False)
    return None


async def cleanup_misaligned_known_sheets(db: AsyncSession) -> dict:
    """检测已知 sheet 类型的字段是否与模板严格一致；不一致就清空 datasheet。

    判定"对齐"的标准（严格）：
    - 字段名集合（去重后）必须严格等于模板字段集合
    - 字段总数必须等于模板字段数（防止重复字段）

    任一不满足 → 字段错位或残留，清空 datasheet 的 fields + records
    + field_permissions，让用户重新导入 Excel 走干净的映射。

    这是修复历史 bug 的"硬重置"。前置假设：用户的真实数据保存在
    Excel 文件里，重新导入即可恢复。
    """
    from sqlalchemy import delete as sql_delete
    from .sheet_templates import SHEET_TEMPLATES, LEGACY_SHEET_TEMPLATES

    res = await db.execute(select(models.Datasheet))
    datasheets = res.scalars().all()
    targets = [d for d in datasheets if d.name in SHEET_TEMPLATES]
    if not targets:
        return {"cleared": 0, "checked": 0}

    cleared = 0
    for d in targets:
        template = SHEET_TEMPLATES[d.name]
        tpl_set = set(template)
        res = await db.execute(
            select(models.Field).where(models.Field.datasheet_id == d.id)
        )
        fields = list(res.scalars().all())
        field_names_list = [(f.name or '').strip() for f in fields]
        field_names_set = set(field_names_list)

        # 严格条件：集合等于 + 字段数等于 + 无重复；当前模板或任一历史模板命中即视为对齐。
        # 🆕 2026-06-24：模板更新只对新建项目生效，存量旧形态按历史模板放行（不清空）。
        def _matches(tpl: list[str]) -> bool:
            return (field_names_set == set(tpl)
                    and len(fields) == len(tpl)
                    and len(field_names_list) == len(field_names_set))
        if any(_matches(v) for v in [template, *LEGACY_SHEET_TEMPLATES.get(d.name, [])]):
            continue

        # 收集差异信息用于日志
        missing = sorted(tpl_set - field_names_set)
        extra = sorted(field_names_set - tpl_set)
        duplicated = sorted({n for n in field_names_list if field_names_list.count(n) > 1})
        reasons = []
        if missing:
            reasons.append(f"缺失={missing}")
        if extra:
            reasons.append(f"多余={extra}")
        if duplicated:
            reasons.append(f"重复={duplicated}")

        field_ids = [f.id for f in fields]
        if field_ids:
            await db.execute(sql_delete(models.FieldPermission).where(
                models.FieldPermission.field_id.in_(field_ids)
            ))
            await db.execute(sql_delete(models.Field).where(
                models.Field.id.in_(field_ids)
            ))
        await db.execute(sql_delete(models.Record).where(
            models.Record.datasheet_id == d.id
        ))
        # 按模板重建空字段（让用户看到固定列名的空表，可重新导入或手填）
        # 字段类型与新建项目一致：进度=select、*日期=date、数量=number、其余=text
        for sort_i, tpl_name in enumerate(template):
            db.add(models.Field(
                datasheet_id=d.id,
                name=tpl_name,
                type=_tpl_field_type(tpl_name),
                sort_order=sort_i,
                config=_tpl_field_config(tpl_name),
            ))
        log.warning(
            "[cleanup_misaligned_known_sheets] 清空+按模板重建 datasheet#%d (%s)；"
            "%s。请用户重新导入 Excel 填充数据。",
            d.id, d.name, ", ".join(reasons) or "字段结构与模板不一致",
        )
        cleared += 1

    if cleared:
        await db.commit()
        log.info(
            "[cleanup_misaligned_known_sheets] 共清空 %d 个错位的已知 sheet 类型数据表（共检查 %d 个）",
            cleared, len(targets),
        )
    return {"cleared": cleared, "checked": len(targets)}


async def sync_overview_to_header(db: AsyncSession) -> dict:
    """一次性把存量项目的一览字段（__o__）同步到项目详情头表（__h__）。

    针对 OVERVIEW_HEADER_ALIAS 里的 5 个映射字段：
      签订日期→下单日期 / 电工→电器 / 销售 / 设计师 / 交货日期

    策略：
    - 如果项目的 __o__<key> 有值，__h__<alias> 没值 → 复制
    - 如果项目的 __h__<alias> 已经有值（用户在详情手填过） → **不动**
      保护用户手填的详情数据，避免被一览数据强制覆盖

    幂等：再次启动不会重复同步（因为 __h__ 已经有值会被跳过）。
    用户后续可以手动编辑详情来调整不一致的值。
    """
    from .sheet_templates import OVERVIEW_HEADER_ALIAS
    from .routers.projects_router import OVERVIEW_KEY_PREFIX, HEADER_KEY_PREFIX

    if not OVERVIEW_HEADER_ALIAS:
        return {"synced_projects": 0, "synced_fields": 0}

    res = await db.execute(
        select(models.Project).where(models.Project.is_deleted == False)
    )
    projects = res.scalars().all()

    synced_projects = 0
    synced_fields = 0
    for p in projects:
        extra = dict(p.extra or {})
        before = dict(extra)  # 浅拷贝用于判断是否改动
        for ov_key, h_key in OVERVIEW_HEADER_ALIAS.items():
            o_storage = f"{OVERVIEW_KEY_PREFIX}{ov_key}"
            h_storage = f"{HEADER_KEY_PREFIX}{h_key}"
            o_val = extra.get(o_storage)
            h_val = extra.get(h_storage)
            # __o__ 有值 + __h__ 无值 → 复制
            if o_val not in (None, '') and (h_val in (None, '')):
                extra[h_storage] = o_val
                synced_fields += 1
        if extra != before:
            p.extra = extra
            synced_projects += 1

    if synced_projects:
        await db.commit()
        log.info(
            "[sync_overview_to_header] 同步 %d 个项目的一览数据到项目详情头表（共 %d 个字段）",
            synced_projects, synced_fields,
        )
    return {"synced_projects": synced_projects, "synced_fields": synced_fields}


async def backfill_template_sheets_for_empty_projects(db: AsyncSession) -> dict:
    """对"一张数据表都没有"的活跃项目，预置全套固定数据表 + 电工采购单（空表头）。

    背景：早期"新建项目"按钮只建项目不建数据表，导致进入项目详情看到
    "还没有数据表"。新逻辑下每个项目都应自带固定模板表（钣金装配/标准件清单/
    外协加工/不锈钢原料下料单/激光件清单）+ 电工采购单，由
    create_default_template_sheets 统一建立。

    策略（保守）：
    - 只处理 datasheet 数量为 0 的活跃项目（已有任意表的项目一律不动，
      避免干扰已导入 Excel 的项目）
    - 幂等：建完就有全套表，下次启动不再命中
    """
    from .routers.projects_router import create_default_template_sheets

    res = await db.execute(
        select(models.Project.id).where(models.Project.is_deleted == False)
    )
    active_pids = [r[0] for r in res.all()]
    if not active_pids:
        return {"projects": 0, "sheets": 0}

    # 已有至少一张数据表的项目集合
    res = await db.execute(select(models.Datasheet.project_id).distinct())
    pids_with_sheets = {r[0] for r in res.all()}

    empty_pids = [pid for pid in active_pids if pid not in pids_with_sheets]
    if not empty_pids:
        return {"projects": 0, "sheets": 0}

    total_sheets = 0
    for pid in empty_pids:
        total_sheets += await create_default_template_sheets(db, pid)

    await db.commit()
    log.info(
        "[backfill_template_sheets_for_empty_projects] 为 %d 个空项目预置了 %d 张固定数据表",
        len(empty_pids), total_sheets,
    )
    return {"projects": len(empty_pids), "sheets": total_sheets}


async def sync_header_to_overview(db: AsyncSession) -> dict:
    """反向同步：把存量项目详情头表（__h__）的数据补到一览（__o__）。

    背景：通过「导入 Excel」建的项目，项目头数据写在 __h__；一览读 __o__，
    于是这些项目在一览/新版项目头表里看不到值。这里做一次反向回填，让
    两边同源。

    针对 OVERVIEW_HEADER_ALIAS 的反向映射（header_key → overview_label）：
      下单日期→签订日期 / 电器→电工 / 销售 / 设计师 / 交货日期
    策略：__h__<header_key> 有值且 __o__<overview_label> 没值 → 复制；
    已有 __o__ 值（用户在一览填过）则不动。幂等。
    """
    from .sheet_templates import OVERVIEW_HEADER_ALIAS
    from .routers.projects_router import OVERVIEW_KEY_PREFIX, HEADER_KEY_PREFIX

    if not OVERVIEW_HEADER_ALIAS:
        return {"synced_projects": 0, "synced_fields": 0}

    # 反向映射：header_key → overview_label
    reverse = {h_key: ov_key for ov_key, h_key in OVERVIEW_HEADER_ALIAS.items()}

    res = await db.execute(
        select(models.Project).where(models.Project.is_deleted == False)
    )
    projects = res.scalars().all()

    synced_projects = 0
    synced_fields = 0
    for p in projects:
        extra = dict(p.extra or {})
        before = dict(extra)
        for h_key, ov_key in reverse.items():
            h_storage = f"{HEADER_KEY_PREFIX}{h_key}"
            o_storage = f"{OVERVIEW_KEY_PREFIX}{ov_key}"
            h_val = extra.get(h_storage)
            o_val = extra.get(o_storage)
            if h_val not in (None, '') and (o_val in (None, '')):
                extra[o_storage] = h_val
                synced_fields += 1
        if extra != before:
            p.extra = extra
            synced_projects += 1

    if synced_projects:
        await db.commit()
        log.info(
            "[sync_header_to_overview] 反向同步 %d 个项目的详情头表数据到一览（共 %d 个字段）",
            synced_projects, synced_fields,
        )
    return {"synced_projects": synced_projects, "synced_fields": synced_fields}


async def backfill_completion_date(db: AsyncSession) -> dict:
    """给存量「已完成」项目回填完成日期（__o__完成日期），用于冻结
    已过时间/剩余制作时间（完成后不再实时计算）。

    真实完成时间无从得知，用项目 updated_at 的日期作为最佳近似；
    幂等：已有 __o__完成日期 的项目跳过。状态非「已完成」的不处理。
    """
    from .routers.projects_router import OVERVIEW_KEY_PREFIX

    cd_key = f"{OVERVIEW_KEY_PREFIX}完成日期"
    res = await db.execute(
        select(models.Project).where(
            models.Project.is_deleted == False,
            models.Project.status == "已完成",
        )
    )
    projects = res.scalars().all()
    filled = 0
    for p in projects:
        extra = dict(p.extra or {})
        if extra.get(cd_key):
            continue
        d = p.updated_at
        if d is None:
            continue
        extra[cd_key] = d.strftime("%Y-%m-%d")
        p.extra = extra
        filled += 1

    if filled:
        await db.commit()
        log.info("[backfill_completion_date] 回填 %d 个已完成项目的完成日期（按 updated_at 近似）", filled)
    return {"filled": filled}


async def normalize_overview_date_fields(db: AsyncSession) -> dict:
    """把存量项目 extra 里的日期型字段统一规范化为 YYYY-MM-DD。

    覆盖一览（__o__）与项目详情头表（__h__）两套前缀下、字段名是日期型的 key
    （签订日期/交货日期/制图开始/制图结束/完成日期/下单日期/制表日期/出货日期…）。
    用户历史上填的 2026/5/12、2026.5.12、2026年5月12日、2026-6-4 等都转成 2026-05-12。

    幂等：已是 YYYY-MM-DD 的值规范化后不变；解析不了的（如"待定"）原样保留。
    """
    from .routers.projects_router import OVERVIEW_KEY_PREFIX, HEADER_KEY_PREFIX
    from .sheet_templates import is_date_field, normalize_date_str

    res = await db.execute(
        select(models.Project).where(models.Project.is_deleted == False)
    )
    projects = res.scalars().all()

    changed_projects = 0
    changed_cells = 0
    for p in projects:
        extra = dict(p.extra or {})
        before = dict(extra)
        for k, v in list(extra.items()):
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            if k.startswith(OVERVIEW_KEY_PREFIX):
                label = k[len(OVERVIEW_KEY_PREFIX):]
            elif k.startswith(HEADER_KEY_PREFIX):
                label = k[len(HEADER_KEY_PREFIX):]
            else:
                continue
            if not is_date_field(label):
                continue
            nv = normalize_date_str(v)
            if nv != v:
                extra[k] = nv
                changed_cells += 1
        if extra != before:
            p.extra = extra
            changed_projects += 1

    if changed_projects:
        await db.commit()
        log.info(
            "[normalize_overview_date_fields] 规范化 %d 个项目的 %d 个日期单元格为 YYYY-MM-DD",
            changed_projects, changed_cells,
        )
    return {"projects": changed_projects, "cells": changed_cells}


async def align_overview_fields_to_template(db: AsyncSession) -> dict:
    """把一览字段表（overview_fields）对齐到「项目一览」模板的可配置列。

    背景：overview_fields 是早期导入/手动建的，残留了大量与现模板不符的旧字段
    （制图完成日期/完成时间/生产进度单/实际用时/滞后时间/发货日期/fdsf…），还把
    派生列（货期/已过时间/剩余制作时间）也塞了进来，导致「权限管理 → 项目一览
    字段」的列名和一览页对不上、且配了不生效。

    这里按一览模板的「可填写列」重建权限字段集：
      数量 / 销售 / 签订日期 / 交货日期 / 设计师 / 制图开始 / 制图结束 / 制图用时 / 电工
      - 删除不在期望集的字段（连带其 OverviewFieldPermission）
      - 补齐缺失字段、修正 type 与 sort_order
      - 名字已对的字段保留（其已配权限不丢）
    幂等：再次运行无多余字段可删、期望字段都在，空操作。
    """
    from sqlalchemy import delete as _del

    EXPECTED: list[tuple[str, str]] = [
        ('数量', 'number'), ('销售', 'text'), ('签订日期', 'date'),
        ('交货日期', 'date'), ('设计师', 'text'), ('制图开始', 'date'),
        ('制图结束', 'date'), ('制图用时', 'number'), ('电工', 'text'),
    ]
    expected_names = {n for n, _ in EXPECTED}

    res = await db.execute(select(models.OverviewField))
    existing = {f.name: f for f in res.scalars().all()}

    # 1) 删除多余字段 + 其权限
    stale = [f for name, f in existing.items() if name not in expected_names]
    if stale:
        ids = [f.id for f in stale]
        await db.execute(_del(models.OverviewFieldPermission).where(
            models.OverviewFieldPermission.field_id.in_(ids)))
        await db.execute(_del(models.OverviewField).where(
            models.OverviewField.id.in_(ids)))

    # 2) 补齐缺失 / 修正 type 与顺序
    added = 0
    for i, (name, typ) in enumerate(EXPECTED):
        f = existing.get(name)
        if f is not None:
            if f.sort_order != i:
                f.sort_order = i
            if f.type != typ:
                f.type = typ
        else:
            db.add(models.OverviewField(name=name, type=typ, sort_order=i))
            added += 1

    if stale or added:
        await db.commit()
        log.info(
            "[align_overview_fields_to_template] 一览字段表对齐模板：删除 %d 个旧字段，补齐 %d 个",
            len(stale), added,
        )
    return {"deleted": len(stale), "added": added}


async def merge_buyers_into_purchase(db: AsyncSession) -> dict:
    """🆕 v3 P-22：把 buyer_standard / buyer_outsource 两采购角色合并为单一 buyer（采购部）。

    - 存量用户 role_id 改指向 buyer
    - 两旧角色的 FieldPermission / OverviewFieldPermission 合并到 buyer：
      同 field 已有 buyer 权限则取 OR（can_view/can_edit 任一为真则真），否则复制一条
    - 旧角色记录保留（只增不改；seed 描述已标注"保留兼容"），不再分配新用户
    - 幂等：用户已是 buyer 跳过；权限合并后再跑命中不到差异
    """
    res = await db.execute(select(models.Role).where(models.Role.code == "buyer"))
    buyer = res.scalar_one_or_none()
    if buyer is None:
        return {"users": 0, "perms": 0}  # seed 未跑（理论不会发生）

    res = await db.execute(
        select(models.Role).where(models.Role.code.in_(("buyer_standard", "buyer_outsource")))
    )
    old_roles = res.scalars().all()
    if not old_roles:
        return {"users": 0, "perms": 0}
    old_ids = [r.id for r in old_roles]

    # 1) 用户迁移：锚点 role_id + user_roles 关联一起改指向 buyer（否则 role_codes 会残留旧角色）
    res = await db.execute(select(models.User).where(models.User.role_id.in_(old_ids)))
    users = res.scalars().all()
    for u in users:
        u.role_id = buyer.id
    # user_roles：旧采购角色关联重指向 buyer（去重后删旧），幂等
    ur_res = await db.execute(select(models.UserRole).where(models.UserRole.role_id.in_(old_ids)))
    old_urs = ur_res.scalars().all()
    if old_urs:
        bres = await db.execute(select(models.UserRole.user_id).where(models.UserRole.role_id == buyer.id))
        have_buyer = {r[0] for r in bres.all()}
        for ur in old_urs:
            if ur.user_id not in have_buyer:
                db.add(models.UserRole(user_id=ur.user_id, role_id=buyer.id))
                have_buyer.add(ur.user_id)
        from sqlalchemy import delete as _del_ur
        await db.execute(_del_ur(models.UserRole).where(models.UserRole.role_id.in_(old_ids)))

    # 2) 字段权限合并（两套权限表同一套逻辑）
    merged = 0
    for PermModel in (models.FieldPermission, models.OverviewFieldPermission):
        res = await db.execute(select(PermModel).where(PermModel.role_id.in_(old_ids)))
        old_perms = res.scalars().all()
        if not old_perms:
            continue
        res = await db.execute(select(PermModel).where(PermModel.role_id == buyer.id))
        buyer_perms = {p.field_id: p for p in res.scalars().all()}
        for p in old_perms:
            bp = buyer_perms.get(p.field_id)
            if bp is None:
                db.add(PermModel(
                    field_id=p.field_id, role_id=buyer.id,
                    can_view=p.can_view, can_edit=p.can_edit,
                ))
                buyer_perms[p.field_id] = PermModel(
                    field_id=p.field_id, role_id=buyer.id,
                    can_view=p.can_view, can_edit=p.can_edit,
                )
                merged += 1
            else:
                nv, ne = bp.can_view or p.can_view, bp.can_edit or p.can_edit
                if nv != bp.can_view or ne != bp.can_edit:
                    bp.can_view, bp.can_edit = nv, ne
                    merged += 1

    if users or merged:
        await db.commit()
        log.info(
            "[merge_buyers_into_purchase] %d 个采购用户并入采购部；合并/新增权限 %d 条",
            len(users), merged,
        )
    return {"users": len(users), "perms": merged}


async def backfill_attachment_pushed_at(db: AsyncSession) -> dict:
    """🆕 #338 存量回填 attachments.pushed_at（下游按推送时间排序的依据）。

    推送动作本身有审计：audit_logs(action='push', target_type='dept_order',
    target_id=任务单id, detail='start-push:{kind} x{n}')。按 (任务单, kind) 把
    审计时间对到该批附件上（与 start_push 一次性置位整批的口径一致）。

    **从最新一批倒着对**：附件推送后可能被删/换（生产上就有一组审计声称 5 个、
    实际只剩 4 个），正着对会把幸存的都算成较早那次的时间——而这个列是给采购员
    「别漏单」用的，宁可偏新不可偏旧。倒着对能保证最后推的那批拿到最后那个时间。

    审计里找不到的（#303 之前上传即推送的存量），退回 created_at——那时上传即推送，
    created_at 就是推送时间。幂等：已有 pushed_at 的不动。
    """
    res = await db.execute(
        select(models.Attachment)
        .where(models.Attachment.pushed_at.is_(None),
               models.Attachment.pushed == True)  # noqa: E712
        .order_by(models.Attachment.id)
    )
    atts = list(res.scalars().all())
    if not atts:
        return {"from_audit": 0, "from_created": 0}

    res = await db.execute(
        select(models.AuditLog)
        .where(models.AuditLog.action == "push",
               models.AuditLog.target_type == "dept_order")
        .order_by(models.AuditLog.id)
    )
    # (order_id, kind) -> [(时间, 条数), ...] 按时间升序
    batches: dict[tuple[int, str], list] = {}
    for a in res.scalars().all():
        m = re.match(r"start-push:(\w+)\s+x(\d+)", a.detail or "")
        if not m or a.target_id is None:
            continue
        batches.setdefault((a.target_id, m.group(1)), []).append(
            (a.created_at, int(m.group(2))))

    # 附件按 (biz_id, kind) 分组，id 升序 —— 与推送批次先后一一对应
    by_key: dict[tuple[int, str], list] = {}
    for att in atts:
        if att.biz_id is not None and att.kind:
            by_key.setdefault((att.biz_id, att.kind), []).append(att)

    from_audit = 0
    for key, group in by_key.items():
        end = len(group)   # 从最新的附件往前分配，最后一批审计拿最后那几个
        for ts, n in reversed(batches.get(key, [])):
            if end <= 0:
                break
            for att in group[max(end - n, 0):end]:
                att.pushed_at = ts
                from_audit += 1
            end -= n

    from_created = 0
    for att in atts:
        if att.pushed_at is None:
            att.pushed_at = att.created_at
            from_created += 1

    await db.commit()
    log.info("[backfill_attachment_pushed_at] 审计回填 %d 条 / 退回 created_at %d 条",
             from_audit, from_created)
    return {"from_audit": from_audit, "from_created": from_created}


async def backfill_datasheet_imported_at(db: AsyncSession) -> dict:
    """🆕 v3 P-16 存量回填：四表中已有数据行的 datasheet 视为"已导入"，
    置 imported_at = updated_at（最佳近似）。

    不回填的话，存量项目的设计任务完成会被 D1 校验（四表未导入）卡死。
    幂等：已有 imported_at 的跳过；空表（无 records）不回填——保持"未导入"语义。
    """
    from .sheet_templates import SHEET_TEMPLATES
    from sqlalchemy import func as _f

    res = await db.execute(select(models.Datasheet))
    sheets = [d for d in res.scalars().all()
              if d.name in SHEET_TEMPLATES and d.imported_at is None]
    if not sheets:
        return {"filled": 0}

    ds_ids = [d.id for d in sheets]
    res = await db.execute(
        select(models.Record.datasheet_id, _f.count(models.Record.id))
        .where(models.Record.datasheet_id.in_(ds_ids))
        .group_by(models.Record.datasheet_id)
    )
    counts = dict(res.all())

    filled = 0
    for d in sheets:
        if counts.get(d.id, 0) > 0:
            d.imported_at = d.updated_at or d.created_at
            filled += 1
    if filled:
        await db.commit()
        log.info("[backfill_datasheet_imported_at] 回填 %d 张有数据的模板表为'已导入'", filled)
    return {"filled": filled}


async def backfill_quality_queue(db: AsyncSession) -> None:
    """已装配、未发货的存量项目进入待质检，历史发货单保留真实质检记录。"""
    task = models.ProduceGroupTask
    shipped = select(models.Shipment.project_id).where(models.Shipment.status == "shipped")
    await db.execute(
        sa_update(task).where(
            *completed_assembly_conditions(),
            task.quality_queued.is_(False),
            task.project_id.not_in(shipped),
        ).values(quality_queued=True)
    )
    await db.commit()


def _is_spare(p) -> bool:
    """这个项目是不是备机。

    🆕 2026-09-24 反馈#435：判据**以 `extra["__spare__"]` 为准**，不再只看一览
    「销售」列里的 "备机·XXX" 字符串 —— 那一格用户在项目目录里能直接改，
    改完这里就认不出来了，下次启动本模块就会给备机补一行销售台账（实际发生过，
    2026-080.. 因此跑进了销售部，销售一栏还是个设计师的名字）。
    字符串判据保留，只为兜住 `__spare__` 标记补齐之前的老数据。
    """
    extra = p.extra or {}
    if extra.get("__spare__"):
        return True
    return str(extra.get("__o__销售") or "").strip().startswith("备机")


async def backfill_spare_marker(db: AsyncSession) -> dict:
    """🆕 2026-09-24 给存量备机项目补 `extra["__spare__"]`。

    认定来源有两处，取并集：
      ① 审计日志里有 `create_spare`（最可靠，用户改不了审计）；
      ② 一览「销售」列仍以「备机」开头（还没被人改过的那些）。
    ⚠️ 必须排在 `backfill_sales_ledger` **之前**跑，否则同一次启动里
       标记还没打上，台账又被补出来了。幂等。
    """
    res = await db.execute(
        select(models.AuditLog.target_id).where(
            models.AuditLog.action == "create_spare",
            models.AuditLog.target_type == "project"))
    spare_ids = {r[0] for r in res.all() if r[0]}

    res = await db.execute(
        select(models.Project).where(models.Project.is_deleted == False))  # noqa: E712
    n = 0
    for p in res.scalars().all():
        extra = p.extra or {}
        if extra.get("__spare__"):
            continue
        by_name = str(extra.get("__o__销售") or "").strip().startswith("备机")
        if p.id in spare_ids or by_name:
            p.extra = {**extra, "__spare__": True}
            n += 1
    if n:
        await db.commit()
        log.info("[backfill_spare_marker] 给 %d 个存量备机项目补上 __spare__ 标记", n)
    return {"marked": n}


async def backfill_sales_ledger(db: AsyncSession) -> dict:
    """🆕 v3 M02 存量回填：给没有台账行的未删项目补 sales_ledger。

    - sales_uid：按项目一览 __o__销售 的姓名与 users.full_name 唯一匹配，
      匹配不到留空（业务后续在台账补录）
    - 金额/客户等业务字段留空待补录；contract 按是否有签订日期粗推为 有/无
    - 幂等：project_id 已有 ledger 跳过
    """
    res = await db.execute(
        select(models.Project).where(models.Project.is_deleted == False)  # noqa: E712
    )
    projects = res.scalars().all()
    if not projects:
        return {"created": 0}

    res = await db.execute(select(models.SalesLedger.project_id))
    have = {r[0] for r in res.all()}

    res = await db.execute(select(models.User).where(models.User.is_active == True))  # noqa: E712
    by_name: dict[str, list[int]] = {}
    for u in res.scalars().all():
        if u.full_name:
            by_name.setdefault(u.full_name.strip(), []).append(u.id)

    created = 0
    for p in projects:
        if p.id in have:
            continue
        if _is_spare(p):        # 🆕 备机下单项目不进销售台账
            continue
        extra = p.extra or {}
        sales_name = str(extra.get("__o__销售") or "").strip()
        uid = None
        if sales_name and len(by_name.get(sales_name, [])) == 1:
            uid = by_name[sales_name][0]
        sign = extra.get("__o__签订日期")
        db.add(models.SalesLedger(
            project_id=p.id, sales_uid=uid,
            contract="有" if sign else "无",
        ))
        created += 1

    if created:
        await db.commit()
        log.info("[backfill_sales_ledger] 为 %d 个存量项目补台账行", created)
    return {"created": created}


async def backfill_shipments(db: AsyncSession) -> dict:
    """🆕 v3 M08 存量回填：给未删项目补发货待办行。幂等：已有 shipment 的跳过。

    🆕 2026-08-11：**去掉「只补进行中项目」的限制**（原注释说"已完成视为历史已交付不补"）。
    实际后果是：42 个项目（其中 37 个已完成）从来没有 Shipment 行，
    而发货看板是从 Shipment 出发查的——这些项目在物流部**根本不存在**，
    王芹想给它们录运费都无从下手（反馈#364「所有的项目编号应同步过来」）。
    项目「已完成」并不代表系统里记过发货：这个状态是发货时自动置的，
    也可能是人工标的、或者历史导入的——后两种就是这 37 个。
    ⚠️ 补出来的行是 pending，会出现在看板「未发货」里。这是**如实反映**：
       系统里确实没有它们的发货记录。侧边栏那个「待发货」角标不受影响，
       它只数进行中项目（见 logistics_router.pending_count），仍然是真待办数。
    """
    res = await db.execute(
        select(models.Project).where(
            models.Project.is_deleted == False,  # noqa: E712
        )
    )
    projects = res.scalars().all()
    if not projects:
        return {"created": 0}
    res = await db.execute(select(models.Shipment.project_id))
    have = {r[0] for r in res.all()}
    # 🆕 2026-09-24：待主管审批/被退回草稿的下单**还不是生效订单**，不补发货行。
    #   两个理由：① 它们本来就不该出现在物流发货看板里（还没批呢）；
    #   ② 更要命的是，先补出这一行会把**审批本身卡死** —— sales_router 的
    #      _materialize_order_downstream 那时是无条件 insert，撞 uq_shipment_project
    #      直接 409「数据已存在，不能重复」，主管点多少次都过不去（2026-090 实测）。
    #   那一侧已经改成「有就用」，这里再加一道，从源头别造这行。
    res = await db.execute(select(models.SalesLedger.project_id).where(
        models.SalesLedger.order_state.in_(("pending", "draft"))))
    not_live = {r[0] for r in res.all()}
    created = 0
    for p in projects:
        if p.id in have or p.id in not_live:
            continue
        if _is_spare(p):
            continue  # 备机下单不进物流发货看板
        db.add(models.Shipment(project_id=p.id))
        created += 1
    if created:
        await db.commit()
        log.info("[backfill_shipments] 为 %d 个进行中存量项目补发货待办", created)
    return {"created": created}


async def dedupe_elec_po_sheets(db: AsyncSession) -> dict:
    """清理「电工采购单」重复表：一个项目出现 ≥2 张同名表时，保留有数据(记录最多)的一张，
    其余连同字段/记录/字段权限一并删除。幂等：无重复时空操作。

    必须在 backfill_elec_po_sheet 之前跑——先去重，backfill 的「已有则跳过」才不会误判。
    """
    from .sheet_templates import ELEC_PO_SHEET_NAME
    from sqlalchemy import delete as _del, func as _f

    res = await db.execute(
        select(models.Datasheet).where(models.Datasheet.name == ELEC_PO_SHEET_NAME))
    by_proj: dict[int, list] = {}
    for d in res.scalars().all():
        by_proj.setdefault(d.project_id, []).append(d)

    removed = 0
    for pid, ds in by_proj.items():
        if len(ds) < 2:
            continue
        counts: dict[int, int] = {}
        for d in ds:
            counts[d.id] = (await db.execute(
                select(_f.count(models.Record.id)).where(models.Record.datasheet_id == d.id)
            )).scalar() or 0
        keep = max(ds, key=lambda d: (counts[d.id], -d.id))  # 记录多优先，其次保留 id 最小(最早)
        drop_ids = [d.id for d in ds if d.id != keep.id]
        fres = await db.execute(select(models.Field.id).where(models.Field.datasheet_id.in_(drop_ids)))
        fids = [r[0] for r in fres.all()]
        if fids:
            await db.execute(_del(models.FieldPermission).where(models.FieldPermission.field_id.in_(fids)))
            await db.execute(_del(models.Field).where(models.Field.id.in_(fids)))
        await db.execute(_del(models.Record).where(models.Record.datasheet_id.in_(drop_ids)))
        await db.execute(_del(models.Datasheet).where(models.Datasheet.id.in_(drop_ids)))
        removed += len(drop_ids)

    if removed:
        await db.commit()
        log.info("[dedupe_elec_po_sheets] 清理重复「电工采购单」%d 张", removed)
    return {"removed": removed}


async def backfill_elec_po_sheet(db: AsyncSession) -> dict:
    """🆕 v3 M12：给已有数据表的存量活跃项目补建第 5 张「电工采购单」空表（§十六）。

    backfill_template_sheets_for_empty_projects 只处理 0 表项目，不会给已有 4 表的
    项目补第 5 张——故单独迁移。幂等：项目已有同名表跳过。
    """
    from .sheet_templates import ELEC_PO_SHEET_NAME, ELEC_PO_COLUMNS
    from .routers.projects_router import _create_sheet_with_fields

    res = await db.execute(
        select(models.Project.id).where(models.Project.is_deleted == False)  # noqa: E712
    )
    active_pids = [r[0] for r in res.all()]
    if not active_pids:
        return {"created": 0}

    # 已有电工采购单的项目集合
    res = await db.execute(
        select(models.Datasheet.project_id).where(
            models.Datasheet.name == ELEC_PO_SHEET_NAME)
    )
    have = {r[0] for r in res.all()}
    # 至少有 1 张表的项目才补（纯空项目交给 backfill_template_sheets_for_empty_projects 建全套）
    res = await db.execute(select(models.Datasheet.project_id).distinct())
    has_any = {r[0] for r in res.all()}

    created = 0
    for pid in active_pids:
        if pid in have or pid not in has_any:
            continue
        await _create_sheet_with_fields(db, pid, ELEC_PO_SHEET_NAME, ELEC_PO_COLUMNS, 100)
        created += 1
    if created:
        await db.commit()
        log.info("[backfill_elec_po_sheet] 为 %d 个存量项目补建电工采购单第5表", created)
    return {"created": created}


async def backfill_elec_po_from_uploaded(db: AsyncSession) -> dict:
    """🆕 对"已上传电工采购清单但第5表仍空"的项目，启动时用已存的 Excel 自动解析回填。

    背景：早期 _populate_elec_po_from_excel 只支持 .xlsx，电工上传 .xls 时解析静默失败 →
    第5表空。现解析已兼容 .xls/.xlsx，本迁移把那批已上传文件补解析入表，免去人工重传。
    幂等：_populate_elec_po_from_excel 自带"第5表非空则跳过"保护；仅对仍为空的表生效。
    """
    from .routers.orders_router import _populate_elec_po_from_excel
    from .sheet_templates import ELEC_PO_SHEET_NAME

    res = await db.execute(select(models.Datasheet).where(
        models.Datasheet.name == ELEC_PO_SHEET_NAME))
    sheets = list(res.scalars().all())
    filled = 0
    for ds in sheets:
        # 该项目最近一次电工采购清单附件（电工接单上传：biz_type=order_start_output, kind=plist）
        att = (await db.execute(
            select(models.Attachment).where(
                models.Attachment.project_id == ds.project_id,
                models.Attachment.biz_type == "order_start_output",
                models.Attachment.kind == "plist",
            ).order_by(models.Attachment.id.desc()).limit(1)
        )).scalar_one_or_none()
        if not att:
            continue
        proj = (await db.execute(
            select(models.Project).where(models.Project.id == ds.project_id))).scalar_one_or_none()
        if not proj:
            continue
        try:
            n = await _populate_elec_po_from_excel(db, ds.project_id, proj.code, att)
            if n > 0:
                filled += 1
        except Exception as e:  # noqa: BLE001  单个项目失败不影响其它
            log.warning("[backfill_elec_po_from_uploaded] project=%s file=%s err=%s",
                        proj.code, att.name, e)
    if filled:
        await db.commit()
        log.info("[backfill_elec_po_from_uploaded] 用已上传Excel回填 %d 个项目电工采购单", filled)
    return {"filled": filled}


async def route_pending_pm_feedbacks_to_design(db: AsyncSession) -> dict:
    """🆕 反馈#228：装配问题反馈不再经生产主管审批,直达设计接收。
    存量卡在 pending_pm 的反馈一次性转 pending_design(补 designer_uid=该项目当前设计任务负责人)。幂等。"""
    r = await db.execute(select(models.Feedback).where(models.Feedback.status == "pending_pm"))
    fbs = list(r.scalars().all())
    n = 0
    for fb in fbs:
        if not fb.designer_uid:
            dr = await db.execute(select(models.DeptOrder).where(
                models.DeptOrder.project_id == fb.project_id,
                models.DeptOrder.dept == "design",
                models.DeptOrder.status != "voided").order_by(models.DeptOrder.id.desc()))
            o = dr.scalars().first()
            fb.designer_uid = o.worker_id if o else None
        fb.status = "pending_design"
        n += 1
    if n:
        await db.commit()
    log.info("[route_pending_pm_feedbacks_to_design] 转设计接收 %d 条", n)
    return {"routed": n}


async def backfill_electric_mainboard(db: AsyncSession) -> dict:
    """🆕 电工部三步流上线：把存量**已完成**的电工单补上第一步/第二步的标记。

    三步流之前只有一个「接线完成」动作，一点就 done。这些老单子在新模型里
    既没有 mainboard_done_flag 也没有 wire_done_date，界面会把它们显示成
    「卡在主板完成之前」，报表里也会被当成没结考核的单子——都是假的。

    回填口径：老单子的 done_date 既是考核日、也是实际完成日，两个字段都取它。
    幂等：只补 flag 为假 / 日期为空的行，跑多少次都一样。
    """
    r = await db.execute(select(models.DeptOrder).where(
        models.DeptOrder.dept == "electric",
        models.DeptOrder.status == "done"))
    orders = list(r.scalars().all())
    n = 0
    for o in orders:
        touched = False
        if not o.mainboard_done_flag:
            o.mainboard_done_flag = True
            touched = True
        if not o.wire_done_date:
            o.wire_done_date = o.done_date
            touched = True
        if not o.electric_done_flag:
            o.electric_done_flag = True   # 老单子既然 done，电路当然也完成了
            touched = True
        if touched:
            n += 1
    if n:
        await db.commit()
        log.info("[backfill_electric_mainboard] 回填 %d 张存量电工完成单", n)
    return {"backfilled": n}


async def close_legacy_electric_done_orders(db: AsyncSession) -> dict:
    """🆕 #197 止损迁移：「接线完成即完成」上线时，把此前已点过接线完成、还卡在
    进行中等发货准备的存量电工单直接置为完成（完成日期=本次部署日）——
    避免这批单按旧口径继续累计逾期天数（系统没记录当初接线完成是哪天，
    done_date 只能取部署日，比继续流血准）。电路图/发货准备去「已完成」tab 里补。

    幂等：新口径下点接线完成即置 done；reopen 现在会清 electric_done_flag——
    此后 in_progress + electric_done_flag 的组合不会再出现，本迁移只命中存量。"""
    from datetime import date as _date

    r = await db.execute(select(models.DeptOrder).where(
        models.DeptOrder.dept == "electric",
        models.DeptOrder.status == "in_progress",
        models.DeptOrder.electric_done_flag == True))  # noqa: E712
    orders = list(r.scalars().all())
    if not orders:
        return {"closed": 0}
    today_s = _date.today().isoformat()
    for o in orders:
        o.status = "done"
        if not o.done_date:
            o.done_date = today_s
    await db.commit()
    log.info("[close_legacy_electric_done_orders] 止损置完成 %d 张电工存量单(done_date=%s)",
             len(orders), today_s)
    return {"closed": len(orders)}


async def add_location_column_to_known_sheets(db: AsyncSession) -> dict:
    """🆕 #195：给存量项目的进度表（钣金装配/标准件清单/外协加工/不锈钢原料下料单/
    激光件清单/电工采购单）末尾补「库位」列。新建项目由模板自带。
    幂等：已有同名字段的表跳过。追加在末尾，不影响 Excel 按位置导入的映射。"""
    from .sheet_templates import SHEET_TEMPLATES, ELEC_PO_SHEET_NAME

    names = list(SHEET_TEMPLATES.keys()) + [ELEC_PO_SHEET_NAME]
    sheets = (await db.execute(select(models.Datasheet).where(
        models.Datasheet.name.in_(names)))).scalars().all()
    added = 0
    for ds in sheets:
        flds = (await db.execute(select(models.Field).where(
            models.Field.datasheet_id == ds.id))).scalars().all()
        if not flds:
            continue   # 空表(未导入)不补,建列由导入/模板流程负责
        if any((f.name or "").strip() == "库位" for f in flds):
            continue
        mx = max((f.sort_order or 0) for f in flds)
        db.add(models.Field(datasheet_id=ds.id, name="库位", type="text", sort_order=mx + 1))
        added += 1
    if added:
        await db.commit()
        log.info("[add_location_column_to_known_sheets] 为 %d 张进度表补「库位」列", added)
    return {"added": added}


async def add_expected_arrival_column_to_purchase_sheets(db: AsyncSession) -> dict:
    """🆕 采购预计到货：给存量项目的 5 张采购来源表（标准件清单/电工采购单/不锈钢原料下料单/
    外协加工/激光件清单）末尾补「预计到货」列（date 型，与该表到货/到料日期列一致）。
    新建项目由模板自带。钣金装配不下采购单，不补。
    幂等：已有同名字段的表跳过。追加在末尾，不影响 Excel 按位置导入的映射。"""
    from .sheet_templates import ELEC_PO_SHEET_NAME

    names = ["标准件清单", "不锈钢原料下料单", "外协加工", "激光件清单", ELEC_PO_SHEET_NAME]
    sheets = (await db.execute(select(models.Datasheet).where(
        models.Datasheet.name.in_(names)))).scalars().all()
    added = 0
    for ds in sheets:
        flds = (await db.execute(select(models.Field).where(
            models.Field.datasheet_id == ds.id))).scalars().all()
        if not flds:
            continue   # 空表(未导入)不补,建列由导入/模板流程负责
        if any((f.name or "").strip() == "预计到货" for f in flds):
            continue
        mx = max((f.sort_order or 0) for f in flds)
        db.add(models.Field(datasheet_id=ds.id, name="预计到货", type="date", sort_order=mx + 1))
        added += 1
    if added:
        await db.commit()
        log.info("[add_expected_arrival_column_to_purchase_sheets] 为 %d 张采购来源表补「预计到货」列", added)
    return {"added": added}


async def add_qty_column_to_outsource_sheets(db: AsyncSession) -> dict:
    """🆕 #484（王利利）：给存量项目的「外协加工」表补「数量」列（位于图纸名称与采购负责人之间），
    并把已关联采购明细(PurchaseItem)里的数量顺手回填到空单元格，方便仓库来货核对数量。
    幂等：已有「数量」列且列序正确的表跳过。"""
    from .sheet_templates import SHEET_TEMPLATES

    tpl = SHEET_TEMPLATES["外协加工"]
    order_map = {nm: idx for idx, nm in enumerate(tpl)}
    sheets = (await db.execute(
        select(models.Datasheet).where(models.Datasheet.name == "外协加工")
    )).scalars().all()
    added = 0
    backfilled = 0
    for ds in sheets:
        flds = list((await db.execute(
            select(models.Field).where(models.Field.datasheet_id == ds.id)
        )).scalars().all())
        if not flds:
            continue
        qty_fld = next((f for f in flds if (f.name or "").strip() == "数量"), None)
        if qty_fld is None:
            qty_fld = models.Field(
                datasheet_id=ds.id, name="数量", type="number", sort_order=order_map.get("数量", 2)
            )
            db.add(qty_fld)
            await db.flush()
            flds.append(qty_fld)
            added += 1
            # 同步按新模板重排 sort_order，让「数量」紧跟「图纸名称」之后
            for f in flds:
                nm = (f.name or "").strip()
                if nm in order_map:
                    f.sort_order = order_map[nm]

            # 若存量行已有关联采购明细且填了 qty，则回填到「数量」单元格（空值才写）
            pis = (await db.execute(
                select(models.PurchaseItem).where(
                    models.PurchaseItem.source_sheet_id == ds.id,
                    models.PurchaseItem.source_record_id.isnot(None),
                    models.PurchaseItem.qty.isnot(None),
                )
            )).scalars().all()
            if pis:
                qty_by_rec: dict[int, float] = {}
                for pi in pis:
                    if pi.source_record_id and pi.qty is not None:
                        qty_by_rec[pi.source_record_id] = qty_by_rec.get(pi.source_record_id, 0.0) + float(pi.qty)
                if qty_by_rec:
                    recs = (await db.execute(
                        select(models.Record).where(models.Record.id.in_(list(qty_by_rec.keys())))
                    )).scalars().all()
                    qkey = str(qty_fld.id)
                    for rec in recs:
                        vals = dict(rec.values or {})
                        if vals.get(qkey) in (None, ""):
                            qv = qty_by_rec[rec.id]
                            vals[qkey] = int(qv) if qv.is_integer() else round(qv, 4)
                            rec.values = vals
                            backfilled += 1
    if added or backfilled:
        await db.commit()
        log.info(
            "[add_qty_column_to_outsource_sheets] 为 %d 张「外协加工」表补「数量」列，回填 %d 行采购数量",
            added, backfilled,
        )
    return {"added": added, "backfilled": backfilled}


async def fix_elec_po_item_names(db: AsyncSession) -> dict:
    """🆕 #196：修复「电工采购单」'项目'列被写成项目编号的存量行。

    旧 _populate_elec_po_from_excel 把'项目'列硬编码为项目编号，把电工 Excel 里的物料名称
    整列丢掉（该列口径与标准件清单一致=物料名称）。本迁移只处理"全部行'项目'==项目编号"
    的表（bug 特征指纹），重新解析原上传 Excel 的 项目/名称/品名/物料名称 列按行序回填；
    解析行数与表内行数对不上（被手工增删过）或 Excel 无名称列则跳过。
    幂等：修复后'项目'≠项目编号，下次启动不再命中。
    """
    from pathlib import Path
    from .routers.orders_router import _read_excel_rows, _cell_to_str
    from .sheet_templates import ELEC_PO_SHEET_NAME
    from .config import settings

    sheets = (await db.execute(select(models.Datasheet).where(
        models.Datasheet.name == ELEC_PO_SHEET_NAME))).scalars().all()
    fixed = 0
    for ds in sheets:
        proj = (await db.execute(select(models.Project).where(
            models.Project.id == ds.project_id))).scalar_one_or_none()
        if not proj:
            continue
        flds = (await db.execute(select(models.Field).where(
            models.Field.datasheet_id == ds.id))).scalars().all()
        fld = next((f for f in flds if f.name == "项目"), None)
        if not fld:
            continue
        recs = (await db.execute(select(models.Record).where(
            models.Record.datasheet_id == ds.id)
            .order_by(models.Record.sort_order, models.Record.id))).scalars().all()
        if not recs:
            continue
        fid = str(fld.id)
        if not all(str((r.values or {}).get(fid) or "").strip() == proj.code for r in recs):
            continue   # 有行不是项目编号 → 不是本 bug 的表（或已手工修过），不动
        att = (await db.execute(select(models.Attachment).where(
            models.Attachment.project_id == ds.project_id,
            models.Attachment.biz_type == "order_start_output",
            models.Attachment.kind == "plist")
            .order_by(models.Attachment.id.desc()).limit(1))).scalar_one_or_none()
        if not att:
            continue
        try:
            rows = _read_excel_rows(Path(settings.files_dir) / att.path)
        except Exception as e:  # noqa: BLE001
            log.warning("[fix_elec_po_item_names] 解析失败 %s: %s", proj.code, e)
            continue
        if not rows:
            continue
        head_idx, best = 0, -1
        for i, r in enumerate(rows[:5]):
            n = sum(1 for c in r if c not in (None, ""))
            if n > best:
                best, head_idx = n, i
        headers = [str(c).strip() if c is not None else "" for c in rows[head_idx]]
        name_col = next((i for i, h in enumerate(headers)
                         if h in ("项目", "名称", "品名", "物料名称")), None)
        if name_col is None:
            continue
        # 复刻入表时的行筛选（跳过全空行/无命中列的行），保证与 sort_order 同序
        fnames = {f.name for f in flds}
        col_map = {h: i for i, h in enumerate(headers) if h in fnames and h != "项目"}
        names = []
        for r in rows[head_idx + 1:]:
            if not any(c not in (None, "") for c in r):
                continue
            if not any(ci < len(r) and r[ci] not in (None, "") for ci in col_map.values()):
                continue
            v = r[name_col] if name_col < len(r) else None
            names.append(_cell_to_str(v) if v not in (None, "") else "")
        if len(names) != len(recs):
            log.warning("[fix_elec_po_item_names] %s 行数不匹配(表%d/Excel%d)，跳过",
                        proj.code, len(recs), len(names))
            continue
        changed = False
        for rec, nm in zip(recs, names):
            if nm and nm != proj.code:
                vals = dict(rec.values or {})
                vals[fid] = nm
                rec.values = vals
                changed = True
        if changed:
            fixed += 1
    if fixed:
        await db.commit()
        log.info("[fix_elec_po_item_names] 修复 %d 张电工采购单的'项目'列(物料名称)", fixed)
    return {"fixed": fixed}


async def backfill_project_visibility_from_overview_names(db: AsyncSession) -> dict:
    """🆕 存量项目可见性补全（幂等）：解析项目目录 销售/电工/设计师 列(project.extra __o__)，
    把列中人名按系统用户 full_name 精确匹配，匹配到的 user_id 并入项目「可见名单」
    project.extra['__viz_uids__']，使这些人在项目目录/详单能看到自己经手的存量项目。

    口径（用户 2026-06-17 确认）：
    - 一格多名(顿号/逗号/分号/空格/斜杠分隔)→都授予
    - 匹配不到系统用户→跳过并记日志；同名多用户→跳过(歧义不乱授)并记日志
    - 销售列匹配到、且台账 sales_uid 为空时，顺带回填 sales_uid
    幂等：可见名单做并集(只增不减)，再次运行不重复授权。
    """
    import re as _re
    from .routers.projects_router import OVERVIEW_KEY_PREFIX

    ures = await db.execute(select(models.User))
    name_map: dict[str, list[int]] = {}
    for u in ures.scalars().all():
        nm = (u.full_name or "").strip()
        if nm:
            name_map.setdefault(nm, []).append(u.id)

    COLS = ["销售", "设计师", "电工"]
    SEP = _re.compile(r"[、，,;；/\s]+")
    res = await db.execute(select(models.Project).where(models.Project.is_deleted == False))  # noqa: E712
    projects = list(res.scalars().all())

    granted = 0
    proj_changed = 0
    sales_filled = 0
    unmatched: set[str] = set()
    ambiguous: set[str] = set()

    for p in projects:
        extra = dict(p.extra or {})
        cur_viz = set(extra.get("__viz_uids__") or [])
        new_viz = set(cur_viz)
        sales_uid_match = None
        for col in COLS:
            raw = extra.get(f"{OVERVIEW_KEY_PREFIX}{col}")
            if not raw or not isinstance(raw, str):
                continue
            for nm in SEP.split(raw.strip()):
                nm = nm.strip()
                if not nm or nm in ("—", "-", "/", "无"):
                    continue
                uids = name_map.get(nm)
                if not uids:
                    unmatched.add(nm); continue
                if len(uids) > 1:
                    ambiguous.add(nm); continue
                new_viz.add(uids[0])
                if col == "销售":
                    sales_uid_match = uids[0]
        if new_viz != cur_viz:
            extra["__viz_uids__"] = sorted(new_viz)
            p.extra = extra
            granted += len(new_viz - cur_viz)
            proj_changed += 1
        if sales_uid_match is not None:
            lres = await db.execute(select(models.SalesLedger).where(models.SalesLedger.project_id == p.id))
            led = lres.scalar_one_or_none()
            if led and not led.sales_uid:
                led.sales_uid = sales_uid_match
                sales_filled += 1

    if proj_changed or sales_filled:
        await db.commit()
    if unmatched:
        log.info("[viz_backfill] 未匹配系统用户的人名(跳过): %s", "、".join(sorted(unmatched))[:300])
    if ambiguous:
        log.info("[viz_backfill] 同名多用户(跳过歧义): %s", "、".join(sorted(ambiguous))[:200])
    log.info("[backfill_project_visibility_from_overview_names] 授权 %d 条 / 改 %d 项目 / 回填 sales_uid %d",
             granted, proj_changed, sales_filled)
    return {"granted": granted, "projects": proj_changed, "sales_filled": sales_filled}


async def backfill_user_roles(db: AsyncSession) -> dict:
    """🆕 多角色：给存量用户补 user_roles 关联（镜像其锚点 role_id）。

    新表 user_roles 由 create_all 建好；存量用户的角色此前只在 users.role_id。
    这里确保每个用户在 user_roles 至少有锚点角色一行，使 role_codes/role_ids
    与现状一致。幂等：已有 (user_id, role_id) 跳过。
    """
    res = await db.execute(select(models.User.id, models.User.role_id))
    user_role = [(uid, rid) for uid, rid in res.all() if rid is not None]
    if not user_role:
        return {"added": 0}
    res = await db.execute(select(models.UserRole.user_id, models.UserRole.role_id))
    existing = {(u, r) for u, r in res.all()}
    added = 0
    for uid, rid in user_role:
        if (uid, rid) not in existing:
            db.add(models.UserRole(user_id=uid, role_id=rid))
            added += 1
    if added:
        await db.commit()
        log.info("[backfill_user_roles] 补 %d 条用户角色关联（镜像锚点角色）", added)
    return {"added": added}


async def backfill_user_menus(db: AsyncSession) -> dict:
    """🆕 一级菜单按账号配置（原角色菜单矩阵 ROLE_MENUS 废除的衔接）：给存量用户回填 User.menus。

    menus = 该用户 role_codes 的 ROLE_DEFAULT_MENUS 并集 ∪ (grant_menus ∩ 管理组有效key)
            ∪ {messages, oa}，业务 key 按 MENU_DEFS 顺序、管理组 key 排尾
            —— 与废除前 user_menu_keys 的运行时结果完全一致，行为无变化。
    仅处理 menus IS NULL 且角色不含 admin/manager 的用户（管理层天然全可见，无需配置）。
    幂等：只填 NULL，已配置的不动。
    """
    from .menus import ROLE_DEFAULT_MENUS, ADMIN_MENU_DEFS, canonical_menu_order
    admin_keys = {m["key"] for m in ADMIN_MENU_DEFS}
    res = await db.execute(select(models.User))
    filled = 0
    for u in res.scalars().all():
        if u.menus is not None:
            continue
        codes = u.role_codes  # property 自带 finance_lead⊇finance 隐含
        if codes & {"admin", "manager"}:
            continue
        allowed: set[str] = set()
        for code in (codes or {""}):
            allowed |= set(ROLE_DEFAULT_MENUS.get(code, ["catalog", "list"]))  # 未知角色按老默认
        allowed |= set(u.grant_menus or []) & admin_keys  # 存量 #268 开通的管理组菜单并入
        allowed |= {"messages", "oa"}
        u.menus = canonical_menu_order(allowed)
        filled += 1
    if filled:
        await db.commit()
        log.info("[backfill_user_menus] 回填 %d 个存量用户的一级菜单配置", filled)
    return {"filled": filled}


async def normalize_tax_rate_no_invoice(db: AsyncSession) -> dict:
    """🆕 税票口径统一(2026-06-18)：存量「不开票」由 "/" 改为 "0"。幂等。"""
    from sqlalchemy import update as _upd
    res = await db.execute(
        _upd(models.SalesLedger).where(models.SalesLedger.tax_rate == "/").values(tax_rate="0")
    )
    n = res.rowcount or 0
    if n:
        await db.commit()
        log.info("[normalize_tax_rate_no_invoice] 不开票税票 '/' → '0' 共 %d 行", n)
    return {"updated": n}


async def backfill_material_dict(db: AsyncSession) -> dict:
    """🆕 物料字典（幂等）：把「预置 ∪ 存量已用过的」类别/单位/材质并入 material_dict。
    存量物料用过的自定义值不丢；字典里已存在的值跳过。"""
    DEFAULT_CATS = ["标准件", "不锈钢", "激光", "外协", "电气", "耗材"]
    DEFAULT_UNITS = ["个", "件", "套", "米", "公斤", "张", "卷", "桶"]
    DEFAULT_GRADES = ["304不锈钢", "201不锈钢", "碳钢", "Q235", "铝合金", "45#钢"]   # 🆕 材质常见起始值，可在字典设置里增删
    er = await db.execute(select(models.MaterialDict.dtype, models.MaterialDict.value))
    existing = {(d, v) for d, v in er.all()}
    mr = await db.execute(select(models.WhMaterial.category, models.WhMaterial.unit, models.WhMaterial.material_grade))
    used_cats: set[str] = set()
    used_units: set[str] = set()
    used_grades: set[str] = set()
    for cat, unit, grade in mr.all():
        if cat and cat.strip():
            used_cats.add(cat.strip())
        if unit and unit.strip():
            used_units.add(unit.strip())
        if grade and grade.strip():
            used_grades.add(grade.strip())
    added = 0

    def _merge(dtype: str, defaults: list[str], used: set[str]) -> None:
        nonlocal added
        seq: list[str] = []
        for v in defaults:                       # 预置在前，保序
            if v not in seq:
                seq.append(v)
        for v in sorted(used):                   # 历史自定义值追加在后
            if v not in seq:
                seq.append(v)
        for i, v in enumerate(seq):
            if (dtype, v) not in existing:
                db.add(models.MaterialDict(dtype=dtype, value=v, sort_order=i, enabled=True))
                added += 1

    _merge("category", DEFAULT_CATS, used_cats)
    _merge("unit", DEFAULT_UNITS, used_units)
    _merge("material_grade", DEFAULT_GRADES, used_grades)
    if added:
        await db.commit()
        log.info("[backfill_material_dict] 并入物料字典 %d 条", added)
    return {"added": added}


async def backfill_supplier_category_dict(db: AsyncSession) -> dict:
    """🆕 供应商分类字典（幂等）：独立于物料类别字典（dtype='supplier_category'），
    两者取值语义不同（供应商分类描述"这家供应商是做什么的"，物料类别描述"这个物料是什么类型"，
    生产实际使用中已经分道扬镳——不能直接合并成一份下拉，否则互相污染）。
    把「预置 ∪ 存量已用过的」供应商分类并入这个独立字典，历史自定义值不丢。"""
    DEFAULT_CATS = ["外协", "标准件", "不锈钢", "激光", "电气", "运输"]
    er = await db.execute(select(models.MaterialDict.value).where(
        models.MaterialDict.dtype == "supplier_category"))
    existing = {v for (v,) in er.all()}
    sr = await db.execute(select(models.Supplier.category))
    used: set[str] = set()
    for (cat,) in sr.all():
        if cat and cat.strip():
            used.add(cat.strip())
    seq: list[str] = []
    for v in DEFAULT_CATS:
        if v not in seq:
            seq.append(v)
    for v in sorted(used):
        if v not in seq:
            seq.append(v)
    added = 0
    for i, v in enumerate(seq):
        if v not in existing:
            db.add(models.MaterialDict(dtype="supplier_category", value=v, sort_order=i, enabled=True))
            added += 1
    if added:
        await db.commit()
        log.info("[backfill_supplier_category_dict] 并入供应商分类字典 %d 条", added)
    return {"added": added}


async def backfill_payment_method_v2(db: AsyncSession) -> dict:
    """🆕 付款方式改为5个精确值（现金全款/对公全款/账期/现金预付/对公预付），替换旧的
    现金/对公转账/月结/承兑/预付。幂等：只对仍是旧值的行做一次性语义改写。
    「承兑」「预付」跟新5值没有干净的一一对应关系（承兑是单独的票据工具；预付不知道是现金还是对公），
    不强行瞎猜着改，保留原值——历史记录不会丢，只是下次编辑时需要人工挑一个新值。"""
    from sqlalchemy import update as _upd, func as _f
    CLEAN_MAP = {"现金": "现金全款", "对公转账": "对公全款", "月结": "账期"}
    updated = 0
    for old_val, new_val in CLEAN_MAP.items():
        r = await db.execute(_upd(models.PurchaseItem)
                              .where(models.PurchaseItem.payment_method == old_val)
                              .values(payment_method=new_val))
        updated += r.rowcount or 0
    left = await db.execute(select(_f.count(models.PurchaseItem.id)).where(
        models.PurchaseItem.payment_method.in_(["承兑", "预付"])))
    left_count = left.scalar() or 0
    if updated:
        await db.commit()
        log.info("[backfill_payment_method_v2] 改写 %d 条为新付款方式值", updated)
    if left_count:
        log.warning("[backfill_payment_method_v2] %d 条仍是「承兑/预付」旧值，无法自动对应新5值，保留原值待人工编辑", left_count)
    return {"updated": updated, "left_ambiguous": left_count}


async def backfill_auto_reconcile_invoice_status(db: AsyncSession) -> dict:
    """🆕 对账状态自动化规则补跑一次：现金全款/对公全款 + 已收货 + 已付清 的存量「待对账」明细，
    直接判定为「已对账」，跟新记录此后的自动规则保持一致。必须排在 backfill_payment_method_v2
    之后跑（付款方式先改写成新5值，这里才能按新值匹配到）。"""
    from sqlalchemy import update as _upd
    r = await db.execute(
        _upd(models.PurchaseItem)
        .where(
            models.PurchaseItem.invoice_status == "待对账",
            models.PurchaseItem.payment_method.in_(["现金全款", "对公全款"]),
            models.PurchaseItem.arrival_date.isnot(None),
            models.PurchaseItem.received_amount > 0,
            models.PurchaseItem.paid_amount >= models.PurchaseItem.received_amount - 0.005,
        )
        .values(invoice_status="已对账")
    )
    updated = r.rowcount or 0
    if updated:
        await db.commit()
        log.info("[backfill_auto_reconcile_invoice_status] 自动置已对账 %d 条", updated)
    return {"updated": updated}


async def backfill_employee_no(db: AsyncSession) -> dict:
    """🆕 #202 给存量员工按 id 顺序补企业工号(00001 起,自增)；已有工号的跳过。"""
    r = await db.execute(select(models.Employee).order_by(models.Employee.id))
    emps = list(r.scalars().all())
    used = {int(e.emp_no) for e in emps if e.emp_no and e.emp_no.isdigit()}
    nxt = (max(used) + 1) if used else 1
    filled = 0
    for e in emps:
        if e.emp_no:
            continue
        while nxt in used:
            nxt += 1
        e.emp_no = f"{nxt:05d}"
        used.add(nxt)
        nxt += 1
        filled += 1
    if filled:
        await db.commit()
        log.info("[backfill_employee_no] 补企业工号 %d 人", filled)
    return {"filled": filled}


async def backfill_oa_departments(db: AsyncSession) -> dict:
    """🆕 OA 部门字典默认值（幂等）：首次启动灌入常见部门；已存在则跳过，不覆盖管理层后续的改名/增删。
    lead_role 只给"有分组的部门"（普通员工/主管两个角色）设主管角色，让主管能看到本部门全部申请；
    人事/财务/物流这类单一角色部门直接把该角色设为 lead_role（该角色本身即视同"部门负责人"）。"""
    DEFAULTS = [
        ("销售部", "sales_lead"), ("采购部", "buyer_lead"), ("售后部", "as_lead"),
        ("设计部", "design_lead"), ("生产部", "pm_lead"), ("仓库", "warehouse_lead"),
        ("电工部", "electric_lead"), ("物流发货部", None), ("财务部", "finance"), ("人事部", "hr"),
        ("管理部", "manager"),   # 🆕 #203 管理层部门（总经理等），存量库启动时补建
    ]
    r = await db.execute(select(models.Department.name))
    existing = {n for (n,) in r.all()}
    added = 0
    for i, (name, lead_role) in enumerate(DEFAULTS):
        if name in existing:
            continue
        db.add(models.Department(name=name, lead_role=lead_role, sort_order=i, enabled=True))
        added += 1
    if added:
        await db.commit()
        log.info("[backfill_oa_departments] 新增默认部门 %d 个", added)
    return {"added": added}


async def backfill_oa_doc_types(db: AsyncSession) -> dict:
    """🆕 OA 单据类型字典默认值（幂等）：首次启动灌入业务方明确列出的8种单据类型。
    key 是历史申请/审批链配置引用的稳定标识，不因后续改名/重新排序而变。"""
    DEFAULTS = [
        ("trip", "business", "出差申请"), ("hospitality", "business", "招待申请"),
        ("company_car", "business", "公车申请"), ("private_car", "business", "私车公用申请"),
        ("other_biz", "business", "其他申请"),
        ("sales_commission", "business", "销售提成申请"),   # 🆕 反馈#217 销售提成申请(专用表单)
        ("travel_expense", "reimbursement", "差旅费用报销"), ("expense", "reimbursement", "费用报销"),
        ("purchase", "purchase", "采购申请"),
        ("payment", "business", "付款申请"),   # 🆕 反馈#285 付款申请(收款单位/金额/事由/期望付款日期)
        # 🆕 反馈 2026-08-07（杨坛）：付款申请拆成对公/现金两类——**审批流程不一样**。
        #    顺带解决 #348 的别扭：现金付款根本没有银行账户，却被要求填账号和开户行。
        ("payment_public", "business", "对公付款申请"),
        ("payment_cash", "business", "现金付款申请"),
        # 🆕 反馈#402（李昌奇）：只有对公和现金，付给个人（劳务费/私账代付/个人报销转账）
        #   没有对应的单子，只能挂到对公里，收款单位填个人名字——财务和审计都不好看。
        ("payment_private", "business", "对私付款申请"),
    ]
    r = await db.execute(select(models.OaDocTypeDict.key))
    existing = {k for (k,) in r.all()}
    added = 0
    for i, (key, category, label) in enumerate(DEFAULTS):
        if key in existing:
            continue
        db.add(models.OaDocTypeDict(key=key, category=category, label=label, sort_order=i, enabled=True))
        added += 1
    if added:
        await db.commit()
        log.info("[backfill_oa_doc_types] 新增默认单据类型 %d 个", added)
    return {"added": added}


async def seed_payment_private_flow(db: AsyncSession) -> dict:
    """🆕 #402 对私付款申请：把对公付款的审批链复制一份给它（幂等）。

    ⚠️ 光在字典里加一个类型是不够的：新类型没有审批链，用户一提交就撞
       「『XX部』的『对私付款申请』尚未配置审批流程」——功能上线即不可用。
       这是 2026-08-07 拆对公/现金时踩过的同一个坑（见 split_payment_doc_type）。
    复制**对公**而不是现金：对私同样是转账、同样要走账号，金额和风险量级更接近对公；
    要短流程财务再去【审批流程设置】里自己调。
    """
    exists = (await db.execute(select(func.count(models.OaApprovalStep.id))
                               .where(models.OaApprovalStep.doc_type == "payment_private"))).scalar() or 0
    if exists:
        return {"skipped": "已有审批链"}
    src = list((await db.execute(select(models.OaApprovalStep)
                                 .where(models.OaApprovalStep.doc_type == "payment_public"))).scalars().all())
    if not src:   # 对公也没配（全新库），等管理层自己配，别凭空造一条
        return {"skipped": "对公付款还没有审批链，无可复制"}
    for st in src:
        db.add(models.OaApprovalStep(
            department_id=st.department_id, doc_type="payment_private", step_order=st.step_order,
            approver_role=st.approver_role, approver_user_id=st.approver_user_id,
            step_label=st.step_label, enabled=st.enabled))
    await db.commit()
    log.info("[seed_payment_private_flow] 从对公付款复制审批链 %d 条到对私付款", len(src))
    return {"copied": len(src)}


async def backfill_oa_paid_status(db: AsyncSession) -> dict:
    """🆕 #412：把「已经付过款但状态还写着 approved」的 OA 单回刷成 paid。幂等。

    背景：`mark_paid` 原来把状态写回 `approved`（而不是 paid），于是**付过款的单和
    只是批过的单在列表上一模一样**——杨坛看到的全是「已通过」，判断不了钱走没走。
    2026-08-25 线上：44 单已经填了付款时间(pay_at)，状态却都是 approved。

    ⚠️ 判据用 `pay_at IS NOT NULL` 是安全的：全库只有 `mark_paid` 一处写 OaRequest.pay_at
       （aftersales 那两处写的是 AfterSales.pay_at，不同的表）。填了这个时间 = 真走过付款那一步。
    ⚠️ 回刷**不会改变任何报表的数字**：本次已经把 paid 加进 `_OA_DONE_STATUS` /
       `_OA_COST_STATUS` / 财务支出总览三处白名单，approved 和 paid 都算进去。
       （要是没加就回刷，44 单的钱会当场从财务报表里消失——这一步的顺序不能反。）
    """
    r = await db.execute(
        sa_update(models.OaRequest)
        .where(models.OaRequest.pay_at.isnot(None),
               models.OaRequest.status == "approved")
        .values(status="paid"))
    n = r.rowcount or 0
    if n:
        await db.commit()
        log.info("[backfill_oa_paid_status] %d 单已付款的 OA 申请回刷为 paid", n)
    return {"updated": n}


async def backfill_order_type_and_dept_orders(db: AsyncSession) -> dict:
    """🆕 2026-06-20（幂等）：给存量 SalesLedger 补 order_type（默认工厂制作订单，2026-008 为调货订单）。
    注：原"为进行中项目补建 design/electric/produce 任务单"已于 2026-06-23 停用——它每次启动都跑、
    会让管理层删除/作废的任务单复活成"待分派"，与删除语义冲突；现网项目均已派单，使命已完成。
    """
    from sqlalchemy import update as _upd

    # —— 1. order_type ——
    res = await db.execute(
        _upd(models.SalesLedger)
        .where(models.SalesLedger.order_type == None)   # noqa: E711
        .values(order_type="工厂制作订单")
    )
    type_set = res.rowcount or 0

    # 把 2026-008 单独改成调货订单
    res008 = await db.execute(
        select(models.Project).where(models.Project.code == "2026-008")
    )
    p008 = res008.scalar_one_or_none()
    if p008:
        await db.execute(
            _upd(models.SalesLedger)
            .where(models.SalesLedger.project_id == p008.id)
            .values(order_type="调货订单")
        )

    # —— 2.（已停用）补建部门任务单 ——
    # 🆕 2026-06-23 停用：此一次性回填原为"上线前存量老项目"补建 design/electric/produce 任务单，
    # 现网项目均已派单，使命已完成。且它每次启动都跑、按 (项目,部门) 缺失即补，会让管理层
    # 「删除/作废」的任务单在重启后复活成"待分派"，与删除/作废语义冲突，故停用。
    # 如个别老项目确需补单，请由销售/管理层手工下单。
    orders_created = 0

    if type_set:
        await db.commit()
    log.info(
        "[backfill_order_type_and_dept_orders] order_type 补 %d 行，dept_orders 补 %d 条",
        type_set, orders_created,
    )
    return {"order_type_set": type_set, "orders_created": orders_created}


async def backfill_v2_template_for_058_plus(db: AsyncSession) -> dict:
    """🆕 2026-07-01：对编号 >= 2026-058 的项目强制对齐到"最新6表模板"。

    背景：2026-06-24 模板更新（钣金装配 16列→12列，新增激光件清单）仅对新建项目生效；
    2026-058 及之后的项目为新版业务口径，均应采用 6 表模板（客户确认）。

    操作（幂等）：
    1. 缺少「激光件清单」→ 补建空表（按当前模板字段）
    2. 「钣金装配」仍为旧 16 列格式（LEGACY_SHEET_TEMPLATES）且无任何记录 → 清空字段后
       按当前 12 列模板重建；若已有数据则跳过（不丢数据）

    不处理：
    - 编号 < 2026-058 的项目（保留旧模板，客户旧项目不动）
    - 已删除项目
    - 标准件清单/外协加工/不锈钢原料下料单（与旧模板字段相同，无需变更）
    - 电工采购单（已由 backfill_elec_po_sheet 统一处理，本函数不重复）
    """
    from sqlalchemy import delete as sql_delete
    from .sheet_templates import SHEET_TEMPLATES, LEGACY_SHEET_TEMPLATES
    from .routers.projects_router import _create_sheet_with_fields

    # 找出 code >= "2026-058" 的活跃项目
    res = await db.execute(
        select(models.Project).where(
            models.Project.is_deleted == False,   # noqa: E712
            models.Project.code >= "2026-058",
        )
    )
    target_projects = list(res.scalars().all())
    if not target_projects:
        return {"laser_added": 0, "bangin_rebuilt": 0, "skipped_data": 0}

    target_pids = [p.id for p in target_projects]
    pid_to_code = {p.id: p.code for p in target_projects}

    # 取所有相关 datasheet
    res = await db.execute(
        select(models.Datasheet).where(models.Datasheet.project_id.in_(target_pids))
    )
    all_ds = list(res.scalars().all())
    ds_by_pid: dict[int, dict[str, models.Datasheet]] = {}
    for d in all_ds:
        ds_by_pid.setdefault(d.project_id, {})[d.name] = d

    laser_tpl = SHEET_TEMPLATES["激光件清单"]
    bangin_new_tpl = SHEET_TEMPLATES["钣金装配"]
    bangin_legacy_sets = [set(v) for v in LEGACY_SHEET_TEMPLATES.get("钣金装配", [])]

    laser_added = 0
    bangin_rebuilt = 0
    skipped_data = 0

    for pid in target_pids:
        sheets = ds_by_pid.get(pid, {})

        # —— 1. 补建激光件清单 ——
        if "激光件清单" not in sheets:
            # sort_order: 放在现有最后一张之后（或默认 4）
            max_order = max((d.sort_order for d in sheets.values()), default=3)
            await _create_sheet_with_fields(
                db, pid, "激光件清单", list(laser_tpl), max_order + 1
            )
            laser_added += 1
            log.info("[backfill_v2_template_058+] %s 补建激光件清单", pid_to_code[pid])

        # —— 2. 钣金装配旧格式（16列）→ 升级到新 12 列（无数据时） ——
        bangin = sheets.get("钣金装配")
        if bangin is None:
            continue
        # 取字段
        res = await db.execute(
            select(models.Field).where(models.Field.datasheet_id == bangin.id)
        )
        fields = list(res.scalars().all())
        field_set = {(f.name or "").strip() for f in fields}

        # 已经是新模板 → 跳过
        if field_set == set(bangin_new_tpl):
            continue
        # 不是历史格式 → 跳过（可能已是非标结构，不动）
        if not any(field_set == legacy_set for legacy_set in bangin_legacy_sets):
            continue

        # 检查是否有数据记录
        res = await db.execute(
            select(models.Record.id).where(
                models.Record.datasheet_id == bangin.id
            ).limit(1)
        )
        has_records = res.scalar_one_or_none() is not None
        if has_records:
            skipped_data += 1
            log.info(
                "[backfill_v2_template_058+] %s 钣金装配有存量数据，跳过格式升级",
                pid_to_code[pid],
            )
            continue

        # 无数据 → 清空字段 + 按新模板重建
        field_ids = [f.id for f in fields]
        if field_ids:
            await db.execute(sql_delete(models.FieldPermission).where(
                models.FieldPermission.field_id.in_(field_ids)
            ))
            await db.execute(sql_delete(models.Field).where(
                models.Field.id.in_(field_ids)
            ))
        for sort_i, tpl_name in enumerate(bangin_new_tpl):
            db.add(models.Field(
                datasheet_id=bangin.id,
                name=tpl_name,
                type=_tpl_field_type(tpl_name),
                sort_order=sort_i,
                config=_tpl_field_config(tpl_name),
            ))
        bangin_rebuilt += 1
        log.info(
            "[backfill_v2_template_058+] %s 钣金装配 16列旧格式→12列新格式",
            pid_to_code[pid],
        )

    if laser_added or bangin_rebuilt:
        await db.commit()
    log.info(
        "[backfill_v2_template_058+] 激光件清单补建 %d 个，钣金装配格式升级 %d 个，"
        "有数据跳过 %d 个",
        laser_added, bangin_rebuilt, skipped_data,
    )
    return {"laser_added": laser_added, "bangin_rebuilt": bangin_rebuilt,
            "skipped_data": skipped_data}


async def split_mixed_supplier_po(db: AsyncSession) -> int:
    """存量修复(#147/#148)：把「一个采购单号混了多个 (供应商/采购员/下单日期)」的自动采购单拆开。

    历史 `_next_po_no` 用 COUNT(DISTINCT) 算序号,删单留下空档后会算出一个已存在的号,
    新生成的单就并进老单里,导致同一 po_no 串了多个供应商(账目/PDF 抬头全乱)。
    - 只处理自动生成的 `TH{yyyymmdd}-NNN` 号;历史导入的自定义单号不动。
    - 按 (供应商, 采购员, 下单日期) 分组,一次正常生成=一个组;>1 组即为被误并,拆开。
    - 第一组(最早)保留原号,其余组各分一个「当日最大后缀+1」的新号,永不与现有号冲突。
    - 幂等:拆完每个 po_no 只剩一个组,再次运行不动任何行。
    """
    from collections import defaultdict
    r = await db.execute(
        select(models.PurchaseItem)
        .where(models.PurchaseItem.po_no.isnot(None))
        .order_by(models.PurchaseItem.id))
    items = list(r.scalars().all())
    by_po: dict[str, list] = defaultdict(list)
    for it in items:
        by_po[it.po_no].append(it)
    po_re = re.compile(r"^(TH\d{8}-)(\d+)$")
    max_seq: dict[str, int] = defaultdict(int)   # 每个日期前缀现有最大后缀
    for po in by_po:
        m = po_re.match(po or "")
        if m:
            max_seq[m.group(1)] = max(max_seq[m.group(1)], int(m.group(2)))
    fixed_groups = 0
    for po, its in list(by_po.items()):
        m = po_re.match(po or "")
        if not m:
            continue   # 非自动号(历史导入)不动
        prefix = m.group(1)
        groups: dict[tuple, list] = defaultdict(list)
        for it in its:
            groups[(it.supplier_id, it.buyer_id, it.delivery_date)].append(it)
        if len(groups) <= 1:
            continue
        for idx, (_key, gitems) in enumerate(groups.items()):
            if idx == 0:
                continue   # 第一组(最早)保留原号
            max_seq[prefix] += 1
            new_po = f"{prefix}{max_seq[prefix]:03d}"
            for it in gitems:
                it.po_no = new_po
            fixed_groups += 1
    if fixed_groups:
        await db.commit()
        log.info("[split_mixed_supplier_po] 拆分 %d 个被误并的采购单组", fixed_groups)
    return fixed_groups


async def run_all(db: AsyncSession) -> None:
    """启动时调用：依次跑所有迁移；任一失败只 warn 不阻塞启动。"""
    try:
        await fix_oa_activated_at_tz(db)
    except Exception as e:
        log.warning("fix_oa_activated_at_tz failed: %s", e)
    try:
        await backfill_user_roles(db)
    except Exception as e:
        log.warning("backfill_user_roles failed: %s", e)
    try:
        await backfill_user_menus(db)   # 🆕 一级菜单按账号配置：存量回填（须在 backfill_user_roles 之后）
    except Exception as e:
        log.warning("backfill_user_menus failed: %s", e)
    try:
        await cleanup_deleted_project_data(db)
    except Exception as e:
        log.warning("cleanup_deleted_project_data failed: %s", e)
    try:
        await backfill_empty_project_members(db)
    except Exception as e:
        log.warning("backfill_empty_project_members failed: %s", e)
    try:
        await backfill_members_all_users_all_projects(db)
    except Exception as e:
        log.warning("backfill_members_all_users_all_projects failed: %s", e)
    try:
        await cleanup_rownum_fields(db)
    except Exception as e:
        log.warning("cleanup_rownum_fields failed: %s", e)
    try:
        await backfill_project_header_from_datasheets(db)
    except Exception as e:
        log.warning("backfill_project_header_from_datasheets failed: %s", e)
    try:
        await cleanup_filler_columns(db)
    except Exception as e:
        log.warning("cleanup_filler_columns failed: %s", e)
    try:
        await rename_known_sheets_v3(db)   # 改名须在模板对齐/清理之前
    except Exception as e:
        log.warning("rename_known_sheets_v3 failed: %s", e)
    try:
        await migrate_sheet_template_v2(db)
    except Exception as e:
        log.warning("migrate_sheet_template_v2 failed: %s", e)
    try:
        await align_known_sheet_fields_to_template(db)
    except Exception as e:
        log.warning("align_known_sheet_fields_to_template failed: %s", e)
    try:
        await cleanup_misaligned_known_sheets(db)
    except Exception as e:
        log.warning("cleanup_misaligned_known_sheets failed: %s", e)
    try:
        await sync_overview_to_header(db)
    except Exception as e:
        log.warning("sync_overview_to_header failed: %s", e)
    try:
        await sync_header_to_overview(db)
    except Exception as e:
        log.warning("sync_header_to_overview failed: %s", e)
    try:
        await backfill_template_sheets_for_empty_projects(db)
    except Exception as e:
        log.warning("backfill_template_sheets_for_empty_projects failed: %s", e)
    try:
        await backfill_completion_date(db)
    except Exception as e:
        log.warning("backfill_completion_date failed: %s", e)
    try:
        await normalize_overview_date_fields(db)
    except Exception as e:
        log.warning("normalize_overview_date_fields failed: %s", e)
    try:
        await align_overview_fields_to_template(db)
    except Exception as e:
        log.warning("align_overview_fields_to_template failed: %s", e)
    try:
        await merge_buyers_into_purchase(db)
    except Exception as e:
        log.warning("merge_buyers_into_purchase failed: %s", e)
    try:
        await backfill_attachment_pushed_at(db)   # 🆕 #338 存量附件补推送时间（下游排序用）
    except Exception as e:
        log.warning("backfill_attachment_pushed_at failed: %s", e)
    try:
        await backfill_datasheet_imported_at(db)
    except Exception as e:
        log.warning("backfill_datasheet_imported_at failed: %s", e)
    try:
        # ⚠️ 必须在 backfill_sales_ledger 之前：标记没打上，下面就会给备机补台账
        await backfill_spare_marker(db)
    except Exception as e:
        log.warning("backfill_spare_marker failed: %s", e)
    try:
        await backfill_sales_ledger(db)
    except Exception as e:
        log.warning("backfill_sales_ledger failed: %s", e)
    try:
        await backfill_shipments(db)
    except Exception as e:
        log.warning("backfill_shipments failed: %s", e)
    try:
        await backfill_quality_queue(db)
    except Exception as e:
        await db.rollback()
        log.warning("backfill_quality_queue failed: %s", e)
    try:
        await dedupe_elec_po_sheets(db)   # 先去重,再补建
    except Exception as e:
        log.warning("dedupe_elec_po_sheets failed: %s", e)
    try:
        await backfill_elec_po_sheet(db)
    except Exception as e:
        log.warning("backfill_elec_po_sheet failed: %s", e)
    try:
        await backfill_elec_po_from_uploaded(db)   # 必须在补建第5表之后
    except Exception as e:
        log.warning("backfill_elec_po_from_uploaded failed: %s", e)
    try:
        await fix_elec_po_item_names(db)   # 🆕 #196 修'项目'列=项目编号的存量表
    except Exception as e:
        log.warning("fix_elec_po_item_names failed: %s", e)
    try:
        await add_location_column_to_known_sheets(db)   # 🆕 #195 存量进度表补「库位」列
    except Exception as e:
        log.warning("add_location_column_to_known_sheets failed: %s", e)
    try:
        await add_expected_arrival_column_to_purchase_sheets(db)   # 🆕 存量 5 张采购来源表补「预计到货」列
    except Exception as e:
        log.warning("add_expected_arrival_column_to_purchase_sheets failed: %s", e)
    try:
        await add_qty_column_to_outsource_sheets(db)   # 🆕 #484 存量「外协加工」表补「数量」列并回填采购数量
    except Exception as e:
        log.warning("add_qty_column_to_outsource_sheets failed: %s", e)
    try:
        await close_legacy_electric_done_orders(db)   # 🆕 #197 止损:卡在旧二步流的电工单置完成
    except Exception as e:
        log.warning("close_legacy_electric_done_orders failed: %s", e)
    try:
        # ⚠️ 必须排在 close_legacy_electric_done_orders **之后**：那条会把卡住的单子置成 done，
        #    回填只认 done 的单子，顺序反了这批就补不上标记。
        await backfill_electric_mainboard(db)   # 🆕 电工三步流：存量完成单补主板/电路标记
    except Exception as e:
        log.warning("backfill_electric_mainboard failed: %s", e)
    try:
        await backfill_project_visibility_from_overview_names(db)
    except Exception as e:
        log.warning("backfill_project_visibility_from_overview_names failed: %s", e)
    try:
        await normalize_tax_rate_no_invoice(db)
    except Exception as e:
        log.warning("normalize_tax_rate_no_invoice failed: %s", e)
    try:
        await backfill_order_type_and_dept_orders(db)
    except Exception as e:
        log.warning("backfill_order_type_and_dept_orders failed: %s", e)
    try:
        await backfill_v2_template_for_058_plus(db)
    except Exception as e:
        log.warning("backfill_v2_template_for_058_plus failed: %s", e)
    try:
        await backfill_material_dict(db)
    except Exception as e:
        log.warning("backfill_material_dict failed: %s", e)
    try:
        await backfill_supplier_category_dict(db)
    except Exception as e:
        log.warning("backfill_supplier_category_dict failed: %s", e)
    try:
        await backfill_payment_method_v2(db)
    except Exception as e:
        log.warning("backfill_payment_method_v2 failed: %s", e)
    try:
        await backfill_auto_reconcile_invoice_status(db)
    except Exception as e:
        log.warning("backfill_auto_reconcile_invoice_status failed: %s", e)
    try:
        await backfill_oa_departments(db)
    except Exception as e:
        log.warning("backfill_oa_departments failed: %s", e)
    try:
        await backfill_employee_no(db)   # 🆕 #202 存量员工补工号
    except Exception as e:
        log.warning("backfill_employee_no failed: %s", e)
    try:
        await backfill_oa_doc_types(db)
    except Exception as e:
        log.warning("backfill_oa_doc_types failed: %s", e)
    try:
        # ⚠️ 必须排在 backfill_oa_doc_types **之后**：那一步先把
        #    payment_public / payment_cash 建出来，这一步才有东西可复制审批链。
        #    放前面的话它什么也不做，而且不会报错——是个静默失效。
        await split_payment_doc_type(db)
    except Exception as e:
        log.warning("split_payment_doc_type failed: %s", e)
    try:
        # ⚠️ 同样必须排在 backfill_oa_doc_types 之后（理由同上）：
        #    它要从**对公付款**的审批链复制一份给对私，前面那步得先把类型建出来。
        await seed_payment_private_flow(db)
    except Exception as e:
        log.warning("seed_payment_private_flow failed: %s", e)
    try:
        # ⚠️ 必须排在「paid 已加进各报表白名单」之后（那是代码改动，随本次一起上线）：
        #   先回刷再改白名单的话，44 单的钱会当场从财务报表里消失。
        await backfill_oa_paid_status(db)
    except Exception as e:
        log.warning("backfill_oa_paid_status failed: %s", e)
    try:
        await split_mixed_supplier_po(db)
    except Exception as e:
        log.warning("split_mixed_supplier_po failed: %s", e)
    try:
        await route_pending_pm_feedbacks_to_design(db)   # 🆕 反馈#228 装配反馈不再经主管审批,存量 pending_pm 直转设计接收
    except Exception as e:
        log.warning("route_pending_pm_feedbacks_to_design failed: %s", e)
    try:
        await backfill_supplier_bank_accounts(db)   # 🆕 #426 供应商单账号 → 多账号表（默认账号）
    except Exception as e:
        log.warning("backfill_supplier_bank_accounts failed: %s", e)


async def backfill_supplier_bank_accounts(db: AsyncSession) -> int:
    """🆕 反馈#426：存量供应商的单个收款账号搬进 supplier_bank_accounts，设为默认。
    幂等：只处理「列上有账号、表里一条都没有」的供应商；已迁过的不会重复插。"""
    from . import models
    from sqlalchemy import select, exists
    has_row = exists().where(models.SupplierBankAccount.supplier_id == models.Supplier.id)
    sups = (await db.execute(select(models.Supplier).where(
        models.Supplier.bank_account.isnot(None), models.Supplier.bank_account != "", ~has_row))).scalars().all()
    for s in sups:
        db.add(models.SupplierBankAccount(supplier_id=s.id, bank_name=s.bank_name,
                                          bank_account=s.bank_account.strip(), is_default=True))
    if sups:
        await db.commit()
        log.info("[backfill_supplier_bank_accounts] %d 家供应商搬入默认收款账号", len(sups))
    return len(sups)
