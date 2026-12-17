"""Project business logic.

Keeps the HTTP layer thin: routes handle auth, request shaping and
cache invalidation; everything that decides *what* happens to a project
lives here and is unit-testable without a server.
"""
from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import (
    Annotation,
    BatchAssignment,
    FinalDecision,
    Item,
    Project,
    ProjectItemRef,
    ProjectMember,
    User as UserModel,
)
from app.services.item_lifecycle import ItemLifecycle
from app.services.taxonomy import TaxonomyService
from app.services.workload import WorkloadService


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
        """Apply an update payload to an existing project and commit.

        Handles basic fields, item attachment, owner transfer (including
        membership consistency), taxonomy replacement with annotation
        cleanup, and batch recomputation.
        """
        # Update basic fields
        if "name" in payload:
            project.name = payload["name"].strip() or project.name

        if "verification_mode" in payload:
            project.mode = "verification" if payload["verification_mode"] else "split"
            project.k_verifiers = (
                payload.get("verifiers_per_item", 1)
                if project.mode == "verification"
                else 1
            )

        # Update items
        if "item_ids" in payload:
            await _attach_project_to_items(db, project.id, payload["item_ids"])

        # Update owner (via owner_id or owner_username)
        new_owner_id: int | None = None
        if "owner_id" in payload and payload["owner_id"] != project.owner_id:
            new_owner_id = payload["owner_id"]
        elif "owner_username" in payload:
            owner_result = await db.exec(
                select(UserModel).where(
                    UserModel.username == payload["owner_username"].lower()
                )
            )
            owner_user = owner_result.first()
            if owner_user and owner_user.id != project.owner_id:
                new_owner_id = owner_user.id

        # Update members with roles (may also handle owner transfer)
        desired: dict[str, str] = {}
        if "annotators" in payload:
            raw = payload["annotators"]
            if raw and isinstance(raw[0], dict):
                for entry in raw:
                    desired[entry["username"].lower()] = entry.get("role", "annotator")
                    # Detect owner from role in annotators list
                    if entry.get("role") == "owner":
                        owner_user_result = await db.exec(
                            select(UserModel).where(
                                UserModel.username == entry["username"].lower()
                            )
                        )
                        ou = owner_user_result.first()
                        if ou and ou.id != project.owner_id:
                            new_owner_id = ou.id
            else:
                for u in raw:
                    desired[u.lower()] = "annotator"

            # Get existing members
            existing_result = await db.exec(
                select(ProjectMember, UserModel)
                .join(UserModel)
                .where(ProjectMember.project_id == project.id)
            )
            existing: dict[str, ProjectMember] = {
                row[1].username.lower(): row[0] for row in existing_result.all()
            }

            # Remove members not in desired list (keep owner — they're
            # handled separately)
            for username, member in existing.items():
                if member.role == "owner":
                    continue
                if username not in desired:
                    await db.delete(member)

            # Add or update members
            for username_lower, role in desired.items():
                if role == "owner":
                    continue  # owner handled via new_owner_id below
                if username_lower in existing:
                    member = existing[username_lower]
                    if member.role == "owner":
                        continue  # existing owner, handled below
                    if member.role != role:
                        member.role = role
                        db.add(member)
                else:
                    user_result = await db.exec(
                        select(UserModel).where(UserModel.username == username_lower)
                    )
                    user = user_result.first()
                    if user:
                        db.add(
                            ProjectMember(
                                project_id=project.id, user_id=user.id, role=role
                            )
                        )

        # Execute owner transfer
        if new_owner_id is not None:
            # Demote old owner
            old_owner_result = await db.exec(
                select(ProjectMember).where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == project.owner_id,
                )
            )
            old_owner = old_owner_result.first()
            if old_owner:
                old_owner_user_result = await db.exec(
                    select(UserModel).where(UserModel.id == project.owner_id)
                )
                old_owner_user = old_owner_user_result.first()
                if old_owner_user:
                    desired_role = desired.get(
                        old_owner_user.username.lower(), "maintainer"
                    )
                    if desired_role == "owner":
                        desired_role = "maintainer"  # can't stay owner
                    old_owner.role = desired_role
                else:
                    old_owner.role = "maintainer"
                db.add(old_owner)

            # Promote new owner
            new_owner_member_result = await db.exec(
                select(ProjectMember).where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == new_owner_id,
                )
            )
            new_owner_member = new_owner_member_result.first()
            if new_owner_member:
                new_owner_member.role = "owner"
                db.add(new_owner_member)
            else:
                # The new owner is not (yet) a project member. Without a
                # membership row they would have no role at all and lose
                # all manage rights — create one so ownership stays
                # consistent.
                db.add(
                    ProjectMember(
                        project_id=project.id, user_id=new_owner_id, role="owner"
                    )
                )

            project.owner_id = new_owner_id

        # Update taxonomy — with cascading label removal
        if "taxonomy" in payload:
            # Capture old full_paths before replacing
            old_nodes = await TaxonomyService.get_taxonomy_flat(db, project.id)
            old_paths = {n["full_path"] for n in old_nodes}

            await TaxonomyService.import_taxonomy(db, project.id, payload["taxonomy"])

            # Find removed paths and clean up annotations
            new_nodes = await TaxonomyService.get_taxonomy_flat(db, project.id)
            new_paths = {n["full_path"] for n in new_nodes}
            removed_paths = old_paths - new_paths

            if removed_paths:
                annotations_result = await db.exec(
                    select(Annotation).where(Annotation.project_id == project.id)
                )
                for ann in annotations_result.all():
                    old_labels = set(ann.labels)
                    new_labels = [
                        label for label in ann.labels if label not in removed_paths
                    ]
                    if len(new_labels) != len(old_labels):
                        ann_copy = Annotation(
                            project_id=ann.project_id,
                            item_id=ann.item_id,
                            annotator_id=ann.annotator_id,
                            labels=new_labels,
                            version=ann.version + 1,
                        )
                        db.add(ann_copy)

                # Also clean up final decisions
                decisions_result = await db.exec(
                    select(FinalDecision).where(
                        FinalDecision.project_id == project.id
                    )
                )
                for fd in decisions_result.all():
                    old_labels = set(fd.resolved_labels)
                    new_labels = [
                        label
                        for label in fd.resolved_labels
                        if label not in removed_paths
                    ]
                    if len(new_labels) != len(old_labels):
                        fd.resolved_labels = new_labels
                        db.add(fd)

        # Recompute batches if members, items, or mode changed
        members_changed = "annotators" in payload
        items_changed = "item_ids" in payload
        mode_changed = "verification_mode" in payload
        if members_changed or items_changed or mode_changed:
            # Get current members
            member_result = await db.exec(
                select(ProjectMember, UserModel)
                .join(UserModel)
                .where(ProjectMember.project_id == project.id)
            )
            current_members: dict[str, str] = {}
            for row in member_result.all():
                current_members[row[1].username] = row[0].role
            member_usernames = list(current_members.keys())

            # Get current items
            current_item_ids = await ProjectService.item_ids(db, project.id)

            # Full recompute: stable deterministic distribution for all members
            batches = WorkloadService.compute_batches(
                current_item_ids, member_usernames, project.mode, project.k_verifiers
            )
            await _write_batches(db, project.id, batches)

        db.add(project)
        await db.commit()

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


# ── Module-private helpers shared with the routes ─────────────

async def _write_batches(
    db: AsyncSession,
    project_id: int,
    batches: dict[str, list[str]],
) -> None:
    """Replace all batch assignments for a project."""
    # Delete old assignments
    old = (
        await db.exec(
            select(BatchAssignment).where(BatchAssignment.project_id == project_id)
        )
    ).all()
    for row in old:
        await db.delete(row)
    await db.flush()
    # Insert new assignments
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


async def _attach_project_to_items(
    db: AsyncSession, project_id: int, item_ids: list[str]
) -> None:
    """Attach items to a project with project-scoped item IDs.

    Each draft item (content-hash ID) is copied into a project-scoped item
    (hash of project_id + content_hash). Files are copied, not shared.
    Project-scoped items that are removed get their files deleted.
    """
    from app.config import get_settings

    media_path = get_settings().media_path

    # Get existing project-scoped refs
    result = await db.exec(
        select(ProjectItemRef).where(ProjectItemRef.project_id == project_id)
    )
    existing_refs = {r.item_id for r in result.all()}

    # Compute desired project-scoped IDs
    desired_scoped_ids: set[str] = set()
    scoped_map: dict[str, str] = {}  # draft_id -> scoped_id
    for draft_id in item_ids:
        # If already a project-scoped ID (e.g., from editing), keep as-is
        existing_check = await db.exec(
            select(ProjectItemRef).where(
                ProjectItemRef.project_id == project_id,
                ProjectItemRef.item_id == draft_id,
            )
        )
        if existing_check.first():
            desired_scoped_ids.add(draft_id)
            continue
        scoped_id = _project_item_id(project_id, draft_id)
        desired_scoped_ids.add(scoped_id)
        scoped_map[draft_id] = scoped_id

    # Remove project-scoped items no longer needed
    removed_ids = existing_refs - desired_scoped_ids
    for scoped_id in removed_ids:
        item = await db.get(Item, scoped_id)
        if item:
            await ItemLifecycle.purge(db, item)

    # Add new project-scoped items
    new_scoped = desired_scoped_ids - existing_refs
    for draft_id, scoped_id in scoped_map.items():
        if scoped_id not in new_scoped:
            continue
        # Already exists? (from a previous edit)
        if await db.get(Item, scoped_id):
            db.add(ProjectItemRef(item_id=scoped_id, project_id=project_id))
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
                import shutil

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

        db.add(ProjectItemRef(item_id=scoped_id, project_id=project_id))

        # Delete draft item and its file — no longer needed
        if draft_item.filename:
            draft_path = media_path / draft_item.filename
            if draft_path.exists():
                draft_path.unlink()
        await db.delete(draft_item)

    await db.flush()


def _project_item_id(project_id: int, content_hash: str) -> str:
    """Project-scoped item ID: hash of project_id + content hash."""
    import hashlib

    return hashlib.sha256(f"{project_id}||{content_hash}".encode()).hexdigest()
