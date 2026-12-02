from __future__ import annotations

import hashlib
import json
import os
import math
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from config import DEFAULT_CONFIDENCE_THRESHOLD
from vi_text import find_known_locations, normalize_text, split_sentences

# Schema gợi ý (CHO SẴN): các field mà câu hỏi recall trong `lab/raw-data/` cần tới.
# Không bắt buộc lưu đúng dạng key-value này (lưu câu khẳng định nguyên văn rồi truy xuất
# theo từ khoá cũng được); tách fact thành field có cấu trúc là hướng bonus "Entity extraction".
PROFILE_FIELDS = {
    "name": "Tên",
    "location": "Nơi ở hiện tại",
    "profession": "Nghề nghiệp hiện tại",
    "response_style": "Style trả lời mong muốn",
    "interests": "Mối quan tâm kỹ thuật",
    "favorite_drink": "Đồ uống yêu thích",
    "favorite_food": "Món ăn yêu thích",
    "pet": "Thú cưng",
}

# Field phụ do bài làm thêm vào (không thuộc schema gợi ý).
EXTRA_FIELDS = {"hobbies": "Sở thích khác"}
ALL_FIELDS = {**PROFILE_FIELDS, **EXTRA_FIELDS}
# Các field dạng danh sách: fact mới được gộp thay vì ghi đè.
LIST_FIELDS = {"interests", "hobbies", "response_style"}
MAX_LIST_ITEMS = 8


# ---------------------------------------------------------------------------
# Token estimator (dùng chung cho mọi agent và benchmark)
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """Ước lượng token xác định: ceil(số ký tự sau strip / 4), 0 cho chuỗi rỗng.

    Đếm theo ký tự Unicode (không theo byte) nên tiếng Việt có dấu không bị phạt gấp đôi.
    Đây là xấp xỉ để so sánh tương đối giữa hai agent, không phải tokenizer của model thật.
    """

    stripped = (text or "").strip()
    if not stripped:
        return 0
    return max(1, math.ceil(len(stripped) / 4))


# ---------------------------------------------------------------------------
# Persistent profile: một User.md cho mỗi user
# ---------------------------------------------------------------------------

_SAFE_USER_ID = re.compile(r"^[a-z0-9_-]{1,64}$")
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_FACT_LINE = re.compile(r"^- (?P<key>[a-z_]+)(?: \([^)]*\))?: (?P<value>.*)$")
PROFILE_HEADER = "# User.md — hồ sơ bền vững\n\n## Facts\n"


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").casefold()


@dataclass
class UserProfileStore:
    """Persistent storage cho `User.md`: `<root_dir>/<user-dir>/User.md`.

    - ID an toàn (chữ thường, số, `_`, `-`) dùng trực tiếp làm tên thư mục.
    - ID khác (có `/`, `\\`, `..`, `:`, chữ hoa, dấu...) được slug hoá và gắn hash SHA-256 của ID gốc,
      phân tách bằng dấu `.` (ký tự không có trong ID an toàn) nên hai user khác nhau không bao giờ
      dùng chung file, kể cả trên file system không phân biệt hoa/thường.
    - Đường dẫn cuối luôn được kiểm tra nằm trong `root_dir`.
    """

    root_dir: Path

    def __post_init__(self) -> None:
        self.root_dir = Path(self.root_dir)

    def _dir_name(self, user_id: str) -> str:
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string")
        if _SAFE_USER_ID.match(user_id) and user_id not in _WINDOWS_RESERVED:
            return user_id
        ascii_text = unicodedata.normalize("NFKD", user_id).encode("ascii", "ignore").decode("ascii")
        slug = re.sub(r"[^a-z0-9_-]+", "-", ascii_text.lower()).strip("-_")[:40] or "user"
        digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:12]
        return f"{slug}.{digest}"

    def path_for(self, user_id: str) -> Path:
        root = self.root_dir.resolve()
        path = (root / self._dir_name(user_id) / "User.md").resolve()
        if not path.is_relative_to(root):  # phòng thủ thêm, về lý thuyết không xảy ra
            raise ValueError(f"unsafe user id: {user_id!r}")
        return path

    def read_text(self, user_id: str) -> str:
        path = self.path_for(user_id)
        if not path.exists():
            return ""
        return path.read_bytes().decode("utf-8")

    def write_text(self, user_id: str, content: str) -> Path:
        path = self.path_for(user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Ghi byte để Windows không tự đổi "\n" thành "\r\n" (file_size phải khớp nội dung).
        path.write_bytes(content.encode("utf-8"))
        return path

    def edit_text(self, user_id: str, search_text: str, replacement: str) -> bool:
        if not search_text:
            return False
        content = self.read_text(user_id)
        if search_text not in content:
            return False
        self.write_text(user_id, content.replace(search_text, replacement, 1))
        return True

    def file_size(self, user_id: str) -> int:
        path = self.path_for(user_id)
        return path.stat().st_size if path.exists() else 0

    # --- helper có cấu trúc trên nền markdown -------------------------------

    def facts(self, user_id: str) -> dict[str, str]:
        """Đọc các dòng `- key (Nhãn): value` trong User.md thành dict."""

        result: dict[str, str] = {}
        for line in self.read_text(user_id).splitlines():
            match = _FACT_LINE.match(line.strip())
            if match:
                result[match.group("key")] = match.group("value").strip()
        return result

    def upsert_fact(self, user_id: str, key: str, value: str) -> bool:
        """Thêm hoặc thay một fact; giữ nguyên mọi nội dung khác của file. Trả về True nếu file đổi."""

        value = normalize_text(value)
        if not value:
            return False
        new_line = _render_fact_line(key, value)
        content = self.read_text(user_id)
        for line in content.splitlines():
            match = _FACT_LINE.match(line.strip())
            if match and match.group("key") == key:
                if line.strip() == new_line:
                    return False
                return self.edit_text(user_id, line, new_line)
        if not content:
            content = PROFILE_HEADER
        elif "## Facts" not in content:
            content = content.rstrip("\n") + "\n\n## Facts\n"
        elif not content.endswith("\n"):
            content += "\n"
        self.write_text(user_id, content + new_line + "\n")
        return True

    def remove_fact(self, user_id: str, key: str) -> bool:
        content = self.read_text(user_id)
        for line in content.splitlines(keepends=True):
            match = _FACT_LINE.match(line.strip())
            if match and match.group("key") == key:
                return self.edit_text(user_id, line, "")
        return False


def _render_fact_line(key: str, value: str) -> str:
    label = ALL_FIELDS.get(key)
    return f"- {key} ({label}): {value}" if label else f"- {key}: {value}"


def merge_fact(key: str, old: str | None, new: str) -> str:
    """Field danh sách được gộp (giữ thứ tự, bỏ trùng); field đơn: giá trị mới thay giá trị cũ."""

    if key not in LIST_FIELDS or not old:
        return new
    items = [x.strip() for x in old.split(",") if x.strip()]
    seen = {_norm(x) for x in items}
    for item in (x.strip() for x in new.split(",")):
        if item and _norm(item) not in seen:
            items.append(item)
            seen.add(_norm(item))
    return ", ".join(items[:MAX_LIST_ITEMS])


# ---------------------------------------------------------------------------
# Fact extraction (heuristic, offline, xác định)
# ---------------------------------------------------------------------------

_REQUEST_PATTERN = re.compile(
    r"\b(?:nhắc lại|nhớ lại|tóm tắt|kể lại)\s+(?:giúp|cho|xem|ngắn|về|đi)\b"
    r"|^(?:bạn\s+)?có\s+(?:biết|nhớ)\b"
    r"|^(?:bạn\s+)?(?:hãy\s+|thử\s+)?(?:nhắc lại|nhớ lại|tóm tắt|kể lại)\b(?!\s+lần)"
    r"|\b(?:là gì|tên gì|làm gì|nghề gì|con gì|ở đâu|thế nào|ra sao|bao nhiêu|đâu mới là)\b",
    re.IGNORECASE,
)


def is_question(sentence: str) -> bool:
    """Câu hỏi hoặc yêu cầu nhắc lại (không phải lời khẳng định) -> không được lưu thành fact."""

    text = normalize_text(sentence)
    if not text:
        return False
    if text.endswith("?"):
        return True
    return bool(_REQUEST_PATTERN.search(_norm(text)))


_CLAUSE_SPLIT = re.compile(r"\s*[,;:]\s*|\s+(?:chứ|nhưng|tuy nhiên|mặc dù|dù|song)\s+", re.IGNORECASE)
_HYPOTHETICAL = re.compile(r"^(?:nếu|giả sử|lỡ như|lỡ|giả như)\b", re.IGNORECASE)
_JOKE = re.compile(r"\b(?:đùa|giỡn|nói vui|chọc)\b", re.IGNORECASE)
_AFFIRM = re.compile(r"\b(?:vẫn là|vẫn làm|vẫn ở|vẫn sống|thật ra|thực ra|thực sự|hiện tại|bây giờ|giờ)\b", re.IGNORECASE)
_TRIP_NOISE = re.compile(
    r"\b(?:họp|công tác|du lịch|đi chơi|ghé|thăm|hội thảo|bay ra|bay vào|bay sang|quá cảnh|nghỉ dưỡng)\b",
    re.IGNORECASE,
)
_PAST = re.compile(r"\b(?:lúc đầu|ban đầu|trước đây|trước kia|trước đó|hồi trước|ngày trước|từng|đã từng|cũ)\b", re.IGNORECASE)
_HEDGE = re.compile(
    r"\b(?:hình như|có lẽ|chắc là|có thể sẽ|có thể|đang cân nhắc|cân nhắc|dự định|(?<!ổn )định(?! cư)|sắp|sẽ|muốn|mơ ước|ước gì|hay là)\b",
    re.IGNORECASE,
)
_THIRD_PARTY = re.compile(
    r"\b(?:bạn (?:của )?(?:mình|tôi|em)|vợ|chồng|bố|mẹ|ba mình|má mình|anh trai|chị gái|em trai|em gái|sếp|đồng nghiệp|người yêu|team|nhóm)\b",
    re.IGNORECASE,
)
_NEGATION_TAIL = re.compile(
    r"\b(?:không còn|không phải|không|chẳng còn|chẳng|chưa từng|chưa bao giờ|đâu có|hết|đừng nói|đừng gọi|đừng ghi|rời|rời khỏi|từ)"
    r"(?:\s+(?:còn|phải|là|làm|sống|ở|tại|làm việc|nghề))*\s*$",
    re.IGNORECASE,
)

# Cue nơi ở phải nằm ngay trước địa danh.
_LOCATION_CUE = re.compile(
    r"(?:\b(?:sống|ở|định cư|cư trú|làm việc)\s+(?:tại\s+|ở\s+)?"
    r"|\bnơi ở(?:\s+(?:hiện tại|hiện nay|bây giờ|mới))?(?:\s+của\s+(?:mình|tôi|em))?\s+(?:là|:)\s*"
    r"|\b(?:chuyển|dọn|cập nhật|đổi)\b.*\b(?:sang|về|đến|tới|ra|vào)\s+(?:sống\s+|ở\s+)?"
    r"|\btừ\s+.+\bsang\s+)$",
    re.IGNORECASE,
)
# Địa danh ngoài danh sách KNOWN_LOCATIONS: chỉ nhận cụm viết hoa ngay sau cue cư trú mạnh.
_UNKNOWN_PLACE_AFTER = re.compile(r"\b(?:ở|tại)\s+(\S+(?:\s+\S+){0,3})")
_UNKNOWN_PLACE_CUE = re.compile(r"(?:\bsống\s+(?:ở|tại)|(?<!làm việc )\bở|\btại|\bđịnh cư\s+(?:ở|tại))\s*$", re.IGNORECASE)

_ROLE_EN = (
    "engineer|developer|dev|manager|scientist|designer|analyst|architect|researcher|consultant|intern|tester"
    "|specialist|officer|founder|freelancer|administrator|admin|lead"
)
_ROLE_VI = (
    r"kỹ sư(?: phần mềm| dữ liệu| AI| hệ thống| điện| xây dựng| cơ khí)?|lập trình viên|giáo viên|giảng viên|bác sĩ|y tá"
    r"|điều dưỡng|kế toán|luật sư|nhà thiết kế|nhà nghiên cứu|sinh viên|kiến trúc sư|dược sĩ|nhà báo|phóng viên"
    r"|quản lý sản phẩm|chuyên viên [^\s,.;]+"
)
_ROLE_PATTERN = re.compile(rf"(?<![\w-])(?:{_ROLE_VI}|(?:[A-Za-z0-9+#./-]+\s+){{0,3}}(?:{_ROLE_EN}))(?![\w-])", re.IGNORECASE)
_ROLE_STOPWORDS = {"sang", "cho", "va", "tu", "ve", "la", "lam", "thi", "o", "nay", "con", "nhu", "the", "voi", "a", "an", "as", "is", "am", "i"}
_ROLE_BLOCK_PREFIX = re.compile(
    r"\b(?:tuyển|thuê|phỏng vấn|gặp|nói chuyện với|làm việc với|hỏi|cùng|với)\s+(?:\S+\s+){0,2}$", re.IGNORECASE
)
# Nghề chỉ được nhận khi có cue công việc ngay trước ("làm", "là", "nghề", "chuyển sang"...).
_ROLE_CUE = re.compile(r"\b(?:làm|là|nghề|nghiệp|sang|như)(?:\s+(?:một|1|nghề|việc|công việc))?\s+$", re.IGNORECASE)
# Địa danh gắn với người khác ("làm việc với một PM ở Hà Nội") không phải nơi ở của user.
_LOCATION_OTHER_PERSON = re.compile(
    r"\b(?:(?:làm việc|nói chuyện|họp|gặp gỡ|hợp tác)\s+với|gặp|đối tác|khách hàng)\b", re.IGNORECASE
)

_NAME_CUE = re.compile(
    r"(?:^|\b(?:mình|tôi|em|tớ)\s+)tên(?:\s+(?:của\s+)?(?:mình|tôi|em|tớ))?\s+(?:là\s+|:\s*)?(?P<rest>.+)$"
    r"|\bgọi\s+(?:mình|tôi|em|tớ)\s+là\s+(?P<rest2>.+)$"
    r"|^(?:mình|tôi|em|tớ)\s+là\s+(?P<rest3>.+)$",
    re.IGNORECASE,
)

_STYLE_TRIGGER = re.compile(r"trả lời|giải thích|style|trình bày|phong cách", re.IGNORECASE)
_STYLE_PREF = re.compile(r"\b(?:muốn|thích|hãy|nên|ưu tiên|giữ|style|cứ|mong|cần)\b", re.IGNORECASE)

_DRINK_WORDS = re.compile(r"\b(?:cà phê|cafe|coffee|trà|nước ép|nước|sinh tố|bia|rượu|sữa|matcha|cacao|soda|latte)\b", re.IGNORECASE)
_FOOD_WORDS = re.compile(r"\b(?:mì|phở|bún|cơm|bánh|lẩu|gỏi|chè|xôi|pizza|sushi|cháo|hủ tiếu|nem|bò|gà)\b", re.IGNORECASE)
_TECH_TERMS = {
    "python", "ai", "ml", "mlops", "rag", "llm", "agent", "data", "backend", "frontend", "devops", "cloud", "kubernetes",
    "docker", "java", "javascript", "typescript", "rust", "go", "golang", "c++", "sql", "evaluation", "benchmark",
    "memory", "async", "react", "node", "markdown", "linux", "deep", "machine", "nlp", "vision", "pytorch", "tensorflow",
}
_INTEREST_CUE = re.compile(
    r"\b(?:mình|tôi|em|tớ)(?:\s+(?:vẫn|rất|cũng|còn|đang|luôn|khá))*\s+(?:thích|mê|đam mê|quan tâm(?:\s+nhiều)?(?:\s+(?:đến|tới))?)\s+(?P<items>.+)$",
    re.IGNORECASE,
)
_ITEM_CUT = re.compile(r"(?:^|\s+)(?:vì|để|khi|nhưng|hơn là|hơn|nên|do|mà)\s+.*$", re.IGNORECASE)
_ITEM_DROP = re.compile(r"\b(?:này|đó|kia|ấy|trả lời|giải thích|trình bày|ví dụ|câu|cách|kiểu|gì|nào)\b", re.IGNORECASE)

_VALUE_CUT = re.compile(r"\s+(?:nhưng|vì|để|như cũ|mỗi|và mình|nhé|nha|nữa|đó)\b.*$", re.IGNORECASE)
_DRINK_PATTERN = re.compile(
    r"\b(?:đồ uống|thức uống|nước uống)(?:\s+(?:yêu thích|ưa thích|ruột|khoái|tủ))?(?:\s+của\s+(?:mình|tôi|em))?"
    r"(?:\s+(?:vẫn|hiện tại|bây giờ|luôn))?\s+(?:là|:)\s*(?P<v>[^,.;!?]+)"
    r"|\bthích uống\s+(?P<v2>[^,.;!?]+)",
    re.IGNORECASE,
)
_FOOD_PATTERN = re.compile(
    r"\b(?:món ăn|đồ ăn|món)\s+(?:yêu thích|ưa thích|ruột|khoái khẩu|tủ)(?:\s+của\s+(?:mình|tôi|em))?"
    r"(?:\s+(?:vẫn|hiện tại|bây giờ|luôn))?\s+(?:là|:)\s*(?P<v>[^,.;!?]+)"
    r"|\bthích ăn\s+(?P<v2>[^,.;!?]+)",
    re.IGNORECASE,
)
_PET_PATTERN = re.compile(
    r"(?<!không )(?<!không còn )(?<!từng )\bnuôi\s+(?:một|1|hai|2|ba|3)?\s*(?:con|bé|chú|em|cô)?\s*(?P<v>[^,.;!?]+)",
    re.IGNORECASE,
)

CONFIDENCE_STRONG = 0.95
CONFIDENCE_NORMAL = 0.8
CONFIDENCE_WEAK = 0.75
CONFIDENCE_HEDGED = 0.4


@dataclass
class ProfileAnalysis:
    """Kết quả phân tích một message.

    - `candidates`: field -> (giá trị, độ tin cậy 0..1); câu sau ghi đè câu trước.
    - `retractions`: field -> giá trị người dùng phủ định ("không còn ở Đà Nẵng").
    """

    candidates: dict[str, tuple[str, float]] = field(default_factory=dict)
    retractions: dict[str, str] = field(default_factory=dict)

    def updates(self, min_confidence: float = DEFAULT_CONFIDENCE_THRESHOLD) -> dict[str, str]:
        return {k: v for k, (v, conf) in self.candidates.items() if conf >= min_confidence}


def _clauses(sentence: str) -> list[str]:
    return [c.strip() for c in _CLAUSE_SPLIT.split(sentence) if c and c.strip()]


def _clean_value(value: str) -> str:
    value = _VALUE_CUT.sub("", normalize_text(value))
    return value.strip(" .,:;!?\"'“”")


def _clause_blocked(clause: str, sentence_has_joke: bool) -> bool:
    if _HYPOTHETICAL.search(clause) or _JOKE.search(clause):
        return True
    return sentence_has_joke and not _AFFIRM.search(clause)


def _extract_name(clause: str) -> str | None:
    match = _NAME_CUE.search(clause)
    if not match:
        return None
    rest = match.group("rest") or match.group("rest2") or match.group("rest3") or ""
    tokens: list[str] = []
    for raw in rest.split():
        token = raw.strip(".,;:!?\"'“”()")
        if not token or not token[0].isupper():
            break
        tokens.append(token)
        if raw[-1:] in ".,;:!?" or len(tokens) == 4:
            break
    if not tokens:
        return None
    name = " ".join(tokens)
    if match.group("rest3") is not None:
        # "Mình là X": chỉ là tên nếu X không phải nghề ("Mình là MLOps engineer").
        if _ROLE_PATTERN.search(rest[: len(name) + 30]):
            return None
    return name


def _location_candidates(clause: str) -> list[tuple[str, int]]:
    clause = normalize_text(clause)
    found = {pos: name for name, pos in find_known_locations(clause)}
    for match in _UNKNOWN_PLACE_AFTER.finditer(clause):
        start = match.start(1)
        if any(abs(start - pos) < 2 for pos in found) or not _UNKNOWN_PLACE_CUE.search(clause[:start]):
            continue
        if _ROLE_PATTERN.match(clause, start):
            continue
        tokens: list[str] = []
        for raw in match.group(1).split():
            token = raw.strip(".,;:!?\"'“”()")
            if not token or not token[0].isupper() or (token.isascii() and sum(c.isupper() for c in token) > 1):
                break
            tokens.append(token)
            if raw[-1:] in ".,;:!?":
                break
        if tokens:
            found[start] = " ".join(tokens)
    return sorted(((name, pos) for pos, name in found.items()), key=lambda x: x[1])


def _analyze_clause(clause: str, sentence_has_joke: bool, analysis: ProfileAnalysis) -> None:
    lowered = clause.casefold()

    name = _extract_name(clause)
    if name and not _HYPOTHETICAL.search(clause) and not _JOKE.search(clause):
        analysis.candidates["name"] = (name, CONFIDENCE_STRONG)

    blocked = _clause_blocked(clause, sentence_has_joke)

    # --- nơi ở ---
    for loc, pos in _location_candidates(clause):
        prefix = clause[:pos]
        if _NEGATION_TAIL.search(prefix) and not re.search(r"\bsang\s*$", prefix, re.IGNORECASE):
            if not blocked:
                analysis.retractions["location"] = loc
            continue
        if not _LOCATION_CUE.search(prefix):
            continue
        if (
            blocked
            or _TRIP_NOISE.search(lowered)
            or _PAST.search(prefix)
            or _THIRD_PARTY.search(prefix)
            or _LOCATION_OTHER_PERSON.search(prefix)
        ):
            continue
        conf = CONFIDENCE_HEDGED if _HEDGE.search(prefix) else CONFIDENCE_NORMAL
        if re.search(r"\b(?:sống|nơi ở|chuyển|đính chính|vẫn ở|đang ở|hiện ở|định cư)\b", prefix, re.IGNORECASE) and conf > CONFIDENCE_HEDGED:
            conf = CONFIDENCE_STRONG
        analysis.candidates["location"] = (loc, conf)

    # --- nghề nghiệp ---
    for match in _ROLE_PATTERN.finditer(clause):
        role = _trim_role(match.group(0))
        if not role:
            continue
        prefix = clause[: match.start() + (len(match.group(0)) - len(role))]
        if _NEGATION_TAIL.search(prefix):
            if not blocked:
                analysis.retractions["profession"] = role
            continue
        if not _ROLE_CUE.search(prefix):
            continue
        if blocked or _PAST.search(prefix) or _THIRD_PARTY.search(prefix) or _ROLE_BLOCK_PREFIX.search(prefix):
            continue
        conf = CONFIDENCE_HEDGED if _HEDGE.search(prefix) else CONFIDENCE_NORMAL
        if re.search(r"\b(?:làm|nghề|là|chuyển sang|công việc)\b", prefix, re.IGNORECASE) and conf > CONFIDENCE_HEDGED:
            conf = CONFIDENCE_STRONG
        analysis.candidates["profession"] = (role, conf)


def _trim_role(text: str) -> str:
    """Bỏ từ tiếng Việt không dấu đứng trước role ("sang MLOps engineer" -> "MLOps engineer")."""

    tokens = text.split()
    while len(tokens) > 1:
        head = unicodedata.normalize("NFKD", tokens[0]).encode("ascii", "ignore").decode().lower()
        if head in _ROLE_STOPWORDS:
            tokens.pop(0)
        else:
            break
    return " ".join(tokens).strip()


def _style_features(sentence: str) -> list[str]:
    s = sentence.casefold()
    features: list[str] = []
    bullet = re.search(r"(\d+)\s*bullet", s)
    if bullet:
        features.append(f"{bullet.group(1)} bullet")
    elif "bullet" in s:
        features.append("dạng bullet")
    if re.search(r"ngắn gọn|\bngắn\b|\bgọn\b|không .*lan man|đừng lan man", s):
        features.append("ngắn gọn")
    if "rõ ý" in s:
        features.append("rõ ý")
    if "có cấu trúc" in s:
        features.append("có cấu trúc")
    if "ví dụ thực chiến" in s:
        features.append("có ví dụ thực chiến")
    elif "ví dụ thực tế" in s:
        features.append("có ví dụ thực tế")
    if "trade-off" in s or "đánh đổi" in s:
        features.append("nhấn trade-off")
    if "định lượng" in s:
        features.append("có định lượng")
    return features


def _interest_items(sentence: str) -> list[str]:
    match = _INTEREST_CUE.search(sentence)
    if not match or re.search(r"\bkhông\s+(?:thích|mê|quan tâm)\b", sentence, re.IGNORECASE):
        return []
    text = _ITEM_CUT.sub("", match.group("items")).strip(" .!?")
    items = []
    for raw in re.split(r",\s*|\s+và\s+|\s+hoặc\s+", text):
        item = re.sub(r"^(?:và|cả|các|những|về)\s+", "", raw.strip(" .,!?"), flags=re.IGNORECASE)
        if not item or len(item.split()) > 4 or _ITEM_DROP.search(item):
            continue
        items.append(item)
    return items


def _is_tech(item: str) -> bool:
    tokens = re.findall(r"[\w+#.-]+", item)
    if any(t.casefold() in _TECH_TERMS for t in tokens):
        return True
    return any(t.isascii() and t[:1].isupper() for t in tokens)


def analyze_profile_message(message: str) -> ProfileAnalysis:
    """Phân tích message thành fact ứng viên + phủ định. Câu hỏi/yêu cầu nhắc lại bị bỏ qua."""

    analysis = ProfileAnalysis()
    for sentence in split_sentences(message):
        if is_question(sentence):
            continue
        has_joke = bool(_JOKE.search(sentence))
        for clause in _clauses(sentence):
            _analyze_clause(clause, has_joke, analysis)

        # style trả lời (gộp đặc trưng)
        if _STYLE_TRIGGER.search(sentence) and _STYLE_PREF.search(sentence):
            features = _style_features(sentence)
            if features:
                old = analysis.candidates.get("response_style", ("", 0))[0]
                analysis.candidates["response_style"] = (merge_fact("response_style", old, ", ".join(features)), CONFIDENCE_STRONG)

        # sở thích / mối quan tâm / đồ uống / món ăn trong danh sách "mình thích ..."
        for item in _interest_items(sentence):
            if _DRINK_WORDS.search(item):
                analysis.candidates.setdefault("favorite_drink", (item, CONFIDENCE_WEAK))
            elif _FOOD_WORDS.search(item):
                analysis.candidates.setdefault("favorite_food", (item, CONFIDENCE_WEAK))
            else:
                key = "interests" if _is_tech(item) else "hobbies"
                old = analysis.candidates.get(key, ("", 0))[0]
                analysis.candidates[key] = (merge_fact(key, old, item), CONFIDENCE_NORMAL)

        if not _HYPOTHETICAL.search(sentence):
            for key, pattern in (("favorite_drink", _DRINK_PATTERN), ("favorite_food", _FOOD_PATTERN)):
                match = pattern.search(sentence)
                if match:
                    value = _clean_value(match.group("v") or match.group("v2") or "")
                    if value and _norm(value) not in {"gì", "nào"}:
                        analysis.candidates[key] = (value, CONFIDENCE_STRONG)
            pet = _PET_PATTERN.search(sentence)
            if pet and not _JOKE.search(sentence):
                value = _clean_value(pet.group("v"))
                if value:
                    analysis.candidates["pet"] = (value, CONFIDENCE_STRONG)

    # Một field vừa được khẳng định giá trị mới thì phủ định cùng message chỉ là "bỏ giá trị cũ".
    for key in list(analysis.retractions):
        if key in analysis.candidates:
            del analysis.retractions[key]
    return analysis


def extract_profile_updates(message: str) -> dict[str, str]:
    """Chuyển văn bản người dùng thành fact ổn định (field -> giá trị) có độ tin cậy >= ngưỡng mặc định.

    Quy tắc chính (chi tiết trong `analyze_profile_message`):
    1. Tách câu; bỏ câu hỏi và câu yêu cầu nhắc lại.
    2. Tách mệnh đề theo `,` `;` `:` `chứ` `nhưng`; bỏ mệnh đề giả định ("Nếu..."), câu đùa,
       nơi đi họp/công tác, thông tin quá khứ ("lúc đầu", "trước đây") và người thứ ba.
    3. Địa danh chỉ là nơi ở khi có cue ngay trước ("sống ở", "đang ở", "chuyển sang", "nơi ở ... là").
       Phủ định ("không còn ở X") không bao giờ thành fact.
    4. Câu sau trong cùng message ghi đè câu trước (correction thắng).
    """

    return analyze_profile_message(message).updates()


# ---------------------------------------------------------------------------
# Trả lời offline từ fact (dùng chung cho Baseline và Advanced)
# ---------------------------------------------------------------------------

_FIELD_QUERIES = {
    "name": r"\btên\b",
    "location": r"\bở\b|sống|nơi ở|địa điểm|thành phố",
    "profession": r"nghề|làm gì|công việc|\bjob\b",
    "response_style": r"style|kiểu trả lời|cách trả lời|trả lời như|phong cách",
    "interests": r"quan tâm|sở thích|thích gì",
    "hobbies": r"sở thích",
    "favorite_drink": r"uống",
    "favorite_food": r"\bmón\b|ăn gì|đồ ăn",
    "pet": r"nuôi|thú cưng|con gì|\bpet\b",
}
_OVERVIEW_QUERY = re.compile(r"là ai|mô tả|tóm tắt|giới thiệu|\bbiết\b.*\bkhông\b", re.IGNORECASE)


def requested_fields(question: str) -> list[str]:
    q = _norm(question)
    fields = [key for key, pattern in _FIELD_QUERIES.items() if re.search(pattern, q)]
    if not fields and _OVERVIEW_QUERY.search(q):
        fields = ["name", "location", "profession", "interests"]
    return fields


def compose_answer(message: str, facts: dict[str, str]) -> str:
    """Sinh câu trả lời ngắn, dạng bullet, chỉ dùng giá trị hiện tại trong `facts`."""

    questions = [s for s in split_sentences(message) if is_question(s)]
    fields = requested_fields(" ".join(questions) or message)
    if not fields:
        known = [k for k in ALL_FIELDS if facts.get(k)]
        if not known:
            return "Mình chưa có thông tin đã lưu để trả lời câu này."
        fields = known[:4]
    lines = []
    for key in fields:
        value = facts.get(key)
        label = ALL_FIELDS.get(key, key)
        lines.append(f"- {label}: {value}" if value else f"- {label}: chưa có thông tin")
    return "\n".join(lines)


def acknowledge(updates: dict[str, str]) -> str:
    if not updates:
        return "Đã ghi nhận."
    parts = [f"{ALL_FIELDS.get(k, k)} = {v}" for k, v in updates.items()]
    return "Đã ghi nhận: " + "; ".join(parts) + "."


def facts_from_messages(messages: list[dict[str, str]], min_confidence: float = DEFAULT_CONFIDENCE_THRESHOLD) -> dict[str, str]:
    """Dựng fact từ chuỗi message user theo thứ tự thời gian (dùng cho memory trong một thread)."""

    facts: dict[str, str] = {}
    for msg in messages:
        if msg.get("role") != "user":
            continue
        apply_analysis(facts, analyze_profile_message(msg.get("content", "")), min_confidence)
    return facts


def apply_analysis(facts: dict[str, str], analysis: ProfileAnalysis, min_confidence: float) -> dict[str, str]:
    """Áp dụng phân tích vào dict fact trong RAM; trả về các field đã đổi."""

    changed: dict[str, str] = {}
    for key, value in analysis.updates(min_confidence).items():
        merged = merge_fact(key, facts.get(key), value)
        if facts.get(key) != merged:
            facts[key] = merged
            changed[key] = merged
    for key, value in analysis.retractions.items():
        if facts.get(key) and _norm(facts[key]) == _norm(value):
            del facts[key]
    return changed


# ---------------------------------------------------------------------------
# Compact memory
# ---------------------------------------------------------------------------

NOTE_CHARS = 70


def _note_for(message: dict[str, str]) -> str | None:
    if message.get("role") != "user":
        return None
    sentences = split_sentences(message.get("content", ""))
    if not sentences:
        return None
    # Chọn câu "giàu thông tin" nhất: nhiều tên riêng (từ viết hoa không đứng đầu câu) và số.
    best = max(sentences, key=lambda s: (_information_score(s), -sentences.index(s)))
    return best if len(best) <= NOTE_CHARS else best[: NOTE_CHARS - 1].rstrip() + "…"


def _information_score(sentence: str) -> int:
    tokens = sentence.split()[1:]
    return sum(1 for t in tokens if t[:1].isupper() or any(c.isdigit() for c in t))


def _render_summary(facts: dict[str, str], notes: list[str], compacted: int) -> str:
    lines = [f"[Tóm tắt {compacted} message cũ]"]
    if facts:
        lines.append("Facts: " + "; ".join(f"{ALL_FIELDS.get(k, k)}={v}" for k, v in facts.items()))
    if notes:
        lines.append("Notes: " + " | ".join(notes))
    return "\n".join(lines)


def _fold(facts: dict[str, str], notes: list[str], messages: list[dict[str, str]], max_items: int) -> tuple[dict[str, str], list[str]]:
    facts = dict(facts)
    notes = list(notes)
    for msg in messages:
        if msg.get("role") == "user":
            apply_analysis(facts, analyze_profile_message(msg.get("content", "")), DEFAULT_CONFIDENCE_THRESHOLD)
        note = _note_for(msg)
        if note and note not in notes:
            notes.append(note)
    return facts, notes[-max_items:] if max_items > 0 else []


def summarize_messages(messages: list[dict[str, str]], max_items: int = 6) -> str:
    """Tóm tắt heuristic, có giới hạn độ dài:

    - `Facts`: fact ổn định trích từ message user (giá trị mới nhất thắng, phủ định xoá giá trị cũ).
    - `Notes`: câu đầu (cắt ~70 ký tự) của tối đa `max_items` message user gần nhất.
    Độ dài bị chặn bởi số field và `max_items`, nên summary không phình theo độ dài lịch sử.
    """

    if not messages:
        return ""
    facts, notes = _fold({}, [], messages, max_items)
    return _render_summary(facts, notes, len(messages))


@dataclass
class CompactMemoryManager:
    """Compact memory theo thread.

    Mỗi thread giữ `messages` (recent), `summary`, `compactions`. Sau mỗi `append`, nếu
    estimate(summary) + estimate(messages) > `threshold_tokens` và còn nhiều hơn `keep_messages`
    message, toàn bộ phần cũ (trừ `keep_messages` message cuối) được gộp vào summary.
    Summary mới kế thừa fact/notes của summary trước (lưu dạng có cấu trúc trong state) nên
    nén nhiều lần không làm mất fact cũ.
    """

    threshold_tokens: int
    keep_messages: int
    state: dict[str, dict[str, object]] = field(default_factory=dict)
    max_notes: int = 6

    def _thread(self, thread_id: str) -> dict[str, object]:
        if thread_id not in self.state:
            self.state[thread_id] = {
                "messages": [],
                "summary": "",
                "compactions": 0,
                "_facts": {},
                "_notes": [],
                "_compacted_messages": 0,
            }
        return self.state[thread_id]

    def context_tokens(self, thread_id: str) -> int:
        ctx = self.state.get(thread_id)
        if not ctx:
            return 0
        return estimate_tokens(str(ctx["summary"])) + sum(estimate_tokens(m["content"]) for m in ctx["messages"])  # type: ignore[index]

    def append(self, thread_id: str, role: str, content: str) -> None:
        ctx = self._thread(thread_id)
        messages: list[dict[str, str]] = ctx["messages"]  # type: ignore[assignment]
        messages.append({"role": role, "content": content})
        keep = max(0, int(self.keep_messages))
        if self.context_tokens(thread_id) <= self.threshold_tokens or len(messages) <= keep:
            return
        old, recent = messages[: len(messages) - keep], messages[len(messages) - keep :]
        facts, notes = _fold(ctx["_facts"], ctx["_notes"], old, self.max_notes)  # type: ignore[arg-type]
        ctx["_facts"], ctx["_notes"] = facts, notes
        ctx["_compacted_messages"] = int(ctx["_compacted_messages"]) + len(old)  # type: ignore[arg-type]
        ctx["summary"] = _render_summary(facts, notes, int(ctx["_compacted_messages"]))  # type: ignore[arg-type]
        ctx["messages"] = list(recent)
        ctx["compactions"] = int(ctx["compactions"]) + 1  # type: ignore[arg-type]

    def context(self, thread_id: str) -> dict[str, object]:
        ctx = self.state.get(thread_id)
        if not ctx:
            return {"messages": [], "summary": "", "compactions": 0}
        return {
            "messages": [dict(m) for m in ctx["messages"]],  # type: ignore[union-attr]
            "summary": str(ctx["summary"]),
            "compactions": int(ctx["compactions"]),  # type: ignore[arg-type]
        }

    def compaction_count(self, thread_id: str) -> int:
        ctx = self.state.get(thread_id)
        return int(ctx["compactions"]) if ctx else 0  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Bonus B2 — Memory decay có kiểm soát
# ---------------------------------------------------------------------------

PROTECTED_FIELDS = frozenset({"name", "location", "profession"})
DECAY_META_FILE = "memory_meta.json"


@dataclass(frozen=True)
class MemoryDecayPolicy:
    """Chính sách quên fact theo đồng hồ logic (số lượt user của từng user), không dùng giờ thật.

    - Mỗi fact (với field danh sách: mỗi mục) có `last_seen` và `count` (số lần được xác nhận).
    - Tuổi thọ = `ttl_turns × min(count, max_multiplier)`: fact được nhắc nhiều sống lâu hơn (tần suất).
    - Fact có `clock - last_seen > tuổi thọ` bị xoá khỏi User.md (thời gian).
    - `reinforce_on_read`: fact được dùng để trả lời một câu hỏi cũng tính là một lần xác nhận.
    - `protected_fields` không bao giờ decay (danh tính/fact cốt lõi: tên, nơi ở, nghề) — chỉ đổi qua correction.
    """

    ttl_turns: int
    max_multiplier: int = 4
    reinforce_on_read: bool = True
    protected_fields: frozenset[str] = PROTECTED_FIELDS

    def lifetime(self, count: int) -> int:
        return self.ttl_turns * max(1, min(int(count), self.max_multiplier))


def decay_policy_from_env() -> MemoryDecayPolicy | None:
    """`MEMORY_DECAY_TTL_TURNS` > 0 bật decay (mặc định tắt); `MEMORY_DECAY_REINFORCE_ON_READ=0` tắt củng cố khi đọc."""

    try:
        ttl = int(os.getenv("MEMORY_DECAY_TTL_TURNS", "0") or 0)
    except ValueError:
        return None
    if ttl <= 0:
        return None
    reinforce = (os.getenv("MEMORY_DECAY_REINFORCE_ON_READ", "1") or "1").strip().lower() not in {"0", "false", "no", "off"}
    return MemoryDecayPolicy(ttl_turns=ttl, reinforce_on_read=reinforce)


def _items_of(key: str, value: str) -> list[str]:
    if key in LIST_FIELDS:
        return [x.strip() for x in value.split(",") if x.strip()]
    return [value.strip()] if value.strip() else []


class MemoryDecayTracker:
    """Lưu metadata decay trong `<user-dir>/memory_meta.json` (cạnh User.md, không đưa vào prompt).

    Cấu trúc: {"clock": int, "facts": {field: {item_casefold: {"value", "last_seen", "count"}}}}
    """

    def __init__(self, store: UserProfileStore, policy: MemoryDecayPolicy) -> None:
        self.store = store
        self.policy = policy

    def meta_path(self, user_id: str) -> Path:
        return self.store.path_for(user_id).with_name(DECAY_META_FILE)

    def load(self, user_id: str) -> dict:
        path = self.meta_path(user_id)
        if not path.exists():
            return {"clock": 0, "facts": {}}
        return json.loads(path.read_bytes().decode("utf-8"))

    def save(self, user_id: str, meta: dict) -> None:
        path = self.meta_path(user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))

    def meta_size(self, user_id: str) -> int:
        path = self.meta_path(user_id)
        return path.stat().st_size if path.exists() else 0

    def _reinforce(self, meta: dict, key: str, items: list[str]) -> None:
        if key in self.policy.protected_fields:
            return
        bucket = meta["facts"].setdefault(key, {})
        if key not in LIST_FIELDS:
            # field đơn: giá trị khác = fact mới (correction) -> đếm lại từ 1
            old = next(iter(bucket.values()), None)
            if not items:
                return
            if old is None or _norm(old["value"]) != _norm(items[0]):
                bucket.clear()
                bucket[_norm(items[0])] = {"value": items[0], "last_seen": meta["clock"], "count": 1}
                return
            old["last_seen"] = meta["clock"]
            old["count"] += 1
            return
        for item in items:
            entry = bucket.setdefault(_norm(item), {"value": item, "last_seen": meta["clock"], "count": 0})
            entry["last_seen"] = meta["clock"]
            entry["count"] += 1

    def observe_turn(self, user_id: str, confirmed: dict[str, str]) -> list[tuple[str, str]]:
        """Một lượt user: tăng đồng hồ, củng cố fact vừa được xác nhận, rồi quét decay. Trả về các mục bị quên."""

        meta = self.load(user_id)
        meta["clock"] = int(meta.get("clock", 0)) + 1
        for key, value in confirmed.items():
            self._reinforce(meta, key, _items_of(key, value))
        forgotten = self._sweep(user_id, meta)
        self.save(user_id, meta)
        return forgotten

    def observe_read(self, user_id: str, fields: list[str]) -> None:
        """Củng cố khi đọc: fact được dùng để trả lời câu hỏi tính là một lần xác nhận."""

        if not self.policy.reinforce_on_read:
            return
        facts = self.store.facts(user_id)
        meta = self.load(user_id)
        touched = False
        for key in fields:
            if facts.get(key) and key not in self.policy.protected_fields:
                for item in _items_of(key, facts[key]):
                    entry = meta["facts"].setdefault(key, {}).get(_norm(item))
                    if entry:
                        entry["last_seen"] = meta["clock"]
                        entry["count"] += 1
                        touched = True
        if touched:
            self.save(user_id, meta)

    def _sweep(self, user_id: str, meta: dict) -> list[tuple[str, str]]:
        clock = meta["clock"]
        forgotten: list[tuple[str, str]] = []
        for key, value in self.store.facts(user_id).items():
            if key in self.policy.protected_fields:
                continue
            bucket = meta["facts"].setdefault(key, {})
            kept: list[str] = []
            for item in _items_of(key, value):
                # fact có sẵn trong User.md nhưng chưa có metadata (ví dụ ghi tay): bắt đầu tính từ bây giờ
                entry = bucket.setdefault(_norm(item), {"value": item, "last_seen": clock, "count": 1})
                if clock - entry["last_seen"] > self.policy.lifetime(entry["count"]):
                    forgotten.append((key, item))
                    del bucket[_norm(item)]
                else:
                    kept.append(item)
            if len(kept) == len(_items_of(key, value)):
                continue
            if kept:
                self.store.upsert_fact(user_id, key, ", ".join(kept))
            else:
                self.store.remove_fact(user_id, key)
                meta["facts"].pop(key, None)
        # Dọn metadata của mục không còn trong User.md (bị correction/retraction/gộp giới hạn).
        current = self.store.facts(user_id)
        for key in list(meta["facts"]):
            alive = {_norm(x) for x in _items_of(key, current.get(key, ""))}
            meta["facts"][key] = {k: v for k, v in meta["facts"][key].items() if k in alive}
            if not meta["facts"][key]:
                del meta["facts"][key]
        return forgotten
