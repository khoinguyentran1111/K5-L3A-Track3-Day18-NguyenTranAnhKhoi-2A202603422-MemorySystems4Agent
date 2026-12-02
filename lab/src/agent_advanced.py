from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agent_baseline import SYSTEM_PROMPT
from config import LabConfig, load_config
from memory_store import (
    CompactMemoryManager,
    MemoryDecayPolicy,
    MemoryDecayTracker,
    UserProfileStore,
    acknowledge,
    analyze_profile_message,
    compose_answer,
    decay_policy_from_env,
    estimate_tokens,
    extract_profile_updates,
    is_question,
    merge_fact,
    requested_fields,
)
from model_provider import build_chat_model
from vi_text import split_sentences


@dataclass
class AgentContext:
    user_id: str
    memory_path: str


class AdvancedAgent:
    """Agent B: ba lớp memory.

    1. within-session: recent messages của thread (trong `CompactMemoryManager`).
    2. persistent: `User.md` riêng từng user (`UserProfileStore`), đọc lại sau khi tạo instance mới.
    3. compact: lịch sử cũ của thread được gộp thành summary có giới hạn độ dài.

    Prompt mỗi lượt = system + User.md + summary + recent messages (đã gồm message hiện tại).
    """

    def __init__(self, config: LabConfig | None = None, force_offline: bool = False) -> None:
        self.config = config or load_config()
        self.force_offline = force_offline
        self.profile_store = UserProfileStore(self.config.state_dir / "profiles")
        self.compact_memory = CompactMemoryManager(
            threshold_tokens=self.config.compact_threshold_tokens,
            keep_messages=self.config.compact_keep_messages,
        )
        self.thread_tokens: dict[str, int] = {}
        self.thread_prompt_tokens: dict[str, int] = {}
        self._thread_owner: dict[str, str] = {}
        self._thread_keys: dict[str, list[str]] = {}
        # Bonus B2: decay mặc định TẮT (benchmark bắt buộc không đổi); bật qua env hoặc set_decay_policy().
        self.decay_policy: MemoryDecayPolicy | None = None
        self._decay: MemoryDecayTracker | None = None
        self.forgotten: dict[str, list[tuple[str, str]]] = {}
        self.set_decay_policy(decay_policy_from_env())

        # (Tuỳ chọn, bonus) bật live mode khi config cho phép, ví dụ:
        # if not force_offline and self.config.live_mode:
        #     self.langchain_agent = self._maybe_build_langchain_agent()
        self.langchain_agent = None

    # ------------------------------------------------------------------ routing

    def reply(self, user_id: str, thread_id: str, message: str) -> dict[str, Any]:
        """Trả lời một lượt. Bài nộp chỉ triển khai đường offline xác định (live là bonus, không làm)."""

        return self._reply_offline(user_id, thread_id, message)

    def _memory_key(self, user_id: str, thread_id: str) -> str:
        """Thread id thuộc về user đầu tiên dùng nó; user khác dùng trùng id nhận khoá riêng."""

        owner = self._thread_owner.setdefault(thread_id, user_id)
        key = thread_id if owner == user_id else f"{user_id}::{thread_id}"
        keys = self._thread_keys.setdefault(thread_id, [])
        if key not in keys:
            keys.append(key)
        return key

    def set_decay_policy(self, policy: MemoryDecayPolicy | None) -> None:
        self.decay_policy = policy
        self._decay = MemoryDecayTracker(self.profile_store, policy) if policy else None

    def decay_meta_size(self, user_id: str) -> int:
        return self._decay.meta_size(user_id) if self._decay else 0

    # ------------------------------------------------------------------ counters

    def token_usage(self, thread_id: str) -> int:
        return self.thread_tokens.get(thread_id, 0)

    def prompt_token_usage(self, thread_id: str) -> int:
        return self.thread_prompt_tokens.get(thread_id, 0)

    def memory_file_size(self, user_id: str) -> int:
        return self.profile_store.file_size(user_id)

    def compaction_count(self, thread_id: str) -> int:
        return sum(self.compact_memory.compaction_count(k) for k in self._thread_keys.get(thread_id, []))

    # ------------------------------------------------------------------ offline

    def _update_profile(self, user_id: str, message: str) -> dict[str, str]:
        """Bước 1–2: trích fact (lọc theo confidence threshold) rồi ghi vào User.md."""

        analysis = analyze_profile_message(message)
        current = self.profile_store.facts(user_id)
        changed: dict[str, str] = {}
        confirmed = analysis.updates(self.config.confidence_threshold)
        for key, value in confirmed.items():
            merged = merge_fact(key, current.get(key), value)
            if self.profile_store.upsert_fact(user_id, key, merged):
                changed[key] = merged
        # Phủ định không kèm giá trị mới: chỉ xoá khi đúng là giá trị đang lưu.
        for key, value in analysis.retractions.items():
            if current.get(key) and current[key].casefold() == value.casefold():
                self.profile_store.remove_fact(user_id, key)
        if self._decay:
            # mỗi message user = 1 tick đồng hồ logic; fact vừa được nhắc lại được củng cố, rồi quét decay
            forgotten = self._decay.observe_turn(user_id, confirmed)
            if forgotten:
                self.forgotten.setdefault(user_id, []).extend(forgotten)
                for key, _ in forgotten:
                    changed.pop(key, None)
        return changed

    def _reply_offline(self, user_id: str, thread_id: str, message: str) -> dict[str, Any]:
        """Đường offline xác định, theo đúng thứ tự trong hợp đồng."""

        key = self._memory_key(user_id, thread_id)
        changed = self._update_profile(user_id, message)                 # 1-2. extract + persist
        self.compact_memory.append(key, "user", message)                 # 3. append user
        prompt_tokens = self._estimate_prompt_context_tokens(user_id, key)  # 4. đo prompt
        if any(is_question(s) for s in split_sentences(message)):        # 5. response
            response = self._offline_response(user_id, key, message)
        else:
            response = acknowledge(changed)
        self.compact_memory.append(key, "assistant", response)           # 6. append assistant
        turn_tokens = estimate_tokens(message) + estimate_tokens(response)
        self.thread_tokens[thread_id] = self.thread_tokens.get(thread_id, 0) + turn_tokens
        self.thread_prompt_tokens[thread_id] = self.thread_prompt_tokens.get(thread_id, 0) + prompt_tokens
        return {
            "response": response,
            "prompt_tokens": prompt_tokens,
            "turn_tokens": turn_tokens,
            "profile_updates": changed,
            "mode": "offline",
        }

    def _estimate_prompt_context_tokens(self, user_id: str, thread_id: str) -> int:
        """system + User.md + summary + recent messages (message hiện tại đã nằm trong recent, đếm một lần)."""

        ctx = self.compact_memory.context(thread_id)
        return (
            estimate_tokens(SYSTEM_PROMPT)
            + estimate_tokens(self.profile_store.read_text(user_id))
            + estimate_tokens(str(ctx["summary"]))
            + sum(estimate_tokens(m["content"]) for m in ctx["messages"])  # type: ignore[union-attr]
        )

    def _offline_response(self, user_id: str, thread_id: str, message: str) -> str:
        """Trả lời câu hỏi recall chỉ từ hồ sơ bền vững (giá trị hiện tại, không liệt kê giá trị cũ)."""

        answer = compose_answer(message, self.profile_store.facts(user_id))
        if self._decay:
            self._decay.observe_read(user_id, requested_fields(message))
        return answer

    def _maybe_build_langchain_agent(self):
        """TUỲ CHỌN (bonus live mode) — bỏ qua được nếu chỉ làm offline.

        Wire a live agent with tools and compact middleware.

        High-level design:
        - `build_chat_model(self.config.model)` for the selected provider
        - `InMemorySaver` for short-term thread state
        - tool to read `User.md`
        - tool to write/edit `User.md`
        - dynamic prompt that injects profile memory
        - summarization middleware for long threads
        """

        raise NotImplementedError
