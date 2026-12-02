# Báo cáo cá nhân — Day18 Track3: Memory Systems for AI Agent

## Thông tin và cách tái hiện

- Họ và tên: Nguyễn Trần Anh Khôi
- MSSV: 2A202603422
- Repo: <https://github.com/khoinguyentran1111/K5-L3A-Track3-Day18-NguyenTranAnhKhoi-2A202603422-MemorySystems4Agent>
- Commit code đã chạy để sinh log: `23f34d3` (các log trong `lab/results/` được sinh từ đúng commit này)
- Môi trường: Windows 11 Pro (10.0.26300), Python 3.14.7, venv chỉ cài bộ offline `lab/config/requirements.txt` (pytest 8.4.2, python-dotenv 1.0.1, tabulate 0.9.0). Không dùng API key, không gọi mạng.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r lab/config/requirements.txt
python lab/tools/check_frozen.py                      # FROZEN OK: 39/39
python lab/tools/test_lab.py lab/tests/autograder -q  # 27 passed
python lab/tools/test_lab.py lab/tests/student -q     # 19 passed
python lab/src/benchmark.py                           # 2 bảng + recall từng câu
python lab/src/benchmark.py --decay                   # bonus B2: bảng ablation memory decay
python lab/tools/test_lab.py -q                       # 66 passed (27 + 19 + 20 hạ tầng)
```

## Thiết kế CP1–CP3

**Ba lớp memory tách biệt:**

| Lớp | Nơi lưu | Vòng đời | Code |
|---|---|---|---|
| Short-term (recent) | `CompactMemoryManager.state[thread]["messages"]` | trong một thread, trên RAM | `memory_store.py` |
| Compact summary | `state[thread]["summary"]` + `_facts`/`_notes` có cấu trúc | trong một thread, trên RAM | `CompactMemoryManager.append` |
| Persistent profile | `<state_dir>/profiles/<user>/User.md` | qua instance/thread mới | `UserProfileStore` |

- **Estimator** (`estimate_tokens`): `ceil(len(text.strip()) / 4)`, 0 với chuỗi rỗng/khoảng trắng. Đếm theo ký tự Unicode (không theo byte UTF-8) để tiếng Việt có dấu không bị đếm gấp đôi. Cả hai agent và benchmark đều import cùng một hàm.
- **Định dạng `User.md`**: markdown có header và một dòng mỗi fact, dạng `- location (Nơi ở hiện tại): Huế`. `facts()` parse các dòng này. `upsert_fact()` thay đúng dòng của field qua `edit_text` (thay một lần) và giữ nguyên mọi nội dung tự do khác trong file. Các field danh sách (`interests`, `hobbies`, `response_style`) được gộp, bỏ trùng và giới hạn 8 mục. Field đơn thì giá trị mới thay giá trị cũ.
- **Bảo vệ đường dẫn** (`UserProfileStore._dir_name/path_for`): ID chỉ gồm `[a-z0-9_-]` (và không phải tên dành riêng của Windows như `con`, `nul`) được dùng trực tiếp làm tên thư mục. Mọi ID khác (`../../x`, `C:/x`, chữ hoa, có dấu) được slug hoá rồi gắn thêm `.` và 12 ký tự hex SHA-256 của ID gốc. Dấu `.` không bao giờ có trong ID an toàn nên hai user khác nhau không thể trùng file, kể cả trên file system không phân biệt hoa/thường (`Khoi` ≠ `khoi`). Cuối cùng `path_for` kiểm tra lại `is_relative_to(root)`.
- **Trích fact** (`analyze_profile_message` → `extract_profile_updates`): tách câu bằng `split_sentences`, **bỏ câu hỏi** (có `?`, hoặc chứa "là gì/ở đâu/…", hoặc là yêu cầu nhắc lại như "Nhắc lại giúp…", "Bạn thử nhớ lại xem…"), rồi tách mệnh đề theo `, ; :` và `chứ / nhưng / dù`. Mỗi mệnh đề được kiểm tra như sau:
  - *Nơi ở*: địa danh (từ `find_known_locations` hoặc cụm viết hoa sau "sống ở/tại") chỉ được nhận khi **ngay trước nó** có cue cư trú ("sống ở", "đang ở", "chuyển sang", "nơi ở hiện tại là", "từ X sang Y"). Hệ thống bỏ qua các trường hợp phủ định ("không còn ở X", được ghi thành *retraction*), quá khứ ("lúc đầu", "trước đó"), giả định ("Nếu…"), đi họp/công tác/du lịch, câu đùa, và địa điểm gắn với người khác ("làm việc với một PM ở Hà Nội").
  - *Nghề*: role phrase (`… engineer/manager/developer…`, "kỹ sư", "giáo viên"…) chỉ được nhận khi ngay trước có cue công việc ("làm", "là", "nghề", "chuyển sang"). Hệ thống bỏ qua phủ định ("không còn làm", "đừng nói"), câu đùa và người thứ ba.
  - *Tên*: "mình tên là X", "tên mình là X", "gọi mình là X", "mình là X" (chỉ nhận khi X không phải nghề). Hệ thống lấy các từ viết hoa liên tiếp, nên "corgi tên Bơ" không bị nhầm thành tên user.
  - *Style*: câu có ý định ("muốn/hãy/thích…") và nói về cách trả lời. Câu được quy về các đặc trưng chuẩn: "3 bullet", "ngắn gọn", "có ví dụ thực chiến", "nhấn trade-off"…
  - *Đồ uống / món ăn / thú cưng / mối quan tâm*: lấy từ pattern rõ ("đồ uống yêu thích là…", "nuôi một bé…") và từ danh sách sau "mình thích…". Mục trong danh sách được phân loại thành đồ uống/món ăn/kỹ thuật/sở thích khác.
- **Correction**: trong một message, câu sau ghi đè câu trước. Giữa các message, giá trị mới thay giá trị cũ trong `User.md`, nên câu trả lời chỉ chứa giá trị hiện tại, không liệt kê cả cũ lẫn mới. Phủ định không kèm giá trị mới ("Mình không còn làm backend engineer nữa.") chỉ xoá fact khi đúng là giá trị đang lưu (`remove_fact`).
- **Compact** (`CompactMemoryManager.append`): sau mỗi append, nếu `estimate(summary) + Σ estimate(recent) > threshold_tokens` và còn nhiều hơn `keep_messages` message thì mọi message trừ `keep_messages` message cuối được gộp vào summary, và `compactions += 1`. Summary được dựng lại từ state có cấu trúc của lần trước (`_facts` cộng `_notes`) nên **nén nhiều lần không mất fact cũ**. Summary gồm `Facts` (fact ổn định mới nhất) và tối đa 6 `Notes` (câu nhiều tên riêng/số nhất của các message user gần đây, cắt ở 70 ký tự). Vì vậy độ dài summary bị chặn, không tăng theo lịch sử. Ngưỡng là điều kiện kích hoạt, không phải trần cứng.
- **Baseline** (`agent_baseline.py`): mỗi thread một `SessionState`. Prompt mỗi lượt gồm system cộng toàn bộ lịch sử thread (đã gồm message hiện tại). Agent trả lời bằng fact trích từ **chính thread đó**, nên nhớ trong thread nhưng quên ở thread mới, và không bao giờ tạo `User.md`.
- **Advanced** (`agent_advanced.py::_reply_offline`) chạy theo đúng thứ tự trong hợp đồng: trích fact (lọc theo `confidence_threshold`) → ghi `User.md` → append user → đo prompt (`system + User.md + summary + recent`, message hiện tại nằm trong recent nên chỉ đếm một lần) → sinh response từ `User.md` → append assistant → cộng counter.
- **Tách user/thread**: compact memory và session dùng `thread_id` làm khoá. Nếu một user khác dùng trùng `thread_id`, user đó nhận khoá riêng `user::thread`, nên lịch sử không bao giờ trộn giữa hai người. Counter vẫn trả theo `thread_id` như interface yêu cầu.

## Hai bảng benchmark CP4

Nguồn: [`lab/results/benchmark.txt`](../../lab/results/benchmark.txt) (log còn có câu trả lời của Advanced cho từng câu recall). Cấu hình mặc định: `compact_threshold_tokens=600`, `compact_keep_messages=4`, `confidence_threshold=0.7`.

**Standard** — `conversations.json` (10 conversation / 101 lượt / 14 câu recall)

| Agent    | Agent tokens only   | Prompt tokens processed   | Cross-session recall   | Response quality   | Memory growth (bytes)   | Compactions   |
|----------|---------------------|---------------------------|------------------------|--------------------|-------------------------|---------------|
| Baseline | 2638                | 13926                     | 0.000                  | 1.00               | 0                       | 0             |
| Advanced | 2608                | 27649                     | 1.000                  | 5.00               | 673                     | 0             |

**Long-Context Stress** — `advanced_long_context.json` (1 conversation / 16 lượt / 3 câu recall)

| Agent    | Agent tokens only   | Prompt tokens processed   | Cross-session recall   | Response quality   | Memory growth (bytes)   | Compactions   |
|----------|---------------------|---------------------------|------------------------|--------------------|-------------------------|---------------|
| Baseline | 2653                | 22741                     | 0.000                  | 1.00               | 0                       | 0             |
| Advanced | 2676                | 9383                      | 1.000                  | 5.00               | 418                     | 10            |

**Cách đo:**

- **Recall** (`recall_points`): chuẩn hoá NFC + `casefold()` cho cả câu trả lời và chuỗi kỳ vọng. Có đủ mọi chuỗi được 1, có một phần được 0.5, không có được 0. `expected` rỗng được 0. Điểm của suite là trung bình mọi câu recall.
- **Response quality** (`heuristic_quality`, 0–5) = `3 × coverage + concise + decisive`, chặn trong [0, 5]:
  - `coverage` = tỉ lệ chuỗi kỳ vọng xuất hiện (khác recall vì tính liên tục, không làm tròn 0/0.5/1).
  - `concise` = 1 nếu câu trả lời ≤ 80 token ước lượng, 0.5 nếu ≤ 160, ngược lại 0. Tiêu chí này phản ánh yêu cầu "ngắn gọn" của user trong dataset.
  - `decisive` = 1 nếu câu trả lời không chứa "chưa có thông tin / không biết / không nhớ / không rõ".
  - Chuỗi rỗng được 0. Baseline đạt 1.00 vì trả lời ngắn nhưng toàn "chưa có thông tin".
  - **Giới hạn**: đây không phải đánh giá ngữ nghĩa. Heuristic không phát hiện fact cũ sai nằm cạnh fact đúng, không chấm giọng văn, và dùng lại danh sách `expected_contains` nên tương quan mạnh với recall.
- **Phạm vi cộng**: token, prompt và compaction được cộng trên **mọi** training thread và mọi recall thread (14 + 3 thread recall, mỗi câu một thread mới chưa có message). Memory growth = Σ(size sau − size trước) của mọi user trong suite. Baseline luôn bằng 0.
- **State sạch**: `run_suite` tạo `tempfile.TemporaryDirectory()` cho mỗi suite và một thư mục con riêng cho mỗi agent (`dataclasses.replace(config, state_dir=…)`), tạo agent mới với `force_offline=True`, và tự xoá state khi xong. `expected_contains` chỉ đi vào hàm chấm, agent chỉ nhận `question`.
- **Đối chiếu hai lần chạy**: tôi chạy `python lab/src/benchmark.py` hai lần liên tiếp rồi so bằng `cmp`. Hai output giống nhau từng byte, nhờ offline xác định (không random, không thời gian, state mới mỗi lần).

## Phân tích và test CP5

**Recall qua instance mới.** Advanced đọc `User.md` từ đĩa ở mỗi lượt, nên một instance mới cùng `state_dir` vẫn trả lời được (test `test_advanced_recalls_after_instance_restart` và `test_cross_session_recall`). Baseline đạt recall 0 ở cả hai suite vì mỗi câu recall chạy trong một thread mới. Đây đúng là phạm vi của within-session memory: trong thread cũ Baseline vẫn nhớ, và test cá nhân kiểm cả hai chiều.

**Vì sao Advanced tốn prompt hơn ở hội thoại ngắn (Standard: 27,649 so với 13,926, khoảng ×1.99).** Mỗi conversation chỉ ~10 lượt ngắn nên context chưa bao giờ vượt 600 token, Advanced không compact lần nào (0 compaction), và phần recent của nó gần như bằng toàn bộ lịch sử của Baseline. Đo riêng các training thread, prompt của Advanced gồm system 2,020 + **profile 12,127** + recent 11,275 = 25,422 token, so với 13,432 của Baseline. Toàn bộ chênh lệch đến từ việc gửi lại `User.md` (~105 token, tăng dần tới 673 byte) ở cả 115 lượt. Đây là "phí bảo hiểm" để đổi recall từ 0 lên 1.0. Nếu hệ thống chỉ chạy hội thoại ngắn và không cần nhớ qua phiên, Baseline rẻ hơn.

**Compact ở thread dài (Stress: 9,383 so với 22,741, giảm 58.7%).** Prompt mỗi lượt của Baseline tăng tuyến tính: 207 → 398 → … → 2,523 token ở lượt 16. Advanced bắt đầu compact từ lượt 4 rồi dao động quanh 470–700 token/lượt (10 compaction), gồm summary có giới hạn (~120 token), profile (~76 token) và 4 message recent. Tổng prompt khi lịch sử được gửi lại toàn bộ tăng theo O(n²) số lượt, còn sau compact thì xấp xỉ O(n). Hội thoại càng dài thì lợi thế càng lớn. "Agent tokens only" của hai agent gần như bằng nhau (2,653 so với 2,676; Standard 2,638 so với 2,608) vì cột này chỉ đo user + assistant một lần, không phụ thuộc kiến trúc memory. Chênh lệch nhỏ đến từ độ dài câu xác nhận ("Đã ghi nhận: …").

**Memory growth.** `User.md` tăng 673 byte (Standard, 9 field) và 418 byte (Stress, 5 field). Hồ sơ tăng theo số *field* chứ không theo số lượt, vì correction ghi đè tại chỗ và danh sách bị chặn 8 mục. Tuy vậy `response_style` gộp dần lên 7 đặc trưng ở Standard. Đây là ví dụ file memory phình ra: khi decay tắt (mặc định), một preference cũ (ví dụ "rõ ý") sẽ không bao giờ mất đi. Bonus B2 bên dưới đo đánh đổi khi bật decay.

**Rủi ro và giới hạn còn lại:**

- *Fact sai được ghi bền vững*: extractor là heuristic tiếng Việt. Một cách nói lạ (ví dụ "nhà mình giờ ở Huế" không có cue "sống/đang ở") có thể bị bỏ sót, và một câu ngoài dự kiến có thể bị ghi sai. Một fact sai một khi đã vào `User.md` sẽ xuất hiện ở mọi phiên sau, nên sai lầm ở đây đắt hơn ở Baseline.
- *Summary mất thông tin*: Notes chỉ giữ 6 câu gần nhất (đã chọn câu nhiều tên riêng/số nhất). Ở Stress, các tin đầu (X-59, WMO, BC energy) đã rời khỏi Notes khi tới lượt cuối. Fact ổn định vẫn còn nhờ phần `Facts` và `User.md`, nhưng chi tiết nội dung cũ thì không.
- *So khớp chuỗi*: recall 1.0 chỉ nghĩa là các chuỗi kỳ vọng có mặt. Ví dụ câu trả lời "Thú cưng: corgi tên Bơ" khớp "corgi", nhưng nếu agent liệt kê cả "Huế, Đà Nẵng" thì vẫn đạt 1.0 dù sai nghĩa. Vì vậy test correction của tôi luôn assert thêm rằng giá trị cũ **không** xuất hiện.
- *Offline*: response dạng bullet từ fact, không phải LLM thật. Token là ước lượng ký tự/4, không phải hoá đơn API.

**Test cá nhân** ([`lab/tests/student/test_agents.py`](../../lab/tests/student/test_agents.py), log [`pytest-student.txt`](../../lab/results/pytest-student.txt): 19 passed). Dữ liệu trong test đều nằm ngoài dataset: tên, user ID, địa danh và nghề khác.

1. `test_user_markdown_read_write_edit`: kiểm tra đọc file chưa có, ghi, edit chỉ thay lần đầu, edit không thấy trả False, `file_size` theo byte UTF-8, `upsert_fact` thay đúng dòng và giữ nội dung tự do, `Khoi` và `khoi` không dùng chung file, 4 ID độc hại không thoát root, và Advanced ghi hồ sơ thật lên đĩa.
2. `test_compact_trigger`: chưa vượt ngưỡng thì không compact. Thread dài compact ≥ 2 lần, giữ chính xác 2 message recent, summary vẫn chứa tên và nơi ở từ message đầu, summary ngắn hơn phần lịch sử nó thay thế, và counter tách theo thread.
3. `test_cross_session_recall`: correction (Hải Phòng → Cần Thơ), nhiễu công tác (Singapore), câu đùa nghề (designer) và câu hỏi chứa giá trị cũ. Instance mới ở thread mới phải trả lời "Hoàng Yến / Cần Thơ / data engineer" và **không** chứa giá trị cũ. Baseline nhớ trong thread cũ nhưng quên ở thread mới. User khác dùng trùng thread id không thấy hồ sơ của người kia.
4. `test_compact_reduces_prompt_load_on_long_thread`: 31 lượt dài. Prompt tổng của Advanced < 1/3 Baseline, prompt mỗi lượt của Baseline tăng hơn 10 lần còn của Advanced gần như phẳng, agent tokens của hai bên chênh dưới 10%, và fact từ lượt đầu vẫn recall được sau compact.
5. Ca bổ sung: cách nói khác ("Tôi là… sống tại Quảng Ngãi", "Gọi mình là…", "nuôi một con mèo…"), 5 câu nhiễu không được thành fact, retraction xoá fact cũ, và test bonus B1.

*Kiểm tra test có bắt lỗi hay không*: tôi lần lượt cài 3 lỗi cố ý rồi chạy test cá nhân. Lỗi (a), Baseline dùng chung một session cho mọi thread, làm 2 test fail. Lỗi (b), Advanced không đọc `User.md` khi trả lời, làm 3 test fail. Lỗi (c), compact bỏ summary cũ, làm `test_compact_trigger` fail. Sau đó tôi khôi phục code và toàn bộ test pass lại.

**Lỗi đã tìm và sửa (có bằng chứng):**

- Lần benchmark đầu, Standard recall chỉ đạt **0.929 (13/14)**. Câu `conv-02` "Nhắc lại style trả lời mình thích và đồ uống yêu thích của mình." không có dấu `?` nên bị coi là câu khẳng định, và Advanced trả lời "Đã ghi nhận.". Tôi sửa bằng cách thêm pattern câu mệnh lệnh nhắc lại ở đầu câu (`nhắc lại|nhớ lại|tóm tắt|kể lại`), nhưng loại trừ "Nhắc lại lần cuối cho chắc: …", là câu user tự khẳng định fact trong Stress. Kết quả sau sửa là recall 1.000, Stress vẫn 1.000, và có test `test_extraction_rejects_noise` cho câu "Bạn thử nhớ lại xem…".
- Khi chạy extractor trên toàn bộ dataset, tôi thấy "sinh viên" bị ghi thành nghề (từ "viết phần reflection cho sinh viên") và "làm việc với một product manager ở Hà Nội" thành nơi ở. Tôi sửa bằng cách bắt buộc cue công việc ngay trước role (`_ROLE_CUE`) và chặn địa điểm gắn với người khác (`_LOCATION_OTHER_PERSON`). Hai câu này giờ là ca trong test nhiễu.
- Notes của summary ban đầu lấy câu đầu mỗi message, thường là câu dẫn ("Để conversation còn dày hơn…"), nên mất chủ đề tin tức. Tôi đổi sang chọn câu nhiều tên riêng/số nhất. Notes giờ giữ được "Artemis III…", "Lúc đầu mình nói hiện ở Huế, nhưng thực ra… Đà Nẵng", "Hà Nội chỉ là nơi… họp".

## Bonus và tự đánh giá

- **B1 — Confidence threshold (có làm).** Mỗi fact ứng viên có độ tin cậy: cue mạnh 0.95, cue thường 0.8, mục trong danh sách "thích…" 0.75, và câu dè dặt/tương lai ("đang cân nhắc", "có lẽ", "sẽ", "dự định") 0.4. Advanced chỉ ghi fact có độ tin cậy ≥ `config.confidence_threshold`. Đối chứng trong `test_bonus_confidence_threshold_filters_hedged_facts`: với "Mình đang sống ở Huế." rồi "Mình đang cân nhắc chuyển sang Đà Lạt.", ngưỡng 0.7 trả lời Huế (đúng), ngưỡng 0.0 bị ghi đè thành Đà Lạt. Lợi ích là kế hoạch chưa chắc không ghi đè fact thật. Rủi ro là một correction thật nhưng nói dè dặt sẽ bị bỏ qua, và mức confidence là số gán tay, chưa được hiệu chỉnh.
- **B2 — Memory decay có kiểm soát (có làm).** Code nằm ở `MemoryDecayPolicy` và `MemoryDecayTracker` trong `memory_store.py`, và được nối vào `AdvancedAgent._update_profile` / `_offline_response`. Log ở [`lab/results/bonus-b2-decay.txt`](../../lab/results/bonus-b2-decay.txt), tạo bằng `python lab/src/benchmark.py --decay`.
  - *Đồng hồ logic*: số message user của từng user (không dùng giờ thật), nên decay xác định và lặp lại được. Đồng hồ và metadata (`last_seen`, `count` cho từng fact; với field danh sách thì cho từng mục) nằm trong `memory_meta.json` cạnh `User.md`, nên sống qua instance mới và **không** bị đưa vào prompt.
  - *Thời gian + tần suất*: một mục bị xoá khỏi `User.md` khi `clock − last_seen > TTL × min(count, 4)`. Fact được nhắc lại nhiều lần sống lâu hơn (tối đa 4×TTL). Tuỳ chọn `reinforce_on_read` tính một lần fact được dùng để trả lời câu hỏi là một lần xác nhận.
  - *Có kiểm soát*: decay **mặc định tắt** (bật bằng `MEMORY_DECAY_TTL_TURNS=<n>` hoặc `agent.set_decay_policy(...)`), nên hai bảng bắt buộc không đổi; tôi đã kiểm `benchmark.txt` giống từng byte trước và sau khi thêm. Tên, nơi ở và nghề được bảo vệ, không bao giờ decay, chỉ đổi khi có correction. Field danh sách decay theo từng mục, nên một preference cũ ("rõ ý") mất đi mà không kéo theo "ngắn gọn".
  - *Đối chứng (ablation, cùng giao thức benchmark, state tạm mới mỗi lần, chạy 2 lần giống nhau):*

    | Standard: Decay | Reinforce on read | Recall | Prompt tokens | User.md growth | Decay meta | Mục bị quên |
    |---|---|---|---|---|---|---|
    | off | - | 1.000 | 27649 | 673 | 0 | 0 |
    | TTL=10 | no | 0.821 | 21135 | 171 | 24 | 24 |
    | TTL=20 | yes | 0.893 | 24962 | 455 | 714 | 12 |
    | TTL=40 | no | 0.821 | 25048 | 367 | 486 | 15 |
    | TTL=40 | yes | 1.000 | 26687 | 587 | 1078 | 5 |

    Ở Stress, recall giữ 1.000 với mọi chính sách vì các fact được hỏi đều được bảo vệ hoặc được nhắc lại liên tục. Với TTL=10, `User.md` giảm từ 418 xuống 304 byte.
  - *Tác động lên recall*: decay giảm prompt và kích thước hồ sơ, tối đa −23.6% prompt và −75% `User.md` ở TTL=10. Đổi lại, recall Standard rơi từ 1.000 xuống 0.821. Các câu hỏng (conv-08, conv-10) hỏi món ăn, thú cưng, đồ uống, đều là **fact vẫn còn đúng**. Ví dụ "corgi tên Bơ" chỉ được khai báo một lần ở conv-04; về sau user nhắc "Con Bơ hôm nay lại ngủ cạnh bàn" nhưng extractor không nhận câu đó là xác nhận lại, nên fact hết hạn. Đây đúng là nguy cơ "quên fact còn đúng": decay phạt những fact ổn định mà user không cần nhắc lại. Cấu hình TTL=40 + củng cố khi đọc giữ recall 1.000 nhưng chỉ dọn được 5 mục ("nhấn trade-off", 2 sở thích, và tạm thời "Python, AI ứng dụng" trước khi được học lại ở conv-09). Nghĩa là muốn an toàn thì lợi ích về token gần như mất hết (−3.5% prompt).
  - *Chi phí ẩn*: metadata decay (tới 1,078 byte) có thể lớn hơn số byte `User.md` tiết kiệm được. Nó không tốn token prompt nhưng là chi phí lưu trữ thật. Kết luận của tôi: chỉ nên bật decay cho field "mềm", với TTL dài và củng cố khi đọc. Không nên decay fact danh tính, và không nên coi decay là cách chính để giảm token; compact mới là cách đó.
  - *Test xác định* (`test_bonus_decay_*`, 4 test): (1) so trước/sau: tắt decay thì nhớ hết; TTL=3 thì quên đồ uống/thú cưng nhưng giữ tên/nơi ở/nghề; (2) tần suất: "ngắn gọn" nhắc 3 lần sống 9 lượt, "rõ ý" nhắc 1 lần bị quên sau 3 lượt, các mục khác trong cùng field vẫn giữ; (3) củng cố khi đọc giữ được fact được hỏi định kỳ, có tạo instance mới giữa chừng và kiểm `clock == 10`; (4) decay mặc định tắt và hai lần chạy cho kết quả giống nhau. Tôi cài 4 lỗi cố ý (không bao giờ hết hạn, bỏ bảo vệ field cốt lõi, bỏ củng cố khi đọc, không tăng `count`) và test đều fail.
- **B3 — Live mode:** không thực hiện. Code chỉ có đường offline, `_maybe_build_langchain_agent` giữ nguyên TODO.

**Tự chấm (để TA đối chiếu, không phải điểm chính thức):**

| Mã | Tự chấm | Ghi chú |
|---|---:|---|
| C1 | 5/5 | estimator dùng chung, test cp1 pass |
| C2 | 10/10 | CRUD, edit một lần, path containment, không trùng file |
| C3 | 15/15 | giữ recent, summary kế thừa, counter theo thread, giảm prompt 58.7% ở Stress |
| C4 | 10/10 | nhớ cùng thread, quên thread mới, không tạo User.md |
| C5 | 15/15 | đọc lại sau instance mới, prompt = profile + summary + recent |
| C6 | 10/10 | correction, nhiễu, tách user (kể cả trùng thread id) |
| C7 | 10/10 | recall 0/0.5/1, công thức quality ghi ở trên |
| C8 | 10/10 | test spy pass, 2 lần chạy giống từng byte |
| C9 | 5/5 | 4 test cốt lõi + 15 ca bổ sung, đã kiểm bằng 3 lỗi cài cố ý (+4 lỗi cho test B2) |
| C10 | 10/10 | báo cáo + 3 log |
| **Bắt buộc** | **100/100** | |
| Bonus | **6/10** | B1 (+3) và B2 (+3) có; B3 không làm |

Phần còn thiếu: extractor vẫn là luật thủ công cho tiếng Việt nên chưa phủ hết cách nói (điều này cũng làm decay quên nhầm fact khi user nhắc lại bằng cách nói khác), và chưa có phép đo với LLM thật.

## AI, tài liệu tham khảo và khó khăn

- **Công cụ AI:** Claude Code (Anthropic) được dùng để triển khai code của bốn module, test cá nhân, chạy lệnh kiểm tra/benchmark và soạn bản nháp báo cáo này, theo yêu cầu "hoàn thành bài lab" của tôi. Mọi số liệu trong báo cáo được copy từ output chạy thật trên máy (`lab/results/`, commit `23f34d3`), không có số tự điền. Trách nhiệm hiểu và giải thích code thuộc về tôi: trước buổi vấn đáp tôi cần đọc lại `memory_store.py` (luật trích fact, cách compact kế thừa summary), `agent_advanced.py::_reply_offline`, cách benchmark cộng token, và luật decay `TTL × min(count, 4)` của bonus B2.
- **Tài liệu:** đề bài trong repo (`docs/contracts.md`, `docs/CHECKPOINTS.md`, `docs/student_guide.md`, `docs/RUBRIC.md`), helper `lab/src/vi_text.py`, autograder `lab/tests/autograder/test_lab.py` (chỉ đọc, không sửa). Không dùng mã nguồn của học viên khác.
- **Cách tự kiểm chứng:** chạy extractor trên từng lượt của cả hai dataset để soi fact được trích; chạy test cá nhân với ba lỗi cài cố ý; chạy benchmark hai lần và so bằng `cmp`; chạy `check_frozen.py` trước khi lưu log.
- **Khó khăn:** (1) Phân biệt nơi ở với địa danh nhiễu mà không viết luật khớp riêng câu chữ dataset. Cách giải là yêu cầu cue ngay trước địa danh và xét theo mệnh đề, kèm các ca ngoài dataset để tránh overfit. (2) Câu yêu cầu nhắc lại không có dấu `?`. (3) Cân bằng giữa summary đủ ngắn để giảm prompt và đủ giàu để giữ fact. Cách giải là tách `Facts` (không giới hạn theo thời gian, bị chặn theo số field) khỏi `Notes` (giới hạn 6 mục).
