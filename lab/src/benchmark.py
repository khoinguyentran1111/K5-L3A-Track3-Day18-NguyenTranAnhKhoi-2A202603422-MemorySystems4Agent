from __future__ import annotations

import json
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from tabulate import tabulate

from agent_advanced import AdvancedAgent
from agent_baseline import BaselineAgent
from config import load_config
from memory_store import MemoryDecayPolicy, estimate_tokens

COLUMNS = (
    "Agent",
    "Agent tokens only",
    "Prompt tokens processed",
    "Cross-session recall",
    "Response quality",
    "Memory growth (bytes)",
    "Compactions",
)

_DONT_KNOW = ("chưa có thông tin", "không biết", "không nhớ", "không rõ")


@dataclass
class BenchmarkRow:
    agent_name: str
    agent_tokens_only: int
    prompt_tokens_processed: int
    recall_score: float
    response_quality: float
    memory_growth_bytes: int
    compactions: int
    # Chi tiết từng câu recall (không in trong bảng chính, dùng cho log/đối chiếu).
    details: list[dict[str, Any]] = field(default_factory=list, compare=False, repr=False)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").casefold()


def load_conversations(path: Path) -> list[dict[str, Any]]:
    """Đọc dataset JSON (list conversation) ở UTF-8, không sửa nội dung."""

    with Path(path).open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError(f"{path} must contain a JSON list of conversations")
    return data


def recall_points(answer: str, expected: list[str]) -> float:
    """1.0 nếu có đủ mọi chuỗi kỳ vọng, 0.5 nếu có một phần, 0.0 nếu không có (expected rỗng = 0)."""

    if not expected:
        return 0.0
    normalized = _norm(answer)
    hits = sum(1 for item in expected if _norm(item) in normalized)
    if hits == len(expected):
        return 1.0
    return 0.5 if hits else 0.0


def heuristic_quality(answer: str, expected: list[str]) -> float:
    """Heuristic 0–5 cho mode offline (KHÔNG phải đánh giá ngữ nghĩa của model thật):

    - 3.0 × tỉ lệ chuỗi kỳ vọng xuất hiện (coverage, khác recall 0/0.5/1 vì tính theo tỉ lệ)
    - +1.0 nếu câu trả lời ngắn gọn (≤ 80 token ước lượng), +0.5 nếu ≤ 160
    - +1.0 nếu trả lời dứt khoát: không chứa cụm "chưa có thông tin"/"không biết"/"không nhớ"/"không rõ"
    Chuỗi rỗng = 0. Kết quả được chặn trong [0, 5].
    """

    if not (answer or "").strip():
        return 0.0
    normalized = _norm(answer)
    coverage = (sum(1 for item in expected if _norm(item) in normalized) / len(expected)) if expected else 0.0
    tokens = estimate_tokens(answer)
    concise = 1.0 if tokens <= 80 else 0.5 if tokens <= 160 else 0.0
    decisive = 0.0 if any(phrase in normalized for phrase in _DONT_KNOW) else 1.0
    return round(max(0.0, min(5.0, 3.0 * coverage + concise + decisive)), 4)


def run_agent_benchmark(agent_name: str, agent, conversations: list[dict[str, Any]], config) -> BenchmarkRow:
    """Chạy một agent trên toàn bộ suite theo giao thức thống nhất.

    1. Mỗi conversation: nạp `turns` vào training thread riêng.
    2. Ngay sau đó hỏi từng câu recall trong một thread MỚI riêng (chưa có message nào).
       Agent chỉ nhận `question`; `expected_contains` chỉ dùng trong hàm chấm.
    3. Cộng token / prompt / compaction của TẤT CẢ training + recall threads.
    4. Memory growth = tổng (size sau - size trước) của mọi user trong suite.
    """

    user_ids = list(dict.fromkeys(conv["user_id"] for conv in conversations))
    size_before = {user: agent.memory_file_size(user) for user in user_ids}
    threads: list[str] = []
    recall_scores: list[float] = []
    quality_scores: list[float] = []
    details: list[dict[str, Any]] = []

    for index, conv in enumerate(conversations):
        user_id = conv["user_id"]
        conv_id = conv.get("id", f"conv-{index}")
        train_thread = f"{agent_name}:{index:03d}:{conv_id}:train"
        threads.append(train_thread)
        for turn in conv["turns"]:
            agent.reply(user_id, train_thread, turn)

        for q_index, item in enumerate(conv.get("recall_questions", [])):
            recall_thread = f"{agent_name}:{index:03d}:{conv_id}:recall:{q_index}"
            threads.append(recall_thread)
            answer = agent.reply(user_id, recall_thread, item["question"])["response"]
            expected = list(item.get("expected_contains", []))
            score = recall_points(answer, expected)
            quality = heuristic_quality(answer, expected)
            recall_scores.append(score)
            quality_scores.append(quality)
            details.append({"conversation": conv_id, "question": item["question"], "answer": answer, "recall": score, "quality": quality})

    return BenchmarkRow(
        agent_name=agent_name,
        agent_tokens_only=sum(agent.token_usage(t) for t in threads),
        prompt_tokens_processed=sum(agent.prompt_token_usage(t) for t in threads),
        recall_score=round(sum(recall_scores) / len(recall_scores), 4) if recall_scores else 0.0,
        response_quality=round(sum(quality_scores) / len(quality_scores), 4) if quality_scores else 0.0,
        memory_growth_bytes=sum(agent.memory_file_size(u) - size_before[u] for u in user_ids),
        compactions=sum(agent.compaction_count(t) for t in threads),
        details=details,
    )


def format_rows(rows: list[BenchmarkRow]) -> str:
    table = [
        [
            row.agent_name,
            row.agent_tokens_only,
            row.prompt_tokens_processed,
            f"{row.recall_score:.3f}",
            f"{row.response_quality:.2f}",
            row.memory_growth_bytes,
            row.compactions,
        ]
        for row in rows
    ]
    return tabulate(table, headers=list(COLUMNS), tablefmt="github", disable_numparse=True)


def _suite_stats(conversations: list[dict[str, Any]]) -> str:
    turns = sum(len(c["turns"]) for c in conversations)
    questions = sum(len(c.get("recall_questions", [])) for c in conversations)
    return f"{len(conversations)} conversation / {turns} lượt / {questions} câu recall"


def run_suite(name: str, conversations: list[dict[str, Any]], base_config) -> list[BenchmarkRow]:
    """Mỗi suite (và mỗi agent trong suite) dùng thư mục state tạm mới, tự xoá khi xong."""

    rows: list[BenchmarkRow] = []
    with tempfile.TemporaryDirectory(prefix=f"day18-{name.lower()}-") as tmp:
        for agent_name, agent_cls in (("Baseline", BaselineAgent), ("Advanced", AdvancedAgent)):
            suite_config = replace(base_config, state_dir=Path(tmp) / agent_name.lower())
            suite_config.state_dir.mkdir(parents=True, exist_ok=True)
            agent = agent_cls(suite_config, force_offline=True)
            rows.append(run_agent_benchmark(agent_name, agent, conversations, suite_config))
    return rows


def _format_details(rows: list[BenchmarkRow]) -> str:
    lines = []
    by_agent = {row.agent_name: row.details for row in rows}
    baseline, advanced = by_agent.get("Baseline", []), by_agent.get("Advanced", [])
    for i, item in enumerate(advanced):
        base_score = baseline[i]["recall"] if i < len(baseline) else float("nan")
        lines.append(f"- [{item['conversation']}] Baseline={base_score:.1f} Advanced={item['recall']:.1f} | {item['question']}")
        lines.append("    Advanced: " + item["answer"].replace("\n", " "))
    return "\n".join(lines)


DECAY_POLICIES = (None, *(MemoryDecayPolicy(ttl, reinforce_on_read=r) for ttl in (10, 20, 40) for r in (False, True)))


def run_decay_ablation(name: str, conversations: list[dict[str, Any]], base_config) -> str:
    """Bonus B2: cùng giao thức benchmark, chỉ đổi chính sách decay của Advanced (state tạm mới mỗi lần)."""

    table = []
    for policy in DECAY_POLICIES:
        with tempfile.TemporaryDirectory(prefix=f"day18-decay-{name.lower()}-") as tmp:
            suite_config = replace(base_config, state_dir=Path(tmp))
            agent = AdvancedAgent(suite_config, force_offline=True)
            agent.set_decay_policy(policy)
            row = run_agent_benchmark("Advanced", agent, conversations, suite_config)
            users = list(dict.fromkeys(c["user_id"] for c in conversations))
            forgotten = [item for u in users for item in agent.forgotten.get(u, [])]
            missed = sorted({d["conversation"] for d in row.details if d["recall"] < 1})
            table.append([
                "off" if policy is None else f"TTL={policy.ttl_turns}",
                "-" if policy is None else ("yes" if policy.reinforce_on_read else "no"),
                f"{row.recall_score:.3f}",
                row.prompt_tokens_processed,
                row.memory_growth_bytes,
                sum(agent.decay_meta_size(u) for u in users),
                len(forgotten),
                ", ".join(missed) or "-",
            ])
    headers = ["Decay", "Reinforce on read", "Cross-session recall", "Prompt tokens processed",
               "User.md growth (bytes)", "Decay meta (bytes)", "Items forgotten", "Recall < 1 at"]
    return tabulate(table, headers=headers, tablefmt="github", disable_numparse=True)


def main() -> None:
    """Chạy hai suite Standard + Long-Context Stress và in hai bảng so sánh Baseline/Advanced.

    `--decay`: in thêm bảng ablation bonus B2 (Advanced với các chính sách memory decay).
    """

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    root = Path(__file__).resolve().parents[2]
    config = load_config(root)
    if "--decay" in sys.argv[1:]:
        print("Bonus B2 — memory decay ablation (Advanced, offline; clock = số message user của từng user;")
        print("lifetime = TTL × min(số lần xác nhận, 4); name/location/profession được bảo vệ, không decay)")
        for name, path in (("Standard", root / "lab/raw-data/conversations.json"),
                           ("Stress", root / "lab/raw-data/advanced_long_context.json")):
            conversations = load_conversations(path)
            print(f"\n## {name} — {path.name} ({_suite_stats(conversations)})\n")
            print(run_decay_ablation(name, conversations, config))
        return
    suites = (
        ("Standard", root / "lab/raw-data/conversations.json"),
        ("Stress", root / "lab/raw-data/advanced_long_context.json"),
    )
    print(
        f"Day18 memory benchmark (offline, compact_threshold_tokens={config.compact_threshold_tokens}, "
        f"compact_keep_messages={config.compact_keep_messages}, confidence_threshold={config.confidence_threshold})"
    )
    for name, path in suites:
        conversations = load_conversations(path)
        rows = run_suite(name, conversations, config)
        title = "Standard benchmark" if name == "Standard" else "Long-Context Stress benchmark"
        print(f"\n## {title} — {path.name} ({_suite_stats(conversations)})\n")
        print(format_rows(rows))
        print("\nRecall từng câu:")
        print(_format_details(rows))


if __name__ == "__main__":
    main()
