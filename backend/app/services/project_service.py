"""Project business logic.

Keeps the HTTP layer thin: routes handle auth, request shaping and
cache invalidation; everything that decides *what* happens to a project
lives here and is unit-testable without a server.
"""
from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import (
    BatchAssignment,
    Item,
    Project,
    ProjectItemRef,
    ProjectMember,
    User as UserModel,
)
from app.services.item_lifecycle import ItemLifecycle
from app.services.project.coordinator import ProjectStateCoordinator


class ProjectService:
    """Stateless service for project operations."""

    # ── Shared read helpers ───────────────────────────────────

    @staticmethod
    async def members_with_users(
        db: AsyncSession, project_id: int
    ) -> list[tuple[ProjectMember, UserModel]]:
        """All members of a project joined with their user rows."""
        result = await db.exec(
            select(ProjectMember, UserModel)
            .join(UserModel)
            .where(ProjectMember.project_id == project_id)
        )
        return list(result.all())

    @staticmethod
    async def item_ids(db: AsyncSession, project_id: int) -> list[str]:
        """All item IDs currently attached to a project."""
        result = await db.exec(
            select(ProjectItemRef).where(ProjectItemRef.project_id == project_id)
        )
        return [r.item_id for r in result.all()]

    # ── Mutations ─────────────────────────────────────────────

    @staticmethod
    async def apply_update(
        db: AsyncSession, project: Project, payload: dict[str, Any]
    ) -> None:
        """Apply an update payload to an existing project via the Coordinator."""
        await ProjectStateCoordinator.apply_update(db, project, payload)

    @staticmethod
    async def delete(db: AsyncSession, project: Project) -> tuple[int, int]:
        """Delete a project with all its items and files.

        Returns (deleted_items, deleted_files).
        """
        item_ids = await ProjectService.item_ids(db, project.id)

        deleted_files = 0
        deleted_items = 0
        for item_id in item_ids:
            item = await db.get(Item, item_id)
            if not item:
                continue
            if await ItemLifecycle.purge(db, item):
                deleted_files += 1
            deleted_items += 1

        # Delete batch assignments
        assignments = (
            await db.exec(
                select(BatchAssignment).where(
                    BatchAssignment.project_id == project.id
                )
            )
        ).all()
        for row in assignments:
            await db.delete(row)
        await db.flush()

        # Delete project (cascades to members, annotations, taxonomy,
        # final_decisions)
        await db.delete(project)
        await db.commit()
        return deleted_items, deleted_files
