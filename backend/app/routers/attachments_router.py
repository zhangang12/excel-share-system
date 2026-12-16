"""🆕 v3 统一附件：上传 / 下载 / 列表 / 删除。

全系统业务文件（合同/开票申请/发票/图纸包/产物/采购清单/发货单/发货清单/
售后物料清单…）统一经此存取，按附件 ID 关联与撤回（不按文件名匹配）。
文件本体落 settings.files_dir/yyyymm/uuid.ext，原始文件名仅存库用于展示。
"""
import io
import re
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Query
from fastapi.responses import FileResponse, StreamingResponse
from PIL import Image
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from ..database import get_db
from .. import models, schemas
from ..config import settings
from ..dept_config import OUTSOURCE_WORKERS
from ..deps import get_current_user
from ..utils import write_audit
from .quality_router import authorize_report

router = APIRouter(prefix="/api/attachments", tags=["附件"])

# 允许的业务类型（新模块按需追加；未知类型一律拒绝，防滥用）
ALLOWED_BIZ_TYPES = {
    "contract", "invoice_apply", "invoice",
    "order_input", "order_start_output", "order_output",
    "electric_outsource",  # 电工外协资料，独立于销售下发、采购清单和物流电路图
    "ship_doc", "ship_list", "aftersales_mat", "purchase_list", "misc",
    "user_feedback",  # 🆕 用户反馈截图
    "payment_voucher",  # 🆕 请款付款凭证
    "oa_request",  # 🆕 OA 申请附件（票据/凭证）
    "install_mat",  # 🆕 需求一 安装清单
    "receipt_doc",  # 🆕 需求十四 采购收货单（图片）
    "feedback",  # 🆕 #193 生产问题反馈现场照片
    "purchase_request",  # 🆕 #245/#246 请购单直接上传文件（电气清单等，替代逐行手填）
    "management_todo",  # 🆕 #311 管理层待办附图（图片）
    "aftersales_invoice",  # 🆕 售后/安装费用清单逐行的发票（财务核对报销时看这个）
    "aftersales_payproof",  # 🆕 反馈#445 没有发票的费用行附的付款记录（转账 / 支付截图）
    "sales_note",  # 🆕 反馈#453 销售台账收款批注的截图/附件（kind=prepay/before_ship/balance）
    "quality_report",  # 装配交接任务的质检验收单
    "wh_packlist_photo",  # 仓库按发货清单留存的备货图片
}

# 统一允许的扩展名（按业务需要可在端点层再细化）
ALLOWED_EXTS = {
    "pdf", "doc", "docx", "xls", "xlsx", "csv",
    "jpg", "jpeg", "png", "gif", "bmp", "webp",
    "dwg", "dxf", "zip", "rar", "7z", "ofd", "txt",
}


def _safe_ext(filename: str) -> str:
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    return ext if ext in ALLOWED_EXTS else ""


def _att_to_out(a: models.Attachment) -> schemas.AttachmentOut:
    return schemas.AttachmentOut.model_validate(a)


async def save_upload(
    db: AsyncSession,
    file: UploadFile,
    *,
    biz_type: str,
    biz_id: Optional[int] = None,
    kind: Optional[str] = None,
    project_id: Optional[int] = None,
    user: Optional[models.User] = None,
) -> models.Attachment:
    """供其它业务路由复用的保存函数（如销售合同、任务产物上传走业务端点时内部调用）。
    调用方负责 commit。"""
    if biz_type not in ALLOWED_BIZ_TYPES:
        raise HTTPException(400, f"不支持的附件业务类型: {biz_type}")
    name = (file.filename or "未命名").strip()[:255]
    ext = _safe_ext(name)
    if not ext:
        raise HTTPException(400, "不支持的文件类型")
    content = await file.read()
    if not content and biz_type == "quality_report":
        raise HTTPException(400, "质检验收单不能为空文件")
    if not content and biz_type == "electric_outsource":
        raise HTTPException(400, "外协资料不能为空文件")
    if len(content) > settings.max_upload_size:
        raise HTTPException(413, "文件过大")
    if biz_type == "wh_packlist_photo":
        formats = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "gif": "GIF", "bmp": "BMP", "webp": "WEBP"}
        try:
            with Image.open(io.BytesIO(content), formats=list(set(formats.values()))) as photo:
                if photo.format != formats.get(ext):
                    raise ValueError("image extension mismatch")
                photo.verify()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise HTTPException(400, "请选择有效的 JPG、PNG、GIF、BMP 或 WebP 图片") from exc
    sub = datetime.now(timezone.utc).strftime("%Y%m")
    rel = f"{sub}/{uuid.uuid4().hex}.{ext}"
    dest = Path(settings.files_dir) / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)
    a = models.Attachment(
        biz_type=biz_type, biz_id=biz_id, kind=kind, project_id=project_id,
        name=name, ext=ext, size=len(content), path=rel,
        uploaded_by=user.id if user else None,
    )
    db.add(a)
    await db.flush()
    return a


async def copy_attachment(
    db: AsyncSession, src: models.Attachment, *,
    biz_type: str, biz_id: Optional[int] = None,
    project_id: Optional[int] = None, user_id: Optional[int] = None,
) -> models.Attachment:
    """把已存在附件的物理文件复制一份并新建附件记录（用于待审批下单资料审批通过后转挂各部门任务）。
    每份目标独立物理文件，删除互不影响。调用方负责 commit。"""
    content = (Path(settings.files_dir) / src.path).read_bytes()
    sub = datetime.now(timezone.utc).strftime("%Y%m")
    rel = f"{sub}/{uuid.uuid4().hex}.{src.ext or 'bin'}"
    dest = Path(settings.files_dir) / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)
    a = models.Attachment(
        biz_type=biz_type, biz_id=biz_id, project_id=project_id,
        name=src.name, ext=src.ext, size=src.size, path=rel, uploaded_by=user_id,
    )
    db.add(a)
    await db.flush()
    return a


async def delete_attachment_file(db: AsyncSession, att: models.Attachment) -> None:
    """删除附件记录与磁盘文件（撤回场景复用）。调用方负责 commit。"""
    try:
        f = Path(settings.files_dir) / att.path
        if f.is_file():
            f.unlink()
    except OSError:
        pass  # 磁盘清理失败不阻塞业务（孤儿文件可由运维清理）
    await db.delete(att)


async def _authorize_sales_note(db: AsyncSession, user: models.User, biz_id: Optional[int]) -> models.SalesLedger:
    """销售收款凭证按销售台账行级权限保护；复用销售页面本体谓词。"""
    if biz_id is None:
        raise HTTPException(400, "收款批注附件必须关联销售台账")
    # 延迟导入，避免 sales_router 导入本模块的 save_upload 时形成循环导入。
    from .sales_router import _all_view, _is_sales, _ledger_or_404

    if not (_is_sales(user) or _all_view(user)):
        raise HTTPException(403, "无权访问销售收款附件")
    ledger = await _ledger_or_404(db, biz_id)
    if not _all_view(user) and ledger.sales_uid != user.id:
        raise HTTPException(403, "只能访问本人负责台账的收款附件")
    return ledger


async def _authorize_packlist_photo(db: AsyncSession, user: models.User, project_id: Optional[int], *, write=False):
    from .warehouse_router import require_packlist_access, warehouse_packlists
    await require_packlist_access(user)
    stmt = warehouse_packlists().where(models.Shipment.project_id == project_id)
    if write:
        stmt = stmt.where(models.Shipment.project.has(models.Project.is_deleted.is_(False)))
    if await db.scalar(stmt) is None:
        raise HTTPException(404, "该项目没有可用的仓库发货清单")


async def _electric_order(db: AsyncSession, user: models.User, order_id: Optional[int], *, write=False):
    # 改派后，历史资料随任务转交。上传时按最新负责人重新判断是否仍是外协单。
    from .orders_router import visible_orders

    if order_id is None:
        raise HTTPException(400, "外协资料必须关联电工任务单")
    stmt, can_manage = visible_orders(user, "electric")
    stmt = stmt.where(models.DeptOrder.id == order_id)
    external = OUTSOURCE_WORKERS.get("electric", ())
    if write:
        if not can_manage or user.username in external:
            raise HTTPException(403, "仅电工部负责人或管理层可维护外协资料")
        stmt = stmt.with_for_update(of=(models.Project, models.DeptOrder))
    order = await db.scalar(stmt)
    if order is None:
        raise HTTPException(404, "没有可访问的电工任务单")
    if write and (order.status not in ("assigned", "in_progress", "done")
                  or not order.worker or order.worker.username not in external):
        raise HTTPException(409, "该任务当前不属于外协订单，请刷新工作台")
    return order


async def _authorize_attachment_read(db: AsyncSession, user: models.User, biz_type: str, biz_id: Optional[int]):
    if biz_type == "sales_note":
        await _authorize_sales_note(db, user, biz_id)
    elif biz_type == "quality_report":
        await authorize_report(db, user, biz_id)
    elif biz_type == "wh_packlist_photo":
        await _authorize_packlist_photo(db, user, biz_id)
    elif biz_type == "electric_outsource":
        await _electric_order(db, user, biz_id)


@router.post("", response_model=schemas.AttachmentOut)
async def upload(
    file: UploadFile = File(...),
    biz_type: str = Form(...),
    biz_id: Optional[int] = Form(None),
    kind: Optional[str] = Form(None),
    project_id: Optional[int] = Form(None),
    current: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if biz_type == "sales_note":
        ledger = await _authorize_sales_note(db, current, biz_id)
        if kind not in {"prepay", "before_ship", "balance"}:
            raise HTTPException(400, "收款批注附件类型无效")
        # 不信任客户端传入的 project_id，始终从已授权台账取值。
        project_id = ledger.project_id
    elif biz_type == "quality_report":
        task = await authorize_report(db, current, biz_id, write=True)
        project_id, kind = task.project_id, None
    elif biz_type == "wh_packlist_photo":
        await _authorize_packlist_photo(db, current, biz_id, write=True)
        project_id, kind = biz_id, None
    elif biz_type == "electric_outsource":
        order = await _electric_order(db, current, biz_id, write=True)
        project_id, kind = order.project_id, None
    a = await save_upload(
        db, file, biz_type=biz_type, biz_id=biz_id, kind=kind,
        project_id=project_id, user=current,
    )
    await db.commit()
    await db.refresh(a)
    await write_audit(db, user=current, action="upload", target_type="attachment",
                      target_id=a.id, detail=f"{biz_type}:{a.name}")
    return _att_to_out(a)


@router.get("", response_model=List[schemas.AttachmentOut])
async def list_attachments(
    biz_type: str = Query(...),
    biz_id: Optional[int] = Query(None),
    project_id: Optional[int] = Query(None),
    _: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _authorize_attachment_read(db, _, biz_type, biz_id)
    q = select(models.Attachment).where(models.Attachment.biz_type == biz_type)
    if biz_id is not None:
        q = q.where(models.Attachment.biz_id == biz_id)
    if project_id is not None:
        q = q.where(models.Attachment.project_id == project_id)
    res = await db.execute(q.order_by(models.Attachment.id).limit(200))
    return [_att_to_out(a) for a in res.scalars().all()]


@router.get("/{aid}/download")
async def download(
    aid: int,
    _: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(models.Attachment).where(models.Attachment.id == aid))
    a = res.scalar_one_or_none()
    if not a:
        raise HTTPException(404, "附件不存在")
    await _authorize_attachment_read(db, _, a.biz_type, a.biz_id)
    f = Path(settings.files_dir) / a.path
    if not f.is_file():
        raise HTTPException(404, "文件已丢失")
    return FileResponse(f, filename=a.name)


def _safe_zip_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]', "_", str(s)).strip() or "未命名"


class AttachmentPackageReq(BaseModel):
    attachment_ids: list[int] = []
    zipname: str = "附件打包"


@router.post("/package")
async def package_attachments(
    req: AttachmentPackageReq,
    _: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """🆕 通用附件打包下载：传一组附件 ID → 打成 zip 流式返回。
    供任务跟踪/物流/仓库等处的「打包下载」复用（与单文件下载同权限：登录即可）。"""
    if not req.attachment_ids:
        raise HTTPException(400, "未选择附件")
    res = await db.execute(select(models.Attachment).where(models.Attachment.id.in_(req.attachment_ids)))
    atts = list(res.scalars().all())
    for a in atts:
        await _authorize_attachment_read(db, _, a.biz_type, a.biz_id)
    buf = io.BytesIO()
    used: set = set()
    n = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for a in atts:
            fp = Path(settings.files_dir) / a.path
            if not fp.is_file():
                continue
            base = _safe_zip_name(a.name)
            name = base
            i = 2
            while name in used:
                stem, dot, ext = base.rpartition(".")
                name = f"{stem}({i}).{ext}" if dot else f"{base}({i})"
                i += 1
            used.add(name)
            zf.write(fp, name)
            n += 1
    if n == 0:
        raise HTTPException(400, "没有可下载的文件（可能已被撤回或丢失）")
    buf.seek(0)
    zipname = f"{_safe_zip_name(req.zipname)}.zip"
    return StreamingResponse(buf, media_type="application/zip", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(zipname)}",
    })


@router.delete("/{aid}", response_model=schemas.Msg)
async def remove(
    aid: int,
    current: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(models.Attachment).where(models.Attachment.id == aid))
    a = res.scalar_one_or_none()
    if not a:
        raise HTTPException(404, "附件不存在")
    if a.biz_type == "sales_note":
        await _authorize_sales_note(db, current, a.biz_id)
    elif a.biz_type == "wh_packlist_photo":
        await _authorize_packlist_photo(db, current, a.biz_id, write=True)
    elif a.biz_type == "electric_outsource":
        await _electric_order(db, current, a.biz_id, write=True)
    elif a.biz_type == "quality_report":
        await authorize_report(db, current, a.biz_id, write=True)
        # 拿到任务锁后重读，装配撤回可能已将这份验收单转为历史记录。
        a = await db.get(models.Attachment, aid, populate_existing=True)
        if a is None:
            raise HTTPException(404, "附件不存在")
        if a.kind == "previous":
            raise HTTPException(409, "已撤回交接的历史验收单不可删除")
    is_mgr = current.has_role("admin", "manager")
    if a.biz_type == "sales_note":
        # 销售主管可管理其可见范围内的收款附件，和批注本身的权限保持一致。
        from .sales_router import _all_view
        is_mgr = is_mgr or _all_view(current)
    if not is_mgr and a.uploaded_by != current.id:
        raise HTTPException(403, "仅上传者本人或管理层可删除")
    name = a.name
    await delete_attachment_file(db, a)
    await db.commit()
    await write_audit(db, user=current, action="delete", target_type="attachment",
                      target_id=aid, detail=name)
    return schemas.Msg(message="已删除")
