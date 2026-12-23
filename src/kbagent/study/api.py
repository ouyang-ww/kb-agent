"""挂在 KnowledgeBase 上的薄入口。开关检查在门面里做。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path

from ..errors import KBError
from .service import StudyService


class StudyAPI:
    def __init__(
        self,
        opener: Callable[[], StudyService],
        concepts: Callable[[], object] | None = None,
        items: Callable[[], object] | None = None,
        items_enabled: Callable[[], bool] | None = None,
    ) -> None:
        self._open = opener
        self._concepts = concepts
        self._items = items
        self._items_enabled = items_enabled or (lambda: False)

    def today(
        self,
        on: date | None = None,
        *,
        minutes: int | None = None,
        vacation: bool = False,
    ) -> list[dict]:
        if self._items_enabled() and self._items is not None:
            bank = self._items()
            if bank.has_visible_formal():
                day = on
                if day is None:
                    from .calendar import shanghai_today

                    day = shanghai_today()
                return bank.due(day, minutes=minutes, vacation=vacation)
        return self._open().today(on=on)

    def answer(
        self,
        item_id: str,
        response: str,
        *,
        confidence: int | None = None,
        on: date | None = None,
    ) -> dict:
        llm = None
        if self._items is not None:
            item = self._open().store.get_item(item_id)
            if item is not None and item.get("source_doc_id"):
                # 正式题即使关掉 study.items 也要做可见性检查，避免按已知 id 漏出处。
                bank = self._items()
                bank.require_visible(item_id)
                if self._items_enabled():
                    llm = bank.grader_client()
        return self._open().answer(
            item_id,
            response,
            confidence=confidence,
            on=on,
            llm=llm,
        )

    def _index(self):
        if self._concepts is None:
            raise KBError("概念抽取还没有接上")
        return self._concepts()

    def _bank(self):
        if not self._items_enabled():
            raise KBError("出题已关闭（study.items=off）")
        if self._items is None:
            raise KBError("正式出题还没有接上")
        return self._items()

    def list_concepts(self) -> list[dict]:
        rows = self._index().list_visible()
        return [_public_concept(row) for row in rows]

    def concept_page(self, key: str) -> dict:
        return self._index().page(key)

    def audit_concepts(self) -> dict:
        report = self._index().audit()
        report["suggestions_detail"] = self._index().visible_suggestions()
        return report

    def merge_concepts(self, left: str, right: str, *, dry_run: bool = False) -> dict:
        return self._index().merge(left, right, dry_run=dry_run)

    def import_outline(self, path: str | Path) -> dict:
        return self._index().import_outline(path)

    def outline_coverage(self, domain: str | None = None) -> dict:
        return self._index().coverage(domain)

    def list_items(self) -> list[dict]:
        return self._bank().list_visible()

    def list_quarantined_items(self) -> list[dict]:
        return self._bank().list_visible(status="quarantined")

    def flag_item(self, item_id: str) -> dict:
        return self._bank().flag(item_id)

    def item_stats(self) -> dict:
        return self._bank().stats()

    def generate_items(self, doc_ids: list[str], *, dry_run: bool = False) -> dict:
        return self._bank().generate_visible(doc_ids, dry_run=dry_run)


def _public_concept(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "domain": row["domain"],
        "definition": row["definition"],
        "aliases": list(row.get("aliases") or []),
        "entity_type": row.get("entity_type") or "Concept",
        "mastery": row.get("mastery"),
        "mentions": [
            {
                "doc_id": item["doc_id"],
                "title": item.get("title") or item["doc_id"],
                "chunk_id": item.get("chunk_id") or "",
                "snippet": item.get("snippet") or "",
            }
            for item in row.get("mentions") or []
        ],
    }
