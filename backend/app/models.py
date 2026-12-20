"""ORM 模型 - SQLAlchemy 2.0"""
from datetime import datetime
from typing import Optional
from sqlalchemy import String, Text, ForeignKey, DateTime, UniqueConstraint, CheckConstraint, Boolean, false, func
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON as _BaseJSON
from sqlalchemy.dialects.postgresql import JSONB
from .database import Base


def PortableJSON():
    """PG 用 JSONB，其它（SQLite）用通用 JSON。"""
    return _BaseJSON().with_variant(JSONB(), "postgresql")




class Role(Base):
    __tablename__ = "roles"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[Optional[str]] = mapped_column(String(255))
    # 🆕 消息推送人标记：主管类角色收逾期/预警推送（权限管理页可改）
    can_push: Mapped[bool] = mapped_column(default=False)


# 🆕 用户↔角色 多对多关联（一个用户可配置多个角色，权限取并集）。
# 用户的角色集为「平等多角色」：无主次之分；User.role_id 仅作为存量兼容锚点
# （恒等于其角色之一），新逻辑一律读 User.role_codes / role_ids / has_role()。
class UserRole(Base):
    __tablename__ = "user_roles"
    __table_args__ = (UniqueConstraint("user_id", "role_id", name="uq_user_role"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"), index=True)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    full_name: Mapped[Optional[str]] = mapped_column(String(64))
    email: Mapped[Optional[str]] = mapped_column(String(128))
    password_hash: Mapped[str] = mapped_column(String(255))
    password_must_change: Mapped[bool] = mapped_column(default=False)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"))
    is_active: Mapped[bool] = mapped_column(default=True)
    # 🆕 企业微信 userid（手动绑定，F1 口径；空=未绑定，推送降级站内）
    wxid: Mapped[Optional[str]] = mapped_column(String(64))
    # 🆕 v3 M16：导出权限（审批通过后永久放行；管理层天然有）
    can_export: Mapped[bool] = mapped_column(default=False)
    # 🆕 #7 按账号隐藏的二级菜单(tab) key 列表（形如 "finance:pay_payment"）；空=按角色可见全部 tab
    hidden_tabs: Mapped[Optional[list]] = mapped_column(PortableJSON())
    # 🆕 反馈#268 按账号额外开通的管理组菜单 key（如 "dict-admin" 字典设置）；空=无额外开通
    #   ⚠️ 2026-07-21 起停用：存量值由 backfill_user_menus 并入 menus；读取侧只保留列不删
    grant_menus: Mapped[Optional[list]] = mapped_column(PortableJSON())
    # 🆕 一级菜单按账号配置：该账号完整的一级菜单 key 清单（业务 MENU_DEFS + 管理组
    #   ADMIN_MENU_DEFS 混合）；NULL=未配置（运行时兜底 DEFAULT_ACCOUNT_MENUS）。
    #   角色菜单矩阵已废除；admin/manager 天然全可见、不读本列。
    menus: Mapped[Optional[list]] = mapped_column(PortableJSON())
    # 🆕 审批代理人：OA 审批链「指定到人」后，本人休假/出差就会把单子卡死。
    #   本人超过 OA_DEPUTY_TAKEOVER_DAYS 天没处理，这个人也能批（本人仍然能批，不是转移）。
    #   只对「指定到人」的步骤生效；按角色配的步骤谁在岗谁批，本来就不会卡。
    deputy_uid: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_login: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # 锚点角色（存量兼容/展示无关）：恒等于 roles 中的一个
    role: Mapped["Role"] = relationship(lazy="joined")
    # 🆕 全部角色（平等，无主次）；selectin 预加载供 deps/menus 同步读取。
    # viewonly：只读关系，写入统一走 user_roles 关联表（Core）——避免 async 下
    # 赋值触发同步 lazy-load(MissingGreenlet) 及与 ORM 二次同步冲突。
    roles: Mapped[list["Role"]] = relationship(
        secondary="user_roles", lazy="selectin", order_by="Role.id", viewonly=True,
    )

    # ---- 多角色辅助（全系统权限判断统一走这三个，取并集语义）----
    @property
    def role_codes(self) -> set[str]:
        """用户全部角色 code 的集合（含锚点 role，去重）。"""
        codes = {r.code for r in self.roles} if self.roles else set()
        if self.role and self.role.code:
            codes.add(self.role.code)
        # 🆕 财务主管 ⊇ 财务：finance_lead 自动拥有 finance 的一切能力（菜单/请款审批/付款/售后费用等）
        #   一处实现，所有 has_role/require_roles("finance")、菜单矩阵、前端 hasRole 全部生效。
        if "finance_lead" in codes:
            codes.add("finance")
        return codes

    @property
    def role_ids(self) -> list[int]:
        """用户全部角色 id（含锚点 role_id，去重；字段权限按此 IN 查询）。"""
        ids = [r.id for r in self.roles] if self.roles else []
        if self.role_id and self.role_id not in ids:
            ids.append(self.role_id)
        return ids

    def has_role(self, *codes: str) -> bool:
        """用户是否拥有 codes 中的任一角色（并集判断）。"""
        return bool(self.role_codes & set(codes))


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[Optional[str]] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="进行中")
    manager_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    is_deleted: Mapped[bool] = mapped_column(default=False)
    # 项目一览表的自定义列值：{ field_id: value }
    extra: Mapped[Optional[dict]] = mapped_column(
        PortableJSON(),
        default=dict,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    manager: Mapped[Optional["User"]] = relationship(foreign_keys=[manager_id], lazy="joined")


class ProjectMember(Base):
    __tablename__ = "project_members"
    __table_args__ = (UniqueConstraint("project_id", "user_id", name="uq_project_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    permission: Mapped[str] = mapped_column(String(16), default="edit")  # edit / view
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped["User"] = relationship(lazy="joined")


# ---------- 数据表 ----------
class Datasheet(Base):
    """项目下的"工作表"（飞书叫"数据表"，原 Excel 中的 sheet）"""
    __tablename__ = "datasheets"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    sort_order: Mapped[int] = mapped_column(default=0)
    # 表格上方的标题行（导入时保留 Excel 前 N 行作为只读标题）：JSON list[list[str]]
    header_lines: Mapped[Optional[str]] = mapped_column(Text)
    # 🆕 v3 P-16：最近一次 Excel 导入时间（四表"已导入"以此判定，设计完成 D1 校验读它）
    imported_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # 🆕 v3 §十七：装配前置三表完成标记（管理层/生产主管/设计师标记；与 imported_at 独立）
    done_flag: Mapped[bool] = mapped_column(default=False)
    done_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Field(Base):
    """数据表的字段（列）。type 决定单元格类型与渲染方式。"""
    __tablename__ = "fields"
    id: Mapped[int] = mapped_column(primary_key=True)
    datasheet_id: Mapped[int] = mapped_column(
        ForeignKey("datasheets.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(128))
    # text / number / date / select / multi_select / person
    type: Mapped[str] = mapped_column(String(32), default="text")
    sort_order: Mapped[int] = mapped_column(default=0)
    config: Mapped[Optional[str]] = mapped_column(Text)  # JSON 字符串：select 选项 / date 格式等
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Record(Base):
    """行。所有 cell 值都用一个 JSONB 列 values 装着：{ field_id: value }"""
    __tablename__ = "records"
    id: Mapped[int] = mapped_column(primary_key=True)
    datasheet_id: Mapped[int] = mapped_column(
        ForeignKey("datasheets.id", ondelete="CASCADE"), index=True
    )
    sort_order: Mapped[int] = mapped_column(default=0)
    # PostgreSQL JSONB；SQLAlchemy 自动序列化
    values: Mapped[Optional[dict]] = mapped_column(
        PortableJSON(),
        default=dict,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    updated_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))



# ---------- 项目一览自定义列定义 ----------
class OverviewField(Base):
    __tablename__ = "overview_fields"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    # text / number / date / select / multi_select / person
    type: Mapped[str] = mapped_column(String(32), default="text")
    sort_order: Mapped[int] = mapped_column(default=0)
    config: Mapped[Optional[str]] = mapped_column(Text)  # JSON 字符串
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ---------- 字段级权限 ----------
class FieldPermission(Base):
    """项目数据表的字段级权限：(field_id, role_id) -> can_view/can_edit"""
    __tablename__ = "field_permissions"
    __table_args__ = (UniqueConstraint("field_id", "role_id", name="uq_field_role"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    field_id: Mapped[int] = mapped_column(ForeignKey("fields.id", ondelete="CASCADE"), index=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"))
    can_view: Mapped[bool] = mapped_column(default=True)
    can_edit: Mapped[bool] = mapped_column(default=True)


class OverviewFieldPermission(Base):
    """项目一览自定义列的字段级权限"""
    __tablename__ = "overview_field_permissions"
    __table_args__ = (UniqueConstraint("field_id", "role_id", name="uq_ovw_field_role"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    field_id: Mapped[int] = mapped_column(ForeignKey("overview_fields.id", ondelete="CASCADE"), index=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"))
    can_view: Mapped[bool] = mapped_column(default=True)
    can_edit: Mapped[bool] = mapped_column(default=True)


# ---------- 🆕 部门任务单（设计/电工/生产 派单→分派→接单→完成 状态机） ----------
class DeptOrder(Base):
    __tablename__ = "dept_orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    dept: Mapped[str] = mapped_column(String(16), index=True)   # design / electric / produce
    # pending_assign 待分派 / assigned 待接单 / in_progress 进行中 / done 已完成 / voided 作废
    status: Mapped[str] = mapped_column(String(20), default="pending_assign", index=True)
    worker_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    req_text: Mapped[Optional[str]] = mapped_column(Text)       # 下单要求
    start_date: Mapped[Optional[str]] = mapped_column(String(10))  # YYYY-MM-DD（B5：本人不可改，仅管理层）
    due_date: Mapped[Optional[str]] = mapped_column(String(10))
    done_date: Mapped[Optional[str]] = mapped_column(String(10))
    notify_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    design_done_flag:   Mapped[bool] = mapped_column(Boolean, default=False)  # 🆕 设计完成第一步
    # 🆕 电工部三步流（2026-08-12 业务确认）：主板完成 → 电路完成 → 上传电路图
    #   ⚠️ 两个日期不是一回事，别合并：
    #     done_date       = **主板完成**日 → 考核（效率/按时/逾期）只认它，due_date 也对着它
    #     wire_done_date  = **电路完成**日 → 这一刻才 status=done，物流 D5 闸门才放行
    #   电路图(circuit 附件)是第三步、必传，但**只在界面上催，不参与 status**——
    #   否则电工忘传图就会把整个项目的发货顶住（电工部现存 16 条逾期，最久 47 天）。
    mainboard_done_flag: Mapped[bool] = mapped_column(Boolean, default=False)   # 第一步：主板完成（结考核）
    wire_done_date: Mapped[Optional[str]] = mapped_column(String(10))           # 第二步：电路完成日
    electric_done_flag: Mapped[bool] = mapped_column(Boolean, default=False)  # 第二步：电路完成（旧名「接线完成」）
    ship_prep_done:     Mapped[bool] = mapped_column(Boolean, default=False)  # 🆕 #5 设计部发货准备(说明书/铭牌)完成
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    worker: Mapped[Optional["User"]] = relationship(foreign_keys=[worker_id], lazy="joined")
    project: Mapped["Project"] = relationship(lazy="joined")


# ---------- 🆕 2026-06-19 生产部分组派发（钣金组/装配组）：取代生产单的单人分派 ----------
class ProduceGroupTask(Base):
    """生产部主管把销售下单的生产任务（dept_orders.dept==produce）派发给「钣金组」「装配组」
    两个组，每组一行；两组都标记完成 → 父生产任务单 status=done（驱动发货闸门 D5/部门报表）。
    group: sheetmetal 钣金组 / assembly 装配组。"""
    __tablename__ = "produce_group_tasks"
    __table_args__ = (UniqueConstraint("order_id", "group", name="uq_produce_group"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("dept_orders.id"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    group: Mapped[str] = mapped_column(String(16), index=True)        # sheetmetal / assembly
    status: Mapped[str] = mapped_column(String(16), default="dispatched")  # dispatched / done
    worker_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)  # 派给本组的具体人
    due_date: Mapped[Optional[str]] = mapped_column(String(10))   # 🆕 本组预计完成(钣金/装配各填一个；报表按此算效率/逾期；填后锁定，仅管理层可改)
    dispatched_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    done_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    done_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    quality_queued: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    quality_done_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    quality_done_by: Mapped[Optional[int]] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    project: Mapped["Project"] = relationship(lazy="joined")


# ---------- 🆕 销售台账（§十三 19 列；一项目一行；台账为权威、关键日期同步 __o__） ----------
class SalesLedger(Base):
    __tablename__ = "sales_ledger"
    __table_args__ = (UniqueConstraint("project_id", name="uq_ledger_project"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    sales_uid: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    customer: Mapped[Optional[str]] = mapped_column(String(128))     # 客户单位
    cust_type: Mapped[Optional[str]] = mapped_column(String(16))     # 经销商 / 终端客户
    contract: Mapped[str] = mapped_column(String(8), default="无")   # 有 / 无
    contract_file_id: Mapped[Optional[int]] = mapped_column(ForeignKey("attachments.id"))
    amount: Mapped[float] = mapped_column(default=0)                  # 合同金额(元)
    tax_rate: Mapped[Optional[str]] = mapped_column(String(16))      # 13% / "/"(不开票)
    # 开票状态机(M03)：None 未申请 / applying 待主管审批 / pending_invoice 待财务开票 / invoiced 已开票
    invoice_state: Mapped[Optional[str]] = mapped_column(String(20), index=True)
    # 🆕 合并开票批次号：同一客户多个项目合并开票时共享同一 batch_id；None=单项目开票
    invoice_batch_id: Mapped[Optional[int]] = mapped_column(index=True)
    # 🆕 订单作废流(2026-06-18)：None 正常 / applying 待销售负责人审批 / voided 已作废(项目软删)
    void_state: Mapped[Optional[str]] = mapped_column(String(20), index=True)
    void_reason: Mapped[Optional[str]] = mapped_column(Text)
    # 🆕 下单审批流(2026-06-18)：None 已生效/历史 / pending 待主管审批 / draft 被退回可改
    # （仅销售员下单需审批；销售主管/管理层下单直接 None 生效。待审批/草稿期间不建各部门任务/发货单）
    order_state: Mapped[Optional[str]] = mapped_column(String(20), index=True)
    invoice_apply_file_id: Mapped[Optional[int]] = mapped_column(ForeignKey("attachments.id"))
    invoice_file_id: Mapped[Optional[int]] = mapped_column(ForeignKey("attachments.id"))
    prepay: Mapped[float] = mapped_column(default=0)                  # 预付
    prepay_note: Mapped[Optional[str]] = mapped_column(Text)          # 🆕 预付收款批注(支持插入时间戳)
    before_ship: Mapped[float] = mapped_column(default=0)             # 发货前付
    before_ship_note: Mapped[Optional[str]] = mapped_column(Text)     # 🆕 发货前付收款批注(支持插入时间戳)
    ship_receivable: Mapped[float] = mapped_column(default=0)         # 发货款应收
    balance: Mapped[float] = mapped_column(default=0)                 # 尾款
    balance_date: Mapped[Optional[str]] = mapped_column(String(10))   # 尾款日期
    balance_note: Mapped[Optional[str]] = mapped_column(Text)         # 🆕 反馈#233 尾款到账批注(支持插入时间戳;有批注则尾款日期显示"/")
    # 🆕 #332 插入到款时间会把 balance 清零，清零前把合同尾款额存这里；删批注即回填 balance 并清空本列。
    #   平时恒为 NULL，只有"已到账"的行才有值——用来兜住"清零不可逆"，不参与任何统计。
    balance_contract: Mapped[Optional[float]] = mapped_column(nullable=True)
    ship_date: Mapped[Optional[str]] = mapped_column(String(10))      # 发货日期（物流回传只读）
    order_type: Mapped[Optional[str]] = mapped_column(String(16))    # 🆕 调货订单 / 工厂制作订单
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    project: Mapped["Project"] = relationship(lazy="joined")
    sales_user: Mapped[Optional["User"]] = relationship(foreign_keys=[sales_uid], lazy="joined")


class SpareCall(Base):
    """销售订单调用的备机；每个订单只有一条，待审批及生效订单均占用数量。"""
    __tablename__ = "spare_calls"
    __table_args__ = (CheckConstraint("qty > 0", name="ck_spare_call_qty"),)

    ledger_id: Mapped[int] = mapped_column(ForeignKey("sales_ledger.id"), primary_key=True)
    spare_project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    qty: Mapped[int] = mapped_column()
    unit: Mapped[str] = mapped_column(String(8))


# ---------- 🆕 发货单（E1 一项目一单；M02 下单时建待发货行，M08 物流看板消费） ----------
class Shipment(Base):
    __tablename__ = "shipments"
    __table_args__ = (UniqueConstraint("project_id", name="uq_shipment_project"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending 待发货 / shipped 已发货
    receiver_name: Mapped[Optional[str]] = mapped_column(String(128))
    receiver_company: Mapped[Optional[str]] = mapped_column(String(128))  # 🆕 收货单位（与收货人分开）
    receiver_phone: Mapped[Optional[str]] = mapped_column(String(64))
    receiver_addr: Mapped[Optional[str]] = mapped_column(String(255))
    ship_doc_file_id: Mapped[Optional[int]] = mapped_column(ForeignKey("attachments.id"))
    # 🆕 #201 物料运输费(物流录入)：freight_payer 我方=计入公司成本(进支出总览/项目毛利)；到付=客户承担不计
    freight_cost: Mapped[Optional[float]] = mapped_column()
    freight_payer: Mapped[Optional[str]] = mapped_column(String(8), default="我方")  # 我方 / 到付
    freight_note: Mapped[Optional[str]] = mapped_column(String(128))
    shipment_note: Mapped[Optional[str]] = mapped_column(Text)  # 物流看板备注，与财务使用的运费说明分开
    shipped_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    shipped_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    # 🆕 发货清单：设计部推送仓库准备 -> 仓库备货完成 -> 物流可见（none/requested/ready）
    packlist_status: Mapped[str] = mapped_column(String(16), default="none")
    packlist_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    packlist_requested_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    packlist_ready_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    packlist_ready_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    project: Mapped["Project"] = relationship(lazy="joined")


# ---------- 🆕 统一附件（合同/图纸包/产物/发货单/物料清单等全系统复用） ----------
class Attachment(Base):
    """所有业务文件的统一存储索引。文件本体落 data/files/，按 ID 关联与撤回
    （不按文件名匹配——同名文件不会误删）。biz_type+biz_id 标记归属业务对象。"""
    __tablename__ = "attachments"
    id: Mapped[int] = mapped_column(primary_key=True)
    # contract / invoice_apply / invoice / order_input / order_start_output /
    # order_output / ship_doc / ship_list / aftersales_mat / purchase_list ...
    biz_type: Mapped[str] = mapped_column(String(32), index=True)
    biz_id: Mapped[Optional[int]] = mapped_column(index=True)  # 业务对象 id（如 order_id / ledger_id）
    kind: Mapped[Optional[str]] = mapped_column(String(32))    # 业务内细分（如产物 circuit/manual/sheetpkg）
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))             # 原始文件名
    ext: Mapped[Optional[str]] = mapped_column(String(16))
    size: Mapped[int] = mapped_column(default=0)
    # 🆕 #303 上传与推送分离：接单产物(设计图纸/电工电路图)上传后 pushed=0(待推送)，
    #   点「推送」置 1 后下游才可见；存量附件由 data_migration 补列(默认 TRUE=已推送，行为不变)
    pushed: Mapped[bool] = mapped_column(Boolean, default=True)
    # 🆕 #338 推送时间：下游（采购/生产各组）按此排序，避免多个设计师同时推送时漏单。
    #   存量由 data_migration 从 audit_logs(action=push) 回填；回填不到的退回 created_at。
    pushed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    path: Mapped[str] = mapped_column(String(512))             # 相对 files_dir 的存储路径
    uploaded_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ---------- 🆕 仓库组：物料主数据 + 出入库流水（实时库存=期初+Σ入−Σ出） ----------
class WhMaterial(Base):
    __tablename__ = "wh_materials"
    __table_args__ = (UniqueConstraint("name", "spec", name="uq_wh_material_name_spec"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[Optional[str]] = mapped_column(String(64), index=True)   # 物料编码（大类+中类+细分+流水,自动生成）
    category_id: Mapped[Optional[int]] = mapped_column(ForeignKey("material_categories.id"), index=True)  # 🆕 编码分类(细分类叶子)
    name: Mapped[str] = mapped_column(String(128), index=True)
    spec: Mapped[Optional[str]] = mapped_column(String(128))              # 规格型号
    category: Mapped[Optional[str]] = mapped_column(String(64))          # 类别（搅拌桨/标准件…）
    material_grade: Mapped[Optional[str]] = mapped_column(String(32))    # 🆕 材质（304不锈钢/碳钢/铝合金…，字典管理）
    unit: Mapped[str] = mapped_column(String(16), default="个")
    unit_price: Mapped[Optional[float]] = mapped_column()               # 🆕 需求三：参考单价（库存总览总价=现存×单价；物料主数据展示）
    location: Mapped[Optional[str]] = mapped_column(String(64))          # 库位（单仓仅文本）
    safety_stock: Mapped[float] = mapped_column(default=0)               # 安全库存（低于预警）
    init_stock: Mapped[float] = mapped_column(default=0)                 # 期初库存
    status: Mapped[str] = mapped_column(String(16), default="正常")       # 正常/停用
    custom_values: Mapped[Optional[dict]] = mapped_column(PortableJSON(), default=dict)  # 🆕 自定义字段值（存量行为空）
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WhTxn(Base):
    __tablename__ = "wh_txns"
    id: Mapped[int] = mapped_column(primary_key=True)
    material_id: Mapped[int] = mapped_column(ForeignKey("wh_materials.id"), index=True)
    biz_date: Mapped[str] = mapped_column(String(10), index=True)        # YYYY-MM-DD
    direction: Mapped[str] = mapped_column(String(4))                    # in / out
    qty: Mapped[float] = mapped_column(default=0)                        # 正数
    unit_price: Mapped[Optional[float]] = mapped_column()               # 🆕 单价（采购入库带采购单价）
    amount: Mapped[Optional[float]] = mapped_column()                   # 🆕 金额=qty×unit_price（库存金额/成本）
    purchase_item_id: Mapped[Optional[int]] = mapped_column(ForeignKey("purchase_items.id"), index=True)  # 🆕 采购收货自动入库来源
    source: Mapped[Optional[str]] = mapped_column(String(32))           # 采购入库/领料出库/冲红…
    party: Mapped[Optional[str]] = mapped_column(String(128))           # 供应商/领用方
    location: Mapped[Optional[str]] = mapped_column(String(64))         # 🆕 库位(入=放到哪/出=从哪领)
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"), index=True)
    ref_no: Mapped[str] = mapped_column(String(32), index=True)         # 单据号 RK/CKyyyymmdd-NNN
    operator_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    is_reversal: Mapped[bool] = mapped_column(default=False)            # 是否冲红单
    reversal_of: Mapped[Optional[int]] = mapped_column(ForeignKey("wh_txns.id"))  # 冲红指向的原单
    reversed: Mapped[bool] = mapped_column(default=False)              # 原单是否已被冲红
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    material: Mapped["WhMaterial"] = relationship(lazy="joined")


# ---------- 🆕 售后部（登记→审批→同步财务；§十五） ----------
class AfterSales(Base):
    __tablename__ = "aftersales"
    id: Mapped[int] = mapped_column(primary_key=True)
    # #158：以往项目(系统里没有的)允许只填名称→project_id 置空、project_name 存历史项目名
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"), index=True)
    project_name: Mapped[Optional[str]] = mapped_column(String(128))  # #158 历史项目名(project_id 为空时用)
    # 🆕 需求一：登记类型 aftersales 售后 / install 安装（同一流程、同一台账，费用口径「安装/售后费用」）
    kind: Mapped[str] = mapped_column(String(16), default="aftersales", index=True)
    problem: Mapped[str] = mapped_column(Text)
    # 费用总额。🆕 有明细(AfterSalesItem)时**由明细自动合计**写回这里——
    # 保持这一列是唯一的成本口径，售后侵蚀预警/成本报表/历史查询都不用改。
    cost: Mapped[float] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending/approved/rejected
    # 🆕 报销支腿：售后主管审批通过(status=approved)之后，钱还要财务核对发票再安排报销。
    #   ⚠️ 刻意**不**并进 status：status=approved 是"费用已确认发生"的成本口径，
    #      现有的成本统计和售后侵蚀预警都按它算，动它会连带改一堆地方。
    #   checking 待财务核对发票 / invoice_fix 发票有问题退回登记人重传 / reimbursed 已安排报销
    #   NULL = 旧流程登记的记录（没有报销支腿）
    pay_status: Mapped[Optional[str]] = mapped_column(String(16), index=True)
    pay_note: Mapped[Optional[str]] = mapped_column(Text)      # 财务核对备注 / 退回原因
    pay_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    pay_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    mat_file_id: Mapped[Optional[int]] = mapped_column(ForeignKey("attachments.id"))  # 售后物料清单（登记必传）
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    appr_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    appr_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    reject_reason: Mapped[Optional[str]] = mapped_column(Text)  # 🆕 #98 售后驳回原因
    # 🆕 反馈#444（杨坛）：出差的出发 / 结束时间，审批和财务核对时据此看差旅、住宿报得合不合理。
    #   存北京时间字符串「YYYY-MM-DD HH:MM」，不存带时区的 DateTime——
    #   这是人在现场填的墙上时间，转一道 UTC 再转回来只会多出错的机会。新登记必填，存量为空。
    trip_start: Mapped[Optional[str]] = mapped_column(String(16))
    trip_end: Mapped[Optional[str]] = mapped_column(String(16))

    project: Mapped[Optional["Project"]] = relationship(lazy="joined")
    items: Mapped[list["AfterSalesItem"]] = relationship(
        back_populates="parent", order_by="AfterSalesItem.sort_order, AfterSalesItem.id",
        cascade="all, delete-orphan")


class AfterSalesItem(Base):
    """🆕 售后/安装的费用清单一行：费用项 + 金额 + 对应发票。

    为什么要有：原来登记只能填一个**总额**加一份物料清单附件，发票没地方放，
    财务核对时还得回头找人要。而且售后的人只好再去 OA 里按"售后部/费用报销"报一遍，
    同一笔钱两边都算——生产上就抓到过：售后登记里 2025-120 记了 ¥216，
    OA 里又有一张「2025-120行星搅拌机售后维修」¥1,136。
    """
    __tablename__ = "aftersales_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    aftersales_id: Mapped[int] = mapped_column(
        ForeignKey("aftersales.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))                 # 费用项，如 配件费/差旅/住宿
    amount: Mapped[float] = mapped_column(default=0)
    # 发票附件。选填——有些费用当场拿不到发票，不能因此卡住登记；财务核对时再催。
    invoice_file_id: Mapped[Optional[int]] = mapped_column(ForeignKey("attachments.id"))
    # 🆕 反馈#445（杨坛）：一行可以传好几张发票（差旅一行好几张车票），几行也可以共用同一张发票
    #   （一张增值税票里含几样配件）——共用就是同一个附件 id 出现在几行的列表里。
    #   invoice_file_id 仍写**第一张**，老客户端、财务老界面、按 invoice_file_id IS NULL 数缺票的 SQL 都照旧能用；
    #   存量行这一列为空，读的时候退回 [invoice_file_id]（见 aftersales_router._inv_ids），不做回填。
    invoice_file_ids: Mapped[Optional[list]] = mapped_column(PortableJSON())
    # 🆕 反馈#445：没有发票的行必须附付款记录（转账 / 支付截图），可以多张
    pay_proof_file_ids: Mapped[Optional[list]] = mapped_column(PortableJSON())
    note: Mapped[Optional[str]] = mapped_column(String(200))     # 🆕 #445 起登记弹窗里可填（原来有列没界面）
    sort_order: Mapped[int] = mapped_column(default=0)

    parent: Mapped["AfterSales"] = relationship(back_populates="items")
    invoice: Mapped[Optional["Attachment"]] = relationship(lazy="joined")


# ---------- 🆕 生产问题反馈流（装配组→生产主管→设计师；§十四） ----------
class Feedback(Base):
    __tablename__ = "feedbacks"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    content: Mapped[str] = mapped_column(Text)
    # pending_pm 待主管审批 / pending_design 待设计接收 / archived 已存档 /
    # rejected_by_pm 主管驳回 / rejected_by_design 设计驳回
    status: Mapped[str] = mapped_column(String(20), default="pending_pm", index=True)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    designer_uid: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))  # 反馈指向的设计师
    appr_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    project: Mapped["Project"] = relationship(lazy="joined")
    creator: Mapped[Optional["User"]] = relationship(foreign_keys=[created_by], lazy="joined")
    designer: Mapped[Optional["User"]] = relationship(foreign_keys=[designer_uid], lazy="joined")


# ---------- 🆕 站内消息（角色池路由；企微推送降级兜底） ----------
class Message(Base):
    """站内消息。to_role 推送在写入时按角色扇出成每用户一行（已读状态天然按人）。"""
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    to_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="info")  # wx / warn / info
    text: Mapped[str] = mapped_column(Text)
    read: Mapped[bool] = mapped_column(default=False, index=True)
    biz_type: Mapped[Optional[str]] = mapped_column(String(32))
    biz_id: Mapped[Optional[int]]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


# ---------- 🆕 导出审批（M16；可逆开关 settings.export_approval_enabled 控制是否生效） ----------
class ExportRequest(Base):
    __tablename__ = "export_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    scope: Mapped[str] = mapped_column(String(64))                 # 导出范围描述
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending/approved/rejected
    appr_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped["User"] = relationship(foreign_keys=[user_id], lazy="joined")


# ---------- 操作审计 ----------
class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    username: Mapped[Optional[str]] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64), index=True)  # login/create/update/delete/import...
    target_type: Mapped[Optional[str]] = mapped_column(String(32))  # project/user/datasheet/field/...
    target_id: Mapped[Optional[int]]
    detail: Mapped[Optional[str]] = mapped_column(Text)
    ip: Mapped[Optional[str]] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


# ---------- 🆕 用户反馈小助手（任意角色可提交，管理层汇总+导出） ----------
class UserFeedback(Base):
    __tablename__ = "user_feedback"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="bug", index=True)  # bug/suggest/other
    content: Mapped[str] = mapped_column(Text)
    page_url: Mapped[Optional[str]] = mapped_column(String(255))   # 用户当时所在的路径,便于复现
    user_agent: Mapped[Optional[str]] = mapped_column(String(255))
    shot_file_id: Mapped[Optional[int]] = mapped_column(ForeignKey("attachments.id"))
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open/done
    # 🆕 系统回信：管理层处理意见回复
    reply: Mapped[Optional[str]] = mapped_column(Text)
    replied_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    replied_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    reply_read: Mapped[bool] = mapped_column(default=False)  # 提出人是否已读回复
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    user: Mapped[Optional["User"]] = relationship(lazy="joined", foreign_keys=[user_id])
    replier: Mapped[Optional["User"]] = relationship(lazy="joined", foreign_keys=[replied_by])
    shot: Mapped[Optional["Attachment"]] = relationship(lazy="joined")


class SalesLead(Base):
    """🆕 销售线索池：主管/管理层集中录入网络询盘 → 分配给销售员 → 跟进/补全/改状态 → 成交率报表。
    行级隔离：销售员仅见分配给自己(owner_uid)的线索；主管/管理层全量。
    状态：潜在需求(默认)/报价/成交/丢单；成交率 = 成交数 ÷ 线索总数。"""
    __tablename__ = "sales_leads"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32))                  # 询盘来源(固定下拉, 报表维度)
    customer: Mapped[Optional[str]] = mapped_column(String(128))     # 客户名称(可后补)
    contact: Mapped[Optional[str]] = mapped_column(String(64))       # 联系人(可后补)
    phone: Mapped[Optional[str]] = mapped_column(String(64))         # 联系电话(可后补)
    wechat: Mapped[Optional[str]] = mapped_column(String(64))        # 微信号(可后补)
    requirement: Mapped[Optional[str]] = mapped_column(Text)         # 设备需求
    owner_uid: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)  # 跟进销售(分配)
    status: Mapped[str] = mapped_column(String(16), default="潜在需求", index=True)  # 潜在需求/报价/成交/丢单
    follow_log: Mapped[Optional[str]] = mapped_column(Text)          # 跟进记录(可插入时间戳, 自由编辑)
    lost_reason: Mapped[Optional[str]] = mapped_column(String(255))  # 丢单原因(选填)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))  # 录入人
    assigned_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))  # 分配时间
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))    # 成交/丢单时间(报表用)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    owner: Mapped[Optional["User"]] = relationship(lazy="joined", foreign_keys=[owner_uid])


class RevisionRequest(Base):
    """🆕 #1 技术资料修订意见：设计/电工对销售下发的「合同技术资料」提出修订意见 →
    推送对应销售员，销售用「更换技术资料」上传修正版后自动标记 resolved 并回通知提出人。"""
    __tablename__ = "revision_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("dept_orders.id"))
    dept: Mapped[Optional[str]] = mapped_column(String(16))     # 提出部门 design/electric
    reason: Mapped[str] = mapped_column(Text)                   # 修订意见内容
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open/resolved
    raised_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    resolved_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    raiser: Mapped[Optional["User"]] = relationship(lazy="joined", foreign_keys=[raised_by])


# ==================== 🆕 采购管理模块 ====================

class Supplier(Base):
    """供应商档案"""
    __tablename__ = "suppliers"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    code: Mapped[Optional[str]] = mapped_column(String(32), unique=True, index=True)
    category: Mapped[Optional[str]] = mapped_column(String(32))       # 外协/标准件/不锈钢/激光/电气/运输
    contact: Mapped[Optional[str]] = mapped_column(String(64))
    phone: Mapped[Optional[str]] = mapped_column(String(64))
    address: Mapped[Optional[str]] = mapped_column(String(255))
    tax_no: Mapped[Optional[str]] = mapped_column(String(64))
    bank_name: Mapped[Optional[str]] = mapped_column(String(128))
    bank_account: Mapped[Optional[str]] = mapped_column(String(64))
    settlement_type: Mapped[Optional[str]] = mapped_column(String(16))  # 现金/月结/无账期
    credit_days: Mapped[Optional[int]] = mapped_column()
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    # 🆕 需求五：建档采购员（谁建谁看——buyer 仅见自己建的供应商，管理层/主管看全部）
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SupplierBankAccount(Base):
    """🆕 反馈#426（李新新）：「一个公司有两个收款账号怎么录入」——供应商收款账号一对多。

    ⚠️ Supplier.bank_name / bank_account 两列**保留**，永远等于「默认账号」的镜像：
      老客户端(1.0.82 及以前)、供应商导入、AI 请款卡片都还读写这两列；
      写入口统一走 purchase_mgmt_router._save_bank_accounts / _legacy_set_default_account，别直接改列。
    请款单用 PaymentRequest.bank_account_id 指定打哪个账号；付款那一刻把账号快照到 paid_bank_*。"""
    __tablename__ = "supplier_bank_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id", ondelete="CASCADE"), index=True)
    bank_name: Mapped[Optional[str]] = mapped_column(String(128))
    bank_account: Mapped[str] = mapped_column(String(64))
    is_default: Mapped[bool] = mapped_column(default=False)
    notes: Mapped[Optional[str]] = mapped_column(String(128))       # 如「开票户」「只收货款」
    sort_order: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PurchaseItem(Base):
    """采购明细（唯一录入入口）"""
    __tablename__ = "purchase_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_no: Mapped[Optional[str]] = mapped_column(String(32), index=True)  # 🆕 采购单号（同一供应商多零件行共享）
    # 🆕 来源：从项目清单（标准件清单等）生成采购单时，记来源数据表与行，用于回写进度
    source_sheet_id: Mapped[Optional[int]] = mapped_column(index=True)
    source_record_id: Mapped[Optional[int]] = mapped_column(index=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    delivery_date: Mapped[Optional[str]] = mapped_column(String(10))       # 下单日期（采购填）
    contract_no: Mapped[Optional[str]] = mapped_column(String(64))
    project_code: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    stock_location: Mapped[Optional[str]] = mapped_column(String(64))      # 🆕 库位（采购下单填,整单一个;收货按此入库）
    delivery_note_no: Mapped[Optional[str]] = mapped_column(String(64))    # 送货单号（仓库收货填）
    arrival_date: Mapped[Optional[str]] = mapped_column(String(10))        # 🆕 到货日期（仓库收货填）
    expected_arrival: Mapped[Optional[str]] = mapped_column(String(10))    # 🆕 预计到货日期（采购下单填，选填；到期未到货每日提醒）
    item_name: Mapped[str] = mapped_column(String(128))
    spec: Mapped[Optional[str]] = mapped_column(String(255))
    material_grade: Mapped[Optional[str]] = mapped_column(Text)  # 下单时保存来源清单材质；NULL 为尚无存档的明细
    brand: Mapped[Optional[str]] = mapped_column(String(64))  # 🆕 品牌（下单时逐行选/填，自由输入）
    qty: Mapped[Optional[float]] = mapped_column()
    unit_price: Mapped[Optional[float]] = mapped_column()
    received_amount: Mapped[float] = mapped_column(default=0)
    invoice_date: Mapped[Optional[str]] = mapped_column(String(10))
    invoice_no: Mapped[Optional[str]] = mapped_column(String(64), index=True)  # 🆕 需求十三：开票号（多零件可统一维护同一开票号）
    tax_rate: Mapped[Optional[str]] = mapped_column(String(16))
    invoice_amount: Mapped[float] = mapped_column(default=0)
    paid_amount: Mapped[float] = mapped_column(default=0)
    paid_date: Mapped[Optional[str]] = mapped_column(String(10))
    payment_method: Mapped[Optional[str]] = mapped_column(String(16))  # 🆕 付款方式：现金全款/对公全款/账期/现金预付/对公预付
    prepay_ratio: Mapped[Optional[float]] = mapped_column()  # 🆕 预付比例(%)，仅现金预付/对公预付时有意义
    invoice_status: Mapped[str] = mapped_column(String(16), default="待对账", index=True)
    buyer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    # 🆕 R6：自定义字段值 {str(field_id): value}；存量行为空 dict，不受新增字段影响
    custom_values: Mapped[Optional[dict]] = mapped_column(PortableJSON(), default=dict)
    # 🆕 成套采购(按套)：一条明细=一套。item_name=套名, qty=套数, unit_price=套单价, received_amount=套总价；
    #   kit_parts=套内零件清单[{name,spec,qty}](描述性,供PDF/展示,不参与交易)。整套作一个库存单位入库/领料。
    is_kit: Mapped[bool] = mapped_column(default=False, index=True)
    kit_parts: Mapped[Optional[list]] = mapped_column(PortableJSON())
    # 🆕 备货标记：True=收货只自动入库(留库存)；False=收货自动入库+出库(直发项目,库存过账为0)。
    #   按清单下单/按套下单 → False；新建采购单 → 由「是否备货」开关决定(默认 True)。
    is_stock: Mapped[bool] = mapped_column(default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    supplier: Mapped["Supplier"] = relationship(lazy="joined")
    buyer: Mapped[Optional["User"]] = relationship(foreign_keys=[buyer_id], lazy="joined")


class PurchaseCustomField(Base):
    """🆕 R6：采购单/采购明细的可配置自定义字段定义（值存 PurchaseItem.custom_values）。"""
    __tablename__ = "purchase_custom_fields"
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(64))                 # 显示名称
    ftype: Mapped[str] = mapped_column(String(16), default="text")  # text/number/date/select
    options: Mapped[Optional[dict]] = mapped_column(PortableJSON(), default=list)  # select 选项 list[str]
    required: Mapped[bool] = mapped_column(default=False)           # 是否必填
    show_in_list: Mapped[bool] = mapped_column(default=True)        # 列表是否显示
    sort_order: Mapped[int] = mapped_column(default=0)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WhMaterialCustomField(Base):
    """🆕 仓库物料的可配置自定义字段定义（值存 WhMaterial.custom_values）。跟采购 R6 同一套做法。"""
    __tablename__ = "wh_material_custom_fields"
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(64))                 # 显示名称
    ftype: Mapped[str] = mapped_column(String(16), default="text")  # text/number/date/select
    options: Mapped[Optional[dict]] = mapped_column(PortableJSON(), default=list)  # select 选项 list[str]
    required: Mapped[bool] = mapped_column(default=False)           # 是否必填
    show_in_list: Mapped[bool] = mapped_column(default=True)        # 列表是否显示
    sort_order: Mapped[int] = mapped_column(default=0)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MaterialCategory(Base):
    """🆕 物料编码分类树(3级)：大类(1位段码)→中类(2位)→细分类(2位)；
    物料编码 = 大类+中类+细分 前缀 + 4位流水号（如 1 01 01 0001 → 101010001）。
    管理层在「字典设置-物料编码分类」维护；物料主数据选到细分类自动发码。"""
    __tablename__ = "material_categories"
    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[Optional[int]] = mapped_column(ForeignKey("material_categories.id"), index=True)
    level: Mapped[int] = mapped_column(default=1, index=True)      # 1大类 / 2中类 / 3细分类
    seg_code: Mapped[str] = mapped_column(String(4))               # 段码：大类1位、中类2位、细分2位(数字)
    name: Mapped[str] = mapped_column(String(64))
    sort_order: Mapped[int] = mapped_column(default=0)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WhLocation(Base):
    """🆕 库位主数据（仓库维护）：采购下单选库位、出入库流水记库位都从这里取值。
    单库位模型：一个物料一个当前库位(WhMaterial.location)，流水记录每笔的实际库位。"""
    __tablename__ = "wh_locations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)   # 如 A区-3排 / 1号库
    note: Mapped[Optional[str]] = mapped_column(String(128))
    sort_order: Mapped[int] = mapped_column(default=0)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MaterialDict(Base):
    """🆕 物料字典：受管理的「类别 / 单位 / 材质 / 供应商分类」取值表（替代原来的预置∪自由输入）。"""
    __tablename__ = "material_dict"
    id: Mapped[int] = mapped_column(primary_key=True)
    # 🆕 原为 String(16)："supplier_category"(17字符) 超长，Postgres 下插入直接报错(SQLite不检查长度，
    # 沙箱测试没发现)——生产那边"供应商分类"字典一直是空的、点新增就500，根因就是这个。
    dtype: Mapped[str] = mapped_column(String(32), index=True)     # category/unit/material_grade/supplier_category
    value: Mapped[str] = mapped_column(String(64))                 # 取值
    sort_order: Mapped[int] = mapped_column(default=0)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SupplierOpeningBalance(Base):
    """供应商期初余额（每家一条）"""
    __tablename__ = "supplier_opening_balances"
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), unique=True, index=True)
    balance_date: Mapped[str] = mapped_column(String(10))
    outstanding_amount: Mapped[float] = mapped_column(default=0)
    notes: Mapped[Optional[str]] = mapped_column(Text)

    supplier: Mapped["Supplier"] = relationship(lazy="joined")


class PaymentRequest(Base):
    """请款单"""
    __tablename__ = "payment_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    requested_amount: Mapped[float] = mapped_column(default=0)
    requester_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    finance_approver_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    paid_amount: Mapped[Optional[float]] = mapped_column()
    paid_date: Mapped[Optional[str]] = mapped_column(String(10))
    payment_method: Mapped[Optional[str]] = mapped_column(String(32))
    pay_voucher_file_id: Mapped[Optional[int]] = mapped_column(ForeignKey("attachments.id"))  # 🆕 付款凭证
    # 🆕 反馈#426：一家供应商多个收款账号——请款时指定打哪个（空=默认账号）。
    #   不加外键：账号删了请款单要能照常显示；在途单引用的账号不让删（见 _save_bank_accounts）。
    #   付款那一刻把实际账号快照到 paid_bank_*：事后账号被改，已付款记录也还原得出"钱打到了哪"。
    bank_account_id: Mapped[Optional[int]] = mapped_column()
    paid_bank_name: Mapped[Optional[str]] = mapped_column(String(128))
    paid_bank_account: Mapped[Optional[str]] = mapped_column(String(64))
    reject_reason: Mapped[Optional[str]] = mapped_column(Text)
    # 🆕 驳回三兄弟：驳回**发生在哪一步**要分清，否则「谁把单子退回来的」查无对证。
    #   approve=审批人待审时拒绝 / withdraw=审批人批完又撤回 / pay=出纳付款时发现账户信息不对退回。
    #   驳回人单独存 rejected_by，**不能复用 finance_approver_id**——出纳驳回时若覆盖它，
    #   既抹掉了真正的审批人，也会让「审批人不能给自己审过的单付款」这条职责分离判错人。
    reject_stage: Mapped[Optional[str]] = mapped_column(String(16))
    rejected_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    rejected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    supplier: Mapped["Supplier"] = relationship(lazy="joined")
    requester: Mapped[Optional["User"]] = relationship(foreign_keys=[requester_id], lazy="joined")
    finance_approver: Mapped[Optional["User"]] = relationship(foreign_keys=[finance_approver_id], lazy="joined")
    rejecter: Mapped[Optional["User"]] = relationship(foreign_keys=[rejected_by], lazy="joined")


class PaymentRequestItem(Base):
    """请款单↔采购明细 关联表"""
    __tablename__ = "payment_request_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(
        ForeignKey("payment_requests.id", ondelete="CASCADE"), index=True
    )
    item_id: Mapped[int] = mapped_column(
        ForeignKey("purchase_items.id", ondelete="CASCADE"), index=True
    )
    allocated_amount: Mapped[float] = mapped_column(default=0)


class PurchaseRequest(Base):
    """🆕 #167 仓库采购申请：仓库发起「需要采购什么」→ 流到采购部处理/下单。"""
    __tablename__ = "purchase_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    requester_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    buyer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)  # 🆕 #2 指定的采购员
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending/done/rejected
    # 🆕 反馈#401（李新新）：请购单上没有需求时间，采购不知道对方急不急，也没法凑单。
    #   YYYY-MM-DD，选填——不强制是因为仓库低库存一键提的单本来就没有具体日期，
    #   强制填只会逼人瞎选一个，反而让"有日期"这件事不可信。
    need_date: Mapped[Optional[str]] = mapped_column(String(10), index=True)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    handled_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    handled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    reject_reason: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    requester: Mapped[Optional["User"]] = relationship(foreign_keys=[requester_id], lazy="joined")
    buyer: Mapped[Optional["User"]] = relationship(foreign_keys=[buyer_id], lazy="joined")
    handler: Mapped[Optional["User"]] = relationship(foreign_keys=[handled_by], lazy="joined")
    lines: Mapped[list["PurchaseRequestLine"]] = relationship(
        lazy="selectin", cascade="all, delete-orphan")


class PurchaseRequestLine(Base):
    """采购申请明细行（描述性：要买什么）。"""
    __tablename__ = "purchase_request_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(
        ForeignKey("purchase_requests.id", ondelete="CASCADE"), index=True)
    item_name: Mapped[str] = mapped_column(String(128))
    spec: Mapped[Optional[str]] = mapped_column(String(128))
    qty: Mapped[Optional[float]] = mapped_column()
    project_code: Mapped[Optional[str]] = mapped_column(String(64))
    notes: Mapped[Optional[str]] = mapped_column(Text)


# ==================== 🆕 OA 审批 ====================
class Employee(Base):
    """🆕 人事部一期·员工花名册：与登录账号弱关联(user_id 可空)。
    敏感字段(身份证/电话)仅 hr+管理层可见——整个 /api/hr 都是这个门槛。"""
    __tablename__ = "employees"
    id: Mapped[int] = mapped_column(primary_key=True)
    emp_no: Mapped[Optional[str]] = mapped_column(String(16), unique=True, index=True)  # 🆕 #202 企业工号(00001,自增,离职不回收)
    name: Mapped[str] = mapped_column(String(64), index=True)
    department_id: Mapped[Optional[int]] = mapped_column(ForeignKey("departments.id"), index=True)
    position: Mapped[Optional[str]] = mapped_column(String(64))          # 岗位
    hire_date: Mapped[Optional[str]] = mapped_column(String(10))         # 入职日期
    regular_date: Mapped[Optional[str]] = mapped_column(String(10))      # 转正日期(试用期满)
    contract_end: Mapped[Optional[str]] = mapped_column(String(10), index=True)  # 合同到期日(提醒核心)
    status: Mapped[str] = mapped_column(String(16), default="在职", index=True)  # 试用/在职/离职
    leave_date: Mapped[Optional[str]] = mapped_column(String(10))        # 离职日期
    id_card: Mapped[Optional[str]] = mapped_column(String(32))           # 身份证(选填)
    phone: Mapped[Optional[str]] = mapped_column(String(32))
    emergency_contact: Mapped[Optional[str]] = mapped_column(String(64))
    emergency_contact_phone: Mapped[Optional[str]] = mapped_column(String(32))  # 🆕 紧急联系人电话(与姓名分列)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))  # 可选关联登录账号
    note: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    department: Mapped[Optional["Department"]] = relationship(lazy="joined")


class PayrollMonthly(Base):
    """🆕 人事部一期·部门月度工资总额（一月一部门一行,只到部门汇总不碰个人工资）。
    盈利改善规划§五-1 人工分摊口径的数据源：毛利榜"含分摊人工"后续直接读这张表。"""
    __tablename__ = "payroll_monthly"
    __table_args__ = (UniqueConstraint("month", "department_id", name="uq_payroll_month_dept"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    month: Mapped[str] = mapped_column(String(7), index=True)            # YYYY-MM
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id"), index=True)
    total_amount: Mapped[float] = mapped_column(default=0)
    note: Mapped[Optional[str]] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    department: Mapped["Department"] = relationship(lazy="joined")


class AttendanceMonthly(Base):
    """🆕 人事按月录入的员工考勤汇总(一人一月一行)。人事+管理层维护(整个 /api/hr 门槛)。"""
    __tablename__ = "attendance_monthly"
    __table_args__ = (UniqueConstraint("employee_id", "period", name="uq_attendance_emp_period"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), index=True)
    period: Mapped[str] = mapped_column(String(7), index=True)          # YYYY-MM
    should_days: Mapped[float] = mapped_column(default=0)               # 应出勤天数
    actual_days: Mapped[float] = mapped_column(default=0)              # 实出勤天数
    leave_days: Mapped[float] = mapped_column(default=0)               # 请假天数
    overtime_hours: Mapped[float] = mapped_column(default=0)           # 加班工时
    # 🆕 #239 迟到/早退/缺卡次数（是否全勤由这几项自动推导，不单独存，避免与明细打架）
    late_count: Mapped[int] = mapped_column(default=0)                 # 迟到次数
    early_leave_count: Mapped[int] = mapped_column(default=0)          # 早退次数
    missing_card_count: Mapped[int] = mapped_column(default=0)         # 缺卡次数
    note: Mapped[Optional[str]] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class EmployeeSalaryMonthly(Base):
    """🆕 人事按月录入的个人工资(一人一月一行);敏感,仅人事+管理层。区别于 PayrollMonthly(部门汇总)。
    实发 = 基本+绩效+加班费+补贴 − 社保公积金扣款 − 其他扣款(computed,不落库)。"""
    __tablename__ = "employee_salary_monthly"
    __table_args__ = (UniqueConstraint("employee_id", "period", name="uq_emp_salary_emp_period"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id"), index=True)
    period: Mapped[str] = mapped_column(String(7), index=True)          # YYYY-MM
    base: Mapped[float] = mapped_column(default=0)                     # 基本工资
    merit: Mapped[float] = mapped_column(default=0)                    # 绩效/奖金
    overtime_pay: Mapped[float] = mapped_column(default=0)             # 加班费
    allowance: Mapped[float] = mapped_column(default=0)               # 补贴
    social_deduct: Mapped[float] = mapped_column(default=0)            # 社保公积金扣款
    personal_tax: Mapped[float] = mapped_column(default=0)             # 🆕 #248 个人所得税(扣款)
    other_deduct: Mapped[float] = mapped_column(default=0)             # 其他扣款
    note: Mapped[Optional[str]] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Department(Base):
    """OA 部门字典（与角色分组独立、手动维护）。lead_role 设置后，持有该角色的人
    可查看本部门全部 OA 申请（部门负责人视角），不设则无该项额外可见性。"""
    __tablename__ = "departments"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    lead_role: Mapped[Optional[str]] = mapped_column(String(32))
    # 🆕 这个部门的报销费用计入哪个成本科目（销售成本/售后成本/制造费用/管理费用）。
    #   做成部门上的一个字段而不是单独一张对照表：部门管理页已经在维护部门，
    #   加一列就能改，不用再多一个要同步的地方。空 = 不计入任何成本科目。
    cost_center: Mapped[Optional[str]] = mapped_column(String(16), index=True)
    sort_order: Mapped[int] = mapped_column(default=0)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OaDocTypeDict(Base):
    """OA 单据类型字典（业务/报销/采购三大类下的具体单据类型，管理层可增删改）。
    key 一旦创建不可改（OaRequest/OaApprovalStep 按 key 字符串引用）；可改 label/分类/排序/启用。"""
    __tablename__ = "oa_doc_types"
    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(32), unique=True)
    category: Mapped[str] = mapped_column(String(16))   # business/reimbursement/purchase
    label: Mapped[str] = mapped_column(String(64))
    sort_order: Mapped[int] = mapped_column(default=0)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OaApprovalStep(Base):
    """审批链配置（管理层维护）：某部门+某单据类型 的第几步由哪个角色审批。
    提交申请时按此快照生成 OaRequestStep，之后改配置不影响在途申请。"""
    __tablename__ = "oa_approval_steps"
    __table_args__ = (UniqueConstraint("department_id", "doc_type", "step_order", name="uq_oa_step"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    doc_type: Mapped[str] = mapped_column(String(24), index=True)
    step_order: Mapped[int] = mapped_column()
    approver_role: Mapped[str] = mapped_column(String(32))
    # 🆕 指定到人：填了就只有这个人（及其代理人）能批，approver_role 退化成展示用的兜底。
    #    为什么要有：一个人挂了销售部+财务部+采购部，按角色配的话，凡是挂着这个角色的人
    #    都会收到单子，很多本该别人批的也落到他待办里。
    approver_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    step_label: Mapped[Optional[str]] = mapped_column(String(32))  # 展示名，如"部门主管审批"；空则显示角色名
    enabled: Mapped[bool] = mapped_column(default=True)

    department: Mapped["Department"] = relationship(lazy="joined")
    approver: Mapped[Optional["User"]] = relationship(lazy="joined")


class OaFlowCc(Base):
    """🆕 #200 审批流程级固定抄送：某部门+单据类型 的申请提交时，自动抄送给这些角色的
    在职用户（与提交时手选的抄送人合并去重）。管理层在「审批流程配置」维护。"""
    __tablename__ = "oa_flow_cc"
    __table_args__ = (UniqueConstraint("department_id", "doc_type", "role_code", name="uq_oa_flow_cc"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), index=True)
    doc_type: Mapped[str] = mapped_column(String(24), index=True)
    role_code: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OaRequest(Base):
    """OA 申请单（业务申请/报销申请/采购申请，共用一张表，type-specific 字段落 detail JSON）。"""
    __tablename__ = "oa_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    request_no: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    category: Mapped[str] = mapped_column(String(16), index=True)   # business/reimbursement/purchase
    doc_type: Mapped[str] = mapped_column(String(24), index=True)   # trip/hospitality/company_car/...
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id"), index=True)
    requester_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[Optional[str]] = mapped_column(String(128))
    amount: Mapped[Optional[float]] = mapped_column()
    detail: Mapped[Optional[dict]] = mapped_column(PortableJSON(), default=dict)  # 分类型的表单字段
    related_request_id: Mapped[Optional[int]] = mapped_column(ForeignKey("oa_requests.id"))  # 报销↔业务申请
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending/approved/rejected/withdrawn
    current_step_order: Mapped[Optional[int]] = mapped_column()
    settle_amount: Mapped[Optional[float]] = mapped_column()   # 财务等环节核定的实际金额（可与申请金额不同）
    settle_note: Mapped[Optional[str]] = mapped_column(Text)
    # 🆕 反馈#395（计梦蝶）：财务标记已付款时的备注 + 付款回单。
    #   ⚠️ 不要复用 settle_note——那是**核定金额**时写的（为什么只批这么多），
    #   两件事挤一个字段，后写的会把前面的理由冲掉，月底对账查不出当初为什么核减。
    pay_note: Mapped[Optional[str]] = mapped_column(Text)
    pay_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    reject_reason: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    department: Mapped["Department"] = relationship(lazy="joined")
    requester: Mapped["User"] = relationship(foreign_keys=[requester_id], lazy="joined")
    related_request: Mapped[Optional["OaRequest"]] = relationship(remote_side=[id])
    steps: Mapped[list["OaRequestStep"]] = relationship(
        back_populates="request", order_by="OaRequestStep.step_order",
        cascade="all, delete-orphan",
    )
    # 🆕 抄送人（不参与审批，仅可查看该申请 + 提交时收到通知）
    cc_entries: Mapped[list["OaRequestCc"]] = relationship(cascade="all, delete-orphan")


class OaRequestStep(Base):
    """某申请单的审批步骤快照+实际操作记录（与 OaApprovalStep 配置解耦，改配置不影响在途单）。"""
    __tablename__ = "oa_request_steps"
    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("oa_requests.id", ondelete="CASCADE"), index=True)
    step_order: Mapped[int] = mapped_column()
    approver_role: Mapped[str] = mapped_column(String(32))
    # 🆕 提交那一刻从配置快照下来的「指定审批人」。改配置不影响在途单，跟 approver_role 同理。
    approver_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    # 🆕 这一步是什么时候轮到的。代理人要"本人 N 天没处理才接手"，就得知道从哪天起算。
    #    只在这一步真正变成待办时才写（建单时的第一步 / 上一步批完时的下一步）。
    activated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    step_label: Mapped[Optional[str]] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/approved/rejected/skipped
    acted_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    acted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    note: Mapped[Optional[str]] = mapped_column(Text)

    request: Mapped["OaRequest"] = relationship(back_populates="steps")
    actor: Mapped[Optional["User"]] = relationship(foreign_keys=[acted_by], lazy="joined")
    approver: Mapped[Optional["User"]] = relationship(foreign_keys=[approver_user_id], lazy="joined")


class OaRequestCc(Base):
    """🆕 OA 抄送人：一条=一个被抄送的用户。抄送人不参与审批，但能查看该申请、
    并在提交时收到通知（区别于审批链的 approver_role——抄送是按「具体用户」）。"""
    __tablename__ = "oa_request_cc"
    __table_args__ = (UniqueConstraint("request_id", "user_id", name="uq_oa_cc"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("oa_requests.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped["User"] = relationship(lazy="joined")


# ==================== 🆕 管理层待办（老板/经理下达 → 收件人承诺完成时间 → 逾期每日提醒）====================
class ManagementTodo(Base):
    """🆕 管理层待办：admin/manager 录入一条待办，勾选若干收件人下发。
    一条待办 → 多个收件人(ManagementTodoTarget)，每人各自承诺完成时间/回报进展/独立逾期。"""
    __tablename__ = "management_todos"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[Optional[str]] = mapped_column(Text)          # 待办详情
    priority: Mapped[str] = mapped_column(String(8), default="normal")  # normal/urgent
    due_date: Mapped[Optional[str]] = mapped_column(String(10))   # 🆕 #251 管理层设定的截止日期 YYYY-MM-DD
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    creator: Mapped["User"] = relationship(foreign_keys=[created_by], lazy="joined")
    targets: Mapped[list["ManagementTodoTarget"]] = relationship(
        lazy="selectin", cascade="all, delete-orphan", back_populates="todo")


class PersonalTodo(Base):
    """🆕 反馈#363/#381/#382 个人待办：自己给自己记的事，只有自己看得见。

    ⚠️ **刻意不与 `management_todos` 合表**。管理层待办的每一条都是有交代的管理动作，
    它的「承诺完成时间 / 进度 / 延期审批」是留痕证据，删不得；个人待办随手记随手删。
    合表的后果二选一：要么个人待办被迫填一堆用不上的字段（没人会用），
    要么管理层待办的留痕被个人待办的随意删除污染。所以这里只有最少的字段，
    没有收件人、没有承诺时间、没有进度、没有延期——加任何一个都是在把它变成第二个管理层待办。

    业务已确认（2026-08-12）：要挂项目、要紧急档、到期当天推一次企微、
    右下角角标 = 管理层待办未回复 + 个人待办未完成（合成一个数）。
    """
    __tablename__ = "personal_todos"
    id: Mapped[int] = mapped_column(primary_key=True)
    # ⚠️ 每个接口都要 where(user_id == current.id)，不能只在列表接口过滤——
    #    只滤列表、详情/改/删按 id 直接取，是最典型的越权口子（换个 id 就能改别人的）。
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    note: Mapped[Optional[str]] = mapped_column(Text)
    due_date: Mapped[Optional[str]] = mapped_column(String(10))          # YYYY-MM-DD，空=没期限
    priority: Mapped[str] = mapped_column(String(8), default="normal")   # normal/urgent
    project_id: Mapped[Optional[int]] = mapped_column(ForeignKey("projects.id"), index=True)
    done: Mapped[bool] = mapped_column(default=False, index=True)
    done_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    sort_order: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    project: Mapped[Optional["Project"]] = relationship(lazy="joined")


class ManagementTodoTarget(Base):
    """🆕 管理层待办·单个收件人的处理态：一行 = 一个人对一条待办。
    status: pending(待回复承诺时间) → committed(已承诺) → done(已完成)。
    收件人到承诺日仍未点「已完成」→ 逾期，系统每日推送提醒。
    顺延：收件人可申请顺延承诺日(extend_status=pending)，管理层同意后改 committed_at。"""
    __tablename__ = "management_todo_targets"
    __table_args__ = (UniqueConstraint("todo_id", "user_id", name="uq_mgmt_todo_target"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    todo_id: Mapped[int] = mapped_column(
        ForeignKey("management_todos.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    committed_at: Mapped[Optional[str]] = mapped_column(String(10))   # 承诺完成日 YYYY-MM-DD
    progress: Mapped[Optional[str]] = mapped_column(Text)             # 最近一次回报的进展说明
    reply_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))  # 首次回复承诺时间
    done_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # 顺延申请（收件人提交、管理层审批）
    extend_status: Mapped[Optional[str]] = mapped_column(String(16))  # None/pending/approved/rejected
    extend_to: Mapped[Optional[str]] = mapped_column(String(10))      # 申请顺延到的新日期
    extend_reason: Mapped[Optional[str]] = mapped_column(Text)
    extend_decided_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    extend_decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    todo: Mapped["ManagementTodo"] = relationship(back_populates="targets")
    user: Mapped["User"] = relationship(foreign_keys=[user_id], lazy="joined")


# ---------- 🆕 Agent 助手：应用级 kv 配置（页面可改，优先于 .env 默认值） ----------
class UserSetting(Base):
    """🆕 按用户的 kv 配置（app_settings 是全局的，这张是每人一份）。

    目前只有一个 key：portal_tiles —— H5 智能体门户上摆哪些卡、什么顺序。
    值是 JSON 数组，形如 [{"key":"morning_report"}, {"key":"custom:xxx","label":..,"q":..}]。
    表由 Base.metadata.create_all 自动创建，无需迁移脚本。

    没有记录 = 用角色默认配置（见 app/agent/portal.py），不是空门户。
    """
    __tablename__ = "user_settings"
    __table_args__ = (UniqueConstraint("user_id", "key", name="uq_user_settings_user_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    key: Mapped[str] = mapped_column(String(64), index=True)
    value: Mapped[Optional[str]] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AppSetting(Base):
    """通用 kv 配置表（key 主键）。目前仅 Agent 助手用来存 LLM 配置
    （agent_llm.base_url / agent_llm.api_key / agent_llm.model / agent_llm_models），
    表由 Base.metadata.create_all 自动创建，无需迁移脚本。"""
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Optional[str]] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ---------- 🆕 桌面客户端在线统计（Electron 客户端带 X-PMS-Client 头，中间件 upsert） ----------
class DesktopClient(Base):
    """🆕 桌面客户端设备台账：一台设备一行（device_id 唯一）。
    由 main.py 的统计中间件按请求头 upsert（60 秒节流），管理页展示在线版本分布。
    表由 Base.metadata.create_all 自动创建，无需迁移脚本。"""
    __tablename__ = "desktop_clients"
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # preload 注入的设备唯一标识
    version: Mapped[str] = mapped_column(String(32))                            # 客户端版本号（如 1.0.1）
    username: Mapped[Optional[str]] = mapped_column(String(64))                 # 最近登录用户名（仅展示用）
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True))        # 最近一次带统计头请求的时间
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DesktopReport(Base):
    """🆕 桌面客户端故障自动上报：升级失败 / 崩溃 / 更新器报错。

    起因：old-uninstaller 崩溃导致部分机器永远升不了级，排查时手里什么都没有——
    没有崩溃转储、没有日志、无法复现，只能去读 electron-builder 的 NSIS 模板反推。
    有了这张表，下次这类问题直接查库就知道是哪台、卡在哪一步、装到几号版本失败的。

    写入端点 POST /api/desktop/report **不要求认证**——升级失败发生在用户登录之前，
    要认证就永远抓不到目标场景。防滥用靠：单条 detail 截断 64KB + 每设备每天限流。
    表由 Base.metadata.create_all 自动创建，无需迁移脚本。"""
    __tablename__ = "desktop_reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[str] = mapped_column(String(64), index=True)
    version: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(32), index=True)   # update_failed / crash / error
    detail: Mapped[Optional[str]] = mapped_column(Text)          # crash.log 尾部
    extra: Mapped[Optional[dict]] = mapped_column(PortableJSON())  # 目标版本/当前版本/来源等
    username: Mapped[Optional[str]] = mapped_column(String(64))  # 由 device_id 反查台账，仅展示
    handled: Mapped[bool] = mapped_column(Boolean, default=False)  # 处理标记（管理页勾掉）
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ---------- 🆕 外网登录验证码（浏览器外网登录两步闸门，码经 push_message 发管理层企微/站内） ----------
class LoginGateCode(Base):
    """🆕 外网登录验证码：一次一码（pre_token 关联登录会话），库中只存 sha256 哈希不存明文。
    由 gate.py 的 issue_code/verify_code 读写；表由 Base.metadata.create_all 自动创建。"""
    __tablename__ = "login_gate_codes"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)  # 登录人
    code_hash: Mapped[str] = mapped_column(String(64))                        # sha256(6位数字码)
    pre_token: Mapped[str] = mapped_column(String(64), index=True)            # 登录第一步下发的临时凭证
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))     # 10 分钟有效
    used: Mapped[bool] = mapped_column(default=False)                         # 已用/已作废（重发即作废旧码）
    fail_count: Mapped[int] = mapped_column(default=0)                        # 错码次数（仅计数，不锁定；2026-07-28 起）


# ---------- 🆕 智能体草稿：模型只能拟，写库要人点 ----------
class AgentDraft(Base):
    """智能体拟好、**等人点确认**才执行的写操作。

    为什么要落库而不是在对话里传令牌：**工具结果不进跨轮 history**。
    单轮 ReAct 里工具返回会以 role=tool 回灌给模型，但下一轮前端只传
    user/assistant 的文本，工具返回全丢。所以任何「这一轮给模型一个凭据、
    下一轮让它带回来」的设计都行不通——2026-08-19 就是这么做出一个死循环：
    用户点了两次「确认」，模型每次都只能重新拟一份草稿，一条都发不出去。

    改成草稿落库 + 卡片按钮：模型**只能拟**，真正的写由用户点按钮打业务端点。
    这与请款审批、销售订单审批走的是同一条路（原则：模型不在写的链路里）。

    表由 Base.metadata.create_all 自动创建，无需迁移脚本。
    """
    __tablename__ = "agent_drafts"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    action: Mapped[str] = mapped_column(String(32), index=True)   # mgmt_todo_send / ...
    payload: Mapped[dict] = mapped_column(PortableJSON(), default=dict)
    # 已经执行过的不再出卡，也不能重复执行（防止同一张卡被点两次发两条）
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True)


# ---------- 🆕 AI 助手对话审计日志（记录用户/问题/模型输出，agent_router._log_chat 写入） ----------
class AgentChatLog(Base):
    """🆕 AI 助手审计日志：每次 /api/agent/chat 问答一行（LLM 与规则降级两条路径都记）。
    question/answer 入库前截断到 5000 字符防超大；写日志失败只记 log 不影响聊天主流程。
    表由 Base.metadata.create_all 自动创建，无需迁移脚本。"""
    __tablename__ = "agent_chat_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)  # 提问人
    username: Mapped[str] = mapped_column(String(64))                         # 用户名快照（改名/删号后仍可查）
    question: Mapped[str] = mapped_column(Text)                               # 用户输入（截断 5000）
    answer: Mapped[str] = mapped_column(Text)                                 # 最终返回给用户的文本（截断 5000）
    tools_used: Mapped[Optional[list]] = mapped_column(PortableJSON())        # 实际调用的数据工具名列表
    via: Mapped[str] = mapped_column(String(8))                               # "llm"=大模型 / "rule"=规则降级
    model: Mapped[str] = mapped_column(String(64))                            # 实际模型名；"rule-fallback" 或 "rule-fallback:<失败原因>"
    duration_ms: Mapped[Optional[int]] = mapped_column()                      # 从进来到出去的毫秒数
    # 🆕 下面这些是**为了能拿日志做优化**才加的。原来只有「谁问了什么、答了什么」，
    #    能查责但分析不动 —— 看不出多轮里问了几遍、有没有被中途放弃、明细是不是被截断了。
    session_id: Mapped[Optional[str]] = mapped_column(String(36), index=True)  # 一次会话（同一串对话共享），用来把多轮串起来
    turn: Mapped[Optional[int]] = mapped_column()                             # 本次是这段会话的第几轮（从 1 开始）
    outcome: Mapped[Optional[str]] = mapped_column(String(16), index=True)     # ok / aborted（用户中途离开）/ error
    tool_rounds: Mapped[Optional[int]] = mapped_column()                       # ReAct 实际跑了几轮工具
    result_count: Mapped[Optional[int]] = mapped_column()                      # 工具查出的总条数
    result_shown: Mapped[Optional[int]] = mapped_column()                      # 实际给用户看了几条（< count 即被截断）
    rendered: Mapped[Optional[bool]] = mapped_column()                         # 明细是不是由代码渲染出来了
    answer_chars: Mapped[Optional[int]] = mapped_column()                      # 回答字数（未截断前的真实长度）
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ---------- 🆕 机器输送线卡点说明 / 防推诿留痕（pipeline_router） ----------
class PipelineStageNote(Base):
    """🆕 机器输送线黄/红灯卡点说明：负责人二选一打卡（本部门在赶填承诺日期 / 被上游卡住指认上游站）。
    表由 Base.metadata.create_all 自动创建，无需迁移脚本。"""
    __tablename__ = "pipeline_stage_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    stage: Mapped[str] = mapped_column(String(24), index=True)          # design/purchase/produce/electric/quality/ship
    kind: Mapped[str] = mapped_column(String(16))                       # self / upstream
    upstream_stage: Mapped[Optional[str]] = mapped_column(String(24))   # 被上游卡住时指认的上游站
    promised_date: Mapped[Optional[str]] = mapped_column(String(10))    # 本部门在赶时的承诺完成日 YYYY-MM-DD
    note: Mapped[Optional[str]] = mapped_column(String(200))            # 一句话原因说明
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    creator: Mapped[Optional["User"]] = relationship(lazy="joined", foreign_keys=[created_by])
