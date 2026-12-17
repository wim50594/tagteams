"""Tests for the ItemLifecycle module — the single place where items die."""
import pytest
from sqlmodel import select

from app.auth import hash_password
from app.config import get_settings
from app.models import (
    Annotation,
    FinalDecision,
    Item,
    Project,
    ProjectItemRef,
    TableUpload,
    User,
)
from app.services.item_lifecycle import ItemLifecycle


@pytest.fixture
def media_dir(tmp_path, monkeypatch):
    """Point the app's media dir at a temp directory."""
    from app import config as config_module

    settings = get_settings()
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    return tmp_path


def _item(media_dir, filename="file.jpg", source_hash=None):
    if filename:
        (media_dir / filename).write_bytes(b"data")
    return Item(
        id="item-1",
        name="f",
        type="image",
        filename=filename,
        source_hash=source_hash,
    )


@pytest.mark.asyncio
async def test_purge_removes_everything_that_only_belongs_to_the_item(db, media_dir):
    owner = User(username="o", display_name="O", hashed_password=hash_password("x"))
    db.add(owner)
    await db.commit()
    await db.refresh(owner)

    project = Project(name="P", owner_id=owner.id)
    db.add(project)
    await db.commit()
    await db.refresh(project)

    item = _item(media_dir, source_hash="sh-1")
    db.add(item)
    await db.commit()
    await db.refresh(item)

    db.add(ProjectItemRef(item_id=item.id, project_id=project.id))
    db.add(Annotation(project_id=project.id, item_id=item.id, annotator_id=owner.id, labels=["a"]))
    db.add(FinalDecision(project_id=project.id, item_id=item.id, resolved_labels=["a"], resolved_by=owner.id))
    upload = TableUpload(source_hash="sh-1", row_ids=["x"], columns=["c"])
    db.add(upload)
    await db.commit()

    file_deleted = await ItemLifecycle.purge(db, item)
    await db.commit()

    assert file_deleted is True
    assert not (media_dir / "file.jpg").exists()
    assert (await db.exec(select(Item))).all() == []
    assert (await db.exec(select(ProjectItemRef))).all() == []
    assert (await db.exec(select(Annotation))).all() == []
    assert (await db.exec(select(FinalDecision))).all() == []
    assert (await db.exec(select(TableUpload))).all() == []


@pytest.mark.asyncio
async def test_purge_if_unreferenced_keeps_items_used_by_projects(db, media_dir):
    owner = User(username="o", display_name="O", hashed_password=hash_password("x"))
    db.add(owner)
    await db.commit()
    await db.refresh(owner)

    project = Project(name="P", owner_id=owner.id)
    db.add(project)
    await db.commit()
    await db.refresh(project)

    item = _item(media_dir, filename=None)
    db.add(item)
    db.add(ProjectItemRef(item_id=item.id, project_id=project.id))
    await db.commit()

    status, ref_count = await ItemLifecycle.purge_if_unreferenced(db, item.id)
    assert status == "detached"
    assert ref_count == 1
    assert (await db.exec(select(Item))).all() != []

    # Detach, then purge works
    db.add(ProjectItemRef(item_id=item.id, project_id=project.id))
    await db.commit()
    status, _ = await ItemLifecycle.purge_if_unreferenced(db, item.id)
    assert status == "detached"

    # Remove all refs directly and retry
    for ref in (await db.exec(select(ProjectItemRef))).all():
        await db.delete(ref)
    await db.commit()
    status, _ = await ItemLifecycle.purge_if_unreferenced(db, item.id)
    assert status == "deleted"
    assert (await db.exec(select(Item))).all() == []


@pytest.mark.asyncio
async def test_purge_if_unreferenced_missing_item(db, media_dir):
    status, ref_count = await ItemLifecycle.purge_if_unreferenced(db, "ghost")
    assert status == "not_found"
    assert ref_count == 0
