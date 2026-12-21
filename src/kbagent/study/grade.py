"""判分。单选和纠错判断走精确匹配；简答按评分点。

没有学习侧模型时用规则覆盖评分点，不访问网络，也不借用问答密钥。
"""

from __future__ import annotations

import json
import re
from typing import Any

from .cards import is_correct, normalize_answer

_WRONG = ("错误", "不对", "有问题", "有误", "不正确")
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+\-]{1,}|[\u4e00-\u9fff]{2,}")


def grade_item(item: dict, response: str, *, llm=None) -> dict:
    """返回 correct（0 / 0.5 / 1）、grader、feedback。"""
    kind = str(item.get("type") or "")
    if kind == "mcq":
        return _grade_mcq(item, response)
    if kind == "fix_wrong":
        return _grade_fix_wrong(item, response)
    return _grade_short(item, response, llm=llm)


def _grade_mcq(item: dict, response: str) -> dict:
    options = _options(item)
    expected = str(item.get("answer") or "")
    got = (response or "").strip()
    chosen = _resolve_option(got, options, expected)
    ok = bool(chosen) and normalize_answer(chosen) == normalize_answer(expected)
    if not ok:
        accept = tuple(item.get("accept") or ())
        ok = is_correct(expected, accept, got)
    return {
        "correct": 1.0 if ok else 0.0,
        "grader": "exact",
        "feedback": "" if ok else "选项与标准答案不一致",
        "missing": [],
        "wrong": [],
    }


def _grade_fix_wrong(item: dict, response: str) -> dict:
    expected = str(item.get("answer") or "")
    accept = tuple(item.get("accept") or ())
    got = response or ""
    if is_correct(expected, accept, got):
        return {
            "correct": 1.0,
            "grader": "exact",
            "feedback": "",
            "missing": [],
            "wrong": [],
        }
    keywords = _keywords(item)
    said_wrong = any(mark in got for mark in _WRONG)
    hit = [word for word in keywords if word and word in got]
    if said_wrong and keywords and len(hit) == len(keywords):
        return {
            "correct": 1.0,
            "grader": "exact",
            "feedback": "",
            "missing": [],
            "wrong": [],
        }
    if said_wrong and hit:
        return {
            "correct": 0.5,
            "grader": "exact",
            "feedback": "指出了错误，但错误点不完整",
            "missing": [word for word in keywords if word not in hit],
            "wrong": [],
        }
    return {
        "correct": 0.0,
        "grader": "exact",
        "feedback": "没有指出错误点",
        "missing": keywords,
        "wrong": [],
    }


def _grade_short(item: dict, response: str, *, llm=None) -> dict:
    expected = str(item.get("answer") or "")
    accept = tuple(item.get("accept") or ())
    rubric = _rubric(item)
    if llm is not None and rubric:
        judged = _llm_rubric(item, response, rubric, llm)
        if judged is not None:
            return judged
    if is_correct(expected, accept, response or ""):
        return {
            "correct": 1.0,
            "grader": "exact",
            "feedback": "",
            "missing": [],
            "wrong": [],
        }
    if not rubric:
        return {
            "correct": 0.0,
            "grader": "exact",
            "feedback": "与参考答案不一致",
            "missing": [],
            "wrong": [],
        }
    got = response or ""
    missing = [point for point in rubric if not _covers(got, point)]
    hit = len(rubric) - len(missing)
    if hit == len(rubric):
        score = 1.0
    elif hit > 0:
        score = 0.5
    else:
        score = 0.0
    return {
        "correct": score,
        "grader": "rubric",
        "feedback": "" if not missing else "未覆盖：" + "；".join(missing),
        "missing": missing,
        "wrong": [],
    }


def _llm_rubric(item: dict, response: str, rubric: list[str], llm) -> dict | None:
    prompt = (
        "你是判分器。只按评分点判断作答，不要自由发挥。严格输出 JSON。\n"
        f"题目：{item.get('stem') or ''}\n"
        f"出处：{item.get('source_span') or ''}\n"
        f"评分点：{json.dumps(rubric, ensure_ascii=False)}\n"
        f"作答：{response}\n"
        '输出：{"score": 0.5, "missing": ["..."], "wrong": ["..."]}'
    )
    try:
        payload = llm.chat_json([{"role": "user", "content": prompt}])
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        score = float(payload.get("score"))
    except (TypeError, ValueError):
        return None
    if score >= 1:
        score = 1.0
    elif score >= 0.5:
        score = 0.5
    else:
        score = 0.0
    missing = [str(item) for item in (payload.get("missing") or []) if str(item).strip()]
    wrong = [str(item) for item in (payload.get("wrong") or []) if str(item).strip()]
    return {
        "correct": score,
        "grader": "llm",
        "feedback": json.dumps(
            {"score": score, "missing": missing, "wrong": wrong},
            ensure_ascii=False,
        ),
        "missing": missing,
        "wrong": wrong,
    }


def _options(item: dict) -> list[str]:
    raw = item.get("options")
    if isinstance(raw, list):
        return [str(option) for option in raw]
    text = item.get("options_json") or "[]"
    try:
        data = json.loads(text) if isinstance(text, str) else text
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [str(option) for option in data]


def _rubric(item: dict) -> list[str]:
    raw = item.get("rubric")
    if isinstance(raw, list):
        return [str(point) for point in raw if str(point).strip()]
    text = item.get("rubric_json") or "[]"
    try:
        data = json.loads(text) if isinstance(text, str) else text
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [str(point) for point in data if str(point).strip()]


def _keywords(item: dict) -> list[str]:
    rubric = _rubric(item)
    if rubric:
        return rubric
    answer = str(item.get("answer") or "")
    return [token for token in _TOKEN.findall(answer) if token not in _WRONG]


def _resolve_option(response: str, options: list[str], expected: str) -> str:
    got = (response or "").strip()
    if not got:
        return ""
    letters = "ABCDEFGH"
    if len(got) == 1 and got.upper() in letters:
        index = letters.index(got.upper())
        if 0 <= index < len(options):
            return options[index]
    for option in options:
        if normalize_answer(option) == normalize_answer(got):
            return option
    if normalize_answer(got) == normalize_answer(expected):
        return expected
    return got


def _covers(response: str, point: str) -> bool:
    if not point:
        return True
    if point in (response or ""):
        return True
    return normalize_answer(point) in normalize_answer(response or "")


def public_grade(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "correct": float(result.get("correct") or 0),
        "grader": result.get("grader") or "exact",
        "feedback": result.get("feedback") or "",
        "missing": list(result.get("missing") or []),
        "wrong": list(result.get("wrong") or []),
    }
