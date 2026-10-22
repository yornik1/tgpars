"""The person's interest profile that every distill/triage prompt carries.

``data/tiktok/profile.md`` is written by the person (editor in the web UI); the
feedback buttons add a short learned part on top: liked/disliked categories from
``profile_stats`` and the last liked/disliked headlines. No LLM call is spent on
this -- the result is just trimmed to ``MAX_CHARS``.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import Analysis, Feedback, ProfileStat
from .prompts import CATEGORY_LABELS

MAX_CHARS = 1500

DEFAULT_PROFILE = """# Мой профиль

Кто я: бэкенд-разработчик (Python, Node.js), работаю с LLM и AI-агентами (Claude Code).

Что для меня полезно (по убыванию):
1. Заработок в вебе: рабочие схемы, ниши, микро-SaaS, фриланс — с цифрами, без инфоцыганства.
2. Работа и карьера: навыки, которые просят в вакансиях, удалёнка, собеседования.
3. AI-инструменты и проекты: новые инструменты, репозитории, рабочие процессы, которые можно повторить.
4. Учёба: новые знания, объяснения, трейдинг.

Что уже знаю (не нужно разжёвывать): базовый Python, ChatGPT/Claude в целом, «как начать фриланс».
Что неинтересно: развлечения, мотивация без конкретики, курсы-воронки.
"""


def profile_path(data_dir: str) -> Path:
    return Path(data_dir) / "profile.md"


def read_profile(data_dir: str) -> str:
    path = profile_path(data_dir)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_PROFILE, encoding="utf-8")
    return path.read_text(encoding="utf-8")


def write_profile(data_dir: str, text: str) -> None:
    path = profile_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _learned(session: Session, examples: int = 10) -> str:
    lines: list[str] = []
    stats = session.scalars(select(ProfileStat)).all()
    more = [CATEGORY_LABELS.get(s.category, s.category) for s in stats if s.likes > s.dislikes]
    less = [CATEGORY_LABELS.get(s.category, s.category) for s in stats if s.dislikes > s.likes]
    if more:
        lines.append("Больше такого: " + ", ".join(more))
    if less:
        lines.append("Меньше такого: " + ", ".join(less))
    for kind, title in (("up", "Понравилось"), ("down", "Не понравилось")):
        heads = session.scalars(
            select(Analysis.headline)
            .join(Feedback, Feedback.video_id == Analysis.video_id)
            .where(Feedback.kind == kind, Analysis.kind == "distill", Analysis.headline.is_not(None))
            .order_by(Feedback.ts.desc())
            .limit(examples)
        ).all()
        if heads:
            lines.append(f"{title}: " + " | ".join(h[:90] for h in heads))
    return "\n".join(lines)


def compact_profile(data_dir: str, session: Session) -> str:
    """Profile text for prompts: the person's own file plus learned signals, ≤ MAX_CHARS."""
    learned = _learned(session)
    own = read_profile(data_dir).strip()
    text = f"{own}\n\n## По оценкам\n{learned}" if learned else own
    if len(text) <= MAX_CHARS:
        return text
    # Keep the learned part whole; cut the person's text first.
    if learned:
        room = max(MAX_CHARS - len(learned) - 20, 200)
        return f"{own[:room]}…\n\n## По оценкам\n{learned}"[:MAX_CHARS]
    return own[:MAX_CHARS]
