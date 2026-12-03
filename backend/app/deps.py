"""依赖项：当前用户 / 权限检查"""
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, status, Header, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from .database import get_db
from . import models
from .auth import decode_token, create_access_token
from .config import settings

# 🆕 反馈#425（卢照坤）：「每天下午四点左右系统自动退出登录」——令牌有效期 8 小时，早上 8 点登录到 16 点就过期，
#   而系统没有任何续期机制。口径：**用着就不掉**：每次带令牌的请求，若剩余有效期不足一半（默认 < 4 小时），
#   响应头 X-PMS-Refresh-Token 下发一张新的 8 小时令牌，前端悄悄换掉；闲置超过 8 小时才需要重新登录。
#   不做「一律延长有效期」：那只是把 16 点挪到 20 点，且闲置电脑长期持有有效令牌。
#   ⚠️ H5「记住我」是 30 天令牌，剩余 > 4 小时时不会触发，快到期那几小时会被续成 8 小时——可接受。
REFRESH_HEADER = "X-PMS-Refresh-Token"


def _maybe_refresh(payload: dict, response: Response) -> None:
    exp = payload.get("exp")
    if not exp or response is None:
        return
    try:
        remaining = float(exp) - datetime.now(timezone.utc).timestamp()
    except (TypeError, ValueError):
        return
    if remaining < settings.access_token_expire_minutes * 60 / 2:
        response.headers[REFRESH_HEADER] = create_access_token(payload.get("sub"))


async def get_current_user(
    response: Response,
    authorization: str = Header(None),
    db: AsyncSession = Depends(get_db),
) -> models.User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "未登录")
    token = authorization.split(" ", 1)[1].strip()
    payload = decode_token(token)
    if not payload:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "登录已过期")
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "无效凭证")
    res = await db.execute(select(models.User).where(models.User.id == int(user_id)))
    user = res.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号已禁用")
    _maybe_refresh(payload, response)
    return user


async def require_admin(current: models.User = Depends(get_current_user)) -> models.User:
    # admin 与 manager（管理层）拥有同等的全部权限（多角色取并集：任一即可）
    if not current.has_role("admin", "manager"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权操作")
    return current

async def require_admin_or_manager(current: models.User = Depends(get_current_user)) -> models.User:
    """admin 或 管理层都允许"""
    if not current.has_role("admin", "manager"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "仅管理员/管理层可操作")
    return current



async def require_not_viewer(current: models.User = Depends(get_current_user)) -> models.User:
    # 并集语义：只要还拥有任一非 viewer 角色即放行（仅当唯一角色是 viewer 才拦）
    if current.role_codes and not (current.role_codes - {"viewer"}):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只读账号不可操作")
    return current


def require_roles(*codes: str):
    """🆕 依赖工厂：仅允许指定角色（admin/manager 始终放行；多角色取并集）。
    用法：Depends(require_roles("sales", "sales_lead"))"""
    allowed = set(codes) | {"admin", "manager"}

    async def _dep(current: models.User = Depends(get_current_user)) -> models.User:
        if not current.has_role(*allowed):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "无权操作")
        return current

    return _dep


async def require_can_view_detail(
    current: models.User = Depends(get_current_user),
) -> models.User:
    """🆕 项目详单闸门：销售/电工/装配/售后角色无详单权限（2026-06-12 收紧口径）。"""
    from .menus import user_can_view_detail
    if not user_can_view_detail(current):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "你没有项目详单权限")
    return current


def ensure_can_export(user: models.User) -> None:
    """🆕 M16 导出闸门：开关关闭时 no-op（老导出行为不变）；
    开关开启时仅管理层或已获导出权(can_export)放行，否则 403 引导申请。"""
    from .config import settings
    if not settings.export_approval_enabled:
        return
    if user.has_role("admin", "manager"):
        return
    if getattr(user, "can_export", False):
        return
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        "导出需审批：请在「导出审批」申请，管理层通过后即可导出",
    )


# 🆕 项目目录/一览行级可见性：仅这些岗位"只看自己经手的项目"（被派单 worker_id / 下单 sales_uid）
_DIR_RESTRICTED_CODES = {"designer", "electrician", "assembler", "sheetmetal", "sealing", "sales"}


async def restricted_dir_pids(db: AsyncSession, user: models.User):
    """项目目录/一览行级可见性共享判定（list_projects 与 overview 同源，避免分叉）。

    返回 (restricted, my_pids)：
    - restricted=True 表示该用户是"受限岗位"（全部角色 ∈ designer/electrician/assembler/sheetmetal/sales
      且开关 project_dir_own_only 开），my_pids=其被派单+下单的项目 id 集；
    - 只要兼任部门负责人/管理层等更宽角色，则 restricted=False（看全部）。
    调用方还需把 project.extra['__viz_uids__'] 命中的项目并入可见（存量按姓名补授）。"""
    from .config import settings as _cfg
    codes = user.role_codes
    if not (_cfg.project_dir_own_only and bool(codes) and codes <= _DIR_RESTRICTED_CODES):
        return (False, set())
    my_pids: set[int] = set()
    if "sales" in codes:
        r = await db.execute(
            select(models.SalesLedger.project_id).where(models.SalesLedger.sales_uid == user.id))
        my_pids |= {x[0] for x in r.all()}
    if codes & {"designer", "electrician"}:
        r = await db.execute(
            select(models.DeptOrder.project_id).where(models.DeptOrder.worker_id == user.id))
        my_pids |= {x[0] for x in r.all()}
    # 装配组(assembler)/钣金组(sheetmetal)/封板组(sealing)通过 ProduceGroupTask 派发，DeptOrder.worker_id 始终为 NULL
    if codes & {"assembler", "sheetmetal", "sealing"}:
        r = await db.execute(
            select(models.ProduceGroupTask.project_id).where(
                models.ProduceGroupTask.worker_id == user.id))
        my_pids |= {x[0] for x in r.all()}
    return (True, my_pids)


async def user_can_view_project(
    db: AsyncSession, user: models.User, project: models.Project
) -> bool:
    """项目详情/字段/导出的每项目门禁（get_project、datasheets 读、excel 导出共用）。

    注意：项目目录「列表显示哪些项目」的行级可见性在 list_projects 单独处理
    （设计/电工/装配只列被派单的、销售只列自己下单的），不在此函数——
    因为本函数还把守详情/字段/导出，设计师有详单权时应能读任意项目（#91 口径）。
    """
    if not user.role_codes:
        return False
    # admin / manager / 各部门负责人(_lead)：全部项目可见（不依赖成员资格——修复新建主管看不到老项目）
    if user.has_role("admin", "manager") or any(c.endswith("_lead") for c in user.role_codes):
        return True
    # 其余角色：项目成员才可见（成员由建项目自动添加 + 启动回填，普通员工默认是全部项目成员）
    res = await db.execute(
        select(models.ProjectMember).where(
            models.ProjectMember.project_id == project.id,
            models.ProjectMember.user_id == user.id,
        )
    )
    return res.scalar_one_or_none() is not None


async def editable_project_ids(
    db: AsyncSession, user: models.User, project_ids: set[int],
) -> set[int]:
    """在给定项目中找出可编辑的项目；列表与单项目写入共用此权限判定。"""
    if not project_ids or not user.role_codes:
        return set()
    if user.has_role("admin", "manager"):
        return project_ids
    member = models.ProjectMember
    return set(await db.scalars(select(member.project_id).where(
        member.project_id.in_(project_ids), member.user_id == user.id, member.permission == "edit",
    )))


async def user_can_edit_project(
    db: AsyncSession, user: models.User, project: models.Project
) -> bool:
    return project.id in await editable_project_ids(db, user, {project.id})
