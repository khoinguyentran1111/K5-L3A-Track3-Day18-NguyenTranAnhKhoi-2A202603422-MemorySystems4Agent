from __future__ import annotations

import unicodedata
from dataclasses import replace
from pathlib import Path

import pytest

from agent_advanced import AdvancedAgent
from agent_baseline import BaselineAgent
from config import load_config
from memory_store import (
    CompactMemoryManager,
    MemoryDecayPolicy,
    UserProfileStore,
    estimate_tokens,
    extract_profile_updates,
)


def norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def ask(agent, user: str, thread: str, message: str) -> str:
    result = agent.reply(user, thread, message)
    assert isinstance(result, dict) and isinstance(result["response"], str)
    return norm(result["response"])


def make_config(tmp_path: Path, **overrides):
    """Config cô lập cho test: state trong tmp_path, ngưỡng compact nhỏ để compact xảy ra nhanh."""

    config = load_config(tmp_path)
    values = {
        "state_dir": tmp_path / "state",
        "compact_threshold_tokens": 80,
        "compact_keep_messages": 2,
        "live_mode": False,
    }
    values.update(overrides)
    config = replace(config, **values)
    config.state_dir.mkdir(parents=True, exist_ok=True)
    return config


# ---------------------------------------------------------------------------
# 4 test cốt lõi (CP5)
# ---------------------------------------------------------------------------


def test_user_markdown_read_write_edit(tmp_path: Path) -> None:
    """User.md tạo/đọc/sửa được, edit chỉ thay một lần, hai user không lẫn file, ID độc hại không thoát root."""

    config = make_config(tmp_path)
    store = UserProfileStore(config.state_dir / "profiles")
    assert store.read_text("khoi") == "" and store.file_size("khoi") == 0

    path = store.write_text("khoi", "Đà Lạt, Đà Lạt\n")
    assert path.name == "User.md" and path.exists()
    assert store.edit_text("khoi", "Đà Lạt", "Cần Thơ") is True
    assert store.read_text("khoi") == "Cần Thơ, Đà Lạt\n"  # chỉ lần xuất hiện đầu tiên
    assert store.edit_text("khoi", "Hải Phòng", "x") is False
    assert store.file_size("khoi") == len("Cần Thơ, Đà Lạt\n".encode("utf-8"))

    # helper có cấu trúc: upsert thay đúng dòng fact, giữ nội dung khác
    assert store.upsert_fact("khoi", "location", "Cần Thơ") is True
    assert store.upsert_fact("khoi", "location", "Vũng Tàu") is True
    assert store.facts("khoi")["location"] == "Vũng Tàu"
    assert "cần thơ, đà lạt" in norm(store.read_text("khoi"))  # nội dung tự do không bị xoá
    assert norm(store.read_text("khoi")).count("- location") == 1

    # tách user + ID không an toàn
    store.write_text("Khoi", "hoa thường khác nhau")
    assert store.path_for("Khoi") != store.path_for("khoi")
    assert store.read_text("khoi") != store.read_text("Khoi")
    for unsafe in ("../../etc/passwd", "..\\..\\x", "C:/Windows", "con"):
        assert store.path_for(unsafe).resolve().is_relative_to(store.root_dir.resolve())

    # Advanced agent ghi hồ sơ thật lên đĩa, instance mới đọc lại được
    agent = AdvancedAgent(config, force_offline=True)
    agent.reply("an", "t1", "Mình tên là Bảo Trâm. Mình sống ở Quy Nhơn.")
    reloaded = UserProfileStore(config.state_dir / "profiles").facts("an")
    assert reloaded["name"] == "Bảo Trâm" and reloaded["location"] == "Quy Nhơn"


def test_compact_trigger(tmp_path: Path) -> None:
    """Thread dài phải compact: giữ đúng recent, summary kế thừa fact cũ, counter tách theo thread."""

    config = make_config(tmp_path)
    manager = CompactMemoryManager(config.compact_threshold_tokens, config.compact_keep_messages)
    manager.append("long", "user", "Mình tên là Thảo Vy và đang sống ở Vinh.")
    assert manager.compaction_count("long") == 0  # chưa vượt ngưỡng thì không compact
    texts = [f"Đoạn log dài số {i}. " + "dữ liệu nhiễu " * 40 for i in range(8)]
    for text in texts:
        manager.append("long", "user", text)

    ctx = manager.context("long")
    assert manager.compaction_count("long") >= 2 and ctx["compactions"] == manager.compaction_count("long")
    assert ctx["messages"] == [{"role": "user", "content": t} for t in texts[-2:]]
    summary = norm(ctx["summary"])
    assert "thảo vy" in summary and "vinh" in summary  # fact từ lần compact đầu vẫn còn
    replaced = sum(estimate_tokens(t) for t in texts[:-2]) + estimate_tokens("Mình tên là Thảo Vy và đang sống ở Vinh.")
    assert estimate_tokens(ctx["summary"]) < replaced  # summary thật sự ngắn hơn phần bị thay

    manager.append("other", "user", "thread khác")
    assert manager.compaction_count("other") == 0
    assert manager.context("other")["summary"] == ""

    # Advanced agent cũng compact trên thread dài và đếm đúng theo thread
    agent = AdvancedAgent(config, force_offline=True)
    for text in texts:
        agent.reply("u", "agent-long", text)
    assert agent.compaction_count("agent-long") > 0
    assert agent.compaction_count("never-used") == 0


def test_cross_session_recall(tmp_path: Path) -> None:
    """Advanced nhớ qua instance + thread mới, cập nhật correction, bỏ nhiễu; Baseline quên ở thread mới."""

    config = make_config(tmp_path)
    advanced = AdvancedAgent(config, force_offline=True)
    baseline = BaselineAgent(config, force_offline=True)
    turns = [
        "Chào bạn, mình tên là Hoàng Yến.",
        "Mình đang sống ở Hải Phòng và làm data engineer.",
        "Mình đính chính: mình không còn ở Hải Phòng nữa, giờ chuyển sang sống ở Cần Thơ.",
        "Tuần sau mình đi công tác ở Singapore, chỉ ba ngày thôi.",
        "Có lúc mình đùa là sẽ làm designer, nhưng nghề thật vẫn là data engineer.",
        "Mình có còn ở Hải Phòng không?",
    ]
    for turn in turns:
        advanced.reply("yen", "old-thread", turn)
        baseline.reply("yen", "old-thread", turn)

    # Baseline vẫn nhớ trong thread cũ, nhưng quên ở thread mới
    assert "hoàng yến" in ask(baseline, "yen", "old-thread", "Mình tên gì?")
    assert "hoàng yến" not in ask(baseline, "yen", "new-thread", "Mình tên gì?")
    assert baseline.memory_file_size("yen") == 0

    restarted = AdvancedAgent(config, force_offline=True)
    answer = ask(restarted, "yen", "brand-new", "Nhắc lại giúp mình tên, nơi ở hiện tại và nghề nghiệp hiện tại.")
    assert "hoàng yến" in answer and "cần thơ" in answer and "data engineer" in answer
    for stale in ("hải phòng", "singapore", "designer"):
        assert stale not in answer

    # user khác không thấy hồ sơ của Yến, kể cả khi dùng trùng thread id
    other = ask(restarted, "minh", "brand-new", "Mình tên gì và đang ở đâu?")
    assert "hoàng yến" not in other and "cần thơ" not in other


def test_compact_reduces_prompt_load_on_long_thread(tmp_path: Path) -> None:
    """Trên thread dài, prompt của Advanced (profile + summary + recent) nhỏ hơn hẳn Baseline (toàn lịch sử)."""

    config = make_config(tmp_path)
    baseline = BaselineAgent(config, force_offline=True)
    advanced = AdvancedAgent(config, force_offline=True)
    first = "Mình tên là Quốc Huy, mình sống ở Đà Lạt."
    baseline.reply("huy", "long", first)
    advanced.reply("huy", "long", first)
    per_turn_base, per_turn_adv = [], []
    for i in range(30):
        text = f"Ghi chú vận hành số {i}: " + "pipeline chạy lại, log dài, cảnh báo latency. " * 8
        per_turn_base.append(baseline.reply("huy", "long", text)["prompt_tokens"])
        per_turn_adv.append(advanced.reply("huy", "long", text)["prompt_tokens"])

    assert advanced.compaction_count("long") > 0 and baseline.compaction_count("long") == 0
    assert 0 < advanced.prompt_token_usage("long") < baseline.prompt_token_usage("long") / 3
    # Baseline tăng tuyến tính theo lượt, Advanced gần như phẳng sau khi compact
    assert per_turn_base[-1] > per_turn_base[0] * 10
    assert per_turn_adv[-1] < per_turn_adv[5] * 1.5
    # token hội thoại (user + assistant) không phụ thuộc memory: hai agent gần như bằng nhau
    assert abs(advanced.token_usage("long") - baseline.token_usage("long")) < 0.1 * baseline.token_usage("long")
    # dù đã compact, fact ở đầu thread vẫn trả lời được ở thread mới
    answer = ask(advanced, "huy", "fresh", "Mình tên gì và đang sống ở đâu?")
    assert "quốc huy" in answer and "đà lạt" in answer


# ---------------------------------------------------------------------------
# Ca bổ sung ngoài dataset
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message, expected",
    [
        ("Tôi là Minh Khoa, sống tại Quảng Ngãi.", {"name": "Minh Khoa", "location": "Quảng Ngãi"}),
        ("Gọi mình là Bảo nhé.", {"name": "Bảo"}),
        ("Mình là MLOps engineer.", {"profession": "MLOps engineer"}),
        ("Mình nuôi một con mèo tên Mướp.", {"pet": "mèo tên Mướp"}),
    ],
)
def test_extraction_other_phrasings(message: str, expected: dict[str, str]) -> None:
    facts = extract_profile_updates(message)
    for key, value in expected.items():
        assert facts.get(key) == value


@pytest.mark.parametrize(
    "message",
    [
        "Mình làm việc với một product manager ở Hà Nội.",  # địa điểm của người khác
        "Chiều nay mình sẽ viết phần reflection cho sinh viên.",  # "sinh viên" không phải nghề của user
        "Nếu sau này mình nhắc lại Đà Nẵng thì đừng lấy làm nơi ở.",  # giả định
        "Lúc đầu mình nói ở Huế.",  # thông tin quá khứ
        "Bạn thử nhớ lại xem đồ uống yêu thích của mình là gì.",  # yêu cầu nhắc lại, không có dấu ?
    ],
)
def test_extraction_rejects_noise(message: str) -> None:
    facts = extract_profile_updates(message)
    assert "location" not in facts and "profession" not in facts and "favorite_drink" not in facts


def test_bonus_confidence_threshold_filters_hedged_facts(tmp_path: Path) -> None:
    """B1: câu dè dặt ("đang cân nhắc chuyển sang ...") có confidence 0.4.

    Ngưỡng 0.7 (mặc định) không ghi đè nơi ở thật; ngưỡng 0.0 thì ghi đè — so sánh trước/sau.
    """

    turns = ["Mình đang sống ở Huế.", "Mình đang cân nhắc chuyển sang Đà Lạt."]
    answers = {}
    for threshold in (0.7, 0.0):
        config = make_config(tmp_path / f"t{threshold}", confidence_threshold=threshold)
        agent = AdvancedAgent(config, force_offline=True)
        for turn in turns:
            agent.reply("u", "learn", turn)
        answers[threshold] = ask(agent, "u", "fresh", "Hiện tại mình đang ở đâu?")
    assert "huế" in answers[0.7] and "đà lạt" not in answers[0.7]
    assert "đà lạt" in answers[0.0]


def test_negation_without_new_value_removes_stale_fact(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agent = AdvancedAgent(config, force_offline=True)
    agent.reply("u", "learn", "Mình làm backend engineer.")
    agent.reply("u", "learn", "Mình không còn làm backend engineer nữa.")
    answer = ask(agent, "u", "fresh", "Mình làm nghề gì?")
    assert "backend engineer" not in answer and "chưa có thông tin" in answer


# ---------------------------------------------------------------------------
# Bonus B2 — memory decay có kiểm soát (đồng hồ logic = số message user, xác định)
# ---------------------------------------------------------------------------

NEUTRAL = "Hôm nay mình đọc thêm vài tài liệu."  # không chứa fact nào -> chỉ làm đồng hồ chạy


def _decay_agent(tmp_path: Path, policy: MemoryDecayPolicy | None) -> AdvancedAgent:
    agent = AdvancedAgent(make_config(tmp_path), force_offline=True)
    agent.set_decay_policy(policy)
    return agent


def test_bonus_decay_time_forgets_soft_fact_keeps_protected(tmp_path: Path) -> None:
    """Trước/sau: không decay thì nhớ hết; TTL=3 thì quên đồ uống/thú cưng nhưng KHÔNG quên tên/nơi ở/nghề."""

    learn = ["Mình tên là Thu Hà, mình sống ở Hội An và làm data engineer.",
             "Đồ uống yêu thích là trà gừng.", "Mình nuôi một con mèo tên Mun."]
    question = "Nhắc lại giúp mình tên, nơi ở, nghề, đồ uống yêu thích và mình nuôi con gì."
    answers = {}
    for label, policy in (("off", None), ("ttl3", MemoryDecayPolicy(3, reinforce_on_read=False))):
        agent = _decay_agent(tmp_path / label, policy)
        for turn in learn + [NEUTRAL] * 5:
            agent.reply("ha", "learn", turn)
        answers[label] = ask(agent, "ha", "fresh", question)
        if policy:
            assert {k for k, _ in agent.forgotten["ha"]} == {"favorite_drink", "pet"}
            assert "trà gừng" not in norm(agent.profile_store.read_text("ha"))
    assert "trà gừng" in answers["off"] and "mèo" in answers["off"]
    assert "trà gừng" not in answers["ttl3"] and "mèo" not in answers["ttl3"]
    for core in ("thu hà", "hội an", "data engineer"):  # fact được bảo vệ vẫn còn
        assert core in answers["off"] and core in answers["ttl3"]


def test_bonus_decay_frequency_extends_lifetime_per_item(tmp_path: Path) -> None:
    """Tần suất: mục được nhắc 3 lần sống 3×TTL; mục chỉ nhắc 1 lần bị quên, các mục khác trong cùng field giữ lại."""

    agent = _decay_agent(tmp_path, MemoryDecayPolicy(3, reinforce_on_read=False))
    agent.reply("u", "t", "Mình muốn bạn trả lời ngắn gọn, rõ ý.")
    agent.reply("u", "t", "Hãy trả lời ngắn gọn nhé.")
    agent.reply("u", "t", "Mình vẫn muốn câu trả lời ngắn gọn.")
    for _ in range(4):
        agent.reply("u", "t", NEUTRAL)
    style = agent.profile_store.facts("u")["response_style"]
    assert style == "ngắn gọn"  # "rõ ý" (count=1, sống 3 lượt) đã bị quên, "ngắn gọn" (count=3, sống 9 lượt) còn
    assert ("response_style", "rõ ý") in agent.forgotten["u"]
    for _ in range(6):
        agent.reply("u", "t", NEUTRAL)
    assert "response_style" not in agent.profile_store.facts("u")  # cuối cùng cũng hết hạn


def test_bonus_decay_reinforce_on_read_and_restart(tmp_path: Path) -> None:
    """Fact được hỏi tới định kỳ không bị quên; đồng hồ + metadata nằm trên đĩa nên sống qua instance mới."""

    results = {}
    for reinforce in (False, True):
        policy = MemoryDecayPolicy(3, reinforce_on_read=reinforce)
        agent = _decay_agent(tmp_path / str(reinforce), policy)
        agent.reply("u", "learn", "Mình nuôi một con mèo tên Mun.")
        for step in range(3):
            agent.reply("u", "learn", NEUTRAL)
            agent.reply("u", "learn", NEUTRAL)
            # tạo instance mới giữa chừng: decay phải dùng metadata đã lưu, không reset đồng hồ
            agent = _decay_agent(tmp_path / str(reinforce), policy)
            results[(reinforce, step)] = "mèo" in ask(agent, "u", f"q{step}", "Mình nuôi con gì?")
        assert agent._decay.load("u")["clock"] == 10
    assert results[(False, 0)] and not results[(False, 2)]  # không củng cố: quên sau TTL
    assert all(results[(True, s)] for s in range(3))  # củng cố khi đọc: vẫn nhớ


def test_bonus_decay_is_deterministic_and_off_by_default(tmp_path: Path) -> None:
    agent = AdvancedAgent(make_config(tmp_path / "default"), force_offline=True)
    assert agent.decay_policy is None and agent.decay_meta_size("u") == 0
    runs = []
    for i in range(2):
        a = _decay_agent(tmp_path / f"run{i}", MemoryDecayPolicy(2))
        for turn in ["Đồ uống yêu thích là trà gừng.", NEUTRAL, NEUTRAL, NEUTRAL, "Mình thích uống gì?"]:
            last = a.reply("u", "t", turn)["response"]
        runs.append((last, a.profile_store.read_text("u"), a._decay.load("u")))
    assert runs[0] == runs[1]
