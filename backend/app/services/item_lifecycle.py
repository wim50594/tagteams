"""Item lifecycle – the single place where items cease to exist.

Owns the invariant that destroying an item leaves nothing behind:
no annotations, no final decisions, no file on disk, no TableUpload
source row, no stale cache entry.
"""
from __future__ import annotations

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import get_settings
from app.database import cache_delete, cache_key_item
from app.models import Annotation, FinalDecision, Item, ProjectItemRef, TableUpload


class ItemLifecycle:
    """Stateless service for item destruction."""

    @staticmethod
    async def purge(db: AsyncSession, item: Item) -> bool:
        """Fully delete an item and everything that exists only for it.

        Removes annotations, final decisions, the file on disk, the
        TableUpload source (if any), the item itself (cascading to
        ProjectItemRef) and its cache entry.

        Returns True when a file was removed from disk.
        """
        # Annotations and final decisions referencing this item
        for ann in (await db.exec(
            select(Annotation).where(Annotation.item_id == item.id)
        )).all():
            await db.delete(ann)
        for fd in (await db.exec(
            select(FinalDecision).where(FinalDecision.item_id == item.id)
        )).all():
            await db.delete(fd)

        # File on disk
        file_deleted = False
        if item.filename:
            path = get_settings().media_path / item.filename
            if path.exists():
                path.unlink()
                file_deleted = True

        # Table upload source (may be shared by table-row items)
        if item.source_hash:
            upload = await db.get(TableUpload, item.source_hash)
            if upload:
                await db.delete(upload)

        # Deleting the item cascades to ProjectItemRef
        await db.delete(item)
        await cache_delete(cache_key_item(item.id))
        return file_deleted

    @staticmethod
    async def purge_if_unreferenced(
        db: AsyncSession, item_id: str
    ) -> tuple[str, int]:
        """Purge a draft item unless other projects still reference it.

        Returns (status, ref_count) with status in
        ``deleted`` | ``detached`` | ``not_found``.
        """
        item = await db.get(Item, item_id)
        if not item:
            return "not_found", 0

        ref_count = len((await db.exec(
            select(ProjectItemRef).where(ProjectItemRef.item_id == item_id)
        )).all())
        if ref_count > 0:
            # Item is active in other projects — keep it intact.
            return "detached", ref_count

        await ItemLifecycle.purge(db, item)
        return "deleted", 0
