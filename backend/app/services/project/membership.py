from typing import Any, Optional
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from app.models import Project, ProjectMember, User as UserModel
from .dto import MemberUpdateDTO

class ProjectMembershipManager:
    """Manages the relationship between Users and Projects."""

    @staticmethod
    async def sync_members(
        db: AsyncSession, project: Project, data: MemberUpdateDTO
    ) -> Optional[int]:
        """
        Synchronizes project members and handles owner transfer.
        Returns the new owner_id if changed, otherwise None.
        """
        if not data.annotators and not data.owner_id and not data.owner_username:
            return None

        new_owner_id: Optional[int] = None
        
        # 1. Resolve explicit owner from payload
        if data.owner_id and data.owner_id != project.owner_id:
            new_owner_id = data.owner_id
        elif data.owner_username:
            owner_result = await db.exec(
                select(UserModel).where(UserModel.username == data.owner_username.lower())
            )
            owner_user = owner_result.first()
            if owner_user and owner_user.id != project.owner_id:
                new_owner_id = owner_user.id

        # 2. Handle members list
        desired: dict[str, str] = {}
        if data.annotators:
            raw = data.annotators
            if raw and isinstance(raw[0], dict):
                for entry in raw:
                    username = entry["username"].lower()
                    role = entry.get("role", "annotator")
                    desired[username] = role
                    if role == "owner":
                        ou_result = await db.exec(
                            select(UserModel).where(UserModel.username == username)
                        )
                        ou = ou_result.first()
                        if ou and ou.id != project.owner_id:
                            new_owner_id = ou.id
            else:
                for u in raw:
                    desired[u.lower()] = "annotator"

            # Sync memberships
            existing_result = await db.exec(
                select(ProjectMember, UserModel)
                .join(UserModel)
                .where(ProjectMember.project_id == project.id)
            )
            existing: dict[str, ProjectMember] = {
                row[1].username.lower(): row[0] for row in existing_result.all()
            }

            for username, member in existing.items():
                if member.role == "owner": continue
                if username not in desired:
                    await db.delete(member)

            for username_lower, role in desired.items():
                if role == "owner": continue
                if username_lower in existing:
                    member = existing[username_lower]
                    if member.role == "owner": continue
                    if member.role != role:
                        member.role = role
                        db.add(member)
                else:
                    user_result = await db.exec(
                        select(UserModel).where(UserModel.username == username_lower)
                    )
                    user = user_result.first()
                    if user:
                        db.add(ProjectMember(project_id=project.id, user_id=user.id, role=role))

        # 3. Finalize owner transfer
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
                    desired_role = desired.get(old_owner_user.username.lower(), "maintainer")
                    if desired_role == "owner": desired_role = "maintainer"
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
                db.add(ProjectMember(project_id=project.id, user_id=new_owner_id, role="owner"))
            
            project.owner_id = new_owner_id

        return project.owner_id
