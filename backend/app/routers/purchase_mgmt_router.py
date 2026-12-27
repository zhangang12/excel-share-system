"""🆕 采购管理模块：供应商档案 / 采购明细 / 账目一览 / 请款流程 / 汇总报表 / 历史导入"""
from datetime import datetime, timezone, date as _date, datetime as _dt, timedelta as _td
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from collections.abc import Iterable, Sequence
from typing import Optional, List, Dict
from collections import defaultdict
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form
from fastapi.responses import StreamingResponse
import math
import json
from sqlalchemy import and_, select, func, delete, or_, tuple_, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from .. import models, schemas
from ..deps import require_roles, get_current_user
from ..dept_config import BUYER_SHEET_MAP as _BUYER_SHEET_MAP  # 🆕 #324 配置挪到 dept_config（推送路由共用），此处仅改名引用
from ..notify import push_message
from ..utils import write_audit

router = APIRouter(prefix="/api/purchase-mgmt", tags=["采购管理"])

# 🆕 权限统一:tab 可见性由「二级菜单权限」决定,读接口按菜单内全部角色放行(admin/manager 自动)
_PURCHASE_ROLES = ("buyer", "buyer_lead", "finance", "finance_lead", "buyer_standard", "buyer_outsource")
# 🆕 采购员（标准件/外协）也可新增/编辑/删除采购明细与供应商
_WRITE_ROLES = ("buyer", "buyer_lead", "buyer_standard", "buyer_outsource")
# 🆕 采购收货入库：仓库填送货单号/到货日期/后填价格 → 自动入库。
# 收货归仓库（采购只下单、不收货）；admin/manager 由 require_roles 自动放行
_RECEIVE_ROLES = ("warehouse", "warehouse_lead")

# 🆕 R4/A6：采购员按清单分工（沿用采购部项目目录「按人分表」的可见性）。
# 仅限分工表里的采购员各管自己的清单；其他采购员 + 采购主管 + admin/manager 不受限（看全部）。
# 🆕 #324：映射本体挪到 dept_config.BUYER_SHEET_MAP（设计部推送按域路由共用），上方 import 别名引用。


def _allowed_sheet_keys(user: Optional[models.User]) -> Optional[set[str]]:
    """该采购员可下单的清单集合；None = 不限制（看全部清单）。"""
    if not user:
        return None
    return _BUYER_SHEET_MAP.get((user.username or "").lower())


def _uname(u: Optional[models.User]) -> Optional[str]:
    return (u.full_name or u.username) if u else None


def _buyer_restricted(current: models.User) -> bool:
    """下单采购员(buyer 家族)只看自己下的单——判定依据只是"是不是采购下单角色"，
    与是否**兼任** finance / logistics / sales 无关（兼任财务不解除采购的行级隔离；
    这是反复出问题的坑：王芹=buyer/finance/logistics 曾因带 finance 而被判为看全部）。
    只有 采购主管 / admin / manager 看全部；纯 finance(不带 buyer)不受此限、可看全部对账。"""
    return current.has_role("buyer", "buyer_standard", "buyer_outsource") and not current.has_role(
        "buyer_lead", "admin", "manager"
    )


# ==================== 供应商 ====================

@router.get("/suppliers", response_model=List[schemas.SupplierOut])
async def list_suppliers(
    category: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    owned_only: bool = Query(False),
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(models.Supplier).order_by(models.Supplier.name)
    if category:
        stmt = stmt.where(models.Supplier.category == category)
    if status:
        stmt = stmt.where(models.Supplier.status == status)
    # 需求六(收紧)：采购员**只看自己新增的供应商**(created_by==本人)——别人建的、历史无归属(NULL)的
    #   都对采购员隐藏;管理层/采购主管看全部。下单选供应商 与 采购明细筛选下拉 口径一致(owned_only 不再区分)。
    #   注：老无归属供应商仅管理层可见;若采购员要用,需管理层把它归属给该采购员或该采购员重新新增。
    if _buyer_restricted(current):
        stmt = stmt.where(models.Supplier.created_by == current.id)
    if q:
        from sqlalchemy import or_
        stmt = stmt.where(
            or_(
                models.Supplier.name.ilike(f"%{q}%"),
                models.Supplier.code.ilike(f"%{q}%"),
                models.Supplier.contact.ilike(f"%{q}%"),
            )
        )
    r = await db.execute(stmt)
    sups = r.scalars().all()
    names = await _uid_name_map(db, [s.created_by for s in sups if s.created_by])
    accts = await _accounts_map(db, [s.id for s in sups])   # 🆕 #426 一次查完，别逐个供应商查
    return [_sup_out(s, names.get(s.created_by), accts.get(s.id)) for s in sups]


async def _uid_name_map(db: AsyncSession, uids: list) -> dict:
    ids = {u for u in uids if u}
    if not ids:
        return {}
    r = await db.execute(select(models.User).where(models.User.id.in_(ids)))
    return {u.id: _uname(u) for u in r.scalars().all()}


def _sup_out(s: models.Supplier, creator_name: Optional[str] = None,
             accounts: Optional[list] = None) -> schemas.SupplierOut:
    return schemas.SupplierOut(
        id=s.id, name=s.name, code=s.code, category=s.category,
        contact=s.contact, phone=s.phone, address=s.address,
        tax_no=s.tax_no, bank_name=s.bank_name, bank_account=s.bank_account,
        settlement_type=s.settlement_type, credit_days=s.credit_days,
        status=s.status, notes=s.notes,
        created_by=s.created_by, created_by_name=creator_name,
        created_at=s.created_at,
        bank_accounts=[schemas.SupplierBankAccountOut(
            id=a.id, bank_name=a.bank_name, bank_account=a.bank_account,
            is_default=bool(a.is_default), notes=a.notes) for a in (accounts or [])],
    )


# ==================== 🆕 反馈#426 供应商多个收款账号 ====================
# 一家供应商可以有多个收款账号，其中一个是默认。Supplier.bank_name/bank_account 两列保留为「默认账号镜像」
# （老客户端、导入、AI 请款卡片还在读写它们）。**所有写入口都走下面三个函数**，保证镜像和表永远一致。

async def _accounts_map(db: AsyncSession, sids: list) -> dict:
    """{supplier_id: [账号…]}，默认账号排第一，其余按 sort_order/id。"""
    out: dict = defaultdict(list)
    ids = [i for i in set(sids) if i]
    if not ids:
        return out
    rows = (await db.execute(select(models.SupplierBankAccount)
                             .where(models.SupplierBankAccount.supplier_id.in_(ids))
                             .order_by(models.SupplierBankAccount.is_default.desc(),
                                       models.SupplierBankAccount.sort_order,
                                       models.SupplierBankAccount.id))).scalars().all()
    for a in rows:
        out[a.supplier_id].append(a)
    return out


def _acct_sig(accounts: list) -> list:
    """账号内容签名（排序后），用来判断「收款信息有没有被改」。"""
    return sorted(((a.bank_name or "").strip(), (a.bank_account or "").strip(), bool(a.is_default))
                  for a in accounts)


async def _assert_accounts_not_in_flight(db: AsyncSession, account_ids: list) -> None:
    """在途（待审/已批待付）请款单指定了的账号不能删——删了出纳就不知道该打哪个账号。"""
    if not account_ids:
        return
    hit = (await db.execute(select(func.count(models.PaymentRequest.id)).where(
        models.PaymentRequest.bank_account_id.in_(account_ids),
        models.PaymentRequest.status.in_(("pending", "approved"))))).scalar() or 0
    if hit:
        raise HTTPException(400, f"要删除的收款账号还有 {hit} 张在途请款单指定着，请等付款完成或先处理这些请款单")


async def _save_bank_accounts(db: AsyncSession, s: models.Supplier, rows: list) -> bool:
    """整表保存供应商收款账号（前端提交完整列表）：有 id 改、无 id 增、列表里没有的删。
    规则：账号不能重复；最多一个默认，一个都没勾时第一个为默认；删除前查在途请款单。
    保存后把默认账号镜像回 Supplier.bank_name/bank_account。返回收款信息是否有变化。"""
    existing = (await _accounts_map(db, [s.id])).get(s.id, [])
    before = _acct_sig(existing)
    by_id = {a.id: a for a in existing}
    cleaned = []
    seen = set()
    for r in rows:
        acct = (r.bank_account or "").strip().replace(" ", "")
        if not acct:
            continue
        if acct in seen:
            raise HTTPException(400, f"收款账号 {acct} 填了两次")
        seen.add(acct)
        if r.id is not None and r.id not in by_id:
            raise HTTPException(400, "收款账号不属于该供应商，请刷新后重试")
        cleaned.append((r, acct))
    defaults = [r for r, _ in cleaned if r.is_default]
    if len(defaults) > 1:
        raise HTTPException(400, "只能设一个默认收款账号")
    keep_ids = {r.id for r, _ in cleaned if r.id is not None}
    to_delete = [a for a in existing if a.id not in keep_ids]
    await _assert_accounts_not_in_flight(db, [a.id for a in to_delete])
    for a in to_delete:
        await db.delete(a)
    default_obj = None
    for idx, (r, acct) in enumerate(cleaned):
        is_def = r.is_default or (not defaults and idx == 0)
        if r.id is not None:
            a = by_id[r.id]
        else:
            a = models.SupplierBankAccount(supplier_id=s.id)
            db.add(a)
        a.bank_name = (r.bank_name or "").strip() or None
        a.bank_account = acct
        a.is_default = bool(is_def)
        a.notes = (r.notes or "").strip() or None
        a.sort_order = idx
        if is_def:
            default_obj = a
    s.bank_name = default_obj.bank_name if default_obj else None
    s.bank_account = default_obj.bank_account if default_obj else None
    await db.flush()
    after = _acct_sig((await _accounts_map(db, [s.id])).get(s.id, []))
    return before != after


async def _legacy_set_default_account(db: AsyncSession, s: models.Supplier,
                                      bank_name: Optional[str], bank_account: Optional[str],
                                      allow_clear: bool = True) -> bool:
    """老入口（老客户端编辑、Excel 导入）只认一对 bank_name/bank_account：把它当「默认账号」来维护，
    其它账号不动。返回收款信息是否有变化。"""
    accts = (await _accounts_map(db, [s.id])).get(s.id, [])
    default = next((a for a in accts if a.is_default), None)
    acct = (bank_account or "").strip().replace(" ", "")
    name = (bank_name or "").strip() or None
    if not acct:
        if default is None or not allow_clear:
            return False
        rows = [schemas.SupplierBankAccountIn(id=a.id, bank_name=a.bank_name, bank_account=a.bank_account,
                                              is_default=False, notes=a.notes)
                for a in accts if a.id != default.id]
        return await _save_bank_accounts(db, s, rows)
    rows = []
    replaced = False
    for a in accts:
        if a.is_default:
            rows.append(schemas.SupplierBankAccountIn(id=a.id, bank_name=name, bank_account=acct,
                                                      is_default=True, notes=a.notes))
            replaced = True
        elif a.bank_account != acct:
            rows.append(schemas.SupplierBankAccountIn(id=a.id, bank_name=a.bank_name, bank_account=a.bank_account,
                                                      is_default=False, notes=a.notes))
    if not replaced:
        rows.insert(0, schemas.SupplierBankAccountIn(bank_name=name, bank_account=acct, is_default=True))
    return await _save_bank_accounts(db, s, rows)


async def _resolve_pr_account(db: AsyncSession, pr: models.PaymentRequest,
                              accounts: Optional[list] = None, use_snapshot: bool = True) -> dict:
    """请款单这次要打的账号：已付款 → 付款时快照；否则 → 指定的账号（被删了就退回默认）→ 默认账号 → 供应商列。
    use_snapshot=False 给付款接口用：它正要生成快照，得解析「现在该打哪个」。"""
    if accounts is None:
        accounts = (await _accounts_map(db, [pr.supplier_id])).get(pr.supplier_id, [])
    count = len(accounts)
    if use_snapshot and pr.status == "paid" and pr.paid_bank_account:
        match = next((a for a in accounts if a.bank_account == pr.paid_bank_account), None)
        return {"bank_name": pr.paid_bank_name, "bank_account": pr.paid_bank_account,
                "id": pr.bank_account_id, "note": match.notes if match else None,
                "is_default": bool(match.is_default) if match else True, "count": count}
    chosen = next((a for a in accounts if pr.bank_account_id and a.id == pr.bank_account_id), None)
    chosen = chosen or next((a for a in accounts if a.is_default), None)
    if chosen:
        return {"bank_name": chosen.bank_name, "bank_account": chosen.bank_account, "id": chosen.id,
                "note": chosen.notes, "is_default": bool(chosen.is_default), "count": count}
    sup = pr.supplier
    return {"bank_name": sup.bank_name if sup else None, "bank_account": sup.bank_account if sup else None,
            "id": None, "note": None, "is_default": True, "count": count}


async def _check_supplier_code_unique(db: AsyncSession, code: Optional[str],
                                      exclude_id: Optional[int] = None) -> None:
    """🆕 反馈#274：供应商编码全表唯一（非空才校验；大小写不敏感；编辑时排除自身）。"""
    code = (code or "").strip()
    if not code:
        return
    stmt = select(models.Supplier.id).where(func.lower(models.Supplier.code) == code.lower())
    if exclude_id is not None:
        stmt = stmt.where(models.Supplier.id != exclude_id)
    if (await db.execute(stmt)).first():
        raise HTTPException(400, "供应商编码已存在")


@router.post("/suppliers", response_model=schemas.SupplierOut)
async def create_supplier(
    body: schemas.SupplierCreate,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    data = body.model_dump(exclude={"bank_accounts"})
    if data.get("code"):
        data["code"] = data["code"].strip() or None   # 🆕 反馈#274：入库前去空格，堵住「GYS-003 」式尾空格绕过
    s = models.Supplier(**data, created_by=current.id)  # 🆕 需求五：记录建档采购员
    await _check_supplier_code_unique(db, s.code)   # 🆕 反馈#274：编码唯一
    db.add(s)
    await db.flush()
    # 🆕 #426：新客户端传账号列表；老客户端只传一对 bank_name/bank_account → 建成默认账号
    if body.bank_accounts is not None:
        await _save_bank_accounts(db, s, body.bank_accounts)
    else:
        await _legacy_set_default_account(db, s, body.bank_name, body.bank_account, allow_clear=False)
    await db.commit()
    await db.refresh(s)
    return _sup_out(s, _uname(current), (await _accounts_map(db, [s.id])).get(s.id))


@router.put("/suppliers/{sid}", response_model=schemas.SupplierOut)
async def update_supplier(
    sid: int,
    body: schemas.SupplierUpdate,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    r = await db.execute(select(models.Supplier).where(models.Supplier.id == sid))
    s = r.scalar_one_or_none()
    if not s:
        raise HTTPException(404, "供应商不存在")
    updates = body.model_dump(exclude_unset=True)
    acct_rows = body.bank_accounts if "bank_accounts" in updates else None
    updates.pop("bank_accounts", None)
    if "code" in updates and updates["code"] is not None:
        updates["code"] = updates["code"].strip() or None   # 🆕 反馈#274：入库前去空格
    if "code" in updates and (updates["code"] or "") != (s.code or "").strip():
        await _check_supplier_code_unique(db, updates["code"], exclude_id=sid)   # 🆕 反馈#274
    # 🆕 收款账号改动单独留痕：请款审批卡要据此提示「账号 N 天前变更过」。
    #   收款信息被改是付款诈骗最常见的入口，改了谁都不知道等于没有内控。
    #   只记「改了、谁改的、什么时候」，不记账号明文——审计表不是存放收款账号的地方。
    # 🆕 #426：账号改走 _save_bank_accounts（新客户端传整表）或 _legacy_set_default_account（老客户端只传一对）
    legacy_bank = {k: updates.pop(k) for k in ("bank_name", "bank_account") if k in updates}
    for k, v in updates.items():
        setattr(s, k, v)
    if acct_rows is not None:
        bank_changed = await _save_bank_accounts(db, s, acct_rows)
    elif legacy_bank:
        bank_changed = await _legacy_set_default_account(
            db, s, legacy_bank.get("bank_name", s.bank_name), legacy_bank.get("bank_account", s.bank_account))
    else:
        bank_changed = False
    n_accts = len((await _accounts_map(db, [s.id])).get(s.id, []))
    await db.commit()
    await db.refresh(s)
    if bank_changed:
        await write_audit(db, user=current, action="update_supplier_bank",
                          target_type="supplier", target_id=sid,
                          detail=f"{s.name}：修改了收款账号（共 {n_accts} 个，默认尾号 {(s.bank_account or '')[-4:] or '—'}）")
    names = await _uid_name_map(db, [s.created_by])
    return _sup_out(s, names.get(s.created_by), (await _accounts_map(db, [s.id])).get(s.id))


@router.put("/suppliers/{sid}/toggle")
async def toggle_supplier(
    sid: int,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    r = await db.execute(select(models.Supplier).where(models.Supplier.id == sid))
    s = r.scalar_one_or_none()
    if not s:
        raise HTTPException(404, "供应商不存在")
    s.status = "inactive" if s.status == "active" else "active"
    await db.commit()
    return {"status": s.status}


@router.delete("/suppliers/{sid}")
async def delete_supplier(
    sid: int,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """删除供应商：仅当该供应商没有任何采购明细/请款记录时可硬删除（保护账务历史）。
    有交易记录的供应商请改用「停用」。"""
    r = await db.execute(select(models.Supplier).where(models.Supplier.id == sid))
    s = r.scalar_one_or_none()
    if not s:
        raise HTTPException(404, "供应商不存在")
    cnt_items = await db.scalar(
        select(func.count()).select_from(models.PurchaseItem).where(
            models.PurchaseItem.supplier_id == sid))
    if cnt_items:
        raise HTTPException(400, f"该供应商已有 {cnt_items} 条采购明细，不能删除；如不再使用请「停用」。")
    cnt_pr = await db.scalar(
        select(func.count()).select_from(models.PaymentRequest).where(
            models.PaymentRequest.supplier_id == sid))
    if cnt_pr:
        raise HTTPException(400, f"该供应商已有 {cnt_pr} 条请款记录，不能删除；如不再使用请「停用」。")
    # 无交易记录：连带清理期初余额后硬删除
    await db.execute(delete(models.SupplierOpeningBalance).where(
        models.SupplierOpeningBalance.supplier_id == sid))
    # 🆕 #426 显式删收款账号（不依赖 DB 级联——SQLite 默认不强制外键）
    await db.execute(delete(models.SupplierBankAccount).where(
        models.SupplierBankAccount.supplier_id == sid))
    await db.delete(s)
    await db.commit()
    return {"message": "供应商已删除"}


@router.post("/suppliers/{sid}/opening-balance", response_model=schemas.SupplierOpeningBalanceOut)
async def set_opening_balance(
    sid: int,
    body: schemas.SupplierOpeningBalanceIn,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    r = await db.execute(
        select(models.SupplierOpeningBalance).where(
            models.SupplierOpeningBalance.supplier_id == sid
        )
    )
    ob = r.scalar_one_or_none()
    if ob:
        ob.balance_date = body.balance_date
        ob.outstanding_amount = body.outstanding_amount
        ob.notes = body.notes
    else:
        ob = models.SupplierOpeningBalance(
            supplier_id=sid,
            balance_date=body.balance_date,
            outstanding_amount=body.outstanding_amount,
            notes=body.notes,
        )
        db.add(ob)
    await db.commit()
    await db.refresh(ob)
    return schemas.SupplierOpeningBalanceOut(
        id=ob.id, supplier_id=ob.supplier_id,
        balance_date=ob.balance_date,
        outstanding_amount=ob.outstanding_amount,
        notes=ob.notes,
    )


@router.get("/suppliers/{sid}/opening-balance", response_model=Optional[schemas.SupplierOpeningBalanceOut])
async def get_opening_balance(
    sid: int,
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    # 越权修复：受限采购员只能查看自己可见供应商(本人建 或 遗留共享)的期初欠款，
    # 不能凭 sid 直取他人供应商的期初金额（/suppliers 列表本按 created_by 过滤，这里补上同样边界）。
    if _buyer_restricted(current):
        sup_r = await db.execute(select(models.Supplier.created_by).where(models.Supplier.id == sid))
        creator = sup_r.scalar_one_or_none()
        if creator not in (None, current.id):
            raise HTTPException(403, "无权查看该供应商期初欠款")
    r = await db.execute(
        select(models.SupplierOpeningBalance).where(
            models.SupplierOpeningBalance.supplier_id == sid
        )
    )
    ob = r.scalar_one_or_none()
    if not ob:
        return None
    return schemas.SupplierOpeningBalanceOut(
        id=ob.id, supplier_id=ob.supplier_id,
        balance_date=ob.balance_date,
        outstanding_amount=ob.outstanding_amount,
        notes=ob.notes,
    )


# ==================== 采购明细 ====================

def _apply_sheet_type_filter(stmt, sheet_type: Optional[str]):
    """🆕 ④ 采购明细按清单类型过滤：source_sheet_id 的来源表名匹配该类型；'loose'=散单(无来源)。"""
    if not sheet_type:
        return stmt
    if sheet_type == "loose":
        return stmt.where(models.PurchaseItem.source_sheet_id.is_(None))
    conf = _PURCHASABLE_SHEETS.get(sheet_type)
    if not conf:
        return stmt
    sub = select(models.Datasheet.id).where(models.Datasheet.name == conf[0])
    return stmt.where(models.PurchaseItem.source_sheet_id.in_(sub))


def _apply_item_keyword(stmt, keyword: Optional[str]):
    """🆕 #336 物料关键字：查历史采购价（"上次这东西多少钱"/跟新供应商报价对比）。

    空格分词后逐词 AND —— 规格写法不统一（同一个 6016 轴承有的填 `6016.0`，
    有的填 `GB／T276-94深沟球轴承6016-2R`），整串 LIKE 命中率太低；
    拆成「轴承 6016」两词各自匹配名称/规格/品牌/单号任一列，两种写法都能查出来。
    """
    for w in (keyword or "").split():
        like = f"%{w}%"
        stmt = stmt.where(or_(
            models.PurchaseItem.item_name.ilike(like),
            models.PurchaseItem.spec.ilike(like),
            models.PurchaseItem.brand.ilike(like),
            models.PurchaseItem.po_no.ilike(like),
        ))
    return stmt


# 注意：summary 路由须在 /{iid} 之前，避免 "summary" 被解析为 id 参数
@router.get("/items/summary", response_model=schemas.PurchaseItemSummary)
async def items_summary(
    supplier_id: Optional[int] = Query(None),
    project_code: Optional[str] = Query(None),
    month: Optional[str] = Query(None),
    invoice_status: Optional[str] = Query(None),
    sheet_type: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),   # 🆕 #336 物料关键字（与 /items 同口径）
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    stmt = _apply_item_keyword(select(models.PurchaseItem), keyword)
    if _buyer_restricted(current):
        stmt = stmt.where(models.PurchaseItem.buyer_id == current.id)
    if supplier_id:
        stmt = stmt.where(models.PurchaseItem.supplier_id == supplier_id)
    if project_code:
        stmt = stmt.where(models.PurchaseItem.project_code.ilike(f"%{project_code}%"))
    if month:
        stmt = stmt.where(models.PurchaseItem.delivery_date.startswith(month))
    if invoice_status:
        # 用户要求「对账状态去掉已开票」：已开票并入已对账 → 筛选「已对账」也含存量「已开票」
        if invoice_status == "已对账":
            stmt = stmt.where(models.PurchaseItem.invoice_status.in_(["已对账", "已开票"]))
        else:
            stmt = stmt.where(models.PurchaseItem.invoice_status == invoice_status)
    stmt = _apply_sheet_type_filter(stmt, sheet_type)
    r = await db.execute(stmt)
    items = r.scalars().all()
    received = sum(i.received_amount or 0 for i in items)
    invoiced = sum(i.invoice_amount or 0 for i in items)
    paid = sum(i.paid_amount or 0 for i in items)
    # 🆕 应付口径（2026-09-09）：欠款/待开票只算**已到货**的明细（到货才算应付）；收货/已付合计仍是当前列表的总数
    arrived = [i for i in items if i.arrival_date]
    recv_ap = sum(i.received_amount or 0 for i in arrived)
    return schemas.PurchaseItemSummary(
        received_total=round(received, 2),
        uninvoiced=round(max(recv_ap - sum(i.invoice_amount or 0 for i in arrived), 0), 2),
        paid_total=round(paid, 2),
        outstanding=round(max(recv_ap - sum(i.paid_amount or 0 for i in arrived), 0), 2),
        count=len(items),
    )


@router.get("/items", response_model=List[schemas.PurchaseItemOut])
async def list_items(
    supplier_id: Optional[int] = Query(None),
    project_code: Optional[str] = Query(None),
    month: Optional[str] = Query(None),
    invoice_status: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    sheet_type: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),   # 🆕 #336 物料关键字（名称/规格/品牌/单号）
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=10, le=500),
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """采购明细（服务端分页：总条数用 /items/summary 的 count，随筛选联动）。"""
    stmt = _apply_item_keyword(select(models.PurchaseItem), keyword).order_by(
        models.PurchaseItem.delivery_date.desc(),
        models.PurchaseItem.id.desc(),
    )
    if _buyer_restricted(current):
        stmt = stmt.where(models.PurchaseItem.buyer_id == current.id)
    if supplier_id:
        stmt = stmt.where(models.PurchaseItem.supplier_id == supplier_id)
    if project_code:
        stmt = stmt.where(models.PurchaseItem.project_code.ilike(f"%{project_code}%"))
    if month:
        stmt = stmt.where(models.PurchaseItem.delivery_date.startswith(month))
    if invoice_status:
        # 用户要求「对账状态去掉已开票」：已开票并入已对账 → 筛选「已对账」也含存量「已开票」
        if invoice_status == "已对账":
            stmt = stmt.where(models.PurchaseItem.invoice_status.in_(["已对账", "已开票"]))
        else:
            stmt = stmt.where(models.PurchaseItem.invoice_status == invoice_status)
    stmt = _apply_sheet_type_filter(stmt, sheet_type)
    if category:
        # 🆕 按供应商分类筛选（明细本身无分类，取供应商分类）
        stmt = stmt.where(models.PurchaseItem.supplier_id.in_(
            select(models.Supplier.id).where(models.Supplier.category == category)))
    r = await db.execute(stmt.limit(page_size).offset((page - 1) * page_size))
    return await _attach_pay_status(db, [_item_out(i) for i in r.scalars().all()])


@router.get("/orders/{po_no}", response_model=List[schemas.PurchaseItemOut])
async def get_order(
    po_no: str,
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """按采购单号取整单明细（补打印采购单用）。"""
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.po_no == po_no)
                         .order_by(models.PurchaseItem.id))
    rows = list(r.scalars().all())
    # 🆕 #146 需求五：受限采购员只看自己建的采购单明细
    if _buyer_restricted(current):
        rows = [x for x in rows if x.buyer_id == current.id]
    if not rows:
        raise HTTPException(404, "采购单不存在")
    grades = await _order_material_grades(db, rows)
    outs = [_item_out(row) for row in rows]
    for out in outs:
        out.material_grade = grades[out.id]
    return await _attach_pay_status(db, outs)


# ==================== 🆕 采购单 PDF（服务端直出，替代浏览器弹窗打印） ====================
_PO_COMPANY = "同辉智能装备（无锡）有限公司"
_PREPAY_METHODS = ("现金预付", "对公预付")


def _po_pay_label(method: Optional[str], ratio: Optional[float]) -> str:
    if not method:
        return ""
    if method in _PREPAY_METHODS and ratio is not None:
        return f"{method}（预付{ratio:g}%）"
    return method


def _render_po_pdf(
    po_no: str, supplier_name: str, rows: list[models.PurchaseItem], grades: dict[int, Optional[str]],
) -> bytes:
    """用 reportlab 把整单渲染成 A4 PDF（内置 STSong-Light CID 字体，中文无需外部字体文件）。
    版式对齐原打印模板：抬头(需/供方/日期/付款方式/单号) + 明细表 + 合计 + 签字栏。"""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    FONT = "STSong-Light"
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("po_h1", parent=styles["Title"], fontName=FONT, fontSize=20,
                        alignment=TA_CENTER, spaceAfter=10)
    cell = ParagraphStyle("po_cell", parent=styles["Normal"], fontName=FONT, fontSize=8, leading=11)

    def P(t):
        value = "" if t is None else str(t)
        escaped = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        # 图纸名称和规格之间的中点在部分中文 PDF 字体中缺字。
        return Paragraph(escaped.replace("·", '<font name="Helvetica">·</font>'), cell)

    first = rows[0]
    pay = _po_pay_label(first.payment_method, first.prepay_ratio)
    meta = [
        [P("需方"), P(_PO_COMPANY), P("下单日期"), P(first.delivery_date or "")],
        [P("供方"), P(supplier_name), P("付款方式"), P(pay)],
        [P("采购单号"), P(po_no), "", ""],
    ]
    meta_tbl = Table(meta, colWidths=[22 * mm, 60 * mm, 22 * mm, 60 * mm])
    meta_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
        ("SPAN", (1, 2), (3, 2)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f2f2f2")),
        ("BACKGROUND", (2, 0), (2, 1), colors.HexColor("#f2f2f2")),
    ]))

    show_material = any(grades.values())
    header = ["序号", "订单编号", "名称", "规格型号"]
    if show_material:
        header.append("材质")
    qty_col = len(header)
    header += ["数量", "单价", "合计金额", "备注"]
    amount_col = qty_col + 2
    data = [[P(h) for h in header]]
    total = 0.0
    for i, x in enumerate(rows, 1):
        amt = x.received_amount if x.received_amount is not None else ((x.qty or 0) * (x.unit_price or 0))
        total += amt or 0
        # 🆕 成套：数量显示「N 套」，单价即套单价
        qty_txt = "" if x.qty is None else (f"{x.qty:g} 套" if getattr(x, "is_kit", False) else f"{x.qty:g}")
        cells = [P(i), P(x.project_code or ""), P(x.item_name or ""), P(x.spec or "")]
        if show_material:
            cells.append(P(grades[x.id]))
        cells.extend([
            P(qty_txt),
            P("" if x.unit_price is None else f"{x.unit_price:g}"),
            P("" if amt is None else f"{amt:,.2f}"), P(x.notes or ""),
        ])
        data.append(cells)
    data.append([P("合计"), *([""] * (amount_col - 1)), P(f"￥{total:,.2f}"), ""])
    widths = [10, 23, 30, 29, 17, 12, 16, 23, 18] if show_material else [10, 24, 34, 30, 13, 18, 24, 25]
    col_w = [width * mm for width in widths]
    items_tbl = Table(data, colWidths=col_w, repeatRows=1)
    items_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8f5ee")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("SPAN", (0, -1), (amount_col - 1, -1)),
        ("ALIGN", (qty_col, 1), (amount_col, -1), "RIGHT"),
    ]))

    # 🆕 成套：把各成套行的「套内零件清单」附在明细表下方，供供应商核对
    kit_flow = []
    kb = ParagraphStyle("po_kit", parent=cell, fontName=FONT, fontSize=9, spaceBefore=4, spaceAfter=2)
    for x in rows:
        if not getattr(x, "is_kit", False):
            continue
        parts = x.kit_parts or []
        if not parts:
            continue
        kit_flow.append(Spacer(1, 5 * mm))
        kit_flow.append(Paragraph(f"套内零件清单（{x.item_name or ''}，每套）", kb))
        pdata = [[P("序号"), P("名称"), P("规格型号"), P("每套数量")]]
        for j, p in enumerate(parts, 1):
            pq = p.get("qty")
            pdata.append([P(j), P(p.get("name") or ""), P(p.get("spec") or ""),
                          P("" if pq in (None, "") else f"{pq:g}")])
        ptbl = Table(pdata, colWidths=[12 * mm, 60 * mm, 60 * mm, 24 * mm], repeatRows=1)
        ptbl.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#888888")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef3f8")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (3, 1), (3, -1), "RIGHT"),
        ]))
        kit_flow.append(ptbl)

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=16 * mm, bottomMargin=16 * mm,
                            leftMargin=16 * mm, rightMargin=16 * mm, title=f"采购单 {po_no}")
    doc.build([
        Paragraph("采购单", h1), meta_tbl, Spacer(1, 6 * mm), items_tbl, *kit_flow,
        Spacer(1, 16 * mm),
        Paragraph("采购（签字）：____________　　　　　供方（盖章）：____________", cell),
    ])
    return buf.getvalue()


def _render_preq_pdf(pr: models.PurchaseRequest, requester_name: str, buyer_name: str) -> bytes:
    """🆕 反馈#232：把采购申请渲染成正式「采购申请单」A4 PDF(可查看/打印)。
    抬头(申请编号/申请人/申请日期/指定采购员/备注) + 物料明细表。"""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    FONT = "STSong-Light"
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("pr_h1", parent=styles["Title"], fontName=FONT, fontSize=20,
                        alignment=TA_CENTER, spaceAfter=10)
    cell = ParagraphStyle("pr_cell", parent=styles["Normal"], fontName=FONT, fontSize=8, leading=11)

    def P(t):
        return Paragraph(("" if t is None else str(t)).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"), cell)

    no = f"SQ{pr.id:05d}"
    created = pr.created_at.strftime("%Y-%m-%d") if pr.created_at else ""
    meta = [
        [P("申请编号"), P(no), P("申请日期"), P(created)],
        [P("申请人"), P(requester_name or ""), P("指定采购员"), P(buyer_name or "（未指定）")],
        # 🆕 #401 需求时间也要印在纸上——打印出来给供应商/领导看的那份不能少这一项
        [P("需求时间"), P(pr.need_date or "（未填）"), "", ""],
        [P("备注"), P(pr.notes or ""), "", ""],
    ]
    meta_tbl = Table(meta, colWidths=[22 * mm, 60 * mm, 24 * mm, 58 * mm])
    meta_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
        # ⚠️ 加了「需求时间」行之后，备注从第 2 行挪到第 3 行——两行都要 SPAN，
        #    漏一个的话表格会多出两个空格子，打出来是歪的
        ("SPAN", (1, 2), (3, 2)),
        ("SPAN", (1, 3), (3, 3)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f2f2f2")),
        ("BACKGROUND", (2, 0), (2, 1), colors.HexColor("#f2f2f2")),
    ]))

    header = ["序号", "名称", "规格型号", "数量", "项目编号", "备注"]
    data = [[P(h) for h in header]]
    for i, l in enumerate(pr.lines, 1):
        data.append([P(i), P(l.item_name or ""), P(l.spec or ""),
                     P("" if l.qty is None else f"{l.qty:g}"), P(l.project_code or ""), P(l.notes or "")])
    col_w = [12 * mm, 44 * mm, 40 * mm, 16 * mm, 26 * mm, 30 * mm]
    items_tbl = Table(data, colWidths=col_w, repeatRows=1)
    items_tbl.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8f5ee")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=16 * mm, bottomMargin=16 * mm,
                            leftMargin=16 * mm, rightMargin=16 * mm, title=f"采购申请单 {no}")
    doc.build([
        Paragraph("采购申请单", h1), meta_tbl, Spacer(1, 6 * mm), items_tbl,
        Spacer(1, 16 * mm),
        Paragraph("申请（签字）：____________　　　　　采购（签字）：____________", cell),
    ])
    return buf.getvalue()


@router.get("/orders/{po_no}/pdf")
async def download_order_pdf(
    po_no: str,
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES, "warehouse", "warehouse_lead")),
    db: AsyncSession = Depends(get_db),
):
    """🆕 采购单直接下载 PDF：服务端渲染返回真正的 PDF 文件，替代原来靠浏览器
    弹窗 + window.print 的方式（移动端/微信浏览器经常无响应）。
    🆕 反馈#234/#235：仓库(采购收货)也可查看/打印采购单,故放开 warehouse 角色。"""
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.po_no == po_no)
                         .order_by(models.PurchaseItem.id))
    rows = list(r.scalars().all())
    # 🆕 #146 需求五：受限采购员只能下载自己建的采购单
    if _buyer_restricted(current):
        rows = [x for x in rows if x.buyer_id == current.id]
    return await _order_pdf_response(db, po_no, rows)


@router.get("/receiving/orders/{po_no:path}/pdf")
async def receiving_order_pdf(
    po_no: str, supplier_id: int,
    current: models.User = Depends(require_roles(*_RECEIVE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """收货单上查看正式采购单，包含同一供应商同一单号的待收、已收明细。"""
    item = models.PurchaseItem
    rows = (await db.scalars(select(item).where(
        item.po_no == po_no, item.supplier_id == supplier_id,
    ).order_by(item.id))).all()
    return await _order_pdf_response(db, po_no, rows)


async def _order_pdf_response(db: AsyncSession, po_no: str, rows: Sequence[models.PurchaseItem]):
    if not rows:
        raise HTTPException(404, "采购单不存在")
    # 保留旧采购打印接口处理历史跨供应商重号的规则。
    sid0 = rows[0].supplier_id
    rows = [row for row in rows if row.supplier_id == sid0]
    sup = rows[0].supplier
    grades = await _order_material_grades(db, rows)
    pdf_bytes = _render_po_pdf(po_no, sup.name if sup else "", rows, grades)
    fname = quote(f"采购单_{po_no}.pdf")
    return StreamingResponse(BytesIO(pdf_bytes), media_type="application/pdf",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"})


async def _attach_pay_status(db: AsyncSession, outs: list) -> list:
    """按 已付金额 + 关联请款单状态 计算每条采购明细的付款状态（B1=a：记录付款才算已付）。
    优先级：已付款 > 部分付款 > 已批待付 > 已请款 > 未付款。
    🆕 反馈#277：顺带挂最近一张已付款请款单的付款凭证（财务回执），申请人/采购在明细行可直接下载。"""
    if not outs:
        return outs
    ids = [o.id for o in outs]
    # 每条明细关联到的请款单状态集合
    r = await db.execute(
        select(models.PaymentRequestItem.item_id, models.PaymentRequest.status)
        .join(models.PaymentRequest, models.PaymentRequestItem.request_id == models.PaymentRequest.id)
        .where(models.PaymentRequestItem.item_id.in_(ids))
    )
    pr_by_item: dict[int, set] = {}
    for item_id, st in r.all():
        pr_by_item.setdefault(item_id, set()).add(st)
    # 🆕 反馈#277：每条明细 ← 已付款请款单的付款凭证（同一明细可能被多张已付请款单覆盖，取最新一张带凭证的）
    vr = await db.execute(
        select(models.PaymentRequestItem.item_id,
               models.PaymentRequest.pay_voucher_file_id,
               models.Attachment.name)
        .join(models.PaymentRequest, models.PaymentRequestItem.request_id == models.PaymentRequest.id)
        .join(models.Attachment, models.Attachment.id == models.PaymentRequest.pay_voucher_file_id)
        .where(models.PaymentRequestItem.item_id.in_(ids),
               models.PaymentRequest.status == "paid",
               models.PaymentRequest.pay_voucher_file_id.isnot(None))
        .order_by(models.PaymentRequest.id.desc())
    )
    voucher_by_item: dict[int, tuple] = {}
    for item_id, fid, fname in vr.all():
        voucher_by_item.setdefault(item_id, (fid, fname))
    for o in outs:
        prs = pr_by_item.get(o.id, set())
        recv = o.received_amount or 0
        paid = o.paid_amount or 0
        if recv > 0 and paid >= recv - 0.005:
            o.pay_status = "已付款"
        elif paid > 0:
            o.pay_status = "部分付款"
        elif "approved" in prs:
            o.pay_status = "已批待付"
        elif "pending" in prs:
            o.pay_status = "已请款"
        else:
            o.pay_status = "未付款"
        vch = voucher_by_item.get(o.id)
        if vch:
            o.pay_voucher_file_id, o.pay_voucher_name = vch

    # 🆕 反馈#358（李新新）：整单现金全款付清了，却显示「部分付款」。
    #   付款是**按单付**的——供应商收的是一张采购单的钱，不是某一行零件的钱。
    #   而「整单维护」为了让汇总合计恰好等于所填总额，故意把整单付款额记在**首行**、
    #   其余行置 0（见 set_group_summary）。于是上面按行判定时，除首行外全是「未付款」，
    #   前端合并父行 every(已付款) 不成立 → 显示「部分付款」。
    #   现场：TH20260808-019 共 13 行，收货 12.92 / 已付 12.92，只有 1 行带付款额。
    #   生产上 129 张已付清的单里有 35 张这样显示错。
    #   做法：整单收货额已全部付清时，把该单**所有行**提升为「已付款」。
    #   ⚠️ 只升不降——Σ付 < Σ收 的单一行都不动，逐行状态照旧，
    #      因此「请款单只覆盖 5 行里的 2 行」这种真·部分付款不会被误判成已付清。
    #   ⚠️ 合计必须回数据库整单算，不能只加 outs：分页/筛选时 outs 只是这单的一部分，
    #      按残缺的合计判会把没付清的单也标成已付款。
    po_nos = {o.po_no for o in outs if o.po_no}
    if po_nos:
        tr = await db.execute(
            select(models.PurchaseItem.po_no,
                   func.sum(func.coalesce(models.PurchaseItem.received_amount, 0)),
                   func.sum(func.coalesce(models.PurchaseItem.paid_amount, 0)))
            .where(models.PurchaseItem.po_no.in_(po_nos))
            .group_by(models.PurchaseItem.po_no)
        )
        settled = {po for po, recv_t, paid_t in tr.all()
                   if (recv_t or 0) > 0 and (paid_t or 0) >= (recv_t or 0) - 0.005}
        for o in outs:
            if o.po_no in settled:
                o.pay_status = "已付款"
    return outs


def _item_out(i: models.PurchaseItem) -> schemas.PurchaseItemOut:
    return schemas.PurchaseItemOut(
        id=i.id, po_no=i.po_no, supplier_id=i.supplier_id,
        supplier_name=i.supplier.name if i.supplier else "",
        delivery_date=i.delivery_date, contract_no=i.contract_no,
        project_code=i.project_code, delivery_note_no=i.delivery_note_no,
        arrival_date=i.arrival_date, expected_arrival=i.expected_arrival,
        item_name=i.item_name, spec=i.spec, material_grade=i.material_grade or None,
        brand=i.brand, qty=i.qty, unit_price=i.unit_price,
        received_amount=i.received_amount or 0,
        invoice_date=i.invoice_date, invoice_no=i.invoice_no, tax_rate=i.tax_rate,
        invoice_amount=i.invoice_amount or 0,
        paid_amount=i.paid_amount or 0, paid_date=i.paid_date,
        payment_method=i.payment_method, prepay_ratio=i.prepay_ratio,
        invoice_status=i.invoice_status,
        custom_values=i.custom_values or {},
        buyer_id=i.buyer_id,
        buyer_name=_uname(i.buyer),
        is_kit=bool(i.is_kit), kit_parts=i.kit_parts, is_stock=bool(i.is_stock),
        stock_location=i.stock_location,
        notes=i.notes, created_at=i.created_at,
    )


async def _order_material_grades(
    db: AsyncSession, rows: list[models.PurchaseItem],
) -> dict[int, Optional[str]]:
    """预览和 PDF 共用材质，历史明细只在输出时回查现存来源行。"""
    grades = await _source_material_grades(db, (
        (row.source_sheet_id, row.source_record_id) for row in rows if row.material_grade is None
    ))
    return {
        row.id: (row.material_grade if row.material_grade is not None else
                 grades.get((row.source_sheet_id, row.source_record_id))) or None
        for row in rows
    }


def _maybe_auto_reconcile(item: models.PurchaseItem) -> None:
    """🆕 对账状态自动化：现金全款/对公全款 + 已收货 + 已付清 → 自动置「已对账」，
    不需要人工手动切换；账期/现金预付/对公预付这几种（有账期天数/预付比例要核对）仍走人工流程。
    只从「待对账」推进一次，已经是「已对账/已开票」的不回退/不覆盖，避免打乱已经人工确认过的状态。"""
    if item.invoice_status != "待对账":
        return
    if item.payment_method not in ("现金全款", "对公全款"):
        return
    if not item.arrival_date:
        return
    recv = item.received_amount or 0
    if recv > 0 and (item.paid_amount or 0) >= recv - 0.005:
        item.invoice_status = "已对账"


@router.post("/items", response_model=schemas.PurchaseItemOut)
async def create_item(
    body: schemas.PurchaseItemCreate,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    data = body.model_dump()
    if not data.get("received_amount") and data.get("qty") and data.get("unit_price"):
        data["received_amount"] = round((data["qty"] or 0) * (data["unit_price"] or 0), 4)
    data["custom_values"] = await _clean_custom(db, data.get("custom_values"))
    data["buyer_id"] = current.id
    item = models.PurchaseItem(**data)
    db.add(item)
    await db.commit()
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id == item.id))
    return _item_out(r.scalar_one())


async def _next_po_no(db: AsyncSession) -> str:
    """采购单号：TH{yyyymmdd}-{当日序号3位}（TH=同辉）。同一天多张单顺序递增。

    🆕 #147/#148 修复：序号取「当日现有最大后缀 + 1」，而非 COUNT(DISTINCT)——
    否则删单留下空档后 COUNT 会算出一个已存在的号,新单并进老单里串供应商。MAX+1 永不重用已删号。"""
    from datetime import date as _date
    prefix = f"TH{_date.today().strftime('%Y%m%d')}-"
    r = await db.execute(
        select(models.PurchaseItem.po_no)
        .where(models.PurchaseItem.po_no.like(f"{prefix}%")).distinct()
    )
    mx = 0
    for (po,) in r.all():
        try:
            mx = max(mx, int(str(po).rsplit("-", 1)[-1]))
        except (ValueError, IndexError):
            pass
    return f"{prefix}{mx + 1:03d}"


@router.post("/orders", response_model=List[schemas.PurchaseItemOut])
async def create_purchase_order(
    body: schemas.PurchaseOrderCreate,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 采购单：同一供应商一次录入多个零件行 → 生成一个采购单号(po_no)，批量建采购明细。

    - 表头共享：供应商 / 下单日期 / 合同编号 / 默认项目编号（行可覆盖项目编号）
    - 单价选填：后填价格流程留空即可（货到仓库再由仓库补送货单号/到货，采购/财务补价）
    """
    lines = [ln for ln in body.lines if (ln.item_name or "").strip()]
    if not lines:
        raise HTTPException(400, "请至少填写一行有效明细（名称必填）")
    po_no = await _next_po_no(db)
    for ln in lines:
        recv = ln.received_amount
        if not recv and ln.qty and ln.unit_price:
            recv = round((ln.qty or 0) * (ln.unit_price or 0), 4)
        cv = await _clean_custom(db, ln.custom_values)
        db.add(models.PurchaseItem(
            po_no=po_no,
            supplier_id=body.supplier_id,
            delivery_date=body.delivery_date,
            expected_arrival=((ln.expected_arrival or body.expected_arrival) or None),   # 🆕 逐行预计到货优先，表头(供应商级)兜底
            contract_no=body.contract_no,
            project_code=(ln.project_code or body.project_code),
            item_name=ln.item_name.strip(),
            spec=ln.spec, brand=ln.brand, qty=ln.qty, unit_price=ln.unit_price,
            received_amount=recv or 0,
            tax_rate=ln.tax_rate, notes=ln.notes,
            payment_method=body.payment_method, prepay_ratio=body.prepay_ratio,
            custom_values=cv,
            buyer_id=current.id,
            # is_stock 已废弃(收货一律只入库);兼容旧前端仍传值,不再落库为 False
            stock_location=(body.stock_location or "").strip() or None,   # 🆕 库位(整单一个)
        ))
    await db.commit()
    r = await db.execute(
        select(models.PurchaseItem).where(models.PurchaseItem.po_no == po_no)
        .order_by(models.PurchaseItem.id)
    )
    return [_item_out(x) for x in r.scalars().all()]


# ==================== 清单 → 采购下单 / 回写清单 ====================
_STD_SHEET = "标准件清单"

# 🆕 R1：可从清单下单的 5 张来源表 + 各表列名映射（列名各表不同）
# key: (表名, 名称列, 规格列, 数量列|None, 品牌列|None, 下单日期回写列, 到货日期回写列, 仓库签字回写列)
_PURCHASABLE_SHEETS = {
    "standard":  ("标准件清单",       "项目",     "规格型号", "数量", "品牌", "订购日期", "到货日期", "仓库签字"),
    "elec_po":   ("电工采购单",       "项目",     "规格型号", "数量", "品牌", "订购日期", "到货日期", "仓库签字"),
    "material":  ("不锈钢原料下料单", "材料类别", "规格型号", "数量", None,   "下单日期", "到料日期", "仓库"),
    "outsource": ("外协加工",         "名称",     "图纸名称", "数量", None,   "发出日期", "到货日期", "仓库"),
    "laser":     ("激光件清单",       "名称",     "图纸名称", None,   None,   "发出日期", "到料日期", "仓库"),
}
# 回写清单时把所有可能的「下单日期/到货日期/仓库签字」列名都写一遍，只有该表存在的列会生效
_ALL_ORDER_DATE_COLS = ("订购日期", "下单日期", "发出日期")
_ALL_ARRIVAL_COLS = ("到货日期", "到料日期")
_ALL_WH_SIGN_COLS = ("仓库签字", "仓库")
_ALL_WH_LOC_COLS = ("库位",)   # 🆕 #250 收货时把库位也回写清单（列不存在的表自动跳过）
_ALL_EXPECTED_ARRIVAL_COLS = ("预计到货",)   # 🆕 下单时把预计到货日期回写清单（列不存在的表自动跳过）


async def _sheet_fieldmap(db: AsyncSession, sheet_id: int) -> dict:
    fr = await db.execute(select(models.Field).where(models.Field.datasheet_id == sheet_id))
    return {f.name: str(f.id) for f in fr.scalars().all()}


async def _source_material_grades(
    db: AsyncSession, links: Iterable[tuple[Optional[int], Optional[int]]],
) -> dict[tuple[Optional[int], Optional[int]], str]:
    pairs = {(sid, rid) for sid, rid in links if sid is not None and rid is not None}
    if not pairs:
        return {}
    record, sheet, field = models.Record, models.Datasheet, models.Field
    rows = await db.execute(
        select(record.datasheet_id, record.id, record.values, field.id)
        .join(sheet, record.datasheet_id == sheet.id)
        .outerjoin(field, and_(field.datasheet_id == sheet.id, field.name == "材质"))
        .where(tuple_(record.datasheet_id, record.id).in_(pairs),
               sheet.name.in_([conf[0] for conf in _PURCHASABLE_SHEETS.values()]))
        .order_by(field.id)
    )
    grades = {}
    for sid, rid, values, field_id in rows:
        value = (values or {}).get(str(field_id)) if field_id is not None else None
        if isinstance(value, list):
            value = "、".join(str(part) for part in value)
        elif isinstance(value, float) and value.is_integer():
            value = int(value)
        grades[sid, rid] = "" if value is None else str(value).strip()
    return grades


async def _ensure_expected_arrival_field(db: AsyncSession, sheet_id: int, name2id: dict) -> Optional[str]:
    """清单缺「预计到货」列时当场补建（存量空表用旧版 Excel 重新导入后会缺列，
    不补的话下单回写会静默丢弃预计到货日期）。返回 field_id 字符串。"""
    fr = await db.execute(select(models.Field).where(models.Field.datasheet_id == sheet_id))
    flds = fr.scalars().all()
    for f in flds:
        if (f.name or "").strip() == "预计到货":
            name2id["预计到货"] = str(f.id)
            return str(f.id)
    mx = max((f.sort_order or 0) for f in flds) if flds else 0
    fld = models.Field(datasheet_id=sheet_id, name="预计到货", type="date", sort_order=mx + 1)
    db.add(fld)
    await db.flush()
    name2id["预计到货"] = str(fld.id)
    return str(fld.id)


async def _writeback_sheet_row(db: AsyncSession, sheet_id: int, record_id: int, updates: dict,
                               *, only_if_empty: Optional[set] = None) -> None:
    """把 {列名: 值} 写进某数据表某行 values（按列名匹配 field_id）；列不存在则跳过
    （「预计到货」列例外：缺列时自动补建，见 _ensure_expected_arrival_field）。
    only_if_empty 里的列名仅在当前单元格为空时才写（不覆盖已手填值，#255 采购负责人用）。"""
    if not sheet_id or not record_id:
        return
    only_if_empty = only_if_empty or set()
    name2id = await _sheet_fieldmap(db, sheet_id)
    rr = await db.execute(select(models.Record).where(models.Record.id == record_id))
    rec = rr.scalar_one_or_none()
    if not rec:
        return
    vals = dict(rec.values or {})
    hit = False
    for col, val in updates.items():
        fid = name2id.get(col)
        if not fid and col in _ALL_EXPECTED_ARRIVAL_COLS:
            fid = await _ensure_expected_arrival_field(db, sheet_id, name2id)
        if not fid or val is None:
            continue
        if col in only_if_empty:
            cur = vals.get(fid)
            cur_empty = cur in (None, "") or (isinstance(cur, list) and not cur)
            if not cur_empty:
                continue   # 已手填，保留不覆盖
        vals[fid] = val
        hit = True
    if hit:
        rec.values = vals


def _num(v):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


# ==================== R6：采购自定义字段 ====================
_FIELD_ADMIN_ROLES = ("buyer_lead",)   # 配置字段：采购主管（admin/manager 由 require_roles 自动放行）


async def _custom_fields(db: AsyncSession, enabled_only: bool = False):
    q = select(models.PurchaseCustomField).order_by(
        models.PurchaseCustomField.sort_order, models.PurchaseCustomField.id)
    if enabled_only:
        q = q.where(models.PurchaseCustomField.enabled == True)  # noqa: E712
    r = await db.execute(q)
    return list(r.scalars().all())


async def _clean_custom(db: AsyncSession, custom_values: Optional[dict]) -> dict:
    """校验必填、净化自定义字段值（只保留启用字段、去空）。"""
    fields = await _custom_fields(db, enabled_only=True)
    cv = custom_values or {}
    clean: dict = {}
    missing: list[str] = []
    for f in fields:
        key = str(f.id)
        val = cv.get(key)
        sval = "" if val is None else str(val).strip()
        if f.required and not sval:
            missing.append(f.label)
        elif sval:
            clean[key] = val
    if missing:
        raise HTTPException(400, f"必填自定义字段未填写：{'、'.join(missing)}")
    return clean


@router.get("/custom-fields", response_model=List[schemas.PurchaseCustomFieldOut])
async def list_custom_fields(
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """采购自定义字段列表（所有采购/财务角色可读，用于渲染列与输入框）。"""
    return [schemas.PurchaseCustomFieldOut.model_validate(f) for f in await _custom_fields(db)]


@router.post("/custom-fields", response_model=schemas.PurchaseCustomFieldOut)
async def create_custom_field(
    body: schemas.PurchaseCustomFieldIn,
    current: models.User = Depends(require_roles(*_FIELD_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    f = models.PurchaseCustomField(**body.model_dump())
    db.add(f)
    await db.commit()
    await db.refresh(f)
    await write_audit(db, user=current, action="create", target_type="purchase_custom_field", target_id=f.id)
    return schemas.PurchaseCustomFieldOut.model_validate(f)


@router.put("/custom-fields/{fid}", response_model=schemas.PurchaseCustomFieldOut)
async def update_custom_field(
    fid: int,
    body: schemas.PurchaseCustomFieldIn,
    current: models.User = Depends(require_roles(*_FIELD_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    r = await db.execute(select(models.PurchaseCustomField).where(models.PurchaseCustomField.id == fid))
    f = r.scalar_one_or_none()
    if not f:
        raise HTTPException(404, "字段不存在")
    for k, v in body.model_dump().items():
        setattr(f, k, v)
    await db.commit()
    await db.refresh(f)
    return schemas.PurchaseCustomFieldOut.model_validate(f)


@router.delete("/custom-fields/{fid}", response_model=schemas.Msg)
async def delete_custom_field(
    fid: int,
    current: models.User = Depends(require_roles(*_FIELD_ADMIN_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """删除字段定义（已录入明细里的历史值保留在 custom_values 中，只是不再展示/校验）。"""
    r = await db.execute(select(models.PurchaseCustomField).where(models.PurchaseCustomField.id == fid))
    f = r.scalar_one_or_none()
    if not f:
        raise HTTPException(404, "字段不存在")
    await db.delete(f)
    await db.commit()
    await write_audit(db, user=current, action="delete", target_type="purchase_custom_field", target_id=fid)
    return schemas.Msg(message="已删除该自定义字段")


@router.get("/purchasable/{project_id}", response_model=List[schemas.PurchasableRow])
async def purchasable(
    project_id: int,
    sheet: str = Query("standard", description="清单类型: standard/elec_po/material/outsource/laser"),
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """取项目某来源清单的可采购行 + 采购状态 + 现有库存/建议采购量。
    5 张来源表列名各异（外协/激光无数量列），按 _PURCHASABLE_SHEETS 映射取数。"""
    conf = _PURCHASABLE_SHEETS.get(sheet)
    if not conf:
        raise HTTPException(400, "未知清单类型")
    # 🆕 R4/A6：采购员只能取自己负责清单的可采购行（管理员/主管/其他采购员不限）
    allowed = _allowed_sheet_keys(current)
    if allowed is not None and sheet not in allowed:
        raise HTTPException(403, "你没有该清单的采购权限")
    r = await db.execute(select(models.Datasheet).where(
        models.Datasheet.project_id == project_id, models.Datasheet.name == conf[0]))
    ds = r.scalar_one_or_none()
    if not ds:
        return []
    stock_by_key = await _build_stock_by_key(db)
    return await _purchasable_rows(db, ds, conf, sheet, stock_by_key)


def _stock_key(nm, sp):
    return ((nm or "").strip(), (sp or "").strip())


async def _build_stock_by_key(db: AsyncSession) -> dict:
    """按 名称+规格 汇总实时库存（供 purchasable 类端点复用；跨项目聚合时只算一次）。

    🆕 反馈#391（李新新）：「这个现有库存是库里有的（没有订单编号）还是我有订单已采购的？」
    ——问到点子上了。原来这里给的是**全部库存**，其中大部分是别的项目已经买好、
    动不得的料。生产实测：517 种有货物料里 **394 种挂着项目编号**（数量 1111/7709）。
    采购看到「现有库存 5」就不下单，可那 5 个是别人项目的，等于**系统性少采**。

    返回 {key: (可用, 项目占用)}：
      可用     = 通用物料的库存，采购能自由支配的，**建议采购量按这个算**
      项目占用 = 挂过项目编号的物料库存，只做提示，不参与建议采购
    判据与仓库/财务同一个 `_project_material_ids`，三处口径不会各说各话。
    """
    from .warehouse_router import _stock_map, _project_material_ids
    mr = await db.execute(select(models.WhMaterial))
    mats = list(mr.scalars().all())
    stock_by_id = await _stock_map(db) if mats else {}
    pm = await _project_material_ids(db) if mats else set()
    stock_by_key: dict = {}
    for m in mats:
        k = _stock_key(m.name, m.spec)
        free, held = stock_by_key.get(k, (0.0, 0.0))
        s = stock_by_id.get(m.id, m.init_stock or 0)
        stock_by_key[k] = (free, held + s) if m.id in pm else (free + s, held)
    return stock_by_key


async def _purchasable_rows(db: AsyncSession, ds: models.Datasheet, conf: tuple, sheet_key: str,
                            stock_by_key: dict, *, only_pending: bool = False,
                            project_id: Optional[int] = None, project_code: Optional[str] = None,
                            project_name: Optional[str] = None,
                            name2id: Optional[dict] = None, by_rec: Optional[dict] = None,
                            records: Optional[list] = None) -> list:
    """某数据表的可采购行（归一化 5 类清单异构列 → 统一 PurchasableRow）。供单项目/跨项目端点复用。
    name2id/by_rec/records 由跨项目聚合端点批量预取传入，避免逐张清单 N+1 查询。"""
    item_col, spec_col, qty_col, brand_col = conf[1:5]
    if name2id is None:
        name2id = await _sheet_fieldmap(db, ds.id)
    if by_rec is None:
        lr = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.source_sheet_id == ds.id))
        by_rec = {}
        for pi in lr.scalars().all():
            by_rec.setdefault(pi.source_record_id, []).append(pi)
    if records is None:
        rr = await db.execute(select(models.Record).where(
            models.Record.datasheet_id == ds.id).order_by(models.Record.sort_order, models.Record.id))
        records = list(rr.scalars().all())
    out = []
    for rec in records:
        v = rec.values or {}

        def gv(col):
            if not col:
                return None
            fid = name2id.get(col)
            x = v.get(fid) if fid else None
            if isinstance(x, list):
                x = "、".join(str(i) for i in x)
            return str(x).strip() if x not in (None, "") else None

        name = gv(item_col)
        if not name:
            continue
        pis = by_rec.get(rec.id, [])
        if not pis:
            status = "未下单"
        elif all(p.arrival_date for p in pis):
            status = "已到货"
        else:
            status = "已下单"
        if only_pending and status != "未下单":
            continue
        spec = gv(spec_col)
        qty = _num(gv(qty_col)) if qty_col else None
        # 🆕 #391：库存拆成「可用」与「项目占用」。建议采购量**只减可用**——
        #   减总量的话，别的项目已经买好的料会被当成自己能用的，采购就不下单了。
        free, held = stock_by_key.get(_stock_key(name, spec), (0.0, 0.0))
        stock = round(free, 4)
        suggest = round(max(0.0, (qty or 0) - stock), 4) if qty is not None else 0
        out.append(schemas.PurchasableRow(
            sheet_id=ds.id, record_id=rec.id, item_name=name, spec=spec, brand=gv(brand_col),
            material=gv("材质"), drawing=gv("图纸名称"), qty=qty, stock=stock, suggest_purchase=suggest,
            stock_project=round(held, 4),
            notes=gv("备注"), status=status,
            sheet_key=sheet_key, project_id=project_id,
            project_code=project_code, project_name=project_name))
    return out


@router.get("/purchasable-cross", response_model=List[schemas.PurchasableRow])
async def purchasable_cross(
    sheet: str = Query(..., description="清单类型: standard/elec_po/material/outsource/laser"),
    q: Optional[str] = Query(None, description="名称/规格模糊关键字；空格分隔多个=全部命中(AND)"),
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 跨项目模糊搜索未下单行（从清单下单弹窗「跨项目搜索」用）：不传 project_id，
    遍历所有进行中项目的该类型清单，只出 status=未下单 的行；
    q 对 名称/规格 做包含式、大小写不敏感匹配，空格分隔多关键字须全部命中。
    每行带 project_id/project_code/project_name（弹窗显示项目编号列）。
    采购员受 _allowed_sheet_keys 限制：搜自己不负责的清单类型 → 403（与单项目端点同口径）。"""
    conf = _PURCHASABLE_SHEETS.get(sheet)
    if not conf:
        raise HTTPException(400, "未知清单类型")
    allowed = _allowed_sheet_keys(current)
    if allowed is not None and sheet not in allowed:
        raise HTTPException(403, "你没有该清单的采购权限")
    # 进行中项目（排除已删除，与采购部项目列表同口径）
    pr = await db.execute(select(models.Project).where(
        models.Project.status == "进行中",
        models.Project.is_deleted == False))  # noqa: E712
    projects = {p.id: p for p in pr.scalars().all()}
    if not projects:
        return []
    dsr = await db.execute(select(models.Datasheet).where(
        models.Datasheet.project_id.in_(projects.keys()),
        models.Datasheet.name == conf[0]))
    sheets = list(dsr.scalars().all())
    if not sheets:
        return []
    sheet_ids = [d.id for d in sheets]
    # 批量预取 字段映射/下单引用/行，跨项目聚合避免逐张清单 N+1（_purchasable_rows 支持传入复用）
    fr = await db.execute(select(models.Field).where(models.Field.datasheet_id.in_(sheet_ids)))
    fmap_by_sheet: dict[int, dict] = {}
    for f in fr.scalars().all():
        fmap_by_sheet.setdefault(f.datasheet_id, {})[f.name] = str(f.id)
    lr = await db.execute(select(models.PurchaseItem).where(
        models.PurchaseItem.source_sheet_id.in_(sheet_ids)))
    pi_by_sheet: dict[int, dict] = {}
    for pi in lr.scalars().all():
        pi_by_sheet.setdefault(pi.source_sheet_id, {}).setdefault(pi.source_record_id, []).append(pi)
    rr = await db.execute(select(models.Record).where(
        models.Record.datasheet_id.in_(sheet_ids))
        .order_by(models.Record.datasheet_id, models.Record.sort_order, models.Record.id))
    recs_by_sheet: dict[int, list] = {}
    for rec in rr.scalars().all():
        recs_by_sheet.setdefault(rec.datasheet_id, []).append(rec)
    stock_by_key = await _build_stock_by_key(db)
    out: list = []
    for ds in sheets:
        p = projects.get(ds.project_id)
        out.extend(await _purchasable_rows(
            db, ds, conf, sheet, stock_by_key, only_pending=True,
            project_id=ds.project_id,
            project_code=p.code if p else None, project_name=p.name if p else None,
            name2id=fmap_by_sheet.get(ds.id, {}),
            by_rec=pi_by_sheet.get(ds.id, {}),
            records=recs_by_sheet.get(ds.id, [])))
    # q：名称/规格 包含式、大小写不敏感；空格分隔多关键字全部命中（AND），行量级小在 Python 过滤
    kws = (q or "").lower().split()
    if kws:
        out = [r for r in out if all(
            kw in (r.item_name or "").lower() or kw in (r.spec or "").lower() for kw in kws)]
    return out


@router.post("/orders/from-list", response_model=List[schemas.PurchaseItemOut])
async def create_order_from_list(
    body: schemas.OrderFromListCreate,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """从清单选定行 + 选供应商 → 生成一张采购单；回写清单的订购日期/采购负责人。"""
    lines = [l for l in body.lines if (l.item_name or "").strip()]
    if not lines:
        raise HTTPException(400, "请至少选择一行")
    # 🆕 R4/A6：采购员只能对自己负责清单下单（管理员/主管/其他采购员不限）
    allowed = _allowed_sheet_keys(current)
    if allowed is not None:
        sheet_ids = {l.source_sheet_id for l in lines if l.source_sheet_id}
        if sheet_ids:
            name2key = {conf[0]: k for k, conf in _PURCHASABLE_SHEETS.items()}
            dsr = await db.execute(select(models.Datasheet).where(models.Datasheet.id.in_(sheet_ids)))
            for ds in dsr.scalars().all():
                key = name2key.get(ds.name)
                if key and key not in allowed:
                    raise HTTPException(403, f"你没有「{ds.name}」的采购权限")
    po_no = await _next_po_no(db)
    today = _date.today().isoformat()
    uname = current.full_name or current.username
    # 🆕 #253：未显式带项目号时，从来源清单回溯项目编号落库（否则仓库收货看不到订单编号）
    sheet_code_map: dict = {}
    if not (body.project_code or "").strip():
        sids = {l.source_sheet_id for l in lines if l.source_sheet_id}
        if sids:
            dsr = await db.execute(select(models.Datasheet.id, models.Datasheet.project_id)
                                   .where(models.Datasheet.id.in_(sids)))
            pmap = {sid: pid for sid, pid in dsr.all() if pid}
            if pmap:
                pr = await db.execute(select(models.Project.id, models.Project.code)
                                      .where(models.Project.id.in_(set(pmap.values()))))
                cbp = {pid: code for pid, code in pr.all()}
                sheet_code_map = {sid: cbp.get(pid) for sid, pid in pmap.items()}
    grades = await _source_material_grades(db, ((l.source_sheet_id, l.source_record_id) for l in lines))
    for l in lines:
        recv = None
        if l.qty and l.unit_price:
            recv = round((l.qty or 0) * (l.unit_price or 0), 4)
        # 🆕 预计到货跟着零件走：逐行值优先，整单(供应商级)值兜底；逐行回写清单「预计到货」列
        line_ea = ((l.expected_arrival or body.expected_arrival) or None)
        db.add(models.PurchaseItem(
            po_no=po_no, source_sheet_id=l.source_sheet_id, source_record_id=l.source_record_id,
            supplier_id=body.supplier_id, delivery_date=body.delivery_date,
            expected_arrival=line_ea,
            project_code=(body.project_code or sheet_code_map.get(l.source_sheet_id)),
            item_name=l.item_name.strip(), spec=l.spec,
            material_grade=grades.get((l.source_sheet_id, l.source_record_id)),
            brand=l.brand, qty=l.qty, unit_price=l.unit_price,
            received_amount=recv or 0, payment_method=(l.payment_method or body.payment_method),
            prepay_ratio=(l.prepay_ratio if l.prepay_ratio is not None else body.prepay_ratio),
            notes=l.notes, buyer_id=current.id,   # is_stock 已废弃:收货一律只入库(默认True)
            stock_location=(body.stock_location or "").strip() or None))   # 🆕 库位(整单一个)
        if l.source_sheet_id and l.source_record_id:
            # 各来源表的「下单日期」列名不同（订购/下单/发出日期），全写一遍只有存在的列生效
            wb = {"采购负责人": uname}
            for c in _ALL_ORDER_DATE_COLS:
                wb[c] = (body.delivery_date or today)
            # 🆕 预计到货逐行回写清单「预计到货」列（未填则跳过不回写）
            for c in _ALL_EXPECTED_ARRIVAL_COLS:
                wb[c] = line_ea
            # 🆕 #484 若来源表「数量」为空（如外协加工老表），下单数量同步回写供仓库收货核对
            if l.qty is not None:
                wb["数量"] = int(l.qty) if float(l.qty).is_integer() else l.qty
            # 🆕 #255：采购负责人若已在表格手填，则保留、不被下单人覆盖；下单日期照常回写
            await _writeback_sheet_row(db, l.source_sheet_id, l.source_record_id, wb,
                                       only_if_empty={"采购负责人", "数量"})
    await db.commit()
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.po_no == po_no)
                         .order_by(models.PurchaseItem.id))
    return [_item_out(x) for x in r.scalars().all()]


@router.post("/orders/{po_no}/items", response_model=List[schemas.PurchaseItemOut])
async def append_order_items(
    po_no: str,
    body: schemas.OrderAppendIn,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 反馈#322：向已有采购单追加零件行（漏下的零件补进同一张单，不新起单号）。

    - 按 po_no 定位整单，不存在 404；表头（供应商/下单日期/合同/付款方式/预付比例/库位）沿用原单
    - 行结构与新建采购单的行一致，另可带 source_sheet_id+source_record_id（选填）：
      带来源清单时回写 采购负责人/下单日期/预计到货，与从清单下单完全同口径
    - 受限采购员(_buyer_restricted)只能给自己的单追加；按清单分工(_allowed_sheet_keys)同 from-list 口径
    """
    lines = [ln for ln in body.lines if (ln.item_name or "").strip()]
    if not lines:
        raise HTTPException(400, "请至少填写一行有效明细（名称必填）")
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.po_no == po_no)
                         .order_by(models.PurchaseItem.id))
    rows = list(r.scalars().all())
    if not rows:
        raise HTTPException(404, "采购单不存在")
    # 🆕 受限采购员只能给自己的采购单追加（与 get_order/下载PDF 的行级隔离同口径）
    if _buyer_restricted(current) and any(x.buyer_id != current.id for x in rows):
        raise HTTPException(403, "只能给自己的采购单追加零件")
    # 🆕 R4/A6：采购员只能追加自己负责清单的来源行（与从清单下单同口径）
    allowed = _allowed_sheet_keys(current)
    if allowed is not None:
        sheet_ids = {l.source_sheet_id for l in lines if l.source_sheet_id}
        if sheet_ids:
            name2key = {conf[0]: k for k, conf in _PURCHASABLE_SHEETS.items()}
            dsr = await db.execute(select(models.Datasheet).where(models.Datasheet.id.in_(sheet_ids)))
            for ds in dsr.scalars().all():
                key = name2key.get(ds.name)
                if key and key not in allowed:
                    raise HTTPException(403, f"你没有「{ds.name}」的采购权限")
    first = rows[0]
    today = _date.today().isoformat()
    uname = current.full_name or current.username
    grades = await _source_material_grades(db, ((ln.source_sheet_id, ln.source_record_id) for ln in lines))
    for ln in lines:
        recv = ln.received_amount
        if not recv and ln.qty and ln.unit_price:
            recv = round((ln.qty or 0) * (ln.unit_price or 0), 4)
        cv = await _clean_custom(db, ln.custom_values)
        # 🆕 预计到货：逐行值优先，原单值兜底（同新建采购单的表头兜底逻辑）
        line_ea = ((ln.expected_arrival or first.expected_arrival) or None)
        db.add(models.PurchaseItem(
            po_no=po_no,
            source_sheet_id=ln.source_sheet_id, source_record_id=ln.source_record_id,
            supplier_id=first.supplier_id,
            delivery_date=first.delivery_date,
            expected_arrival=line_ea,
            contract_no=first.contract_no,
            project_code=(ln.project_code or first.project_code),
            item_name=ln.item_name.strip(),
            spec=ln.spec, material_grade=grades.get((ln.source_sheet_id, ln.source_record_id)),
            brand=ln.brand, qty=ln.qty, unit_price=ln.unit_price,
            received_amount=recv or 0,
            tax_rate=ln.tax_rate, notes=ln.notes,
            payment_method=first.payment_method, prepay_ratio=first.prepay_ratio,
            custom_values=cv,
            buyer_id=current.id,
            stock_location=first.stock_location,
        ))
        if ln.source_sheet_id and ln.source_record_id:
            # 回写与从清单下单一致：采购负责人(已手填不覆盖) + 下单日期(沿用原单下单日期) + 预计到货
            wb = {"采购负责人": uname}
            for c in _ALL_ORDER_DATE_COLS:
                wb[c] = (first.delivery_date or today)
            for c in _ALL_EXPECTED_ARRIVAL_COLS:
                wb[c] = line_ea
            if ln.qty is not None:
                wb["数量"] = int(ln.qty) if float(ln.qty).is_integer() else ln.qty
            await _writeback_sheet_row(db, ln.source_sheet_id, ln.source_record_id, wb,
                                       only_if_empty={"采购负责人", "数量"})
    await db.commit()
    await write_audit(db, user=current, action="append_items", target_type="purchase_order",
                      target_id=None, detail=f"{po_no} 追加 {len(lines)} 行零件")
    r = await db.execute(
        select(models.PurchaseItem).where(models.PurchaseItem.po_no == po_no)
        .order_by(models.PurchaseItem.id)
    )
    return [_item_out(x) for x in r.scalars().all()]


@router.get("/sheets/import-status", response_model=Dict[int, schemas.SheetImportStatus])
async def sheets_import_status(
    ids: str = Query(..., description="逗号分隔的数据表 id 列表"),
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 反馈#327：采购部项目一览「预览」列红绿状态——批量返回各数据表是否已导入内容。
    判定：imported_at 有值（最近一次 Excel 导入时间）或 行数>0（手工建行也算有内容）。"""
    id_list = []
    for x in ids.split(","):
        x = x.strip()
        if x.isdigit():
            id_list.append(int(x))
    if not id_list:
        return {}
    dsr = await db.execute(select(models.Datasheet.id, models.Datasheet.imported_at)
                           .where(models.Datasheet.id.in_(id_list)))
    imported_at_map = {sid: ts for sid, ts in dsr.all()}
    cr = await db.execute(select(models.Record.datasheet_id, func.count())
                          .where(models.Record.datasheet_id.in_(id_list))
                          .group_by(models.Record.datasheet_id))
    count_map = {sid: n for sid, n in cr.all()}
    out: Dict[int, schemas.SheetImportStatus] = {}
    for sid in id_list:
        ts = imported_at_map.get(sid)
        n = count_map.get(sid, 0)
        out[sid] = schemas.SheetImportStatus(imported=bool(ts) or n > 0, imported_at=ts, record_count=n)
    return out


@router.post("/orders/kit-from-list", response_model=schemas.PurchaseItemOut)
async def create_kit_order_from_list(
    body: schemas.KitFromListCreate,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 按套下单（从清单下单的扩展版）：从清单勾选一组零件(同一供应商)打包成「一套」，
    建**一条**成套采购明细(is_kit)，并回写这些清单行的订购日期/采购负责人(与从清单下单完全一致)。
    - item_name=套名, qty=套数, unit_price=套单价(=套总价/套数), received_amount=套总价
    - kit_parts=套内零件清单(勾选行的 名称/规格/每套数量, 描述性)；整套后续按一个总走收货/入库/开票/请款/付款。
    """
    parts_in = [p for p in body.parts if (p.name or "").strip()]
    if not parts_in:
        raise HTTPException(400, "请至少勾选一行清单零件")
    # 🆕 R4/A6：采购员只能对自己负责清单下单（镜像从清单下单）
    allowed = _allowed_sheet_keys(current)
    if allowed is not None and body.source_sheet_id:
        name2key = {conf[0]: k for k, conf in _PURCHASABLE_SHEETS.items()}
        ds = (await db.execute(select(models.Datasheet).where(
            models.Datasheet.id == body.source_sheet_id))).scalar_one_or_none()
        key = name2key.get(ds.name) if ds else None
        if key and key not in allowed:
            raise HTTPException(403, f"你没有「{ds.name}」的采购权限")
    qty = body.kit_qty
    unit_price = round(body.kit_total / qty, 4) if qty else 0
    kit_parts = [{"name": p.name.strip(), "spec": p.spec, "qty": p.qty} for p in parts_in]
    po_no = await _next_po_no(db)
    item = models.PurchaseItem(
        po_no=po_no, source_sheet_id=body.source_sheet_id,
        supplier_id=body.supplier_id, delivery_date=body.delivery_date,
        expected_arrival=(body.expected_arrival or None),   # 🆕 预计到货（选填）
        project_code=body.project_code,
        item_name=body.kit_name.strip(), spec=f"成套（{len(kit_parts)}项零件）",
        qty=qty, unit_price=unit_price, received_amount=round(body.kit_total, 2),
        payment_method=body.payment_method, prepay_ratio=body.prepay_ratio,
        is_kit=True, kit_parts=kit_parts, notes=body.notes, buyer_id=current.id,
        # is_stock 已废弃:收货一律只入库(默认True)
        stock_location=(body.stock_location or "").strip() or None,
    )
    db.add(item)
    # 回写各来源清单行（与从清单下单一致：采购负责人 + 下单日期）
    today = _date.today().isoformat()
    uname = current.full_name or current.username
    if body.source_sheet_id:
        for p in parts_in:
            if p.source_record_id:
                wb = {"采购负责人": uname}
                for c in _ALL_ORDER_DATE_COLS:
                    wb[c] = (body.delivery_date or today)
                # 🆕 预计到货日期回写清单「预计到货」列（未填则跳过不回写）
                for c in _ALL_EXPECTED_ARRIVAL_COLS:
                    wb[c] = (body.expected_arrival or None)
                # 🆕 #255：采购负责人若已手填则保留、不被下单人覆盖
                await _writeback_sheet_row(db, body.source_sheet_id, p.source_record_id, wb,
                                           only_if_empty={"采购负责人"})
    await db.commit()
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id == item.id))
    return _item_out(r.scalar_one())


async def _auto_stock_in(db: AsyncSession, item: models.PurchaseItem, current: models.User) -> None:
    """采购收货 → 自动入库（带采购单价/金额）；非备货(is_stock=False)再自动一笔「采购领用」出库
    (直发对应项目，净库存过账为0)；备货(is_stock=True)只入库、留库存。幂等：同一采购明细只过账一次。"""
    if not item.qty or item.qty <= 0:
        return
    # 幂等：同一采购明细只过账一次。
    # ⚠️ 必须**同时**排除已被冲红的原单（reversed=True）——冲红的做法是保留原单、
    #    另插一条反向单并把原单标 reversed（见 warehouse_router 的冲红接口）。
    #    只滤 is_reversal 的话，原单仍然命中这个守卫：仓库把收错的入库冲红后再收一次，
    #    接口照样返回成功，**库存却一动不动**，静默失败。
    #    同文件删除明细那段(`_can_delete` 附近)两个条件都滤了，这里是漏写。
    ex = await db.execute(select(models.WhTxn).where(
        models.WhTxn.purchase_item_id == item.id,
        models.WhTxn.is_reversal == False,  # noqa: E712
        models.WhTxn.reversed == False))    # noqa: E712
    if ex.scalars().first():
        return
    spec = (item.spec or "").strip() or None
    mq = select(models.WhMaterial).where(models.WhMaterial.name == item.item_name)
    mq = mq.where(models.WhMaterial.spec == spec) if spec else mq.where(models.WhMaterial.spec.is_(None))
    m = (await db.execute(mq)).scalar_one_or_none()
    loc = (item.stock_location or "").strip() or None
    if not m:
        m = models.WhMaterial(name=item.item_name, spec=spec, unit="个", category="采购入库",
                              location=loc)   # 🆕 采购下单选的库位
        db.add(m)
        await db.flush()
    elif loc:
        m.location = loc   # 🆕 库位管理：最近一次收货放到哪,物料当前库位就是哪(单库位模型)
    pid = None
    if item.project_code:
        pr = await db.execute(select(models.Project.id).where(models.Project.code == item.project_code))
        pid = pr.scalar_one_or_none()
    bd = item.arrival_date or _date.today().isoformat()
    from .warehouse_router import _next_ref
    ref = await _next_ref(db, "in", bd)
    up = item.unit_price
    amt = round((item.qty or 0) * up, 4) if up is not None else None
    db.add(models.WhTxn(
        material_id=m.id, biz_date=bd, direction="in", qty=item.qty,
        unit_price=up, amount=amt, purchase_item_id=item.id,
        source="采购入库", party=(item.supplier.name if item.supplier else None),
        project_id=pid, location=(loc or m.location), ref_no=ref, operator_id=current.id))
    # 🆕 库位管理批次：**取消收货自动出库**（原 is_stock=False 自动生成「采购领用」出库已删）——
    #   收货一律只入库到所选库位;出库统一走仓库领料(出入库登记/物料需求一键领用),挂项目计成本。


async def _sync_txn_amount(db: AsyncSession, item: models.PurchaseItem) -> None:
    """🆕 #329 改价后把已生成的入库流水金额同步回写。
    `_auto_stock_in` 幂等（同一明细只过账一次），所以第二次收货/改价不会重新生成流水——
    不在这里回写的话，采购明细金额改对了，库存金额与项目材料成本还停在错的旧价上。
    口径：整条明细一次性入库时直接跟「收货金额」走（合并收货按数量权重分摊总价、单价是反算出来的，
    qty×unit_price 会有分位差）；部分入库等其他情况退回 qty×单价。"""
    # ⚠️ 同样要排除已冲红的原单：冲红后重新收货会留下两条非冲红流水（旧的已冲红 + 新的），
    #    把旧单的金额也改了，它和对应的冲红单就对不上，净额永远差一截。只改**当前有效**的那条。
    tr = await db.execute(select(models.WhTxn).where(
        models.WhTxn.purchase_item_id == item.id,
        models.WhTxn.is_reversal == False,  # noqa: E712
        models.WhTxn.reversed == False))    # noqa: E712
    txns = tr.scalars().all()
    # 🆕 金额审计(2026-09-09)：`received_amount` 列默认 0、所有写入都是 `recv or 0`，**永远不是 None**。
    #   原来的写法「received_amount is not None 就写进流水」会把未定价收货的流水金额写成 0.0 而不是 NULL——
    #   生产库 210 条这样的流水、193 个物料：0 元被加权均价当成真实样本，34 个物料均价被拉低
    #   （液压站 1700→850），库存金额/领料腿/未归集跟着偏低；而 cost_audit「无价入库」和一键回填
    #   只认 NULL，这 210 条永远查不出来。口径：没单价又没收货金额 = 未定价 → 写 NULL。
    has_amt = item.received_amount is not None and abs(item.received_amount) > 0.000001
    for t in txns:
        t.unit_price = item.unit_price
        # 🆕 数量同步：整条明细一次性入库（只有这一张有效入库单）而采购改了数量 → 流水数量跟着改。
        #   不同步的话采购 6 件、仓库 10 件（生产 #1350 就是），项目材料成本按仓库数算、应付按采购数算，
        #   两边永远差一截。库存会不会被改成负数在 update_item 里先拦（_check_qty_sync_stock）。
        if len(txns) == 1 and item.qty and item.qty > 0 and abs(t.qty - item.qty) > 1e-9:
            t.qty = item.qty
        if has_amt and item.qty and abs(t.qty - item.qty) < 1e-9:
            t.amount = round(item.received_amount, 4)
        elif item.unit_price is not None:
            t.amount = round((t.qty or 0) * item.unit_price, 4)
        else:
            t.amount = None


async def _check_qty_sync_stock(db: AsyncSession, item: models.PurchaseItem, new_qty: Optional[float]) -> None:
    """🆕 金额审计：采购改数量会同步到入库流水（见 _sync_txn_amount）。改小时要先看这批货有没有被领走：
    收了 10 领了 4，采购想改成 3 → 库存会变成 -1，必须拦下，让仓库先处理出库单。"""
    if not new_qty or new_qty <= 0:
        return
    tr = await db.execute(select(models.WhTxn).where(
        models.WhTxn.purchase_item_id == item.id,
        models.WhTxn.is_reversal == False,  # noqa: E712
        models.WhTxn.reversed == False))    # noqa: E712
    txns = tr.scalars().all()
    if len(txns) != 1:
        return
    t = txns[0]
    delta = new_qty - (t.qty or 0)
    if delta >= 0:
        return
    from .warehouse_router import _stock_map
    cur = (await _stock_map(db, [t.material_id])).get(t.material_id, 0)
    if cur + delta < -1e-9:
        raise HTTPException(
            400, f"该明细已收货入库 {t.qty:g}，仓库现存 {cur:g}（其余已领用），数量最少只能改到 {t.qty - cur:g}；"
                 f"要改得更少请先到仓库把对应出库单冲红")


async def _sync_txn_project(db: AsyncSession, item: models.PurchaseItem) -> None:
    """订单编号改了 → 把已生成的入库流水的 project_id 一起改过来。

    为什么必须有：入库流水上的 project_id 决定了这批料出现在**哪个项目的「物料需求」**里，
    仓库才领得到、成本才落得上。而 `_auto_stock_in` 是幂等的，收货后再改订单编号
    不会重新过账——不同步的话，采购明细上的编号改对了，流水还挂在旧项目（或压根没挂），
    这批料在正确的项目里永远不出现，谁也领不到，成本永远归不上去。
    补挂接口（reports_router）只认出库流水，入库这边没有别的补救口子。

    编号查不到对应项目（如「备用」「车间耗材」这类非项目编号，或干脆打错了）→ 置空，
    与 `_auto_stock_in` 同口径。
    """
    pid = None
    code = (item.project_code or "").strip()
    if code:
        pr = await db.execute(select(models.Project.id).where(models.Project.code == code))
        pid = pr.scalar_one_or_none()
    tr = await db.execute(select(models.WhTxn).where(
        models.WhTxn.purchase_item_id == item.id,
        models.WhTxn.is_reversal == False,  # noqa: E712
        models.WhTxn.reversed == False))    # noqa: E712
    for t in tr.scalars().all():
        t.project_id = pid


# ==================== 采购历史数据 一键导入 ====================
# 模板列（顺序即模板列顺序；* 为必填）。解析时按表头名匹配，允许调整列序。
_IMPORT_COLS = [
    "供应商名称*", "采购单号", "下单日期", "订单编号", "名称*", "规格型号",
    "数量", "单价", "合计金额", "送货单号", "预计到货", "到货日期", "付款方式",
    "开票日期", "开票金额", "税率", "对账状态", "备注",
]


def _norm_date(v) -> Optional[str]:
    if v is None or v == "":
        return None
    if isinstance(v, (_dt, _date)):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip().replace(".", "-").replace("/", "-")
    return s[:10] if s else None


def _norm_num(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", "").replace("￥", "").replace("¥", "").strip())
    except (ValueError, TypeError):
        return None


def _norm_str(v) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


@router.get("/items/import-template")
async def import_template(
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
):
    """下载采购明细导入模板（.xlsx，含表头 + 示例行 + 填写说明）。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook()
    ws = wb.active
    ws.title = "采购明细导入"
    ws.append(_IMPORT_COLS)
    hfill = PatternFill("solid", fgColor="E8F5EE")
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = hfill
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.append(["无锡示例金属制品有限公司", "CG20260101-001", "2026-01-05", "2026-046",
               "轴承座", "SKF-6205", 4, 35, 140, "SF1234", "2026-01-07", "2026-01-08", "转账",
               "", "", "13%", "待对账", "示例行，导入前请删除"])
    widths = [26, 16, 12, 12, 18, 16, 8, 10, 12, 14, 12, 12, 10, 12, 12, 8, 10, 20]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    ws.freeze_panes = "A2"

    ws2 = wb.create_sheet("填写说明")
    for line in [
        ["采购历史数据导入说明"],
        [""],
        ["1. 带 * 的列为必填：供应商名称、名称。"],
        ["2. 供应商名称若系统中不存在，会自动新建（仅带名称，其余资料后续在供应商档案补全）。"],
        ["3. 日期格式 YYYY-MM-DD（如 2026-01-05），也兼容 2026.1.5 / 2026/1/5。"],
        ["4. 单价、合计金额只填数字；合计金额留空且有数量与单价时，系统自动=数量×单价。"],
        ["5. 付款方式：现金 / 转账 / 月结 / 承兑 / 预付（也可自定义）。"],
        ["6. 对账状态：待对账 / 已对账 / 已开票（留空默认待对账）。"],
        ["7. 第 2 行为示例，导入前请删除。可一次导入多个供应商、多条明细。"],
        ["8. 预计到货（选填）：填了之后，到期仍未收货会每天提醒采购员/采购主管和管理层。"],
    ]:
        ws2.append(line)
    ws2["A1"].font = Font(bold=True, size=13)
    ws2.column_dimensions["A"].width = 80

    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)
    fname = "采购明细导入模板.xlsx"
    return StreamingResponse(
        bio,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.post("/items/import", response_model=schemas.PurchaseImportResult)
async def import_items(
    file: UploadFile = File(...),
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """一键导入采购历史明细：按表头名匹配列；供应商按名称匹配，不存在则自动新建。"""
    from openpyxl import load_workbook
    try:
        wb = load_workbook(BytesIO(await file.read()), data_only=True, read_only=True)
    except Exception:
        raise HTTPException(400, "无法解析该文件，请使用模板导出的 .xlsx")
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if len(rows) < 2:
        raise HTTPException(400, "文件为空或只有表头")
    header = [(_norm_str(c) or "").replace("*", "").strip() for c in rows[0]]
    col = {name: idx for idx, name in enumerate(header) if name}

    def cell(row, name):
        i = col.get(name)
        return row[i] if (i is not None and i < len(row)) else None

    if "供应商名称" not in col or "名称" not in col:
        raise HTTPException(400, "表头缺少必填列「供应商名称」或「名称」，请用模板")

    # 供应商名称 -> id 缓存（一次性载入现有）
    sres = await db.execute(select(models.Supplier.id, models.Supplier.name))
    sup_map = {n: i for i, n in sres.all()}

    created = 0
    suppliers_created = 0
    errors: list[str] = []
    for rn, row in enumerate(rows[1:], start=2):
        if row is None or all(c is None or str(c).strip() == "" for c in row):
            continue
        sup_name = _norm_str(cell(row, "供应商名称"))
        item_name = _norm_str(cell(row, "名称"))
        if not sup_name or not item_name:
            errors.append(f"第 {rn} 行：供应商名称/名称为空，已跳过")
            continue
        sid = sup_map.get(sup_name)
        if sid is None:
            s = models.Supplier(name=sup_name, status="active")
            db.add(s)
            await db.flush()
            sid = s.id
            sup_map[sup_name] = sid
            suppliers_created += 1
        qty = _norm_num(cell(row, "数量"))
        unit_price = _norm_num(cell(row, "单价"))
        recv = _norm_num(cell(row, "合计金额"))
        if recv is None and qty is not None and unit_price is not None:
            recv = round(qty * unit_price, 4)
        db.add(models.PurchaseItem(
            po_no=_norm_str(cell(row, "采购单号")),
            supplier_id=sid,
            delivery_date=_norm_date(cell(row, "下单日期")),
            project_code=_norm_str(cell(row, "订单编号")),
            item_name=item_name,
            spec=_norm_str(cell(row, "规格型号")),
            qty=qty, unit_price=unit_price, received_amount=recv or 0,
            delivery_note_no=_norm_str(cell(row, "送货单号")),
            expected_arrival=_norm_date(cell(row, "预计到货")),   # 🆕 选填；填了进入到期未到货每日提醒
            arrival_date=_norm_date(cell(row, "到货日期")),
            payment_method=_norm_str(cell(row, "付款方式")),
            invoice_date=_norm_date(cell(row, "开票日期")),
            invoice_amount=_norm_num(cell(row, "开票金额")) or 0,
            tax_rate=_norm_str(cell(row, "税率")),
            invoice_status=_norm_str(cell(row, "对账状态")) or "待对账",
            notes=_norm_str(cell(row, "备注")),
            buyer_id=current.id,
        ))
        created += 1
    await db.commit()
    return schemas.PurchaseImportResult(
        created=created, suppliers_created=suppliers_created,
        failed=len(errors), errors=errors[:50],
    )


# ==================== 🆕 #191 供应商档案 一键导入 ====================
_SUP_IMPORT_COLS = [
    "供应商名称*", "编码", "分类", "结算方式", "账期天数", "联系人",
    "电话", "地址", "税号", "开户行", "银行账号", "备注",
]


@router.get("/suppliers/import-template")
async def supplier_import_template(
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
):
    """下载供应商导入模板（.xlsx，含表头 + 示例行 + 填写说明）。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = Workbook()
    ws = wb.active
    ws.title = "供应商导入"
    ws.append(_SUP_IMPORT_COLS)
    hfill = PatternFill("solid", fgColor="E8F0FE")
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = hfill
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.append(["无锡示例金属制品有限公司", "GYS-001", "标准件", "月结", 30, "张三",
               "13800000000", "无锡市XX路1号", "91320200XXXXXXXXXX", "工商银行无锡支行",
               "1234567890123456789", "示例行，导入前请删除"])
    widths = [28, 12, 12, 10, 10, 10, 14, 26, 22, 22, 24, 20]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    ws.freeze_panes = "A2"
    ws2 = wb.create_sheet("填写说明")
    for line in [
        ["供应商档案导入说明"],
        [""],
        ["1. 带 * 的列为必填：供应商名称。其余列选填，后续可在供应商档案里补。"],
        ["2. 名称已存在的供应商：只补空缺字段（不会覆盖已维护的资料）；不存在则新建。"],
        ["3. 分类建议与「字典设置-供应商分类」里的取值一致（不一致也能导入，下拉里可能选不到）。"],
        ["4. 结算方式：现金 / 月结 / 无账期。账期天数只填数字（月结供应商务必填，资金面板按它算应付到期）。"],
        ["5. 第 2 行为示例，导入前请删除。可一次导入多家。"],
    ]:
        ws2.append(line)
    ws2["A1"].font = Font(bold=True, size=13)
    ws2.column_dimensions["A"].width = 80
    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)
    fname = "供应商导入模板.xlsx"
    return StreamingResponse(
        bio,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.post("/suppliers/import")
async def import_suppliers(
    file: UploadFile = File(...),
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 #191 一键导入供应商：按名称匹配——已存在只补空缺字段，不存在新建(建档人=导入人)。"""
    from openpyxl import load_workbook
    try:
        wb = load_workbook(BytesIO(await file.read()), data_only=True, read_only=True)
    except Exception:
        raise HTTPException(400, "无法解析该文件，请使用模板导出的 .xlsx")
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if len(rows) < 2:
        raise HTTPException(400, "文件为空或只有表头")
    header = [(_norm_str(c) or "").replace("*", "").strip() for c in rows[0]]
    col = {name: idx for idx, name in enumerate(header) if name}
    if "供应商名称" not in col:
        raise HTTPException(400, "表头缺少必填列「供应商名称」，请用模板")

    def cell(row, name):
        i = col.get(name)
        return row[i] if (i is not None and i < len(row)) else None

    sres = await db.execute(select(models.Supplier))
    sup_by_name = {x.name: x for x in sres.scalars().all()}
    field_map = [("编码", "code"), ("分类", "category"), ("结算方式", "settlement_type"),
                 ("联系人", "contact"), ("电话", "phone"), ("地址", "address"),
                 ("税号", "tax_no"), ("开户行", "bank_name"), ("银行账号", "bank_account"),
                 ("备注", "notes")]
    created = updated = 0
    errors: list[str] = []
    touched_sups: dict = {}   # 🆕 #426 本次导入改动过的供应商，导完同步默认收款账号
    for rn, row in enumerate(rows[1:], start=2):
        if row is None or all(c is None or str(c).strip() == "" for c in row):
            continue
        name = _norm_str(cell(row, "供应商名称"))
        if not name:
            errors.append(f"第 {rn} 行：供应商名称为空，已跳过")
            continue
        credit = _norm_num(cell(row, "账期天数"))
        sup = sup_by_name.get(name)
        if sup is None:
            sup = models.Supplier(name=name, status="active", created_by=current.id)
            db.add(sup)
            sup_by_name[name] = sup
            created += 1
            touched = True
        else:
            touched = False
        # 已存在只补空缺，不覆盖已维护资料
        for cn, attr in field_map:
            v = _norm_str(cell(row, cn))
            if v and not getattr(sup, attr, None):
                setattr(sup, attr, v)
                touched = True
        if credit is not None and sup.credit_days is None:
            sup.credit_days = int(credit)
            touched = True
        if touched and sup.id:
            updated += 1
        if touched:
            touched_sups[name] = sup
    # 🆕 #426：导入只补空缺的开户行/账号列 → 同步成默认收款账号（已有账号的供应商列非空、上面不会覆盖）
    await db.flush()
    for sup in touched_sups.values():
        if sup.bank_account:
            await _legacy_set_default_account(db, sup, sup.bank_name, sup.bank_account, allow_clear=False)
    await db.commit()
    msg = f"导入完成：新建 {created} 家、补全 {updated} 家"
    if errors:
        msg += f"；{len(errors)} 行跳过"
    return {"message": msg, "created": created, "updated": updated, "errors": errors[:20]}


def _ea_can_relock(u: models.User) -> bool:
    """谁能改已经填过的预计到货：采购主管 / 管理层。"""
    return u.has_role("buyer_lead", "admin", "manager")


def _check_ea_locked(item: models.PurchaseItem, new_ea: Optional[str], u: models.User) -> None:
    """🆕 反馈#378：预计到货**只让采购维护一次**，填过就不给自己改了。

    为什么要锁：这个日期是逾期提醒和催货的唯一基准（见 agent_router 的到货预警）。
    采购一路往后改，逾期就永远不会发生——提醒变成摆设，项目那头也永远等不到准信。
    真要改（供应商确实改期）走采购主管/管理层，改动照旧推通知留痕。

    只拦「已填 → 改成另一个值」。首次填、以及主管/管理层改，都放行。
    """
    old = (item.expected_arrival or "").strip() or None
    new = (new_ea or "").strip() or None
    if old and new != old and not _ea_can_relock(u):
        raise HTTPException(
            403, f"「{item.item_name}」的预计到货已填过（{old}），只能维护一次。"
                 f"供应商确实改期请找采购主管改，会留痕通知管理层。")


# 注意：本路由须在 PUT /items/{iid} 之前，否则 "batch-expected-arrival" 会被解析为 id 参数
@router.put("/items/batch-expected-arrival")
async def batch_expected_arrival(
    body: schemas.PurchaseBatchExpectedArrivalIn,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 反馈#297：批量修改预计到货日期（催货后供应商给了确定时间，逐条改太麻烦）。
    口径与单条编辑(PUT /items/{iid})完全一致：值有变化才回写来源清单「预计到货」列
    （复用同一 _writeback_sheet_row，清空日期则清空单元格），并推改期留痕通知给主管/管理层。"""
    if not body.ids:
        raise HTTPException(400, "请至少选择一条采购明细")
    new_ea = (body.expected_arrival or "").strip() or None
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id.in_(body.ids)))
    items = list(r.scalars().all())
    if _buyer_restricted(current):
        items = [i for i in items if i.buyer_id == current.id]
    if not items:
        raise HTTPException(404, "明细不存在或无权限")
    changed: list[tuple[int, Optional[str], str, Optional[str]]] = []   # (id, po_no, item_name, old_ea)
    for item in items:
        old_ea = item.expected_arrival or None
        if old_ea == new_ea:
            continue
        _check_ea_locked(item, new_ea, current)   # 🆕 #378 填过就不给采购自己改
        item.expected_arrival = new_ea
        if item.source_sheet_id and item.source_record_id:
            # 与单条编辑同一回写函数：保持项目详单「预计到货」列与采购明细一致
            wb = {c: (new_ea or "") for c in _ALL_EXPECTED_ARRIVAL_COLS}
            await _writeback_sheet_row(db, item.source_sheet_id, item.source_record_id, wb)
        changed.append((item.id, item.po_no, item.item_name, old_ea))
    await db.commit()
    # 改期留痕通知（事务提交后再推，避免幻影通知）；排除操作人本人
    # 🆕 #378 之后**首次填不推**：留痕针对的是"改期消音"，第一次填是正常下单动作，不是改期。
    #   历史数据里 195 条通知有 84 条是「由 未填 改为」——占 43%，纯噪音。
    #   而且 #378 已经把改期权收到采购主管/管理层，普通采购能做的只剩首次填，
    #   不滤掉的话等于每建一条采购明细就 ping 一次主管和管理层。
    #   （同 2026-07-26 收窄到货提醒的口径：信息太多等于没有信息。）
    uname = current.full_name or current.username
    for iid, po_no, item_name, old_ea in changed:
        if not old_ea:
            continue
        text = (f"【预计到货变更】采购单 {po_no or '（无单号）'}「{item_name}」预计到货日期"
                f"由 {old_ea} 改为 {new_ea or '已清空'}（操作人：{uname}）。")
        for role in ("buyer_lead", "manager", "admin"):
            await push_message(db, to_role=role, kind="warn", text=text,
                               biz_type="po_expected_changed", biz_id=iid,
                               exclude_user_ids={current.id})
    return {"updated": len(items), "changed": len(changed)}


@router.put("/items/{iid}", response_model=schemas.PurchaseItemOut)
async def update_item(
    iid: int,
    body: schemas.PurchaseItemUpdate,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id == iid))
    item = r.scalar_one_or_none()
    if not item:
        raise HTTPException(404, "明细不存在")
    if _buyer_restricted(current) and item.buyer_id != current.id:
        raise HTTPException(403, "无权编辑他人明细")
    data = body.model_dump(exclude_unset=True)
    data.pop("arrival_date", None)   # 防御：到货日期只允许仓库收货接口写入，采购编辑不能碰（防绕过收货停提醒）
    if "custom_values" in data:
        data["custom_values"] = await _clean_custom(db, data.get("custom_values"))
    # 🆕 预计到货改期留痕：回写来源清单「预计到货」列 + 通知主管/管理层（防"改期消音"无人知晓）
    old_ea = item.expected_arrival or None
    ea_touched = "expected_arrival" in data
    new_ea = ((data.get("expected_arrival") or "").strip() or None) if ea_touched else old_ea
    if ea_touched:
        _check_ea_locked(item, new_ea, current)   # 🆕 #378 填过就不给采购自己改
    # 🆕 金额审计(2026-09-09)：三道闸——
    #   ① 已请款/已付款的明细不能改供应商：明细 paid 会挂到新供应商、请款单还挂在旧供应商，两边对账单都错
    #   ② 改数量要先看仓库有没有被领走（同步到流水会不会负库存）
    #   ③ 手填「已付款」不能超过收货金额（下面 setattr 之后再判）
    if "supplier_id" in data and data["supplier_id"] is not None and data["supplier_id"] != item.supplier_id:
        linked = (await db.execute(select(func.count(models.PaymentRequestItem.id)).where(
            models.PaymentRequestItem.item_id == item.id))).scalar() or 0
        if linked or (item.paid_amount or 0) > 0:
            raise HTTPException(400, "该明细已有请款/付款记录，不能改供应商；请先处理对应请款单")
    if "qty" in data and data["qty"] is not None:
        await _check_qty_sync_stock(db, item, data["qty"])
    for k, v in data.items():
        setattr(item, k, v)
    if ("qty" in data or "unit_price" in data) and "received_amount" not in data:
        if item.qty and item.unit_price:
            item.received_amount = round(item.qty * item.unit_price, 4)
    if "paid_amount" in data and data["paid_amount"] is not None:
        _recv = item.received_amount or 0
        if _recv >= 0 and (item.paid_amount or 0) > _recv + 0.01:
            raise HTTPException(
                400, f"已付款 ¥{item.paid_amount:,.2f} 超过收货金额 ¥{_recv:,.2f}；整单一次付清请用「整单维护」记在首行")
    # 🆕 盈利改善1b·修真bug：先收货后补价 → 回写已生成的出入库流水。此前补价只更新
    #   PurchaseItem，收货时生成的 amount=NULL 的 wh_txn 永久无价，库存金额与项目材料成本双双偏低。
    if "qty" in data or "unit_price" in data or "received_amount" in data:
        await _sync_txn_amount(db, item)
    # 🆕 采购在明细里改「订单编号」，同样要跟到已生成的入库流水上（见 _sync_txn_project）
    if "project_code" in data:
        await _sync_txn_project(db, item)
    if ea_touched and new_ea != old_ea and item.source_sheet_id and item.source_record_id:
        # 回写来源清单「预计到货」列，保持项目详单与采购单一致（清空日期则清空单元格）
        wb = {c: (new_ea or "") for c in _ALL_EXPECTED_ARRIVAL_COLS}
        await _writeback_sheet_row(db, item.source_sheet_id, item.source_record_id, wb)
    _maybe_auto_reconcile(item)
    await db.commit()
    # 🆕 #378 之后**首次填不推**（old_ea 为空 = 正常下单动作，不是改期）。理由见批量接口那段。
    if ea_touched and new_ea != old_ea and old_ea:
        # 改期留痕通知（事务提交后再推，避免幻影通知）；排除操作人本人
        uname = current.full_name or current.username
        text = (f"【预计到货变更】采购单 {item.po_no or '（无单号）'}「{item.item_name}」预计到货日期"
                f"由 {old_ea} 改为 {new_ea or '已清空'}（操作人：{uname}）。")
        for role in ("buyer_lead", "manager", "admin"):
            await push_message(db, to_role=role, kind="warn", text=text,
                               biz_type="po_expected_changed", biz_id=item.id,
                               exclude_user_ids={current.id})
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id == iid))
    return _item_out(r.scalar_one())


@router.delete("/items/{iid}")
async def delete_item(
    iid: int,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """删除只删「采购明细」这一条记录本身，不会级联删除/冲正仓库入库或财务请款——
    如果链路已经走到那两边，直接物理删除会让仓库库存虚高、财务的钱对不上明细，所以直接拦截，
    要求先去对应模块走正常的撤销流程（仓库冲红 / 请款单处理），保证两边流水都有据可查。"""
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id == iid))
    item = r.scalar_one_or_none()
    if not item:
        raise HTTPException(404, "明细不存在")
    if _buyer_restricted(current) and item.buyer_id != current.id:
        raise HTTPException(403, "无权删除他人明细")
    if item.invoice_status in ("已对账", "已开票"):
        raise HTTPException(400, "已对账/已开票的明细不可删除")
    wh = await db.execute(select(models.WhTxn.id).where(
        models.WhTxn.purchase_item_id == iid, models.WhTxn.is_reversal == False,  # noqa: E712
        models.WhTxn.reversed == False))  # noqa: E712
    if wh.scalar_one_or_none():
        raise HTTPException(400, "该明细已收货入库，仓库库存已增加；请先到【仓库-出入库流水】把对应入库单冲红，再回来删除")
    pri = await db.execute(select(func.count(models.PaymentRequestItem.id)).where(
        models.PaymentRequestItem.item_id == iid))
    if pri.scalar():
        raise HTTPException(400, "该明细已被请款（含已批/已付），不可直接删除；请先到【请款记录】里处理对应请款单")
    # 🆕 金额审计：「整单维护/编辑」直接记的已付款不经请款单，上面那道查不到——钱付了明细却能删，供应商账上少一笔
    if (item.paid_amount or 0) > 0:
        raise HTTPException(400, f"该明细已记录付款 ¥{item.paid_amount:,.2f}，不可删除；请先把已付款改为 0")
    # 🆕 金额审计：冲红后原单+冲红单仍以 purchase_item_id 指向本明细（保留追溯），PG 下直接删会撞外键
    #   → 400「关联的数据不存在或被引用」，docstring 承诺的「先冲红再删」走不通（SQLite 不查外键，沙箱测不出）。
    #   删之前把这些流水的关联置空，流水本身留着。
    await db.execute(sa_update(models.WhTxn).where(models.WhTxn.purchase_item_id == iid)
                     .values(purchase_item_id=None))
    await db.delete(item)
    await db.commit()
    await write_audit(db, user=current, action="delete", target_type="purchase_item", target_id=iid,
                      detail=f"{item.po_no or ''} {item.item_name} qty={item.qty} recv={item.received_amount}")
    return {"ok": True}


# ==================== 采购收货（仓库）====================
# 🆕 #330 待收货曾被硬编码 limit(300) 截断：长周期订单排在最后先被丢掉，而三个搜索框又只在
#   「已加载的这 300 条」上做前端过滤，导致仓库搜供应商/物料/单号一律搜不到。放开上限 + 关键字下沉 SQL。
_RECV_LIMIT_DEFAULT = 2000
_RECV_LIMIT_MAX = 5000


@router.get("/receiving", response_model=List[schemas.PurchaseItemOut])
async def list_receiving(
    supplier_id: Optional[int] = Query(None),
    po_no: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None, description="🆕 #330 采购单号/项目编号 模糊匹配（后端过滤，穿透 limit）"),
    item_name: Optional[str] = Query(None, description="物料名称或规格（过滤后再分页）"),
    order_month: Optional[str] = Query(None, description="🆕 #330 下单月份 YYYY-MM"),
    received: bool = Query(False, description="False=待收货(默认) / True=已收货"),
    limit: int = Query(_RECV_LIMIT_DEFAULT, ge=1, le=_RECV_LIMIT_MAX),
    current: models.User = Depends(require_roles(*_RECEIVE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """采购收货清单：默认列出「待收货」明细（到货日期为空）供仓库确认收货、补送货单号/后填价格。"""
    stmt = select(models.PurchaseItem).order_by(
        models.PurchaseItem.po_no.desc().nullslast(),
        models.PurchaseItem.id.desc(),
    )
    if received:
        stmt = stmt.where(models.PurchaseItem.arrival_date.isnot(None))
    else:
        stmt = stmt.where(models.PurchaseItem.arrival_date.is_(None))
    if supplier_id:
        stmt = stmt.where(models.PurchaseItem.supplier_id == supplier_id)
    if po_no:
        stmt = stmt.where(models.PurchaseItem.po_no.ilike(f"%{po_no}%"))
    # 🆕 #330 一个框同时匹配采购单号/项目编号（与前端 #315 同口径，只是挪到后端才能穿透 limit）。
    #   第三个分支不能省：#253 那批明细自己的 project_code 是空的，页面上的项目编号是下面
    #   从来源清单回溯出来的——只比对存量字段的话，这些行会在 SQL 阶段就被筛掉（前端过滤时代能搜到）。
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        from_sheet = (select(models.Datasheet.id)
                      .join(models.Project, models.Project.id == models.Datasheet.project_id)
                      .where(models.Project.code.ilike(kw)))
        stmt = stmt.where(or_(models.PurchaseItem.po_no.ilike(kw),
                              models.PurchaseItem.project_code.ilike(kw),
                              models.PurchaseItem.source_sheet_id.in_(from_sheet)))
    if item_name and item_name.strip():
        material_kw = f"%{item_name.strip()}%"
        stmt = stmt.where(or_(models.PurchaseItem.item_name.ilike(material_kw),
                              models.PurchaseItem.spec.ilike(material_kw)))
    if order_month and order_month.strip():
        stmt = stmt.where(models.PurchaseItem.delivery_date.startswith(order_month.strip()))
    r = await db.execute(stmt.limit(limit))
    items = list(r.scalars().all())
    outs = [_item_out(i) for i in items]
    # 🆕 #253：订单编号(project_code)为空、但来自项目清单的明细，回溯来源表所属项目编号补显示
    #   （外协/加工件下单时未带项目号，仓库收货看不到属于哪个项目/加工订单）
    need_sheets = {i.source_sheet_id for i in items
                   if i.source_sheet_id and not (i.project_code or "").strip()}
    if need_sheets:
        dsr = await db.execute(select(models.Datasheet.id, models.Datasheet.project_id)
                               .where(models.Datasheet.id.in_(need_sheets)))
        proj_by_sheet = {sid: pid for sid, pid in dsr.all() if pid}
        pids = set(proj_by_sheet.values())
        code_by_pid = {}
        if pids:
            pr = await db.execute(select(models.Project.id, models.Project.code)
                                  .where(models.Project.id.in_(pids)))
            code_by_pid = {pid: code for pid, code in pr.all()}
        code_by_item = {}
        for i in items:
            if i.source_sheet_id and not (i.project_code or "").strip():
                code = code_by_pid.get(proj_by_sheet.get(i.source_sheet_id))
                if code:
                    code_by_item[i.id] = code
        for o in outs:
            if not (o.project_code or "").strip() and o.id in code_by_item:
                o.project_code = code_by_item[o.id]
    # 🆕 需求十四：附上各明细的收货单数量
    if outs:
        rc = await db.execute(
            select(models.Attachment.biz_id, func.count(models.Attachment.id))
            .where(models.Attachment.biz_type == "receipt_doc",
                   models.Attachment.biz_id.in_([o.id for o in outs]))
            .group_by(models.Attachment.biz_id))
        cnt = {bid: c for bid, c in rc.all()}
        for o in outs:
            o.receipt_count = cnt.get(o.id, 0)
    return outs


@router.get("/receiving/meta")
async def receiving_meta(
    current: models.User = Depends(require_roles(*_RECEIVE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 #330 收货页元数据：待收货/已收货的**真实**条数 + 两个视图各自的**全量**供应商下拉。
    此前徽标数直接取被截断列表的 length（永远 ≤300，看着像"只有 300 条"），
    供应商下拉也只从那 300 条去重，长周期供应商根本不出现在选项里——
    等于唯一能穿透截断的筛选维度自己也被截断了。这里两项都独立查，不受列表 limit 影响。"""
    async def _count(pending: bool) -> int:
        q = select(func.count(models.PurchaseItem.id)).where(
            models.PurchaseItem.arrival_date.is_(None) if pending
            else models.PurchaseItem.arrival_date.isnot(None))
        return (await db.execute(q)).scalar() or 0

    async def _suppliers(pending: bool):
        q = (select(models.Supplier.id, models.Supplier.name)
             .join(models.PurchaseItem, models.PurchaseItem.supplier_id == models.Supplier.id)
             .where(models.PurchaseItem.arrival_date.is_(None) if pending
                    else models.PurchaseItem.arrival_date.isnot(None))
             .distinct().order_by(models.Supplier.name))
        return [{"id": sid, "name": name} for sid, name in (await db.execute(q)).all()]

    return {
        "pending_count": await _count(True),
        "received_count": await _count(False),
        "pending_suppliers": await _suppliers(True),
        "received_suppliers": await _suppliers(False),
        "limit": _RECV_LIMIT_DEFAULT,
    }


async def _finish_receive(db: AsyncSession, item: models.PurchaseItem,
                          arrival_date: str, current: models.User) -> None:
    """收货共同尾部：回写清单(到货日期/进度/仓库签字) → 自动入库 → 自动对账。"""
    if item.source_sheet_id and item.source_record_id:
        wb = {"进度": "已到货"}
        for c in _ALL_ARRIVAL_COLS:
            wb[c] = arrival_date
        for c in _ALL_WH_SIGN_COLS:
            wb[c] = (current.full_name or current.username)
        # 🆕 #250 库位回写：收货填的库位写回清单「库位」列（此前只回写日期/签字，库位一直空）
        if item.stock_location:
            for c in _ALL_WH_LOC_COLS:
                wb[c] = item.stock_location
        await _writeback_sheet_row(db, item.source_sheet_id, item.source_record_id, wb)
    await _auto_stock_in(db, item, current)
    # 🆕 #329 仓库在「已收货」页签点「修改」改价时，_auto_stock_in 幂等直接 return，流水金额会停在旧价；
    #   这里统一回写，保证「采购明细收货金额」与「库存/项目材料成本」始终同一个数。
    await _sync_txn_amount(db, item)
    # 🆕 同理：仓库在收货弹窗里补/改「订单编号」，幂等的 _auto_stock_in 也不会重新过账，
    #   流水的 project_id 会停在旧值——这批料就永远出现在错的项目（或哪个项目都不出现）。
    await _sync_txn_project(db, item)
    _maybe_auto_reconcile(item)


@router.put("/items/{iid}/receive", response_model=schemas.PurchaseItemOut)
async def receive_item(
    iid: int,
    body: schemas.PurchaseReceiveIn,
    current: models.User = Depends(require_roles(*_RECEIVE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """仓库收货：填送货单号 + 到货日期（后填价格流程一并补单价/收货金额）。
    到货日期一填即视为已收货。"""
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id == iid))
    item = r.scalar_one_or_none()
    if not item:
        raise HTTPException(404, "明细不存在")
    if not body.arrival_date:
        raise HTTPException(400, "请填写到货日期")
    item.delivery_note_no = body.delivery_note_no
    item.arrival_date = body.arrival_date
    # 🆕 #204 库位改由仓库收货时填（取代采购下单填）；填了才写，不覆盖已有为空
    _loc = (body.stock_location or "").strip() or None
    if _loc:
        item.stock_location = _loc
    # 🆕 #253 订单编号：手工采购单没带项目号的，仓库收货时补/改（放在入库前，入库流水也能挂上项目）
    if body.project_code is not None:
        item.project_code = (body.project_code or "").strip() or None
    if body.unit_price is not None:
        item.unit_price = body.unit_price
    if body.received_amount is not None:
        item.received_amount = body.received_amount
    elif item.qty and item.unit_price:
        item.received_amount = round(item.qty * item.unit_price, 4)
    await _finish_receive(db, item, body.arrival_date, current)
    await db.commit()
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id == iid))
    return _item_out(r.scalar_one())


@router.post("/items/receive-batch", response_model=List[schemas.PurchaseItemOut])
async def receive_batch(
    body: schemas.BatchReceiveIn,
    current: models.User = Depends(require_roles(*_RECEIVE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 需求四：合并零件收货——一次收多条明细。两种填价方式：
    - 合并总价(total_amount)：按各行数量权重把总价分摊到 received_amount，单价=金额÷数量；
    - 逐行(lines)：各行分别填 单价/收货金额。
    公共：填送货单号 + 到货日期 → 自动入库 + 回写清单。

    🆕 反馈#375/#376「合并收货会把不同项目编号的物料分派到对应项目吗」——**原来不会，
    而且更糟**：整批一个 project_code 会把每一行原有的编号**全覆盖成同一个**
    （同一供应商一车拉来三个项目的料，收完货全挂到一个项目上，另两个项目的料
     在自己的物料需求里永远不出现、成本也永远归不上去）。
    现在：逐行 `lines[].project_code` 优先；整批 `project_code` 只当**兜底**填空行，
    不再覆盖已有编号。前端在弹窗里把每行的编号带出来、可逐行改。"""
    if not body.arrival_date:
        raise HTTPException(400, "请填写到货日期")
    if not body.item_ids:
        raise HTTPException(400, "请选择要收货的明细")
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id.in_(body.item_ids)))
    got = {i.id: i for i in r.scalars().all()}
    ordered = [got[i] for i in body.item_ids if i in got]
    if not ordered:
        raise HTTPException(404, "明细不存在")
    if body.total_amount is not None:
        # 合并总价按数量权重分摊，末行兜余数保证合计精确
        weights = [(it.qty or 0) for it in ordered]
        wsum = sum(weights)
        n = len(ordered)
        allocated = 0.0
        for idx, it in enumerate(ordered):
            if idx == n - 1:
                share = round(body.total_amount - allocated, 2)
            else:
                share = (round(body.total_amount * (weights[idx] / wsum), 2)
                         if wsum > 0 else round(body.total_amount / n, 2))
                allocated += share
            it.received_amount = share
            it.unit_price = round(share / it.qty, 4) if it.qty else None
    else:
        line_map = {ln.item_id: ln for ln in body.lines}
        for it in ordered:
            ln = line_map.get(it.id)
            if not ln:
                continue
            if ln.unit_price is not None:
                it.unit_price = ln.unit_price
            if ln.received_amount is not None:
                it.received_amount = ln.received_amount
            elif it.qty and it.unit_price:
                it.received_amount = round(it.qty * it.unit_price, 4)
    _loc = (body.stock_location or "").strip() or None   # 🆕 #204 整批一个库位,仓库收货时填
    _pcode = (body.project_code or "").strip() or None    # 🆕 #253 整批订单编号(现在只兜底填空)
    line_pcode = {ln.item_id: ln.project_code for ln in body.lines
                  if ln.project_code is not None}         # 🆕 #376 逐行订单编号
    for it in ordered:
        it.delivery_note_no = body.delivery_note_no
        it.arrival_date = body.arrival_date
        if _loc:
            it.stock_location = _loc
        # 🆕 #376 分派优先级：逐行填的 > 明细上原有的 > 整批兜底。
        #   ⚠️ 整批编号**只填空行**。老逻辑是无条件覆盖，一车三个项目的料收完全挂到一个项目上。
        if it.id in line_pcode:
            it.project_code = (line_pcode[it.id] or "").strip() or None
        elif _pcode and not (it.project_code or "").strip():
            it.project_code = _pcode
        await _finish_receive(db, it, body.arrival_date, current)
    await db.commit()
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id.in_(body.item_ids)))
    return [_item_out(i) for i in r.scalars().all()]


# ==================== 🆕 需求十四：采购收货单（图片）上传 ====================
@router.post("/items/{iid}/receipt", response_model=schemas.AttachmentOut)
async def upload_receipt(
    iid: int,
    file: UploadFile = File(...),
    current: models.User = Depends(require_roles(*_RECEIVE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """仓库收货时上传收货单（图片/PDF），按采购明细归档。"""
    item = (await db.execute(select(models.PurchaseItem).where(
        models.PurchaseItem.id == iid))).scalar_one_or_none()
    if not item:
        raise HTTPException(404, "明细不存在")
    from .attachments_router import save_upload
    att = await save_upload(db, file, biz_type="receipt_doc", biz_id=iid, user=current)
    await db.commit()
    await db.refresh(att)
    return schemas.AttachmentOut.model_validate(att)


@router.get("/items/{iid}/receipts", response_model=List[schemas.AttachmentOut])
async def list_receipts(
    iid: int,
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES, *_RECEIVE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    # 越权修复：受限采购员只能看自己明细的收货单附件（仓库角色不受限，需正常收货）
    if _buyer_restricted(current):
        it = (await db.execute(select(models.PurchaseItem.buyer_id).where(
            models.PurchaseItem.id == iid))).scalar_one_or_none()
        if it != current.id:
            raise HTTPException(403, "无权查看该明细的收货单")
    r = await db.execute(select(models.Attachment).where(
        models.Attachment.biz_type == "receipt_doc",
        models.Attachment.biz_id == iid).order_by(models.Attachment.id.desc()))
    return [schemas.AttachmentOut.model_validate(a) for a in r.scalars().all()]


@router.post("/items/batch-invoice")
async def batch_invoice(
    body: schemas.BatchInvoiceIn,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    r = await db.execute(
        select(models.PurchaseItem).where(models.PurchaseItem.id.in_(body.item_ids))
    )
    items = r.scalars().all()
    # 越权修复：受限采购员只能对本人明细批量开票（与 /items/set-invoice-no 一致，防篡改他人开票状态/金额）
    if _buyer_restricted(current):
        items = [i for i in items if i.buyer_id == current.id]
    # 🆕 #100 对账后合计开票：合计开票金额按各明细「收货金额」比例分摊到 invoice_amount，
    #     收货额全为 0 时均摊；末条兜余数，保证分摊合计精确等于填入的合计开票金额。
    amt = body.invoice_amount
    total_received = sum(float(i.received_amount or 0) for i in items)
    n = len(items)
    allocated = 0.0
    for idx, item in enumerate(items):
        item.invoice_status = "已开票"
        if body.invoice_date:
            item.invoice_date = body.invoice_date
        # 🆕 金额审计：只改状态不给金额时，开票金额默认=收货金额（与 set_invoice_no「开票金额=各行收货金额」同口径）。
        #   原来金额停在 0：列表显示「已开票」，账目一览却把整单算成「待开票」，两页对不上。
        if amt is None and not item.invoice_amount:
            item.invoice_amount = round(float(item.received_amount or 0), 2)
        if amt is not None:
            if idx == n - 1:
                item.invoice_amount = round(amt - allocated, 2)
            else:
                share = round(amt * float(item.received_amount or 0) / total_received, 2) if total_received > 0 else round(amt / n, 2)
                item.invoice_amount = share
                allocated += share
    await db.commit()
    return {"updated": len(items)}


@router.post("/items/set-group-summary")
async def set_group_summary(
    body: schemas.GroupSummaryIn,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 #4 合并父行整单维护(不分摊)：开票金额/已付款作为整单总额记在**首行**(其余对应字段置0，
    保证合并父行/账目的汇总合计=所填总额)；对账状态套用到**所有**子行。空字段不改。仅本人明细(受限时)。"""
    if not body.item_ids:
        raise HTTPException(400, "请选择合并单的明细")
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id.in_(body.item_ids)))
    got = {i.id: i for i in r.scalars().all()}
    items = [got[i] for i in body.item_ids if i in got]
    if _buyer_restricted(current):
        items = [i for i in items if i.buyer_id == current.id]
    if not items:
        raise HTTPException(404, "明细不存在或无权限")
    if len({i.supplier_id for i in items}) > 1:
        raise HTTPException(400, "跨供应商不能一起维护")
    # 🆕 金额审计(2026-09-09)：整单已付不能超过整单收货金额——生产上 TH20260724-025 收货 15 记成已付 30，
    #   供应商欠款算成负数被 overview 的 max(0) 藏掉。开票金额不卡（发票含税/运费可能略高于收货额）。
    if body.paid_amount is not None:
        _recv_total = sum(float(i.received_amount or 0) for i in items)
        if _recv_total >= 0 and body.paid_amount > _recv_total + 0.01:
            raise HTTPException(
                400, f"已付款 ¥{body.paid_amount:,.2f} 超过所选明细收货金额合计 ¥{_recv_total:,.2f}，请核对")
    if body.invoice_status and body.invoice_status not in ("待对账", "已对账", "已开票"):
        raise HTTPException(400, "对账状态只能是 待对账/已对账/已开票")
    for idx, it in enumerate(items):
        if body.invoice_amount is not None:
            it.invoice_amount = round(body.invoice_amount, 2) if idx == 0 else 0
        if body.paid_amount is not None:
            it.paid_amount = round(body.paid_amount, 2) if idx == 0 else 0
            it.paid_date = body.paid_date if idx == 0 else it.paid_date
        if body.invoice_status:
            it.invoice_status = body.invoice_status
    await db.commit()
    await write_audit(db, user=current, action="set_group_summary", target_type="purchase_item",
                      target_id=None, detail=f"整单维护 {len(items)} 条")
    return {"updated": len(items)}


def _check_invoice_receipts(items: list[models.PurchaseItem]) -> None:
    # #2：收货金额为 0 的零件不能参与合并开票（发票总额必须 = Σ收货金额）。
    # 🆕 反馈#407：老文案说「尚未收货」，但生产上更常见的是**已到货、只是没填金额**
    #    （全库 156 条，其中 155 条连单价都没有），提出人签收过、看到"尚未收货"只会觉得系统在胡说。
    #    而且只报个数不报是哪几项——她一次勾 22 条跨 6 张单，根本找不出来。
    #    这里跟前端同口径：分清两种、点名到具体零件。
    def _label(i: models.PurchaseItem) -> str:
        tail = i.project_code or i.po_no or "无编号"
        return f"{i.item_name}{('·' + i.spec) if i.spec else ''}（{tail}）"

    not_arrived = [i for i in items
                   if not (i.arrival_date or "").strip() and not (i.received_amount or 0)]
    # 🆕 反馈#448（王芹）：整单只填了总价时，合并单里其余零件行金额是 0，老规则逐行拦
    #   「已到货但没填收货金额」，导致整单维护不了发票。现在：**同一采购单号(po_no)内
    #   只要有一行填了金额**，其余到货的 0 金额行就按 ¥0 计入放行；单行/无采购单号的
    #   散单仍按 #407 口径拦（0 元没法算进发票总额）。没到货也没金额的照旧拦。
    _po_amt: dict[str, float] = {}
    for i in items:
        po = (i.po_no or "").strip()
        if po and (i.received_amount or 0):
            _po_amt[po] = _po_amt.get(po, 0.0) + float(i.received_amount or 0)

    def _covered(i: models.PurchaseItem) -> bool:
        po = (i.po_no or "").strip()
        return bool(po and _po_amt.get(po))

    no_amount = [i for i in items
                 if (i.arrival_date or "").strip() and not (i.received_amount or 0)
                 and not _covered(i)]
    if no_amount or not_arrived:
        segs = []
        if no_amount:
            segs.append(f"{len(no_amount)} 项已到货但没填收货金额（去这几行「编辑」补单价或收货金额）："
                        + "、".join(_label(i) for i in no_amount[:8])
                        + (f" 等 {len(no_amount)} 项" if len(no_amount) > 8 else ""))
        if not_arrived:
            segs.append(f"{len(not_arrived)} 项还没收货（先去「采购收货」收掉）："
                        + "、".join(_label(i) for i in not_arrived[:8])
                        + (f" 等 {len(not_arrived)} 项" if len(not_arrived) > 8 else ""))
        raise HTTPException(400, "；".join(segs))


@router.post("/items/set-invoice-no")
async def set_invoice_no(
    body: schemas.SetInvoiceNoIn,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 需求十三：对多个零件统一维护同一开票号；每行开票金额=该行收货金额，置「已开票」。"""
    ino = body.invoice_no.strip()
    if not ino:
        raise HTTPException(400, "请填写开票号")
    if not body.item_ids:
        raise HTTPException(400, "请至少选择一条采购明细")
    r = await db.execute(select(models.PurchaseItem).where(models.PurchaseItem.id.in_(body.item_ids)))
    items = r.scalars().all()
    if _buyer_restricted(current):
        items = [i for i in items if i.buyer_id == current.id]
    if not items:
        raise HTTPException(404, "明细不存在或无权限")
    # #170：一个开票号=一张发票=一个供应商，禁止跨供应商批量盖同号（前端也拦，这里兜底）
    if len({i.supplier_id for i in items}) > 1:
        raise HTTPException(400, "跨供应商不能一起维护开票号（一个开票号=一张发票=一个供应商）")
    _check_invoice_receipts(items)
    # #2：合并开票金额(发票总额)必须与Σ勾选零件收货金额一致（≤1分误差）才放行
    recv_total = round(sum(i.received_amount or 0 for i in items), 2)
    if body.invoice_amount is not None and abs(round(body.invoice_amount, 2) - recv_total) > 0.01:
        raise HTTPException(400, f"合并开票金额 {round(body.invoice_amount, 2)} 与勾选零件收货金额合计 {recv_total} 不一致，无法开票")
    # 开票日期：合并开票必然有开票日期，未传则默认今天——必须同步到每个零件(修:原来选填留空则不同步)
    inv_date = (body.invoice_date or "").strip() or _date.today().isoformat()
    for item in items:
        item.invoice_no = ino
        item.invoice_amount = item.received_amount or 0   # 每个零件开票金额=各自收货金额
        item.invoice_status = "已开票"
        item.invoice_date = inv_date                      # 总是同步开票日期到每个零件
    await db.commit()
    await write_audit(db, user=current, action="set_invoice_no", target_type="purchase_item",
                      target_id=None, detail=f"开票号 {ino} → {len(items)} 条明细")
    return {"updated": len(items), "invoice_no": ino}


# ==================== 多单对账、发票维护（#468） ====================

def _maintenance_query(current: models.User, *columns):
    item = models.PurchaseItem
    stmt = select(*columns)
    if _buyer_restricted(current):
        stmt = stmt.where(item.buyer_id == current.id)
    return stmt


def _maintenance_group_key(it: models.PurchaseItem):
    # 无单号的历史明细各自成组；同单已有多票、或同票存在不同日期时分别预填。
    po = it.po_no if (it.po_no or "").strip() else it.id
    return it.supplier_id, po, (it.invoice_no or "").strip(), (it.invoice_date or "").strip()


def _maintenance_revision(rows: list[models.PurchaseItem], order_ids: Optional[list[int]] = None) -> str:
    # 明细按主键排序。整单选择还核对可见成员，预览之后追加或移出零件须重新确认。
    snapshot = [(it.id, it.supplier_id, it.po_no, it.item_name, it.received_amount, it.arrival_date,
                 it.invoice_status, it.invoice_no, it.invoice_date, it.invoice_amount) for it in rows]
    digest = sha256(json.dumps([order_ids, snapshot], separators=(",", ":")).encode()).hexdigest()
    return ("o" if order_ids is not None else "i") + digest


def _maintenance_total(amounts: Iterable[float]) -> Decimal:
    return round(sum((Decimal(str(amount or 0)) for amount in amounts), Decimal(0)), 2)


@router.post("/items/batch-maintenance-preview")
async def batch_maintenance_preview(
    body: schemas.PurchaseMaintenanceSelection,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    item = models.PurchaseItem
    ids = set(body.item_ids)
    orders = {(order.supplier_id, order.po_no) for order in body.orders}
    if not ids and not orders:
        raise HTTPException(400, "请先勾选采购单或明细")
    if any(not po.strip() for _, po in orders):
        raise HTTPException(400, "无采购单号的明细请逐行勾选")
    criteria = []
    if ids:
        criteria.append(item.id.in_(ids))
    if orders:
        criteria.append(tuple_(item.supplier_id, item.po_no).in_(orders))
    stmt = _maintenance_query(current, item).where(or_(*criteria)).order_by(item.id)
    rows = (await db.scalars(stmt)).all()
    if not ids.issubset({it.id for it in rows}):
        raise HTTPException(404, "所选采购明细不存在或无权维护，请重新选择")
    groups = defaultdict(list)
    order_ids = defaultdict(list)
    for it in rows:
        groups[_maintenance_group_key(it)].append(it)
        order_ids[(it.supplier_id, it.po_no)].append(it.id)
    if not orders.issubset(order_ids):
        raise HTTPException(404, "所选采购单不存在或无权维护，请重新选择")

    preview = []
    for (_, _, invoice_no, invoice_date), members in groups.items():
        first = members[0]
        order_key = (first.supplier_id, first.po_no)
        whole_order = order_key in orders
        preview.append({
            "supplier_id": first.supplier_id, "supplier_name": first.supplier.name if first.supplier else "",
            "po_no": first.po_no if (first.po_no or "").strip() else None,
            "item_ids": [it.id for it in members], "item_names": [it.item_name for it in members],
            "received_amount": float(_maintenance_total(it.received_amount for it in members)),
            "invoice_amount": float(_maintenance_total(it.invoice_amount for it in members)),
            "invoice_no": invoice_no or None, "invoice_date": invoice_date or None,
            "pending_count": sum(it.invoice_status == "待对账" for it in members),
            "whole_order": whole_order,
            "revision": _maintenance_revision(members, order_ids[order_key] if whole_order else None),
        })
    return {"groups": preview}


async def _locked_maintenance_groups(
    db: AsyncSession, current: models.User, groups: list[schemas.PurchaseMaintenanceGroup],
) -> list[list[models.PurchaseItem]]:
    item = models.PurchaseItem
    ids = [iid for group in groups for iid in group.item_ids]
    if len(ids) != len(set(ids)):
        raise HTTPException(400, "同一条采购明细被重复提交，请重新选择")
    # PurchaseItem 默认外连接供应商和采购员。PG 只锁定待维护的明细，按主键排序避免交叉锁。
    stmt = _maintenance_query(current, item).where(item.id.in_(ids)).order_by(item.id).with_for_update(of=item)
    rows = {it.id: it for it in (await db.scalars(stmt)).all()}
    if len(rows) != len(ids):
        raise HTTPException(404, "所选采购明细不存在或无权维护，请重新选择")

    selected = [[rows[iid] for iid in sorted(group.item_ids)] for group in groups]
    orders = {(members[0].supplier_id, members[0].po_no)
              for group, members in zip(groups, selected) if group.revision.startswith("o")}
    order_ids = defaultdict(list)
    if orders:
        stmt = _maintenance_query(current, item.supplier_id, item.po_no, item.id).where(
            tuple_(item.supplier_id, item.po_no).in_(orders)).order_by(item.id)
        for supplier_id, po_no, iid in (await db.execute(stmt)).all():
            order_ids[(supplier_id, po_no)].append(iid)

    for group, members in zip(groups, selected):
        if len({_maintenance_group_key(it) for it in members}) != 1:
            raise HTTPException(409, "所选明细的采购单或发票已变化，请重新打开核对")
        order_key = (members[0].supplier_id, members[0].po_no)
        member_ids = order_ids[order_key] if group.revision.startswith("o") else None
        if group.revision != _maintenance_revision(members, member_ids):
            raise HTTPException(409, "采购明细在预览后已变化，请重新打开核对")
    return selected


@router.post("/items/batch-reconcile")
async def batch_reconcile(
    body: schemas.PurchaseBatchReconcileIn,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    selected = await _locked_maintenance_groups(db, current, body.groups)
    updated_ids = []
    for members in selected:
        for it in members:
            if it.invoice_status == "待对账":
                it.invoice_status = "已对账"
                updated_ids.append(it.id)
    if updated_ids:
        db.add(models.AuditLog(user_id=current.id, username=current.username, action="batch_reconcile",
                               target_type="purchase_item", detail=f"批量对账：明细 {updated_ids}"))
    await db.commit()
    return {"updated": len(updated_ids), "skipped": sum(map(len, selected)) - len(updated_ids)}


@router.post("/items/batch-maintain-invoices")
async def batch_maintain_invoices(
    body: schemas.PurchaseBatchMaintainInvoicesIn,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    selected = await _locked_maintenance_groups(db, current, body.groups)
    suppliers_by_invoice = {}
    updated = 0
    audit_details = []
    for group, members in zip(body.groups, selected):
        invoice_no = group.invoice_no.strip()
        if not invoice_no:
            raise HTTPException(400, "请填写开票号")
        first = members[0]
        if suppliers_by_invoice.setdefault(invoice_no, first.supplier_id) != first.supplier_id:
            raise HTTPException(400, f"开票号 {invoice_no} 被用于不同供应商，请核对")

        amount = group.invoice_amount
        old_amounts = [it.invoice_amount or 0 for it in members]
        amounts = old_amounts
        amount_changed = amount != _maintenance_total(old_amounts)
        # 已有发票仅更正票号、日期，保留历史单据的各行原额（包括整单金额只记首行的情况）。
        if not (first.invoice_no or "").strip() or amount_changed:
            _check_invoice_receipts(members)
        if amount_changed:
            received = [it.received_amount or 0 for it in members]
            # 票面与实收相符逐行登实收；有税费等差额时沿用整单维护，总额只计一次。
            if amount == _maintenance_total(received):
                amounts = received
            else:
                amounts = [float(amount)] + [0] * (len(members) - 1)
        invoice_date = group.invoice_date.isoformat()
        changed_ids = []
        for it, line_amount in zip(members, amounts):
            values = invoice_no, invoice_date, line_amount, "已开票"
            if (it.invoice_no, it.invoice_date, it.invoice_amount, it.invoice_status) != values:
                it.invoice_no, it.invoice_date, it.invoice_amount, it.invoice_status = values
                changed_ids.append(it.id)
        if changed_ids:
            audit_details.append(f"{first.po_no or '无单号'} 明细 {changed_ids}，"
                                 f"票号 {invoice_no}，日期 {invoice_date}，本组金额 {amount:.2f}")
            updated += len(changed_ids)
    if audit_details:
        db.add(models.AuditLog(user_id=current.id, username=current.username, action="batch_maintain_invoices",
                               target_type="purchase_item", detail="；".join(audit_details)))
    await db.commit()
    return {"updated": updated, "skipped": sum(map(len, selected)) - updated}


# ==================== 供应商账目一览 ====================

@router.get("/statements", response_model=schemas.SupplierStatementList)
async def supplier_statements(
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    r = await db.execute(select(models.Supplier).order_by(models.Supplier.name))
    all_suppliers = r.scalars().all()

    ob_r = await db.execute(select(models.SupplierOpeningBalance))
    ob_objs = {ob.supplier_id: ob for ob in ob_r.scalars().all()}
    ob_map = {sid_: (ob.outstanding_amount or 0) for sid_, ob in ob_objs.items()}

    item_r = await db.execute(select(models.PurchaseItem))
    items = item_r.scalars().all()

    # 越权修复：受限采购员的每行金额与合计只能按本人明细汇总——否则同一(共享)供应商上
    # 其他采购员的收货/开票/已付金额会经该行汇总泄漏(原代码只用 my_sids 决定"哪几行出现"，
    # 加总却用了全量 items，导致列表合计 > 下钻明细合计，自相矛盾)。
    restricted = _buyer_restricted(current)
    # 需求六：受限采购员账目**只列本人新增的供应商**(created_by==本人),别人建/无归属的都不显示;
    #   每行金额仍只按本人明细(buyer_id==本人)汇总,不泄漏他人金额。
    my_sids: Optional[set] = None
    if restricted:
        my_sids = {s.id for s in all_suppliers if s.created_by == current.id}
    # 🆕 应付口径（2026-09-09 老板定，见 _ap_bucket）：到货才算应付；期初 balance_date 之前的明细不再累计；
    #   未到货但已付的钱单列「预付」、未到货的订单额单列「未到货」——两者都不进欠款。
    grp: dict = defaultdict(lambda: {"received": 0.0, "invoice": 0.0, "paid": 0.0,
                                     "prepaid": 0.0, "pending": 0.0, "count": 0})
    for i in items:
        if restricted and i.buyer_id != current.id:
            continue
        g = grp[i.supplier_id]
        g["count"] += 1
        b = _ap_bucket(i, ob_objs.get(i.supplier_id))
        if b == "ap":
            g["received"] += i.received_amount or 0
            g["invoice"] += i.invoice_amount or 0
            g["paid"] += i.paid_amount or 0
        elif b == "pre":
            g["pending"] += i.received_amount or 0
            g["prepaid"] += i.paid_amount or 0

    rows = []
    total_opening = total_received = total_paid = total_outstanding = 0.0
    total_prepaid = total_pending = 0.0
    for s in all_suppliers:
        if my_sids is not None and s.id not in my_sids:
            continue
        g = grp.get(s.id, {"received": 0.0, "invoice": 0.0, "paid": 0.0, "prepaid": 0.0, "pending": 0.0, "count": 0})
        ob = ob_map.get(s.id, 0.0)
        outstanding = round(ob + g["received"] - g["paid"], 2)
        uninvoiced = round(g["received"] - g["invoice"], 2)
        rows.append(schemas.SupplierStatementRow(
            supplier_id=s.id, supplier_name=s.name, category=s.category,
            settlement_type=s.settlement_type, credit_days=s.credit_days,
            opening_balance=ob, received_total=round(g["received"], 2),
            invoice_total=round(g["invoice"], 2), paid_total=round(g["paid"], 2),
            outstanding=outstanding, uninvoiced=uninvoiced,
            prepaid_total=round(g["prepaid"], 2), pending_total=round(g["pending"], 2),
            item_count=g["count"],
        ))
        total_opening += ob
        total_received += g["received"]
        total_paid += g["paid"]
        total_outstanding += outstanding
        total_prepaid += g["prepaid"]
        total_pending += g["pending"]

    return schemas.SupplierStatementList(
        rows=rows, total_opening=round(total_opening, 2),
        total_received=round(total_received, 2), total_paid=round(total_paid, 2),
        total_outstanding=round(total_outstanding, 2),
        total_prepaid=round(total_prepaid, 2), total_pending=round(total_pending, 2),
        note="欠款 = 期初 + 已到货收货金额 − 已到货已付；未到货的订单额与预付款单列，不计欠款；期初日期之前的明细不累计",
    )


def _ap_bucket(item, ob) -> str:
    """🆕 应付口径（2026-09-09 老板定）——每条采购明细归三档之一：
      'ob'  下单日期 ≤ 该供应商期初余额的 balance_date：这笔钱已含在期初里，不再累计（否则重复，腾丰就多了 ¥12,492）
      'pre' 期初之后、**未到货**：只是订单/预付，不算应付（付了款的记「预付」，订单额记「未到货」）
      'ap'  期初之后、已到货：计入收货/开票/已付/欠款
    ⚠️ received_amount 下单时就等于订单金额（不是"收货后才有"），所以"到没到货"只能看 arrival_date。
    账目一览 / 对账单导出 / 汇总报表 KPI / 明细页欠款 四处共用，别各写一份。"""
    from ..payables import is_before_opening   # 🆕 2026-09-29 期初判定收到一处，资金面板也用它
    if is_before_opening(item, ob):
        return "ob"
    return "ap" if item.arrival_date else "pre"


@router.get("/statements/{sid}/detail", response_model=List[schemas.PurchaseItemOut])
async def supplier_statement_detail(
    sid: int,
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(models.PurchaseItem).where(
        models.PurchaseItem.supplier_id == sid
    ).order_by(models.PurchaseItem.delivery_date.desc(), models.PurchaseItem.id.desc())
    if _buyer_restricted(current):
        stmt = stmt.where(models.PurchaseItem.buyer_id == current.id)
    r = await db.execute(stmt.limit(500))
    return await _attach_pay_status(db, [_item_out(i) for i in r.scalars().all()])


@router.get("/statements/{sid}/export")
async def export_supplier_statement(
    sid: int,
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 C6：导出某供应商采购对账单（.xlsx）：抬头 + 汇总 + 明细 + 合计。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    sr = await db.execute(select(models.Supplier).where(models.Supplier.id == sid))
    sup = sr.scalar_one_or_none()
    if not sup:
        raise HTTPException(404, "供应商不存在")
    # 越权修复：受限采购员导出对账单只能包含本人明细，且不得导出自己从未经手的供应商
    # （原代码零过滤，任意 sid 都能拉到含其他采购员单据的整表 Excel）。与 /statements/{sid}/detail 一致。
    istmt = select(models.PurchaseItem).where(
        models.PurchaseItem.supplier_id == sid).order_by(
        models.PurchaseItem.delivery_date.asc().nullsfirst(), models.PurchaseItem.id.asc())
    if _buyer_restricted(current):
        istmt = istmt.where(models.PurchaseItem.buyer_id == current.id)
    ir = await db.execute(istmt)
    rows0 = ir.scalars().all()
    if _buyer_restricted(current) and not rows0:
        raise HTTPException(403, "无权导出该供应商对账单（您没有该供应商的采购明细）")
    items = await _attach_pay_status(db, [_item_out(i) for i in rows0])
    obr = await db.execute(select(models.SupplierOpeningBalance).where(
        models.SupplierOpeningBalance.supplier_id == sid))
    ob = obr.scalar_one_or_none()
    opening = (ob.outstanding_amount if ob else 0) or 0

    # 🆕 应付口径与账目一览同一套（_ap_bucket）：到货才算；期初日期之前的明细不累计；未到货的单列
    ap = [i for i in items if _ap_bucket(i, ob) == "ap"]
    pre = [i for i in items if _ap_bucket(i, ob) == "pre"]
    recv = round(sum(i.received_amount or 0 for i in ap), 2)
    inv = round(sum(i.invoice_amount or 0 for i in ap), 2)
    paid = round(sum(i.paid_amount or 0 for i in ap), 2)
    uninv = round(recv - inv, 2)
    prepaid = round(sum(i.paid_amount or 0 for i in pre), 2)
    pending = round(sum(i.received_amount or 0 for i in pre), 2)
    outstanding = round(opening + recv - paid, 2)

    wb = Workbook()
    ws = wb.active
    ws.title = "采购对账单"
    thin = Side(style="thin", color="C0C4CC")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    cols = ["下单日期", "采购单号", "项目编号", "名称", "规格型号", "品牌", "数量", "单价",
            "收货金额", "开票日期", "开票金额", "已付款", "付款状态", "对账状态", "备注"]
    n = len(cols)

    def _cell(row, col, val, bold=False, fill=None, align="left", money=False):
        c = ws.cell(row=row, column=col, value=val)
        c.font = Font(bold=bold)
        c.alignment = Alignment(horizontal=align, vertical="center", wrap_text=False)
        if fill:
            c.fill = PatternFill("solid", fgColor=fill)
        if money and isinstance(val, (int, float)):
            c.number_format = "#,##0.00"
        return c

    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=n)
    t = _cell(1, 1, f"{sup.name}  采购对账单", bold=True, align="center")
    t.font = Font(bold=True, size=15)
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=n)
    _cell(2, 1, f"分类：{sup.category or '—'}    联系人：{sup.contact or '—'}    电话：{sup.phone or '—'}",
          align="center")
    # 汇总条
    summ = (f"期初欠款：{opening:,.2f}    收货合计(已到货)：{recv:,.2f}    开票合计：{inv:,.2f}    "
            f"待开票：{uninv:,.2f}    已付款：{paid:,.2f}    欠款余额：{outstanding:,.2f}    "
            f"未到货订单：{pending:,.2f}    预付(未到货)：{prepaid:,.2f}")
    ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=n)
    _cell(3, 1, summ, bold=True, fill="FFF7E6", align="center")

    hrow = 5
    for j, name in enumerate(cols, start=1):
        c = _cell(hrow, j, name, bold=True, fill="E8F5EE", align="center")
        c.border = border
    r0 = hrow + 1
    for k, it in enumerate(items):
        vals = [it.delivery_date or "", it.po_no or "", it.project_code or "", it.item_name,
                it.spec or "", it.brand or "", it.qty, it.unit_price, it.received_amount or 0,
                it.invoice_date or "", it.invoice_amount or 0, it.paid_amount or 0,
                it.pay_status or "未付款", it.invoice_status, it.notes or ""]
        for j, v in enumerate(vals, start=1):
            money = j in (8, 9, 11, 12)
            align = "right" if j in (7, 8, 9, 11, 12) else "center" if j in (1, 2, 3, 10, 13, 14) else "left"
            c = _cell(r0 + k, j, v, align=align, money=money)
            c.border = border
    # 合计行
    tot_row = r0 + len(items)
    _cell(tot_row, 1, "合计", bold=True, fill="F5F7FA", align="center").border = border
    for j in range(2, n + 1):
        c = _cell(tot_row, j, "", fill="F5F7FA")
        c.border = border
    _cell(tot_row, 9, recv, bold=True, fill="F5F7FA", align="right", money=True).border = border
    _cell(tot_row, 11, inv, bold=True, fill="F5F7FA", align="right", money=True).border = border
    _cell(tot_row, 12, paid, bold=True, fill="F5F7FA", align="right", money=True).border = border

    widths = [12, 15, 12, 20, 18, 10, 8, 10, 13, 12, 13, 12, 10, 10, 18]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=hrow, column=i).column_letter].width = w
    ws.freeze_panes = f"A{r0}"

    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)
    fname = f"{sup.name}_采购对账单.xlsx"
    return StreamingResponse(
        bio,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


# ==================== 请款流程 ====================

def _can_self_cancel(pr: models.PaymentRequest, current: Optional[models.User]) -> bool:
    """能不能自助撤销。**端点和前端按钮共用这一个判据**，两边各写一份迟早漂移。

    只认两条，刻意最小：
      · 只有**待审**能撤——已批意味着财务已经答应付这笔钱，撤它要动资金口径，
        而且系统里唯一那道防重复付款闸门（#177）正是靠 pending/approved 挡着；
        已付更不用说，钱出去了。这两种仍旧走财务（withdraw-approval / 财务删除）。
      · 只有**发起人本人**能撤。不按"关联明细都是我的"来判：主管可以引用别人的明细建单，
        那样算的话下级就能撤掉主管发起、财务已经批过的单；空明细单还会让集合判空退化成放行。
        生产实测 92 张单的 requester 与明细采购员 100% 一致，用 requester_id 足够且没有歧义。
    """
    return bool(current) and pr.status == "pending" and pr.requester_id == current.id


async def _pr_out(db: AsyncSession, pr_id: int,
                  current: Optional[models.User] = None) -> schemas.PaymentRequestOut:
    r = await db.execute(select(models.PaymentRequest).where(models.PaymentRequest.id == pr_id))
    pr = r.scalar_one()
    ri = await db.execute(
        select(models.PaymentRequestItem, models.PurchaseItem)
        .join(models.PurchaseItem, models.PaymentRequestItem.item_id == models.PurchaseItem.id)
        .where(models.PaymentRequestItem.request_id == pr_id)
    )
    pairs = ri.all()
    item_rows = [
        {
            "item_id": pri.item_id,
            "item_name": pi.item_name,
            "po_no": pi.po_no,                       # 🆕 需求十六：付款时可见采购单
            "spec": pi.spec,
            "project_code": pi.project_code,
            "received_amount": pi.received_amount or 0,
            "allocated_amount": pri.allocated_amount,
        }
        for pri, pi in pairs
    ]
    # 🆕 盈利改善2·应付账期：最早到期日 = min(明细到货日) + 供应商账期天数——
    #   财务按到期日排程付款：有账期不必提前付(白放弃免息资金)，逾期未付有断供风险。
    earliest_due = None
    due_in_days = None
    arrivals = [pi.arrival_date for _pri, pi in pairs if pi.arrival_date]
    if arrivals and pr.supplier and pr.supplier.credit_days is not None:
        try:
            _d0 = _date.fromisoformat(min(arrivals)) + _td(days=pr.supplier.credit_days)
            earliest_due = _d0.isoformat()
            due_in_days = (_d0 - _date.today()).days
        except ValueError:
            pass
    po_nos = sorted({r["po_no"] for r in item_rows if r["po_no"]})
    # 🆕 反馈#298：请款单关联采购明细的项目编号（去重排序；财务请款审批列表「项目编号」列用）
    project_codes = sorted({r["project_code"] for r in item_rows if r["project_code"]})
    voucher_name = None
    if pr.pay_voucher_file_id:
        ar = await db.execute(select(models.Attachment.name).where(
            models.Attachment.id == pr.pay_voucher_file_id))
        voucher_name = ar.scalar_one_or_none()
    sup = pr.supplier
    acct = await _resolve_pr_account(db, pr)   # 🆕 #426 本单要打的账号（多账号供应商）
    return schemas.PaymentRequestOut(
        id=pr.id, supplier_id=pr.supplier_id,
        supplier_name=sup.name if sup else "",
        requested_amount=pr.requested_amount,
        requester_id=pr.requester_id,
        requester_name=_uname(pr.requester),
        status=pr.status, notes=pr.notes,
        finance_approver_id=pr.finance_approver_id,
        approver_name=_uname(pr.finance_approver),
        approved_at=pr.approved_at,
        paid_amount=pr.paid_amount, paid_date=pr.paid_date,
        payment_method=pr.payment_method,
        pay_voucher_file_id=pr.pay_voucher_file_id,
        pay_voucher_name=voucher_name,
        reject_reason=pr.reject_reason,
        reject_stage=pr.reject_stage,            # 🆕 approve/withdraw/pay
        rejecter_name=_uname(pr.rejecter),
        rejected_at=pr.rejected_at,
        # 🆕 需求十六：付款时可见收款账户信息 + 关联采购单
        supplier_bank_name=acct["bank_name"],
        supplier_bank_account=acct["bank_account"],
        supplier_tax_no=(sup.tax_no if sup else None),
        bank_account_id=acct["id"], bank_account_note=acct["note"],
        bank_account_is_default=acct["is_default"], supplier_account_count=acct["count"],
        po_nos=po_nos,
        project_codes=project_codes,
        earliest_due=earliest_due, due_in_days=due_in_days,
        created_at=pr.created_at,
        can_cancel=_can_self_cancel(pr, current),   # 🆕 自助撤销：与 /self-cancel 端点同一判据
        items=item_rows,
    )


async def _validate_pr_allocations(db: AsyncSession, supplier_id: int, items, requested_amount: float,
                                   exclude_pr_id: Optional[int] = None) -> None:
    """🆕 金额审计(2026-09-09)：请款单的钱必须和明细对得上，否则付款按比例回写时明细会被多付/少付。
      · 明细非空——空单付了款没有任何明细记到已付，供应商账上就是「幽灵付款」
      · 同一供应商——明细挂 B、请款单挂 A，两边对账单都错
      · Σ分配 = 请款金额（±0.01）——前端总额框可手改，改了就脱钩
      · 每行分配 ≤ 收货金额 − 已付 − 其他在途请款分配（±0.01）——不能替一笔货请两次款
    resubmit 也走这里（exclude_pr_id=自己），驳回期间别的单可能已经把余额用掉了。"""
    if not items:
        raise HTTPException(400, "请款单必须关联至少一条采购明细")
    ids = [it.item_id for it in items]
    if len(set(ids)) != len(ids):
        raise HTTPException(400, "同一条采购明细在请款单里重复出现")
    rows = {pi.id: pi for pi in (await db.execute(
        select(models.PurchaseItem).where(models.PurchaseItem.id.in_(ids)))).scalars().all()}
    missing = [i for i in ids if i not in rows]
    if missing:
        raise HTTPException(404, f"采购明细不存在：{missing[:5]}")
    wrong = [rows[i] for i in ids if rows[i].supplier_id != supplier_id]
    if wrong:
        raise HTTPException(400, f"「{wrong[0].item_name}」属于另一家供应商，不能并进这张请款单")
    q = (select(models.PaymentRequestItem.item_id, func.sum(models.PaymentRequestItem.allocated_amount))
         .join(models.PaymentRequest, models.PaymentRequestItem.request_id == models.PaymentRequest.id)
         .where(models.PaymentRequestItem.item_id.in_(ids),
                models.PaymentRequest.status.in_(("pending", "approved")))
         .group_by(models.PaymentRequestItem.item_id))
    if exclude_pr_id is not None:
        q = q.where(models.PaymentRequest.id != exclude_pr_id)
    inflight = {iid: float(a or 0) for iid, a in (await db.execute(q)).all()}
    total = 0.0
    for it in items:
        pi = rows[it.item_id]
        alloc = float(it.allocated_amount or 0)
        if not math.isfinite(alloc) or alloc < 0:
            raise HTTPException(400, f"「{pi.item_name}」分配金额无效")
        remain = float(pi.received_amount or 0) - float(pi.paid_amount or 0) - inflight.get(it.item_id, 0.0)
        if alloc > remain + 0.01:
            raise HTTPException(
                400, f"「{pi.item_name}」可请款余额 ¥{max(remain, 0):,.2f}（收货 {float(pi.received_amount or 0):,.2f}"
                     f" − 已付 {float(pi.paid_amount or 0):,.2f} − 在途请款 {inflight.get(it.item_id, 0.0):,.2f}），"
                     f"本次分配 ¥{alloc:,.2f} 超出")
        total += alloc
    if abs(round(total, 2) - float(requested_amount)) > 0.01:
        raise HTTPException(
            400, f"请款金额 ¥{float(requested_amount):,.2f} 与明细分配合计 ¥{total:,.2f} 不一致，请核对后再提交")


@router.post("/payment-requests", response_model=schemas.PaymentRequestOut)
async def create_payment_request(
    body: schemas.PaymentRequestCreate,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    # 越权修复：受限采购员只能对本人下单的采购明细发起请款，防止引用他人明细
    if _buyer_restricted(current) and body.items:
        ids = [it.item_id for it in body.items]
        owned = set((await db.execute(
            select(models.PurchaseItem.id).where(
                models.PurchaseItem.id.in_(ids),
                models.PurchaseItem.buyer_id == current.id,
            ))).scalars().all())
        if set(ids) - owned:
            raise HTTPException(403, "请款单只能包含本人下单的采购明细")
    # #177：防重复请款——同一采购明细若已有未完成(待审批/已批待付)的请款单，禁止再次请款
    if body.items:
        ids2 = [it.item_id for it in body.items]
        dup_r = await db.execute(
            select(models.PurchaseItem.item_name)
            .join(models.PaymentRequestItem, models.PaymentRequestItem.item_id == models.PurchaseItem.id)
            .join(models.PaymentRequest, models.PaymentRequestItem.request_id == models.PaymentRequest.id)
            .where(models.PaymentRequestItem.item_id.in_(ids2),
                   models.PaymentRequest.status.in_(("pending", "approved")))
        )
        dups = list(dict.fromkeys(dup_r.scalars().all()))
        if dups:
            raise HTTPException(400, f"以下明细已有未完成的请款单，请勿重复请款：{'、'.join(dups)[:120]}")
    await _validate_pr_allocations(db, body.supplier_id, body.items, body.requested_amount)
    # 🆕 #426 指定收款账号必须是这家供应商的
    if body.bank_account_id is not None:
        ok = (await db.execute(select(models.SupplierBankAccount.id).where(
            models.SupplierBankAccount.id == body.bank_account_id,
            models.SupplierBankAccount.supplier_id == body.supplier_id))).scalar_one_or_none()
        if not ok:
            raise HTTPException(400, "所选收款账号不属于该供应商，请刷新后重选")
    pr = models.PaymentRequest(
        supplier_id=body.supplier_id,
        bank_account_id=body.bank_account_id,
        requested_amount=round(float(body.requested_amount), 2),
        requester_id=current.id,
        notes=body.notes,
        status="pending",
    )
    db.add(pr)
    await db.flush()
    for item_in in body.items:
        db.add(models.PaymentRequestItem(
            request_id=pr.id,
            item_id=item_in.item_id,
            allocated_amount=item_in.allocated_amount,
        ))
    # 🆕 请款提交 → 推财务（站内+企微双通道 push_message；替代原先手写 Message——无企微、只覆盖锚点 role_id）。
    #   请款人兼财务时排除本人。
    # 🆕 反馈#313：推送收窄到 finance_lead——请款审批只财务主管能做，plain finance 无审批权限不打扰
    #   （push_message 对 finance 会隐含扇出 finance_lead，直接指 finance_lead 即只达审批人）。
    sup_name = (await db.execute(select(models.Supplier.name).where(
        models.Supplier.id == body.supplier_id))).scalar_one_or_none() or "—"
    await db.commit()
    await push_message(db, to_role="finance_lead", kind="info",
                       text=f"【请款待审批】{_uname(current)} 发起请款 ¥{body.requested_amount:.2f}（供应商：{sup_name}），请及时审批。",
                       biz_type="payment_request", biz_id=pr.id,
                       exclude_user_ids={current.id})
    return await _pr_out(db, pr.id, current)


@router.get("/payment-requests", response_model=List[schemas.PaymentRequestOut])
async def list_payment_requests(
    status: Optional[str] = Query(None),
    supplier_id: Optional[int] = Query(None),
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(models.PaymentRequest).order_by(models.PaymentRequest.created_at.desc())
    if status:
        stmt = stmt.where(models.PaymentRequest.status == status)
    if supplier_id:
        stmt = stmt.where(models.PaymentRequest.supplier_id == supplier_id)
    if _buyer_restricted(current):
        # 需求四：请款记录按「下单采购员」隔离——请款单本身无 buyer_id，
        # 经 PaymentRequestItem → PurchaseItem.buyer_id 反查，关联明细里有本人下的单即可见。
        mine = (
            select(models.PaymentRequestItem.request_id)
            .join(
                models.PurchaseItem,
                models.PaymentRequestItem.item_id == models.PurchaseItem.id,
            )
            .where(models.PurchaseItem.buyer_id == current.id)
        )
        stmt = stmt.where(models.PaymentRequest.id.in_(mine))
    r = await db.execute(stmt)
    return [await _pr_out(db, pr.id, current) for pr in r.scalars().all()]


@router.put("/payment-requests/{prid}/approve")
async def approve_payment_request(
    prid: int,
    current: models.User = Depends(require_roles("finance")),
    db: AsyncSession = Depends(get_db),
):
    r = await db.execute(select(models.PaymentRequest).where(models.PaymentRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "请款单不存在")
    if pr.status != "pending":
        raise HTTPException(400, "只有待审状态的请款单可审批")
    # 🆕 反馈#237 内控：不能审批自己提交的请款单（兼任采购+财务的账号最容易踩，如采购员兼开票）。
    #   与下方付款端点的「审批人不能给自己审过的单付款」同属职责分离，一并对管理层生效（不留后门）。
    if pr.requester_id and pr.requester_id == current.id:
        raise HTTPException(400, "职责分离：不能审批自己提交的请款单，请由另一位财务审批")
    pr.status = "approved"
    pr.finance_approver_id = current.id
    pr.approved_at = datetime.now(timezone.utc)
    await db.commit()
    # 🆕 补审计：此前只在业务表落 finance_approver_id/approved_at，审计流水里查不到
    #   「谁在什么时候从哪个 IP 批的」。H5 上线后手机批和电脑批更要分得清。
    sup = pr.supplier
    await write_audit(db, user=current, action="payment_approve",
                      target_type="payment_request", target_id=pr.id,
                      detail=f"{sup.name if sup else ''} ¥{pr.requested_amount:,.2f}")
    return {"ok": True}


_REJECT_STAGE_LABEL = {"approve": "审批驳回", "withdraw": "撤回审批", "pay": "付款驳回"}


async def _do_reject(db: AsyncSession, pr: models.PaymentRequest, current: models.User,
                     stage: str, reason: Optional[str]) -> None:
    """驳回共同尾部：落驳回三兄弟 → 提交 → 通知请款发起人（站内+企微）。
    发起人拿到原因后自行改（如收款账户错了就去供应商档案改），再走 /resubmit 重新提交。"""
    pr.status = "rejected"
    pr.reject_stage = stage
    pr.rejected_by = current.id
    pr.rejected_at = datetime.now(timezone.utc)
    pr.reject_reason = (reason or "").strip() or None
    if stage == "withdraw":
        # 撤回审批 = 那次审批作废，审批人/审批时间一并清掉，重提后必须重新审
        pr.finance_approver_id = None
        pr.approved_at = None
    await db.commit()
    if pr.requester_id and pr.requester_id != current.id:
        sup = pr.supplier
        await push_message(
            db, to_user_id=pr.requester_id, kind="warn",
            text=(f"【请款{_REJECT_STAGE_LABEL.get(stage, '驳回')}】供应商 {sup.name if sup else ''} "
                  f"¥{pr.requested_amount:,.2f} 被{(current.full_name or current.username)}退回："
                  f"{pr.reject_reason or '未填原因'}。请修改后在「采购管理→请款记录」重新提交。"),
            biz_type="payment_request", biz_id=pr.id)


@router.put("/payment-requests/{prid}/reject")
async def reject_payment_request(
    prid: int,
    body: schemas.PaymentRejectIn,
    current: models.User = Depends(require_roles("finance")),
    db: AsyncSession = Depends(get_db),
):
    """审批人待审时驳回。"""
    r = await db.execute(select(models.PaymentRequest).where(models.PaymentRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "请款单不存在")
    if pr.status != "pending":
        raise HTTPException(400, "只有待审状态可驳回")
    await _do_reject(db, pr, current, "approve", body.reason)
    return {"ok": True}


@router.put("/payment-requests/{prid}/withdraw-approval")
async def withdraw_payment_approval(
    prid: int,
    body: schemas.PaymentRejectIn,
    current: models.User = Depends(require_roles("finance")),
    db: AsyncSession = Depends(get_db),
):
    """🆕 审批人批完又发现不对：撤回审批，单子退回发起人（重提后需重新审批）。"""
    r = await db.execute(select(models.PaymentRequest).where(models.PaymentRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "请款单不存在")
    if pr.status != "approved":
        raise HTTPException(400, "只有已审批未付款的请款单可撤回审批")
    if not (body.reason or "").strip():
        raise HTTPException(400, "请填写撤回原因")
    await _do_reject(db, pr, current, "withdraw", body.reason)
    return {"ok": True}


@router.put("/payment-requests/{prid}/pay-reject")
async def pay_reject_payment_request(
    prid: int,
    body: schemas.PaymentRejectIn,
    current: models.User = Depends(require_roles("finance")),
    db: AsyncSession = Depends(get_db),
):
    """🆕 出纳付款环节驳回：付款时发现收款账户名称/账号等不对，填原因退回发起人。
    不走这里硬付下去，钱就打错账户了。"""
    r = await db.execute(select(models.PaymentRequest).where(models.PaymentRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "请款单不存在")
    if pr.status != "approved":
        raise HTTPException(400, "只有已审批待付款的请款单可在付款环节驳回")
    if not (body.reason or "").strip():
        raise HTTPException(400, "请填写驳回原因（如：收款账号与开户名不符）")
    await _do_reject(db, pr, current, "pay", body.reason)
    return {"ok": True}


@router.put("/payment-requests/{prid}/resubmit")
async def resubmit_payment_request(
    prid: int,
    body: Optional[schemas.PaymentResubmitIn] = None,
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 被驳回的请款单，发起人改完后重新提交 → 回到「待审批」重走审批（用户 2026-08-01 定：
    收款账户变更属实质变更，审批人必须知情复核，不能改完直接付）。"""
    r = await db.execute(select(models.PaymentRequest).where(models.PaymentRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "请款单不存在")
    if pr.status != "rejected":
        raise HTTPException(400, "只有被驳回的请款单可重新提交")
    # 行级：发起人本人；采购主管/管理层可代提
    if pr.requester_id and pr.requester_id != current.id and not current.has_role(
            "buyer_lead", "admin", "manager", "finance_lead"):
        raise HTTPException(403, "只能重新提交自己发起的请款单")
    # 🆕 金额审计：驳回期间同批明细可能已另开了请款单（rejected 不挡新建），重提前再查一遍，
    #   否则两张同时待审→都付款→明细已付翻倍；余额也重新核（别的单可能已把这笔货付掉了）。
    pri_rows = list((await db.execute(select(models.PaymentRequestItem).where(
        models.PaymentRequestItem.request_id == prid))).scalars().all())
    if pri_rows:
        ids2 = [p.item_id for p in pri_rows]
        dup_r = await db.execute(
            select(models.PurchaseItem.item_name)
            .join(models.PaymentRequestItem, models.PaymentRequestItem.item_id == models.PurchaseItem.id)
            .join(models.PaymentRequest, models.PaymentRequestItem.request_id == models.PaymentRequest.id)
            .where(models.PaymentRequestItem.item_id.in_(ids2),
                   models.PaymentRequest.id != prid,
                   models.PaymentRequest.status.in_(("pending", "approved"))))
        dups = list(dict.fromkeys(dup_r.scalars().all()))
        if dups:
            raise HTTPException(400, f"以下明细已另有未完成的请款单，不能重提：{'、'.join(dups)[:120]}")
    await _validate_pr_allocations(db, pr.supplier_id, pri_rows, pr.requested_amount, exclude_pr_id=prid)
    # 🆕 #426：出纳常因「账户不对」退回——重提时可以换打款账号；原指定账号已被删的，退回默认账号
    accts = (await _accounts_map(db, [pr.supplier_id])).get(pr.supplier_id, [])
    if body is not None and body.bank_account_id is not None:
        if not any(a.id == body.bank_account_id for a in accts):
            raise HTTPException(400, "所选收款账号不属于该供应商，请刷新后重选")
        pr.bank_account_id = body.bank_account_id
    elif pr.bank_account_id and not any(a.id == pr.bank_account_id for a in accts):
        pr.bank_account_id = None
    pr.status = "pending"
    pr.reject_stage = None
    pr.rejected_by = None
    pr.rejected_at = None
    pr.reject_reason = None
    pr.finance_approver_id = None      # 重走审批，旧审批痕迹作废
    pr.approved_at = None
    await db.commit()
    sup = pr.supplier
    await push_message(
        db, to_role="finance_lead", kind="info",
        text=(f"【请款重新提交】供应商 {sup.name if sup else ''} ¥{pr.requested_amount:,.2f}"
              f"（{current.full_name or current.username} 修改后重提），请审批。"),
        biz_type="payment_request", biz_id=pr.id)
    await write_audit(db, user=current, action="payment_request_resubmit",
                      target_type="payment_request", target_id=prid)
    return {"ok": True}


@router.delete("/payment-requests/{prid}/self-cancel", response_model=schemas.Msg)
async def self_cancel_payment_request(
    prid: int,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 反馈#405（李新新）：「已经请款了，但是又临时不买了，需要审批人驳回，
    如果我们申请的有个撤销功能，就再方便不过了」——发起人自己把**还没人审**的请款单撤掉。

    **为什么是物理删除而不是加一个 cancelled 状态**：她说的"临时不买了"意味着那条采购明细
    通常也要跟着删。而 `delete_item`(见本文件「删除采购明细」) 的校验是**数关联行、不看状态**，
    留一个软状态的话关联行还在 → 她撤完照样删不掉明细，报错还把她指回请款记录，死循环，
    比现在求财务硬删更糟。删掉关联行，明细自然回到「未付款」，#177 防重复请款也自动放行。
    代价是列表里不留痕，只有审计日志记着——与财务现在的删除口径一致，先按最小改动做。

    ⚠️ **只允许待审**。已批意味着财务已经答应付这笔钱：撤它会动 13 周资金排程，
    还会捅穿 #177 这道系统里唯一的防重复付款闸门（撤掉重提 = 同一批明细可能付两次），
    更别提出纳可能已经在网银上操作了。已批/已付仍旧走财务（withdraw-approval / 财务删除）。

    ⚠️ **并发**：生产跑 4 个 worker，全后端没有一处行锁。财务点「通过」和她点「撤销」
    可能同时发生，"先查状态再删"这种写法会把一张**已被批准**的单删掉。所以真正的闸门是
    下面那条 `DELETE ... WHERE id AND status='pending'` + rowcount 判定：
    审批先落库的话这条删除就匹配 0 行，她收到的是「已被审批」而不是单子凭空消失。
    前面那次 SELECT 只用来生成人话报错，不承担校验职责。
    """
    pr = (await db.execute(select(models.PaymentRequest).where(
        models.PaymentRequest.id == prid))).scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "请款单不存在")
    if pr.requester_id != current.id:
        raise HTTPException(403, "只能撤销自己发起的请款单")
    if pr.status != "pending":
        raise HTTPException(400, {
            "approved": "这张单财务已经批准，撤销请联系财务（他们可以撤回审批）",
            "paid": "这张单已经付款，不能撤销",
            "rejected": "这张单已被驳回，无需撤销",
        }.get(pr.status, f"当前状态（{pr.status}）不能撤销"))

    sup_name = (await db.execute(select(models.Supplier.name).where(
        models.Supplier.id == pr.supplier_id))).scalar_one_or_none() or "—"
    amount = pr.requested_amount or 0
    n_items = (await db.execute(select(func.count(models.PaymentRequestItem.id)).where(
        models.PaymentRequestItem.request_id == prid))).scalar() or 0

    # ⚠️ 真正的校验在这里：带 status 条件的删除 + rowcount。
    #    审批若在这一刻之前落了库，这条就匹配 0 行 —— 宁可让她重试，也不能删掉已批的单。
    res = await db.execute(delete(models.PaymentRequest).where(
        models.PaymentRequest.id == prid,
        models.PaymentRequest.status == "pending"))
    if res.rowcount != 1:
        await db.rollback()
        raise HTTPException(409, "这张单的状态刚刚变了（可能财务正在审批），请刷新后再看")
    # 关联行显式删：Postgres 上父行删除会级联，但 SQLite 默认不强制外键，
    # 留下孤儿行的话 delete_item 那个「数关联行」的校验会把明细永久锁死。
    await db.execute(delete(models.PaymentRequestItem).where(
        models.PaymentRequestItem.request_id == prid))
    await db.commit()

    # 建单时给财务主管推过「请款待审批」，而系统没有消息撤回机制——不补一条，
    # 财务点进那条通知只会看到一张已经不存在的单。推给 finance（会扇出到 finance_lead），
    # 出纳和审批人一起覆盖到。
    await push_message(db, to_role="finance", kind="info",
                       text=f"【请款已撤销】{_uname(current)} 撤回了自己发起的请款 "
                            f"¥{amount:.2f}（供应商：{sup_name}），无需再审批。",
                       biz_type="payment_request", biz_id=prid,
                       exclude_user_ids={current.id})
    # 单子物理删掉之后，审计是唯一还留着"这笔钱曾经被请过又撤了"的地方，写全一点
    await write_audit(db, user=current, action="payment_request_self_cancel",
                      target_type="payment_request", target_id=prid,
                      detail=f"发起人自助撤销待审请款单：供应商={sup_name} 金额=¥{amount:.2f} "
                             f"关联明细={n_items} 条")
    return {"message": f"已撤销这笔请款（¥{amount:.2f}），关联的 {n_items} 条采购明细已回到「未付款」"}


def _split_paid_amount(paid_amount: float, pri_rows: list) -> list[float]:
    """付款金额按各行分配比例拆到明细（分配全 0 时均摊），2 位小数、末行兜余，Σ份额 == paid_amount 精确成立。
    付款与删除反冲共用，两边口径必须一样，否则删掉请款单后明细已付回不到原值。"""
    n = len(pri_rows)
    if n == 0:
        return []
    total_alloc = sum(float(p.allocated_amount or 0) for p in pri_rows)
    out: list[float] = []
    acc = 0.0
    for idx, pri in enumerate(pri_rows):
        if idx == n - 1:
            share = round(paid_amount - acc, 2)
        elif total_alloc > 0:
            share = round(paid_amount * float(pri.allocated_amount or 0) / total_alloc, 2)
        else:
            share = round(paid_amount / n, 2)
        out.append(share)
        acc = round(acc + share, 2)
    return out


async def _assert_po_not_overpaid(db: AsyncSession, items: list) -> None:
    """付款回写后按采购单合计核对 Σ已付 ≤ Σ收货（+0.01）。没单号的明细按行比。
    ⚠️ 合计要回数据库整单算：请款单可能只覆盖这张采购单的一部分行。本会话里已改的行还没 flush，
    先 flush 再查，查出来的就是「付款后」的数。"""
    if not items:
        return
    await db.flush()
    po_nos = {i.po_no for i in items if i.po_no}
    if po_nos:
        r = await db.execute(
            select(models.PurchaseItem.po_no,
                   func.sum(func.coalesce(models.PurchaseItem.received_amount, 0)),
                   func.sum(func.coalesce(models.PurchaseItem.paid_amount, 0)))
            .where(models.PurchaseItem.po_no.in_(po_nos))
            .group_by(models.PurchaseItem.po_no))
        for po, recv_t, paid_t in r.all():
            recv_t, paid_t = float(recv_t or 0), float(paid_t or 0)
            if recv_t >= 0 and paid_t > recv_t + 0.01:
                raise HTTPException(
                    400, f"采购单 {po} 付款后已付 ¥{paid_t:,.2f} 将超过收货金额 ¥{recv_t:,.2f}，疑似重复付款"
                         f"（该单可能已用「整单维护」或编辑明细记过付款），请先核对后再付")
    for i in items:
        if not i.po_no and (i.received_amount or 0) >= 0 and (i.paid_amount or 0) > (i.received_amount or 0) + 0.01:
            raise HTTPException(
                400, f"「{i.item_name}」付款后已付 ¥{float(i.paid_amount or 0):,.2f} 超过收货金额 "
                     f"¥{float(i.received_amount or 0):,.2f}，疑似重复付款，请先核对")


@router.put("/payment-requests/{prid}/pay")
async def pay_payment_request(
    prid: int,
    paid_amount: float = Form(...),
    paid_date: str = Form(...),
    payment_method: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    current: models.User = Depends(require_roles("finance")),
    db: AsyncSession = Depends(get_db),
):
    """财务付款：记录金额/日期/方式，并可上传付款凭证（付款单据）。
    🆕 需求十六：审批与付款需不同人操作（内控职责分离）——审批人不能给自己审过的单付款。"""
    r = await db.execute(select(models.PaymentRequest).where(models.PaymentRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "请款单不存在")
    if pr.status != "approved":
        raise HTTPException(400, "只有已审批的请款单可付款")
    # 🆕 需求十六：请款审批与付款分成两项、不是一个人操作
    if pr.finance_approver_id and pr.finance_approver_id == current.id:
        raise HTTPException(400, "职责分离：请款审批与付款需由不同人操作，请由另一位财务/出纳付款")
    # 🆕 金额审计(2026-09-09)：付款金额原来不做任何校验——0 元、负数、15000 付 1500 的单都能「已付款」，
    #   然后按比例回写到明细，明细已付就超过收货额。口径：0 < 实付 ≤ 请款金额；少付允许（财务扣款/尾差）。
    if not math.isfinite(paid_amount) or paid_amount <= 0:
        raise HTTPException(400, "付款金额必须大于 0")
    if paid_amount > float(pr.requested_amount or 0) + 0.005:
        raise HTTPException(
            400, f"付款金额 ¥{paid_amount:,.2f} 超过请款金额 ¥{float(pr.requested_amount or 0):,.2f}；"
                 f"如确需多付，请让申请人修改请款单后重新审批")
    paid_amount = round(paid_amount, 2)
    # 🆕 金额审计：状态翻转用条件 UPDATE 做原子守卫——出纳双击「付款」或付款/删除同时发生时，
    #   两个请求都先读到 approved，明细 paid_amount 会被累加两次。UPDATE ... WHERE status='approved'
    #   只让一个赢；PG 上行锁把第二个挡到第一个提交之后，rowcount=0 → 409。
    flip = await db.execute(sa_update(models.PaymentRequest)
                            .where(models.PaymentRequest.id == prid,
                                   models.PaymentRequest.status == "approved")
                            .values(status="paid"))
    if flip.rowcount != 1:
        raise HTTPException(409, "该请款单状态刚刚发生了变化（可能已付款或已删除），请刷新后再操作")
    # 🆕 #426 付款那一刻把实际账号快照下来（事后账号被改/删，已付记录照样知道钱打到哪）
    _acct = await _resolve_pr_account(db, pr, use_snapshot=False)
    pr.paid_bank_name, pr.paid_bank_account = _acct["bank_name"], _acct["bank_account"]
    pr.status = "paid"
    pr.paid_amount = paid_amount
    pr.paid_date = paid_date
    pr.payment_method = payment_method
    if file is not None and file.filename:
        from .attachments_router import save_upload
        att = await save_upload(db, file, biz_type="payment_voucher", biz_id=pr.id, user=current)
        await db.flush()
        pr.pay_voucher_file_id = att.id

    # 回写明细 paid_amount
    ri = await db.execute(
        select(models.PaymentRequestItem).where(models.PaymentRequestItem.request_id == prid)
    )
    pri_rows = ri.scalars().all()
    if pri_rows:
        shares = _split_paid_amount(paid_amount, pri_rows)
        touched: list = []
        for pri, add in zip(pri_rows, shares):
            ir = await db.execute(
                select(models.PurchaseItem).where(models.PurchaseItem.id == pri.item_id)
            )
            item = ir.scalar_one_or_none()
            if item:
                item.paid_amount = round((item.paid_amount or 0) + add, 2)
                item.paid_date = paid_date
                _maybe_auto_reconcile(item)
                touched.append(item)
        # 🆕 金额审计：采购单级守卫——整单已付不能超过整单收货金额。
        #   「整单维护」把整单付款记在首行、其余行 0，之后再走请款付款就会把同一笔钱记两遍
        #   （先整单维护 41,220 再请款付款 41,220 → 已付 82,440）。按行比对会把整单维护误伤，按采购单合计比就对。
        await _assert_po_not_overpaid(db, touched)

    # 🆕 财务付款后 → 推给请款申请人（站内+企微双通道）：你的请款已付款，及时知悉。
    #   取值须在 commit 前（commit 后属性过期，懒加载会 MissingGreenlet）
    voucher_uploaded = pr.pay_voucher_file_id is not None
    voucher_note = "，付款凭证已同步上传可查看" if voucher_uploaded else ""
    sup_name = (await db.execute(select(models.Supplier.name).where(
        models.Supplier.id == pr.supplier_id))).scalar_one_or_none() or "—"
    await db.commit()
    if pr.requester_id:
        await push_message(db, to_user_id=pr.requester_id, kind="info",
                           text=f"【请款已付款】你发起的请款（供应商：{sup_name}）已于 {paid_date} 付款 ¥{paid_amount:.2f}{voucher_note}。",
                           biz_type="payment_request", biz_id=pr.id)
    return {"ok": True}


@router.delete("/payment-requests/{prid}")
async def delete_payment_request(
    prid: int,
    current: models.User = Depends(require_roles("finance")),
    db: AsyncSession = Depends(get_db),
):
    """🆕 请款单全流程删除：待审/已批/已驳/已付 任意状态均可删。
    已付款的先按付款时同一口径把付款从采购明细 paid_amount 冲销掉（必要时回退自动对账状态），
    再删除请款单、分配明细与付款凭证，避免删掉后供应商账上留下「幽灵付款」。"""
    pr = (await db.execute(select(models.PaymentRequest).where(
        models.PaymentRequest.id == prid))).scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "请款单不存在")
    st = pr.status
    # 🆕 金额审计：与 /pay 同款原子守卫——付款和删除同时点，删除读到 approved 不反冲、付款却加了 → 幽灵已付。
    #   条件 UPDATE 拿行锁并确认状态没变；PG 上把并发的付款挡到本事务提交后（那时行已删，付款 rowcount=0）。
    guard = await db.execute(sa_update(models.PaymentRequest)
                             .where(models.PaymentRequest.id == prid, models.PaymentRequest.status == st)
                             .values(status=st))
    if guard.rowcount != 1:
        raise HTTPException(409, "该请款单状态刚刚发生了变化，请刷新后再操作")
    pri_rows = list((await db.execute(select(models.PaymentRequestItem).where(
        models.PaymentRequestItem.request_id == prid))).scalars().all())

    # 已付款：反算冲销采购明细 paid_amount（与 /pay 写回口径一致，同一个 _split_paid_amount）
    if st == "paid" and pr.paid_amount and pri_rows:
        shares = _split_paid_amount(float(pr.paid_amount), pri_rows)
        for pri, sub in zip(pri_rows, shares):
            item = (await db.execute(select(models.PurchaseItem).where(
                models.PurchaseItem.id == pri.item_id))).scalar_one_or_none()
            if not item:
                continue
            left = round((item.paid_amount or 0) - sub, 2)
            # 🆕 原来 max(0, …) 静默截断：明细已付被「整单维护」改过之后再删请款单，反冲对不上就悄悄吞掉，
            #   供应商已付合计从此错着。对不上就拒绝，让人先把明细的已付款核对清楚。
            if left < -0.01:
                raise HTTPException(
                    400, f"无法删除：「{item.item_name}」当前已付 ¥{float(item.paid_amount or 0):,.2f}，"
                         f"小于本单要冲销的 ¥{sub:,.2f}（已付金额可能被整单维护/编辑改过），请先核对明细已付款")
            item.paid_amount = max(0.0, left)
            # 冲销后不再付清、且此前是「自动」置的已对账 → 回退待对账（不动已开票/人工确认态）
            if item.invoice_status == "已对账":
                recv = item.received_amount or 0
                if not (recv > 0 and (item.paid_amount or 0) >= recv - 0.005):
                    item.invoice_status = "待对账"

    # 删付款凭证附件（先断 FK 再删行/物理文件）
    if pr.pay_voucher_file_id:
        att = (await db.execute(select(models.Attachment).where(
            models.Attachment.id == pr.pay_voucher_file_id))).scalar_one_or_none()
        pr.pay_voucher_file_id = None
        await db.flush()
        if att:
            from .attachments_router import delete_attachment_file
            await delete_attachment_file(db, att)

    # 删分配明细 + 请款单（显式删明细，不依赖 DB 级联——SQLite 默认不强制外键）
    await db.execute(delete(models.PaymentRequestItem).where(
        models.PaymentRequestItem.request_id == prid))
    await db.delete(pr)
    await db.commit()
    await write_audit(db, user=current, action="delete", target_type="payment_request",
                      target_id=prid, detail=f"删除请款单(原状态={st})")
    return {"ok": True, "message": "请款单已删除"}


# ==================== 汇总报表 ====================

async def _report_items(db: AsyncSession, current: models.User):
    """🆕 需求五：汇总报表数据也按采购员隔离——受限采购员只统计自己建的采购明细。"""
    stmt = select(models.PurchaseItem)
    if _buyer_restricted(current):
        stmt = stmt.where(models.PurchaseItem.buyer_id == current.id)
    return list((await db.execute(stmt)).scalars().all())


# ==================== 🆕 应付到期（按账期算哪天该付） ====================

_DUE_BUCKET_CN = {"overdue": "已过期", "week": "7 天内到期", "month": "30 天内到期",
                  "later": "30 天以后", "nocredit": "账期未填"}


async def _payables_due_data(db: AsyncSession, current: models.User) -> dict:
    """🆕 2026-09-29 应付到期表：已到货、还没付清的采购明细，按「哪天该付」排好。

    起因：有人提「账期比如 30 天，货到了以后要提醒他们该付款了，能不能给采购部一张表」。
    查下来系统里其实已经有一半 —— 供应商有账期天数（64 家月结里 62 家填了），
    财务「资金面板」也已经按「到货日 + 账期」算过到期日，但**只在财务那一页**，采购看不到。
    生产上当时：已过期没付 17 家 ¥13.1 万（最久拖了 54 天），14 天内到期 16 家 ¥3 万。

    老板拍板：从**到货**那天算；**先不推送，只要这张表**。
    口径在 app/payables.py，与资金面板共用 —— 两边的「已过期」合计必须一致。

    行级隔离与采购明细同口径：受限采购员只看自己下的单（_buyer_restricted）。
    """
    from ..overdue import _CN_TZ
    from ..payables import (item_outstanding, item_due_date, due_bucket,
                            is_before_opening, opening_balances)
    today = datetime.now(_CN_TZ).date()     # 按北京时间取「今天」，容器是 UTC

    # 与资金面板同一个取数范围：收过货（received_amount > 0）的明细；
    # 期初余额里已经含了的不重复算（与供应商账目同口径，否则这张表和账目对不上）
    stmt = select(models.PurchaseItem).where(models.PurchaseItem.received_amount > 0)
    if _buyer_restricted(current):
        stmt = stmt.where(models.PurchaseItem.buyer_id == current.id)
    obs = await opening_balances(db)
    items = [i for i in (await db.execute(stmt)).scalars().all()
             if item_outstanding(i) > 0.01 and (i.arrival_date or "").strip()
             and not is_before_opening(i, obs.get(i.supplier_id))]

    # 请款走到哪一步了：只标「在途」的两种（待审批 / 已批待付款）。
    # 已付的钱已经回写进 paid_amount、不在这张表里；被驳回/撤回的当没请过。
    req_state: dict[int, str] = {}
    if items:
        rows = (await db.execute(
            select(models.PaymentRequestItem.item_id, models.PaymentRequest.status)
            .join(models.PaymentRequest,
                  models.PaymentRequest.id == models.PaymentRequestItem.request_id)
            .where(models.PaymentRequestItem.item_id.in_([i.id for i in items]),
                   models.PaymentRequest.status.in_(("pending", "approved"))))).all()
        rank = {"pending": 1, "approved": 2}
        for iid, st in rows:
            if rank[st] > rank.get(req_state.get(iid, ""), 0):
                req_state[iid] = st
    _REQ_CN = {"pending": "请款审批中", "approved": "已批待付款"}

    buyer_ids = {i.buyer_id for i in items if i.buyer_id}
    buyers = {}
    if buyer_ids:
        buyers = {u.id: (u.full_name or u.username) for u in (await db.execute(
            select(models.User).where(models.User.id.in_(buyer_ids)))).scalars().all()}

    out = []
    for i in items:
        sup = i.supplier
        due = item_due_date(i, sup)
        b = due_bucket(due, today)
        out.append({
            "item_id": i.id,
            "supplier": sup.name if sup else "未知供应商",
            "settlement_type": (sup.settlement_type if sup else None) or "",
            "credit_days": sup.credit_days if sup else None,
            "po_no": i.po_no or "",
            "project_code": i.project_code or "",
            "item_name": i.item_name or "",
            "spec": i.spec or "",
            "buyer": buyers.get(i.buyer_id, ""),
            "payment_method": i.payment_method or "",
            "received_amount": round(i.received_amount or 0, 2),
            "paid_amount": round(i.paid_amount or 0, 2),
            "outstanding": item_outstanding(i),
            "arrival_date": i.arrival_date,
            "due_date": due.isoformat() if due else None,
            "days_left": (due - today).days if due else None,
            "bucket": b,
            "bucket_label": _DUE_BUCKET_CN[b],
            "request_state": _REQ_CN.get(req_state.get(i.id, ""), "未请款"),
        })

    # 排序：有到期日的按到期日升序（最早该付的在最上面，已过期的自然排在前头）；
    # 账期未填的放最后，按到货日期排
    out.sort(key=lambda r: (r["due_date"] is None, r["due_date"] or "", r["arrival_date"] or ""))

    summary = {}
    for k in _DUE_BUCKET_CN:
        rs = [r for r in out if r["bucket"] == k]
        summary[k] = {"label": _DUE_BUCKET_CN[k], "count": len(rs),
                      "suppliers": len({r["supplier"] for r in rs}),
                      "amount": round(sum(r["outstanding"] for r in rs), 2)}
    return {"today": today.isoformat(), "rows": out, "summary": summary,
            "total": round(sum(r["outstanding"] for r in out), 2)}


def _due_filter(rows: list[dict], bucket: str, q: str) -> list[dict]:
    """与前端同一套筛选：分档 + 关键字（供应商/单号/项目/物料/规格/采购员）。导出用它，
    保证「屏幕上看到什么，导出来就是什么」。"""
    if bucket:
        rows = [r for r in rows if r["bucket"] == bucket]
    kw = (q or "").strip().lower()
    if kw:
        rows = [r for r in rows if any(kw in str(r.get(k) or "").lower() for k in
                ("supplier", "po_no", "project_code", "item_name", "spec", "buyer"))]
    return rows


@router.get("/payables-due")
async def payables_due(
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """应付到期表数据。口径与说明见 _payables_due_data。"""
    return await _payables_due_data(db, current)


@router.get("/payables-due/export")
async def export_payables_due(
    bucket: str = Query(""),
    q: str = Query(""),
    current: models.User = Depends(require_roles(*_PURCHASE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """导出应付到期表（.xlsx）。带上屏幕上的筛选条件，导出来和看到的一致。
    走 M16 导出闸门（目前生产上没开；开了以后非管理层要先申请）。"""
    from ..deps import ensure_can_export
    ensure_can_export(current)
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    data = await _payables_due_data(db, current)
    rows = _due_filter(data["rows"], bucket, q)

    wb = Workbook()
    ws = wb.active
    ws.title = "应付到期"
    ws.append([f"应付到期表（{data['today']}，到期日 = 到货日期 + 供应商账期天数；期初余额已含的不重复算）"])
    ws["A1"].font = Font(bold=True, size=12)
    head = ["到期日", "还剩天数", "状态", "供应商", "结算方式", "账期(天)", "采购单号", "项目编号",
            "物料", "规格", "采购员", "到货日期", "收货金额", "已付", "欠款", "请款"]
    ws.append(head)
    for c in ws[2]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F3A5F")
        c.alignment = Alignment(horizontal="center")
    red = PatternFill("solid", fgColor="FDE2E1")
    for r in rows:
        ws.append([r["due_date"] or "", r["days_left"] if r["days_left"] is not None else "",
                   r["bucket_label"], r["supplier"], r["settlement_type"],
                   r["credit_days"] if r["credit_days"] is not None else "",
                   r["po_no"], r["project_code"], r["item_name"], r["spec"], r["buyer"],
                   r["arrival_date"], r["received_amount"], r["paid_amount"], r["outstanding"],
                   r["request_state"]])
        if r["bucket"] == "overdue":
            for c in ws[ws.max_row]:
                c.fill = red
    ws.append([])
    ws.append(["合计", "", "", f"{len(rows)} 条", "", "", "", "", "", "", "", "", "", "",
               round(sum(r["outstanding"] for r in rows), 2), ""])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for row in ws.iter_rows(min_row=3):
        for idx in (12, 13, 14):          # 收货/已付/欠款 三列按金额格式
            row[idx].number_format = "#,##0.00"
    for col, w in zip("ABCDEFGHIJKLMNOP", (12, 9, 11, 28, 9, 8, 18, 12, 18, 16, 9, 12, 12, 12, 12, 11)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A3"

    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)
    fname = f"应付到期表_{data['today']}.xlsx"
    return StreamingResponse(
        bio,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.get("/reports/overview", response_model=schemas.PurchaseKPI)
async def report_overview(
    current: models.User = Depends(require_roles("buyer", "buyer_lead", "finance")),
    db: AsyncSession = Depends(get_db),
):
    from datetime import date
    today = date.today()
    this_month = today.strftime("%Y-%m")
    q_start_month = ((today.month - 1) // 3) * 3 + 1
    this_quarter_prefix = f"{today.year:04d}-{q_start_month:02d}"
    this_year = str(today.year)

    items = await _report_items(db, current)

    month_amount = sum(
        i.received_amount or 0 for i in items
        if (i.delivery_date or "").startswith(this_month)
    )
    # 🆕 金额审计：季度原来只有下界，日期在本季之后的行（含手误 2027）全进本季，季度额能大于年度额
    _q_lo = f"{today.year:04d}-{q_start_month:02d}-01"
    _q_hi = f"{today.year:04d}-{q_start_month + 2:02d}-31"
    quarter_amount = sum(
        i.received_amount or 0 for i in items
        if _q_lo <= (i.delivery_date or "") <= _q_hi
    )
    year_amount = sum(
        i.received_amount or 0 for i in items
        if (i.delivery_date or "").startswith(this_year)
    )

    # 🆕 需求五：受限采购员的期初/待审请款也按本人隔离（管理层/主管看全部）
    restricted = _buyer_restricted(current)
    my_sids = None
    if restricted:
        my_sids = {s.id for s in (await db.execute(select(models.Supplier).where(
            models.Supplier.created_by == current.id))).scalars().all()}
    ob_objs = {ob.supplier_id: ob for ob in (await db.execute(select(models.SupplierOpeningBalance))).scalars().all()}
    ob_total = sum((ob.outstanding_amount or 0) for sid_, ob in ob_objs.items()
                   if my_sids is None or sid_ in my_sids)
    # 🆕 应付口径与账目一览同一套（_ap_bucket）：只算已到货、期初日期之后的明细
    ap_items = [i for i in items if _ap_bucket(i, ob_objs.get(i.supplier_id)) == "ap"]
    total_received = sum(i.received_amount or 0 for i in ap_items)
    total_paid = sum(i.paid_amount or 0 for i in ap_items)
    total_outstanding = round(ob_total + total_received - total_paid, 2)

    pr_stmt = select(func.count(models.PaymentRequest.id)).where(
        models.PaymentRequest.status == "pending")
    if restricted:
        # 需求四：与请款列表口径一致——按关联采购明细的下单采购员隔离
        mine = (
            select(models.PaymentRequestItem.request_id)
            .join(
                models.PurchaseItem,
                models.PaymentRequestItem.item_id == models.PurchaseItem.id,
            )
            .where(models.PurchaseItem.buyer_id == current.id)
        )
        pr_stmt = pr_stmt.where(models.PaymentRequest.id.in_(mine))
    pr_r = await db.execute(pr_stmt)
    pending_count = pr_r.scalar() or 0

    return schemas.PurchaseKPI(
        month_amount=month_amount,
        quarter_amount=quarter_amount,
        year_amount=year_amount,
        total_outstanding=max(total_outstanding, 0),
        pending_requests=pending_count,
    )


@router.get("/reports/monthly-trend", response_model=List[schemas.PurchaseMonthlyPoint])
async def report_monthly_trend(
    months: int = Query(12),
    current: models.User = Depends(require_roles("buyer", "buyer_lead", "finance")),
    db: AsyncSession = Depends(get_db),
):
    from datetime import date
    items = await _report_items(db, current)

    by_month: dict = defaultdict(lambda: {"amount": 0.0, "paid": 0.0})
    for i in items:
        m = (i.delivery_date or "")[:7]
        if m:
            by_month[m]["amount"] += i.received_amount or 0
        # 🆕 金额审计：已付按**付款月**归集（原按下单月：7 月下单 9 月付款的钱画在 7 月，趋势图失真）
        pm = (i.paid_date or "")[:7] or m
        if pm and (i.paid_amount or 0):
            by_month[pm]["paid"] += i.paid_amount or 0

    today = date.today()
    result = []
    for delta in range(months - 1, -1, -1):
        total_months = today.year * 12 + today.month - 1 - delta
        y = total_months // 12
        m = total_months % 12 + 1
        key = f"{y:04d}-{m:02d}"
        g = by_month.get(key, {"amount": 0.0, "paid": 0.0})
        result.append(schemas.PurchaseMonthlyPoint(month=key, amount=g["amount"], paid=g["paid"]))
    return result


@router.get("/reports/by-buyer", response_model=List[schemas.PurchaseBuyerRow])
async def report_by_buyer(
    current: models.User = Depends(require_roles("buyer", "buyer_lead", "finance")),
    db: AsyncSession = Depends(get_db),
):
    items = await _report_items(db, current)
    by_buyer: dict = defaultdict(lambda: {"name": "未知", "amount": 0.0, "count": 0})
    for i in items:
        bid = i.buyer_id or 0
        by_buyer[bid]["amount"] += i.received_amount or 0
        by_buyer[bid]["count"] += 1
        if i.buyer:
            by_buyer[bid]["name"] = _uname(i.buyer) or "未知"
    return [
        schemas.PurchaseBuyerRow(
            buyer_id=bid if bid else None,
            buyer_name=v["name"],
            amount=v["amount"],
            count=v["count"],
        )
        for bid, v in sorted(by_buyer.items(), key=lambda x: -x[1]["amount"])
    ]


@router.get("/reports/by-project", response_model=List[schemas.PurchaseProjectRow])
async def report_by_project(
    q: Optional[str] = Query(None),
    current: models.User = Depends(require_roles("buyer", "buyer_lead", "finance")),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(models.PurchaseItem)
    if _buyer_restricted(current):   # 🆕 需求五：采购员只看自己
        stmt = stmt.where(models.PurchaseItem.buyer_id == current.id)
    if q:
        stmt = stmt.where(models.PurchaseItem.project_code.ilike(f"%{q}%"))
    r = await db.execute(stmt)
    items = r.scalars().all()
    by_proj: dict = defaultdict(lambda: {"amount": 0.0, "count": 0})
    for i in items:
        code = i.project_code or "（无项目编号）"
        by_proj[code]["amount"] += i.received_amount or 0
        by_proj[code]["count"] += 1
    return [
        schemas.PurchaseProjectRow(project_code=code, amount=v["amount"], count=v["count"])
        for code, v in sorted(by_proj.items(), key=lambda x: -x[1]["amount"])
    ]


@router.get("/reports/top-suppliers", response_model=List[schemas.PurchaseTopSupplier])
async def report_top_suppliers(
    limit: int = Query(10),
    current: models.User = Depends(require_roles("buyer", "buyer_lead", "finance")),
    db: AsyncSession = Depends(get_db),
):
    items = await _report_items(db, current)
    by_sup: dict = defaultdict(lambda: {"name": "", "amount": 0.0, "count": 0})
    for i in items:
        by_sup[i.supplier_id]["amount"] += i.received_amount or 0
        by_sup[i.supplier_id]["count"] += 1
        if i.supplier:
            by_sup[i.supplier_id]["name"] = i.supplier.name
    top = sorted(by_sup.items(), key=lambda x: -x[1]["amount"])[:limit]
    return [
        schemas.PurchaseTopSupplier(
            supplier_id=sid, supplier_name=v["name"],
            amount=v["amount"], count=v["count"],
        )
        for sid, v in top
    ]


@router.get("/reports/supplier-trend")
async def report_supplier_trend(
    months: int = Query(12, ge=1, le=36),
    top: int = Query(5, ge=1, le=10),
    current: models.User = Depends(require_roles("buyer", "buyer_lead", "finance")),
    db: AsyncSession = Depends(get_db),
):
    """🆕 需求十二：Top-N 供应商近 N 月采购额趋势（多折线图数据源）。
    返回 { months:[YYYY-MM...], series:[{supplier_id, supplier_name, points:[各月采购额], total}] }。
    ——体现：谁是主力供应商、各供应商采购额随时间的走势、是否有集中/波动。"""
    from datetime import date
    items = await _report_items(db, current)
    today = date.today()
    month_keys = []
    for delta in range(months - 1, -1, -1):
        tm = today.year * 12 + today.month - 1 - delta
        month_keys.append(f"{tm // 12:04d}-{tm % 12 + 1:02d}")
    idx = {k: i for i, k in enumerate(month_keys)}
    by_sup_month: dict = defaultdict(lambda: [0.0] * months)
    total_by_sup: dict = defaultdict(float)
    name_by_sup: dict = {}
    for it in items:
        m = (it.delivery_date or "")[:7]
        amt = it.received_amount or 0
        total_by_sup[it.supplier_id] += amt
        if it.supplier:
            name_by_sup[it.supplier_id] = it.supplier.name
        if m in idx:
            by_sup_month[it.supplier_id][idx[m]] += amt
    top_sids = [sid for sid, _ in sorted(total_by_sup.items(), key=lambda x: -x[1])[:top]]
    series = [{
        "supplier_id": sid,
        "supplier_name": name_by_sup.get(sid, f"#{sid}"),
        "points": [round(x, 2) for x in by_sup_month[sid]],
        "total": round(total_by_sup[sid], 2),
    } for sid in top_sids if total_by_sup[sid] > 0]
    return {"months": month_keys, "series": series}


# ==================== 🆕 #167 仓库采购申请（仓库发起 → 采购部处理）====================
# 🆕 请购申请人角色：仓库 + 设计师(设计师请购单,与仓库同一流程/推送)
# 🆕 #198 电工部、🆕 生产部 也可提请购单（与仓库/设计同一流程：指定采购员→推送→行级隔离）
_PREQ_WAREHOUSE = ("warehouse", "warehouse_lead", "designer", "design_lead", "electrician", "electric_lead",
                   "pm_lead", "production_clerk", "assembler", "sheetmetal", "sealing")  # 🆕 #223 封板组漏加→请购单403
_PREQ_VIEW = _PREQ_WAREHOUSE + ("buyer", "buyer_lead", "buyer_standard", "buyer_outsource",
                                "finance", "finance_lead")


_CN_TZ = timezone(_td(hours=8))   # 服务器/容器是 UTC，业务日期一律按中国时间算


def _need_days(need_date: Optional[str]) -> Optional[int]:
    """🆕 #401 需求时间距今天几天（负数=已过期）。

    ⚠️ 在**服务端**算，不要让前端各算各的：客户端时区/时钟不一定准，
       而"还剩几天"直接决定这行标不标红——三个页面各写一份迟早对不上。"""
    if not need_date:
        return None
    try:
        d = datetime.strptime(need_date[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None
    return (d - datetime.now(_CN_TZ).date()).days


def _preq_out(pr: models.PurchaseRequest, atts: Optional[list[dict]] = None) -> schemas.PurchaseRequestOut:
    return schemas.PurchaseRequestOut(
        id=pr.id, requester_id=pr.requester_id, requester_name=_uname(pr.requester),
        buyer_id=pr.buyer_id, buyer_name=_uname(pr.buyer),
        need_date=pr.need_date, need_days=_need_days(pr.need_date),
        status=pr.status, notes=pr.notes, handler_name=_uname(pr.handler),
        handled_at=pr.handled_at, reject_reason=pr.reject_reason, created_at=pr.created_at,
        lines=[schemas.PurchaseRequestLineOut(
            id=l.id, item_name=l.item_name, spec=l.spec, qty=l.qty,
            project_code=l.project_code, notes=l.notes) for l in pr.lines],
        attachments=atts or [],
    )


async def _preq_atts(db: AsyncSession, pr_ids: list[int]) -> dict[int, list[dict]]:
    """🆕 #245/#246 批量取请购单直传附件 {pr_id: [{id,name}]}。"""
    if not pr_ids:
        return {}
    rows = (await db.execute(select(models.Attachment).where(
        models.Attachment.biz_type == "purchase_request",
        models.Attachment.biz_id.in_(pr_ids)).order_by(models.Attachment.id))).scalars().all()
    out: dict[int, list[dict]] = {}
    for a in rows:
        out.setdefault(a.biz_id, []).append({"id": a.id, "name": a.name})
    return out


@router.get("/buyers")
async def list_buyers(
    current: models.User = Depends(require_roles(*_PREQ_VIEW)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 #2 采购员下拉（仓库提采购申请时指定推给谁）。取有采购下单角色的在职用户。"""
    r = await db.execute(
        select(models.User).where(models.User.is_active == True)  # noqa: E712
        .order_by(models.User.full_name))
    codes = {"buyer", "buyer_lead", "buyer_standard", "buyer_outsource"}
    out = []
    for u in r.scalars().all():
        if u.role_codes & codes:
            out.append({"id": u.id, "name": _uname(u)})
    return out


def _preq_warehouse_only(u: models.User) -> bool:
    return u.has_role(*_PREQ_WAREHOUSE) and not u.has_role(
        "buyer", "buyer_lead", "buyer_standard", "buyer_outsource", "admin", "manager")


def _preq_buyer_scoped(u: models.User) -> bool:
    """🆕 反馈#283：可见权限跟着指定采购员走——只持有普通采购角色且非主管/管理层的账号，
    采购申请列表/操作都只看「指定给我的 + 未指定的」。
    注意判定看 buyer 身份而非绕开财务：王芹这类 buyer+finance 多角色账号照样受限；
    纯财务（无采购角色）、采购主管、admin/manager 不受限。"""
    return (u.has_role("buyer", "buyer_standard", "buyer_outsource")
            and not u.has_role("admin", "manager", "buyer_lead"))


def _preq_check_buyer_scope(pr: "models.PurchaseRequest", u: models.User):
    """指定了采购员的申请，非指定采购员（非主管/管理层）不可查看/处理。"""
    if pr.buyer_id and pr.buyer_id != u.id and _preq_buyer_scoped(u):
        raise HTTPException(403, "该申请已指定采购员，仅指定采购员可见/处理")


@router.get("/purchase-requests/{prid}/pdf")
async def download_purchase_request_pdf(
    prid: int,
    current: models.User = Depends(require_roles(*_PREQ_VIEW)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 反馈#232：采购申请查看/打印成正式采购申请单 PDF。仓库/设计师(非采购)只能看自己提的。"""
    r = await db.execute(select(models.PurchaseRequest).where(models.PurchaseRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "采购申请不存在")
    if _preq_warehouse_only(current) and pr.requester_id != current.id:
        raise HTTPException(403, "只能查看自己提交的采购申请")
    _preq_check_buyer_scope(pr, current)  # 🆕 #283：指定采购员的申请非指定采购员不可见
    pdf_bytes = _render_preq_pdf(pr, _uname(pr.requester), _uname(pr.buyer))
    fname = quote(f"采购申请单_SQ{pr.id:05d}.pdf")
    return StreamingResponse(BytesIO(pdf_bytes), media_type="application/pdf",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"})


@router.post("/purchase-requests", response_model=schemas.PurchaseRequestOut)
async def create_purchase_request(
    body: schemas.PurchaseRequestCreate,
    current: models.User = Depends(require_roles(*_PREQ_WAREHOUSE)),
    db: AsyncSession = Depends(get_db),
):
    """仓库/设计师发起采购申请（列出要买什么）→ 推送指定采购员(未指定则全体)，采购部处理。"""
    lines = [l for l in body.lines if (l.item_name or "").strip()]
    # 🆕 #245/#246 二选一：逐行填明细 或 直接上传文件——两者至少有其一
    if not lines and not body.attachment_ids:
        raise HTTPException(400, "请至少填写一行要采购的物料，或上传采购文件")
    pr = models.PurchaseRequest(requester_id=current.id, buyer_id=body.buyer_id,
                                need_date=(body.need_date or "").strip() or None,
                                status="pending", notes=body.notes)
    db.add(pr)
    await db.flush()
    for l in lines:
        db.add(models.PurchaseRequestLine(
            request_id=pr.id, item_name=l.item_name.strip(), spec=l.spec,
            qty=l.qty, project_code=l.project_code, notes=l.notes))
    # 🆕 #245/#246 把预上传的附件（biz_id 尚为空）绑定到本单——只认自己刚传的 purchase_request 附件
    if body.attachment_ids:
        atts = (await db.execute(select(models.Attachment).where(
            models.Attachment.id.in_(body.attachment_ids),
            models.Attachment.biz_type == "purchase_request",
            models.Attachment.biz_id.is_(None),
            models.Attachment.uploaded_by == current.id))).scalars().all()
        for a in atts:
            a.biz_id = pr.id
    await db.commit()
    # 🆕 反馈#242：指定了采购员 → 只推给他本人（他人的任务单不该骚扰无关采购员，
    #   尤其王芹这类兼任 buyer 副角色的账号）。未指定 → 才推给全体采购员/主管。
    #   —— 这半是回退 #205「一律推全体」的推送口径；列表可见性不动（仍全员可见）。
    #   （#205 原意是"列表全员可见，所以也通知全员"，但用户反馈指派后仍全员通知太吵。）
    try:
        bname = None
        if body.buyer_id:
            bu = (await db.execute(select(models.User).where(
                models.User.id == body.buyer_id))).scalar_one_or_none()
            bname = _uname(bu) if bu else None
        uids: set = set()
        # 🆕 #401 需求时间进推送正文：采购在企微上一眼就知道急不急，不用点进系统才看到
        nd = f"，需求时间 {pr.need_date}" if pr.need_date else ""
        if body.buyer_id:
            # 指定了采购员：只推给他一人
            text = f"采购申请：{_uname(current)} 提交 {len(lines)} 项{nd}，指派给你，请处理"
            uids = {body.buyer_id}
        else:
            # 未指定：推给全体采购员/主管（主/副角色并集去重——含以副角色持有 buyer 的用户）
            text = f"采购申请：{_uname(current)} 提交 {len(lines)} 项待采购物料{nd}，请处理"
            rids = [r for (r,) in (await db.execute(select(models.Role.id).where(
                models.Role.code.in_(("buyer", "buyer_lead", "buyer_standard", "buyer_outsource"))))).all()]
            if rids:
                sub = select(models.UserRole.user_id).where(models.UserRole.role_id.in_(rids))
                urs = await db.execute(select(models.User.id).where(
                    models.User.is_active == True,  # noqa: E712
                    or_(models.User.role_id.in_(rids), models.User.id.in_(sub))))
                uids = {u for (u,) in urs.all()}
        for uid in uids:
            db.add(models.Message(to_user_id=uid, kind="info", text=text,
                                  biz_type="purchase_request", biz_id=pr.id))
        await db.commit()
    except Exception:
        pass
    r = await db.execute(select(models.PurchaseRequest).where(models.PurchaseRequest.id == pr.id))
    atts = await _preq_atts(db, [pr.id])
    return _preq_out(r.scalar_one(), atts.get(pr.id))


@router.get("/purchase-requests", response_model=List[schemas.PurchaseRequestOut])
async def list_purchase_requests(
    status: Optional[str] = Query(None),
    current: models.User = Depends(require_roles(*_PREQ_VIEW)),
    db: AsyncSession = Depends(get_db),
):
    """采购申请列表：仓库/设计师(非采购)只看自己提的；
    🆕 反馈#283：普通采购员只看「指定给我的 + 未指定的」（可见权限跟着指定采购员走），
    采购主管/管理层/纯财务查看角色不受限。"""
    stmt = select(models.PurchaseRequest).order_by(models.PurchaseRequest.created_at.desc())
    if status:
        stmt = stmt.where(models.PurchaseRequest.status == status)
    if _preq_warehouse_only(current):
        stmt = stmt.where(models.PurchaseRequest.requester_id == current.id)
    elif _preq_buyer_scoped(current):
        stmt = stmt.where(or_(models.PurchaseRequest.buyer_id == current.id,
                              models.PurchaseRequest.buyer_id.is_(None)))
    r = await db.execute(stmt)
    prs = list(r.scalars().all())
    atts = await _preq_atts(db, [pr.id for pr in prs])
    return [_preq_out(pr, atts.get(pr.id)) for pr in prs]


@router.put("/purchase-requests/{prid}/handle")
async def handle_purchase_request(
    prid: int,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    """采购员/主管把申请标记为「已处理」(已按此下单)。
    🆕 反馈#283：指定了采购员的申请仅指定采购员（或主管/管理层）可处理。"""
    r = await db.execute(select(models.PurchaseRequest).where(models.PurchaseRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "申请不存在")
    _preq_check_buyer_scope(pr, current)
    pr.status = "done"
    pr.handled_by = current.id
    pr.handled_at = datetime.now(timezone.utc)
    if pr.requester_id:
        db.add(models.Message(to_user_id=pr.requester_id, kind="info",
                              text=f"你的采购申请 #{pr.id} 已被采购部处理", biz_type="purchase_request", biz_id=pr.id))
    await db.commit()
    return {"ok": True}


@router.put("/purchase-requests/{prid}/reject")
async def reject_purchase_request(
    prid: int,
    body: schemas.PaymentRejectIn,
    current: models.User = Depends(require_roles(*_WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
):
    r = await db.execute(select(models.PurchaseRequest).where(models.PurchaseRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "申请不存在")
    _preq_check_buyer_scope(pr, current)  # 🆕 #283：指定采购员的申请仅指定人可驳回
    pr.status = "rejected"
    pr.handled_by = current.id
    pr.handled_at = datetime.now(timezone.utc)
    pr.reject_reason = (body.reason or "").strip() or None
    if pr.requester_id:
        db.add(models.Message(to_user_id=pr.requester_id, kind="warn",
                              text=f"你的采购申请 #{pr.id} 被采购部驳回：{pr.reject_reason or '无原因'}",
                              biz_type="purchase_request", biz_id=pr.id))
    await db.commit()
    return {"ok": True}


@router.delete("/purchase-requests/{prid}")
async def delete_purchase_request(
    prid: int,
    current: models.User = Depends(require_roles(*_PREQ_VIEW)),
    db: AsyncSession = Depends(get_db),
):
    """删除采购申请：仅本人(申请人)或管理层可删。"""
    r = await db.execute(select(models.PurchaseRequest).where(models.PurchaseRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "申请不存在")
    if pr.requester_id != current.id and not current.has_role("admin", "manager"):
        raise HTTPException(403, "只能删除自己提交的采购申请")
    await db.delete(pr)
    await db.commit()
    return {"ok": True}


async def _preq_editable(db: AsyncSession, prid: int, current: models.User) -> models.PurchaseRequest:
    """🆕 反馈#418 行级改/删共用守卫：本人(或管理层) + 仅待处理。
    已处理/已驳回的单不能再改——采购已经按原样动过了，改了对方也看不见，只会让记录说谎。"""
    r = await db.execute(select(models.PurchaseRequest).where(models.PurchaseRequest.id == prid))
    pr = r.scalar_one_or_none()
    if not pr:
        raise HTTPException(404, "申请不存在")
    if pr.requester_id != current.id and not current.has_role("admin", "manager"):
        raise HTTPException(403, "只能改自己提交的采购申请")
    if pr.status != "pending":
        raise HTTPException(400, "这张申请采购部已经处理过了，不能再改；有变化请重新提一张")
    return pr


@router.put("/purchase-requests/{prid}/lines/{lid}", response_model=schemas.PurchaseRequestOut)
async def update_purchase_request_line(
    prid: int,
    lid: int,
    data: schemas.PurchaseRequestLineIn,
    current: models.User = Depends(require_roles(*_PREQ_VIEW)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 反馈#418（王利利）：待处理的申请逐行修改——数量写错/规格要补充，不用整单删了重提。"""
    pr = await _preq_editable(db, prid, current)
    line = next((x for x in pr.lines if x.id == lid), None)
    if not line:
        raise HTTPException(404, "明细行不存在")
    line.item_name = data.item_name.strip()
    line.spec = (data.spec or "").strip() or None
    line.qty = data.qty
    line.project_code = (data.project_code or "").strip() or None
    line.notes = (data.notes or "").strip() or None
    await db.commit()
    await db.refresh(pr)
    atts = await _preq_atts(db, [pr.id])
    return _preq_out(pr, atts.get(pr.id, []))


@router.delete("/purchase-requests/{prid}/lines/{lid}")
async def delete_purchase_request_line(
    prid: int,
    lid: int,
    current: models.User = Depends(require_roles(*_PREQ_VIEW)),
    db: AsyncSession = Depends(get_db),
):
    """🆕 反馈#418：待处理的申请删掉某一行。只剩一行时不让删——那等于删整单，走整单删除更明确。"""
    pr = await _preq_editable(db, prid, current)
    line = next((x for x in pr.lines if x.id == lid), None)
    if not line:
        raise HTTPException(404, "明细行不存在")
    if len(pr.lines) <= 1:
        raise HTTPException(400, "只剩最后一行了——不要这张申请的话，请直接点整单的「删除」")
    await db.delete(line)
    await db.commit()
    return {"ok": True}
