# Báo cáo Day 24 · Track 3 · Cao Phạm Tân Khải · 2A202603883

Fork: https://github.com/capkhai/K5-L3B-Track3-Day24-CaoPhamTanKhai-2A202603883-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `dea7fa8` (`dea7fa817d0bed6d59a0d3762d036a9c8e7c9917`, thời điểm commit `2026-12-10T16:54:46+07:00` tức `2026-12-10T09:54:46Z`, trước lượt chạy thí nghiệm đầu tiên `fault=0` lúc `2026-12-10T09:55:11Z`).

Cơ sở tính toán đã commit trước khi chạy: ở lượt chạy phát triển không lỗi (`note="dev"`), hệ thống thực hiện đúng `requests = 342` lời gọi logic cho `100` case (trung bình `3,42` lời gọi/case), `cache_hits = 0`. `ResilientGateway` dùng `RetryPolicy(max_attempts=3)` cho lỗi tạm thời `503 service unavailable, try again`:
- Với xác suất lỗi độc lập mỗi lần gọi server là $p$, xác suất một `request` thất bại cả 3 lần thử là $p^3$.
- Số lần `retry` kỳ vọng trên mỗi `request` là $E[\text{retry}] = p(1-p) + 2p^2(1-p) + 2p^3 = p + p^2$.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Khi `fault-rate = 0`, xác suất lỗi $p = 0$ nên cả `342` lời gọi MCP đều thành công ngay ở lần thử đầu tiên (`server_calls = requests = 342`), không phát sinh retry hay fallback. |
| `fault=0.05` | `14 – 24` (kỳ vọng $\approx 18$) | `0` (kỳ vọng $\approx 0,04$) | Với $p = 0,05$, kỳ vọng số retry trên `342` requests là $342 \times (0,05 + 0,05^2) \approx 17,96$ lần. Xác suất một request hỏng sau đủ 3 lần thử chỉ là $0,05^3 = 0,000125$ (kỳ vọng $342 \times 0,000125 \approx 0,043$ lỗi trên toàn bộ 100 case), nên retry gần như che hết toàn bộ lỗi 503. |
| `fault=0.2` | `65 – 95` (kỳ vọng $\approx 82$) | `2 – 5` (kỳ vọng $\approx 2,7$) | Với $p = 0,2$, kỳ vọng số retry là $342 \times (0,2 + 0,2^2) \approx 82,08$ lần (thực tế có thể thấp hơn đôi chút nếu vài case bị lỗi sớm ở `get_order` và dừng các bước sau). Xác suất một request thất bại cả 3 lần là $0,2^3 = 0,008$, dẫn tới kỳ vọng khoảng $342 \times 0,008 \approx 2,74$ request thất bại vĩnh viễn và làm khoảng `2 – 5` case rơi về fallback `insufficient_evidence`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- **Ở điều kiện `fault=0`**: thực tế đo được `retries = 0` và `fallback_cases = 0` trên `342` `requests`, khớp tuyệt đối với giá trị dự đoán (`0` và `0`).
- **Ở điều kiện `fault=0.05`**: thực tế đo được `fallback_cases = 0` (khớp dự đoán `0`) và `retries = 23` (nằm trong khoảng dự đoán `14 – 24`, lệch `+5,04` lần so với giá trị kỳ vọng lý thuyết `17,96`). Độ lệch giữa `retries = 23` thực tế và kỳ vọng `17,96` ở điều kiện `fault=0.05` đến từ phương sai ngẫu nhiên nhị thức khi `EvidenceService` lấy mẫu `random.random() < 0.05` độc lập trên cỡ mẫu hữu hạn `365` `server_calls` (độ lệch chuẩn lý thuyết $\sqrt{342 \times 0,0547} \approx 4,33$ lần).
- **Ở điều kiện `fault=0.2`**: thực tế đo được `retries = 79` (nằm trong khoảng dự đoán `65 – 95`, thấp hơn `-3,08` lần so với kỳ vọng `82,08` trên `342` requests) và `fallback_cases = 3` (nằm đúng giữa khoảng dự đoán `2 – 5`, gần kỳ vọng `2,74`). Điểm khác biệt cơ chế đáng chú ý là metric `requests` ở điều kiện `fault=0.2` giảm xuống còn `340` thay vì giữ nguyên `342` như ở điều kiện `fault=0`: khi `L3A_MOCK_011` thất bại cả `3` lần thử ngay tại bước đầu tiên `get_order`, `ResilientGateway.call()` ném `GatewayError(transient)` ra ngoài `solve_case()`, khiến `2` lời gọi kế tiếp của case đó (`get_payments` và `get_policy`) không bao giờ được thực thi (kỳ vọng retry tính lại trên `340` requests là $340 \times 0,24 = 81,6$, rất sát với `retries = 79` đo được).

## 1. Thí nghiệm độ bền

Số lấy trực tiếp từ `results/runs.csv` (cột `note`, `workflow_sha`, `requests`, `server_calls`, `retries`, `failures`, `fallback_cases`):

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `f7f9992543a3` | `342` | `342` | `0` | `0` | `0` |
| `fault=0.05` | `f7f9992543a3` | `342` | `365` | `23` | `0` | `0` |
| `fault=0.2` | `f7f9992543a3` | `340` | `419` | `79` | `3` | `3` |

*(Ghi chú: sau thí nghiệm, lượt chạy sạch `note="final"` với cùng `workflow_sha = f7f9992543a3` ở `fault-rate = 0` đạt `requests = 342`, `server_calls = 342`, `retries = 0`, `failures = 0`, `fallback_cases = 0`.)*

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?**
  Cơ chế retry tối đa `3` lần (`max_attempts = 3`) che được hoàn toàn lỗi tiêm ngẫu nhiên từ điều kiện `fault=0` (`fallback_cases = 0`, `failures = 0`) tới điều kiện `fault=0.05` (`fallback_cases = 0`, `failures = 0` dù đã xảy ra `23` lần lỗi tạm thời được cứu bằng `retries = 23`). Khi tăng mức tiêm lỗi từ điều kiện `fault=0.05` lên điều kiện `fault=0.2`, xác suất hỏng cả `3` lần thử của một request tăng `64` lần (từ $0,05^3 = 0,000125$ lên $0,2^3 = 0,008$), khiến metric `failures` tăng từ `0` (ở `fault=0.05`) lên `3` (ở `fault=0.2`) và metric `fallback_cases` tăng từ `0` (ở `fault=0.05`) lên `3` case trên `100` case (ở `fault=0.2`).

- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?**
  Trong `ResilientGateway`, mỗi lời gọi logic từ specialist agent chỉ tăng `stats.requests` thêm `1`, nhưng bên trong `_call_with_retry()`, mỗi lần thử lại sau lỗi `ErrorKind.TRANSIENT` đều gửi thêm một HTTP/MCP request thật tới server và tăng cả `stats.server_calls` lẫn `stats.retries` thêm `1` (thoả đẳng thức `server_calls = requests - cache_hits - inflight_joins + retries`). Vì `cache_hits = 0` và `inflight_joins = 0` trong cả 3 lượt chạy:
  - Ở điều kiện `fault=0.05`, `server_calls` (`365`) lớn hơn `requests` (`342`) đúng `23` lời gọi (`+6,73%`), bằng chính `retries = 23`.
  - Ở điều kiện `fault=0.2`, `server_calls` (`419`) lớn hơn `requests` (`340`) đúng `79` lời gọi (`+23,24%`), bằng chính `retries = 79`.

- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?**
  Ở điều kiện `fault=0.2`, có đúng `3` case bị fallback là `L3A_MOCK_011`, `L3A_MOCK_040` và `L3A_MOCK_087`:
  1. `L3A_MOCK_011` (lỗi `get_order` sau `3` lần thử): so với kết luận chuẩn ở điều kiện `fault=0` (`primary_issue = "canceled_order_paid"`, `case_status = "action_required"`, `recommended_refund_brl = 35.09` BRL, `confidence = 0.95`, `3` `evidence_refs`), kết luận ở điều kiện `fault=0.2` bị hạ cấp về `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `recommended_refund_brl = 0` BRL, `confidence = 0.2` và `0` `evidence_refs`.
  2. `L3A_MOCK_040` (lỗi `get_policy` sau `3` lần thử): so với kết luận ở điều kiện `fault=0` (`primary_issue = "refund_pending"`, `case_status = "no_action"`, `confidence = 0.95`, `3` `evidence_refs`), kết luận ở điều kiện `fault=0.2` bị CLI chuyển về `insufficient_evidence` (`case_status = "needs_investigation"`, `confidence = 0.2`, `0` `evidence_refs`).
  3. `L3A_MOCK_087` (lỗi `get_policy` sau `3` lần thử): so với kết luận ở điều kiện `fault=0` (`primary_issue = "valid_split_payment"`, `case_status = "no_action"`, `confidence = 0.95`, `4` `evidence_refs`), kết luận ở điều kiện `fault=0.2` cũng bị hạ cấp về `insufficient_evidence` (`case_status = "needs_investigation"`, `confidence = 0.2`, `0` `evidence_refs`).
  Nhờ cơ chế cô lập lỗi theo từng case trong `cli.py`, `3` case thất bại ở điều kiện `fault=0.2` không làm dừng tiến trình của `97` case còn lại và không sinh ra bất kỳ dữ liệu hay `evidence_ref` bịa đặt nào.

## 2. Naive so với resilient (`day24 simulate`)

Kết quả chạy trực tiếp lệnh `day24 simulate`:

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -             
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -             
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -             
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Phân tích hai kịch bản tiêu biểu (crash và gọi trùng) cùng cơ chế khắc phục trong `resilience.py`:

- **Kịch bản crash `server_503_twice`**: ở chế độ `naive`, ngay lần gọi đầu tiên (`server_calls = 1`) khi `get_order` ném `RuntimeError("... 503 service unavailable")`, ngoại lệ không được bắt khiến toàn bộ lượt chạy dừng với trạng thái `CRASH`. Ở chế độ `resilient`, hàm `classify()` trong `resilience.py` khớp chuỗi `"503"` / `"unavailable"` trong `TRANSIENT_MARKERS` thành `ErrorKind.TRANSIENT`, giúp `ResilientGateway._call_with_retry()` chờ theo `RetryPolicy.delay()` (exponential backoff có jitter) và thử lại tối đa `max_attempts = 3` lần; nhờ vậy trạng thái chuyển từ `CRASH` (ở `naive`) sang `OK` (ở `resilient`) với `retries = 2` và `server_calls = 4` (`3` lần cho `get_order` + `1` lần cho `get_payments`).
- **Kịch bản gọi trùng `duplicate_calls`**: khi 3 agent gọi song song `get_order`, rồi gọi tuần tự `get_order` thêm 1 lần và `get_payments` 1 lần, chế độ `naive` gửi cả `5` lời gọi xuống server (`server_calls = 5`), làm sinh thêm `3` bản ghi audit và `3` `evidence_ref` dư thừa. Ở chế độ `resilient`, metric `server_calls` giảm từ `5` (chế độ `naive`) xuống còn `2` (chế độ `resilient`, tiết kiệm `60%` số lời gọi server, `dedup = 3`) nhờ hai cơ chế kết hợp trong `ResilientGateway.call()`: (1) `idempotency_key(case_id, tool_name, arguments)` băm SHA-256 JSON chuẩn hoá để gộp 2 lời gọi song song trùng khoá vào cùng một `asyncio.Future` trong `self._inflight` (`inflight_joins = 2`), và (2) lưu bản sao kết quả vào `self._results[key]` để trả về ngay cho lời gọi tuần tự kế tiếp (`cache_hits = 1`).

## 3. Phân tích 3 case

Mọi `evidence_ref` và số liệu dưới đây trích từ lượt chạy cuối `note="final"` đã đóng gói trong `submission/submission.zip`.

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- **Lời khách khiếu nại**: `"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"` (`customer_id = null`, `referenced_order_ids = ["17730abfa8d9d28e57620c6e99043790"]`).
- **Luồng agent và tool đã gọi**:
  1. `coordinator` phân loại ý định `general`, giao `LOOKUP_ORDER` cho `order-agent`.
  2. `order-agent` gọi `get_order(order_id="17730abfa8d9d28e57620c6e99043790")`, nhận `evidence_ref = "ev_MOCK_It8-YePmQZJBs8jFAirGwBBn5yATD0-I"` với `data = {"order_id": "17730abfa8d9d28e57620c6e99043790", "found": false}` và `warnings = ["entity not found in source system"]`.
  3. `order-agent` ghi `tool_result_consumed` và bàn giao `ORDER_NOT_FOUND` về `coordinator`; `coordinator` không gọi thêm specialist nào khác (chỉ tốn `1` lời gọi MCP) và chuyển bản nháp cho `verifier` kiểm tra (`verification_completed = PASS`).
- **Kết luận và độ tự tin**: `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.2`, `recommended_refund_brl = 0` BRL, `responsible_parties = [{"party_type": "unknown", "party_id": null}]`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`, trích dẫn đúng `["ev_MOCK_It8-YePmQZJBs8jFAirGwBBn5yATD0-I"]`.
- **Vì sao là `insufficient_evidence` chứ không phải `unsupported_claim`?**: Phản hồi `found=false` chỉ chứng minh mã đơn khách cung cấp không tồn tại trong cơ sở dữ liệu đơn hàng (có thể khách gõ sai mã đơn hoặc dùng tài khoản khác), chứ không phải bằng chứng thực nghiệm bác bỏ việc khách bị trừ tiền như trường hợp đơn đã giao đúng hạn của `unsupported_claim`. Do đó hệ thống phải giữ `confidence = 0.2` thấp và chuyển điều tra thủ công thay vì bác bỏ khiếu nại.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_021`

- **Lời khách khiếu nại**: `"Order be8e82214fcaada34c6b645f54e20737 arrived 22 days late. I want compensation."`
- **Luồng agent, tool và `evidence_ref`**:
  1. `order-agent` gọi `get_order` (`ev_MOCK_JaBnp8ky-bhNZAqttmLP-z2Ut_2fTuvJ`): ghi nhận `order_status = "delivered"`, `order_estimated_delivery_date = "2017-12-18 00:00:00"`, và `order_delivered_customer_date = "2018-01-08 17:35:24"`.
  2. `shipment-agent` gọi `get_shipment` (`ev_MOCK_56Rd-RAlmLYlo1Zp8c7-Kc7Db97NMszw`): vận đơn `shp_e7b02ba14ca27a5b` (`carrier_id = "carrier_loggi"`) ghi `handed_to_carrier_at = "2017-11-29 18:59:01"`, nhưng `delivered_at = "2018-01-09 19:35:24"` — lệch `+1` ngày và `+2` giờ so với trường `order_delivered_customer_date` của `order`.
  3. Phát hiện xung đột nguồn dữ liệu, `coordinator` giao `RESOLVE_DATA_SOURCE_CONFLICT` cho `policy-agent` gọi `get_policy(topic="data_sources")` (`ev_MOCK_WyxHsLRalZDXHtFjEhdhjL6i2IYM39CO`), xác lập quy tắc vận đơn (`shipment`) là nguồn có thẩm quyền cho `delivery_date`, ghi `data_conflicts = [{"field": "delivery_date", "sources": ["order", "shipment"], "selected_source": "shipment", "resolution_code": "SHIPMENT_AUTHORITATIVE_PER_POLICY"}]`.
  4. Theo ngày lịch của nguồn `shipment` (`2018-01-09` > `2017-12-18`, trễ `22` ngày), `order-agent` gọi tiếp `get_order_items` (`ev_MOCK_9snbRtfDCWBK3mftvOV1lXMHdACZMLGl`) lấy `item_id = "be8e82214fcaada34c6b645f54e20737#1"`, `seller_id = "f214d28e8d8e3ef068748498ccc2f813"`, `shipping_limit_date = "2017-12-04 03:31:44"`, `freight_value = 14.1` BRL.
  5. `policy-agent` gọi `get_policy(topic="late_delivery")` (`ev_MOCK_d2eQYl7xCscK1S8cxdgT_0cQXFQCeHB9`). Vì thời điểm bàn giao cho hãng vận chuyển (`2017-11-29 18:59:01`) sớm hơn hạn `shipping_limit_date` (`2017-12-04 03:31:44`), seller bàn giao đúng hạn và lỗi trễ thuộc về đơn vị vận chuyển.
- **Kết luận và độ tự tin**: `primary_issue = "late_delivery_logistics"`, `case_status = "action_required"`, `confidence = 0.92` (giảm nhẹ `0.03` điểm so với mức `0.95` của các case không có xung đột dữ liệu để phản ánh sự bất đồng ngày giao giữa hai nguồn), hoàn toàn bộ phí vận chuyển `recommended_refund_brl = 14.1` BRL trên `entity_id = "be8e82214fcaada34c6b645f54e20737"`, `responsible_parties = [{"party_type": "logistics_provider", "party_id": "carrier_loggi"}]`, `resolution_actions = ["REFUND_SHIPPING_FREIGHT"]`.

### 3.3 Một case không chắc chắn về biên nghiệp vụ: `L3A_MOCK_056`

- **Lời khách khiếu nại**: `"Where is the refund for canceled order affcfd3067c168967157abe801a3c4ec?"` (`received_at = "2018-03-06T22:35:29Z"`).
- **Luồng agent, tool và `evidence_ref`**:
  1. `order-agent` gọi `get_order` (`ev_MOCK_gbRN2hHAvtnveVTEgDqsQWmpQspUgYyW`): xác nhận `order_status = "canceled"`, tuy nhiên `order_delivered_carrier_date = "2018-02-19 20:08:21"` khác `null` (hàng đã từng được bàn giao cho đơn vị vận chuyển trước khi huỷ).
  2. Vì khách hỏi trạng thái hoàn tiền của đơn đã huỷ (`intent = "refund_status"`), `refund-agent` gọi `get_refunds` (`ev_MOCK_9kIWaxK68elQn2mUx0hda78Nwh2nnH1z`): phát hiện bản ghi `rf_fccef788d4411262` (`payment_reference = "pay_b80aec8ffd792749"`, `amount = 56.78` BRL, `status = "pending"`, `requested_at = "2018-02-21 22:35:29"`, `expected_by = "2018-03-08 22:35:29"`).
  3. `policy-agent` gọi `get_policy(topic="refund_sla")` (`ev_MOCK_Y-j4S_YvgUExqO4FCwx_wydE4K0tuUSn`): hạn SLA `15` ngày (`expected_by = 2018-03-08`) vẫn sau thời điểm khách hỏi (`received_at = 2018-03-06`).
- **Kết luận hiện tại**: `primary_issue = "refund_pending"`, `case_status = "no_action"`, `confidence = 0.95`, `recommended_refund_brl = 0` BRL, `resolution_actions = ["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"]`.
- **Vì sao chưa hoàn toàn chắc chắn và hướng cải tiến**: Khi khảo sát dữ liệu vận chuyển, đơn `affcfd3067c168967157abe801a3c4ec` (cùng `L3A_MOCK_040`) thực chất vẫn còn một vận đơn ở trạng thái `in_transit` (`order_delivered_carrier_date != null`, `order_delivered_customer_date == null`). Trong khuôn khổ schema đơn nhãn `l3a-output-v2` (chỉ chọn 1 `primary_issue` duy nhất và phạt điểm precision/efficiency nếu gọi thêm miền `shipment` không bắt buộc cho `refund_pending`), kết luận `refund_pending` với `3` lời gọi MCP là tối ưu theo hợp đồng chấm điểm. Tuy nhiên, trong vận hành thực tế, một đơn đã `canceled` và đang `refund_pending` nhưng kiện hàng vẫn `in_transit` tiềm ẩn rủi ro khách vừa nhận được hàng vừa nhận tiền hoàn. Hướng sửa nếu mở rộng lên schema đa vấn đề (như `l3b-output-v2` có `secondary_issues` và `shipment_analysis`): khi `order_status == "canceled"` nhưng `order_delivered_carrier_date != null`, Coordinator nên kích hoạt thêm `shipment-agent` để kiểm tra trạng thái thu hồi kiện hàng (`RETURN_TO_SENDER`) và bổ sung hành động phối hợp với hãng vận chuyển.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi thành phần mô phỏng, dưới đây là hệ quả cụ thể đối với kết luận thực nghiệm của báo cáo:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các bảng `refunds`, giao dịch `duplicate_charge`, `payment_mismatch` và `6` trường hợp lệch `delivery_date` được sinh tổng hợp theo quy tắc sạch, tách biệt rõ từng lỗi (mỗi case rơi gọn vào đúng `1` trong `11` nhãn với phân bố đều `9–10` case/nhãn); vì vậy độ chính xác phân loại và mức `confidence = 0.92 – 0.95` trong bài không phản ánh tỷ lệ nhiễu thực tế khi một đơn hàng thật vừa giao trễ từng phần, vừa hoàn tiền một phần, vừa có tranh chấp chất lượng hàng hoá. |
| Lời khiếu nại sinh từ mẫu câu | Toàn bộ `100` tin nhắn khách hàng bằng tiếng Anh chỉ xoay quanh `18` mẫu câu rõ nghĩa và luôn đính kèm sẵn mã `referenced_order_ids` đúng định dạng `32` ký tự hex, giúp bộ luật từ khoá `classify_intent_by_rules()` đạt độ phủ định tuyến `100%` ở điều kiện `LLM_PROVIDER` để trống mà không cần gọi mô hình ngôn ngữ lớn; trên kênh CSKH thật với tiếng lóng, lỗi chính tả, đa ngôn ngữ hoặc thiếu mã đơn, nhánh rule fallback đơn giản sẽ giảm mạnh độ chính xác định tuyến. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | `day24 mock-server` chạy cùng máy (`127.0.0.1:8001`) với độ trễ mạng gần bằng `0` ms và tiêm lỗi `503` độc lập phân phối đều (i.i.d.) trên từng lời gọi, nhờ đó `3` lần retry dễ dàng hạ xác suất lỗi từ `5%` xuống `0,0125%` (`0` fallback ở `fault=0.05`); trong hệ thống microservice thật, lỗi thường có tương quan chuỗi theo thời gian (cascading outage kéo dài nhiều phút hoặc rate-limit theo cửa sổ), khiến `3` lần retry trong vài giây đều thất bại hàng loạt thay vì độc lập như mô hình $p^3$. |
| Chấm bằng scorer so với đáp án có sẵn | Điểm tự động đánh giá sự khớp tĩnh với oracle và công thức F1 tập `evidence_refs` cố định, nên khuyến khích chiến lược dừng gọi tool ngay khi đủ bằng chứng tối thiểu (`3,42` requests/case) thay vì kiểm tra phòng thủ toàn diện (như kiểm tra kiện hàng `in_transit` trên đơn huỷ ở mục 3.3); ngoài ra scorer không đo được chất lượng diễn đạt, thái độ giải thích và mức độ hài lòng thực tế của khách hàng. |

## 5. Ghi nhận hỗ trợ

- **Công cụ AI đã dùng**: Antigravity AI Assistant — hỗ trợ đọc hiểu cấu trúc starter kit, đối chiếu JSON Schema `l3a-output-v2` / `trace-event-v1`, rà soát mã nguồn `src/student_agent/workflow.py`, kiểm tra linter `ruff` / `pytest`, và tổng hợp bảng số liệu thực nghiệm từ `results/runs.csv`. Toàn bộ quyết định kiến trúc, quy tắc nghiệp vụ và từng dòng mã trong `workflow.py` đã được học viên kiểm tra và nắm vững.
- **Tài liệu đã đọc**: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `RULES.md`, `RUBRIC.md`, `SUBMISSION.md`, và các JSON Schema trong `contracts/`.
- **Người đã trao đổi**: Làm bài cá nhân độc lập, không sao chép mã nguồn, số đo hay báo cáo của học viên khác.

## 6. Bonus (MCP Apps & AG-UI)

Cả hai bài nâng cao đã được triển khai đầy đủ trong thư mục `advanced/` kèm hướng dẫn chi tiết tại `advanced/README.md` và `9` bài kiểm thử tự động (`.\.venv\Scripts\pytest.exe advanced\tests -q` đạt `9 passed`):

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,advanced]"
.\.venv\Scripts\pytest.exe advanced\tests -q
```

### 6.1 Bài nâng cao 1 · MCP Apps (`advanced/mcp_apps/`)

- **Kiến trúc & tính năng**:
  - MCP server `case-review` (`advanced/mcp_apps/server.py`) chỉ đọc `outputs/` và `traces/trace.jsonl`, kiểm tra nghiêm ngặt `CASE_ID_PATTERN` (chặn path traversal như `../secrets`) và `REASON_CODE_PATTERN` (`^[A-Z][A-Z0-9_]{2,79}$`).
  - Tool `review_case(case_id)` khai báo `_meta.ui.resourceUri = "ui://case-review/review.html"` (MIME `text/html;profile=mcp-app`), trả đồng thời văn bản tóm tắt `content` và `structuredContent` gồm kết luận, dòng hoàn tiền, timeline trace, và bảng đối chiếu từng `evidence_ref` với sự kiện `tool_result_consumed` (phát hiện ref `"không liên kết"`).
  - Tool `flag_case(case_id, reason_code)` giới hạn `_meta.ui.visibility = ["app"]`, ghi idempotent vào `review/flags.jsonl` mà không chạm vào `outputs/`.
  - Giao diện HTML tự chứa `advanced/mcp_apps/ui/review.html` thực thi đầy đủ giao thức JSON-RPC qua `postMessage` (`ui/initialize`, `ui/notifications/initialized`, `ui/notifications/tool-input`, `ui/notifications/tool-result`, `tools/call`, `ui/notifications/size-changed`), kiểm tra `event.source === window.parent` và chỉ dựng DOM bằng `textContent` (không dùng `innerHTML`).
  - Kèm Web Host cầu nối `postMessage` (`.\.venv\Scripts\python.exe -m advanced.mcp_apps.host --port 8010`) và bộ `5` test client in-process (`advanced/tests/test_mcp_apps.py`).
- **Ảnh chụp màn hình thực tế** (sau khi duyệt 3 case `L3A_MOCK_001`, `L3A_MOCK_007`, `L3A_MOCK_021` và gắn cờ `DATA_CONFLICT_AUDIT` trên `L3A_MOCK_021`):

![MCP Apps case-review UI](../../advanced/screenshots/mcp-apps-review.png)

### 6.2 Bài nâng cao 2 · AG-UI (`advanced/ag_ui/`)

- **Kiến trúc & tính năng**:
  - Giữ nguyên `solve_case()` trong `workflow.py`, bọc bên ngoài bằng `RetryObservingSource`, `ObservingGateway` và `ObservingTrace` (`advanced/ag_ui/server.py`), ghi trace demo ra tệp riêng `traces/agui-trace.jsonl` (không trộn vào `traces/trace.jsonl`).
  - Endpoint `POST /agui` stream SSE theo `ag-ui-protocol`: `RUN_STARTED` → `STATE_SNAPSHOT` → các cặp `STEP_STARTED`/`STEP_FINISHED` khớp `stepName`, chuỗi `TOOL_CALL_START` → `ARGS` → `END` → `RESULT` (chỉ gửi bản tóm tắt an toàn `{evidence_ref, domain, found, retries}`), các bản vá JSON Patch `STATE_DELTA` (`add /timeline/-`, `replace /output`, `replace /status`, `replace /retries`), tin nhắn `TEXT_MESSAGE_*` và kết thúc bằng `RUN_FINISHED` (hoặc `RUN_ERROR` khi solver ném lỗi).
  - Khung **Chat** bên phải dùng chung `threadId`, trả lời các câu hỏi tiếp theo hoàn toàn từ `output` đã lưu trong phiên qua `LLMGateway` kèm bộ luật fallback tất định (số lần gọi MCP phát sinh thêm khi hỏi tiếp bằng `0` so với `4–5` lần gọi ở bước điều tra ban đầu).
  - Cách chạy: bật `.\.venv\Scripts\day24.exe mock-server --fault-rate 0.05` và `.\.venv\Scripts\python.exe -m advanced.ag_ui.server --port 8012`, kiểm thử tự động bằng `4` test thứ tự sự kiện & JSON Patch tại `advanced/tests/test_ag_ui.py`.
- **Ảnh chụp màn hình thực tế** (chạy với `--fault-rate 0.05` trên `L3A_MOCK_094`: giao diện hiển thị rõ `retries: 1` và thẻ `retried ×1` khi `get_policy` gặp lỗi tạm thời `503` rồi tự phục hồi hoàn tất `done`, cùng 3 lượt hỏi đáp nối tiếp trong khung Chat):

![AG-UI Real-Time Timeline and Chat](../../advanced/screenshots/ag-ui-timeline-chat.png)

