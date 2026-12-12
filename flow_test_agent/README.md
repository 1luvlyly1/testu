# Flow test agent

Agent đọc tài liệu yêu cầu (dạng MD: văn xuôi, công thức, bảng) và dựng **flow** gồm cổng vào luồng, lọc tín dụng, tính toán và phân bổ. Từ flow đó, agent sinh kịch bản test theo tầng và tính kết quả kỳ vọng bằng code. LLM chỉ đọc tài liệu và gợi ý hồ sơ khách hàng, không tính con số nào.

## 1. File và nơi đặt

| File | Đặt ở Databricks | Cách tạo |
|---|---|---|
| `tcagent.py` | Workspace, ví dụ `/Users/<email>/flow_test_agent/` | Create → **File**, dán nội dung |
| `run_backlog.py` | cùng thư mục | Import → File |
| `volume/docs/cap_han_muc_private.md` | `/Volumes/risk_qa/test_agent/files/docs/` | Upload (tài liệu yêu cầu) |
| `volume/backlogs/BL-PRIVATE-USC-001.yaml` | `/Volumes/risk_qa/test_agent/files/backlogs/` | Upload (manifest) |
| file feature | `/Volumes/risk_qa/test_agent/files/reference/feature.txt` | đã có từ trước |

Bản này dùng bảng mới có tiền tố `flow_`, không đụng tới các bảng của bản trước.

## 2. Chạy

Mở `run_backlog`, sửa cell cấu hình rồi bấm **Run all**. Không bước nào dừng lại.

| Biến | Ý nghĩa |
|---|---|
| `MANIFEST` | đường dẫn manifest của backlog |
| `FORCE_REBUILD` | `True` = bắt LLM đọc lại tài liệu dù nội dung không đổi |
| `SEARCH_BUDGET` | số lần chạy oracle tối đa khi tìm hồ sơ cho một mục tiêu khó (mặc định 5000) |
| `TARGETED_ROUND` | `True` = nhờ LLM gợi ý thêm seed cho các mục tiêu chưa đạt |

| Bước | Việc làm | Bảng |
|---|---|---|
| 1 | LLM đọc tài liệu, chia flow thành stage → rule (mỗi biến một rule), rồi dịch từng rule ra spec. Kết quả được cache theo nội dung tài liệu; tài liệu không đổi thì không gọi lại LLM. | `flow_spec` |
| 2 | Kiểm tra flow, bảng biến, nghi vấn. Chỉ hiển thị, không chặn. | `flow_variable`, `flow_issue` |
| 3 | Sinh kịch bản theo tầng và tính kết quả kỳ vọng | `flow_test_case`, `flow_tc_feature`, `flow_tc_expected`, `flow_tc_coverage`, `flow_seed` |
| 4 | Xuất bảng feature theo category, để bước điền XML đọc | `flow_tc_features_<category>`, `flow_tc_expected_wide` |

Cuối notebook in số lần gọi LLM và số token đã dùng.

## 3. Tầng kịch bản

| Tầng | Nội dung |
|---|---|
| L0 | Cổng vào luồng: từng điều kiện đúng/sai, NULL, giá trị khác |
| L1 | Lọc tín dụng: biên của từng điều kiện, chỉ trượt một điều kiện, trượt từng cặp, trượt tất cả |
| L2 | Biến trung gian: mọi nhánh, biên (có ngữ cảnh), từng điều kiện con đúng/sai, NULL, âm, MIN/MAX |
| L3 | Biến cuối: MIN/MAX, trần, làm tròn, phân bổ |
| L4 | Các chân dung khách hàng (seed) |

Mỗi test case ghi:
- tầng và mục tiêu chính;
- kết quả flow: `PASS`, hoặc `STOP@<stage>` kèm mã lý do;
- toàn bộ output trung gian và output cuối.

`flow_tc_coverage` cho biết mỗi mục tiêu được những test case nào phủ. Mục tiêu `NOT_REACHED` thường là trường hợp không thể xảy ra, ví dụ hạn mức đã làm tròn xuống triệu thì không thể bằng 19.999.999.

## 4. Trạng thái test case

- `OK`: tài liệu quy định rõ mọi thứ mà kịch bản này dùng tới.
- `CẦN LÀM RÕ`: kịch bản rơi vào chỗ tài liệu chưa quy định (NULL, khoảng hở của bảng…). Agent vẫn tính theo giả định ghi ở cột `flags`.
- Cột `missing_inputs_used` liệt kê các biến không có trong feature XML (ví dụ `pd`, `total_monthly_payment`). Agent tự đặt giá trị cho các biến này, nhưng chúng không được xuất ra bảng feature. Muốn xuất thì khai báo `external_inputs` trong manifest để map sang feature thật.

## 5. Gọi model

Chỉ qua `rmd_llm` (`get_llm()` trong `tcagent.py`), không gửi `temperature`.
