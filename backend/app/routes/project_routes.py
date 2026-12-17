"""
Project management, annotation, progress tracking, conflict resolution, CSV export.

This replaces the old session_routes.py with a Project-based architecture
using immutable annotations (append-only log) and separate FinalDecision table.
"""
import csv
import io
import json
import math
import zipfile
from typing import Annotated, Any

import aiofiles
from fastapi import APIRouter, Depends, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import asc, desc, select

from app._sqlmodel_compat import col_in
from app.auth import User, get_current_user, require_admin
from app.config import get_settings
from app.database import (
    cache_delete,
    cache_get,
    cache_key_item,
    cache_key_project,
    cache_key_project_progress,
    cache_set,
    get_session,
)
from app.models import (
    Annotation,
    FinalDecision,
    Item,
    Project,
    ProjectItemRef,
    ProjectMember,
    User as UserModel,
)
from app.services.conflict import ConflictService
from app.services.iam import IAMService
from app.services.project_service import (
    ProjectService,
)
from app.services.project.items import ProjectItemManager
from app.services.project.workload import ProjectWorkloadManager

from app.services.taxonomy import TaxonomyService
from app.services.workload import WorkloadService
from app.services.project.dto import ItemUpdateDTO

router = APIRouter(prefix="/api", tags=["projects"])


async def _read_batches(db: AsyncSession, project_id: int) -> dict[str, list[str]]:
    """Read batch assignments (delegates to WorkloadService)."""
    return await WorkloadService.read_batches(db, project_id)


async def _resolve_project_id(db: AsyncSession, raw_id: str) -> int | None:
    """Resolve a project ID from a string that may be a legacy UUID.

    Tries integer parse first, then falls back to looking up the
    old session ID in a migration mapping (if available).
    """
    # Try integer first (new-style project IDs)
    try:
        pid = int(raw_id)
        project = await db.get(Project, pid)
        if project:
            return pid
    except (ValueError, TypeError):
        pass

    # Legacy UUID – not supported for direct access after migration.
    # The backward-compat /api/sessions/{uuid} routes handle this case.
    return None


async def _item_meta(db: AsyncSession, item_id: str) -> tuple[str, str]:
    """Return (name, type) for an item, with caching."""
    cached = await cache_get(cache_key_item(item_id))
    if cached:
        return cached.get("name", "Unknown"), cached.get("type", "unknown")
    item = await db.get(Item, item_id)
    if not item:
        return "Unknown", "unknown"
    await cache_set(cache_key_item(item_id), {"name": item.name, "type": item.type})
    return item.name, item.type


# ── Project CRUD ──────────────────────────────────────────────

@router.post("/projects", status_code=201)
async def create_project(
    payload: dict[str, Any],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Create a new project. The creator becomes the owner."""
    name = payload.get("name", "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Project name is required")

    mode = payload.get("verification_mode", False)
    mode_str = "verification" if mode else "split"
    k_verifiers = payload.get("verifiers_per_item", 1) if mode else 1

    project = Project(
        name=name,
        mode=mode_str,
        k_verifiers=k_verifiers,
        owner_id=current_user.id,
    )
    db.add(project)
    await db.flush()

    # Owner membership (creator is always owner)
    db.add(ProjectMember(project_id=project.id, user_id=current_user.id, role="owner"))
    added_user_ids = {current_user.id}
    member_usernames = [current_user.username]

    # Add members with roles
    annotators_raw = payload.get("annotators", [])
    if annotators_raw:
        # Accept two formats: list of strings or list of {username, role} dicts
        desired: dict[str, str] = {}
        if annotators_raw and isinstance(annotators_raw[0], dict):
            for entry in annotators_raw:
                desired[entry["username"].lower()] = entry.get("role", "annotator")
        else:
            for u in annotators_raw:
                desired[u.lower()] = "annotator"

        users_result = await db.exec(
            select(UserModel).where(col_in(UserModel.username, list(desired.keys())))
        )
        for user in users_result.all():
            if user.id in added_user_ids:
                continue
            role = desired.get(user.username, "annotator")
            db.add(ProjectMember(project_id=project.id, user_id=user.id, role=role))
            added_user_ids.add(user.id)
            member_usernames.append(user.username)

    # Attach items (transforms draft IDs to project-scoped IDs)
    item_ids = list(payload.get("item_ids") or [])
    if item_ids:
        from app.services.project.items import ProjectItemManager
        await ProjectItemManager.sync_items(db, project, ItemUpdateDTO(item_ids=item_ids))


    # Get project-scoped item IDs after attachment
    refs_result = await db.exec(
        select(ProjectItemRef).where(ProjectItemRef.project_id == project.id)
    )
    scoped_item_ids = [r.item_id for r in refs_result.all()]

    # Import taxonomy
    taxonomy = payload.get("taxonomy", [])
    if taxonomy:
        await TaxonomyService.import_taxonomy(db, project.id, taxonomy)

    # Compute and store initial batch assignments
    batches = WorkloadService.compute_batches(scoped_item_ids, member_usernames, mode_str, k_verifiers)
    from app.services.project.workload import ProjectWorkloadManager
    await ProjectWorkloadManager._write_batches(db, project.id, batches)


    await db.commit()
    await db.refresh(project)

    return {
        "id": str(project.id),
        "name": project.name,
        "mode": project.mode,
        "created_at": project.created_at.isoformat() + "Z" if project.created_at else "",
    }


@router.get("/projects")
async def list_projects(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """List projects. Admins see all; others see only their projects."""
    if current_user.is_admin:
        result = await db.exec(select(Project).order_by(desc(Project.created_at)))
        projects = result.all()
    else:
        # Get project IDs where user is a member
        member_result = await db.exec(
            select(ProjectMember).where(
                ProjectMember.user_id == current_user.id
            )
        )
        project_ids = [m.project_id for m in member_result.all()]
        if not project_ids:
            return []
        result = await db.exec(
            select(Project).where(col_in(Project.id, project_ids)).order_by(desc(Project.created_at))
        )
        projects = result.all()

    output = []
    for p in projects:
        # Get member count and annotator usernames
        member_pairs = await ProjectService.members_with_users(db, p.id)
        members = [m for m, _u in member_pairs]
        user_map: dict[int, UserModel] = {_u.id: _u for _m, _u in member_pairs}

        annotators = [user_map[m.user_id].username for m in members if m.user_id in user_map]

        # Determine current user's role in this project
        member_match = next((m for m in members if m.user_id == current_user.id), None)
        current_user_role = member_match.role if member_match else None

        # Get item count
        item_ids = await ProjectService.item_ids(db, p.id)

        # Read batches from the batch_assignments table
        batches = await _read_batches(db, p.id)
        my_batch = batches.get(current_user.username, [])
        my_progress = None
        if my_batch:
            annotations_result = await db.exec(
                select(Annotation)
                .where(
                    Annotation.project_id == p.id,
                    Annotation.annotator_id == current_user.id,
                )
                .order_by(asc(Annotation.item_id), desc(Annotation.version))
            )
            labeled_count = 0
            seen: set[str] = set()
            for ann in annotations_result.all():
                if ann.item_id not in seen:
                    seen.add(ann.item_id)
                    if ann.labels:
                        labeled_count += 1
            total = len(my_batch)
            my_progress = {
                "labeled": labeled_count,
                "total": total,
                "pct": math.floor(labeled_count / total * 100) if total else 0,
            }

        output.append({
            "id": str(p.id),
            "name": p.name,
            "created_at": p.created_at.isoformat() + "Z" if p.created_at else "",
            "owner_id": p.owner_id,
            "annotators": annotators,
            "item_ids": item_ids,
            "batches": batches,
            "verification_mode": p.mode == "verification",
            "verifiers_per_item": p.k_verifiers,
            "taxonomy": await TaxonomyService.get_taxonomy_flat(db, p.id),
            "item_stats": {},
            "current_user_role": current_user_role,
            "my_progress": my_progress,
        })

    return output


@router.get("/projects/{project_id}")
async def get_project(
    project_id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Get project details."""
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    can_access = await IAMService.can_annotate_project(db, project_id, current_user)
    if not can_access:
        raise HTTPException(status_code=403, detail="Not a member of this project")

    # Get members
    member_pairs = await ProjectService.members_with_users(db, project.id)
    members = [m for m, _u in member_pairs]
    user_map: dict[int, UserModel] = {_u.id: _u for _m, _u in member_pairs}

    annotators = [user_map[m.user_id].username for m in members if m.user_id in user_map]
    members_with_roles = [{"username": user_map[m.user_id].username, "role": m.role}
                         for m in members if m.user_id in user_map]

    # Determine current user's role in this project
    member_match = next((m for m in members if m.user_id == current_user.id), None)
    current_user_role = member_match.role if member_match else None

    # Get item IDs
    item_ids = await ProjectService.item_ids(db, project.id)

    # Get taxonomy
    taxonomy = await TaxonomyService.get_taxonomy_flat(db, project.id)

    # Use stored batches
    batches = await _read_batches(db, project.id)

    # Fetch item names for the response
    items_list = []
    if item_ids:
        items_result = await db.exec(select(Item).where(col_in(Item.id, item_ids)))
        for it in items_result.all():
            items_list.append({
                "item_id": it.id,
                "name": it.name,
                "type": it.type,
                "source_file": it.source_file,
            })

    payload = {
        "id": str(project.id),
        "name": project.name,
        "created_at": project.created_at.isoformat() + "Z" if project.created_at else "",
        "owner_id": project.owner_id,
        "annotators": annotators,
        "members": members_with_roles,
        "item_ids": item_ids,
        "items": items_list,
        "batches": batches,
        "verification_mode": project.mode == "verification",
        "verifiers_per_item": project.k_verifiers,
        "taxonomy": taxonomy,
        "display_columns": [],  # stored elsewhere if needed
        "item_stats": {},
        "current_user_role": current_user_role,
    }
    return payload


@router.put("/projects/{project_id}")
async def update_project(
    project_id: int,
    payload: dict[str, Any],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Update project details. Only admins, owner, and maintainers can edit."""
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    can_manage = await IAMService.can_manage_project(db, project_id, current_user)
    if not can_manage:
        raise HTTPException(
            status_code=403, detail="Only admins, owner, and maintainers can edit"
        )

    await ProjectService.apply_update(db, project, payload)
    await db.refresh(project)

    await cache_delete(
        cache_key_project(project_id),
        cache_key_project_progress(project_id),
    )
    return {"status": "ok", "id": str(project.id)}


@router.delete("/projects/{project_id}")
async def delete_project(
    project_id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Delete a project. Only admins, owner, and maintainers."""
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    can_manage = await IAMService.can_manage_project(db, project_id, current_user)
    if not can_manage:
        raise HTTPException(
            status_code=403, detail="Only admins, owner, and maintainers can delete"
        )

    deleted_items, deleted_files = await ProjectService.delete(db, project)

    await cache_delete(
        cache_key_project(project_id),
        cache_key_project_progress(project_id),
    )
    return {"status": "deleted", "deleted_items": deleted_items, "deleted_files": deleted_files}


# ── Items ─────────────────────────────────────────────────────

@router.get("/items/{item_id}")
async def get_item(
    item_id: str,
    _user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    item = await db.get(Item, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    return item.model_dump()


# ── Labels (annotations) ──────────────────────────────────────

@router.post("/labels/{project_id}/{annotator_username}")
async def save_labels(
    project_id: str,
    annotator_username: str,
    payload: dict[str, list[str]],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Save labels for one item (append-only immutable log)."""
    pid = await _resolve_project_id(db, project_id)
    if pid is None:
        raise HTTPException(status_code=404, detail="Project not found")

    can_access = await IAMService.can_annotate_project(db, pid, current_user)
    if not can_access:
        raise HTTPException(status_code=403, detail="Not authorized")

    # Determine the annotator user
    if current_user.is_admin:
        # Admin can save as any annotator
        annotator_result = await db.exec(
            select(UserModel).where(UserModel.username == annotator_username.lower())
        )
        annotator_user = annotator_result.first()
    else:
        # Regular user can only save as themselves
        if current_user.username != annotator_username.lower():
            raise HTTPException(status_code=403, detail="Cannot save labels for another user")
        annotator_user = current_user

    if not annotator_user:
        raise HTTPException(status_code=404, detail="Annotator not found")

    # Load the taxonomy once, not once per item (N+1)
    taxonomy_nodes = await TaxonomyService.get_taxonomy_nodes(db, pid)

    # Save each item's labels as an immutable annotation
    for item_id, labels in payload.items():
        # Expand labels with ancestor paths
        if taxonomy_nodes:
            labels = TaxonomyService.expand_labels(labels, taxonomy_nodes)

        await ConflictService.save_annotations(
            db=db,
            project_id=pid,
            annotator_id=annotator_user.id,
            item_id=item_id,
            labels=labels,
        )

    await cache_delete(cache_key_project_progress(pid))
    return {"status": "ok"}


@router.get("/labels/{project_id}/{annotator_username}")
async def get_labels(
    project_id: str,
    annotator_username: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Get the latest labels for an annotator. Returns {item_id: [labels]}."""
    pid = await _resolve_project_id(db, project_id)
    if pid is None:
        raise HTTPException(status_code=404, detail="Project not found")

    can_access = await IAMService.can_annotate_project(db, pid, current_user)
    if not can_access:
        raise HTTPException(status_code=403, detail="Not authorized")

    # Admin can view any annotator; regular users only themselves
    if not current_user.is_admin:
        can_manage = await IAMService.can_manage_project(db, pid, current_user)
        if not can_manage and current_user.username != annotator_username.lower():
            raise HTTPException(status_code=403, detail="Cannot read labels for another user")

    annotator_result = await db.exec(
        select(UserModel).where(UserModel.username == annotator_username.lower())
    )
    annotator_user = annotator_result.first()
    if not annotator_user:
        return {}

    labels = await ConflictService.get_latest_annotations(
        db=db, project_id=pid, annotator_id=annotator_user.id
    )
    return labels


# ── Progress ──────────────────────────────────────────────────

@router.get("/projects/{project_id}/progress")
async def get_progress(
    project_id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Get annotation progress for all annotators in a project."""
    cached = await cache_get(cache_key_project_progress(project_id))
    if cached:
        return cached

    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Get members
    member_pairs = await ProjectService.members_with_users(db, project_id)

    user_map: dict[int, str] = {}
    display_names: dict[int, str] = {}
    for m, u in member_pairs:
        user_map[u.id] = u.username
        display_names[u.id] = u.display_name
    members = [m for m, _u in member_pairs]

    # Use stored batches for progress calculation
    batches = await _read_batches(db, project_id)

    # Get latest non-empty labels per (annotator_id, item_id)
    # Order by version DESC to get latest first
    annotations_result = await db.exec(
        select(Annotation)
        .where(Annotation.project_id == project_id)
        .order_by(asc(Annotation.annotator_id), asc(Annotation.item_id), desc(Annotation.version))
    )
    all_annotations = annotations_result.all()

    labeled_items: set[tuple[int, str]] = set()
    for ann in all_annotations:
        key = (ann.annotator_id, ann.item_id)
        if key not in labeled_items and ann.labels:
            labeled_items.add(key)

    progress = {}
    for member in members:
        if member.user_id not in user_map:
            continue
        username = user_map[member.user_id]
        display_name = display_names.get(member.user_id, username)
        annotator_batch = batches.get(username, [])
        if not annotator_batch:
            progress[username] = {"labeled": 0, "total": 0, "pct": 0, "display_name": display_name}
            continue
        labeled = sum(
            1 for iid in annotator_batch
            if (member.user_id, iid) in labeled_items
        )
        total = len(annotator_batch)
        pct = math.floor(labeled / total * 100) if total > 0 else 0
        progress[username] = {"labeled": labeled, "total": total, "pct": pct, "display_name": display_name}

    await cache_set(cache_key_project_progress(project_id), progress, ttl=30)
    return progress


# ── Conflicts & resolution ────────────────────────────────────

@router.get("/projects/{project_id}/conflicts")
async def get_conflicts(
    project_id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Get conflict list for a project. Requires manage permission."""
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    can_manage = await IAMService.can_manage_project(db, project_id, current_user)
    if not can_manage:
        raise HTTPException(status_code=403, detail="Only admins, owner, and maintainers can view conflicts")

    conflicts = await ConflictService.get_conflicts(db, project)

    # Enrich with item names/types
    for c in conflicts:
        name, typ = await _item_meta(db, c["item_id"])
        c["name"] = name
        c["type"] = typ

    return {"conflicts": conflicts}


@router.post("/projects/{project_id}/resolve")
async def resolve_conflict(
    project_id: int,
    payload: dict[str, Any],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Resolve a conflict by setting final labels. Only admins, owner, maintainers."""
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    can_manage = await IAMService.can_manage_project(db, project_id, current_user)
    if not can_manage:
        raise HTTPException(
            status_code=403, detail="Only admins, owner, and maintainers can resolve conflicts"
        )

    item_id = payload.get("item_id")
    final_labels = payload.get("final_labels", [])

    # Store resolved labels (immutable – does not change annotations)
    await ConflictService.resolve_conflict(
        db=db,
        project_id=project_id,
        item_id=item_id,
        resolved_labels=final_labels,
        resolved_by=current_user.id,
    )

    return {"status": "ok"}


# ── Export ────────────────────────────────────────────────────

@router.get("/projects/{project_id}/export")
async def export_project(
    project_id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    mode: str = Query("raw"),
):
    """Export annotations. Requires manage permission for merged mode."""
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    can_access = await IAMService.can_annotate_project(db, project_id, current_user)
    if not can_access:
        raise HTTPException(status_code=403, detail="Not authorized")

    # Get members
    member_pairs = await ProjectService.members_with_users(db, project_id)
    members = [m for m, _u in member_pairs]
    user_map: dict[int, UserModel] = {_u.id: _u for _m, _u in member_pairs}

    # Get item IDs
    item_ids = await ProjectService.item_ids(db, project_id)

    # Get all latest annotations per annotator
    annotator_labels: dict[str, dict[str, list[str]]] = {}
    for member in members:
        if member.user_id not in user_map:
            continue
        username = user_map[member.user_id].username
        labels = await ConflictService.get_latest_annotations(
            db, project_id, member.user_id
        )
        annotator_labels[username] = labels

    # Get final decisions
    final_decisions = await ConflictService.get_all_final_decisions(db, project_id)

    rows: list[dict] = []

    if mode == "merged":
        fieldnames = ["item_id", "item_name", "item_type", "final_labels", "agreed_annotators"]
        for item_id in item_ids:
            name, typ = await _item_meta(db, item_id)
            votes = {
                username: annotator_labels[username].get(item_id, [])
                for username in annotator_labels
                if item_id in annotator_labels.get(username, {})
            }
            if item_id in final_decisions:
                resolved = final_decisions[item_id]
                final_set = set(resolved)
                agreed = [
                    ann for ann, lbls in votes.items()
                    if set(lbls) == final_set
                ]
            else:
                first = None
                match = True
                for lbls in votes.values():
                    if first is None:
                        first = sorted(lbls)
                    elif first != sorted(lbls):
                        match = False
                        break
                resolved = list(first) if (match and first) else []
                agreed = list(votes.keys()) if match else []
            rows.append({
                "item_id": item_id,
                "item_name": name,
                "item_type": typ,
                "final_labels": " | ".join(TaxonomyService.collapse_hierarchy(resolved)),
                "agreed_annotators": ", ".join(agreed) if agreed else "None",
            })
    else:  # raw
        fieldnames = ["item_id", "item_name", "item_type", "annotator", "labels"]
        for username in annotator_labels:
            for item_id in annotator_labels[username]:
                labels = annotator_labels[username].get(item_id, [])
                name, typ = await _item_meta(db, item_id)
                rows.append({
                    "item_id": item_id,
                    "item_name": name,
                    "item_type": typ,
                    "annotator": username,
                    "labels": " | ".join(TaxonomyService.collapse_hierarchy(labels)),
                })

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=tagteams_{str(project_id)[:8]}_{mode}.csv"
        },
    )


# ── Full project export / import (admin only) ──────────────────

@router.get("/projects/{project_id}/export-full")
async def export_project_full(
    project_id: int,
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Export a complete project as a ZIP archive including files, users, and annotations."""
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # ── Project metadata ──
        taxonomy = await TaxonomyService.get_taxonomy_flat(db, project_id)
        batches = await _read_batches(db, project_id)
        project_data = {
            "name": project.name,
            "mode": project.mode,
            "k_verifiers": project.k_verifiers,
            "created_at": project.created_at.isoformat() if project.created_at else "",
            "taxonomy": taxonomy,
            "batches": batches,
        }
        zf.writestr("project.json", json.dumps(project_data, indent=2))

        # ── Users (project members) ──
        member_pairs = await ProjectService.members_with_users(db, project_id)
        user_roles: dict[int, str] = {m.user_id: m.role for m, _u in member_pairs}
        users_data = [
            {
                "username": u.username,
                "display_name": u.display_name,
                "language": u.language,
                "hashed_password": u.hashed_password,
                "is_admin": u.is_admin,
                "role": user_roles.get(u.id, "annotator"),
            }
            for _m, u in member_pairs
        ]
        zf.writestr("users.json", json.dumps(users_data, indent=2))

        # ── Items metadata ──
        item_ids = await ProjectService.item_ids(db, project_id)
        items_data: dict[str, dict] = {}
        if item_ids:
            items_result = await db.exec(select(Item).where(col_in(Item.id, item_ids)))
            for it in items_result.all():
                items_data[it.id] = {
                    "name": it.name,
                    "type": it.type,
                    "ext": it.ext,
                    "filename": it.filename,
                    "content": it.content,
                    "size": it.size,
                    "data": it.data,
                    "content_hash": it.content_hash,
                    "source_file": it.source_file,
                    "source_hash": it.source_hash,
                }
        zf.writestr("items.json", json.dumps(items_data, indent=2))

        # ── Files ──
        media_path = get_settings().media_path
        for item_id, meta in items_data.items():
            if meta.get("filename"):
                file_path = media_path / meta["filename"]
                if file_path.exists():
                    zf.write(file_path, f"files/{meta['filename']}")

        # ── Annotations ──
        annotations_result = await db.exec(
            select(Annotation)
            .where(Annotation.project_id == project_id)
            .order_by(asc(Annotation.item_id), asc(Annotation.annotator_id), asc(Annotation.version))
        )
        annotations_data = []
        user_map: dict[int, str] = {}
        for ann in annotations_result.all():
            if ann.annotator_id not in user_map:
                u = await db.get(UserModel, ann.annotator_id)
                user_map[ann.annotator_id] = u.username if u else f"user_{ann.annotator_id}"
            annotations_data.append({
                "item_id": ann.item_id,
                "annotator_username": user_map[ann.annotator_id],
                "labels": ann.labels,
                "version": ann.version,
                "created_at": ann.created_at.isoformat() if ann.created_at else "",
            })
        zf.writestr("annotations.json", json.dumps(annotations_data, indent=2))

        # ── Final decisions ──
        decisions_result = await db.exec(
            select(FinalDecision).where(FinalDecision.project_id == project_id)
        )
        decisions_data = []
        for fd in decisions_result.all():
            u = await db.get(UserModel, fd.resolved_by)
            decisions_data.append({
                "item_id": fd.item_id,
                "resolved_labels": fd.resolved_labels,
                "resolved_by_username": u.username if u else "unknown",
            })
        zf.writestr("final_decisions.json", json.dumps(decisions_data, indent=2))

    buf.seek(0)
    safe_name = project.name.replace(" ", "_")[:40]
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=tagteams_{safe_name}_{project_id}.zip"
        },
    )


@router.post("/projects/import", status_code=201)
async def import_project_full(
    file: UploadFile,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
    name: str = Form(None),
):
    """Import a complete project from a ZIP archive. Optional *name* overrides the original."""
    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="Only .zip files are accepted")

    content = await file.read()
    zf = zipfile.ZipFile(io.BytesIO(content))

    try:
        # ── Read metadata ──
        project_data = json.loads(zf.read("project.json"))
        users_data = json.loads(zf.read("users.json"))
        items_data: dict = json.loads(zf.read("items.json"))
        annotations_data: list = json.loads(zf.read("annotations.json"))
        decisions_data: list = json.loads(zf.read("final_decisions.json"))
    except (KeyError, json.JSONDecodeError) as e:
        raise HTTPException(status_code=400, detail=f"Invalid archive: missing or corrupt file: {e}")

    # ── Create or resolve users ──
    username_map: dict[str, int] = {}  # username -> user_id
    for u_data in users_data:
        username = u_data["username"].lower()
        result = await db.exec(select(UserModel).where(UserModel.username == username))
        existing = result.first()
        if existing:
            username_map[username] = existing.id
        else:
            new_user = UserModel(
                username=username,
                display_name=u_data.get("display_name", username),
                language=u_data.get("language", "en"),
                is_admin=u_data.get("is_admin", False),
                hashed_password=u_data["hashed_password"],
            )
            db.add(new_user)
            await db.flush()
            username_map[username] = new_user.id

    # ── Resolve project owner ──
    # Prefer an explicit "owner" role from users.json; fall back to the
    # importing admin. Never hardcode a user id (would dangle if absent).
    owner_id = None
    for u_data in users_data:
        if u_data.get("role") == "owner":
            owner_id = username_map.get(u_data["username"].lower())
            if owner_id:
                break

    # ── Create project ──
    project = Project(
        name=(name or project_data["name"]).strip(),
        mode=project_data.get("mode", "split"),
        k_verifiers=project_data.get("k_verifiers", 1),
        owner_id=owner_id if owner_id is not None else admin.id,
    )
    db.add(project)
    await db.flush()

    # ── Create members ──
    for u_data in users_data:
        uid = username_map[u_data["username"].lower()]
        role = u_data.get("role", "annotator")
        db.add(ProjectMember(project_id=project.id, user_id=uid, role=role))

    # ── Import files and create items ──
    media_path = get_settings().media_path
    item_id_map: dict[str, str] = {}  # old_id -> new_id (same since content-hash)
    for old_id, meta in items_data.items():
        # Always write file from ZIP (overwrite if exists on disk)
        filename = meta.get("filename")
        if filename:
            try:
                file_data = zf.read(f"files/{filename}")
                dst = media_path / filename
                dst.parent.mkdir(parents=True, exist_ok=True)
                async with aiofiles.open(dst, "wb") as out:
                    await out.write(file_data)
            except KeyError:
                pass  # file not in archive, skip

        # Items are content-addressed — may already exist (same-instance import).
        # If they do, just link them via ProjectItemRef; otherwise create them.
        existing = await db.get(Item, old_id)
        if not existing:
            item = Item(
                id=old_id,
                name=meta.get("name", ""),
                type=meta.get("type", "text"),
                ext=meta.get("ext"),
                filename=filename,
                content=meta.get("content"),
                size=meta.get("size"),
                data=meta.get("data"),
                content_hash=meta.get("content_hash"),
                source_file=meta.get("source_file"),
                source_hash=meta.get("source_hash"),
            )
            db.add(item)

        # Link item to project (even if it already existed)
        db.add(ProjectItemRef(item_id=old_id, project_id=project.id))
        item_id_map[old_id] = old_id

    # ── Import taxonomy ──
    taxonomy = project_data.get("taxonomy", [])
    if taxonomy:
        await TaxonomyService.import_taxonomy(db, project.id, taxonomy)

    # ── Import batches ──
    batches = project_data.get("batches", {})
    if batches:
        await _write_batches(db, project.id, batches)

    # ── Import annotations ──
    for ann_data in annotations_data:
        username = ann_data["annotator_username"].lower()
        annotator_id = username_map.get(username)
        if not annotator_id:
            continue
        item_id = ann_data["item_id"]
        if item_id not in item_id_map:
            continue
        annotation = Annotation(
            project_id=project.id,
            item_id=item_id,
            annotator_id=annotator_id,
            labels=ann_data.get("labels", []),
            version=ann_data.get("version", 1),
        )
        db.add(annotation)

    # ── Import final decisions ──
    for fd_data in decisions_data:
        username = fd_data["resolved_by_username"].lower()
        resolver_id = username_map.get(username)
        if not resolver_id:
            continue
        item_id = fd_data["item_id"]
        if item_id not in item_id_map:
            continue
        db.add(FinalDecision(
            project_id=project.id,
            item_id=item_id,
            resolved_labels=fd_data.get("resolved_labels", []),
            resolved_by=resolver_id,
        ))

    await db.commit()

    return {"status": "ok", "id": str(project.id), "name": project.name}

def _parse_session_id(session_id: str) -> int:
    """Parse a legacy session id into a project id; 404 for anything else."""
    try:
        return int(session_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=404, detail="Project not found")


@router.post("/sessions/save-full")
async def save_session_compat(
    payload: dict[str, Any],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Backward-compatible endpoint that maps old session format to new project format."""
    # Check if this is an existing project (by ID) or a new one
    raw_id = payload.get("id", "")
    # Old sessions used UUID strings; new projects use int IDs.
    # If the ID looks like an old UUID and doesn't exist as a project, create one.

    if raw_id:
        try:
            # Try as integer (new project)
            project_id = int(raw_id)
            project = await db.get(Project, project_id)
            if project:
                # Update existing project
                return await update_project(
                    project_id=project_id,
                    payload=payload,
                    current_user=current_user,
                    db=db,
                )
        except (ValueError, TypeError):
            pass

    # Create a new project
    return await create_project(
        payload=payload,
        current_user=current_user,
        db=db,
    )


@router.get("/sessions")
async def list_sessions_compat(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Backward-compatible sessions list."""
    return await list_projects(
        current_user=current_user,
        db=db,
    )


@router.get("/sessions/{session_id}")
async def get_session_compat(
    session_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Backward-compatible session getter."""
    return await get_project(
        project_id=_parse_session_id(session_id),
        current_user=current_user,
        db=db,
    )


@router.delete("/sessions/{session_id}")
async def delete_session_compat(
    session_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Backward-compatible session deletion."""
    return await delete_project(
        project_id=_parse_session_id(session_id),
        current_user=current_user,
        db=db,
    )


@router.get("/sessions/{session_id}/progress")
async def get_session_progress_compat(
    session_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Backward-compatible progress."""
    return await get_progress(
        project_id=_parse_session_id(session_id),
        current_user=current_user,
        db=db,
    )


@router.get("/sessions/{session_id}/conflicts")
async def get_session_conflicts_compat(
    session_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Backward-compatible conflicts."""
    return await get_conflicts(
        project_id=_parse_session_id(session_id),
        current_user=current_user,
        db=db,
    )


@router.post("/sessions/{session_id}/resolve")
async def resolve_session_conflict_compat(
    session_id: str,
    payload: dict[str, Any],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
):
    """Backward-compatible conflict resolution."""
    return await resolve_conflict(
        project_id=_parse_session_id(session_id),
        payload=payload,
        current_user=current_user,
        db=db,
    )


@router.get("/sessions/{session_id}/export")
async def export_session_compat(
    session_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    mode: str = Query("raw"),
):
    """Backward-compatible export."""
    return await export_project(
        project_id=_parse_session_id(session_id),
        current_user=current_user,
        db=db,
        mode=mode,
    )
