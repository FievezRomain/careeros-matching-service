import re
from datetime import timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from careeros_matching.domain.scoring import (
    Contract,
    Key,
    MatchResult,
    OpportunityVersion,
    ProfileSnapshot,
    normalize_key,
)

RECENT = timedelta(days=30)
MATCHER_VERSION = "baseline-v1"
Decision = Literal["active", "unassessed", "inactive"]
Reason = Literal[
    "qualified",
    "paused",
    "ignored",
    "expired",
    "applied",
    "not_recent",
    "excluded",
    "criteria_mismatch",
    "criteria_unknown",
    "hybrid_cadence_mismatch",
    "hard_conflict",
    "insufficient_evidence",
    "external_to_verify",
    "below_threshold",
]


CadenceUnit = Literal["remote_days_per_week", "onsite_days_per_month"]
CadenceFit = Literal["matches", "differs", "unknown"]
DirectionAlignment = Literal["evidenced", "unknown"]


class Cadence(Contract):
    unit: CadenceUnit
    days: int = Field(strict=True, ge=0, le=31)

    @model_validator(mode="after")
    def limit_weekly_days(self) -> Cadence:
        if self.unit == "remote_days_per_week" and self.days > 7:
            raise ValueError("weekly remote cadence cannot exceed seven days")
        return self


class CadencePreference(Cadence):
    strength: Literal["preferred", "required"]


class CadenceEvidence(Cadence):
    statement: str = Field(min_length=1, max_length=200)


class Criteria(Contract):
    criteria_version_id: UUID
    threshold: int = Field(strict=True, ge=0, le=100)
    active: bool = True
    target_roles: tuple[Key, ...] = Field(default=(), max_length=20)
    direction_role_families: tuple[Key, ...] = Field(
        default=(), max_length=10, exclude_if=lambda value: not value
    )
    locations: tuple[Key, ...] = Field(default=(), max_length=20)
    remote_policy: Literal["any", "remote", "hybrid", "onsite"] = "any"
    contract_types: tuple[Key, ...] = Field(default=(), max_length=20)
    exclusions: tuple[Key, ...] = Field(default=(), max_length=30)
    hybrid_cadence: CadencePreference | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def cadence_requires_hybrid(self) -> Criteria:
        if self.hybrid_cadence is not None and self.remote_policy != "hybrid":
            raise ValueError("hybridCadence requires the hybrid work preference")
        return self


class Job(Contract):
    group_id: UUID
    opportunity: OpportunityVersion
    title: str = Field(min_length=1, max_length=200)
    status: Literal["active", "saved", "ignored", "expired", "applied"]
    employer: Key | None = None
    location: Key | None = None
    work_mode: Literal["remote", "hybrid", "onsite"] | None = None
    contract_type: Key | None = None
    hybrid_cadences: tuple[CadenceEvidence, ...] = Field(
        default=(), max_length=2, exclude_if=lambda value: not value
    )


class ProfileProjection(Contract):
    revision: int
    observed_at: AwareDatetime
    profile: ProfileSnapshot
    criteria: Criteria


class JobProjection(Contract):
    revision: int
    observed_at: AwareDatetime
    job: Job
    source_digest: str | None = None
    correction_id: UUID | None = None
    correction_revision: int = 0


class Recommendation(Contract):
    recommendation_id: UUID
    evaluation_id: UUID
    group_id: UUID
    criteria_version_id: UUID
    correction_id: UUID | None
    title: str
    employer: str | None
    state: Decision
    reason: Reason
    updated_at: AwareDatetime
    match: MatchResult
    hybrid_cadence_fit: CadenceFit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    direction_alignment: DirectionAlignment | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def direction_alignment(criteria: Criteria, title: str) -> DirectionAlignment | None:
    if not criteria.direction_role_families:
        return None
    title_words = set(re.findall(r"[^\W_]+(?:[+#]+)?", normalize_key(title)))
    for role in criteria.direction_role_families:
        terms = set(re.findall(r"[^\W_]+(?:[+#]+)?", normalize_key(role)))
        if terms and terms.issubset(title_words):
            return "evidenced"
    return "unknown"


def cadence_fit(criteria: Criteria, offer: Job) -> CadenceFit | None:
    preference = criteria.hybrid_cadence
    if preference is None:
        return None
    observed = {value.days for value in offer.hybrid_cadences if value.unit == preference.unit}
    if len(observed) != 1:
        return "unknown"
    days = observed.pop()
    matches = (
        days >= preference.days
        if preference.unit == "remote_days_per_week"
        else days <= preference.days
    )
    return "matches" if matches else "differs"


def decision(
    profile: ProfileProjection, job: JobProjection, result: MatchResult
) -> tuple[Decision, Reason]:
    criteria, offer = profile.criteria, job.job
    if offer.status in ("ignored", "expired", "applied"):
        return "inactive", offer.status
    if not criteria.active:
        return "inactive", "paused"
    if profile.observed_at - job.observed_at > RECENT:
        return "inactive", "not_recent"
    title, employer = normalize_key(offer.title), normalize_key(offer.employer or "")
    if any(normalize_key(term) in (title, employer) for term in criteria.exclusions):
        return "inactive", "excluded"
    filters = (
        (criteria.locations, offer.location),
        (criteria.contract_types, offer.contract_type),
        (() if criteria.remote_policy == "any" else (criteria.remote_policy,), offer.work_mode),
    )
    if any(
        allowed
        and value is not None
        and normalize_key(value) not in {normalize_key(term) for term in allowed}
        for allowed, value in filters
    ):
        return "inactive", "criteria_mismatch"
    if offer.opportunity.source_access == "external_to_verify":
        return "unassessed", "external_to_verify"
    if (
        criteria.hybrid_cadence is not None
        and criteria.hybrid_cadence.strength == "required"
        and cadence_fit(criteria, offer) == "differs"
    ):
        return "inactive", "hybrid_cadence_mismatch"
    if any(allowed and value is None for allowed, value in filters):
        return "unassessed", "criteria_unknown"
    if result.hard_conflicts:
        return "inactive", "hard_conflict"
    if result.score is None:
        return "unassessed", "insufficient_evidence"
    if result.score < criteria.threshold:
        return "inactive", "below_threshold"
    return "active", "qualified"
