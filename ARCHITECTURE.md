# Architecture Record · Day 24 · Track 3

Tài liệu mô tả kiến trúc hệ thống multi-agent điều tra khiếu nại thương mại điện tử qua MCP Evidence Gateway trong `src/student_agent/workflow.py`.

## 1. System overview

Luồng xử lý một case từ `inputs/<case_id>.json` tới `outputs/<case_id>.json` và `traces/trace.jsonl`:

```mermaid
flowchart TB
    IN["inputs/&lt;case_id&gt;.json"] --> CLI["day24 run (CLI)<br/>emit case_received"]
    CLI --> COORD["Coordinator<br/>phân loại khiếu nại qua LLMGateway + rule fallback"]
    COORD -- "task_assigned(LOOKUP_ORDER)" --> ORD["order-agent"]
    ORD -- "get_order / get_order_items / get_seller" --> RG["ResilientGateway<br/>idempotency + retry + timeout"]
    COORD -- "task_assigned" --> PAY["payment-agent<br/>get_payments"]
    COORD -- "task_assigned" --> SHIP["shipment-agent<br/>get_shipment"]
    COORD -- "task_assigned" --> REF["refund-agent<br/>get_refunds"]
    COORD -- "task_assigned" --> POL["policy-agent<br/>get_policy(topic)"]
    PAY & SHIP & REF & POL --> RG
    RG -- "MCP over HTTP + Bearer MCP_API_KEY" --> MCP["MCP Evidence Gateway"]
    ORD & PAY & SHIP & REF & POL -- "tool_result_consumed + handoff" --> COORD
    COORD -- "task_assigned(VERIFY_OUTPUT)" --> VER["verifier<br/>kiểm tra bất biến trên CaseLedger"]
    VER -- "verification_completed" --> OUT["outputs/&lt;case_id&gt;.json + traces/trace.jsonl<br/>CLI emit case_finalized"]
```

Nguyên tắc thiết kế chính:
- **Không chạm trực tiếp dữ liệu nguồn**: Mọi thông tin đơn hàng, thanh toán, vận chuyển, hoàn tiền và chính sách đều đi qua `ResilientGateway` tới MCP server.
- **Tối ưu số lời gọi theo ngữ cảnh**: Coordinator kiểm tra `get_order` trước để dừng sớm khi `found=false` (`1` lời gọi), sau đó chỉ kích hoạt specialist agent thuộc đúng miền nghiệp vụ của trạng thái đơn và nội dung khiếu nại (`3–5` lời gọi/case, tổng cộng `342` lời gọi cho 100 case khi không có lỗi).
- **Cô lập theo từng case**: `CaseLedger` được khởi tạo mới cho mỗi `case_id` và `gateway.forget_case(case_id)` xoá bộ nhớ đệm sau khi kết thúc case.

## 2. Agent ownership

Quyền gọi MCP tool được kiểm soát cưỡng bức trong code qua bảng `AGENT_ALLOWED_TOOLS` tại `CaseLedger._check_permission()`:

| Actor | MCP tools được phép gọi | Input nhận từ Coordinator | Trách nhiệm nghiệp vụ | Output / Handoff trả về |
| --- | --- | --- | --- | --- |
| `coordinator` | Không gọi MCP tool (`frozenset()`) | `case` (`case_id`, `referenced_order_ids`, `customer_message`) | Phân loại sơ bộ ý định khiếu nại (`LLMGateway` kèm `classify_intent_by_rules`), điều phối thứ tự gọi specialist, tổng hợp bản nháp output | Các sự kiện `task_assigned` và bản nháp `draft` gửi sang `verifier` |
| `order-agent` | `get_order`, `get_order_items`, `get_seller` | `case_id`, `order_id`, cờ `fetch_seller_if_present` | Kiểm tra sự tồn tại và `order_status` của đơn; lấy danh sách `items`, `price`, `freight_value`, `shipping_limit_date`, `seller_id` (và thông tin seller khi đơn `unavailable` có item) | Evidence đơn/item/seller; `handoff` với mã `ORDER_FOUND`, `ORDER_NOT_FOUND`, `ITEMS_FOUND`, `ITEMS_EMPTY` |
| `payment-agent` | `get_payments` | `case_id`, `order_id` | Truy vấn các giao dịch thanh toán đã `captured`, cung cấp `authorization_id`, `payment_value`, `payment_reference` để đối soát trùng giao dịch, thu thừa hoặc chia nhiều lần trả | Evidence thanh toán; `handoff` với mã `PAYMENTS_FOUND` hoặc `NO_PAYMENTS` |
| `shipment-agent` | `get_shipment` | `case_id`, `order_id` | Truy vấn vận đơn (`shipment_id`, `carrier_id`, `handed_to_carrier_at`, `delivered_at`, `estimated_delivery_date`) để xác định giao trễ và đối chiếu xung đột ngày giao với `order` | Evidence vận chuyển; `handoff` với mã `SHIPMENT_FOUND` hoặc `SHIPMENT_NOT_FOUND` |
| `refund-agent` | `get_refunds` | `case_id`, `order_id` | Kiểm tra lịch sử yêu cầu hoàn tiền (`refund_id`, `status`: `pending` / `failed`, `amount`, `expected_by`) cho đơn đã huỷ | Evidence hoàn tiền; `handoff` với mã `REFUNDS_FOUND` hoặc `NO_REFUNDS` |
| `policy-agent` | `get_policy` | `case_id`, `topic` (`refund`, `refund_sla`, `payments`, `late_delivery`, `data_sources`) | Truy xuất quy tắc bồi hoàn, SLA hoàn tiền và quy tắc ưu tiên nguồn dữ liệu; phát sự kiện `policy_decided` | Evidence chính sách; `policy_decided` và `handoff` (`POLICY_APPLIED`, `CONFLICT_RESOLVED`, `CONFLICT_POLICY_UNAVAILABLE`) |
| `verifier` | Không gọi MCP tool (`frozenset()`) | `CaseLedger` + bản nháp output `draft` | Kiểm tra toàn bộ bất biến về phạm vi entity, quyền sở hữu `evidence_ref`, tổng tiền hoàn, tính nhất quán `case_status`/action/party và ngưỡng `confidence`; hạ cấp nếu vi phạm | Output cuối cùng + sự kiện `verification_completed` (`PASS` hoặc `DOWNGRADED_<REASON>`) |

Các tool `get_customer` và `get_product` không được cấp cho bất kỳ specialist nào vì thông tin địa lý khách hàng và trọng lượng/danh mục sản phẩm không cần thiết để giải quyết 11 loại khiếu nại, giúp tránh truy xuất dư thừa và tránh trích dẫn miền không liên quan.

## 3. Giao tiếp giữa các agent

- **Message envelope & correlation**: Mọi lời gọi hàm nội bộ giữa `coordinator` và các specialist đều gắn với một đối tượng `CaseLedger` duy nhất của `case_id` hiện tại. Mọi sự kiện trace đều mang cùng `case_id`, `event_id` ngẫu nhiên duy nhất và dấu thời gian UTC ISO-8601.
- **Điều kiện handoff**:
  1. `order-agent` chạy đầu tiên (`LOOKUP_ORDER`). Nếu `data.found == false`, agent bàn giao `ORDER_NOT_FOUND` và luồng chuyển thẳng tới `verifier` để kết luận `insufficient_evidence`.
  2. Nếu `order_status == "unavailable"`, Coordinator gọi `order-agent` (`LOOKUP_ORDER_ITEMS`), `payment-agent` (`CHECK_PAYMENTS`) và `policy-agent` (`CHECK_REFUND_POLICY`).
  3. Nếu `order_status == "canceled"`, Coordinator dựa trên ý định khiếu nại: nếu hỏi trạng thái hoàn tiền (`refund_status`) thì gọi `refund-agent` (`CHECK_REFUNDS`) rồi `policy-agent` (`refund_sla`), trường hợp chưa có bản ghi refund thì tự động chuyển sang `payment-agent` + `policy-agent` (`refund`); nếu báo bị trừ tiền đơn huỷ thì gọi thẳng `payment-agent` + `policy-agent` (`refund`).
  4. Nếu đơn ở trạng thái `delivered` (hoặc trạng thái hoạt động khác) và ý định thuộc nhóm `payment`, Coordinator gọi `order-agent` (`LOOKUP_ORDER_ITEMS`) và `payment-agent` (`CHECK_PAYMENTS`). Nếu thanh toán khớp 1 giao dịch bình thường (không trùng, không thu thừa, không chia phần), Coordinator chuyển tiếp sang luồng kiểm tra giao hàng (`shipment-agent`).
  5. Với luồng giao hàng, `shipment-agent` kiểm tra `get_shipment` trước. Nếu phát hiện lệch ngày giao giữa `order` và `shipment`, Coordinator gọi `policy-agent` (`topic="data_sources"`). Chỉ khi ngày giao thực tế (theo ngày lịch) trễ hơn `estimated_delivery_date`, Coordinator mới giao tiếp `order-agent` (`LOOKUP_ORDER_ITEMS`) để lấy `shipping_limit_date` và `freight_value`.
- **Tránh vòng lặp & timeout**: Đồ thị điều phối là một DAG hữu hạn không chu trình (tối đa 5 bước gọi MCP tuần tự trên mỗi case, không có đệ quy hay gọi vòng giữa các specialist). Mỗi lời gọi MCP bị chặn bởi `call_timeout = 60.0s` ở `RetryPolicy`, và mỗi lời gọi LLM bị chặn bởi `timeout = 120.0s` ở `LLMGateway`.
- **Bảo mật trace**: Trace chỉ ghi `event_type`, `actor`, `target`, `decision_code`, `tool_name` và `evidence_refs`; tuyệt đối không ghi prompt, phản hồi LLM, hay chuỗi suy luận nội bộ.

## 4. Evidence lifecycle

1. **Xác thực hợp đồng MCP**: `EvidenceGateway` kiểm tra từng phản hồi từ server theo JSON Schema `mcp-evidence-response-v1.schema.json` (`schema_version`, `evidence_ref`, `result_hash`, `domain`, `data`) trước khi trả về cho `ResilientGateway`.
2. **Ghi nhận và phát `tool_result_consumed`**: Ngay khi `CaseLedger.call_tool()` hoặc `try_call_tool()` nhận phản hồi hợp lệ, `_record_evidence()` lưu bản ghi vào `evidence_by_ref[ref]`, trích xuất các định danh hợp lệ (`known_order_ids`, `known_item_ids`, `known_seller_ids`, `known_payment_refs`, `known_shipment_ids`) khi `data.found != false`, và phát ngay sự kiện `tool_result_consumed` với `actor`, `tool_name`, `evidence_refs=[ref]`.
3. **Ánh xạ vào kết luận**: Mỗi nhánh nghiệp vụ chỉ đưa vào `output["evidence_refs"]` các `evidence_ref` trực tiếp chứng minh kết luận của case đó (đảm bảo mọi ref trong `output["evidence_refs"]` đều đã xuất hiện trong một sự kiện `tool_result_consumed` của cùng `case_id`). Kết quả `found=false` hoặc `items=[]` vẫn được giữ nguyên làm bằng chứng của sự vắng mặt.
4. **Cô lập vòng đời giữa các case**: `CaseLedger` là biến cục bộ trong `solve_case()`, kết hợp với `gateway.forget_case(case_id)` trong khối `finally` của CLI, đảm bảo không có bất kỳ `evidence_ref` nào được tái sử dụng chéo case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 (`"503 service unavailable, try again"`, `"timeout"`, `"unavailable"`) | Có: tối đa 3 lần (`max_attempts=3`), exponential backoff (`base_delay=0.5s`, `max_delay=8.0s`, `jitter=0.25`), `call_timeout=60s` (`resilience.py`) | Lời gọi bắt buộc: hết retry thì raise `GatewayError(transient)`, CLI ghi `insufficient_evidence` (`confidence=0.2`, hoàn `0` BRL). Lời gọi phụ (`try_call_tool`): agent hạ cấp tại chỗ về `insufficient_evidence` / `needs_investigation` | `verification_completed` với `FALLBACK_TOOL_TRANSIENT` (CLI) hoặc `CONFLICT_POLICY_UNAVAILABLE` / `PASS` |
| Entity không tồn tại trong nguồn (`data.found=false`) hoặc lỗi `not_found` | Không: `data.found=false` là phản hồi MCP hợp lệ; ngoại lệ `NOT_FOUND_MARKERS` được phân loại `ErrorKind.NOT_FOUND` và cache âm theo idempotency key | Dùng chính `evidence_ref` của `found=false` để kết luận `insufficient_evidence`, `needs_investigation`, `confidence=0.2`, hoàn `0` BRL | `handoff` (`ORDER_NOT_FOUND` / `SHIPMENT_NOT_FOUND`), `verification_completed` (`PASS` hoặc `FALLBACK_TOOL_NOT_FOUND`) |
| Entity ngoài phạm vi case (`"... outside the scope of case ..."`) | Không: phân loại `ErrorKind.INVALID_REQUEST`, cache âm | Chỉ truy vấn `referenced_order_ids[0]` và entity trích từ evidence của chính case đó; nếu xảy ra lỗi thì CLI chuyển về `insufficient_evidence` | `verification_completed`, `FALLBACK_TOOL_INVALID_REQUEST` |
| Response sai evidence contract (`ContractError` / `ValueError`) | Không: phân loại `ErrorKind.INVALID_RESPONSE` | Từ chối dữ liệu hỏng, fallback về `insufficient_evidence` | `verification_completed`, `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng / intent ngoài tập cho phép | Có: failover tuần tự sang provider dự phòng, có `CircuitBreaker(threshold=3, cooldown=30s)` (`llm_gateway.py`) | Bắt buộc rơi về bộ phân loại từ khoá xác định `classify_intent_by_rules()` (`provider="rule_fallback"`, không cache kết quả fallback) | Không ghi prompt/output LLM vào trace |
| Source conflict (`order.order_delivered_customer_date` ≠ `shipment.delivered_at`) | Không retry (dữ liệu hợp lệ nhưng mâu thuẫn giữa hai hệ thống) | Gọi `get_policy(topic="data_sources")`, chọn nguồn ưu tiên `"shipment"`, ghi đầy đủ vào `data_conflicts` và giảm nhẹ `confidence` từ `0.95` xuống `0.92`; nếu không lấy được policy thì hạ cấp về `insufficient_evidence` | `task_assigned` (`RESOLVE_DATA_SOURCE_CONFLICT`), `policy_decided` (`SELECT_SHIPMENT_DELIVERY_DATE`), `handoff` (`CONFLICT_RESOLVED`) |
| Invalid specialist result (sai tổng tiền, thiếu entity, ref lạ, mâu thuẫn trạng thái) | Không retry | `verifier` bác bỏ bản nháp và hạ cấp toàn bộ kết luận về `insufficient_evidence` (`case_status="needs_investigation"`, `confidence=0.2`, `recommended_refund_brl=0`), chỉ giữ các `evidence_ref` hợp lệ đã ghi nhận trong `CaseLedger` | `verification_completed` với `decision_code="DOWNGRADED_<REASON>"` |

Kiểm thử độ bền offline được thực hiện bằng `day24 simulate` và `pytest -q`, kiểm thử online thực hiện với `day24 mock-server --fault-rate <F>`.

## 6. Verification invariants

Trước khi trả kết quả khỏi `solve_case()`, hàm `_verify_output()` của `verifier` kiểm tra tuần tự các bất biến sau:

1. **Confidence bounds**: `0.0 <= confidence <= 1.0`; nếu `primary_issue == "insufficient_evidence"` thì bắt buộc `confidence <= 0.4`.
2. **Evidence ownership & uniqueness**: `evidence_refs` không rỗng, không chứa phần tử trùng lặp, và mọi `ref` đều phải nằm trong `ledger.evidence_by_ref` (tức đã được MCP server cấp cho chính `case_id` này và đã phát `tool_result_consumed`).
3. **Money totals**: `recommended_refund_brl >= 0` và `abs(recommended_refund_brl - sum(refund_lines[].amount_brl)) <= 0.009` (khớp đến 2 chữ số thập phân BRL).
4. **Status / refund / action consistency**:
   - `resolution_actions` không có mã hành động trùng lặp.
   - Khi `case_status == "no_action"` hoặc `primary_issue == "insufficient_evidence"`, bắt buộc `recommended_refund_brl == 0` và `refund_lines == []`.
   - Khi `recommended_refund_brl > 0`, bắt buộc `case_status == "action_required"`.
   - Khi `case_status == "action_required"`, `resolution_actions` phải có ít nhất 1 hành động.
5. **Entity scope**: Toàn bộ phần tử trong `affected_entities` (`order_ids`, `item_ids`, `seller_ids`, `payment_references`, `shipment_ids`) phải là tập con của tập định danh đã quan sát thật trong evidence của case hiện tại (`known_*`).
6. **Responsibility consistency**:
   - Nếu `responsible_parties` có `party_type == "seller"`, thì `party_id` phải thuộc `affected_entities.seller_ids`.
   - Nếu `primary_issue == "late_delivery_seller"`, phải có ít nhất một `party_type == "seller"`.
   - Nếu `primary_issue == "late_delivery_logistics"`, phải có ít nhất một `party_type == "logistics_provider"`.

Nếu bất kỳ bất biến nào thất bại, `verifier` không tự ý đoán số liệu để sửa mà hạ cấp an toàn qua `insufficient_evidence_output()`.

## 7. Reproducibility

- **Môi trường & phụ thuộc**: Python 3.11+ trong `.venv`, cài đặt từ `pyproject.toml` (`httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `mcp>=2,<3`, `python-dotenv>=1.1,<2`, `pytest>=8.4,<9`, `ruff>=0.12,<1`).
- **Cấu hình LLM & tính tất định**: Mặc định `LLM_PROVIDER` để trống (chạy hoàn toàn bằng bộ luật tất định `classify_intent_by_rules` qua nhánh `fallback` của `LLMGateway`). Khi bật LLM (`LLM_PROVIDER=anthropic`), quyết định nghiệp vụ (số tiền hoàn, lỗi, bên chịu trách nhiệm) vẫn hoàn toàn tất định từ dữ liệu MCP.
- **Concurrency & giới hạn tài nguyên**: CLI xử lý tuần tự từng case (`concurrency = 1` case tại một thời điểm), xoá cache `forget_case(case_id)` ngay sau mỗi case. `RetryPolicy` giới hạn `max_attempts=3`, `base_delay=0.5s`, `max_delay=8.0s`, `jitter=0.25`, `call_timeout=60.0s`.
- **Random seed**: `EvidenceService` trên `day24 mock-server` và jitter của `ResilientGateway` dùng bộ sinh số giả ngẫu nhiên không cố định seed khi tiêm lỗi (`--fault-rate > 0`), nên số lượng `retries` và `fallback_cases` dao động ngẫu nhiên quanh kỳ vọng lý thuyết; ở `--fault-rate 0.0` kết quả đầu ra của 100 case là hoàn toàn tất định.
- **Quy trình tái lập kết quả** (không lưu API key trong repo):
  ```powershell
  .\.venv\Scripts\pytest.exe -q
  .\.venv\Scripts\ruff.exe check .
  .\.venv\Scripts\day24.exe simulate
  .\.venv\Scripts\day24.exe mock-server                  # terminal 1 (fault-rate = 0)
  .\.venv\Scripts\day24.exe run --note "final"           # terminal 2
  .\.venv\Scripts\day24.exe validate
  .\.venv\Scripts\day24.exe package
  .\.venv\Scripts\day24.exe verify --mssv 2A202603883
  ```
