"""学习模块。和核心检索分开。

硬编码复习仍然是 today → answer → 下次到期。
概念、出处、消歧和概念页只在 study.enabled 与 study.concepts 都打开时，
异步消费 doc_events。正式出题在 study.items 打开时接入，打开开关不批量出题。
S2 起按概念更新掌握度，并按每日队列策略排出正式题。
关闭不删已有派生数据，也不回放历史。
"""

from .cards import HARDCODED_CARDS, PROMPT_VERSION
from .mastery import update_mastery
from .queue import build_today
from .scheduler import ReviewState, schedule
from .service import StudyService

__all__ = [
    "HARDCODED_CARDS",
    "PROMPT_VERSION",
    "ReviewState",
    "StudyService",
    "build_today",
    "schedule",
    "update_mastery",
]
