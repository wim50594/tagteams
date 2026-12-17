"""
Taxonomy service – hierarchical label management and cascading operations.
"""
from __future__ import annotations


from sqlmodel import select, delete
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import TaxonomyNode


class TaxonomyService:
    """Stateless service for taxonomy operations."""

    @staticmethod
    def collapse_hierarchy(labels: list[str]) -> list[str]:
        """Keep only the deepest label per hierarchy path.

        "Travel" is dropped if "Travel > Air" or "Travel > Air > Plane" is
        also selected. Labels without children stay as-is.
        """
        labels = sorted(set(labels))
        return [
            a
            for a in labels
            if not any(b != a and b.startswith(a + " > ") for b in labels)
        ]

    @staticmethod
    def expand_labels(labels: list[str], all_nodes: list[TaxonomyNode]) -> list[str]:
        """Expand selected labels to include all ancestor paths.

        If a user picks "Attractions > Amusement and Theme Parks", this
        automatically includes "Attractions" (the parent path) in the
        stored annotation.  The UI can still display the collapsed form.
        """
        expanded = set()
        for label in labels:
            parts = label.split(" > ")
            # Add all prefix paths
            for i in range(1, len(parts) + 1):
                ancestor = " > ".join(parts[:i])
                expanded.add(ancestor)

        return sorted(expanded)

    @staticmethod
    async def import_taxonomy(
        db: AsyncSession,
        project_id: int,
        flat_nodes: list[dict],
    ) -> list[TaxonomyNode]:
        """Import a flat list of {name, level, full_path, parent} dicts into TaxonomyNode rows.

        Deletes any existing taxonomy for the project first.
        """
        # Delete existing taxonomy
        await db.exec(
            delete(TaxonomyNode).where(TaxonomyNode.project_id == project_id)
        )
        await db.flush()

        # Phase 1: create all nodes without parent_id, indexed by full_path
        node_map: dict[str, TaxonomyNode] = {}
        for node_data in flat_nodes:
            node = TaxonomyNode(
                project_id=project_id,
                name=node_data["name"],
                level=node_data.get("level", 1),
                full_path=node_data["full_path"],
                parent_id=None,  # resolved in phase 2
            )
            db.add(node)
            node_map[node_data["full_path"]] = node

        await db.flush()

        # Phase 2: set parent_id pointers
        for node_data in flat_nodes:
            parent_path = node_data.get("parent")
            if parent_path and parent_path in node_map:
                child = node_map[node_data["full_path"]]
                child.parent_id = node_map[parent_path].id
                db.add(child)

        await db.commit()

        # Refetch to return with relationships loaded
        result = await db.exec(
            select(TaxonomyNode)
            .where(TaxonomyNode.project_id == project_id)
            .order_by(TaxonomyNode.id)
        )
        return list(result.all())

    @staticmethod
    async def get_taxonomy_flat(
        db: AsyncSession, project_id: int
    ) -> list[dict]:
        """Return the taxonomy as a flat list of {name, level, full_path, parent} dicts."""
        result = await db.exec(
            select(TaxonomyNode)
            .where(TaxonomyNode.project_id == project_id)
            .order_by(TaxonomyNode.level, TaxonomyNode.full_path)
        )
        nodes = result.all()
        node_map = {n.id: n for n in nodes}
        return [
            {
                "name": n.name,
                "level": n.level,
                "full_path": n.full_path,
                "parent": node_map[n.parent_id].full_path if n.parent_id and n.parent_id in node_map else None,
            }
            for n in nodes
        ]

    @staticmethod
    async def get_taxonomy_nodes(
        db: AsyncSession, project_id: int
    ) -> list[TaxonomyNode]:
        """Return TaxonomyNode objects for a project."""
        result = await db.exec(
            select(TaxonomyNode)
            .where(TaxonomyNode.project_id == project_id)
            .order_by(TaxonomyNode.level, TaxonomyNode.full_path)
        )
        return list(result.all())
