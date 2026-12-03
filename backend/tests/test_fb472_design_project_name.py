"""#472 设计任务改名写回项目目录，遵守项目编辑权限和并发校验。"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

sandbox = tempfile.TemporaryDirectory(prefix="fb472-")
os.environ["DATABASE_URL"] = os.getenv("FB472_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{sandbox.name}/test.db"
os.environ["FILES_DIR"] = f"{sandbox.name}/files"
os.chdir(Path(__file__).resolve().parents[1])
sys.path.insert(0, os.getcwd())

from httpx import AsyncClient, ASGITransport
from sqlalchemy import select
from app.auth import create_access_token
from app.database import Base, engine, SessionLocal
from app.main import app
from app.models import DeptOrder, Project, ProjectMember, Role, User
from app.seed import seed


async def main():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        await seed(db)
        uid = uuid4().hex[:8]
        role = await db.scalar(select(Role.id).where(Role.code == "design_lead"))
        user = User(username=f"lead-{uid}", password_hash="qa", role_id=role)
        db.add(user)
        await db.flush()
        projects = []
        for i, permission in enumerate(("edit", "view")):
            p = Project(code=f"2026-备-{uid}-{i}", name="试制机", extra={"__spare__": True})
            db.add(p)
            await db.flush()
            db.add(ProjectMember(project_id=p.id, user_id=user.id, permission=permission))
            db.add_all(DeptOrder(project_id=p.id, dept=dept, req_text="原始要求", status="in_progress")
                       for dept in ("design", "electric"))
            projects.append(p.id)
        await db.commit()
        editable, readonly = projects
        headers = {"Authorization": "Bearer " + create_access_token(user.id)}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers) as c:
        async def orders():
            r = await c.get("/api/orders", params={"dept": "design"})
            r.raise_for_status()
            return {o["project_id"]: o for o in r.json()}

        async def rename(pid, name, expected):
            return await c.put(f"/api/projects/{pid}", json={"name": name, "expected_name": expected})

        rows = await orders()
        assert rows[editable]["can_rename_project"] and not rows[readonly]["can_rename_project"]
        assert (await rename(readonly, "越权", "试制机")).status_code == 403
        for invalid in ("   ", "字" * 256):
            assert (await rename(editable, invalid, "试制机")).status_code == 400
        names = ["机型甲", "机型乙"]
        if engine.dialect.name == "postgresql":
            results = await asyncio.gather(*(rename(editable, name, "试制机") for name in names))
        else:
            results = [await rename(editable, name, "试制机") for name in names]
        assert sorted(r.status_code for r in results) == [200, 409]
        saved_name = next(r.json()["name"] for r in results if r.is_success)
        assert (await rename(editable, saved_name, "试制机")).status_code == 200
        directory = (await c.get("/api/overview")).json()["rows"]
        by_id = {p["id"]: p for p in directory}
        assert by_id[editable]["name"] == (await orders())[editable]["project_name"] == saved_name
        assert by_id[editable]["is_spare"] and by_id[readonly]["name"] == "试制机"
        async with SessionLocal() as db:
            tasks = (await db.scalars(select(DeptOrder).where(DeptOrder.project_id == editable))).all()
            assert all(t.project.name == saved_name and t.req_text == "原始要求" for t in tasks)
            (await db.get(Project, editable)).is_deleted = True
            await db.commit()
        assert (await rename(editable, "不能改已作废备机", saved_name)).status_code == 404
    await engine.dispose()
    print(f"PASS #472 {engine.dialect.name}: 编辑权限、名称校验、过期请求、重复提交、目录/部门任务一致、历史要求保留、作废项目保护")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        sandbox.cleanup()
