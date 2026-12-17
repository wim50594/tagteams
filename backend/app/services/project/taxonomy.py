from typing import Any, List, Set, Optional
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from app.models import Project, Annotation, FinalDecision
from app.services.taxonomy import TaxonomyService
from .dto import TaxonomyUpdateDTO

class ProjectTaxonomyManager:
    """Manages project-specific taxonomy and label consistency."""

    @staticmethod
    async def sync_taxonomy(
        db: AsyncSession, project: Project, data: TaxonomyUpdateDTO
    ) -> bool:
        """
        Updates the project taxonomy and cleans up labels that are no longer valid.
        Returns True if the taxonomy was changed, False otherwise.
        """
        if not data.taxonomy:
            return False

        # 1. Capture old paths before replacing
        old_nodes = await TaxonomyService.get_taxonomy_flat(db, project.id)
        old_paths = {n["full_path"] for n in old_nodes}

        # 2. Import new taxonomy
        await TaxonomyService.import_taxonomy(db, project.id, data.taxonomy)

        # 3. Find removed paths and clean up
        new_nodes = await TaxonomyService.get_taxonomy_flat(db, project.id)
        new_paths = {n["full_path"] for n in new_nodes}
        removed_paths = old_paths - new_paths

        if removed_paths:
            await ProjectTaxonomyManager._cleanup_invalid_labels(db, project.id, removed_paths)

        return True

    @staticmethod
    async def _cleanup_invalid_labels(db: AsyncSession, project_id: int, removed_paths: Set[str]) -> None:
        """Removes invalid labels from all annotations and final decisions in the project."""
        
        # Clean up annotations: create new version if labels change
        annotations_result = await db.exec(
            select(Annotation).where(Annotation.project_id == project_id)
        )
        for ann in annotations_result.all():
            old_labels = set(ann.labels)
            new_labels = [label for label in ann.labels if label not in removed_paths]
            if len(new_labels) != len(old_labels):
                ann_copy = Annotation(
                    project_id=ann.project_id,
                    item_id=ann.item_id,
                    annotator_id=ann.annotator_id,
                    labels=new_labels,
                    version=ann.version + 1,
                )
                db.add(ann_copy)

        # Clean up final decisions
        decisions_result = await db.exec(
            select(FinalDecision).where(FinalDecision.project_id == project_id)
        )
        for fd in decisions_result.all():
            old_labels = set(fd.resolved_labels)
            new_labels = [label for label in fd.resolved_labels if label not in removed_paths]
            if len(new_labels) != len(old_labels):
                fd.resolved_labels = new_labels
                db.add(fd)
