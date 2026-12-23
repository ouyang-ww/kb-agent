"""按概念更新掌握度。公式来自 mvp-l1-to-l3 §5.1 的 Elo 简化版。

掌握度表示会多少，不把遗忘写进去。衰退看调度：是否逾期、间隔多长。
未到期只记账时，调用方不要走进这里。
"""

from __future__ import annotations

import math

INITIAL_MASTERY = 0.3
INITIAL_DIFFICULTY = 0.5
MASTERY_MIN = 0.05
MASTERY_MAX = 0.95
LEARNING_RATE = 0.15
SCALE = 4.0
EVIDENCE_LIMIT = 10


def clamp_score(value: float) -> float:
    return min(MASTERY_MAX, max(MASTERY_MIN, float(value)))


def expected_score(mastery: float, difficulty: float) -> float:
    """能力高于难度时，期望接近 1。"""
    gap = (float(mastery) - float(difficulty)) * SCALE
    return 1.0 / (1.0 + math.exp(-gap))


def update_mastery(mastery: float, difficulty: float, outcome: float) -> float:
    """outcome 为 0 / 0.5 / 1。"""
    score = float(outcome)
    if score not in (0.0, 0.5, 1.0) and not (0.0 <= score <= 1.0):
        raise ValueError("outcome 必须在 0 到 1 之间")
    expected = expected_score(mastery, difficulty)
    return clamp_score(float(mastery) + LEARNING_RATE * (score - expected))


def update_difficulty(mastery: float, difficulty: float, outcome: float) -> float:
    """个人作答后微调题目难度。答对比预期好则难度略降。"""
    expected = expected_score(mastery, difficulty)
    return clamp_score(float(difficulty) + LEARNING_RATE * (expected - float(outcome)))


def calibration_error(rows: list[tuple[int, float]]) -> float | None:
    """mean(|confidence/3 - correct|)。没有带信心值的作答时留空。"""
    usable = [(int(confidence), float(correct)) for confidence, correct in rows if confidence in (1, 2, 3)]
    if not usable:
        return None
    total = sum(abs(confidence / 3.0 - correct) for confidence, correct in usable)
    return round(total / len(usable), 4)


def overconfidence_rate(rows: list[tuple[int, float]]) -> float | None:
    """P(confidence = 3 且 correct < 0.5)。"""
    usable = [(int(confidence), float(correct)) for confidence, correct in rows if confidence in (1, 2, 3)]
    if not usable:
        return None
    hits = sum(1 for confidence, correct in usable if confidence == 3 and correct < 0.5)
    return round(hits / len(usable), 4)
