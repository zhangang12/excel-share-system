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
from ..dept_config import BUYER_SHEET_MAP, DEPTS
from ..deps import get_current_user
from ..notify import push_message
from ..production_quality import current_quality_reports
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


class BreakdownItemOut(BaseModel):
    key: str
    label: str
    owner: Optional[str] = None
    state: str                            # done / ok / warn / bad / idle / na
    total: int = 0
    done: int = 0
    in_progress: int = 0
    pct: int = 0
    in_progress_pct: int = 0
    summary: str = ""
    meta: Optional[str] = None
    days: Optional[float] = None
    due_date: Optional[str] = None


class BreakdownSectionOut(BaseModel):
    key: str                              # design / purchase / produce / electric / quality / ship
    label: str
    state: str                            # done / ok / warn / bad / idle
    owner: Optional[str] = None
    summary: str = ""
    pct: int = 0
    in_progress_pct: int = 0
    items: list[BreakdownItemOut] = []


class PipelineBreakdownOut(BaseModel):
    project_id: int
    code: str
    name: str
    updated_at: str
    sections: list[BreakdownSectionOut]


# 采购 5 张标准清单域定义：(key, 物理表名, 短名, 主名称列)
_PURCHASE_SHEET_DEFS: tuple[tuple[str, str, str, str], ...] = (
    ("standard",  "标准件清单",       "标准件",     "项目"),
    ("material",  "不锈钢原料下料单", "不锈钢原料", "材料类别"),
    ("laser",     "激光件清单",       "激光件",     "名称"),
    ("outsource", "外协加工",         "外协加工",   "名称"),
    ("elec_po",   "电工采购单",       "电工采购",   "项目"),
)
_PURCHASE_SHEET_NAME_TO_KEY: dict[str, str] = {d[1]: d[0] for d in _PURCHASE_SHEET_DEFS}
_PURCHASE_ORDER_COLS = ("订购日期", "下单日期", "发出日期")
_PURCHASE_ARRIVAL_COLS = ("到货日期", "到料日期")
# 纯费用类采购明细（仓库从不收货填到货日），不纳入输送线「缺料在途」红黄灯统计
_FEE_ONLY_SUFFIXES: tuple[str, ...] = (
    "激光费", "加工费", "运费", "快递费", "物流费",
    "切割费", "折弯费", "抛光费", "喷漆费", "表面处理费", "税费", "补差", "差价",
)


def _is_fee_only_po(pi: models.PurchaseItem) -> bool:
    """是否为纯加工费/激光费/运费等非实物明细（无仓库收货动作）。"""
    nm = (pi.item_name or "").strip()
    if not nm:
        return False
    return any(nm.endswith(sfx) for sfx in _FEE_ONLY_SUFFIXES)


def _format_open_owners(buyer_ids: list[int], uid_name: dict[int, str], fallback: str = "采购部") -> str:
    """从未到货采购员 ID 列表聚合展示责任人：1 人显姓名，多人按未到项数降序列出（如 李新新(4)、王芹(3)）。"""
    counts: dict[str, int] = {}
    for bid in buyer_ids:
        nm = uid_name.get(bid)
        if nm:
            counts[nm] = counts.get(nm, 0) + 1
    if not counts:
        return fallback
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    if len(ranked) == 1:
        return ranked[0][0]
    return "、".join(f"{nm}({cnt})" for nm, cnt in ranked)
def _cell_str(values: Optional[dict], name2id: dict[str, str], col: str) -> str:
    fid = name2id.get(col)
    if not fid or not values:
        return ""
    v = values.get(fid)
    if v is None:
        return ""
    if isinstance(v, list):
        return "、".join(str(x).strip() for x in v if str(x).strip())
    return str(v).strip()


def _first_cell(values: Optional[dict], name2id: dict[str, str], cols: tuple[str, ...]) -> str:
    for c in cols:
        s = _cell_str(values, name2id, c)
        if s:
            return s
    return ""


# 🆕 #489/#490：详单行手动标「完成/已到货」或填了到货日期时，与关联采购明细同步口径（/board 与 /breakdown 同源）：
# - 若关联采购明细一条都未走仓库收货（全空 arrival_date，如从备机/库存领用或在详单手工登记到货），
#   详单行的「完成/已完成/已到货/已齐」或非空「到货日期/到料日期」视为已齐套；
# - 若同一行拆成多条采购明细且已有部分走仓库收货（收货自动回写了「已到货」+到货日），
#   则不因那条自动回写掩盖其余未到货明细，除非人工明确改成「完成/已完成/已齐」。
_SHEET_DONE_PROGS = {"完成", "已完成", "已到货", "已齐"}
_SHEET_MANUAL_DONE_PROGS = {"完成", "已完成", "已齐"}


def _sheet_row_is_done(
    values: Optional[dict],
    name2id: dict[str, str],
    *,
    has_partial_arrived_po: bool = False,
) -> bool:
    prog = _cell_str(values, name2id, "进度")
    if has_partial_arrived_po:
        return prog in _SHEET_MANUAL_DONE_PROGS
    arr_val = _first_cell(values, name2id, _PURCHASE_ARRIVAL_COLS)
    return prog in _SHEET_DONE_PROGS or bool(arr_val)


async def _load_sheet_done_rec_ids(
    db: AsyncSession,
    po_items: list[models.PurchaseItem],
) -> set[int]:
    """批量检查未到货采购明细对应的详单行，返回已在详单标完成/已到货的 source_record_id 集合（无 N+1）。"""
    by_rec: dict[int, list[models.PurchaseItem]] = {}
    for pi in po_items:
        if pi.source_record_id:
            by_rec.setdefault(pi.source_record_id, []).append(pi)
    need_rids: list[int] = []
    partial_arrived: dict[int, bool] = {}
    for rid, pis in by_rec.items():
        has_open = any(
            not (x.arrival_date and str(x.arrival_date).strip()) and not _is_fee_only_po(x)
            for x in pis
        )
        if not has_open:
            continue
        need_rids.append(rid)
        partial_arrived[rid] = any(
            bool(x.arrival_date and str(x.arrival_date).strip())
            for x in pis
        )
    if not need_rids:
        return set()

    recs = list((await db.execute(
        select(models.Record).where(models.Record.id.in_(need_rids))
    )).scalars().all())
    if not recs:
        return set()
    sids = list({r.datasheet_id for r in recs})
    watch_cols = ("进度",) + _PURCHASE_ARRIVAL_COLS
    fmap: dict[int, dict[str, str]] = {}
    for f in (await db.execute(
        select(models.Field).where(
            models.Field.datasheet_id.in_(sids),
            models.Field.name.in_(watch_cols),
        )
    )).scalars().all():
        fmap.setdefault(f.datasheet_id, {})[(f.name or "").strip()] = str(f.id)

    done_rids: set[int] = set()
    for r in recs:
        if _sheet_row_is_done(
            r.values or {},
            fmap.get(r.datasheet_id, {}),
            has_partial_arrived_po=partial_arrived.get(r.id, False),
        ):
            done_rids.add(r.id)
    return done_rids


_DESIGN_BOM_SHEETS: tuple[tuple[str, str], ...] = (
    ("钣金装配", "钣金"),
    ("标准件清单", "标准件"),
    ("不锈钢原料下料单", "不锈钢"),
    ("激光件清单", "激光件"),
    ("外协加工", "外协"),
)
_DESIGN_DRAWING_TARGETS: dict[str, tuple[str, bool]] = {
    "sheetpkg":     ("→ 采购", False),
    "outsource_img": ("→ 采购", False),
    "coldwork_pkg": ("→ 钣金组", False),
    "fitter_pkg":   ("→ 装配组", False),
    "sealing_pkg":  ("→ 封板组", True),
}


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
    all_board_pos = [pi for lst in po_by_code.values() for pi in lst]
    sheet_done_rec_ids = await _load_sheet_done_rec_ids(db, all_board_pos)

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
        po_open = [
            x for x in po_items
            if not (x.arrival_date and str(x.arrival_date).strip())
            and not _is_fee_only_po(x)
            and not (x.source_record_id and x.source_record_id in sheet_done_rec_ids)
        ]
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


# ==================== 🆕 单台机器板块细分进度（按需懒加载） ====================
def _calc_pcts(done: int, in_progress: int, total: int) -> tuple[int, int]:
    if total <= 0:
        return 0, 0
    pct = min(100, max(0, round(done / total * 100)))
    in_pct = min(100 - pct, max(0, round(in_progress / total * 100)))
    if in_progress > 0 and in_pct == 0 and pct < 100:
        in_pct = 1
    return pct, in_pct


async def build_pipeline_breakdown(
    db: AsyncSession,
    project_id: int,
) -> PipelineBreakdownOut:
    """单台机器各板块细分齐套进度（点开行时按需加载，绝不返回价格/客户/零件明细）。"""
    p = (await db.execute(
        select(models.Project).where(models.Project.id == project_id, models.Project.is_deleted == False)  # noqa: E712
    )).scalar_one_or_none()
    if not p:
        raise HTTPException(404, "项目不存在")

    now_utc = datetime.now(timezone.utc)
    today_cn = now_utc.astimezone(_CN_TZ).date()
    thresholds = await load_thresholds(db)

    users = (await db.execute(
        select(models.User).where(models.User.is_active == True)  # noqa: E712
    )).scalars().all()
    uid_name: dict[int, str] = {}
    role_uids: dict[str, list[int]] = {}
    uname_to_full: dict[str, str] = {}
    for u in users:
        fn = _uname(u)
        uid_name[u.id] = fn
        uname_to_full[(u.username or "").lower()] = fn
        for rc in u.role_codes:
            role_uids.setdefault(rc, []).append(u.id)

    # 按 BUYER_SHEET_MAP 推导各采购域默认负责人（后配置优先，适配方步森→李昌奇交接）
    domain_default_owner: dict[str, str] = {}
    for uname_key, domains in BUYER_SHEET_MAP.items():
        full = uname_to_full.get(uname_key.lower())
        if full:
            for dom in domains:
                domain_default_owner[dom] = full

    extra = p.extra or {}
    deliver_raw = extra.get("__o__交货日期")
    deliver_str = str(deliver_raw).strip()[:10] if deliver_raw else None

    orders = (await db.execute(
        select(models.DeptOrder)
        .where(models.DeptOrder.project_id == p.id, models.DeptOrder.status != "voided")
        .order_by(models.DeptOrder.id.asc())
    )).scalars().all()
    order_by_dept = {o.dept: o for o in orders}
    do = order_by_dept.get("design")
    pro = order_by_dept.get("produce")
    eo = order_by_dept.get("electric")

    grps = (await db.execute(
        select(models.ProduceGroupTask).where(models.ProduceGroupTask.project_id == p.id)
    )).scalars().all()
    grp_by_key = {g.group: g for g in grps}
    asm = grp_by_key.get("assembly")

    sh = (await db.execute(
        select(models.Shipment).where(models.Shipment.project_id == p.id)
    )).scalar_one_or_none()

    # 一次性加载 6 张关键数据表（5 采购清单 + 钣金装配）及其字段/记录
    target_names = [d[1] for d in _PURCHASE_SHEET_DEFS] + ["钣金装配"]
    sheets = (await db.execute(
        select(models.Datasheet).where(
            models.Datasheet.project_id == p.id,
            models.Datasheet.name.in_(target_names),
        )
    )).scalars().all()
    sheet_by_name = {ds.name: ds for ds in sheets}
    sheet_ids = [ds.id for ds in sheets]
    purchase_sheet_ids = {
        sheet_by_name[d[1]].id for d in _PURCHASE_SHEET_DEFS if d[1] in sheet_by_name
    }

    fields_by_sid: dict[int, dict[str, str]] = {}
    recs_by_sid: dict[int, list[models.Record]] = {}
    if sheet_ids:
        for f in (await db.execute(
            select(models.Field).where(models.Field.datasheet_id.in_(sheet_ids))
        )).scalars().all():
            fields_by_sid.setdefault(f.datasheet_id, {})[(f.name or "").strip()] = str(f.id)
        for rec in (await db.execute(
            select(models.Record)
            .where(models.Record.datasheet_id.in_(sheet_ids))
            .order_by(models.Record.sort_order, models.Record.id)
        )).scalars().all():
            recs_by_sid.setdefault(rec.datasheet_id, []).append(rec)

    # 一次性加载本项目相关采购明细（按项目编号 或 来源清单命中）
    po_conds = []
    if p.code:
        po_conds.append(models.PurchaseItem.project_code == p.code)
    if purchase_sheet_ids:
        po_conds.append(models.PurchaseItem.source_sheet_id.in_(list(purchase_sheet_ids)))
    po_items: list[models.PurchaseItem] = []
    if po_conds:
        from sqlalchemy import or_
        po_items = list((await db.execute(
            select(models.PurchaseItem).where(or_(*po_conds))
        )).scalars().all())

    # 加载设计与电工附件 + 质检验收单
    order_ids = [o.id for o in orders]
    order_atts: list[models.Attachment] = []
    if order_ids:
        order_atts = list((await db.execute(
            select(models.Attachment).where(
                models.Attachment.biz_type.in_(("order_start_output", "order_output")),
                models.Attachment.biz_id.in_(order_ids),
            )
        )).scalars().all())

    qr_count = 0
    if asm:
        qr_count = len((await db.execute(
            select(models.Attachment.id).where(*current_quality_reports(asm.id))
        )).all())

    design_done = bool(do and do.status == "done")
    pushed_design_atts = [
        a for a in order_atts
        if do and a.biz_id == do.id and a.biz_type == "order_start_output" and a.pushed
    ]
    first_draw_push_dt = min(
        (_ensure_utc(a.pushed_at or a.created_at) for a in pushed_design_atts if (a.pushed_at or a.created_at)),
        default=None,
    )

    # ==================== 1. 采购细分 ====================
    pi_by_sheet_rec: dict[tuple[int, int], list[models.PurchaseItem]] = {}
    pi_sheet_unlinked: dict[int, list[models.PurchaseItem]] = {}
    cross_sheet_pis_by_key: dict[str, list[models.PurchaseItem]] = {}
    loose_pos: list[models.PurchaseItem] = []

    # 跨项目并单（source_sheet_id 指向别的项目的 5 张采购清单之一）：按原清单名归回对应板块，不误丢进散单
    ext_sids = {
        pi.source_sheet_id for pi in po_items
        if pi.source_sheet_id and pi.source_sheet_id not in purchase_sheet_ids
    }
    ext_sid_to_key: dict[int, str] = {}
    if ext_sids:
        for sid, sname in (await db.execute(
            select(models.Datasheet.id, models.Datasheet.name).where(models.Datasheet.id.in_(list(ext_sids)))
        )).all():
            k = _PURCHASE_SHEET_NAME_TO_KEY.get(sname)
            if k:
                ext_sid_to_key[sid] = k

    for pi in po_items:
        if pi.source_sheet_id and pi.source_sheet_id in purchase_sheet_ids:
            if pi.source_record_id:
                pi_by_sheet_rec.setdefault((pi.source_sheet_id, pi.source_record_id), []).append(pi)
            else:
                pi_sheet_unlinked.setdefault(pi.source_sheet_id, []).append(pi)
        elif pi.source_sheet_id and pi.source_sheet_id in ext_sid_to_key:
            cross_sheet_pis_by_key.setdefault(ext_sid_to_key[pi.source_sheet_id], []).append(pi)
        else:
            loose_pos.append(pi)

    elec_has_plist = bool(eo and any(
        a.biz_id == eo.id and a.biz_type == "order_start_output" and a.kind == "plist"
        for a in order_atts
    ))
    ext_cross_pos = [pi for lst in cross_sheet_pis_by_key.values() for pi in lst]
    ext_sheet_done_rids = await _load_sheet_done_rec_ids(db, ext_cross_pos)

    purchase_items_out: list[BreakdownItemOut] = []
    purchase_cat_stats: dict[str, tuple[int, int, int]] = {}  # key -> (done, in_progress, total)
    valid_rec_ids_by_sid: dict[int, set[int]] = {}

    for key, sheet_name, short_label, primary_col in _PURCHASE_SHEET_DEFS:
        ds = sheet_by_name.get(sheet_name)
        name2id = fields_by_sid.get(ds.id, {}) if ds else {}
        recs = recs_by_sid.get(ds.id, []) if ds else []

        done_cnt = 0
        inprog_cnt = 0
        pending_cnt = 0
        overdue_cnt = 0
        earliest_exp: Optional[date] = None
        earliest_dt: Optional[datetime] = None
        buyer_ids: list[int] = []
        open_buyer_ids: list[int] = []
        sheet_owner_hint = ""
        valid_ids: set[int] = set()

        for rec in recs:
            v = rec.values or {}
            has_name = bool(
                _cell_str(v, name2id, primary_col)
                or _first_cell(v, name2id, ("图纸名称", "规格型号", "名称", "项目", "材料类别"))
            )
            if not has_name:
                continue
            valid_ids.add(rec.id)
            if not sheet_owner_hint:
                sheet_owner_hint = _cell_str(v, name2id, "采购负责人")

            pis = pi_by_sheet_rec.get((ds.id, rec.id), []) if ds else []
            for pi in pis:
                if pi.buyer_id and pi.buyer_id not in buyer_ids:
                    buyer_ids.append(pi.buyer_id)

            ord_val = _first_cell(v, name2id, _PURCHASE_ORDER_COLS)
            exp_val = _cell_str(v, name2id, "预计到货")

            if pis:
                all_po_done = all(
                    bool((pi.arrival_date or "").strip()) or _is_fee_only_po(pi)
                    for pi in pis
                )
                if all_po_done:
                    is_done = True
                else:
                    has_partial = any(bool((pi.arrival_date or "").strip()) for pi in pis)
                    is_done = _sheet_row_is_done(v, name2id, has_partial_arrived_po=has_partial)
            else:
                is_done = _sheet_row_is_done(v, name2id)
            if is_done:
                done_cnt += 1
                continue

            is_inprog = bool(pis) or bool(ord_val)
            if is_inprog:
                inprog_cnt += 1
                row_exp: Optional[date] = None
                for pi in pis:
                    if not (pi.arrival_date or "").strip() and not _is_fee_only_po(pi):
                        if pi.buyer_id:
                            open_buyer_ids.append(pi.buyer_id)
                        e_d = _parse_date(pi.expected_arrival)
                        if e_d and (row_exp is None or e_d < row_exp):
                            row_exp = e_d
                        dt = _parse_ymd_utc(pi.delivery_date) or _ensure_utc(pi.created_at)
                        if dt and (earliest_dt is None or dt < earliest_dt):
                            earliest_dt = dt
                if row_exp is None and exp_val:
                    row_exp = _parse_date(exp_val)
                if not pis and ord_val:
                    dt = _parse_ymd_utc(ord_val) or _ensure_utc(rec.created_at)
                    if dt and (earliest_dt is None or dt < earliest_dt):
                        earliest_dt = dt
                if row_exp:
                    if earliest_exp is None or row_exp < earliest_exp:
                        earliest_exp = row_exp
                    if today_cn > row_exp:
                        overdue_cnt += 1
            else:
                pending_cnt += 1
                dt = _ensure_utc(rec.created_at)
                if dt and (earliest_dt is None or dt < earliest_dt):
                    earliest_dt = dt

        extra_pis: list[models.PurchaseItem] = list(cross_sheet_pis_by_key.get(key, []))
        if ds:
            valid_rec_ids_by_sid[ds.id] = valid_ids
            # 并入挂在该清单但未命中具体行 ID 的采购明细（防漏算）
            extra_pis.extend(pi_sheet_unlinked.get(ds.id, []))
            for (sid, rid), pis in pi_by_sheet_rec.items():
                if sid == ds.id and rid not in valid_ids:
                    extra_pis.extend(pis)
        for pi in extra_pis:
            if pi.buyer_id and pi.buyer_id not in buyer_ids:
                buyer_ids.append(pi.buyer_id)
            if (
                (pi.arrival_date or "").strip()
                or _is_fee_only_po(pi)
                or (pi.source_record_id and pi.source_record_id in ext_sheet_done_rids)
            ):
                done_cnt += 1
            else:
                inprog_cnt += 1
                if pi.buyer_id:
                    open_buyer_ids.append(pi.buyer_id)
                e_d = _parse_date(pi.expected_arrival)
                if e_d:
                    if earliest_exp is None or e_d < earliest_exp:
                        earliest_exp = e_d
                    if today_cn > e_d:
                        overdue_cnt += 1
                dt = _parse_ymd_utc(pi.delivery_date) or _ensure_utc(pi.created_at)
                if dt and (earliest_dt is None or dt < earliest_dt):
                    earliest_dt = dt

        total_cnt = done_cnt + inprog_cnt + pending_cnt
        purchase_cat_stats[key] = (done_cnt, inprog_cnt, total_cnt)

        owner_name = (
            (_format_open_owners(open_buyer_ids, uid_name, "") if open_buyer_ids else "")
            or next((uid_name[b] for b in buyer_ids if b in uid_name), None)
            or sheet_owner_hint
            or domain_default_owner.get(key)
            or "采购部"
        )

        if total_cnt == 0:
            if ds and ds.done_flag:
                purchase_items_out.append(BreakdownItemOut(
                    key=key, label=short_label, owner=owner_name, state="done",
                    total=0, done=0, pct=100, summary="已确认无需采购",
                ))
            else:
                if key == "elec_po":
                    hint = "待电工传清单" if (eo and not elec_has_plist) else "无电工明细"
                elif not design_done:
                    hint = "待设计导表"
                else:
                    hint = "空表 / 无需求"
                purchase_items_out.append(BreakdownItemOut(
                    key=key, label=short_label, owner=owner_name, state="na",
                    total=0, done=0, pct=0, summary=hint,
                ))
        elif done_cnt == total_cnt:
            purchase_items_out.append(BreakdownItemOut(
                key=key, label=short_label, owner=owner_name, state="done",
                total=total_cnt, done=done_cnt, in_progress=0,
                pct=100, in_progress_pct=0,
                summary=f"齐套 {done_cnt}/{total_cnt}",
            ))
        else:
            pct, in_pct = _calc_pcts(done_cnt, inprog_cnt, total_cnt)
            stay = _stay_days(earliest_dt, now_utc) if earliest_dt else 0.0
            st_state, _ = _eval_state(
                stay, thresholds["purchase"],
                earliest_exp.isoformat() if earliest_exp else None,
                today_cn, deliver_str,
            )
            if overdue_cnt > 0:
                st_state = "bad"
            if inprog_cnt > 0:
                summary = f"已到 {done_cnt} · 在途 {inprog_cnt} · 共 {total_cnt}"
            else:
                summary = f"已到 {done_cnt} · 未下 {pending_cnt} · 共 {total_cnt}"
            meta_parts: list[str] = []
            if pending_cnt > 0 and inprog_cnt > 0:
                meta_parts.append(f"未下单 {pending_cnt} 项")
            if overdue_cnt > 0:
                meta_parts.append(f"{overdue_cnt} 项超预计到货")
            elif earliest_exp:
                meta_parts.append(f"预计 {earliest_exp.isoformat()[5:]}")
            elif pending_cnt == total_cnt and stay >= 0.5:
                meta_parts.append(f"导表 {stay:.1f} 天未下单")
            purchase_items_out.append(BreakdownItemOut(
                key=key, label=short_label, owner=owner_name, state=st_state,
                total=total_cnt, done=done_cnt, in_progress=inprog_cnt,
                pct=pct, in_progress_pct=in_pct,
                summary=summary,
                meta=" · ".join(meta_parts) if meta_parts else None,
                days=stay if earliest_dt else None,
                due_date=earliest_exp.isoformat() if earliest_exp else None,
            ))

    # 直录散单兜底（未关联 5 张来源清单的 PurchaseItem，排除激光费/运费等纯费用单；责任人仅从未到货明细取）
    if loose_pos:
        l_open = [
            x for x in loose_pos
            if not (x.arrival_date or "").strip() and not _is_fee_only_po(x)
        ]
        l_done = len(loose_pos) - len(l_open)
        l_inprog = len(l_open)
        l_tot = len(loose_pos)
        if l_inprog == 0:
            l_all_buyers = [x.buyer_id for x in loose_pos if x.buyer_id]
            l_owner = _format_open_owners(l_all_buyers[:1], uid_name)
            purchase_items_out.append(BreakdownItemOut(
                key="loose", label="采购明细（散单）", owner=l_owner, state="done",
                total=l_tot, done=l_done, pct=100, summary=f"齐套 {l_done}/{l_tot}",
            ))
        else:
            l_open_buyers = [x.buyer_id for x in l_open if x.buyer_id]
            l_owner = _format_open_owners(l_open_buyers, uid_name)
            pct, in_pct = _calc_pcts(l_done, l_inprog, l_tot)
            l_exps = [_parse_date(x.expected_arrival) for x in l_open if _parse_date(x.expected_arrival)]
            l_exp = min(l_exps) if l_exps else None
            l_ov = sum(1 for d in l_exps if today_cn > d)
            l_dts = [_parse_ymd_utc(x.delivery_date) or _ensure_utc(x.created_at) for x in l_open]
            l_dts = [d for d in l_dts if d]
            l_dt = min(l_dts) if l_dts else None
            stay = _stay_days(l_dt, now_utc) if l_dt else 0.0
            st_state, _ = _eval_state(
                stay, thresholds["purchase"], l_exp.isoformat() if l_exp else None, today_cn, deliver_str
            )
            if l_ov > 0:
                st_state = "bad"
            purchase_items_out.append(BreakdownItemOut(
                key="loose", label="采购明细（散单）", owner=l_owner, state=st_state,
                total=l_tot, done=l_done, in_progress=l_inprog,
                pct=pct, in_progress_pct=in_pct,
                summary=f"已到 {l_done} · 在途 {l_inprog} · 共 {l_tot}",
                meta=(f"{l_ov} 项超预计到货" if l_ov else (f"预计 {l_exp.isoformat()[5:]}" if l_exp else None)),
                days=stay if l_dt else None,
                due_date=l_exp.isoformat() if l_exp else None,
            ))

    po_non_empty = [x for x in purchase_items_out if x.total > 0]
    po_tot_all = sum(x.total for x in po_non_empty)
    po_done_all = sum(x.done for x in po_non_empty)
    po_inprog_all = sum(x.in_progress for x in po_non_empty)
    po_ready_cats = sum(1 for x in po_non_empty if x.state == "done")
    po_sec_pct, po_sec_in_pct = _calc_pcts(po_done_all, po_inprog_all, po_tot_all)
    if not po_non_empty:
        po_sec_state = "done" if (pro and pro.status == "done") else "idle"
        po_sec_summary = "暂无采购明细"
    elif po_done_all == po_tot_all:
        po_sec_state = "done"
        po_sec_pct = 100
        po_sec_summary = f"{po_ready_cats}/{len(po_non_empty)} 类全部齐套 · 共 {po_tot_all} 项"
    else:
        po_sec_state = max((x.state for x in po_non_empty), key=lambda s: _RANK.get(s, 0))
        if po_sec_state not in ("bad", "warn", "ok"):
            po_sec_state = "ok"
        po_sec_summary = f"{po_ready_cats}/{len(po_non_empty)} 类齐套 · 已到 {po_done_all}/{po_tot_all} 项"

    sec_purchase = BreakdownSectionOut(
        key="purchase", label="采购", state=po_sec_state,
        summary=po_sec_summary, pct=po_sec_pct, in_progress_pct=po_sec_in_pct,
        items=purchase_items_out,
    )

    # ==================== 2. 生产细分（钣金组 / 封板组 / 装配组） ====================
    sm_ds = sheet_by_name.get("钣金装配")
    sm_n2i = fields_by_sid.get(sm_ds.id, {}) if sm_ds else {}
    sm_recs = recs_by_sid.get(sm_ds.id, []) if sm_ds else []
    sm_tot = 0
    sm_done = 0
    sm_inprog = 0
    for rec in sm_recs:
        v = rec.values or {}
        if not _first_cell(v, sm_n2i, ("名称", "图纸名称", "编号")):
            continue
        sm_tot += 1
        prog = _cell_str(v, sm_n2i, "进度")
        if prog in ("完成", "已完成"):
            sm_done += 1
        elif _first_cell(v, sm_n2i, ("工艺1发出日期", "工艺1完成日期", "工艺2发出日期", "工艺2完成日期")):
            sm_inprog += 1

    has_sealing_pkg = bool(do and any(
        a.biz_id == do.id and a.biz_type == "order_start_output" and a.kind == "sealing_pkg" and a.pushed
        for a in order_atts
    ))

    # 装配组前置备料提示（标准件 + 外协加工）
    std_d, _, std_t = purchase_cat_stats.get("standard", (0, 0, 0))
    out_d, _, out_t = purchase_cat_stats.get("outsource", (0, 0, 0))
    asm_prep_parts: list[str] = []
    if std_t > 0:
        asm_prep_parts.append("标准件齐" if std_d == std_t else f"标准件 {std_d}/{std_t}")
    if out_t > 0:
        asm_prep_parts.append("外协齐" if out_d == out_t else f"外协 {out_d}/{out_t}")
    asm_prep_hint = ("备料：" + " · ".join(asm_prep_parts)) if asm_prep_parts else None

    produce_items_out: list[BreakdownItemOut] = []
    waiting_design = (not grps) and (not design_done) and (first_draw_push_dt is None)

    for g_key, g_label, is_optional in (
        ("sheetmetal", "钣金组", False),
        ("sealing", "封板组", True),
        ("assembly", "装配组", False),
    ):
        g = grp_by_key.get(g_key)
        if g:
            wname = uid_name.get(g.worker_id or -1) or g_label
            if g.status == "done":
                done_d = _ensure_utc(g.done_at).astimezone(_CN_TZ).strftime("%m-%d") if g.done_at else ""
                meta_txt = (
                    f"钣金表 {sm_done}/{sm_tot}"
                    if (g_key == "sheetmetal" and sm_tot > 0 and sm_done > 0)
                    else None
                )
                produce_items_out.append(BreakdownItemOut(
                    key=g_key, label=g_label, owner=wname, state="done",
                    total=sm_tot if (g_key == "sheetmetal" and sm_tot > 0 and sm_done > 0) else 1,
                    done=sm_tot if (g_key == "sheetmetal" and sm_tot > 0 and sm_done > 0) else 1,
                    pct=100,
                    summary=f"已完成{(' (' + done_d + ')') if done_d else ''}",
                    meta=meta_txt,
                    due_date=g.due_date,
                ))
            else:
                stay = _stay_days(g.created_at, now_utc)
                st_state, ov = _eval_state(stay, thresholds["produce"], g.due_date, today_cn, deliver_str)
                if g_key == "sheetmetal" and sm_tot > 0 and (sm_done > 0 or sm_inprog > 0):
                    pct, in_pct = _calc_pcts(sm_done, sm_inprog, sm_tot)
                    summary = f"钣金表 {sm_done}/{sm_tot} 项完成（{pct}%）"
                    meta_parts = [f"预计 {g.due_date[5:]}" + (" 已超期" if ov else "")] if g.due_date else [f"已停 {stay:.1f} 天"]
                    produce_items_out.append(BreakdownItemOut(
                        key=g_key, label=g_label, owner=wname, state=st_state,
                        total=sm_tot, done=sm_done, in_progress=sm_inprog,
                        pct=pct, in_progress_pct=in_pct,
                        summary=summary, meta=" · ".join(meta_parts),
                        days=stay, due_date=g.due_date,
                    ))
                else:
                    meta_parts = []
                    if g.due_date:
                        meta_parts.append(f"预计 {g.due_date[5:]}" + (" 已超期" if ov else ""))
                    if g_key == "sheetmetal" and sm_tot > 0:
                        meta_parts.append(f"钣金清单共 {sm_tot} 项")
                    if g_key == "assembly" and asm_prep_hint:
                        meta_parts.append(asm_prep_hint)
                    produce_items_out.append(BreakdownItemOut(
                        key=g_key, label=g_label, owner=wname, state=st_state,
                        total=1, done=0, in_progress=1, pct=0, in_progress_pct=50,
                        summary=f"进行中 · 已 {stay:.1f} 天",
                        meta=" · ".join(meta_parts) if meta_parts else None,
                        days=stay, due_date=g.due_date,
                    ))
        else:
            if is_optional:
                if has_sealing_pkg and not (pro and pro.status == "done"):
                    produce_items_out.append(BreakdownItemOut(
                        key=g_key, label=g_label, owner="待派发", state="warn",
                        total=1, done=0, pct=0, summary="设计已推封板图 · 待派发",
                    ))
                else:
                    produce_items_out.append(BreakdownItemOut(
                        key=g_key, label=g_label, owner="—", state="na",
                        total=0, done=0, pct=0, summary="未派发（按需）",
                    ))
            else:
                if pro and pro.status == "done":
                    produce_items_out.append(BreakdownItemOut(
                        key=g_key, label=g_label, owner="生产部", state="done",
                        total=1, done=1, pct=100, summary="父生产单已完成",
                    ))
                else:
                    produce_items_out.append(BreakdownItemOut(
                        key=g_key, label=g_label, owner="待派发", state="idle",
                        total=1, done=0, pct=0,
                        summary="等设计推图" if waiting_design else ("未下单" if not pro else "待生产主管派发"),
                        meta=asm_prep_hint if g_key == "assembly" else None,
                    ))

    active_prod_grps = [x for x in produce_items_out if x.state != "na"]
    prod_done_grps = sum(1 for x in active_prod_grps if x.state == "done")
    prod_tot_grps = len(active_prod_grps)
    if pro and pro.status == "done":
        prod_sec_state = "done"
        prod_sec_pct = 100
        prod_sec_in_pct = 0
        prod_sec_summary = f"{prod_done_grps}/{prod_tot_grps} 组全部完成"
    elif not pro or waiting_design:
        prod_sec_state = "idle"
        prod_sec_pct = 0
        prod_sec_in_pct = 0
        prod_sec_summary = "等设计推图" if waiting_design else "未下生产单"
    else:
        prod_sec_state = max((x.state for x in active_prod_grps), key=lambda s: _RANK.get(s, 0))
        if prod_sec_state not in ("bad", "warn", "ok"):
            prod_sec_state = "ok"
        prod_sec_pct = round(sum(x.pct for x in active_prod_grps) / max(1, prod_tot_grps))
        prod_sec_in_pct = min(
            100 - prod_sec_pct,
            round(sum(x.in_progress_pct for x in active_prod_grps) / max(1, prod_tot_grps)),
        )
        prod_sec_summary = (
            f"{prod_done_grps}/{prod_tot_grps} 组完成"
            + (f" · 钣金表 {sm_done}/{sm_tot}" if (sm_tot > 0 and (sm_done > 0 or sm_inprog > 0)) else "")
        )

    sec_produce = BreakdownSectionOut(
        key="produce", label="生产", state=prod_sec_state,
        owner=next((uid_name.get(u) for u in _lead_uids("produce", role_uids) if uid_name.get(u)), "生产部"),
        summary=prod_sec_summary, pct=prod_sec_pct, in_progress_pct=prod_sec_in_pct,
        items=produce_items_out,
    )

    # ==================== 3. 设计细分（BOM 5 表 + 5 类图纸包 + 发货资料） ====================
    design_owner = uid_name.get(do.worker_id or -1) if do else None
    design_items_out: list[BreakdownItemOut] = []

    # 3.1 BOM 5 张表导入情况
    bom_done = 0
    bom_missing: list[str] = []
    for full_nm, short_nm in _DESIGN_BOM_SHEETS:
        ds = sheet_by_name.get(full_nm)
        has_rows = False
        if ds:
            if ds.imported_at is not None:
                has_rows = True
            else:
                n2i = fields_by_sid.get(ds.id, {})
                for rec in recs_by_sid.get(ds.id, []):
                    if _first_cell(rec.values or {}, n2i, ("名称", "项目", "材料类别", "图纸名称", "规格型号")):
                        has_rows = True
                        break
        if has_rows:
            bom_done += 1
        else:
            bom_missing.append(short_nm)

    bom_pct = round(bom_done / len(_DESIGN_BOM_SHEETS) * 100)
    bom_state = "done" if bom_done == len(_DESIGN_BOM_SHEETS) else ("ok" if bom_done > 0 else "idle")
    design_items_out.append(BreakdownItemOut(
        key="bom_sheets", label="BOM 清单导入", owner=design_owner or "设计部",
        state=bom_state, total=len(_DESIGN_BOM_SHEETS), done=bom_done,
        pct=bom_pct, summary=f"已导 {bom_done}/{len(_DESIGN_BOM_SHEETS)} 张",
        meta=("5 张全齐" if not bom_missing else f"未导/空表：{'、'.join(bom_missing)}"),
    ))

    # 3.2 5 类生产图纸包（未传 / 已传待推送 / 已推送）
    design_start_atts = [
        a for a in order_atts if do and a.biz_id == do.id and a.biz_type == "order_start_output"
    ]
    pushed_pkg_cnt = 0
    unpushed_pkg_cnt = 0
    for so in DEPTS["design"]["start_outputs"]:
        k = so["k"]
        lbl = so["label"]
        target_txt, opt_pkg = _DESIGN_DRAWING_TARGETS.get(k, ("", False))
        atts = [a for a in design_start_atts if a.kind == k]
        p_cnt = sum(1 for a in atts if a.pushed)
        u_cnt = sum(1 for a in atts if not a.pushed)
        if p_cnt > 0 and u_cnt == 0:
            pushed_pkg_cnt += 1
            design_items_out.append(BreakdownItemOut(
                key=k, label=lbl, owner=target_txt, state="done",
                total=p_cnt, done=p_cnt, pct=100, summary=f"已推送（{p_cnt} 份）",
            ))
        elif p_cnt > 0 and u_cnt > 0:
            pushed_pkg_cnt += 1
            unpushed_pkg_cnt += 1
            design_items_out.append(BreakdownItemOut(
                key=k, label=lbl, owner=target_txt, state="warn",
                total=p_cnt + u_cnt, done=p_cnt, in_progress=u_cnt,
                pct=round(p_cnt / (p_cnt + u_cnt) * 100),
                in_progress_pct=100 - round(p_cnt / (p_cnt + u_cnt) * 100),
                summary=f"已推 {p_cnt} · 待推 {u_cnt}",
                meta="有新传图纸未点推送",
            ))
        elif u_cnt > 0:
            unpushed_pkg_cnt += 1
            design_items_out.append(BreakdownItemOut(
                key=k, label=lbl, owner=target_txt, state="warn",
                total=u_cnt, done=0, in_progress=u_cnt, pct=0, in_progress_pct=50,
                summary=f"已传待推送（{u_cnt} 份）",
                meta="下游不可见，请点推送",
            ))
        else:
            design_items_out.append(BreakdownItemOut(
                key=k, label=lbl, owner=target_txt,
                state="na" if opt_pkg else "idle",
                total=0, done=0, pct=0,
                summary="未上传（按需）" if opt_pkg else "未上传",
            ))

    # 3.3 发货资料（说明书 + 铭牌，可选）
    design_out_atts = [
        a for a in order_atts if do and a.biz_id == do.id and a.biz_type == "order_output"
    ]
    has_manual = any(a.kind == "manual" for a in design_out_atts)
    has_nameplate = any(a.kind == "nameplate" for a in design_out_atts)
    ship_doc_done = int(has_manual) + int(has_nameplate)
    design_items_out.append(BreakdownItemOut(
        key="ship_docs", label="发货资料（选填）", owner="→ 物流",
        state="done" if ship_doc_done == 2 else ("ok" if ship_doc_done == 1 else "na"),
        total=2, done=ship_doc_done, pct=ship_doc_done * 50,
        summary=f"已传 {ship_doc_done}/2",
        meta=f"说明书{'✓' if has_manual else '未传'} · 铭牌{'✓' if has_nameplate else '未传'}",
    ))

    if not do:
        des_sec_state, des_sec_pct, des_sec_summary = "idle", 0, "未下设计单"
    elif do.status == "done":
        des_sec_state = "warn" if unpushed_pkg_cnt > 0 else "done"
        des_sec_pct = 100
        des_sec_summary = (
            f"已完成 · 清单 {bom_done}/5 · 图纸 {pushed_pkg_cnt}/5 推"
            + (f"（{unpushed_pkg_cnt} 待推）" if unpushed_pkg_cnt else "")
        )
    else:
        is_wait = do.status in ("pending_assign", "assigned")
        th = thresholds["design_wait" if is_wait else "design"]
        sdt = do.created_at if is_wait else (_parse_ymd_utc(do.start_date) or do.created_at)
        des_sec_state, _ = _eval_state(
            _stay_days(sdt, now_utc), th, None if is_wait else do.due_date, today_cn, deliver_str
        )
        des_sec_pct = round((bom_done + pushed_pkg_cnt) / 10 * 100)
        des_sec_summary = (
            f"清单 {bom_done}/5 · 图纸 {pushed_pkg_cnt}/5 已推"
            + (f" · {unpushed_pkg_cnt} 待推" if unpushed_pkg_cnt else "")
        )

    sec_design = BreakdownSectionOut(
        key="design", label="设计", state=des_sec_state,
        owner=design_owner or "设计部",
        summary=des_sec_summary, pct=des_sec_pct,
        items=design_items_out,
    )

    # ==================== 4. 电工细分（4 步流） ====================
    elec_owner = uid_name.get(eo.worker_id or -1) if eo else None
    elec_items_out: list[BreakdownItemOut] = []
    if not eo:
        sec_electric = BreakdownSectionOut(
            key="electric", label="电工", state="idle", owner="未下单",
            summary="未下电工单", pct=0, items=[],
        )
    else:
        mb_done = bool(eo.mainboard_done_flag or eo.done_date or eo.status == "done")
        wire_done = bool(eo.electric_done_flag or eo.wire_done_date or eo.status == "done")
        circ_atts = [
            a for a in order_atts if a.biz_id == eo.id and a.biz_type == "order_output" and a.kind == "circuit"
        ]
        circ_pushed = any(a.pushed for a in circ_atts)
        circ_unpushed = bool(circ_atts) and not circ_pushed

        elec_items_out.append(BreakdownItemOut(
            key="plist", label="电器采购清单", owner=elec_owner or "电工部",
            state="done" if elec_has_plist else "idle",
            total=1, done=1 if elec_has_plist else 0, pct=100 if elec_has_plist else 0,
            summary="已推送采购" if elec_has_plist else "未上传",
        ))

        if mb_done:
            elec_items_out.append(BreakdownItemOut(
                key="mainboard", label="主板完成", owner=elec_owner or "电工部",
                state="done", total=1, done=1, pct=100,
                summary=f"已完成{(' (' + eo.done_date[5:] + ')') if eo.done_date else ''}",
                due_date=eo.due_date,
            ))
        else:
            e_stay = _stay_days(_parse_ymd_utc(eo.start_date) or eo.created_at, now_utc)
            e_st, e_ov = _eval_state(e_stay, thresholds["electric"], eo.due_date, today_cn, deliver_str)
            elec_items_out.append(BreakdownItemOut(
                key="mainboard", label="主板完成", owner=elec_owner or "待分派",
                state=e_st if eo.status != "pending_assign" else "idle",
                total=1, done=0, in_progress=1 if eo.status == "in_progress" else 0,
                pct=0, in_progress_pct=50 if eo.status == "in_progress" else 0,
                summary=("待分派" if eo.status == "pending_assign" else f"进行中 · {e_stay:.1f}天"),
                meta=(f"预计 {eo.due_date[5:]}" + (" 已超期" if e_ov else "")) if eo.due_date else None,
                days=e_stay, due_date=eo.due_date,
            ))

        if wire_done:
            elec_items_out.append(BreakdownItemOut(
                key="wiring", label="安装调试 / 接线", owner=elec_owner or "电工部",
                state="done", total=1, done=1, pct=100,
                summary=f"已完成{(' (' + eo.wire_done_date[5:] + ')') if eo.wire_done_date else ''}",
            ))
        else:
            elec_items_out.append(BreakdownItemOut(
                key="wiring", label="安装调试 / 接线", owner=elec_owner or "电工部",
                state="ok" if mb_done else "idle",
                total=1, done=0, in_progress=1 if mb_done else 0,
                pct=0, in_progress_pct=50 if mb_done else 0,
                summary="进行中" if mb_done else "待主板完成",
            ))

        elec_items_out.append(BreakdownItemOut(
            key="circuit", label="电路图推送", owner="→ 物流",
            state="done" if circ_pushed else ("warn" if circ_unpushed else ("warn" if wire_done else "idle")),
            total=1, done=1 if circ_pushed else 0, in_progress=1 if circ_unpushed else 0,
            pct=100 if circ_pushed else 0, in_progress_pct=50 if circ_unpushed else 0,
            summary="已推送物流" if circ_pushed else ("已传待推送" if circ_unpushed else ("接线已完，缺电路图" if wire_done else "未上传")),
        ))

        e_done_steps = sum(1 for x in elec_items_out if x.state == "done")
        e_sec_pct = round(e_done_steps / len(elec_items_out) * 100)
        if wire_done:
            e_sec_state = "done"
        else:
            e_stay = _stay_days(_parse_ymd_utc(eo.start_date) or eo.created_at, now_utc)
            e_sec_state, _ = _eval_state(e_stay, thresholds["electric"], eo.due_date, today_cn, deliver_str)
        sec_electric = BreakdownSectionOut(
            key="electric", label="电工", state=e_sec_state,
            owner=elec_owner or "待分派",
            summary=f"已完成 {e_done_steps}/4 步", pct=e_sec_pct,
            items=elec_items_out,
        )

    # ==================== 5. 质检细分（3 步流） ====================
    asm_handed = bool(asm and asm.status == "done" and asm.quality_queued)
    q_done = bool(asm and asm.quality_done_at)
    q_items_out = [
        BreakdownItemOut(
            key="asm_handover", label="装配交接", owner="装配组",
            state="done" if (asm_handed or q_done) else "idle",
            total=1, done=1 if (asm_handed or q_done) else 0,
            pct=100 if (asm_handed or q_done) else 0,
            summary="已交接质检" if (asm_handed or q_done) else "待装配完成",
        ),
        BreakdownItemOut(
            key="quality_report", label="验收单上传", owner="质检部",
            state="done" if qr_count > 0 else ("warn" if (asm_handed and not q_done) else "idle"),
            total=1, done=1 if qr_count > 0 else 0, pct=100 if qr_count > 0 else 0,
            summary=f"已上传（{qr_count} 份）" if qr_count > 0 else "未上传",
        ),
        BreakdownItemOut(
            key="quality_confirm", label="质检确认完成", owner="质检部",
            state=(
                "done" if q_done else (
                    _eval_state(
                        _stay_days(asm.done_at or asm.created_at, now_utc),
                        thresholds["quality"], None, today_cn, deliver_str,
                    )[0] if asm_handed else "idle"
                )
            ),
            total=1, done=1 if q_done else 0, in_progress=1 if (asm_handed and not q_done) else 0,
            pct=100 if q_done else 0, in_progress_pct=50 if (asm_handed and not q_done) else 0,
            summary=(
                f"已通过 ({_ensure_utc(asm.quality_done_at).astimezone(_CN_TZ).strftime('%m-%d')})"
                if q_done and asm and asm.quality_done_at
                else (f"待检 · {_stay_days(asm.done_at or asm.created_at, now_utc):.1f}天" if asm_handed and asm else "待交接")
            ),
        ),
    ]
    q_done_steps = sum(1 for x in q_items_out if x.state == "done")
    q_sec_state = "done" if q_done else (q_items_out[2].state if asm_handed else "idle")
    sec_quality = BreakdownSectionOut(
        key="quality", label="质检", state=q_sec_state, owner="质检部",
        summary=f"已完成 {q_done_steps}/3 步", pct=round(q_done_steps / 3 * 100),
        items=q_items_out,
    )

    # ==================== 6. 发货细分（4 步流，严格脱敏） ====================
    can_ship, gate_missing = _gate(orders)
    need_q_gate = bool(asm and asm.quality_queued and not asm.quality_done_at)
    full_missing = list(gate_missing) + (["质检部"] if need_q_gate else [])
    gate_total = max(1, len({o.dept for o in orders}) + (1 if (asm and asm.quality_queued) else 0))
    gate_done = max(0, gate_total - len(full_missing)) if orders else 0

    pack_st = (sh.packlist_status or "none") if sh else "none"
    has_receiver = bool(sh and (
        (sh.receiver_name or "").strip()
        or (sh.receiver_company or "").strip()
        or (sh.receiver_addr or "").strip()
    ))
    is_shipped = bool(sh and sh.status == "shipped")

    ship_items_out = [
        BreakdownItemOut(
            key="gate", label="发货闸门齐套", owner="各部门",
            state="done" if (can_ship and not need_q_gate) else ("ok" if gate_done > 0 else "idle"),
            total=gate_total, done=gate_done,
            pct=100 if (can_ship and not need_q_gate) else round(gate_done / gate_total * 100),
            summary="全部齐套可发" if (can_ship and not need_q_gate) else f"已齐 {gate_done}/{gate_total}",
            meta=("缺：" + "、".join(full_missing)) if full_missing else None,
        ),
        BreakdownItemOut(
            key="packlist", label="仓库备货清单", owner="仓库",
            state="done" if pack_st == "ready" else ("ok" if pack_st == "requested" else "idle"),
            total=1, done=1 if pack_st == "ready" else 0, in_progress=1 if pack_st == "requested" else 0,
            pct=100 if pack_st == "ready" else 0, in_progress_pct=50 if pack_st == "requested" else 0,
            summary="已备货完成" if pack_st == "ready" else ("待仓库备货" if pack_st == "requested" else "未推送仓库"),
        ),
        BreakdownItemOut(
            key="receiver", label="收货信息", owner="销售/物流",
            state="done" if has_receiver else "idle",
            total=1, done=1 if has_receiver else 0, pct=100 if has_receiver else 0,
            summary="已填写" if has_receiver else "待补全",
        ),
        BreakdownItemOut(
            key="confirm", label="确认发货", owner="物流",
            state="done" if is_shipped else ("ok" if (can_ship and not need_q_gate) else "idle"),
            total=1, done=1 if is_shipped else 0, pct=100 if is_shipped else 0,
            summary="已发货" if is_shipped else ("可安排发货" if (can_ship and not need_q_gate) else "待齐套"),
        ),
    ]
    ship_done_steps = sum(1 for x in ship_items_out if x.state == "done")
    if is_shipped:
        ship_sec_state = "done"
    elif can_ship and not need_q_gate:
        done_dts = [_parse_ymd_utc(o.wire_done_date or o.done_date) for o in orders]
        done_dts = [d for d in done_dts if d]
        if asm and asm.quality_done_at:
            done_dts.append(_ensure_utc(asm.quality_done_at))
        sdt = max(done_dts) if done_dts else (sh.created_at if sh else p.created_at)
        ship_sec_state, _ = _eval_state(_stay_days(sdt, now_utc), thresholds["ship"], deliver_str, today_cn)
    else:
        ship_sec_state = "idle"

    sec_ship = BreakdownSectionOut(
        key="ship", label="发货", state=ship_sec_state, owner="物流",
        summary=f"已完成 {ship_done_steps}/4 步", pct=round(ship_done_steps / 4 * 100),
        items=ship_items_out,
    )

    return PipelineBreakdownOut(
        project_id=p.id,
        code=p.code,
        name=p.name,
        updated_at=now_utc.astimezone(_CN_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        sections=[sec_design, sec_purchase, sec_produce, sec_electric, sec_quality, sec_ship],
    )


@router.get("/{project_id}/breakdown", response_model=PipelineBreakdownOut)
async def get_pipeline_breakdown(
    project_id: int,
    _: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """单台机器各板块细分齐套进度（采购 5 清单 / 生产 3 组 / 设计图纸与BOM / 电工 / 质检 / 发货）。"""
    return await build_pipeline_breakdown(db, project_id)
