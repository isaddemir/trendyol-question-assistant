from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from .models import FutureProductAlias, FutureProductPlan, RestockDurationUnit
from .question_understanding import alias_key_in_text, search_key, verified_alias_key
from .restock_plans import duration_days, utc_value


@dataclass(frozen=True)
class FuturePlanMatch:
    plan: FutureProductPlan | None
    ambiguous: bool = False
    matched_plan_ids: tuple[int, ...] = ()


def remaining_days(plan: FutureProductPlan, now: datetime | None = None) -> int:
    current = utc_value(now or datetime.now(timezone.utc))
    seconds = max(0.0, (utc_value(plan.expires_at) - current).total_seconds())
    return int(math.ceil(seconds / 86_400.0))


def remaining_value(plan: FutureProductPlan, now: datetime | None = None) -> int:
    days = remaining_days(plan, now)
    if plan.duration_unit == RestockDurationUnit.WEEK.value:
        return int(math.ceil(days / 7.0))
    return days


def remaining_label(plan: FutureProductPlan, now: datetime | None = None) -> str:
    value = remaining_value(plan, now)
    if value <= 0:
        return "Süresi doldu"
    unit = "hafta" if plan.duration_unit == RestockDurationUnit.WEEK.value else "gün"
    return f"{value} {unit} kaldı"


def active_now(plan: FutureProductPlan, now: datetime | None = None) -> bool:
    current = utc_value(now or datetime.now(timezone.utc))
    return bool(
        plan.active
        and utc_value(plan.starts_at) <= current
        and utc_value(plan.expires_at) > current
    )


def status_for(plan: FutureProductPlan, now: datetime | None = None) -> str:
    current = utc_value(now or datetime.now(timezone.utc))
    if utc_value(plan.expires_at) <= current:
        return "EXPIRED"
    if not plan.active:
        return "INACTIVE"
    if utc_value(plan.starts_at) > current:
        return "SCHEDULED"
    if remaining_days(plan, current) <= 7:
        return "EXPIRING"
    return "ACTIVE"


def expiry_from(now: datetime, value: int, unit: str) -> datetime:
    return utc_value(now) + timedelta(days=duration_days(value, unit))


def canonical_aliases(display_name: str, aliases: list[str]) -> list[tuple[str, str]]:
    """Validate and deduplicate aliases while always remembering the full name."""
    values: dict[str, str] = {}
    for raw in [display_name, *aliases]:
        alias, normalized = verified_alias_key(raw)
        values.setdefault(normalized, alias)
    return [(alias, normalized) for normalized, alias in values.items()]


def match_future_plan(
    db: Session,
    text: str,
    now: datetime | None = None,
) -> FuturePlanMatch:
    """Match only complete, user-approved aliases; ties always remain manual."""
    current = utc_value(now or datetime.now(timezone.utc))
    search_text = search_key(text)
    aliases = list(
        db.scalars(
            select(FutureProductAlias)
            .join(FutureProductPlan, FutureProductPlan.id == FutureProductAlias.plan_id)
            .options(selectinload(FutureProductAlias.plan).selectinload(FutureProductPlan.aliases))
            .where(
                FutureProductPlan.active.is_(True),
                FutureProductPlan.starts_at <= current,
                FutureProductPlan.expires_at > current,
            )
        ).unique()
    )
    matched = {
        alias.plan_id: alias.plan
        for alias in aliases
        if alias_key_in_text(alias.normalized_alias, search_text)
    }
    ids = tuple(sorted(matched))
    if len(ids) != 1:
        return FuturePlanMatch(None, ambiguous=len(ids) > 1, matched_plan_ids=ids)
    return FuturePlanMatch(matched[ids[0]], matched_plan_ids=ids)


def future_restock_answer(plan: FutureProductPlan) -> str:
    value = remaining_value(plan)
    unit = "hafta" if plan.duration_unit == RestockDurationUnit.WEEK.value else "gün"
    return (
        f"Merhaba, planlamamıza göre bahsettiğiniz {plan.display_name[:180]} ürünü "
        f"önümüzdeki {value} {unit} içinde stoklara eklenecektir. "
        "İlginiz için teşekkür ederiz."
    )


def filters_for_status(status: str | None, now: datetime | None = None):
    current = utc_value(now or datetime.now(timezone.utc))
    if status == "ACTIVE":
        return (
            FutureProductPlan.active.is_(True),
            FutureProductPlan.starts_at <= current,
            FutureProductPlan.expires_at > current,
        )
    if status == "EXPIRING":
        return (
            FutureProductPlan.active.is_(True),
            FutureProductPlan.starts_at <= current,
            FutureProductPlan.expires_at > current,
            FutureProductPlan.expires_at <= current + timedelta(days=7),
        )
    if status == "EXPIRED":
        return (FutureProductPlan.expires_at <= current,)
    if status == "INACTIVE":
        return (FutureProductPlan.active.is_(False), FutureProductPlan.expires_at > current)
    if status == "SCHEDULED":
        return (FutureProductPlan.active.is_(True), FutureProductPlan.starts_at > current)
    return ()


def search_filter(search: str):
    key = search_key(search)
    return or_(
        FutureProductPlan.normalized_name.contains(key),
        FutureProductPlan.aliases.any(FutureProductAlias.normalized_alias.contains(key)),
    )
