"""Regression tests for project ownership management.

Covers the P1 bug: transferring ownership to a non-member left the new
owner without a ProjectMember row, so they lost all manage rights.
"""
import pytest
from sqlmodel import select

from app.auth import hash_password
from app.models import Project, ProjectMember, User
from app.routes.project_routes import update_project


async def _project_with_owner(db, owner: User):
    project = Project(name="P", owner_id=owner.id)
    db.add(project)
    await db.flush()
    db.add(ProjectMember(project_id=project.id, user_id=owner.id, role="owner"))
    await db.commit()
    await db.refresh(project)
    return project


@pytest.mark.asyncio
async def test_owner_transfer_to_non_member_creates_membership(db):
    """Owner transfer to a user who is not a member must not leave them
    without manage rights."""
    owner = User(username="owner", display_name="O", hashed_password=hash_password("x"))
    newcomer = User(username="newbie", display_name="N", hashed_password=hash_password("x"))
    db.add(owner)
    db.add(newcomer)
    await db.commit()
    await db.refresh(owner)
    await db.refresh(newcomer)

    project = await _project_with_owner(db, owner)

    await update_project(
        project_id=project.id,
        payload={"owner_username": "newbie"},
        current_user=owner,
        db=db,
    )

    await db.refresh(project)
    assert project.owner_id == newcomer.id

    role = (await db.exec(
        select(ProjectMember).where(
            ProjectMember.project_id == project.id,
            ProjectMember.user_id == newcomer.id,
        )
    )).first()
    assert role is not None, "new owner must have a membership row"
    assert role.role == "owner"

    # Old owner demoted, not deleted
    old_role = (await db.exec(
        select(ProjectMember).where(
            ProjectMember.project_id == project.id,
            ProjectMember.user_id == owner.id,
        )
    )).first()
    assert old_role is not None
    assert old_role.role != "owner"


@pytest.mark.asyncio
async def test_owner_transfer_to_existing_member_promotes_them(db):
    owner = User(username="owner", display_name="O", hashed_password=hash_password("x"))
    member = User(username="member", display_name="M", hashed_password=hash_password("x"))
    db.add(owner)
    db.add(member)
    await db.commit()
    await db.refresh(owner)
    await db.refresh(member)

    project = await _project_with_owner(db, owner)
    db.add(ProjectMember(project_id=project.id, user_id=member.id, role="annotator"))
    await db.commit()

    await update_project(
        project_id=project.id,
        payload={"owner_username": "member"},
        current_user=owner,
        db=db,
    )

    await db.refresh(project)
    assert project.owner_id == member.id

    role = (await db.exec(
        select(ProjectMember).where(
            ProjectMember.project_id == project.id,
            ProjectMember.user_id == member.id,
        )
    )).first()
    assert role.role == "owner"


@pytest.mark.asyncio
async def test_delete_user_with_owned_project_is_rejected(db):
    """Deleting a user who still owns a project must be rejected so the
    project doesn't end up with a dangling owner_id."""
    from fastapi import HTTPException
    from app.routes.auth_routes import delete_user

    owner = User(username="owner", display_name="O", hashed_password=hash_password("x"))
    db.add(owner)
    await db.commit()
    await db.refresh(owner)
    await _project_with_owner(db, owner)

    admin = User(username="admin", display_name="A", hashed_password=hash_password("x"), is_admin=True)
    db.add(admin)
    await db.commit()
    await db.refresh(admin)

    with pytest.raises(HTTPException) as exc:
        await delete_user("owner", admin, db)
    assert exc.value.status_code == 409

    # Still present
    assert (await db.exec(select(User).where(User.username == "owner"))).first() is not None
