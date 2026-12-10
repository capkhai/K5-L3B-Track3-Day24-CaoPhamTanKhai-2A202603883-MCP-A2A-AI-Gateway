# Báo cáo Day 24 · Track 3 · Cao Phạm Tân Khải · 2A202603883

Fork: https://github.com/capkhai/K5-L3B-Track3-Day24-CaoPhamTanKhai-2A202603883-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: (commit tạo tệp dự đoán này trước lần chạy `fault=...` đầu tiên; mã SHA đối chiếu được cập nhật ngay bên dưới sau khi commit)

Cơ sở tính toán trước khi chạy: ở chế độ không lỗi (`--note "dev"`), hệ thống thực hiện đúng `N = 342` lời gọi logic (`requests`) cho 100 case (trung bình `3,42` lời gọi/case), không có lời gọi trùng trong cùng case (`cache_hits = 0`). `ResilientGateway` dùng `RetryPolicy(max_attempts=3)` cho lỗi tạm thời `503 service unavailable, try again`:
- Với xác suất lỗi độc lập mỗi lần gọi server là $p$, xác suất một `request` thất bại cả 3 lần thử là $p^3$.
- Số lần `retry` kỳ vọng cho mỗi `request` là $E[\text{retry}] = p(1-p) + 2p^2(1-p) + 2p^3 = p + p^2$.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Khi `fault-rate = 0`, xác suất lỗi $p = 0$ nên cả `342` lời gọi MCP đều thành công ngay ở lần thử đầu tiên (`server_calls = requests = 342`), không phát sinh retry hay fallback. |
| `fault=0.05` | `14 – 24` (kỳ vọng $\approx 18$) | `0` (kỳ vọng $\approx 0,04$) | Với $p = 0,05$, kỳ vọng số retry trên `342` requests là $342 \times (0,05 + 0,05^2) \approx 17,96$ lần. Xác suất một request hỏng sau đủ 3 lần thử chỉ là $0,05^3 = 0,000125$ (kỳ vọng $342 \times 0,000125 \approx 0,043$ lỗi trên toàn bộ 100 case), nên retry gần như che hết toàn bộ lỗi 503. |
| `fault=0.2` | `65 – 95` (kỳ vọng $\approx 82$) | `2 – 5` (kỳ vọng $\approx 2,7$) | Với $p = 0,2$, kỳ vọng số retry là $342 \times (0,2 + 0,2^2) \approx 82,08$ lần (thực tế có thể thấp hơn đôi chút nếu vài case bị lỗi sớm ở `get_order` và dừng các bước sau). Xác suất một request thất bại cả 3 lần là $0,2^3 = 0,008$, dẫn tới kỳ vọng khoảng $342 \times 0,008 \approx 2,74$ request thất bại vĩnh viễn và làm khoảng `2 – 5` case rơi về fallback `insufficient_evidence`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

*(Sẽ điền đối chiếu thực nghiệm ngay sau khi chạy 3 điều kiện `fault=0`, `fault=0.05`, `fault=0.2`.)*

## 1. Thí nghiệm độ bền

*(Sẽ điền bảng số liệu từ `results/runs.csv` sau khi chạy thí nghiệm.)*

## 2. Naive so với resilient (`day24 simulate`)

*(Sẽ điền bảng kết quả `day24 simulate` và phân tích cơ chế.)*

## 3. Phân tích 3 case

*(Sẽ điền phân tích chi tiết 3 case sau khi hoàn tất lượt chạy cuối.)*

## 4. Giới hạn

Bài là **mô phỏng**. *(Sẽ điền bảng 4 giới hạn mô phỏng và hệ quả cụ thể.)*

## 5. Ghi nhận hỗ trợ

*(Sẽ điền ghi nhận hỗ trợ.)*
