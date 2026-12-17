from typing import List
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from app.models import Project, BatchAssignment
from app.services.workload import WorkloadService

class ProjectWorkloadManager:
    """Manages the distribution of items among annotators."""

    @staticmethod
    async def recalculate_batches(
        db: AsyncSession, project: Project, member_usernames: List[str], item_ids: List[str]
    ) -> None:
        """
        Full recompute: stable deterministic distribution for all members.
        """
        batches = WorkloadService.compute_batches(
            item_ids, member_usernames, project.mode, project.k_verifiers
        )
        await ProjectWorkloadManager._write_batches(db, project.id, batches)

    @staticmethod
    async def _write_batches(
        db: AsyncSession, project_id: int, batches: dict[str, list[str]]
    ) -> None:
        """Replace all batch assignments for a project."""
        old = (
            await db.exec(
                select(BatchAssignment).where(BatchAssignment.project_id == project_id)
            )
        ).all()
        for row in old:
            await db.delete(row)
        await db.flush()
        
        for username, items in batches.items():
            for item_id in items:
                db.add(
                    BatchAssignment(
                        project_id=project_id,
                        annotator_username=username,
                        item_id=item_id,
                    )
                )
        await db.flush()
