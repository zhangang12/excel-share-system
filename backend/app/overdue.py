"""🆕 v3 M15 逾期每日提醒：扫描进行中且超预计完成的任务，推送部门主管 + 抄送管理层。

幂等键 = (order_id, 当日)：同一任务同一天只推一次（防多实例/重复扫描重复发，红线 F2）。
通过站内 messages 去重：若该任务今日已有 biz_type='order_overdue' 的消息则跳过。
启动期挂 asyncio 周期任务；也可由 cron 调 POST /api/internal/overdue-scan。
"""
import asyncio
import logging
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from . import models
from .config import settings

# 业务时区(中国 UTC+8)；messages.created_at 由 func.now() 落 UTC。
# 幂等与逾期判定统一用业务自然日，避免 UTC/本地日界错位导致重复推送(#78)。
_CN_TZ = timezone(timedelta(hours=8))


def _cn_date(ts: datetime) -> str:
    """把存储的 created_at(UTC；SQLite 为 naive、PG 为 aware) 归一到业务(中国)自然日。"""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(_CN_TZ).date().isoformat()
from .database import SessionLocal
from .dept_config import DEPTS
from .notify import push_message

log = logging.getLogger("overdue")


async def scan_overdue(db: AsyncSession) -> dict:
    """扫描逾期任务并推送（幂等）。返回 {scanned, notified}。"""
    today_s = datetime.now(_CN_TZ).date().isoformat()  # 业务(中国)今天
    r = await db.execute(
        select(models.DeptOrder).where(
            models.DeptOrder.status == "in_progress",
            models.DeptOrder.due_date.isnot(None),
            models.DeptOrder.due_date < today_s,
        )
    )
    # 🆕 电工三步流：主板完成那一刻考核就结了（done_date 已写、效率已算、逾期已提醒过一次），
    #   但 status 要等电路完成才置 done。不排掉的话，这批单子会被当成"进行中且超期"
    #   **每天继续报逾期**——考核都结了还天天挨骂，提醒就废了。
    orders = [o for o in r.scalars().all()
              if not (o.dept == "electric" and getattr(o, "mainboard_done_flag", False))]
    notified = 0
    for o in orders:
        # 幂等：该任务今日是否已推过逾期提醒（查 messages biz_type=order_overdue 当日）
        r = await db.execute(
            select(models.Message.created_at).where(
                models.Message.biz_type == "order_overdue",
                models.Message.biz_id == o.id,
            )
        )
        already_today = any(
            ts and _cn_date(ts) == today_s for (ts,) in r.all()
        )
        if already_today:
            continue

        cfg = DEPTS.get(o.dept)
        if not cfg:
            continue
        over_days = (date.fromisoformat(today_s) - date.fromisoformat(o.due_date)).days
        wname = (o.worker.full_name or o.worker.username) if o.worker else "—"
        code = o.project.code if o.project else f"#{o.project_id}"
        text = (f"【逾期提醒】{cfg['name']} {code} 预计 {o.due_date} 应完成，"
                f"已逾期 {over_days} 天（负责人：{wname}），请尽快处理。")
        await push_message(db, to_role=cfg["lead_role"], kind="warn",
                           text=text, biz_type="order_overdue", biz_id=o.id)
        await push_message(db, to_role="manager", kind="warn",
                           text=text, biz_type="order_overdue", biz_id=o.id)
        notified += 1

    if notified:
        log.info("[scan_overdue] 推送 %d 个逾期任务提醒（共扫描 %d）", notified, len(orders))
    return {"scanned": len(orders), "notified": notified}


async def scan_balance_due(db: AsyncSession, *, advance_days: int = 14) -> dict:
    """🆕 尾款到期提醒：尾款日期(balance_date)前 advance_days 天起触发，
    每条台账**只提醒一次**（终身去重），推送销售本人 + 抄送销售主管(sales_lead) + 管理层(manager)。

    幂等键 = (biz_type='balance_due', biz_id=ledger.id)：只要历史上推过就跳过
    （区别于逾期提醒的「按天去重」，尾款提醒口径是「只提醒一次即可」，用户 2026-06-17 确认）。
    返回 {scanned, notified}。
    """
    today = datetime.now(_CN_TZ).date()
    # balance_date <= 今天+advance_days 即进入提醒窗（含已逾期）；ISO 字符串可直接字典序比较
    threshold = (today + timedelta(days=advance_days)).isoformat()
    # 🆕 金额审计(2026-09-09)：作废订单（项目软删）不再催尾款——作废只软删项目、四段款不清零，原来照样推催办
    r = await db.execute(
        select(models.SalesLedger)
        .join(models.Project, models.SalesLedger.project_id == models.Project.id)
        .where(
            models.Project.is_deleted == False,  # noqa: E712
            models.SalesLedger.balance > 0,
            models.SalesLedger.balance_date.isnot(None),
            models.SalesLedger.balance_date != "",
            models.SalesLedger.balance_date <= threshold,
        )
    )
    ledgers = list(r.scalars().all())
    notified = 0
    for led in ledgers:
        # 幂等：该台账历史上是否已推过尾款提醒（任意时间，非当日）→ 只提醒一次
        r = await db.execute(
            select(models.Message.id).where(
                models.Message.biz_type == "balance_due",
                models.Message.biz_id == led.id,
            ).limit(1)
        )
        if r.scalar_one_or_none() is not None:
            continue
        try:
            due = date.fromisoformat(led.balance_date)
        except (ValueError, TypeError):
            continue  # 脏数据(非法日期)跳过，避免误推
        p = led.project
        code = p.code if p else f"#{led.project_id}"
        name = p.name if p else ""
        days = (due - today).days
        when = (f"还有 {days} 天到期" if days > 0
                else ("今天到期" if days == 0 else f"已逾期 {-days} 天"))
        text = (f"【尾款提醒】{code} {name} 尾款 ¥{led.balance:,.0f} 预计 {led.balance_date} 到期"
                f"（{when}），请及时跟进收款。")
        # 销售本人 + 抄送主管/管理层；三条均带同一 biz 键，下次扫描即被去重
        if led.sales_uid:
            await push_message(db, to_user_id=led.sales_uid, kind="wx",
                               text=text, biz_type="balance_due", biz_id=led.id)
        await push_message(db, to_role="sales_lead", kind="warn",
                           text=text, biz_type="balance_due", biz_id=led.id)
        await push_message(db, to_role="manager", kind="warn",
                           text=text, biz_type="balance_due", biz_id=led.id)
        notified += 1

    if notified:
        log.info("[scan_balance_due] 推送 %d 条尾款到期提醒（共扫描 %d）", notified, len(ledgers))
    return {"scanned": len(ledgers), "notified": notified}


async def scan_balance_overdue(db: AsyncSession) -> dict:
    """🆕 盈利改善2·逾期尾款每周升级催办（补上 scan_balance_due「终身只提醒一次」之后的盲区）。

    balance>0 且 balance_date < 今天 的台账：每 7 天催一次，逐级升级——
    第 1 周内 → 销售本人；第 2 周 → +销售主管；第 3 周起 → +管理层。
    幂等：biz_type='balance_overdue'，距最近一次催办不足 7 天则跳过。返回 {scanned, notified}。
    """
    today = datetime.now(_CN_TZ).date()
    r = await db.execute(
        select(models.SalesLedger).where(
            models.SalesLedger.balance > 0,
            models.SalesLedger.balance_date.isnot(None),
            models.SalesLedger.balance_date != "",
            models.SalesLedger.balance_date < today.isoformat(),
        )
    )
    ledgers = list(r.scalars().all())
    notified = 0
    for led in ledgers:
        p = led.project
        if not p or p.is_deleted:
            continue
        try:
            due = date.fromisoformat(led.balance_date)
        except (ValueError, TypeError):
            continue
        over_days = (today - due).days
        if over_days <= 0:
            continue
        # 7 天窗口去重：最近一次周催办距今不足 7 天则跳过
        r2 = await db.execute(
            select(models.Message.created_at).where(
                models.Message.biz_type == "balance_overdue",
                models.Message.biz_id == led.id,
            ).order_by(models.Message.created_at.desc()).limit(1))
        last = r2.scalar_one_or_none()
        if last is not None:
            last_d = date.fromisoformat(_cn_date(last))
            if (today - last_d).days < 7:
                continue
        week = (over_days - 1) // 7 + 1   # 逾期第几周
        text = (f"【尾款催办·第{week}周】{p.code} {p.name} 尾款 ¥{led.balance:,.0f} "
                f"约定 {led.balance_date}，已逾期 {over_days} 天，请立即跟进收款。")
        if led.sales_uid:
            await push_message(db, to_user_id=led.sales_uid, kind="wx",
                               text=text, biz_type="balance_overdue", biz_id=led.id)
        if week >= 2:
            await push_message(db, to_role="sales_lead", kind="warn",
                               text=text + "（升级抄送销售主管）", biz_type="balance_overdue", biz_id=led.id)
        if week >= 3:
            await push_message(db, to_role="manager", kind="warn",
                               text=text + "（升级抄送管理层）", biz_type="balance_overdue", biz_id=led.id)
        notified += 1

    if notified:
        log.info("[scan_balance_overdue] 周催办 %d 条逾期尾款（共扫描 %d）", notified, len(ledgers))
    return {"scanned": len(ledgers), "notified": notified}


async def scan_hr_reminders(db: AsyncSession) -> dict:
    """🆕 人事部一期·到期提醒：合同到期前 30 天(含已过期) / 试用期转正前 7 天。
    每日扫、按员工 7 天窗口去重（同 balance_overdue 模式），推 hr + 管理层。"""
    today = datetime.now(_CN_TZ).date()
    r = await db.execute(select(models.Employee).where(models.Employee.status != "离职"))
    emps = list(r.scalars().all())
    notified = 0
    for e in emps:
        for kind_biz, dt_s, window, label in (
                ("hr_contract", e.contract_end, 30, "合同"),
                ("hr_regular", e.regular_date if e.status == "试用" else None, 7, "试用期转正")):
            if not dt_s:
                continue
            try:
                due = date.fromisoformat(dt_s)
            except (ValueError, TypeError):
                continue
            days = (due - today).days
            if days > window:
                continue
            r2 = await db.execute(
                select(models.Message.created_at).where(
                    models.Message.biz_type == kind_biz,
                    models.Message.biz_id == e.id,
                ).order_by(models.Message.created_at.desc()).limit(1))
            last = r2.scalar_one_or_none()
            if last is not None and (today - date.fromisoformat(_cn_date(last))).days < 7:
                continue
            dept = e.department.name if e.department else "未分部门"
            when = (f"还有 {days} 天" if days > 0 else ("今天" if days == 0 else f"已过 {-days} 天"))
            text = f"【{label}到期提醒】{e.name}（{dept}）{label}日期 {dt_s}（{when}），请及时处理。"
            await push_message(db, to_role="hr", kind="warn", text=text,
                               biz_type=kind_biz, biz_id=e.id)
            await push_message(db, to_role="manager", kind="warn", text=text,
                               biz_type=kind_biz, biz_id=e.id)
            notified += 1
    if notified:
        log.info("[scan_hr_reminders] 推送 %d 条人事到期提醒（共扫描 %d 人）", notified, len(emps))
    return {"scanned": len(emps), "notified": notified}


async def scan_management_todos(db: AsyncSession) -> dict:
    """🆕 管理层待办·每日提醒：
    - 承诺日已过且未「已完成」→ 每日推逾期提醒给收件人 + 抄送下达人。
    - 一直未回复承诺时间（下发满 1 天仍 pending）→ 每日催回复承诺时间。
    幂等键 =(biz_type='mgmt_todo_remind', biz_id=target.id, 当日)：同一待办同一人一天只推一次。"""
    from sqlalchemy.orm import joinedload
    today = datetime.now(_CN_TZ).date()
    today_s = today.isoformat()
    r = await db.execute(
        select(models.ManagementTodoTarget)
        .options(joinedload(models.ManagementTodoTarget.todo)
                 .joinedload(models.ManagementTodo.creator),
                 joinedload(models.ManagementTodoTarget.user))
        .where(models.ManagementTodoTarget.status != "done"))
    targets = list(r.scalars().all())
    notified = 0
    for t in targets:
        todo = t.todo
        if todo is None:
            continue
        # 逾期 = 未完成且已过截止日；截止日取「管理层 due_date」与「收件人承诺日」最早者(#251)
        overdue = False
        over_ref = None      # 触发逾期的日期（用于文案/天数）
        for d in (t.committed_at if t.status == "committed" else None, todo.due_date):
            if not d:
                continue
            try:
                if date.fromisoformat(d) < today:
                    overdue = True
                    over_ref = d if over_ref is None else min(over_ref, d)
            except (ValueError, TypeError):
                continue
        # 未回复承诺时间：下发满 1 天仍 pending 才开始催（当天不催）；已逾期则不再走待回复
        need_reply = False
        if t.status == "pending" and not overdue:
            created_d = date.fromisoformat(_cn_date(todo.created_at))
            need_reply = (today - created_d).days >= 1
        if not overdue and not need_reply:
            continue
        # 幂等：该待办·该人今日是否已推过
        r2 = await db.execute(
            select(models.Message.created_at).where(
                models.Message.biz_type == "mgmt_todo_remind",
                models.Message.biz_id == t.id,
            ).order_by(models.Message.created_at.desc()).limit(1))
        last = r2.scalar_one_or_none()
        if last is not None and _cn_date(last) == today_s:
            continue

        title = todo.title
        if overdue:
            over_days = (today - date.fromisoformat(over_ref)).days
            kind_txt = "承诺" if over_ref == t.committed_at else "要求"
            text = (f"【待办逾期】你的待办「{title}」{kind_txt} {over_ref} 完成，"
                    f"已逾期 {over_days} 天，请尽快完成并点「已完成」，或申请顺延。")
        else:
            text = f"【待办待回复】你有一条待办「{title}」尚未回复承诺完成时间，请尽快回复。"
        # biz_id 用 target.id 做当日去重键（与「按 order/ledger 去重」同理）
        await push_message(db, to_user_id=t.user_id, kind="warn", text=text,
                           biz_type="mgmt_todo_remind", biz_id=t.id)
        # 抄送下达人（逾期才抄送，避免未回复也打扰管理层）
        if overdue and todo.created_by:
            cc = (f"【待办逾期·抄送】{(t.user.full_name or t.user.username) if t.user else '收件人'} "
                  f"的待办「{title}」承诺 {t.committed_at}，已逾期。")
            await push_message(db, to_user_id=todo.created_by, kind="warn", text=cc,
                               biz_type="mgmt_todo_remind", biz_id=t.id)
        notified += 1

    if notified:
        log.info("[scan_management_todos] 推送 %d 条管理层待办提醒（共扫描 %d）", notified, len(targets))
    return {"scanned": len(targets), "notified": notified}


async def scan_po_arrival_overdue(db: AsyncSession) -> dict:
    """🆕 采购到期未到货每日提醒：预计到货日期(expected_arrival)已到(含当天)、仍未收货(arrival_date 为空)
    的采购明细，每天推一次提醒——该明细的采购员(buyer_id) + 采购主管(buyer_lead) + 全体管理层(admin/manager)。

    幂等键 =(biz_type='po_arrival_overdue', biz_id=purchase_item.id, 当日)：同一条同一天只推一次；
    货到(填了到货日期)即不再命中扫描、自动停推；预计到货留空的明细不提醒。返回 {scanned, notified}。
    时间窗(#292)：货车中午才发车，15:00 前的提醒多为误报——当日提醒 15:00(业务时区)后才首发。
    """
    # #292：当前业务时间 <15:00 则跳过（幂等键是当日级，15 点后第一次扫描正常首发、当日重扫仍去重）
    now = datetime.now(_CN_TZ)
    if now.hour < 15:
        log.info("[scan_po_arrival_overdue] 业务时间 %02d 时 <15 时，跳过当日未到货提醒(#292)", now.hour)
        return {"scanned": 0, "notified": 0}
    today = now.date()
    today_s = today.isoformat()
    r = await db.execute(
        select(models.PurchaseItem).where(
            models.PurchaseItem.expected_arrival.isnot(None),
            models.PurchaseItem.expected_arrival != "",
            models.PurchaseItem.expected_arrival <= today_s,   # 到货日当天仍未收货即开始提醒
            or_(models.PurchaseItem.arrival_date.is_(None),
                models.PurchaseItem.arrival_date == ""),
        )
    )
    items = list(r.scalars().all())
    notified = 0
    for it in items:
        # 幂等：该明细今日是否已推过（查 messages biz_type=po_arrival_overdue 当日）
        r2 = await db.execute(
            select(models.Message.created_at).where(
                models.Message.biz_type == "po_arrival_overdue",
                models.Message.biz_id == it.id,
            )
        )
        if any(ts and _cn_date(ts) == today_s for (ts,) in r2.all()):
            continue
        try:
            over_days = (today - date.fromisoformat(it.expected_arrival)).days
        except (ValueError, TypeError):
            continue  # 脏数据(非法日期)跳过，避免误推
        sup = it.supplier.name if it.supplier else "—"
        po = f"采购单 {it.po_no} " if it.po_no else ""
        if over_days <= 0:
            text = (f"【未到货提醒】{po}{it.item_name}（供应商：{sup}）预计今天（{it.expected_arrival}）到货，"
                    f"目前仍未到货，请尽快跟进。")
        else:
            text = (f"【未到货提醒】{po}{it.item_name}（供应商：{sup}）预计 {it.expected_arrival} 到货，"
                    f"已超期 {over_days} 天仍未到货，请尽快跟进。")
        # 🆕 2026-07-26 口径收窄：只推采购下单人本人提醒及时跟进，不再推主管/管理层（反馈信息太多）。
        # 无归属采购员的明细不再推任何人（原兜底推主管/管理层，一并去掉）。
        if it.buyer_id:
            await push_message(db, to_user_id=it.buyer_id, kind="warn",
                               text=text, biz_type="po_arrival_overdue", biz_id=it.id)
            notified += 1

    # 🆕 2026-08-12 用户要求「采购收货逾期推送给采购员和管理层」——管理层这一路走**每日一条汇总**，
    #   不是逐条扇出。原因：当前命中 31 条 × (2 manager + 1 admin) = 每天 93 条，天天重复，
    #   一周就把管理层的消息列表淹了，然后整个系统的通知一起被静音——2026-07-26 收窄正是因为这个。
    #   汇总保住了"管理层要知道有多少单逾期、压在谁手上"，又不制造噪音。
    #   要改回逐条：把下面这段换成在上面循环里对 manager/admin 各 push 一次即可。
    if items:
        digest_id = int(today_s.replace("-", ""))   # 幂等键：当天一条（biz_id 用 YYYYMMDD）
        r3 = await db.execute(
            select(models.Message.created_at).where(
                models.Message.biz_type == "po_arrival_overdue_digest",
                models.Message.biz_id == digest_id,
            )
        )
        if not any(ts and _cn_date(ts) == today_s for (ts,) in r3.all()):
            by_buyer: dict[str, list[int]] = {}
            for it in items:
                nm = (it.buyer.full_name or it.buyer.username) if it.buyer else "（无归属采购员）"
                try:
                    od = (today - date.fromisoformat(it.expected_arrival)).days
                except (ValueError, TypeError):
                    continue
                by_buyer.setdefault(nm, []).append(max(od, 0))
            if by_buyer:
                parts = []
                for nm, days in sorted(by_buyer.items(), key=lambda kv: -len(kv[1])):
                    parts.append(f"{nm} {len(days)} 条（最久超期 {max(days)} 天）")
                total = sum(len(v) for v in by_buyer.values())
                dtext = (f"【采购逾期未到货汇总】共 {total} 条采购明细已过预计到货日仍未收货："
                         f"{'；'.join(parts)}。明细见 采购管理 → 采购明细（按预计到货排序）。")
                for role in ("manager", "admin"):
                    await push_message(db, to_role=role, kind="warn", text=dtext,
                                       biz_type="po_arrival_overdue_digest", biz_id=digest_id)

    if notified:
        log.info("[scan_po_arrival_overdue] 推送 %d 条到期未到货提醒（共扫描 %d）", notified, len(items))
    return {"scanned": len(items), "notified": notified}


async def scan_personal_todos(db: AsyncSession) -> dict:
    """🆕 反馈#363/#381/#382 个人待办到期提醒：**到期当天推一次**（业务 2026-08-12 确认）。

    ⚠️ 刻意只推到期当天这一次，不做"逾期后天天推"。个人待办是自己给自己设的闹钟，
    天天推会让人把整个系统的通知一起静音——采购到货提醒 2026-07-26 就栽在这上面。
    过期没做完的在自己列表里标红即可（`PersonalTodoOut.overdue`），不再骚扰。

    幂等键 =(biz_type='personal_todo_due', biz_id=todo.id, 当日)：同一条同一天只推一次。
    """
    today_s = datetime.now(_CN_TZ).date().isoformat()
    r = await db.execute(
        select(models.PersonalTodo).where(
            models.PersonalTodo.done == False,          # noqa: E712
            models.PersonalTodo.due_date == today_s,
        )
    )
    todos = list(r.scalars().all())
    notified = 0
    for t in todos:
        r2 = await db.execute(
            select(models.Message.created_at).where(
                models.Message.biz_type == "personal_todo_due",
                models.Message.biz_id == t.id,
            )
        )
        if any(ts and _cn_date(ts) == today_s for (ts,) in r2.all()):
            continue
        pj = f"（{t.project.code}）" if t.project else ""
        urg = "【紧急】" if t.priority == "urgent" else ""
        await push_message(db, to_user_id=t.user_id, kind="wx",
                           text=f"{urg}【个人待办今天到期】{t.title}{pj}",
                           biz_type="personal_todo_due", biz_id=t.id)
        notified += 1
    if notified:
        log.info("[scan_personal_todos] 推送 %d 条个人待办到期提醒（共扫描 %d）", notified, len(todos))
    return {"scanned": len(todos), "notified": notified}


async def scan_pipeline_alerts(db: AsyncSession, *, force: bool = False) -> dict:
    """🆕 机器输送线红/黄灯每日汇总提醒（每人每天最多 1 条汇总，不刷屏）：
    - 仅在北京时间 09:00–19:00 推送（避免夜间发版重启容器时把全公司企微震醒）。
    - 负责人：收到当前卡在自己手里的红/黄灯机器汇总（按最急第 1 条置顶，默认只看正式客户单不含备机）。
    - 管理层（manager）：当全厂有红灯滞留机器时，每天汇总推 1 条（列出前 5 台最急红灯）。
    幂等键 = (biz_type='pipeline_daily_digest', biz_id=user_id, 当日)。"""
    from .routers.pipeline_router import build_pipeline_board

    now_cn = datetime.now(_CN_TZ)
    if not force and not (9 <= now_cn.hour < 19):
        log.info("[scan_pipeline_alerts] 业务时间 %02d 时不在 09-19 点，跳过推送", now_cn.hour)
        return {"scanned": 0, "notified": 0, "skipped": "off_hours"}

    today_s = now_cn.date().isoformat()
    board = await build_pipeline_board(db, None, include_spare=False)
    if not board.items:
        return {"scanned": 0, "notified": 0}

    # 按负责人聚合其名下红/黄灯机器
    by_uid: dict[int, list[tuple[int, float, str]]] = {}
    red_summary: list[str] = []
    for item in board.items:
        if item.level == "bad":
            d_txt = f"{item.blocker_days:.1f}天" if item.blocker_days is not None else ""
            red_summary.append(f"{item.code}({item.blocker_label}·{item.blocker_owner} {d_txt})")
        for st in item.stages:
            if st.state not in ("bad", "warn"):
                continue
            sev = 2 if st.state == "bad" else 1
            d_val = st.days or 0.0
            tag = "红灯" if st.state == "bad" else "黄灯"
            line = f"{item.code} {item.name}（{st.label}·{tag} {d_val:.1f}天）"
            for uid in st.owner_ids:
                by_uid.setdefault(uid, []).append((sev, d_val, line))

    notified = 0
    for uid, entries in by_uid.items():
        r2 = await db.execute(
            select(models.Message.created_at).where(
                models.Message.biz_type == "pipeline_daily_digest",
                models.Message.biz_id == uid,
            )
        )
        if any(ts and _cn_date(ts) == today_s for (ts,) in r2.all()):
            continue
        entries.sort(key=lambda x: (-x[0], -x[1]))
        # 同项目去重
        seen: list[str] = []
        for _, _, ln in entries:
            if ln not in seen:
                seen.append(ln)
        top = "；".join(seen[:3])
        more = f" 等共 {len(seen)} 台" if len(seen) > 3 else ""
        await push_message(
            db, to_user_id=uid, kind="warn",
            text=f"【输送线滞留提醒】当前卡在你这里：{top}{more}。请打开系统查看置顶输送线并处理或填写卡点说明。",
            biz_type="pipeline_daily_digest", biz_id=uid,
        )
        notified += 1

    # 红灯抄送管理层（manager，每人每天 1 条汇总）
    if red_summary:
        mgrs = (await db.execute(
            select(models.User.id)
            .join(models.UserRole, models.UserRole.user_id == models.User.id)
            .join(models.Role, models.Role.id == models.UserRole.role_id)
            .where(models.User.is_active == True, models.Role.code == "manager")  # noqa: E712
        )).scalars().all()
        top_r = "；".join(red_summary[:5])
        more_r = f" 等共 {len(red_summary)} 台" if len(red_summary) > 5 else ""
        for mid in set(mgrs):
            r2 = await db.execute(
                select(models.Message.created_at).where(
                    models.Message.biz_type == "pipeline_red_mgr_digest",
                    models.Message.biz_id == mid,
                )
            )
            if any(ts and _cn_date(ts) == today_s for (ts,) in r2.all()):
                continue
            await push_message(
                db, to_user_id=mid, kind="warn",
                text=f"【输送线红灯汇总】全厂现有 {len(red_summary)} 台机器红灯滞留：{top_r}{more_r}。",
                biz_type="pipeline_red_mgr_digest", biz_id=mid,
            )
            notified += 1

    if notified:
        log.info("[scan_pipeline_alerts] 推送 %d 条输送线汇总提醒（在制 %d 台）", notified, len(board.items))
    return {"scanned": len(board.items), "notified": notified}


def _try_acquire_scheduler_lock():
    """多 worker(uvicorn --workers N)部署时用 flock 保证只有一个进程跑周期扫描：
    否则 N 个 worker 同时醒来会同时通过 messages 表的当日去重检查(check-then-act 竞态)，
    同一明细同一天被重复推送 N 份。进程退出锁自动释放；拿不到锁的进程不跑 scheduler，
    其 HTTP 服务不受影响。返回文件句柄(保持锁)或 None(锁被占用)。"""
    try:
        import fcntl   # Unix only；Windows 开发环境退化为不锁（单进程运行无所谓）
    except ImportError:
        return "no-lock"
    lock_dir = Path(settings.files_dir).resolve()
    lock_dir.mkdir(parents=True, exist_ok=True)
    fh = open(lock_dir / ".overdue_scheduler.lock", "w")  # noqa: SIM115 句柄需随进程存活
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


async def overdue_scheduler(interval_hours: int = 12) -> None:
    """启动期周期任务：每 interval_hours 扫一次（多 worker 部署由 flock 保证单实例运行）。
    含：逾期任务提醒 + 尾款到期提醒 + 逾期尾款周催办 + 人事到期提醒
    + 管理层待办逾期/待回复提醒 + 🆕 采购到期未到货提醒（各用独立会话，互不影响）。"""
    _lock = _try_acquire_scheduler_lock()
    if _lock is None:
        log.info("[overdue_scheduler] 另一进程已在运行周期扫描，本 worker 跳过（防多实例重复推送）")
        return
    while True:
        try:
            async with SessionLocal() as db:
                await scan_overdue(db)
        except Exception as e:  # noqa: BLE001
            log.warning("scan_overdue 失败: %s", e)
        try:
            async with SessionLocal() as db:
                await scan_balance_due(db)
        except Exception as e:  # noqa: BLE001
            log.warning("scan_balance_due 失败: %s", e)
        try:
            async with SessionLocal() as db:
                await scan_balance_overdue(db)
        except Exception as e:  # noqa: BLE001
            log.warning("scan_balance_overdue 失败: %s", e)
        try:
            async with SessionLocal() as db:
                await scan_hr_reminders(db)
        except Exception as e:  # noqa: BLE001
            log.warning("scan_hr_reminders 失败: %s", e)
        try:
            async with SessionLocal() as db:
                await scan_management_todos(db)
        except Exception as e:  # noqa: BLE001
            log.warning("scan_management_todos 失败: %s", e)
        try:
            async with SessionLocal() as db:
                await scan_po_arrival_overdue(db)
        except Exception as e:  # noqa: BLE001
            log.warning("scan_po_arrival_overdue 失败: %s", e)
        try:
            async with SessionLocal() as db:
                await scan_personal_todos(db)   # 🆕 #363 个人待办到期当天推一次
        except Exception as e:  # noqa: BLE001
            log.warning("scan_personal_todos 失败: %s", e)
        try:
            async with SessionLocal() as db:
                await scan_pipeline_alerts(db)  # 🆕 输送线红黄灯每日汇总提醒
        except Exception as e:  # noqa: BLE001
            log.warning("scan_pipeline_alerts 失败: %s", e)
        await asyncio.sleep(interval_hours * 3600)
