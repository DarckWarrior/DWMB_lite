from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


ApplyMode = Literal["fill_empty", "overwrite", "replace"]


# ---------- Категории ----------


class CategoryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    section: str
    template: str
    slug: str | None = None
    description: str | None = None


class CategoryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    section: str | None = None
    template: str | None = None
    description: str | None = None


class CategoryRead(ORMModel):
    id: int
    slug: str
    name: str
    section: str
    template: str
    description: str | None = None
    is_system: bool
    entity_count: int = 0
    created_at: datetime


# ---------- Сущности ----------


class TitleInput(BaseModel):
    title: str = Field(min_length=1, max_length=1000)
    language_code: str | None = Field(default=None, max_length=16)
    title_type: str = "alternative"
    is_primary: bool = False

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Название не может быть пустым")
        return value


class ExternalIdInput(BaseModel):
    provider: str = Field(min_length=1, max_length=100)
    external_id: str = Field(min_length=1, max_length=300)
    url: str | None = None


class EntityCreate(BaseModel):
    category_id: int | None = None
    category: str | None = Field(default=None, description="slug категории")
    title: str = Field(min_length=1, max_length=1000)
    description: str | None = None
    year: int | None = Field(default=None, ge=0, le=3000)
    end_year: int | None = Field(default=None, ge=0, le=3000)
    poster_url: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
    titles: list[TitleInput] = Field(default_factory=list)
    external_ids: list[ExternalIdInput] = Field(default_factory=list)
    force: bool = False

    @model_validator(mode="after")
    def _check_category(self) -> EntityCreate:
        if self.category_id is None and not self.category:
            raise ValueError("Нужно указать category_id или category (slug)")
        self.title = self.title.strip()
        return self


class EntityUpdate(BaseModel):
    category_id: int | None = None
    category: str | None = None
    title: str | None = Field(default=None, min_length=1, max_length=1000)
    description: str | None = None
    year: int | None = Field(default=None, ge=0, le=3000)
    end_year: int | None = Field(default=None, ge=0, le=3000)
    poster_url: str | None = None
    meta: dict[str, Any] | None = None
    titles: list[TitleInput] | None = None
    external_ids: list[ExternalIdInput] | None = None


class EntityMini(BaseModel):
    id: int
    title: str
    category_id: int
    category_name: str
    category_slug: str
    template: str
    section: str
    year: int | None = None
    poster_path: str | None = None
    poster_remote_url: str | None = None
    rating: int | None = None


class EntitySummary(EntityMini):
    end_year: int | None = None
    description: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class TitleRead(ORMModel):
    id: int
    title: str
    language_code: str | None = None
    title_type: str
    is_primary: bool


class ExternalIdRead(ORMModel):
    id: int
    provider: str
    external_id: str
    url: str | None = None


class MediaAssetRead(ORMModel):
    id: int
    role: str
    path: str
    thumbnail_path: str | None = None
    mime_type: str
    width: int | None = None
    height: int | None = None
    sha256: str
    source_url: str | None = None
    provider: str | None = None

    @property
    def file_url(self) -> str:
        return f"/media/{self.path}"

    @property
    def thumb_url(self) -> str:
        return f"/media/{self.thumbnail_path or self.path}"


class ReviewRead(ORMModel):
    id: int
    entity_id: int
    source: str
    external_id: str | None = None
    author: str | None = None
    title: str | None = None
    body: str
    normalized_score: float | None = None
    original_score: str | None = None
    url: str | None = None
    is_spoiler: bool
    published_at: datetime | None = None
    created_at: datetime


class ReviewCreate(BaseModel):
    source: str = "local"
    external_id: str | None = None
    author: str | None = Field(default=None, max_length=300)
    title: str | None = Field(default=None, max_length=500)
    body: str = Field(min_length=1)
    normalized_score: float | None = Field(default=None, ge=1, le=10)
    original_score: str | None = None
    url: str | None = None
    is_spoiler: bool = False
    published_at: datetime | None = None


class RatingSet(BaseModel):
    score: int = Field(ge=1, le=10)


class RatingRead(ORMModel):
    entity_id: int
    score: int
    created_at: datetime
    updated_at: datetime


class RelationCreate(BaseModel):
    relation_type: str
    to_entity_id: int
    position: int | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class RelationUpdate(BaseModel):
    position: int | None = None
    attributes: dict[str, Any] | None = None


class CompositionOrderUpdate(BaseModel):
    """Новый порядок просмотра состава коллекции (список ID связей contains)."""

    relation_ids: list[int] = Field(min_length=1, max_length=1000)


class RelationTypeCreate(BaseModel):
    code: str | None = Field(default=None, max_length=64)
    forward_label: str = Field(min_length=1, max_length=200)
    reverse_label: str = Field(min_length=1, max_length=200)
    hierarchical: bool = False
    allowed_from: list[str] | None = None
    allowed_to: list[str] | None = None
    allowed_pairs: list[list[str]] | None = None
    description: str | None = None
    sort_order: int = 100


class RelationTypeUpdate(BaseModel):
    code: str | None = Field(default=None, max_length=64)
    forward_label: str | None = Field(default=None, min_length=1, max_length=200)
    reverse_label: str | None = Field(default=None, min_length=1, max_length=200)
    hierarchical: bool | None = None
    allowed_from: list[str] | None = None
    allowed_to: list[str] | None = None
    allowed_pairs: list[list[str]] | None = None
    description: str | None = None
    sort_order: int | None = None


class RelationTypeRead(ORMModel):
    id: int
    code: str
    forward_label: str
    reverse_label: str
    hierarchical: bool
    allowed_from: list[str] | None = None
    allowed_to: list[str] | None = None
    allowed_pairs: list[list[str]] | None = None
    description: str | None = None
    is_system: bool
    sort_order: int
    relations_count: int = 0
    created_at: datetime
    updated_at: datetime


class RelationRead(BaseModel):
    id: int
    relation_type: str
    label: str
    direction: Literal["out", "in"]
    position: int | None = None
    watch_position: int | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    entity: EntityMini


class MembershipRead(BaseModel):
    list_id: int
    name: str
    slug: str
    system_code: str | None = None
    is_system: bool
    dated_at: date
    label: str


class EntityDetail(BaseModel):
    id: int
    title: str
    description: str | None = None
    year: int | None = None
    end_year: int | None = None
    poster_url: str | None = None
    poster_path: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
    category: CategoryRead
    category_id: int
    template: str
    section: str
    rating: int | None = None
    titles: list[TitleRead] = Field(default_factory=list)
    external_ids: list[ExternalIdRead] = Field(default_factory=list)
    media: list[MediaAssetRead] = Field(default_factory=list)
    reviews: list[ReviewRead] = Field(default_factory=list)
    memberships: list[MembershipRead] = Field(default_factory=list)
    relations: list[RelationRead] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


# ---------- Списки ----------


class ListCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    slug: str | None = None


class ListUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None


class ListRead(ORMModel):
    id: int
    name: str
    slug: str
    description: str | None = None
    is_system: bool
    is_auto: bool = False
    system_code: str | None = None
    entity_count: int = 0
    created_at: datetime
    updated_at: datetime


class ListItemAdd(BaseModel):
    entity_id: int
    dated_at: date | None = None


class ListItemBulkAdd(BaseModel):
    entity_ids: list[int] = Field(min_length=1, max_length=1000)
    dated_at: date | None = None


class ListItemUpdate(BaseModel):
    dated_at: date | None = None
    to_download: bool | None = None
    downloaded: bool | None = None


class ListItemRead(BaseModel):
    list_id: int
    entity_id: int
    dated_at: date
    to_download: bool = False
    downloaded: bool = False
    created_at: datetime
    entity: EntityMini


class ListDetail(ListRead):
    filtered_count: int = 0
    items: list[ListItemRead] = Field(default_factory=list)


# ---------- Поиск и дедупликация ----------


class SearchResponse(BaseModel):
    items: list[EntitySummary]
    total: int
    page: int
    per_page: int
    pages: int


class DedupRequest(BaseModel):
    title: str = Field(min_length=1)
    category_id: int | None = None
    category: str | None = None
    year: int | None = None
    titles: list[str] = Field(default_factory=list)
    external_ids: list[ExternalIdInput] = Field(default_factory=list)
    exclude_id: int | None = None


class DuplicateCandidate(BaseModel):
    entity: EntityMini
    score: float
    reasons: list[str] = Field(default_factory=list)


class DedupResponse(BaseModel):
    candidates: list[DuplicateCandidate]


class MergeRequest(BaseModel):
    source_id: int
    target_id: int


class MergeResponse(BaseModel):
    source_id: int
    target_id: int
    moved: dict[str, int]


# ---------- Статистика ----------


class CategoryCount(BaseModel):
    category_id: int
    slug: str = ""
    name: str
    section: str
    template: str
    count: int


class SectionCount(BaseModel):
    section: str
    label: str
    count: int


class ListStatsItem(BaseModel):
    list_id: int
    name: str
    system_code: str | None = None
    count: int


class NamedCount(BaseModel):
    name: str
    count: int


class YearCount(BaseModel):
    year: int
    count: int


class RatingStats(BaseModel):
    rated_count: int
    average: float | None = None
    distribution: dict[int, int] = Field(default_factory=dict)


class IncompleteEntityStat(BaseModel):
    code: str
    label: str
    description: str | None = None
    count: int
    list_id: int | None = None
    list_slug: str
    search_url: str


class StatsResponse(BaseModel):
    total_entities: int
    total_lists: int
    total_reviews: int
    by_category: list[CategoryCount]
    by_section: list[SectionCount]
    by_list: list[ListStatsItem]
    rating: RatingStats
    top_genres: list[NamedCount]
    by_year: list[YearCount]
    recent: list[EntityMini]
    incomplete: list[IncompleteEntityStat] = Field(default_factory=list)


# ---------- Задания, провайдеры и импорт ----------


class JobRead(ORMModel):
    id: int
    type: str
    status: str
    payload: dict[str, Any]
    result: dict[str, Any] | None = None
    error: str | None = None
    idempotency_key: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime


class ProviderCandidate(BaseModel):
    provider: str
    external_id: str
    title: str
    subtitle: str | None = None
    year: int | None = None
    image_url: str | None = None
    source_url: str | None = None
    template: str | None = None
    score: float | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class ProviderSearchRequest(BaseModel):
    query: str = Field(min_length=1)
    template: str | None = None
    category_id: int | None = None
    category: str | None = None
    provider: str | None = None
    limit: int = Field(default=10, ge=1, le=50)


class ProviderSearchResponse(BaseModel):
    query: str
    candidates: list[ProviderCandidate]
    errors: list[str] = Field(default_factory=list)


class RescanCandidate(ProviderCandidate):
    existing_entity_id: int | None = None
    existing_entity_title: str | None = None
    match_status: Literal["new", "current", "conflict"] = "new"
    match_score: float | None = None
    recommended: bool = False


class RescanSearchRequest(BaseModel):
    query: str | None = None
    reference: str | None = None
    provider: str | None = None
    category_id: int | None = None
    category: str | None = None
    template: str | None = None
    limit: int = Field(default=10, ge=1, le=50)


class RescanSearchResponse(BaseModel):
    entity_id: int
    query: str
    candidates: list[RescanCandidate]
    errors: list[str] = Field(default_factory=list)


class CoverCandidate(BaseModel):
    provider: str
    external_id: str
    image_url: str
    title: str | None = None
    subtitle: str | None = None
    width: int | None = None
    height: int | None = None
    language: str | None = None
    kind: str = "poster"
    source: str = ""
    template: str | None = None
    score: float | None = None
    current: bool = False
    recommended: bool = False


class CoverSearchRequest(BaseModel):
    provider: str | None = None
    external_id: str | None = None
    template: str | None = None
    limit: int = Field(default=50, ge=1, le=100)


class CoverSearchResponse(BaseModel):
    entity_id: int
    template: str
    candidates: list[CoverCandidate] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class CoverApplyRequest(BaseModel):
    provider: str = Field(min_length=1)
    external_id: str = Field(min_length=1)
    image_url: str = Field(min_length=1)
    template: str | None = None


class CoverApplyResponse(BaseModel):
    entity: EntityDetail
    media: MediaAssetRead
    provider: str


class CollectionCandidate(BaseModel):
    provider: str = "tmdb"
    external_id: str
    title: str
    subtitle: str | None = None
    image_url: str | None = None
    source_url: str | None = None
    description: str | None = None
    template: str = "franchise"
    score: float | None = None
    match_score: float | None = None
    existing_entity_id: int | None = None
    existing_entity_title: str | None = None
    in_collection: bool = False
    recommended: bool = False


class CollectionSearchRequest(BaseModel):
    query: str | None = None
    limit: int = Field(default=10, ge=1, le=50)


class CollectionSearchResponse(BaseModel):
    entity_id: int
    query: str
    candidates: list[CollectionCandidate] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class CollectionApplyRequest(BaseModel):
    provider: str = "tmdb"
    external_id: str = Field(min_length=1)
    download_media: bool = True


class CollectionApplyResponse(BaseModel):
    entity: EntityDetail
    collection: EntityDetail
    report: dict[str, Any]


class CollectionCheckRequest(BaseModel):
    limit: int = Field(default=25, ge=1, le=200)
    retry_failed: bool = False


class ProviderApplyRequest(BaseModel):
    provider: str
    external_id: str
    entity_id: int | None = None
    category_id: int | None = None
    category: str | None = None
    template: str | None = None
    mode: ApplyMode = "fill_empty"
    download_media: bool = True


class EnrichmentApplyResponse(BaseModel):
    entity: EntityDetail
    report: dict[str, Any]


class EnrichmentBatchRequest(BaseModel):
    items: list[dict[str, Any]] = Field(min_length=1, max_length=200)
    mode: ApplyMode = "fill_empty"
    download_media: bool = True


class ResolveImportRequest(BaseModel):
    items: list[dict[str, Any]] = Field(min_length=1, max_length=100)
    provider: str | None = None


class ImportBatchRequest(BaseModel):
    items: list[dict[str, Any]] = Field(min_length=1, max_length=100)
    mode: ApplyMode = "fill_empty"
    download_media: bool = True
    dry_run: bool = False


class LoadEpisodesRequest(BaseModel):
    entity_id: int
    season_numbers: list[int] | None = Field(default=None, max_length=50)
    download_media: bool = False


class PosterReloadRequest(BaseModel):
    limit: int = Field(default=100, ge=1, le=1000)


class RefreshMissingRequest(BaseModel):
    scope: Literal["posters", "relations", "tags"] = "posters"
    limit: int = Field(default=25, ge=1, le=200)
    retry_failed: bool = False


class JobEnqueueResponse(JobRead):
    created: bool = True
