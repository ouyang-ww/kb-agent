"""正式出题、出处校验、去重和隔离。

题目必须绑一个切块里的连续原文。答案推不出就丢弃，不入库。
没有学习侧密钥时用规则出题，不访问网络。
"""

from __future__ import annotations

import hashlib
import math
import re
from datetime import date

from .calendar import shanghai_today

from ..errors import KBError, NotFoundError
from ..ingestion.loaders import content_hash
from .cards import PROMPT_VERSION as HARDCODED_PROMPT
from .cards import normalize_answer
from .extract import resolve_extract_target
from .mastery import EVIDENCE_LIMIT, calibration_error, overconfidence_rate
from .normalize import normalize_name
from .queue import NEW_ITEMS_PER_CONCEPT, build_today, prereq_ready

ITEM_TYPES = ("mcq", "fix_wrong", "short")
SPAN_MAX = 180
ACTIVE_CAP = 3
DEDUP_SIMILARITY = 0.92
FLAG_PAUSE = 0.10
ITEMS_PROMPT = "s1-r1"
_ALL_OF_THE_ABOVE = ("以上都对", "以上都不对", "以上皆是", "以上皆非")
_DOUBLE_NEG = re.compile(r"(不是不|并非不|难道不|不是没有)")
_SENTENCE = re.compile(r"[^。！？!?\n]+[。！？!?]?")
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+\-]{1,}|[\u4e00-\u9fff]{2,}")
_STOP = frozenset(
    {
        "什么",
        "下列",
        "哪项",
        "哪一",
        "符合",
        "笔记",
        "指出",
        "错误",
        "判断",
        "如果",
        "有没有",
        "问题",
        "这个",
        "一种",
        "一个",
        "以及",
        "或者",
    }
)


def validate_candidate(candidate: dict, chunk_text: str) -> str:
    """通过返回空串，否则返回丢弃原因。无出处或推不出答案的题不能入库。"""
    if not isinstance(candidate, dict):
        return "题目不是对象"
    kind = str(candidate.get("type") or "").strip()
    if kind not in ITEM_TYPES:
        return "题型不支持"
    stem = str(candidate.get("stem") or "").strip()
    answer = str(candidate.get("answer") or "").strip()
    span = str(candidate.get("source_span") or "").strip()
    if not stem or not answer:
        return "题干或答案为空"
    if not span:
        return "没有出处"
    if span not in (chunk_text or ""):
        return "出处不是该切块的连续原文"
    if len(span) > SPAN_MAX:
        return "出处片段过长"
    if any(mark in stem for mark in _ALL_OF_THE_ABOVE):
        return "题干含以上都对或都不对"
    if _DOUBLE_NEG.search(stem):
        return "题干含双重否定"
    if _copies_source_sentence(stem, span):
        return "题干直接复制了原文整句"
    if kind == "mcq":
        options = [str(option).strip() for option in (candidate.get("options") or []) if str(option).strip()]
        if len(options) < 2:
            return "单选缺少选项"
        if len(set(normalize_answer(option) for option in options)) != len(options):
            return "选项重复"
        if not any(normalize_answer(option) == normalize_answer(answer) for option in options):
            return "答案不在选项里"
        if not answer_supported(answer, span):
            return "答案不能由出处推出"
        return ""
    if not answer_supported(answer, span):
        return "答案不能由出处推出"
    return ""


def answer_supported(answer: str, span: str) -> bool:
    """答案的实词都能在出处片段里对上，才算推得出。"""
    body = (answer or "").strip()
    source = span or ""
    if not body or not source:
        return False
    if body in source or normalize_answer(body) in normalize_answer(source):
        return True
    tokens = [token for token in _TOKEN.findall(body) if token not in _STOP and token not in {"错误", "不对", "有问题"}]
    if not tokens:
        return False
    folded = normalize_answer(source)
    return all(normalize_answer(token) in folded or token in source for token in tokens)


def _copies_source_sentence(stem: str, span: str) -> bool:
    for sentence in _SENTENCE.findall(span or ""):
        piece = sentence.strip()
        if len(piece) >= 10 and piece in (stem or ""):
            return True
    return False


class ItemBank:
    def __init__(
        self,
        store,
        settings,
        *,
        chunks_for,
        doc_allowed,
        doc_label,
        embedder=None,
        llm=None,
        generator=None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.chunks_for = chunks_for
        self.doc_allowed = doc_allowed
        self.doc_label = doc_label
        self.embedder = embedder
        self.llm = llm
        self.generator = generator
        self.prompt_version = str(
            getattr(settings, "study_prompt_version", "r1") or "r1"
        )
        self.per_doc = int(getattr(settings, "study_items_per_doc", 4) or 4)
        self.dedup = float(
            getattr(settings, "study_item_dedup_similarity", DEDUP_SIMILARITY)
            or DEDUP_SIMILARITY
        )
        self.daily_minutes = int(getattr(settings, "study_daily_minutes", 10) or 10)
        self.new_per_day = int(getattr(settings, "study_new_per_day", 1) or 1)

    def generate_doc(self, doc_id: str, *, on: date | None = None) -> dict:
        if not doc_id or not self.doc_allowed(doc_id):
            return {"doc_id": doc_id, "accepted": 0, "rejected": 0, "skipped": "not_visible"}
        if self._paused():
            return {"doc_id": doc_id, "accepted": 0, "rejected": 0, "skipped": "flag_rate"}
        chunks = {chunk["id"]: chunk.get("text") or "" for chunk in (self.chunks_for(doc_id) or [])}
        mentions = [
            row
            for row in self.store.list_mentions(doc_id=doc_id)
            if row["chunk_id"] in chunks
        ]
        concepts = {
            row["id"]: row
            for row in self.store.list_concepts(status="active")
        }
        visible_others = self._visible_concepts()
        accepted = 0
        rejected = 0
        day = on or shanghai_today()
        for mention in mentions:
            if accepted >= self.per_doc:
                break
            concept = concepts.get(mention["concept_id"])
            if concept is None:
                continue
            if self.store.active_item_count(concept["id"]) >= ACTIVE_CAP:
                continue
            chunk_text = chunks.get(mention["chunk_id"]) or ""
            span = _clip_span(mention["snippet"], chunk_text, concept["name"])
            if not span:
                rejected += 1
                continue
            digest = content_hash(chunk_text)
            if self.store.has_item_generation(
                mention["chunk_id"], digest, self.prompt_version, concept["id"]
            ):
                continue
            drafts = self._drafts(concept, span, chunk_text, visible_others)
            for draft in drafts:
                if accepted >= self.per_doc:
                    break
                if self.store.active_item_count(concept["id"]) >= ACTIVE_CAP:
                    break
                label = self.doc_label(doc_id)
                draft["source_doc_id"] = doc_id
                draft["source_chunk_id"] = mention["chunk_id"]
                if "source_span" not in draft or draft.get("source_span") is None:
                    draft["source_span"] = span
                draft["concept_ids"] = [concept["id"]]
                draft["source_label"] = label.get("title") or doc_id
                reason = validate_candidate(draft, chunk_text)
                if reason:
                    rejected += 1
                    continue
                if self._duplicate(draft["stem"]):
                    rejected += 1
                    continue
                saved = self.store.insert_formal_item(draft, on=day, prompt_version=ITEMS_PROMPT)
                if saved:
                    accepted += 1
            self.store.save_item_generation(
                chunk_id=mention["chunk_id"],
                doc_id=doc_id,
                concept_id=concept["id"],
                chunk_hash=digest,
                prompt_version=self.prompt_version,
            )
        return {"doc_id": doc_id, "accepted": accepted, "rejected": rejected, "skipped": ""}

    def generate_visible(self, doc_ids: list[str], *, dry_run: bool = False, on: date | None = None) -> dict:
        visible = [doc_id for doc_id in doc_ids if self.doc_allowed(doc_id)]
        summary = {
            "applied": False,
            "documents": len(doc_ids),
            "visible": len(visible),
            "accepted": 0,
            "rejected": 0,
        }
        if dry_run:
            return summary
        accepted = 0
        rejected = 0
        for doc_id in visible:
            report = self.generate_doc(doc_id, on=on)
            accepted += int(report.get("accepted") or 0)
            rejected += int(report.get("rejected") or 0)
        summary["applied"] = True
        summary["accepted"] = accepted
        summary["rejected"] = rejected
        return summary

    def forget_doc(self, doc_id: str) -> None:
        self.store.retire_doc_items(doc_id)

    def refresh_doc(self, doc_id: str, *, on: date | None = None) -> dict:
        self.store.retire_doc_items(doc_id)
        self.store.clear_item_generations(doc_id)
        return self.generate_doc(doc_id, on=on)

    def list_visible(self, *, status: str = "active") -> list[dict]:
        rows = []
        for item in self.store.list_formal_items(status=status):
            if not self._item_visible(item):
                continue
            rows.append(self._public_list_item(item))
        return rows

    def due(
        self,
        on: date,
        *,
        minutes: int | None = None,
        vacation: bool = False,
    ) -> list[dict]:
        reviews, fresh = self._queue_pools(on)
        budget_minutes = self.daily_minutes if minutes is None else int(minutes)
        if budget_minutes <= 0:
            raise KBError("时间预算必须大于 0")
        queued = build_today(
            on=on,
            reviews=reviews,
            fresh=fresh,
            budget_seconds=budget_minutes * 60,
            vacation=vacation,
        )
        rows = []
        for item in queued:
            label = self.doc_label(item.get("source_doc_id") or "")
            public = dict(item)
            public["source_label"] = label.get("title") or item.get("source_doc_id") or ""
            rows.append(_public_due(public))
        return rows

    def _queue_pools(self, on: date) -> tuple[list[dict], list[dict]]:
        visible = [
            item
            for item in self.store.list_formal_with_reviews(status="active")
            if self._item_visible(item)
        ]
        learned = {
            row["concept_id"]: row
            for row in self.store.list_learner_states()
        }
        mastery_by_concept = {
            concept_id: float(row["mastery"]) for concept_id, row in learned.items()
        }
        reviews = []
        unattempted: dict[str, list[dict]] = {}
        for item in visible:
            due = str(item.get("next_due") or "")
            if due and due > on.isoformat():
                continue
            concept_ids = [str(value) for value in (item.get("concept_ids") or []) if str(value)]
            started = int(item.get("attempts_n") or 0) > 0 or any(
                concept_id in learned for concept_id in concept_ids
            )
            if started:
                reviews.append(item)
                continue
            primary = concept_ids[0] if concept_ids else item["id"]
            unattempted.setdefault(primary, []).append(item)
        fresh = []
        picked = 0
        for concept_id in sorted(unattempted):
            if picked >= self.new_per_day:
                break
            if concept_id in learned:
                continue
            if not prereq_ready(self._prereq_ids(concept_id), mastery_by_concept):
                continue
            items = sorted(unattempted[concept_id], key=lambda row: row["id"])
            fresh.extend(items[:NEW_ITEMS_PER_CONCEPT])
            picked += 1
        return reviews, fresh

    def _prereq_ids(self, concept_id: str) -> list[str]:
        found = []
        for edge in self.store.list_edges(src_id=concept_id):
            if edge.get("type") == "prerequisite" and edge.get("dst_id"):
                found.append(str(edge["dst_id"]))
        return found

    def has_visible_formal(self) -> bool:
        return any(self._item_visible(item) for item in self.store.list_formal_items(status="active"))

    def flag(self, item_id: str) -> dict:
        item = self.store.get_item(item_id)
        if item is None or not self._is_formal(item):
            raise NotFoundError("题目不存在")
        if not self._item_visible(item) and item.get("status") != "quarantined":
            raise NotFoundError("题目不存在")
        flagged = self.store.flag_item(item_id)
        return self._public_list_item(flagged)

    def stats(self) -> dict:
        items = [item for item in self.store.list_formal_items() if self._item_visible(item) or item.get("status") == "quarantined"]
        visible = [item for item in items if item.get("status") != "retired"]
        payload = []
        exposures = 0
        correct_sum = 0.0
        flagged_n = 0
        for item in visible:
            stat = self.store.item_attempt_stats(item["id"])
            exposures += stat["exposures"]
            correct_sum += stat["correct_sum"]
            if item.get("status") == "quarantined" or item.get("flagged"):
                flagged_n += 1
            payload.append(
                {
                    "id": item["id"],
                    "type": item["type"],
                    "status": item["status"],
                    "exposures": stat["exposures"],
                    "accuracy": stat["accuracy"],
                    "flagged": bool(item.get("flagged") or item.get("status") == "quarantined"),
                    "source_doc_id": item.get("source_doc_id") or "",
                    "source_chunk_id": item.get("source_chunk_id") or "",
                }
            )
        total = len(visible)
        visible_ids = {item["id"] for item in visible}
        calibrated = []
        for attempt in self.store.list_attempts():
            if attempt["item_id"] not in visible_ids:
                continue
            if attempt.get("confidence") in (1, 2, 3):
                calibrated.append((int(attempt["confidence"]), float(attempt["correct"])))
        return {
            "items": total,
            "exposures": exposures,
            "accuracy": None if exposures == 0 else round(correct_sum / exposures, 4),
            "flag_rate": None if total == 0 else round(flagged_n / total, 4),
            "flag_pause": FLAG_PAUSE,
            "paused": self._paused(),
            "calibration_error": calibration_error(calibrated),
            "overconfidence": overconfidence_rate(calibrated),
            "detail": payload,
        }

    def require_visible(self, item_id: str) -> dict:
        item = self.store.get_item(item_id)
        if item is None or item.get("status") != "active":
            raise NotFoundError(f"题目不存在: {item_id}")
        if self._is_formal(item) and not self._item_visible(item):
            raise NotFoundError(f"题目不存在: {item_id}")
        return item

    def grader_client(self):
        return build_study_client(self.settings, self.llm)

    def _drafts(self, concept: dict, span: str, chunk_text: str, others: list[dict]) -> list[dict]:
        if self.generator is not None:
            drafted = self.generator(concept, span, chunk_text, others)
            return list(drafted or [])
        target = resolve_extract_target(self.settings)
        if target.kind == "llm":
            client = build_study_client(self.settings, self.llm)
            if client is not None:
                drafted = _llm_drafts(client, concept, span, others)
                if drafted:
                    return drafted
        return heuristic_drafts(concept, span, others)

    def _duplicate(self, stem: str) -> bool:
        wanted = normalize_name(stem)
        existing = self.store.list_formal_stems()
        for other in existing:
            if normalize_name(other) == wanted:
                return True
        if self.embedder is None or not existing:
            return False
        try:
            vectors = self.embedder.embed_texts([stem, *existing])
        except Exception:
            return False
        query = vectors[0]
        for vector in vectors[1:]:
            if _cosine(query, vector) >= self.dedup:
                return True
        return False

    def _visible_concepts(self) -> list[dict]:
        found = []
        for concept in self.store.list_concepts(status="active"):
            mentions = [
                mention
                for mention in self.store.list_mentions(concept_id=concept["id"])
                if self.doc_allowed(mention["doc_id"])
            ]
            if mentions:
                found.append(concept)
        return found

    def _item_visible(self, item: dict) -> bool:
        doc_id = str(item.get("source_doc_id") or "")
        if not doc_id or not self.doc_allowed(doc_id):
            return False
        visible_ids = {row["id"] for row in self._visible_concepts()}
        for concept_id in item.get("concept_ids") or []:
            if concept_id not in visible_ids:
                return False
        hidden_fields = self._invisible_concept_fields()
        candidates = [
            str(item.get("stem") or ""),
            str(item.get("source_span") or ""),
            *[str(option) for option in (item.get("options") or [])],
        ]
        return not any(
            _same_field(candidate, hidden)
            for candidate in candidates
            for hidden in hidden_fields
        )

    def _invisible_concept_fields(self) -> list[str]:
        visible_ids = {row["id"] for row in self._visible_concepts()}
        found = []
        for concept in self.store.list_concepts(status="active"):
            if concept["id"] in visible_ids:
                continue
            for piece in (concept.get("name"), concept.get("definition"), *(concept.get("aliases") or [])):
                text = str(piece or "").strip()
                if text:
                    found.append(text)
        return found

    def _is_formal(self, item: dict) -> bool:
        return str(item.get("prompt_version") or "") != HARDCODED_PROMPT and bool(
            item.get("source_doc_id")
        )

    def _paused(self) -> bool:
        stats = self.store.formal_flag_rate()
        return stats["total"] > 0 and stats["rate"] > FLAG_PAUSE

    def _public_list_item(self, item: dict) -> dict:
        label = self.doc_label(item.get("source_doc_id") or "")
        title = label.get("title") or item.get("source_doc_id") or ""
        return {
            "id": item["id"],
            "type": item["type"],
            "stem": item["stem"],
            "status": item["status"],
            "concept_ids": list(item.get("concept_ids") or []),
            "source_doc_id": item.get("source_doc_id") or "",
            "source_chunk_id": item.get("source_chunk_id") or "",
            "source_span": item.get("source_span") or "",
            "source_label": title,
            "options": list(item.get("options") or []),
        }


def heuristic_drafts(concept: dict, span: str, others: list[dict]) -> list[dict]:
    name = str(concept.get("name") or "").strip()
    definition = str(concept.get("definition") or "").strip()
    if not name or not definition:
        return []
    drafts = [
        {
            "type": "short",
            "stem": f"{name}指的是什么？",
            "answer": definition,
            "options": [],
            "rubric": [name, definition],
            "accept": [],
            "model": "heuristic",
        }
    ]
    distractors = []
    for other in others:
        if other.get("id") == concept.get("id"):
            continue
        text = str(other.get("definition") or "").strip()
        if text and normalize_answer(text) != normalize_answer(definition):
            distractors.append(text)
        if len(distractors) >= 3:
            break
    if len(distractors) >= 2:
        options = [definition, *distractors[:3]]
        options = _stable_shuffle(options, name)
        drafts.append(
            {
                "type": "mcq",
                "stem": f"下列哪一项最符合「{name}」？",
                "answer": definition,
                "options": options,
                "rubric": [],
                "accept": [],
                "model": "heuristic",
            }
        )
    swap = next(
        (
            str(other.get("name") or "").strip()
            for other in others
            if other.get("id") != concept.get("id") and str(other.get("name") or "").strip()
        ),
        "",
    )
    if swap and swap != name:
        drafts.append(
            {
                "type": "fix_wrong",
                "stem": f"有人把「{name}」说成「{swap}」。这个说法对吗？请指出问题。",
                "answer": f"错误：{definition}",
                "options": [],
                "rubric": [name, definition],
                "accept": [f"有问题。{name}是{definition}", f"不对，应该是{name}"],
                "model": "heuristic",
            }
        )
    return drafts


def _llm_drafts(client, concept: dict, span: str, others: list[dict]) -> list[dict]:
    names = [str(item.get("name") or "") for item in others if item.get("name")]
    prompt = (
        "你是出题器。基于给定片段出题，严格输出 JSON。\n"
        "约束：\n"
        "1. 只能使用片段中出现的事实，不得引入外部知识\n"
        "2. 答案必须能仅凭片段推出\n"
        "3. 干扰项要来自同领域、看起来合理\n"
        "4. 不得出现“以上都对/都不对”\n"
        f"概念：{concept.get('name')}\n"
        f"同领域概念：{'、'.join(names[:8])}\n"
        f"片段：{span}\n"
        '输出：{"items":[{"type":"mcq|fix_wrong|short","stem":"...","options":["..."],'
        '"answer":"...","rubric":["..."],"source_span":"片段中的连续原文"}]}'
    )
    try:
        payload = client.chat_json([{"role": "user", "content": prompt}])
    except Exception:
        return []
    rows = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    drafts = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        drafts.append(
            {
                "type": str(row.get("type") or ""),
                "stem": str(row.get("stem") or ""),
                "answer": str(row.get("answer") or ""),
                "options": list(row.get("options") or []),
                "rubric": list(row.get("rubric") or []),
                "accept": list(row.get("accept") or []),
                "source_span": str(row.get("source_span") or span),
                "model": getattr(client, "model", "llm"),
            }
        )
    return drafts


def build_study_client(settings, llm=None):
    """只在学习侧目标明确时返回客户端。不借用问答密钥。"""
    target = resolve_extract_target(settings)
    if target.kind != "llm":
        return None
    if llm is not None and _client_matches(llm, target):
        return llm
    from ..generation.llm import LLMClient

    return LLMClient(
        base_url=target.base_url,
        api_key=target.api_key,
        model=target.model,
        timeout=float(getattr(settings, "study_extract_timeout", 20.0) or 20.0),
    )


def _client_matches(client, target) -> bool:
    return (
        getattr(client, "base_url", None) == target.base_url
        and getattr(client, "model", None) == target.model
        and getattr(client, "api_key", None) == target.api_key
    )


def _clip_span(snippet: str, chunk: str, name: str) -> str:
    text = (snippet or "").strip()
    if not text or text not in (chunk or ""):
        return ""
    if len(text) <= SPAN_MAX:
        return text
    pivot = text.find(name) if name and name in text else 0
    start = max(0, pivot - 12)
    clipped = text[start : start + SPAN_MAX]
    return clipped if clipped in chunk else ""


def _stable_shuffle(options: list[str], seed: str) -> list[str]:
    ranked = sorted(
        options,
        key=lambda option: hashlib.sha256(f"{seed}\n{option}".encode("utf-8")).hexdigest(),
    )
    return ranked


def _same_field(left: str, right: str) -> bool:
    """整字段相等才算命中。短名出现在更长句子里不算。"""
    a = (left or "").strip()
    b = (right or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    folded_a = normalize_name(a)
    folded_b = normalize_name(b)
    return bool(folded_a) and folded_a == folded_b


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    n1 = math.sqrt(sum(a * a for a in left)) or 1.0
    n2 = math.sqrt(sum(b * b for b in right)) or 1.0
    return dot / (n1 * n2)


def _public_due(item: dict) -> dict:
    row = {
        "id": item["id"],
        "type": item["type"],
        "stem": item["stem"],
        "source_label": item.get("source_label") or "",
        "next_due": item.get("next_due") or "",
        "reps": int(item.get("reps") or 0),
        "lapses": int(item.get("lapses") or 0),
        "concept_ids": list(item.get("concept_ids") or []),
    }
    options = list(item.get("options") or [])
    if item.get("type") == "mcq" and options:
        row["options"] = options
    return row


def item_content_hash(stem: str, answer: str, span: str, kind: str) -> str:
    payload = f"{ITEMS_PROMPT}\n{kind}\n{stem}\n{answer}\n{span}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
