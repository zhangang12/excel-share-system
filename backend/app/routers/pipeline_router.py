"""🆕 单台机器「输送线」可视化流程看板（PC 全局置顶条 / 看板页 / 车间大屏 / H5 首页置顶共用）。

核心设计原则：
- 只显大方向（7 站：下单 → 设计 → 采购 → 生产 → 电工 → 质检 → 发货），不返回金额/客户名/零件明细，
  全员可见且投车间公屏不泄密。
- 复用现有业务表（Project / SalesLedger / DeptOrder / PurchaseItem / ProduceGroupTask / Attachment / Shipment），
  批量查询无 N+1，每站自动计算进站停留天数与绿/黄/红灯。
- 治推诿：黄/红灯支持负责人「二选一打卡」（本部门在赶填承诺日 / 被上游卡住指认上游站），
  记入 pipeline_stage_notes 并自动企微通知上游负责人。
"""
import json
from datetime import datetime, date, timezone, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models, schemas
from ..data_migration import _is_spare
from ..database import get_db
from ..deps import get_current_user
from ..notify import push_message
from ..utils import write_audit
from .logistics_router import _gate

router = APIRouter(prefix="/api/pipeline", tags=["输送线看板"])

_CN_TZ = timezone(timedelta(hours=8))

STAGE_DEFS: list[tuple[str, str]] = [
    ("order", "下单"),
    ("design", "设计"),
    ("purchase", "采购"),
    ("produce", "生产"),
    ("electric", "电工"),
    ("quality", "质检"),
    ("ship", "发货"),
]
STAGE_LABEL = dict(STAGE_DEFS)
STAGE_KEYS = [k for k, _ in STAGE_DEFS]

# 部门汇总卡片展示的 5 个核心执行站（加发货如有活跃也并入）
DEPT_SUMMARY_KEYS = ("purchase", "produce", "design", "quality", "electric", "ship")
DEPT_SUMMARY_NAME = {
    "purchase": "采购部",
    "produce": "生产部",
    "design": "设计部",
    "quality": "质检部",
    "electric": "电工部",
    "ship": "物流发货",
}

# 各站对应的主管/兜底角色（用于待分派/上游转交/催办找不到具体人时兜底通知）
STAGE_LEAD_ROLES: dict[str, tuple[str, ...]] = {
    "order": ("sales_lead",),
    "design": ("design_lead",),
    "purchase": ("buyer_lead", "buyer"),
    "produce": ("pm_lead",),
    "electric": ("electric_lead",),
    "quality": ("quality",),
    "ship": ("logistics",),
}

SETTING_KEY = "pipeline_thresholds"

DEFAULT_THRESHOLDS: dict[str, dict[str, float]] = {
    "design_wait": {"yellow": 1.0, "red": 2.0},   # 设计待分派/待接单
    "design":      {"yellow": 3.0, "red": 5.0},   # 设计进行中（未填预计完成日时）
    "purchase":    {"yellow": 5.0, "red": 10.0},  # 采购备料（未填预计到货日时）
    "produce":     {"yellow": 7.0, "red": 14.0},  # 生产进行中（未填预计完成日时）
    "electric":    {"yellow": 5.0, "red": 10.0},  # 电工进行中（未填预计完成日时）
    "quality":     {"yellow": 2.0, "red": 4.0},   # 质检待检
    "ship":        {"yellow": 1.0, "red": 3.0},   # 齐套待发货
}

THRESHOLD_LABELS: dict[str, str] = {
    "design_wait": "设计待分派/待接单",
    "design": "设计进行中",
    "purchase": "采购备料",
    "produce": "生产进行中",
    "electric": "电工进行中",
    "quality": "质检待检",
    "ship": "齐套待发货",
}

_RANK = {"bad": 3, "warn": 2, "ok": 1, "done": 0, "idle": 0}


# ==================== Pydantic Schemas ====================
class StageNoteOut(BaseModel):
    id: int
    stage: str
    kind: str                             # self / upstream
    upstream_stage: Optional[str] = None
    upstream_label: Optional[str] = None
    promised_date: Optional[str] = None
    note: Optional[str] = None
    by_name: Optional[str] = None
    created_at: Optional[str] = None


class StageOut(BaseModel):
    key: str
    label: str
    state: str                            # done / ok / warn / bad / idle
    owner: str
    owner_ids: list[int] = []
    days: Optional[float] = None
    threshold_yellow: Optional[float] = None
    threshold_red: Optional[float] = None
    overdue_due_date: Optional[str] = None
    note: Optional[StageNoteOut] = None


class PipelineItemOut(BaseModel):
    project_id: int
    code: str
    name: str
    order_date: Optional[str] = None      # 🆕 #483 销售下单日期 YYYY-MM-DD
    deliver_date: Optional[str] = None
    level: str                            # bad / warn / ok
    worst_idx: int
    blocker_stage: str
    blocker_label: str
    blocker_owner: str
    blocker_days: Optional[float] = None
    is_mine: bool = False
    my_stage: Optional[str] = None
    my_stage_label: Optional[str] = None
    my_stage_level: Optional[str] = None
    my_stage_days: Optional[float] = None
    active_note: Optional[StageNoteOut] = None
    stages: list[StageOut]


class DeptSummaryOut(BaseModel):
    key: str
    label: str
    bad: int = 0
    warn: int = 0
    ok: int = 0
    total: int = 0
    avg_days: float = 0.0


class CountsOut(BaseModel):
    bad: int = 0
    warn: int = 0
    ok: int = 0
    total: int = 0


class PipelineBoardOut(BaseModel):
    items: list[PipelineItemOut]
    dept_summary: list[DeptSummaryOut]
    counts: CountsOut
    mine_counts: CountsOut
    pinned: Optional[PipelineItemOut] = None
    thresholds: dict[str, dict[str, float]]
    threshold_labels: dict[str, str]
    is_manager: bool = False
    updated_at: str


class StageNoteIn(BaseModel):
    stage: str = Field(..., min_length=1, max_length=24)
    kind: str = Field(..., pattern="^(self|upstream)$")
    upstream_stage: Optional[str] = Field(None, max_length=24)
    promised_date: Optional[str] = Field(None, max_length=10)
    note: Optional[str] = Field(None, max_length=200)


class UrgeIn(BaseModel):
    stage: Optional[str] = Field(None, max_length=24)


class ThresholdItemIn(BaseModel):
    yellow: float = Field(..., ge=0.5, le=60)
    red: float = Field(..., ge=0.5, le=90)


class ThresholdConfigIn(BaseModel):
    thresholds: dict[str, ThresholdItemIn]


# ==================== 工具函数 ====================
def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_ymd_utc(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    txt = str(s).strip()[:10]
    try:
        d = date.fromisoformat(txt)
        return datetime(d.year, d.month, d.day, tzinfo=_CN_TZ).astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_date(s: Optional[str]) -> Optional[date]:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s).strip()[:10])
    except ValueError:
        return None


def _stay_days(start_dt: Optional[datetime], now_utc: datetime) -> float:
    st = _ensure_utc(start_dt)
    if st is None:
        return 0.0
    diff = (now_utc - st).total_seconds() / 86400.0
    return max(0.0, round(diff, 1))


def _eval_state(
    days: float,
    th: dict[str, float],
    due_date_str: Optional[str],
    today_cn: date,
    deliver_date_str: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """按「预计完成/到货日优先，无计划日才按停留天数阈值」判定绿/黄/红：
    - 有预计完成日：已超期→红；距截止 ≤2 天→黄；其余按期推进→绿（除非整机合同交期已过→红）。
    - 无预计完成日：按停留天数对比该站黄/红阈值（整机交期已过同样升红）。"""
    dd = _parse_date(due_date_str)
    dl = _parse_date(deliver_date_str)
    if dd:
        if today_cn > dd:
            return "bad", dd.isoformat()
        if dl and today_cn > dl:
            return "bad", dl.isoformat()
        if (dd - today_cn).days <= 2:
            return "warn", None
        return "ok", None
    if dl and today_cn > dl:
        return "bad", dl.isoformat()
    if days >= th["red"]:
        return "bad", None
    if days >= th["yellow"]:
        return "warn", None
    return "ok", None


def _uname(u: Optional[models.User]) -> str:
    if not u:
        return ""
    return (u.full_name or u.username or "").strip()


async def load_thresholds(db: AsyncSession) -> dict[str, dict[str, float]]:
    row = (await db.execute(
        select(models.AppSetting).where(models.AppSetting.key == SETTING_KEY)
    )).scalar_one_or_none()
    merged = {k: dict(v) for k, v in DEFAULT_THRESHOLDS.items()}
    if row and row.value:
        try:
            saved = json.loads(row.value)
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if k in merged and isinstance(v, dict):
                        y = float(v.get("yellow", merged[k]["yellow"]))
                        r = float(v.get("red", merged[k]["red"]))
                        if 0.5 <= y < r <= 90:
                            merged[k] = {"yellow": round(y, 1), "red": round(r, 1)}
        except (ValueError, TypeError):
            pass
    return merged


async def _load_role_users(db: AsyncSession) -> tuple[dict[int, str], dict[str, list[int]]]:
    """一次查出所有活跃用户的姓名映射 & role_code -> [user_id]。"""
    users = (await db.execute(
        select(models.User).where(models.User.is_active == True)  # noqa: E712
    )).scalars().all()
    uid_name: dict[int, str] = {}
    role_uids: dict[str, list[int]] = {}
    for u in users:
        uid_name[u.id] = _uname(u)
        for rc in u.role_codes:
            role_uids.setdefault(rc, []).append(u.id)
    return uid_name, role_uids


def _lead_uids(stage: str, role_uids: dict[str, list[int]]) -> list[int]:
    out: list[int] = []
    for rc in STAGE_LEAD_ROLES.get(stage, ()):
        for uid in role_uids.get(rc, []):
            if uid not in out:
                out.append(uid)
    return out


# ==================== 核心聚合引擎 ====================
async def build_pipeline_board(
    db: AsyncSession,
    current: Optional[models.User] = None,
    *,
    include_spare: bool = False,
) -> PipelineBoardOut:
    now_utc = datetime.now(timezone.utc)
    today_cn = now_utc.astimezone(_CN_TZ).date()
    thresholds = await load_thresholds(db)
    uid_name, role_uids = await _load_role_users(db)

    is_mgr = bool(current and (current.role_codes & {"admin", "manager"}))
    cur_uid = current.id if current else None

    raw_projs = (await db.execute(
        select(models.Project)
        .where(models.Project.is_deleted == False, models.Project.status == "进行中")  # noqa: E712
        .order_by(models.Project.code.desc())
    )).scalars().all()
    projs = raw_projs if include_spare else [p for p in raw_projs if not _is_spare(p)]

    if not projs:
        empty_summary = [
            DeptSummaryOut(key=k, label=DEPT_SUMMARY_NAME[k])
            for k in ("purchase", "produce", "design", "quality", "electric")
        ]
        return PipelineBoardOut(
            items=[],
            dept_summary=empty_summary,
            counts=CountsOut(),
            mine_counts=CountsOut(),
            pinned=None,
            thresholds=thresholds,
            threshold_labels=THRESHOLD_LABELS,
            is_manager=is_mgr,
            updated_at=now_utc.astimezone(_CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        )

    pids = [p.id for p in projs]
    codes = [p.code for p in projs if p.code]

    # 批量加载关联表（全部一次性查询，零 N+1）
    ledgers = {
        x.project_id: x
        for x in (await db.execute(
            select(models.SalesLedger).where(models.SalesLedger.project_id.in_(pids))
        )).scalars().all()
    }

    orders_by_pid: dict[int, list[models.DeptOrder]] = {}
    for o in (await db.execute(
        select(models.DeptOrder)
        .where(models.DeptOrder.project_id.in_(pids), models.DeptOrder.status != "voided")
        .order_by(models.DeptOrder.id.asc())
    )).scalars().all():
        orders_by_pid.setdefault(o.project_id, []).append(o)

    grp_by_pid: dict[int, list[models.ProduceGroupTask]] = {}
    for g in (await db.execute(
        select(models.ProduceGroupTask).where(models.ProduceGroupTask.project_id.in_(pids))
    )).scalars().all():
        grp_by_pid.setdefault(g.project_id, []).append(g)

    po_by_code: dict[str, list[models.PurchaseItem]] = {}
    if codes:
        for pi in (await db.execute(
            select(models.PurchaseItem).where(models.PurchaseItem.project_code.in_(codes))
        )).scalars().all():
            if pi.project_code:
                po_by_code.setdefault(pi.project_code, []).append(pi)

    pushed_drawing_at: dict[int, datetime] = {}
    for att in (await db.execute(
        select(models.Attachment).where(
            models.Attachment.project_id.in_(pids),
            models.Attachment.biz_type == "order_start_output",
            models.Attachment.pushed == True,  # noqa: E712
        )
    )).scalars().all():
        ts = _ensure_utc(att.pushed_at or att.created_at)
        if ts and (att.project_id not in pushed_drawing_at or ts < pushed_drawing_at[att.project_id]):
            pushed_drawing_at[att.project_id] = ts

    ship_by_pid = {
        s.project_id: s
        for s in (await db.execute(
            select(models.Shipment).where(models.Shipment.project_id.in_(pids))
        )).scalars().all()
    }

    notes_map: dict[tuple[int, str], StageNoteOut] = {}
    for n in (await db.execute(
        select(models.PipelineStageNote)
        .where(
            models.PipelineStageNote.project_id.in_(pids),
            models.PipelineStageNote.resolved == False,  # noqa: E712
        )
        .order_by(models.PipelineStageNote.id.desc())
    )).scalars().all():
        key = (n.project_id, n.stage)
        if key in notes_map:
            continue
        cn_str = _ensure_utc(n.created_at).astimezone(_CN_TZ).strftime("%m-%d %H:%M") if n.created_at else None
        notes_map[key] = StageNoteOut(
            id=n.id,
            stage=n.stage,
            kind=n.kind,
            upstream_stage=n.upstream_stage,
            upstream_label=STAGE_LABEL.get(n.upstream_stage) if n.upstream_stage else None,
            promised_date=n.promised_date,
            note=n.note,
            by_name=_uname(n.creator) or uid_name.get(n.created_by or -1) or "",
            created_at=cn_str,
        )

    items: list[PipelineItemOut] = []
    dept_acc: dict[str, dict] = {
        k: {"bad": 0, "warn": 0, "ok": 0, "days": []} for k in DEPT_SUMMARY_KEYS
    }

    for p in projs:
        led = ledgers.get(p.id)
        sh = ship_by_pid.get(p.id)
        # 跳过已发货、纯调货订单、未审批/已作废的销售草稿单（只看厂内在制机器）
        if sh and sh.status == "shipped":
            continue
        if led and (
            led.order_state in ("pending", "draft")
            or led.void_state == "voided"
            or led.order_type == "调货订单"
        ):
            continue
        orders = orders_by_pid.get(p.id, [])
        order_by_dept = {o.dept: o for o in orders}  # 取最新有效单
        grps = grp_by_pid.get(p.id, [])
        po_items = po_by_code.get(p.code, [])

        extra = p.extra or {}
        deliver_raw = extra.get("__o__交货日期")
        deliver_str = str(deliver_raw).strip()[:10] if deliver_raw else None

        # ---------- 1. 下单（#483 以销售下单时间起算整机总历时） ----------
        sales_name = (uid_name.get(led.sales_uid) if led and led.sales_uid else None) or "销售"
        order_dt = (led.created_at if led and led.created_at else None) or p.created_at
        order_days = _stay_days(order_dt, now_utc)
        order_date_str = _ensure_utc(order_dt).astimezone(_CN_TZ).strftime("%Y-%m-%d") if order_dt else None
        s_order = StageOut(
            key="order", label="下单", state="done", owner=sales_name,
            owner_ids=[led.sales_uid] if (led and led.sales_uid) else [],
            days=order_days,
            note=notes_map.get((p.id, "order")),
        )

        # ---------- 2. 设计 ----------
        do = order_by_dept.get("design")
        if not do:
            s_design = StageOut(key="design", label="设计", state="idle", owner="未下单")
        elif do.status == "done":
            s_design = StageOut(
                key="design", label="设计", state="done",
                owner=uid_name.get(do.worker_id or -1) or "设计部",
                owner_ids=[do.worker_id] if do.worker_id else [],
            )
        else:
            is_waiting = do.status in ("pending_assign", "assigned")
            th_key = "design_wait" if is_waiting else "design"
            th = thresholds[th_key]
            start_dt = do.created_at if is_waiting else (_parse_ymd_utc(do.start_date) or do.created_at)
            stay = _stay_days(start_dt, now_utc)
            st_state, ov = _eval_state(stay, th, None if is_waiting else do.due_date, today_cn, deliver_str)
            if do.status == "pending_assign":
                owner = "待分派"
                oids = _lead_uids("design", role_uids)
            elif do.status == "assigned":
                owner = uid_name.get(do.worker_id or -1) or "待接单"
                oids = [do.worker_id] if do.worker_id else _lead_uids("design", role_uids)
            else:
                owner = uid_name.get(do.worker_id or -1) or "设计部"
                oids = [do.worker_id] if do.worker_id else _lead_uids("design", role_uids)
            s_design = StageOut(
                key="design", label="设计", state=st_state, owner=owner, owner_ids=oids,
                days=stay, threshold_yellow=th["yellow"], threshold_red=th["red"],
                overdue_due_date=ov, note=notes_map.get((p.id, "design")),
            )

        # ---------- 3. 采购 ----------
        design_done = bool(do and do.status == "done")
        po_open = [x for x in po_items if not (x.arrival_date and str(x.arrival_date).strip())]
        if po_items and not po_open:
            s_purchase = StageOut(key="purchase", label="采购", state="done", owner="齐套")
        elif po_open:
            th = thresholds["purchase"]
            # 找最久未到货或最早逾期的采购行
            earliest_dt: Optional[datetime] = None
            earliest_exp: Optional[date] = None
            worst_buyer_id: Optional[int] = None
            open_buyers: list[int] = []
            for x in po_open:
                if x.buyer_id and x.buyer_id not in open_buyers:
                    open_buyers.append(x.buyer_id)
                x_dt = _parse_ymd_utc(x.delivery_date) or _ensure_utc(x.created_at)
                x_exp = _parse_date(x.expected_arrival)
                if x_exp and (earliest_exp is None or x_exp < earliest_exp):
                    earliest_exp = x_exp
                    if x.buyer_id:
                        worst_buyer_id = x.buyer_id
                if x_dt and (earliest_dt is None or x_dt < earliest_dt):
                    earliest_dt = x_dt
                    if worst_buyer_id is None and x.buyer_id:
                        worst_buyer_id = x.buyer_id
            stay = _stay_days(earliest_dt, now_utc)
            st_state, ov = _eval_state(
                stay, th, earliest_exp.isoformat() if earliest_exp else None, today_cn, deliver_str)
            owner = uid_name.get(worst_buyer_id or -1) or "采购部"
            oids = open_buyers or _lead_uids("purchase", role_uids)
            s_purchase = StageOut(
                key="purchase", label="采购", state=st_state, owner=owner, owner_ids=oids,
                days=stay, threshold_yellow=th["yellow"], threshold_red=th["red"],
                overdue_due_date=ov, note=notes_map.get((p.id, "purchase")),
            )
        else:
            # 尚未建采购明细：设计未完则等设计；生产已完则视为无需采购
            po_prod = order_by_dept.get("produce")
            if po_prod and po_prod.status == "done":
                s_purchase = StageOut(key="purchase", label="采购", state="done", owner="无采购")
            elif not design_done and p.id not in pushed_drawing_at:
                s_purchase = StageOut(key="purchase", label="采购", state="idle", owner="等设计")
            else:
                s_purchase = StageOut(key="purchase", label="采购", state="idle", owner="待采购")

        # ---------- 4. 生产 ----------
        pro = order_by_dept.get("produce")
        if not pro:
            s_produce = StageOut(key="produce", label="生产", state="idle", owner="未下单")
        elif pro.status == "done":
            s_produce = StageOut(key="produce", label="生产", state="done", owner="生产部")
        else:
            open_grps = [g for g in grps if g.status != "done"]
            draw_ts = pushed_drawing_at.get(p.id)
            if not grps and not design_done and draw_ts is None:
                # 设计既未完成也未推图，且生产未派发 → 不让生产背锅
                s_produce = StageOut(key="produce", label="生产", state="idle", owner="等设计")
            else:
                th = thresholds["produce"]
                start_candidates = [
                    _ensure_utc(g.created_at) for g in open_grps if g.created_at
                ]
                if start_candidates:
                    start_dt = min(start_candidates)
                elif draw_ts:
                    start_dt = draw_ts
                elif do and do.done_date:
                    start_dt = _parse_ymd_utc(do.done_date) or pro.created_at
                else:
                    start_dt = pro.created_at
                stay = _stay_days(start_dt, now_utc)
                due_candidates = [g.due_date for g in open_grps if g.due_date]
                earliest_due = min(due_candidates) if due_candidates else pro.due_date
                st_state, ov = _eval_state(stay, th, earliest_due, today_cn, deliver_str)
                oids: list[int] = []
                for g in open_grps:
                    if g.worker_id and g.worker_id not in oids:
                        oids.append(g.worker_id)
                for lid in _lead_uids("produce", role_uids):
                    if lid not in oids:
                        oids.append(lid)
                if not open_grps:
                    owner = "待派发"
                else:
                    first_w = next((uid_name.get(g.worker_id) for g in open_grps if g.worker_id and uid_name.get(g.worker_id)), None)
                    pm_lead_name = next((uid_name.get(u) for u in _lead_uids("produce", role_uids) if uid_name.get(u)), None)
                    owner = pm_lead_name or first_w or "生产部"
                s_produce = StageOut(
                    key="produce", label="生产", state=st_state, owner=owner, owner_ids=oids,
                    days=stay, threshold_yellow=th["yellow"], threshold_red=th["red"],
                    overdue_due_date=ov, note=notes_map.get((p.id, "produce")),
                )

        # ---------- 5. 电工 ----------
        eo = order_by_dept.get("electric")
        if not eo:
            s_electric = StageOut(key="electric", label="电工", state="idle", owner="未下单")
        elif eo.status == "done" or eo.wire_done_date:
            s_electric = StageOut(
                key="electric", label="电工", state="done",
                owner=uid_name.get(eo.worker_id or -1) or "电工部",
                owner_ids=[eo.worker_id] if eo.worker_id else [],
            )
        else:
            th = thresholds["electric"]
            start_dt = _parse_ymd_utc(eo.start_date) or eo.created_at
            stay = _stay_days(start_dt, now_utc)
            st_state, ov = _eval_state(stay, th, eo.due_date, today_cn, deliver_str)
            if eo.status == "pending_assign":
                owner = "待分派"
                oids = _lead_uids("electric", role_uids)
            else:
                owner = uid_name.get(eo.worker_id or -1) or "电工部"
                oids = [eo.worker_id] if eo.worker_id else _lead_uids("electric", role_uids)
            s_electric = StageOut(
                key="electric", label="电工", state=st_state, owner=owner, owner_ids=oids,
                days=stay, threshold_yellow=th["yellow"], threshold_red=th["red"],
                overdue_due_date=ov, note=notes_map.get((p.id, "electric")),
            )

        # ---------- 6. 质检 ----------
        asm = next((g for g in grps if g.group == "assembly"), None)
        if asm and asm.quality_done_at:
            s_quality = StageOut(key="quality", label="质检", state="done", owner="质检部")
        elif asm and asm.status == "done" and asm.quality_queued:
            th = thresholds["quality"]
            stay = _stay_days(asm.done_at or asm.created_at, now_utc)
            st_state, ov = _eval_state(stay, th, None, today_cn, deliver_str)
            s_quality = StageOut(
                key="quality", label="质检", state=st_state, owner="质检部",
                owner_ids=_lead_uids("quality", role_uids),
                days=stay, threshold_yellow=th["yellow"], threshold_red=th["red"],
                overdue_due_date=ov, note=notes_map.get((p.id, "quality")),
            )
        else:
            s_quality = StageOut(key="quality", label="质检", state="idle", owner="待交接")

        # ---------- 7. 发货 ----------
        can_ship, _missing = _gate(orders)
        if sh and sh.status == "shipped":
            s_ship = StageOut(key="ship", label="发货", state="done", owner="已发货")
        elif can_ship and (not asm or not asm.quality_queued or asm.quality_done_at):
            th = thresholds["ship"]
            done_dts: list[datetime] = []
            for o in orders:
                d_dt = _parse_ymd_utc(o.wire_done_date or o.done_date)
                if d_dt:
                    done_dts.append(d_dt)
            if asm and asm.quality_done_at:
                done_dts.append(_ensure_utc(asm.quality_done_at))
            start_dt = max(done_dts) if done_dts else (sh.created_at if sh else p.created_at)
            stay = _stay_days(start_dt, now_utc)
            st_state, ov = _eval_state(stay, th, deliver_str, today_cn)
            s_ship = StageOut(
                key="ship", label="发货", state=st_state, owner="物流",
                owner_ids=_lead_uids("ship", role_uids),
                days=stay, threshold_yellow=th["yellow"], threshold_red=th["red"],
                overdue_due_date=ov, note=notes_map.get((p.id, "ship")),
            )
        else:
            s_ship = StageOut(key="ship", label="发货", state="idle", owner="待齐套")

        stages = [s_order, s_design, s_purchase, s_produce, s_electric, s_quality, s_ship]

        # 汇总部门在手数
        for st in stages:
            if st.key in dept_acc and st.state in ("bad", "warn", "ok"):
                dept_acc[st.key][st.state] += 1
                dept_acc[st.key]["days"].append(st.days or 0.0)

        # 找整机最严重卡点
        worst_idx = 0
        for i, st in enumerate(stages):
            cur_w = stages[worst_idx]
            if (
                _RANK[st.state] > _RANK[cur_w.state]
                or (_RANK[st.state] == _RANK[cur_w.state] and (st.days or -1) > (cur_w.days or -1))
            ):
                worst_idx = i
        worst = stages[worst_idx]
        item_level = worst.state if worst.state in ("bad", "warn") else "ok"

        # 判定是否「卡在当前用户手里」（含被下游指认上游为本人的情况）
        my_best: Optional[StageOut] = None
        if cur_uid is not None:
            for st in stages:
                if st.state not in ("bad", "warn", "ok"):
                    continue
                if cur_uid in st.owner_ids:
                    if my_best is None or _RANK[st.state] > _RANK[my_best.state] or (
                        _RANK[st.state] == _RANK[my_best.state] and (st.days or 0) > (my_best.days or 0)
                    ):
                        my_best = st
            # 若下游把责任球指认到当前用户所在上游站，也算卡在当前用户这
            if my_best is None:
                for st in stages:
                    if st.note and st.note.kind == "upstream" and st.note.upstream_stage:
                        up_uids = _lead_uids(st.note.upstream_stage, role_uids)
                        up_stage_obj = next((x for x in stages if x.key == st.note.upstream_stage), None)
                        if up_stage_obj:
                            up_uids = list(set(up_uids) | set(up_stage_obj.owner_ids))
                        if cur_uid in up_uids:
                            my_best = up_stage_obj or st
                            break

        active_note = worst.note or next(
            (st.note for st in stages if st.state in ("bad", "warn") and st.note), None
        )

        items.append(PipelineItemOut(
            project_id=p.id,
            code=p.code,
            name=p.name,
            order_date=order_date_str,
            deliver_date=deliver_str,
            level=item_level,
            worst_idx=worst_idx,
            blocker_stage=worst.key,
            blocker_label=worst.label,
            blocker_owner=worst.owner,
            blocker_days=worst.days,
            is_mine=my_best is not None,
            my_stage=my_best.key if my_best else None,
            my_stage_label=my_best.label if my_best else None,
            my_stage_level=(my_best.state if my_best and my_best.state in ("bad", "warn") else "ok") if my_best else None,
            my_stage_days=my_best.days if my_best else None,
            active_note=active_note,
            stages=stages,
        ))

    # 排序：红 → 黄 → 绿，同级按停留最久降序
    items.sort(key=lambda x: (-_RANK[x.level], -(x.blocker_days or 0.0), x.code))

    # 部门滞留汇总（默认至少展示 5 大执行部门；物流发货有活跃单时也展示）
    dept_summary: list[DeptSummaryOut] = []
    for k in DEPT_SUMMARY_KEYS:
        acc = dept_acc[k]
        tot = acc["bad"] + acc["warn"] + acc["ok"]
        if k == "ship" and tot == 0:
            continue
        avg = round(sum(acc["days"]) / len(acc["days"]), 1) if acc["days"] else 0.0
        dept_summary.append(DeptSummaryOut(
            key=k, label=DEPT_SUMMARY_NAME[k],
            bad=acc["bad"], warn=acc["warn"], ok=acc["ok"],
            total=tot, avg_days=avg,
        ))
    dept_summary.sort(key=lambda d: (-d.bad, -d.warn, -d.avg_days))

    counts = CountsOut(
        bad=sum(1 for x in items if x.level == "bad"),
        warn=sum(1 for x in items if x.level == "warn"),
        ok=sum(1 for x in items if x.level == "ok"),
        total=len(items),
    )
    mine_items = [x for x in items if x.is_mine]
    mine_counts = CountsOut(
        bad=sum(1 for x in mine_items if x.my_stage_level == "bad" or x.level == "bad"),
        warn=sum(1 for x in mine_items if (x.my_stage_level == "warn") or (x.my_stage_level != "bad" and x.level == "warn")),
        ok=sum(1 for x in mine_items if x.my_stage_level == "ok" and x.level == "ok"),
        total=len(mine_items),
    )

    # 第一条置顶：管理层看全厂最急第 1 台；非管理层优先看「卡在自己手里」最急第 1 台
    if is_mgr:
        pinned = items[0] if items else None
    else:
        mine_sorted = sorted(
            mine_items,
            key=lambda x: (-_RANK.get(x.my_stage_level or x.level, 0), -(x.my_stage_days or x.blocker_days or 0.0)),
        )
        pinned = mine_sorted[0] if mine_sorted else None

    return PipelineBoardOut(
        items=items,
        dept_summary=dept_summary,
        counts=counts,
        mine_counts=mine_counts,
        pinned=pinned,
        thresholds=thresholds,
        threshold_labels=THRESHOLD_LABELS,
        is_manager=is_mgr,
        updated_at=now_utc.astimezone(_CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    )


# ==================== API 端点 ====================
@router.get("/board", response_model=PipelineBoardOut)
async def get_pipeline_board(
    scope: str = Query("all", pattern="^(all|mine)$"),
    dept: Optional[str] = Query(None),
    level: Optional[str] = Query(None),
    include_spare: bool = Query(False),
    current: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取输送线看板聚合数据（PC 置顶条 / 看板页 / 车间大屏 / H5 首页置顶共用）。"""
    board = await build_pipeline_board(db, current, include_spare=include_spare)
    filtered = board.items
    if scope == "mine":
        filtered = [x for x in filtered if x.is_mine]
    if dept and dept in STAGE_LABEL:
        filtered = [
            x for x in filtered
            if any(st.key == dept and st.state in ("bad", "warn", "ok") for st in x.stages)
        ]
    if level in ("bad", "warn", "ok"):
        filtered = [x for x in filtered if x.level == level]
    board.items = filtered
    return board


@router.post("/{project_id}/note", response_model=StageNoteOut)
async def save_stage_note(
    project_id: int,
    data: StageNoteIn,
    current: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """黄/红灯卡点二选一打卡：本部门在赶（填承诺日）或被上游卡住（抛球给上游站并企微通知）。"""
    if data.stage not in STAGE_LABEL:
        raise HTTPException(400, "无效的环节标识")
    p = (await db.execute(
        select(models.Project).where(models.Project.id == project_id, models.Project.is_deleted == False)  # noqa: E712
    )).scalar_one_or_none()
    if not p:
        raise HTTPException(404, "项目不存在")

    note_text = (data.note or "").strip()
    promised = (data.promised_date or "").strip() or None
    up_stage = (data.upstream_stage or "").strip() or None

    if data.kind == "upstream":
        if not up_stage or up_stage not in STAGE_LABEL or up_stage == data.stage:
            raise HTTPException(400, "请选择卡住你的上游环节")
        if not note_text:
            raise HTTPException(400, "请填写一句话卡点说明")
    else:
        if promised and _parse_date(promised) is None:
            raise HTTPException(400, "承诺日期格式应为 YYYY-MM-DD")
        if not promised and not note_text:
            raise HTTPException(400, "请至少填写承诺完成日期或进度说明")

    # 结案同项目同环节旧记录
    await db.execute(
        update(models.PipelineStageNote)
        .where(
            models.PipelineStageNote.project_id == project_id,
            models.PipelineStageNote.stage == data.stage,
            models.PipelineStageNote.resolved == False,  # noqa: E712
        )
        .values(resolved=True)
    )
    rec = models.PipelineStageNote(
        project_id=project_id,
        stage=data.stage,
        kind=data.kind,
        upstream_stage=up_stage if data.kind == "upstream" else None,
        promised_date=promised if data.kind == "self" else None,
        note=note_text or None,
        created_by=current.id,
        resolved=False,
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)

    actor = _uname(current)
    stage_cn = STAGE_LABEL[data.stage]
    if data.kind == "upstream" and up_stage:
        up_cn = STAGE_LABEL[up_stage]
        # 找上游负责人/主管推送站内+企微通知
        board = await build_pipeline_board(db, current)
        item = next((x for x in board.items if x.project_id == project_id), None)
        _, role_uids = await _load_role_users(db)
        targets = set(_lead_uids(up_stage, role_uids))
        if item:
            up_obj = next((s for s in item.stages if s.key == up_stage), None)
            if up_obj:
                targets |= set(up_obj.owner_ids)
        targets.discard(current.id)
        msg = f"【输送线卡点转交】{p.code} {p.name}：{stage_cn}（{actor}）标记「被{up_cn}卡住：{note_text}」，请尽快处理。"
        for uid in targets:
            await push_message(db, to_user_id=uid, kind="warn", text=msg, biz_type="pipeline", biz_id=p.id)
        detail = f"{p.code} {stage_cn} 被{up_cn}卡住: {note_text}"
    else:
        detail = f"{p.code} {stage_cn} 承诺 {promised or '-'} {note_text}".strip()

    await write_audit(
        db, user=current, action="pipeline_note",
        target_type="project", target_id=p.id, detail=detail[:120],
    )
    cn_str = _ensure_utc(rec.created_at).astimezone(_CN_TZ).strftime("%m-%d %H:%M") if rec.created_at else None
    return StageNoteOut(
        id=rec.id,
        stage=rec.stage,
        kind=rec.kind,
        upstream_stage=rec.upstream_stage,
        upstream_label=STAGE_LABEL.get(rec.upstream_stage) if rec.upstream_stage else None,
        promised_date=rec.promised_date,
        note=rec.note,
        by_name=actor,
        created_at=cn_str,
    )


@router.post("/{project_id}/urge", response_model=schemas.Msg)
async def urge_stage_owner(
    project_id: int,
    data: UrgeIn = UrgeIn(),
    current: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """催办当前卡点负责人（站内 + 企微），30 分钟内防重复刷屏。"""
    board = await build_pipeline_board(db, current)
    item = next((x for x in board.items if x.project_id == project_id), None)
    if not item:
        raise HTTPException(404, "项目不在进行中列表")

    target_stage = data.stage or item.blocker_stage
    st_obj = next((s for s in item.stages if s.key == target_stage), None)
    if not st_obj:
        raise HTTPException(400, "无效环节")

    # 30 分钟防重复催办
    since = datetime.now(timezone.utc) - timedelta(minutes=30)
    recent = (await db.execute(
        select(models.AuditLog).where(
            models.AuditLog.action == "pipeline_urge",
            models.AuditLog.target_id == project_id,
            models.AuditLog.created_at >= since,
        ).limit(1)
    )).scalar_one_or_none()
    if recent:
        return schemas.Msg(message="30 分钟内已催办过该项目，稍后再试")

    _, role_uids = await _load_role_users(db)
    targets = set(st_obj.owner_ids) or set(_lead_uids(target_stage, role_uids))
    targets.discard(current.id)
    if not targets:
        return schemas.Msg(message="未找到该环节可推送的负责人账号")

    actor = _uname(current)
    days_txt = f"已停留 {st_obj.days:.1f} 天" if st_obj.days is not None else ""
    text = f"【输送线催办】{item.code} {item.name} 当前卡在「{st_obj.label}」{days_txt}，{actor}提醒请尽快处理或填写卡点说明。"
    for uid in targets:
        await push_message(db, to_user_id=uid, kind="warn", text=text, biz_type="pipeline", biz_id=project_id)

    await write_audit(
        db, user=current, action="pipeline_urge",
        target_type="project", target_id=project_id,
        detail=f"{item.code} 催办 {st_obj.label}({st_obj.owner})",
    )
    return schemas.Msg(message=f"已通过站内和企微催办 {st_obj.label}（{st_obj.owner}）")


@router.get("/config")
async def get_pipeline_config(
    _: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return {
        "thresholds": await load_thresholds(db),
        "labels": THRESHOLD_LABELS,
    }


@router.put("/config", response_model=schemas.Msg)
async def update_pipeline_config(
    data: ThresholdConfigIn,
    current: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not (current.role_codes & {"admin", "manager"}):
        raise HTTPException(403, "仅管理层可修改黄红灯阈值")
    merged = await load_thresholds(db)
    for k, v in data.thresholds.items():
        if k not in DEFAULT_THRESHOLDS:
            continue
        if v.red <= v.yellow:
            raise HTTPException(400, f"{THRESHOLD_LABELS.get(k, k)}：红灯天数必须大于黄灯天数")
        merged[k] = {"yellow": round(v.yellow, 1), "red": round(v.red, 1)}

    val_s = json.dumps(merged, ensure_ascii=False)
    row = (await db.execute(
        select(models.AppSetting).where(models.AppSetting.key == SETTING_KEY)
    )).scalar_one_or_none()
    if row:
        row.value = val_s
    else:
        db.add(models.AppSetting(key=SETTING_KEY, value=val_s))
    await db.commit()
    await write_audit(
        db, user=current, action="pipeline_config",
        target_type="app_setting", target_id=None, detail=val_s[:120],
    )
    return schemas.Msg(message="阈值已保存，看板实时生效")
