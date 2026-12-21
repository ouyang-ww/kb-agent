"""S1：正式出题、出处校验、隔离、可见性与判分。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kbagent.cli import app
from kbagent.config import Settings
from kbagent.errors import KBError, NotFoundError, StudyDisabledError
from kbagent.kb import KnowledgeBase
from kbagent.study.calendar import shanghai_today
from kbagent.study.cards import HARDCODED_CARDS
from kbagent.study.extract import resolve_extract_target
from kbagent.study.grade import grade_item
from kbagent.study.items import heuristic_drafts, validate_candidate

from helpers import FakeEmbedder, FakeLLM

DAY = shanghai_today()
NOTES = Path(__file__).resolve().parents[1] / "examples" / "sample_notes"
MARKER = "MARKER_FULLTEXT_SHOULD_NOT_ENTER_ITEM_SPAN_7c21"
SPAN = "重排是对初检结果再排序的步骤。"
CHUNK = SPAN + "向量检索是用向量找近邻的方法。嵌入是把文本映射为稠密向量的技术。"


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _enable(kb: KnowledgeBase) -> None:
    kb.set_flag("study.concepts", True)
    kb.set_flag("study.items", True)
    kb.set_flag("study.enabled", True)


def _seed_notes(kb: KnowledgeBase) -> None:
    kb.ingest_text(CHUNK, title="重排笔记")
    kb.ingest_text("混合检索是把稀疏检索和向量检索合在一起的方法。", title="混合检索")
    kb.flush_derived()


def test_validator_rejects_missing_span_and_unsupported_answer():
    missing = {
        "type": "short",
        "stem": "重排指的是什么？",
        "answer": "对初检结果再排序的步骤",
        "source_span": "",
    }
    assert validate_candidate(missing, CHUNK) == "没有出处"

    invented = {
        "type": "short",
        "stem": "重排指的是什么？",
        "answer": "必须依赖图数据库才能完成",
        "source_span": SPAN,
    }
    assert validate_candidate(invented, CHUNK) == "答案不能由出处推出"

    outside = {
        "type": "short",
        "stem": "重排指的是什么？",
        "answer": "对初检结果再排序的步骤",
        "source_span": "这段话不在切块里",
    }
    assert validate_candidate(outside, CHUNK) == "出处不是该切块的连续原文"

    ok = {
        "type": "short",
        "stem": "重排指的是什么？",
        "answer": "对初检结果再排序的步骤",
        "source_span": SPAN,
        "rubric": ["重排", "再排序"],
    }
    assert validate_candidate(ok, CHUNK) == ""


def test_generator_discards_ungrounded_drafts(kb):
    def bad_drafts(concept, span, chunk_text, others):
        return [
            {
                "type": "short",
                "stem": "这道题没有出处？",
                "answer": concept.get("definition") or "步骤",
                "source_span": "",
                "options": [],
                "rubric": [],
            },
            {
                "type": "short",
                "stem": "这道题答案推不出？",
                "answer": "必须依赖图数据库才能完成检索",
                "source_span": span,
                "options": [],
                "rubric": [],
            },
        ]

    _enable(kb)
    kb._item_generator_override = bad_drafts
    _seed_notes(kb)
    assert kb.study.list_items() == []
    stored = kb._open_study().store.list_formal_items()
    assert stored == []
    kb.close()


def test_formal_items_have_locatable_spans_and_today_switches(kb):
    _enable(kb)
    before = [row["id"] for row in kb.study.today(on=DAY)]
    assert before == [card.id for card in HARDCODED_CARDS]
    _seed_notes(kb)
    items = kb.study.list_items()
    assert items
    chunks = {}
    for item in items:
        assert item["source_span"]
        assert item["source_doc_id"]
        assert item["source_chunk_id"]
        assert len(item["source_span"]) <= 180
        text = chunks.get(item["source_doc_id"])
        if text is None:
            pieces = kb._chunks_for(item["source_doc_id"])
            text = "\n".join(piece["text"] for piece in pieces)
            chunks[item["source_doc_id"]] = text
        assert item["source_span"] in text
        assert validate_candidate(
            {
                "type": item["type"],
                "stem": item["stem"],
                "answer": kb._open_study().store.get_item(item["id"])["answer"],
                "source_span": item["source_span"],
                "options": item.get("options") or [],
            },
            text,
        ) == ""
        assert "answer" not in item
    due = kb.study.today(on=DAY)
    assert due
    assert all(row["id"] not in {card.id for card in HARDCODED_CARDS} for row in due)
    assert all("answer" not in row for row in due)
    assert all("source_span" not in row for row in due)
    kb.close()


def test_flagged_item_is_quarantined_and_hidden_from_default_results(kb):
    _enable(kb)
    _seed_notes(kb)
    items = kb.study.list_items()
    assert items
    target = items[0]["id"]
    flagged = kb.study.flag_item(target)
    assert flagged["status"] == "quarantined"
    listed = [row["id"] for row in kb.study.list_items()]
    assert target not in listed
    due = [row["id"] for row in kb.study.today(on=DAY)]
    assert target not in due
    with pytest.raises(NotFoundError):
        kb.study.answer(target, "随便", on=DAY)
    quarantined = [row["id"] for row in kb.study.list_quarantined_items()]
    assert target in quarantined
    stats = kb.study.item_stats()
    assert stats["flag_rate"] is not None and stats["flag_rate"] > 0
    kb.close()


def test_hidden_private_secret_expired_scope_and_excluded_stay_out(kb):
    _enable(kb)
    kb.ingest_text(CHUNK, title="可见重排")
    hidden = kb.ingest_text("隐藏概念是只写在隐藏笔记里的定义。向量检索是用向量找近邻的方法。", title="隐藏笔记")
    kb.ingest_text("私有概念是只写在私有笔记里的定义。嵌入是把文本映射为稠密向量的技术。", title="私有笔记", scope="private")
    kb.ingest_text("机密概念是只写在机密笔记里的定义。混合检索是把两种检索合在一起的方法。", title="机密笔记", scope="secret")
    kb.ingest_text(
        "过期概念是已经过了有效期的一段定义。重排是对初检结果再排序的步骤。",
        title="过期笔记",
        metadata={"valid_until": "2020-01-01"},
    )
    kb.ingest_text("范围外概念是不在默认允许列表里的定义。向量检索是用向量找近邻的方法。", title="范围外", scope="lab")
    kb.ingest_text(
        "排除概念是明确不进入学习的一段定义。嵌入是把文本映射为稠密向量的技术。",
        title="排除学习",
        metadata={"exclude_from_learning": True},
    )
    kb.flush_derived()
    kb.hide_document(hidden)
    kb.flush_derived()
    listed = kb.study.list_items()
    blob = json.dumps(listed, ensure_ascii=False)
    due = json.dumps(kb.study.today(on=DAY), ensure_ascii=False)
    for banned in ("隐藏概念", "私有概念", "机密概念", "过期概念", "范围外概念", "排除概念"):
        assert banned not in blob
        assert banned not in due
    if listed:
        answered = kb.study.answer(
            listed[0]["id"],
            kb._open_study().store.get_item(listed[0]["id"])["answer"],
            on=DAY,
        )
        answer_blob = json.dumps(answered, ensure_ascii=False)
        for banned in ("隐藏概念", "私有概念", "机密概念", "过期概念", "范围外概念", "排除概念"):
            assert banned not in answer_blob
    kb.close()


def test_study_off_core_paths_do_not_touch_study_db(kb):
    class Boom:
        def __call__(self, *args, **kwargs):
            raise AssertionError("关闭时不应该出题")

    kb._item_generator_override = Boom()
    doc_id = kb.ingest_text(CHUNK, title="重排")
    hits = kb.search("重排", rewrite=False, rerank=False)
    answer = kb.ask("什么是重排？", top_k=3)
    assert hits and hits[0].doc_id == doc_id
    assert answer.sources and answer.sources[0].doc_id == doc_id
    assert not kb.settings.study_db.exists()
    with pytest.raises(StudyDisabledError):
        kb.study.list_items()
    with pytest.raises(StudyDisabledError):
        kb.generate_items()
    assert not kb.settings.study_db.exists()
    kb.close()


def test_enabling_items_does_not_batch_generate_history(kb):
    kb.ingest_text(CHUNK, title="旧笔记")
    kb.ingest_text("向量检索是用向量找近邻的方法。嵌入是把文本映射为稠密向量的技术。", title="向量")
    kb.set_flag("study.enabled", True)
    kb.flush_derived()
    assert kb.study.list_items() == []
    kb.backfill_concepts()
    assert kb.study.list_concepts()
    assert kb.study.list_items() == []
    preview = kb.generate_items(dry_run=True)
    assert preview["applied"] is False
    assert kb.study.list_items() == []
    applied = kb.generate_items(dry_run=False)
    assert applied["applied"] is True
    assert kb.study.list_items()
    kb.set_flag("study.items", False)
    with pytest.raises(KBError):
        kb.study.list_items()
    kept = kb._open_study().store.list_formal_items()
    assert kept
    due = [row["id"] for row in kb.study.today(on=DAY)]
    assert due == [card.id for card in HARDCODED_CARDS]
    kb.set_flag("study.items", True)
    assert kb.study.list_items()
    kb.close()


def test_source_hash_stays_and_full_text_is_not_copied(kb, tmp_path):
    body = CHUNK + "\n\n" + ("这段说明不构成概念。" * 40) + f"\n\n{MARKER}\n"
    path = tmp_path / "vault" / "rerank.md"
    path.parent.mkdir()
    path.write_text(body, encoding="utf-8")
    before = _file_hash(path)
    sample_before = {item.name: _file_hash(item) for item in NOTES.glob("*.md")}
    _enable(kb)
    kb.ingest(path)
    kb.ingest_text("向量检索是用向量找近邻的方法。嵌入是把文本映射为稠密向量的技术。", title="向量")
    kb.flush_derived()
    kb.generate_items()
    assert _file_hash(path) == before
    items = kb.study.list_items()
    assert items
    assert all(item["source_span"] != body for item in items)
    assert all(MARKER not in item["source_span"] for item in items)
    for db in (kb.settings.documents_db, kb.settings.study_db):
        assert MARKER.encode() not in db.read_bytes()
    kb.ingest(NOTES)
    kb.flush_derived()
    assert {item.name: _file_hash(item) for item in NOTES.glob("*.md")} == sample_before
    kb.close()


def test_mcq_exact_and_short_rubric_without_network():
    mcq = {
        "type": "mcq",
        "stem": "下列哪一项最符合「重排」？",
        "answer": "对初检结果再排序的步骤",
        "options": [
            "对初检结果再排序的步骤",
            "用向量找近邻的方法",
            "把文本映射为稠密向量的技术",
        ],
        "accept": [],
        "source_span": SPAN,
    }
    hit = grade_item(mcq, "A")
    assert hit["correct"] == 1.0
    miss = grade_item(mcq, "用向量找近邻的方法")
    assert miss["correct"] == 0.0

    short = {
        "type": "short",
        "stem": "重排指的是什么？",
        "answer": "对初检结果再排序的步骤",
        "accept": [],
        "rubric": ["重排", "再排序"],
        "source_span": SPAN,
    }
    partial = grade_item(short, "重排是一种步骤")
    assert partial["correct"] == 0.5
    full = grade_item(short, "重排是对初检结果再排序")
    assert full["correct"] == 1.0

    class Boom:
        def chat_json(self, messages, **kwargs):
            raise AssertionError("没有学习密钥时不应该访问网络")

    still = grade_item(short, "重排是对初检结果再排序", llm=None)
    assert still["grader"] in {"exact", "rubric"}
    assert resolve_extract_target(Settings()).kind == "heuristic"


def test_answer_formal_item_keeps_schedule_rules(kb):
    _enable(kb)
    _seed_notes(kb)
    due = kb.study.today(on=DAY)
    assert due
    item_id = due[0]["id"]
    stored = kb._open_study().store.get_item(item_id)
    first = kb.study.answer(item_id, stored["answer"], confidence=2, on=DAY)
    assert first["correct"] >= 0.5
    assert first["schedule_updated"] is True
    second = kb.study.answer(item_id, stored["answer"], on=DAY)
    assert second["schedule_updated"] is False
    assert second["next_due"] == first["next_due"]
    stats = kb.study.item_stats()
    assert stats["exposures"] >= 2
    kb.close()


def test_items_do_not_borrow_qa_key(tmp_path):
    settings = Settings(
        storage_dir=tmp_path / "kb",
        llm_api_key="qa-secret",
        llm_base_url="https://api.deepseek.com/v1",
        llm_model="deepseek-chat",
    )
    target = resolve_extract_target(settings)
    assert target.kind == "heuristic"
    assert target.api_key == ""
    from kbagent.study.items import build_study_client

    assert build_study_client(settings, llm=FakeLLM()) is None


def test_cli_items_have_no_absolute_path(kb, tmp_path, monkeypatch):
    _enable(kb)
    note = tmp_path / "vault" / "note.md"
    note.parent.mkdir()
    note.write_text(CHUNK + "\n", encoding="utf-8")
    extra = tmp_path / "vault" / "vector.md"
    extra.write_text("向量检索是用向量找近邻的方法。嵌入是把文本映射为稠密向量的技术。\n", encoding="utf-8")
    before = _file_hash(note)
    monkeypatch.setattr("kbagent.cli._kb", lambda settings=None: kb)
    runner = CliRunner()
    ingested = runner.invoke(app, ["ingest", str(note)])
    assert ingested.exit_code == 0, ingested.stdout + ingested.stderr
    runner.invoke(app, ["ingest", str(extra)])
    listed = runner.invoke(app, ["study", "items", "--json"])
    assert listed.exit_code == 0, listed.stdout + listed.stderr
    assert str(tmp_path) not in listed.stdout
    payload = json.loads(listed.stdout)
    assert payload
    flagged = runner.invoke(app, ["study", "items", "flag", payload[0]["id"]])
    assert flagged.exit_code == 0, flagged.stdout
    review = runner.invoke(app, ["study", "items", "review", "--json"])
    assert review.exit_code == 0
    assert payload[0]["id"] in review.stdout
    stats = runner.invoke(app, ["study", "stats", "--json"])
    assert stats.exit_code == 0
    assert str(tmp_path) not in stats.stdout
    assert _file_hash(note) == before
    kb.close()


def test_items_off_answer_still_hides_invisible_formal_source(kb):
    _enable(kb)
    _seed_notes(kb)
    items = kb.study.list_items()
    assert items
    target = items[0]
    stored = kb._open_study().store.get_item(target["id"])
    source_doc = stored["source_doc_id"]
    span = stored["source_span"]
    kb.hide_document(source_doc)
    kb.set_flag("study.items", False)
    with pytest.raises(NotFoundError) as caught:
        kb.study.answer(target["id"], stored["answer"], on=DAY)
    assert span not in str(caught.value)
    hardcoded = kb.study.answer(
        "rag-fullname",
        "Retrieval-Augmented Generation",
        on=DAY,
    )
    assert hardcoded["correct"] == 1.0
    assert hardcoded["item_id"] == "rag-fullname"
    kb.close()


def test_short_hidden_name_does_not_hide_visible_items(kb):
    _enable(kb)
    _seed_notes(kb)
    before = kb.study.list_items()
    assert before
    visible_ids = {row["id"] for row in before}
    store = kb._open_study().store
    store.insert_concept(
        concept_id="c_short_hidden",
        name="向量",
        normalized="向量",
        domain="general",
        definition="短",
        aliases=["检索"],
        entity_type="Concept",
    )
    listed = kb.study.list_items()
    due = kb.study.today(on=DAY)
    assert {row["id"] for row in listed} == visible_ids
    assert {row["id"] for row in due} <= visible_ids
    blob = json.dumps(listed, ensure_ascii=False)
    assert "向量检索" in blob or any("向量" in (row.get("stem") or "") for row in listed)
    kb.close()


def test_mcq_hidden_when_option_equals_invisible_concept_field(kb):
    _enable(kb)
    _seed_notes(kb)
    items = kb.study.list_items()
    mcq = next((row for row in items if row["type"] == "mcq" and row.get("options")), None)
    assert mcq is not None
    option = mcq["options"][0]
    store = kb._open_study().store
    store.insert_concept(
        concept_id="c_hidden_option",
        name="不可见干扰概念",
        normalized="不可见干扰概念",
        domain="general",
        definition=option,
        aliases=[option],
        entity_type="Concept",
    )
    listed_ids = {row["id"] for row in kb.study.list_items()}
    due_ids = {row["id"] for row in kb.study.today(on=DAY)}
    assert mcq["id"] not in listed_ids
    assert mcq["id"] not in due_ids
    kb.close()


def test_heuristic_drafts_stay_inside_the_span():
    concept = {"id": "c1", "name": "重排", "definition": "对初检结果再排序的步骤"}
    others = [
        concept,
        {"id": "c2", "name": "向量检索", "definition": "用向量找近邻的方法"},
        {"id": "c3", "name": "嵌入", "definition": "把文本映射为稠密向量的技术"},
    ]
    drafts = heuristic_drafts(concept, SPAN, others)
    assert {draft["type"] for draft in drafts} == {"short", "mcq", "fix_wrong"}
    for draft in drafts:
        draft = dict(draft)
        draft["source_span"] = SPAN
        assert validate_candidate(draft, CHUNK) == ""
