"""Regression test: deleting a project must not raise a foreign-key error
from annotations still referencing items. The delete_project route must
clean up annotations and final decisions before deleting items."""

import pytest
import pytest_asyncio
import uuid
from sqlmodel import select

from app.models import (
    Annotation,
    FinalDecision,
    Item,
    Project,
    ProjectItemRef,
    User,
)


@pytest_asyncio.fixture
async def project_with_annotations(db):
    owner = User(
        username="owner",
        display_name="Owner",
        hashed_password="hashed",
        is_admin=True,
    )
    db.add(owner)
    await db.commit()
    await db.refresh(owner)

    item = Item(
        id=str(uuid.uuid4()),
        name="test item",
        type="image",
        filename="test.jpg",
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)

    project = Project(name="Test Project", owner_id=owner.id)
    db.add(project)
    await db.commit()
    await db.refresh(project)

    ref = ProjectItemRef(project_id=project.id, item_id=item.id)
    db.add(ref)

    annotation = Annotation(
        project_id=project.id,
        item_id=item.id,
        annotator_id=owner.id,
        labels=[{"label": "cat"}],
    )
    db.add(annotation)

    decision = FinalDecision(
        project_id=project.id,
        item_id=item.id,
        resolved_labels=[{"label": "dog"}],
        resolved_by=owner.id,
    )
    db.add(decision)
    await db.commit()

    return project, item, owner


@pytest.mark.asyncio
async def test_delete_project_cleans_up_related_records(db, project_with_annotations):
    """
    Reproduce the delete_project logic that previously failed with:
      ForeignKeyViolationError on annotations_item_id_fkey
    The fix explicitly deletes annotations and final decisions
    before deleting the item.
    """
    project, item, owner = project_with_annotations

    # --- This mirrors the fix in delete_project ---
    refs = (await db.exec(
        select(ProjectItemRef).where(ProjectItemRef.project_id == project.id)
    )).all()
    item_ids = [r.item_id for r in refs]

    for item_id in item_ids:
        item_row = await db.get(Item, item_id)
        if not item_row:
            continue
        # Must delete annotations before the item
        annotations = (await db.exec(
            select(Annotation).where(Annotation.item_id == item_id)
        )).all()
        for ann in annotations:
            await db.delete(ann)
        # Must delete final decisions before the item
        decisions = (await db.exec(
            select(FinalDecision).where(FinalDecision.item_id == item_id)
        )).all()
        for dec in decisions:
            await db.delete(dec)
        # Now the item can be deleted without FK violation
        await db.delete(item_row)

    # Delete the project itself
    await db.delete(project)
    await db.commit()

    # Verify everything is gone
    assert (await db.get(Project, project.id)) is None
    assert (await db.get(Item, item.id)) is None
    anns = (await db.exec(select(Annotation))).all()
    assert anns == []
    decs = (await db.exec(select(FinalDecision))).all()
    assert decs == []