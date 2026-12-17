import io
import json
import zipfile
from typing import Any, List, Dict, Optional
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from app.models import (
    Project, Item, ProjectItemRef, ProjectMember, 
    User as UserModel, Annotation, FinalDecision
)
from app.config import get_settings
from app.database import get_session
import aiofiles

class ProjectExchangeService:
    """
    Adapter between the internal project state and external ZIP/JSON representations.
    Handles full project backups and restores.
    """

    @staticmethod
    async def export_full(db: AsyncSession, project: Project) -> io.BytesIO:
        """
        Creates a full ZIP backup of the project, including metadata, 
        members, items, files, annotations, and decisions.
        """
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            # 1. Project Metadata
            from app.services.taxonomy import TaxonomyService
            from app.services.project_service import ProjectService
            
            taxonomy = await TaxonomyService.get_taxonomy_flat(db, project.id)
            # We need a way to read batches. For now, we use the same logic as routes.
            # In a real scenario, we'd use the WorkloadService.
            from app.services.workload import WorkloadService
            batches = await WorkloadService.read_batches(db, project.id)
            
            project_data = {
                "name": project.name,
                "mode": project.mode,
                "k_verifiers": project.k_verifiers,
                "created_at": project.created_at.isoformat() if project.created_at else "",
                "taxonomy": taxonomy,
                "batches": batches,
            }
            zf.writestr("project.json", json.dumps(project_data, indent=2))

            # 2. Users (Members)
            member_pairs = await ProjectService.members_with_users(db, project.id)
            user_roles = {m.user_id: m.role for m, _u in member_pairs}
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

            # 3. Items Metadata
            item_ids = await ProjectService.item_ids(db, project.id)
            items_data = {}
            if item_ids:
                items_result = await db.exec(select(Item).where(Item.id.in_(item_ids)))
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

            # 4. Physical Files
            media_path = get_settings().media_path
            for item_id, meta in items_data.items():
                if meta.get("filename"):
                    file_path = media_path / meta["filename"]
                    if file_path.exists():
                        zf.write(file_path, f"files/{meta['filename']}")

            # 5. Annotations
            annotations_result = await db.exec(
                select(Annotation)
                .where(Annotation.project_id == project.id)
                .order_by(Annotation.item_id, Annotation.annotator_id, Annotation.version)
            )
            annotations_data = []
            user_map = {}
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

            # 6. Final Decisions
            decisions_result = await db.exec(
                select(FinalDecision).where(FinalDecision.project_id == project.id)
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
        return buf

    @staticmethod
    async def import_full(
        db: AsyncSession, 
        zip_content: bytes, 
        admin_user: UserModel, 
        override_name: Optional[str] = None
    ) -> Project:
        """
        Restores a project and its associated data from a ZIP archive.
        """
        zf = zipfile.ZipFile(io.BytesIO(zip_content))

        try:
            project_data = json.loads(zf.read("project.json"))
            users_data = json.loads(zf.read("users.json"))
            items_data = json.loads(zf.read("items.json"))
            annotations_data = json.loads(zf.read("annotations.json"))
            decisions_data = json.loads(zf.read("final_decisions.json"))
        except (KeyError, json.JSONDecodeError) as e:
            raise ValueError(f"Invalid archive: missing or corrupt file: {e}")

        # 1. Resolve/Create Users
        username_map = {}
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

        # 2. Resolve Owner
        owner_id = None
        for u_data in users_data:
            if u_data.get("role") == "owner":
                owner_id = username_map.get(u_data["username"].lower())
                if owner_id: break

        # 3. Create Project
        project = Project(
            name=(override_name or project_data["name"]).strip(),
            mode=project_data.get("mode", "split"),
            k_verifiers=project_data.get("k_verifiers", 1),
            owner_id=owner_id if owner_id is not None else admin_user.id,
        )
        db.add(project)
        await db.flush()

        # 4. Create Members
        for u_data in users_data:
            uid = username_map[u_data["username"].lower()]
            role = u_data.get("role", "annotator")
            db.add(ProjectMember(project_id=project.id, user_id=uid, role=role))

        # 5. Items and Files
        media_path = get_settings().media_path
        item_id_map = {}
        for old_id, meta in items_data.items():
            filename = meta.get("filename")
            if filename:
                try:
                    file_data = zf.read(f"files/{filename}")
                    dst = media_path / filename
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    async with aiofiles.open(dst, "wb") as out:
                        await out.write(file_data)
                except KeyError:
                    pass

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

            db.add(ProjectItemRef(item_id=old_id, project_id=project.id))
            item_id_map[old_id] = old_id

        # 6. Taxonomy
        from app.services.taxonomy import TaxonomyService
        taxonomy = project_data.get("taxonomy", [])
        if taxonomy:
            await TaxonomyService.import_taxonomy(db, project.id, taxonomy)

        # 7. Batches
        from app.services.project_service import _write_batches
        batches = project_data.get("batches", {})
        if batches:
            await _write_batches(db, project.id, batches)

        # 8. Annotations
        for ann_data in annotations_data:
            username = ann_data["annotator_username"].lower()
            annotator_id = username_map.get(username)
            if not annotator_id or ann_data["item_id"] not in item_id_map:
                continue
            db.add(Annotation(
                project_id=project.id,
                item_id=ann_data["item_id"],
                annotator_id=annotator_id,
                labels=ann_data.get("labels", []),
                version=ann_data.get("version", 1),
            ))

        # 9. Final Decisions
        for fd_data in decisions_data:
            username = fd_data["resolved_by_username"].lower()
            resolver_id = username_map.get(username)
            if not resolver_id or fd_data["item_id"] not in item_id_map:
                continue
            db.add(FinalDecision(
                project_id=project.id,
                item_id=fd_data["item_id"],
                resolved_labels=fd_data.get("resolved_labels", []),
                resolved_by=resolver_id,
            ))

        return project
