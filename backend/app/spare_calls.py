"""销售调用备机。余额由原备机下单数量减去有效销售调用量得到。"""
import re

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import models, schemas
from .data_migration import _is_spare


def ordered_quantity(extra: dict) -> tuple[int, str]:
    value = extra.get("__o__数量", extra.get("__h__数量"))
    match = re.fullmatch(r"([0-9]+)(?:\.0+)?\s*(台|套)?", str(value or "").strip())
    return (int(match[1]), match[2] or "台") if match else (0, "台")


async def lock_project(db: AsyncSession, project_id: int):
    """串行处理同一备机的调用、原下单数量修改及作废。"""
    project = models.Project
    if db.get_bind().dialect.name == "sqlite":
        # SQLite 忽略 FOR UPDATE；先取得写锁，再读取数量。
        await db.execute(update(project).where(project.id == project_id)
                         .values(id=project.id, updated_at=project.updated_at)
                         .execution_options(synchronize_session=False))
    return await db.scalar(select(project).where(project.id == project_id)
                           .with_for_update(of=project).execution_options(populate_existing=True))


async def lock_sales_ledger(db: AsyncSession, ledger_id: int):
    ledger = models.SalesLedger
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(update(ledger).where(ledger.id == ledger_id).values(id=ledger.id)
                         .execution_options(synchronize_session=False))
    else:
        await db.execute(select(ledger.id).where(ledger.id == ledger_id).with_for_update())


async def lock_calling_order(db: AsyncSession, sales_project_id: int):
    """与审批、作废串行；先拿锁再读业务状态，避免使用等待前读到的旧状态。"""
    ledger = models.SalesLedger
    ledger_id = await db.scalar(select(ledger.id).join(models.SpareCall, models.SpareCall.ledger_id == ledger.id)
                                .where(ledger.project_id == sales_project_id))
    if ledger_id is None:
        return None
    await lock_sales_ledger(db, ledger_id)
    return await db.scalar(select(ledger).where(ledger.id == ledger_id).execution_options(populate_existing=True))


async def used_quantities(db: AsyncSession, project_ids: list[int], exclude_ledger_id: int | None = None):
    if not project_ids:
        return {}
    call, ledger, project, shipment = models.SpareCall, models.SalesLedger, models.Project, models.Shipment
    # 销售单退回、放弃或作废后释放数量。已实际发货的仍然计入，即使管理员软删了销售项目。
    shipped = select(shipment.id).where(shipment.project_id == project.id, shipment.status == "shipped").exists()
    active = and_(project.is_deleted.is_(False), ledger.order_state.is_distinct_from("draft"),
                  ledger.void_state.is_distinct_from("voided"))
    query = (select(call.spare_project_id, func.sum(call.qty))
             .join(ledger, ledger.id == call.ledger_id).join(project, project.id == ledger.project_id)
             .where(call.spare_project_id.in_(project_ids), or_(shipped, active))
             .group_by(call.spare_project_id))
    if exclude_ledger_id is not None:
        query = query.where(call.ledger_id != exclude_ledger_id)
    return dict((await db.execute(query)).all())


async def available_spares(db: AsyncSession, projects, *, shipped_ids=None, exclude_ledger_id=None):
    spares = [p for p in projects if _is_spare(p)]
    ids = [p.id for p in spares]
    if not ids:
        return {}
    used = await used_quantities(db, ids, exclude_ledger_id)
    if shipped_ids is None:
        shipment = models.Shipment
        shipped_ids = set(await db.scalars(select(shipment.project_id).where(
            shipment.project_id.in_(ids), shipment.status == "shipped")))
    result = {}
    for p in spares:
        total, unit = ordered_quantity(p.extra or {})
        available = max(0, total - used.get(p.id, 0))
        if p.is_deleted or p.status == "已作废" or p.id in shipped_ids:
            available = 0
        result[p.id] = schemas.SpareOption(project_id=p.id, code=p.code, name=p.name,
                                           available_qty=available, unit=unit)
    return result


async def validate_spare_total(db: AsyncSession, project: models.Project, new_extra: dict):
    """允许更正备机原数量；已占用台数及其计量单位须保留。调用前锁项目。"""
    if not _is_spare(project):
        return
    old_qty, old_unit = ordered_quantity(project.extra or {})
    qty, unit = ordered_quantity(new_extra)
    if (old_qty, old_unit) == (qty, unit):
        return
    used = (await used_quantities(db, [project.id])).get(project.id, 0)
    if used and (used > qty or unit != old_unit):
        raise HTTPException(409, f"已有销售订单调用 {used}{old_unit}，原备机数量不能低于已调用量或更改单位")


async def ensure_spare_can_be_voided(db: AsyncSession, project: models.Project):
    used = (await used_quantities(db, [project.id])).get(project.id, 0)
    if used:
        raise HTTPException(409, f"已有销售订单调用这批备机（{used}），不能作废备机")


async def validate_spare_shipment(db: AsyncSession, shipment: models.Shipment):
    if _is_spare(shipment.project):
        source = await lock_project(db, shipment.project_id)
        if source.is_deleted or (await used_quantities(db, [source.id])).get(source.id, 0):
            raise HTTPException(409, "备机已作废或已被销售调用，请核对发货项目")
    else:
        calling = await lock_calling_order(db, shipment.project_id)
        if calling is None:
            return
        if calling.project.is_deleted or calling.void_state == "voided" or calling.order_state:
            raise HTTPException(409, "调用备机的销售订单已作废或尚未生效，不能发货")
    await db.refresh(shipment, attribute_names=["status"])


async def set_order_spare(db: AsyncSession, ledger: models.SalesLedger, data: schemas.SalesOrderCreate,
                          *, editing=False):
    explicit = {"spare_project_id", "spare_qty"} & data.model_fields_set
    if not editing and not explicit:
        return
    call = await db.get(models.SpareCall, ledger.id) if editing else None
    if editing and not explicit:
        if not call:
            return
        spare_id, qty = call.spare_project_id, call.qty
    else:
        spare_id, qty = data.spare_project_id, data.spare_qty
    if spare_id is None:
        if qty:
            raise HTTPException(400, "请先选择备机编号")
        if call:
            await db.delete(call)
        return
    if not 0 < qty <= data.qty:
        raise HTTPException(400, "备机调用数量必须大于零且不能超过销售订单数量")
    p = await lock_project(db, spare_id)
    option = (await available_spares(db, [p], exclude_ledger_id=ledger.id)).get(spare_id) if p else None
    if option is None or option.available_qty < qty:
        remaining = f"{option.available_qty}{option.unit}" if option else "0"
        raise HTTPException(409, f"该备机当前可调用数量为 {remaining}，请重新选择")
    if option.unit != data.unit:
        raise HTTPException(400, f"销售订单单位须与所选备机一致（{option.unit}）")
    if call is None:
        call = models.SpareCall(ledger_id=ledger.id)
        db.add(call)
    call.spare_project_id, call.qty, call.unit = spare_id, qty, option.unit
