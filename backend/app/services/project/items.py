import shutil
import hashlib
from typing import Any, Optional, List, Set
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from app.models import Project, Item, ProjectItemRef
from app.config import get_settings
from .dto import ItemUpdateDTO

class ProjectItemManager:
    """Manages project-scoped items and their lifecycle."""

    @staticmethod
    def _project_item_id(project_id: int, content_hash: str) -> str:
        """Project-scoped item ID: hash of project_id + content hash."""
        return hashlib.sha256(f"{project_id}||{content_hash}".encode()).hexdigest()

    @staticmethod
    async def sync_items(
        db: AsyncSession, project: Project, data: ItemUpdateDTO
    ) -> bool:
        """
        Attaches items to a project with project-scoped IDs.
        Returns True if items were changed, False otherwise.
        """
        if not data.item_ids:
            return False

        media_path = get_settings().media_path
        
        # Get existing project-scoped refs
        result = await db.exec(
            select(ProjectItemRef).where(ProjectItemRef.project_id == project.id)
        )
        existing_refs = {r.item_id for r in result.all()}

        # Compute desired project-scoped IDs
        desired_scoped_ids: Set[str] = set()
        scoped_map: dict[str, str] = {}  # draft_id -> scoped_id
        
        for draft_id in data.item_ids:
            # If already a project-scoped ID, keep as-is
            existing_check = await db.exec(
                select(ProjectItemRef).where(
                    ProjectItemRef.project_id == project.id,
                    ProjectItemRef.item_id == draft_id,
                )
            )
            if existing_check.first():
                desired_scoped_ids.add(draft_id)
                continue
            
            scoped_id = ProjectItemManager._project_item_id(project.id, draft_id)
            desired_scoped_ids.add(scoped_id)
            scoped_map[draft_id] = scoped_id

        # Remove project-scoped items no longer needed
        removed_ids = existing_refs - desired_scoped_ids
        for scoped_id in removed_ids:
            item = await db.get(Item, scoped_id)
            if item:
                from app.services.item_lifecycle import ItemLifecycle
                await ItemLifecycle.purge(db, item)

        # Add new project-scoped items
        new_scoped = desired_scoped_ids - existing_refs
        for draft_id, scoped_id in scoped_map.items():
            if scoped_id not in new_scoped:
                continue
            
            # Already exists? (from a previous edit)
            if await db.get(Item, scoped_id):
                db.add(ProjectItemRef(item_id=scoped_id, project_id=project.id))
                continue

            draft_item = await db.get(Item, draft_id)
            if not draft_item:
                continue

            # Copy file if this is a binary item
            new_filename = None
            if draft_item.filename and draft_item.ext:
                new_filename = f"{scoped_id}{draft_item.ext}"
                src = media_path / draft_item.filename
                dst = media_path / new_filename
                if src.exists():
                    shutil.copy2(src, dst)

            scoped_item = Item(
                id=scoped_id,
                name=draft_item.name,
                type=draft_item.type,
                ext=draft_item.ext,
                filename=new_filename,
                content=draft_item.content,
                content_hash=scoped_id,
                size=draft_item.size,
                data=draft_item.data,
                source_file=draft_item.source_file,
                source_hash=draft_item.source_hash,
            )
            db.add(scoped_item)
            db.add(ProjectItemRef(item_id=scoped_id, project_id=project.id))

            # Delete draft item and its file
            if draft_item.filename:
                draft_path = media_path / draft_item.filename
                if draft_path.exists():
                    draft_path.unlink()
            await db.delete(draft_item)

        return True
