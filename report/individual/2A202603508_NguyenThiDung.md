# Báo cáo Day 24 · Track 3 · Nguyen Thi Dung · 2A202603508

Fork: https://github.com/zoesayhii/K5-L3A-Track3-Day24-NguyenThiDung-2A202603508-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

Cơ sở: lần chạy `dev` (fault 0) có `requests = 398` (khoảng 4 lời gọi tool mỗi case).
`ResilientGateway` thử tối đa 3 lần, mỗi lần lỗi độc lập với xác suất `F`. Kỳ vọng số retry trên
một lời gọi là `F + F²` (retry sau lần 1 lỗi, retry sau lần 2 lỗi); một lời gọi thất bại hẳn khi cả
3 lần đều lỗi, xác suất `F³`. Chỉ `get_order` dùng `gateway.call` (lỗi → fallback của CLI); các
tool khác dùng `try_call` nên lỗi chỉ làm case bị hạ cấp, **không** tính vào `fallback_cases`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm, `server_calls = requests = 398` |
| `fault=0.05` | khoảng 21 (398 × 0,0525) | 0 | Xác suất một lời gọi hỏng hẳn 0,05³ = 0,000125, kỳ vọng 0,05 lời gọi hỏng trên cả lần chạy: retry che hết |
| `fault=0.2` | khoảng 95 (398 × 0,24) | 0 hoặc 1 | 0,2³ = 0,008: kỳ vọng khoảng 3 lời gọi hỏng hẳn (`failures`), nhưng chỉ khoảng 0,8 trong số đó rơi vào `get_order` (100 lời gọi) nên `fallback_cases` 0–1; 2–3 case còn lại bị hạ cấp thành `insufficient_evidence` trong `solve_case` |

Dự đoán thêm: `server_calls = requests + retries` ở mọi điều kiện, vì mỗi lần retry là một lời gọi
thật tới server mà agent không thấy.

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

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

Tóm tắt: trên 11 kịch bản, hệ naive crash ở 8 kịch bản; hệ resilient không crash kịch bản nào
(7 OK, 4 FALLBACK có kiểm soát).

Kịch bản `server_503_twice`: naive gọi `get_order` 1 lần, nhận `503 service unavailable` và crash
cả case (1 lời gọi, 0 retry). Resilient: `classify()` trong `resilience.py` xếp thông điệp chứa
`503` / `unavailable` vào `ErrorKind.TRANSIENT` (`TRANSIENT_MARKERS`), `_call_with_retry` chờ theo
exponential backoff + jitter (`RetryPolicy.delay`) rồi thử lại; sau 2 retry lời gọi thành công
(4 lời gọi server, 2 retry), case ra kết quả bình thường.

Kịch bản gọi trùng `duplicate_calls`: naive gửi 5 lời gọi tới server (mỗi lời gọi sinh một
`evidence_ref` mới và một dòng audit). Resilient chỉ gửi 2: `idempotency_key(case_id, tool,
args)` cho cùng một khoá, kết quả thứ hai trở đi lấy từ `_results` (cache) hoặc chờ chung
`_inflight` future, nên `dedup = 3`.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- Lời khách: "I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What
  happened?"
- order-agent gọi `get_order` (ref <điền ref get_order của lần chạy final>): server trả
  `data.found = false` kèm warning "entity not found in source system". Đây là **bằng chứng của
  sự vắng mặt**. order-agent handoff `ORDER_NOT_FOUND`; không agent nào khác được giao việc vì
  mọi tool còn lại đều cần một order có thật.
- Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,3, tiền hoàn 0, bên chịu
  trách nhiệm `unknown`, hành động `REQUEST_ORDER_DETAILS_FROM_CUSTOMER`,
  `ESCALATE_TO_MANUAL_REVIEW`. Output trích dẫn đúng một ref: chính lời gọi `get_order` trả
  `found=false`.
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần evidence **có** và nói ngược lời
  khách (ví dụ đơn giao đúng hạn). Ở đây không có dữ liệu nào về đơn, nên không thể khẳng định
  hay bác bỏ lời khách. Cả 9 case dạng này (007, 019, 027, 028, 031, 036, 042, 061, 079) đều đi
  cùng nhánh.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_063`

- Lời khách: "My package for order cb3633965eff0518e61c0d44f06fe48f came way after the promised
  date."
- order-agent: `get_order` (ref <điền>) cho `order_delivered_customer_date = 2018-08-01 20:16:50`,
  `order_estimated_delivery_date = 2018-07-24`; `get_order_items` (ref <điền>) cho 1 item, seller
  `beadbee3…`, `shipping_limit_date = 2018-07-18 22:25:06`, `freight_value = 7,79`.
- shipment-agent: `get_shipment` (ref <điền>) cho `delivered_at = 2018-08-03 00:16:50`,
  `handed_to_carrier_at = 2018-07-31 14:36:00`, carrier `carrier_total_express`. Ngày giao lệch
  với order record (01/08 so với 03/08) → handoff `SOURCE_CONFLICT_DELIVERED_AT`.
- policy-agent: `get_policy(data_sources)` (ref <điền>): "Carrier tracking (shipment) is
  authoritative over the order record" → dùng shipment; `get_policy(late_delivery)` (ref <điền>)
  cho định nghĩa trễ, bồi thường bằng toàn bộ phí ship và luật trách nhiệm.
- Suy luận: ngày giao 03/08 > ngày hẹn 24/07 → trễ 10 ngày lịch (theo order cũng trễ, nên xung đột
  không đổi kết luận trễ/không trễ). Bàn giao 31/07 14:36 sau hạn 18/07 22:25 → lỗi seller.
- Kết luận: `late_delivery_seller`, `action_required`, refund 7,79 BRL (dòng
  `LATE_DELIVERY_FREIGHT_REFUND`, entity = order_id), bên chịu trách nhiệm seller `beadbee3…`,
  `data_conflicts = [{field: delivered_at, sources: [order, shipment], selected_source: shipment,
  resolution_code: CARRIER_TRACKING_AUTHORITATIVE}]`. Confidence hạ từ 0,95 xuống 0,85 vì kết luận
  dựa vào việc chọn một nguồn.

### 3.3 Một case tôi không chắc: `L3A_MOCK_022`

- Lời khách: "Order e6b23db78d4473c921fb9315e04b5c0f arrived 11 days late."
- Evidence: order giao 17/05 (order) và 18/05 (shipment, nguồn được tin) → có `data_conflicts`;
  hẹn 12/05 → trễ 6 ngày, không phải 11 như khách nói (con số của khách không được dùng).
  `get_order_items` có **2 item của 2 seller khác nhau** (`c1d1ebb4…`, `cac4c8e7…`), cùng
  `shipping_limit_date = 2017-04-26 21:01:54`; bàn giao cho hãng vận chuyển lúc 04/05 11:36 → trễ
  so với hạn → `late_delivery_seller`, refund tổng phí ship 32,65 BRL.
- Điều không chắc: đơn chỉ có **một** lần bàn giao chung, nên không biết seller nào làm chậm. Tôi
  ghi cả hai seller vào `responsible_parties`. Nếu đáp án chỉ tính một seller (ví dụ seller có
  item quyết định hạn muộn nhất), phần tập hợp bên chịu trách nhiệm sẽ bị trừ điểm. Tương tự, policy
  không nói bên chịu trách nhiệm cho `canceled_order_paid` (tôi chọn `platform`) và cho
  `payment_mismatch` / `duplicate_charge` (tôi chọn `payment_provider`): đây là lựa chọn của tôi,
  không phải luật lấy từ `get_policy`.
- Sẽ sửa: nếu tracking có mốc bàn giao theo từng item hoặc theo seller thì so riêng từng seller với
  `shipping_limit_date` của item đó; nếu không có thì giữ cả hai seller nhưng giảm confidence.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | 11 loại vấn đề được tiêm sạch (mỗi loại 9–10 case, mọi refund pending đều còn trong hạn, mọi capture đều `captured`), nên luật của tôi chưa gặp dữ liệu bẩn như refund pending quá hạn, capture bị void hay trả thiếu; các nhánh đó chỉ hạ cấp về `needs_investigation` và chưa được kiểm chứng trên dữ liệu thật |
| Lời khiếu nại sinh từ mẫu câu | Bộ regex định tuyến (thanh toán / giao hàng) chỉ được thử trên 18 mẫu câu tiếng Anh của bộ case; khách thật viết tiếng Bồ Đào Nha hoặc trộn hai vấn đề sẽ bị định tuyến sai hoặc phải hỏi cả hai specialist |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi là 503 độc lập, đều theo từng lời gọi và không có độ trễ mạng, nên kết quả "fault 0,05 không có fallback" không chuyển sang được hệ có lỗi theo cụm (một dịch vụ sập vài phút) — khi đó cả 3 lần retry trong vòng khoảng 1,5 s đều hỏng |
| Chấm bằng scorer so với đáp án có sẵn | Điểm đo mức khớp với đáp án của người ra đề cho các lựa chọn không có trong policy (ví dụ bên chịu trách nhiệm của `canceled_order_paid`, mã hành động); điểm cao chưa chứng minh quyết định đúng với nhân viên chăm sóc khách hàng |

## 5. Ghi nhận hỗ trợ

- AI: Claude Code (Anthropic) hỗ trợ đọc đề, khám phá dữ liệu qua MCP, viết `workflow.py`, điền
  `ARCHITECTURE.md` và soạn báo cáo này; tôi đã đọc lại và chạy kiểm tra (`pytest`, `day24
  validate`, `day24 verify`).
- Tài liệu: README, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`,
  `contracts/schemas/l3a-output-v2.schema.json`, `contracts/scoring/scoring-policy-v2.json`.
- Người đã trao đổi: <điền tên hoặc "không có">

## 6. Bonus (nếu làm)

Không làm.
