"""Request/response models for GET /papers, GET /papers/{id}, DELETE /papers/{id}."""

import uuid
from datetime import datetime

from pydantic import BaseModel


class PaperListItem(BaseModel):
    id: uuid.UUID
    title: str
    authors: list[str]
    year: int | None
    venue: str | None
    ingestion_status: str
    collection_id: uuid.UUID | None
    created_at: datetime
    # Latest ExtractionJob for this paper, if any — lets the papers list show
    # which pipeline stage a "processing" paper is actually in (and why a
    # "failed" one failed) without a second per-paper request. None only for
    # papers that predate ExtractionJob or somehow have no job row.
    job_status: str | None = None
    job_error: str | None = None
    job_started_at: datetime | None = None


class PaperEntity(BaseModel):
    """A Neo4j node connected to this paper — Method/Dataset/Claim/etc.
    Always empty today: EXTRACT-004 (graph writer) hasn't landed, so no
    paper has been written into the graph yet. Shape is ready for FE-002."""

    id: str  # Neo4j elementId
    type: str  # node label: Method, Dataset, Claim, ...
    name: str  # canonical_name / name / text, whichever the node has


class PaperRelationship(BaseModel):
    type: str  # USES_METHOD, EXTENDS, INTRODUCES, ...
    source: str  # paper_id or a connected entity's Neo4j elementId
    target: str
    properties: dict


class PaperDetail(PaperListItem):
    abstract: str | None
    doi: str | None
    arxiv_id: str | None
    sections: dict | None
    entities: list[PaperEntity]
    relationships: list[PaperRelationship]


class PaperUpdate(BaseModel):
    """PATCH /papers/{id} (POLISH-005's "assigning papers to a collection"
    acceptance criterion) — collection_id only field today; explicit
    `has_collection_id` sentinel isn't needed since `null` unambiguously
    means "unassign" here (there's nothing else `collection_id` could mean
    once sent at all)."""

    collection_id: uuid.UUID | None = None
