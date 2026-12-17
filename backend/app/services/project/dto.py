from pydantic import BaseModel, Field
from typing import List, Optional, Dict, Any

class MemberUpdateDTO(BaseModel):
    annotators: Optional[List[Any]] = None
    owner_id: Optional[int] = None
    owner_username: Optional[str] = None

class TaxonomyUpdateDTO(BaseModel):
    taxonomy: Optional[List[Any]] = None

class ItemUpdateDTO(BaseModel):
    item_ids: Optional[List[str]] = None

class ProjectUpdateRequest(BaseModel):
    name: Optional[str] = None
    verification_mode: Optional[bool] = None
    verifiers_per_item: Optional[int] = None
    membership: Optional[MemberUpdateDTO] = None
    taxonomy: Optional[TaxonomyUpdateDTO] = None
    items: Optional[ItemUpdateDTO] = None

    @classmethod
    def from_payload(cls, payload: Dict[str, Any]) -> "ProjectUpdateRequest":
        return cls(
            name=payload.get("name"),
            verification_mode=payload.get("verification_mode"),
            verifiers_per_item=payload.get("verifiers_per_item"),
            membership=MemberUpdateDTO(
                annotators=payload.get("annotators"),
                owner_id=payload.get("owner_id"),
                owner_username=payload.get("owner_username"),
            ),
            taxonomy=TaxonomyUpdateDTO(taxonomy=payload.get("taxonomy")),
            items=ItemUpdateDTO(item_ids=payload.get("item_ids")),
        )
