from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from config import LabConfig, load_config
from memory_store import acknowledge, compose_answer, estimate_tokens, facts_from_messages, is_question
from vi_text import split_sentences
from model_provider import build_chat_model

# System prompt dùng chung (cùng nội dung ở Advanced) để phép đo prompt công bằng.
SYSTEM_PROMPT = "Bạn là trợ lý tiếng Việt. Trả lời ngắn gọn, đúng sự thật đã biết về người dùng."


@dataclass
class SessionState:
    messages: list[dict[str, str]] = field(default_factory=list)
    token_usage: int = 0
    prompt_tokens_processed: int = 0


class BaselineAgent:
    """Agent A: chỉ có within-session memory.

    - Mỗi thread có `SessionState` riêng; toàn bộ lịch sử thread được gửi lại mỗi lượt.
    - Không có `User.md`, không compact → thread mới (dù cùng user) không biết fact cũ.
    - Nếu hai user khác nhau dùng trùng thread id, user thứ hai nhận session tách biệt.
    """

    def __init__(self, config: LabConfig | None = None, force_offline: bool = False) -> None:
        self.config = config or load_config()
        self.force_offline = force_offline
        self.sessions: dict[str, SessionState] = {}
        self._session_owner: dict[str, str] = {}
        self._thread_sessions: dict[str, list[str]] = {}

        # (Tuỳ chọn, bonus) bật live mode khi config cho phép, ví dụ:
        # if not force_offline and self.config.live_mode:
        #     self.langchain_agent = self._maybe_build_langchain_agent()
        self.langchain_agent = None

    # ------------------------------------------------------------------ routing

    def reply(self, user_id: str, thread_id: str, message: str) -> dict[str, Any]:
        """Trả lời một lượt. Bài nộp chỉ triển khai đường offline xác định (live là bonus, không làm)."""

        key = self._session_key(user_id, thread_id)
        return self._reply_offline(key, message)

    def _session_key(self, user_id: str, thread_id: str) -> str:
        owner = self._session_owner.setdefault(thread_id, user_id)
        key = thread_id if owner == user_id else f"{user_id}::{thread_id}"
        keys = self._thread_sessions.setdefault(thread_id, [])
        if key not in keys:
            keys.append(key)
        return key

    def _states(self, thread_id: str) -> list[SessionState]:
        return [self.sessions[k] for k in self._thread_sessions.get(thread_id, []) if k in self.sessions]

    # ------------------------------------------------------------------ counters

    def token_usage(self, thread_id: str) -> int:
        """Tổng token user + assistant của thread (mỗi message tính đúng một lần)."""

        return sum(s.token_usage for s in self._states(thread_id))

    def prompt_token_usage(self, thread_id: str) -> int:
        """Tổng context thực sự gửi đi ở mọi lượt: system + toàn bộ lịch sử + message hiện tại."""

        return sum(s.prompt_tokens_processed for s in self._states(thread_id))

    def compaction_count(self, thread_id: str) -> int:
        # Baseline has no compact memory.
        return 0

    def memory_file_size(self, user_id: str) -> int:
        # Baseline has no persistent memory file, so memory growth is always 0.
        return 0

    # ------------------------------------------------------------------ offline

    def _reply_offline(self, thread_id: str, message: str) -> dict[str, Any]:
        """Lưu message vào session, trả lời từ fact trích được trong CHÍNH thread này, cập nhật counter."""

        session = self.sessions.setdefault(thread_id, SessionState())
        session.messages.append({"role": "user", "content": message})

        prompt_tokens = estimate_tokens(SYSTEM_PROMPT) + sum(estimate_tokens(m["content"]) for m in session.messages)

        if any(is_question(s) for s in split_sentences(message)):
            facts = facts_from_messages(session.messages[:-1], self.config.confidence_threshold)
            response = compose_answer(message, facts)
        else:
            before = facts_from_messages(session.messages[:-1], self.config.confidence_threshold)
            after = facts_from_messages(session.messages, self.config.confidence_threshold)
            response = acknowledge({k: v for k, v in after.items() if before.get(k) != v})

        session.messages.append({"role": "assistant", "content": response})
        turn_tokens = estimate_tokens(message) + estimate_tokens(response)
        session.token_usage += turn_tokens
        session.prompt_tokens_processed += prompt_tokens
        return {"response": response, "prompt_tokens": prompt_tokens, "turn_tokens": turn_tokens, "mode": "offline"}

    def _maybe_build_langchain_agent(self):
        """TUỲ CHỌN (bonus live mode) — bỏ qua được nếu chỉ làm offline.

        Optionally wire `create_agent` + `InMemorySaver` here.

        Use `build_chat_model(self.config.model)` so the baseline can run with any supported provider.
        """

        raise NotImplementedError
