from typing import Any, Optional
from sqlmodel.ext.asyncio.session import AsyncSession
from app.models import Project
from app.services.project.dto import ProjectUpdateRequest
from .membership import ProjectMembershipManager
from .items import ProjectItemManager
from .taxonomy import ProjectTaxonomyManager
from .workload import ProjectWorkloadManager
from sqlmodel import select
from app.models import ProjectMember, User as UserModel

class ProjectStateCoordinator:
    """
    The Conductor for Project state transitions.
    Orchestrates the sequence of domain managers and manages atomicity.
    """

    @staticmethod
    async def apply_update(
        db: AsyncSession, project: Project, payload: dict[str, Any]
    ) -> None:
        """
        Orchestrates the update of a project by delegating to domain managers.
        """
        # 1. Transform raw payload into a typed Request DTO
        request = ProjectUpdateRequest.from_payload(payload)
        
        # 2. Update basic project fields (Simple mutation)
        if request.name:
            project.name = request.name.strip() or project.name
        
        if request.verification_mode is not None:
            project.mode = "verification" if request.verification_mode else "split"
            project.k_verifiers = (
                request.verifiers_per_item or 1
                if project.mode == "verification"
                else 1
            )

        # 3. Sequence Domain Managers
        # We track if "derived state" (workload) needs recomputation
        needs_recompute = False

        # Membership & Owner Transfer
        if request.membership:
            new_owner_id = await ProjectMembershipManager.sync_members(db, project, request.membership)
            if new_owner_id != project.owner_id:
                project.owner_id = new_owner_id
            needs_recompute = True

        # Item Attachment
        if request.items:
            if await ProjectItemManager.sync_items(db, project, request.items):
                needs_recompute = True

        # Taxonomy & Label Cleanup
        if request.taxonomy:
            if await ProjectTaxonomyManager.sync_taxonomy(db, project, request.taxonomy):
                # Taxonomy changes don't necessarily trigger batch recompute 
                # unless they affect membership/items, but usually kept separate.
                pass

        # 4. Derived State: Workload Recomputation
        if needs_recompute or (request.verification_mode is not None):
            # Get current members
            member_result = await db.exec(
                select(ProjectMember, UserModel)
                .join(UserModel)
                .where(ProjectMember.project_id == project.id)
            )
            current_members = {row[1].username: row[0].role for row in member_result.all()}
            member_usernames = list(current_members.keys())

            # Get current items
            from app.services.project_service import ProjectService
            current_item_ids = await ProjectService.item_ids(db, project.id)


            await ProjectWorkloadManager.recalculate_batches(
                db, project, member_usernames, current_item_ids
            )

        # 5. Final commit
        db.add(project)
        await db.commit()
