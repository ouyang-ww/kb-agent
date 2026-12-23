"""S2：掌握度、调度、每日队列、积压休假、可见性与关闭时的命令。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kbagent.cli import app
from kbagent.config import Settings
from kbagent.errors import NotFoundError, StudyDisabledError
from kbagent.kb import KnowledgeBase
from kbagent.study.cards import HARDCODED_CARDS
from kbagent.study.mastery import (
    INITIAL_DIFFICULTY,
    INITIAL_MASTERY,
    calibration_error,
    expected_score,
    overconfidence_rate,
    update_mastery,
)
from kbagent.study.queue import DUE_CAP, build_today, cut_by_time, interleave, pick_backlog
from kbagent.study.scheduler import ReviewState, schedule

from helpers import FakeEmbedder, FakeLLM

DAY = date(2026, 12, 23)
SPAN = "重排是对初检结果再排序的步骤。"
CHUNK = SPAN + "向量检索是用向量找近邻的方法。嵌入是把文本映射为稠密向量的技术。"


def _enable(kb: KnowledgeBase) -> None:
    kb.set_flag("study.concepts", True)
    kb.set_flag("study.items", True)
    kb.set_flag("study.enabled", True)


def _seed(kb: KnowledgeBase) -> None:
    kb.ingest_text(CHUNK, title="重排笔记")
    kb.ingest_text("混合检索是把稀疏检索和向量检索合在一起的方法。", title="混合检索")
    kb.ingest_text("向量检索是用向量找近邻的方法。嵌入是把文本映射为稠密向量的技术。", title="向量")
    kb.flush_derived()
    kb.generate_items()


def _item(item_id: str, concept: str, due: date, *, attempts: int = 1) -> dict:
    return {
        "id": item_id,
        "concept_ids": [concept],
        "next_due": due.isoformat(),
        "attempts_n": attempts,
        "stem": item_id,
        "type": "short",
        "source_label": "笔记",
        "reps": 1,
        "lapses": 0,
    }


def test_elo_correct_raises_and_wrong_lowers_mastery():
    start = INITIAL_MASTERY
    difficulty = INITIAL_DIFFICULTY
    expected = expected_score(start, difficulty)
    assert 0.0 < expected < 1.0
    raised = update_mastery(start, difficulty, 1.0)
    lowered = update_mastery(start, difficulty, 0.0)
    assert raised > start
    assert lowered < start
    assert 0.05 <= lowered <= 0.95
    assert 0.05 <= raised <= 0.95


def test_schedule_correct_and_wrong_change_next_due():
    ok = schedule(ReviewState(), 4, DAY)
    bad = schedule(ReviewState(), 1, DAY)
    assert ok.next_due == DAY + timedelta(days=1)
    assert bad.next_due == DAY + timedelta(days=1)
    later_ok = schedule(
        ReviewState(ease=ok.ease, interval_d=ok.interval_d, reps=ok.reps, lapses=ok.lapses),
        4,
        ok.next_due,
    )
    later_bad = schedule(
        ReviewState(ease=ok.ease, interval_d=ok.interval_d, reps=ok.reps, lapses=ok.lapses),
        1,
        ok.next_due,
    )
    assert later_ok.next_due != later_bad.next_due
    assert later_ok.interval_d == 3
    assert later_bad.interval_d == 1
    assert later_bad.lapses == 1


def test_queue_caps_backlog_interleaves_and_respects_vacation():
    reviews = [
        _item(f"r{index:02d}", f"c{index % 7}", DAY - timedelta(days=index + 1))
        for index in range(45)
    ]
    picked = pick_backlog(reviews, on=DAY, cap=DUE_CAP)
    assert len(picked) == DUE_CAP
    assert {row["id"] for row in picked} != {row["id"] for row in reviews[:DUE_CAP]}
    concepts = {row["concept_ids"][0] for row in picked}
    assert len(concepts) >= 7

    mixed = interleave(
        [_item("a1", "c1", DAY), _item("a2", "c1", DAY), _item("b1", "c2", DAY)],
        [_item("n1", "c3", DAY, attempts=0)],
    )
    concepts_in_row = [row["concept_ids"][0] for row in mixed]
    assert all(
        concepts_in_row[index] != concepts_in_row[index + 1]
        for index in range(len(concepts_in_row) - 1)
    )
    assert len({row["id"] for row in mixed}) == len(mixed)

    timed = cut_by_time(mixed, 120)
    assert len(timed) == 2

    queued = build_today(
        on=DAY,
        reviews=reviews,
        fresh=[_item("fresh", "c9", DAY, attempts=0)],
        budget_seconds=600,
        vacation=True,
    )
    assert len(queued) <= 5
    assert len({row["id"] for row in queued}) == len(queued)


def test_formal_answer_updates_mastery_and_early_retry_does_not(kb):
    _enable(kb)
    _seed(kb)
    due = kb.study.today(on=DAY, minutes=30)
    assert due
    item_id = due[0]["id"]
    stored = kb._open_study().store.get_item(item_id)
    concept_id = stored["concept_ids"][0]
    page_before = kb.study.concept_page(concept_id)
    assert page_before["mastery"] is None
    assert "尚无学习记录" in page_before["page"]

    first = kb.study.answer(item_id, stored["answer"], confidence=3, on=DAY)
    assert first["schedule_updated"] is True
    state = kb._open_study().store.get_learner_state(concept_id)
    assert state is not None
    assert state["mastery"] != INITIAL_MASTERY
    mastery_after = state["mastery"]
    due_after = first["next_due"]

    held = kb.study.answer(item_id, "不对", confidence=1, on=DAY)
    assert held["schedule_updated"] is False
    assert held["next_due"] == due_after
    again = kb._open_study().store.get_learner_state(concept_id)
    assert again["mastery"] == mastery_after
    assert again["attempts_n"] == state["attempts_n"]

    page = kb.study.concept_page(concept_id)
    assert page["mastery"] == mastery_after
    assert page["evidence"]
    assert page["evidence"][0]["item_id"] == item_id
    assert "最近作答" in page["page"]
    kb.close()


def test_wrong_formal_answer_changes_next_due(kb):
    _enable(kb)
    _seed(kb)
    due = kb.study.today(on=DAY, minutes=30)
    item_id = due[0]["id"]
    wrong = kb.study.answer(item_id, "完全不对的答案", on=DAY)
    assert wrong["schedule_updated"] is True
    assert wrong["correct"] < 1
    assert wrong["next_due"] == (DAY + timedelta(days=1)).isoformat()
    assert wrong["lapses"] == 1
    kb.close()


def test_today_without_formal_items_keeps_hardcoded_three(kb):
    kb.set_flag("study.enabled", True)
    due = kb.study.today(on=DAY)
    assert [row["id"] for row in due] == [card.id for card in HARDCODED_CARDS]
    kb.close()


def test_daily_queue_uses_formal_items_and_hides_invisible(kb):
    _enable(kb)
    _seed(kb)
    hidden = kb.ingest_text(
        "隐藏概念是默认队列不该出现的定义。向量检索是用向量找近邻的方法。",
        title="隐藏",
    )
    kb.ingest_text(
        "排除概念是明确不进入学习的一段定义。嵌入是把文本映射为稠密向量的技术。",
        title="排除学习",
        metadata={"exclude_from_learning": True},
    )
    kb.flush_derived()
    kb.generate_items()
    kb.hide_document(hidden)
    kb.flush_derived()
    due = kb.study.today(on=DAY, minutes=30)
    blob = json.dumps(due, ensure_ascii=False)
    assert due
    assert len({row["id"] for row in due}) == len(due)
    assert "隐藏概念" not in blob
    assert "排除概念" not in blob
    listed = kb.study.list_concepts()
    names = {row["name"] for row in listed}
    assert "隐藏概念" not in names
    kb.close()


def test_hidden_source_is_absent_from_mastery_evidence(kb):
    _enable(kb)
    _seed(kb)
    due = kb.study.today(on=DAY, minutes=30)
    item_id = due[0]["id"]
    stored = kb._open_study().store.get_item(item_id)
    kb.study.answer(item_id, stored["answer"], on=DAY)
    concept_id = stored["concept_ids"][0]
    kb.hide_document(stored["source_doc_id"])
    visible_ids = {row["id"] for row in kb.study.list_concepts()}
    if concept_id not in visible_ids:
        with pytest.raises(NotFoundError):
            kb.study.concept_page(concept_id)
    else:
        page = kb.study.concept_page(concept_id)
        blob = json.dumps(page, ensure_ascii=False)
        assert stored["source_span"] not in blob
        assert all(row.get("item_id") != item_id for row in page.get("evidence") or [])
    kb.close()


def test_stats_include_calibration(kb):
    _enable(kb)
    _seed(kb)
    due = kb.study.today(on=DAY, minutes=30)
    stored = kb._open_study().store.get_item(due[0]["id"])
    kb.study.answer(due[0]["id"], stored["answer"], confidence=3, on=DAY)
    stats = kb.study.item_stats()
    assert stats["calibration_error"] is not None
    assert stats["overconfidence"] is not None
    assert calibration_error([(3, 1.0)]) == 0.0
    assert overconfidence_rate([(3, 0.0), (2, 1.0)]) == 0.5
    kb.close()


def test_study_off_does_not_create_or_read_study_db(kb):
    assert kb.flag("study.enabled") is False
    kb.ingest_text(CHUNK, title="重排")
    kb.search("重排", rewrite=False, rerank=False)
    assert not kb.settings.study_db.exists()
    with pytest.raises(StudyDisabledError):
        kb.study.today()
    with pytest.raises(StudyDisabledError):
        kb.study.item_stats()
    assert not kb.settings.study_db.exists()
    kb.close()


def test_cli_disabled_items_and_stats_hide_paths(tmp_path, monkeypatch):
    settings = Settings(
        storage_dir=tmp_path / "kb",
        embedding_model="unused",
        rerank_enabled=False,
        intent_enabled=False,
        query_rewrite_enabled=False,
        multimodal_enabled=False,
        llm_api_key="test",
        llm_base_url="http://localhost:9999/v1",
        llm_model="fake-model",
    )
    kb = KnowledgeBase(settings, embedder=FakeEmbedder(), llm=FakeLLM())
    monkeypatch.setattr("kbagent.cli._kb", lambda settings=None: kb)
    runner = CliRunner()
    try:
        for args in (
            ["study", "items"],
            ["study", "items", "review"],
            ["study", "stats"],
        ):
            result = runner.invoke(app, args)
            text = (result.stdout or "") + (result.stderr or "")
            assert result.exit_code == 2, text
            assert "study.enabled" in text
            assert "Traceback" not in text
            assert str(tmp_path) not in text
            assert str(settings.storage_dir) not in text
            assert str(settings.study_db) not in text
        assert not settings.study_db.exists()
    finally:
        kb.close()


def test_vacation_and_minutes_limit_formal_queue(kb):
    _enable(kb)
    _seed(kb)
    store = kb._open_study().store
    items = store.list_formal_items(status="active")
    assert items
    for item in items:
        kb.study.answer(item["id"], item["answer"], on=DAY)
    later = DAY + timedelta(days=1)
    full = kb.study.today(on=later, minutes=30)
    limited = kb.study.today(on=later, minutes=1)
    vacation = kb.study.today(on=later, minutes=30, vacation=True)
    assert len(limited) <= 1
    assert len(vacation) <= 5
    if full:
        assert len(vacation) <= len(full)
    kb.close()
