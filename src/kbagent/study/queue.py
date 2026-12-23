"""每日队列：到期上限、新概念、交错、时间预算、积压与休假。

规则来自 mvp-l1-to-l3 §9。没有到期复习时仍允许新概念进入，否则第一天无法开始。
每题按 60 秒估计，时间预算用完即停，剩下的题保持原到期日。
"""

from __future__ import annotations

from datetime import date

DUE_CAP = 20
BACKLOG_FACTOR = 2
VACATION_CAP = 5
NEW_ITEMS_PER_CONCEPT = 2
SECONDS_PER_ITEM = 60
PREREQ_MASTERY = 0.5
INITIAL_MASTERY = 0.3


def build_today(
    *,
    on: date,
    reviews: list[dict],
    fresh: list[dict],
    budget_seconds: int = 600,
    vacation: bool = False,
    due_cap: int = DUE_CAP,
) -> list[dict]:
    """reviews / fresh 都是已通过可见性检查的题目。同一题只出现一次。"""
    due = _unique(reviews)
    newcomers = _unique(fresh)
    if len(due) > due_cap * BACKLOG_FACTOR:
        due = pick_backlog(due, on=on, cap=due_cap)
    else:
        due = sorted(due, key=lambda item: (_overdue_days(item, on), item.get("id") or ""), reverse=True)
        due = due[:due_cap]
    mixed = interleave(due, newcomers, max_same_concept_in_row=1)
    capped = cut_by_time(mixed, budget_seconds)
    if vacation:
        return capped[:VACATION_CAP]
    return capped


def pick_backlog(items: list[dict], *, on: date, cap: int = DUE_CAP) -> list[dict]:
    """积压超过两倍上限时，先逾期最久，再补还没覆盖到的概念。"""
    ordered = sorted(
        items,
        key=lambda item: (_overdue_days(item, on), item.get("id") or ""),
        reverse=True,
    )
    picked: list[dict] = []
    seen_concepts: set[str] = set()
    leftover: list[dict] = []
    for item in ordered:
        concepts = _concept_ids(item)
        if concepts and not (concepts & seen_concepts):
            picked.append(item)
            seen_concepts.update(concepts)
        else:
            leftover.append(item)
        if len(picked) >= cap:
            return picked[:cap]
    for item in leftover:
        if len(picked) >= cap:
            break
        picked.append(item)
    return picked[:cap]


def interleave(
    due: list[dict],
    fresh: list[dict],
    *,
    max_same_concept_in_row: int = 1,
) -> list[dict]:
    """到期题在前，新题穿插进去。同一概念连续不超过上限。"""
    pending_due = list(due)
    pending_fresh = list(fresh)
    merged: list[dict] = []
    take_fresh = False
    while pending_due or pending_fresh:
        source = pending_fresh if (take_fresh and pending_fresh) or not pending_due else pending_due
        other = pending_due if source is pending_fresh else pending_fresh
        chosen = _take_fitting(source, merged, max_same_concept_in_row)
        if chosen is None:
            chosen = _take_fitting(other, merged, max_same_concept_in_row)
        if chosen is None:
            chosen = source.pop(0) if source else other.pop(0)
        merged.append(chosen)
        take_fresh = not take_fresh
    return merged


def cut_by_time(items: list[dict], budget_seconds: int) -> list[dict]:
    if budget_seconds <= 0:
        return []
    limit = max(1, int(budget_seconds) // SECONDS_PER_ITEM) if items else 0
    if int(budget_seconds) < SECONDS_PER_ITEM and items:
        limit = 1
    return items[:limit]


def prereq_ready(prereq_ids: list[str], mastery_by_concept: dict[str, float | None]) -> bool:
    """前置概念 mastery < 0.5 则不推。没有记录时按初始 0.3。"""
    for concept_id in prereq_ids:
        value = mastery_by_concept.get(concept_id)
        mastery = INITIAL_MASTERY if value is None else float(value)
        if mastery < PREREQ_MASTERY:
            return False
    return True


def _unique(items: list[dict]) -> list[dict]:
    seen: set[str] = set()
    found: list[dict] = []
    for item in items:
        key = str(item.get("id") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        found.append(item)
    return found


def _concept_ids(item: dict) -> set[str]:
    return {str(value) for value in (item.get("concept_ids") or []) if str(value)}


def _primary_concept(item: dict) -> str:
    ids = [str(value) for value in (item.get("concept_ids") or []) if str(value)]
    return ids[0] if ids else str(item.get("id") or "")


def _overdue_days(item: dict, on: date) -> int:
    raw = str(item.get("next_due") or "")
    try:
        due = date.fromisoformat(raw)
    except ValueError:
        return 0
    return max(0, (on - due).days)


def _take_fitting(pool: list[dict], merged: list[dict], max_same: int) -> dict | None:
    if not pool:
        return None
    if not merged or max_same < 1:
        return pool.pop(0)
    last = _primary_concept(merged[-1])
    streak = 0
    for item in reversed(merged):
        if _primary_concept(item) != last:
            break
        streak += 1
    for index, item in enumerate(pool):
        if streak < max_same or _primary_concept(item) != last:
            return pool.pop(index)
    return None
