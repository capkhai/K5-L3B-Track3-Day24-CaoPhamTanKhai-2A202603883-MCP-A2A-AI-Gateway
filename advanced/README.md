# Bài tập nâng cao (Bonus) · MCP Apps & AG-UI

Thư mục `advanced/` chứa trọn bộ mã nguồn, giao diện, test tự động và ảnh chụp thực tế cho cả hai bài nâng cao của Day 24 Track 3:

1. **Bài 1 · MCP Apps (`advanced/mcp_apps/`)**: MCP server `case-review` gắn giao diện `ui://case-review/review.html` (`text/html;profile=mcp-app`) để người vận hành duyệt kết luận, kiểm tra liên kết `evidence_ref` → `tool_result_consumed`, và gắn cờ idempotent (`flag_case`, `visibility=["app"]`).
2. **Bài 2 · AG-UI (`advanced/ag_ui/`)**: Web app 2 khung stream tiến trình `solve_case` theo thời gian thực qua giao thức `ag-ui-protocol` (SSE: `RUN_STARTED`, `STATE_SNAPSHOT`, `STEP_*`, `TOOL_CALL_*`, `STATE_DELTA`, `TEXT_MESSAGE_*`, `RUN_FINISHED` / `RUN_ERROR`) và khung Chat hỏi đáp trực tiếp trên output vừa điều tra mà không sửa `solve_case`.

---

## 1. Cài đặt và chạy kiểm thử

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,advanced]"
.\.venv\Scripts\pytest.exe advanced\tests -q
.\.venv\Scripts\ruff.exe check .
```

Bộ test gồm `9` bài kiểm thử tự động:
- `advanced/tests/test_mcp_apps.py` (5 test bằng `mcp.Client(server)` in-process): kiểm tra metadata `_meta.ui.resourceUri`, `visibility=["app"]`, MIME `text/html;profile=mcp-app` tự chứa không dùng `innerHTML`, phát hiện `evidence_ref` thiếu `tool_result_consumed` ("không liên kết"), chặn path traversal (`../secrets`), và tính idempotent của `flag_case` không làm thay đổi `outputs/`.
- `advanced/tests/test_ag_ui.py` (4 test luồng SSE AG-UI): kiểm tra thứ tự sự kiện nghiêm ngặt (`RUN_STARTED` → `TOOL_CALL_*` / `STEP_*` → `TEXT_MESSAGE_*` → `RUN_FINISHED`), khôi phục trạng thái bằng JSON Patch (`STATE_SNAPSHOT` + `STATE_DELTA`) đủ 5 loại sự kiện workflow bắt buộc và tách riêng `traces/agui-trace.jsonl`, hỏi tiếp trong cùng `threadId` không gọi lại MCP, và chuyển ngoại lệ của solver thành `RUN_ERROR`.

---

## 2. Cách chạy Demo

### Bài 1 · MCP Apps (`case-review`)

- **Chạy qua Web Host cầu nối `postMessage` có sẵn** (render `ui://case-review/review.html` trong `<iframe sandbox="allow-scripts">`):
  ```powershell
  .\.venv\Scripts\python.exe -m advanced.mcp_apps.host --port 8010
  ```
  Mở `http://127.0.0.1:8010` (hoặc `http://127.0.0.1:8010/?demo=1` để xem tự động duyệt 3 case `L3A_MOCK_001`, `L3A_MOCK_007`, `L3A_MOCK_021` và gắn cờ `DATA_CONFLICT_AUDIT`).

- **Chạy như MCP stdio server tiêu chuẩn** (để kết nối từ `ext-apps` host hoặc IDE hỗ trợ MCP Apps):
  ```powershell
  .\.venv\Scripts\python.exe -m advanced.mcp_apps.server
  ```

### Bài 2 · AG-UI (Timeline & Chat theo thời gian thực)

Mở 2 terminal:

```powershell
# Terminal 1: chạy Evidence Gateway có tiêm lỗi 5% để quan sát retry trực tiếp trên UI
.\.venv\Scripts\day24.exe mock-server --fault-rate 0.05

# Terminal 2: chạy AG-UI server
.\.venv\Scripts\python.exe -m advanced.ag_ui.server --port 8012
```

Mở `http://127.0.0.1:8012` (hoặc `http://127.0.0.1:8012/?demo=1`): chọn một `case_id`, bấm **Chạy Điều Tra (SSE)** để xem timeline cập nhật từng bước và thử lại khi gặp lỗi `503`, sau đó hỏi tiếp ở khung **Chat** bên phải trong cùng `threadId`.

---

## 3. Trả lời câu hỏi thảo luận

### Bài 1 · MCP Apps
1. **Vì sao tách server duyệt (`case-review`) khỏi Evidence Gateway?**
   Tách biệt quyền hạn và vùng tin cậy (least privilege): Evidence Gateway giữ kết nối tới dữ liệu gốc và ghi audit bằng chứng phục vụ điều tra, còn `case-review` chỉ có quyền **đọc** kết quả tĩnh (`outputs/`, `traces/`) và ghi nhận cờ của người duyệt (`review/flags.jsonl`), nhờ đó giao diện/người duyệt không thể vô tình sinh thêm lần gọi MCP, không làm nhiễu `audit.jsonl`, và không thể sửa hay giả mạo `evidence_ref`.
2. **Khi nào nên để con người duyệt trước khi hoàn tiền?**
   Nên chặn tự động hoàn tiền và đẩy sang hàng đợi duyệt thủ công khi một trong ba điều kiện xảy ra: (a) `confidence` thấp (ví dụ `< 0.85` hoặc `case_status == "needs_investigation"`), (b) `recommended_refund_brl` vượt ngưỡng rủi ro tài chính (ví dụ `> 200 BRL`), hoặc (c) `data_conflicts` không rỗng / có `unlinked_evidence_refs` chưa khớp trace.
3. **Dữ liệu nào không được phép đi qua kênh `postMessage`?**
   Tuyệt đối không gửi khoá bí mật (`.env`, `MCP_API_KEY`, `ANTHROPIC_API_KEY`), system prompt nội bộ, chain-of-thought ẩn của mô hình, thông tin định danh cá nhân nhạy cảm không cần thiết của khách hàng, hoặc đường dẫn tuyệt đối của hệ thống tệp máy chủ.

### Bài 2 · AG-UI
1. **Vì sao `TOOL_CALL_RESULT` chỉ nên mang tóm tắt (`evidence_ref`, `domain`, `found`, `retries`) thay vì toàn bộ dữ liệu?**
   Để bảo vệ dữ liệu nhạy cảm của khách hàng/đơn hàng (tránh rò rỉ PII như `customer_id`, địa chỉ, chi tiết thanh toán ra trình duyệt), đồng thời giảm băng thông stream SSE và giữ giao diện timeline gọn nhẹ mà vẫn kiểm chứng được provenance qua `evidence_ref`.
2. **`STATE_SNAPSHOT` so với `STATE_DELTA`: khi nào nên gửi lại snapshot?**
   `STATE_DELTA` (JSON Patch) tối ưu cho các cập nhật tăng dần tần suất cao (thêm từng dòng `/timeline/-`). Cần gửi `STATE_SNAPSHOT` khi bắt đầu phiên chạy mới, khi client mất kết nối SSE rồi kết nối lại (reconnection / resync), hoặc khi cấu trúc state thay đổi toàn bộ để tránh sai lệch luỹ kế nếu một bản vá delta bị thất lạc.
3. **Nếu người dùng đóng tab giữa chừng, backend nên làm gì với lần điều tra đang chạy?**
   Khi kết nối HTTP/SSE đóng (generator thoát khỏi vòng lặp `async for`), khối `finally` trên backend phải huỷ (`task.cancel()`) `asyncio.Task` đang chạy `solve_case`, giải phóng bộ nhớ đệm case (`forget_case(case_id)`) và đóng phiên kết nối MCP để không lãng phí quota/tài nguyên gọi tool cho một phiên không còn người nhận. Cơ chế này đã được cài đặt trực tiếp trong `AGUIInvestigationService.stream_run()`.
