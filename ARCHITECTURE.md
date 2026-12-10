# Architecture Record · Day 24 · Track 3

Thiết kế của `solve_case` trong [src/student_agent/workflow.py](src/student_agent/workflow.py).
Tài liệu chỉ ghi quyết định kiểm chứng được (luật, mã quyết định, invariant), không ghi prompt hay
chain-of-thought. Hệ thống chỉ dùng luật (regex + so sánh số/ngày), không dùng LLM.

## 1. System overview

```text
inputs/<case_id>.json
   │  (CLI ghi case_received)
   ▼
Coordinator ── task_assigned ──► Order agent ── get_order, get_order_items
   │                                 │ handoff ORDER_<status> | ORDER_NOT_FOUND
   │
   ├─ order không tồn tại ───────────────────────────────► insufficient_evidence
   │
   ├─ status canceled / unavailable ─► Refund agent ── get_refunds
   │        ├─ refund failed  → refund_failed
   │        ├─ refund pending → refund_pending (so expected_by với received_at)
   │        └─ chưa có refund → Payment agent ── get_payments → canceled/unavailable_order_paid
   │
   └─ status delivered … ─► định tuyến theo ý định trong lời khách (chỉ để chọn specialist)
            ├─ ý định thanh toán → Payment agent ── get_payments
            │      duplicate_charge | payment_mismatch | valid_split_payment | unsupported_claim
            └─ ý định giao hàng → Shipment agent ── get_shipment
                   (xung đột nguồn → Policy agent get_policy(data_sources))
                   late_delivery_seller | late_delivery_logistics | unsupported_claim
   │
   ▼
Policy agent ── get_policy(topic của loại vấn đề) ── policy_decided
   ▼
Verifier (không gọi tool) ── verification_completed PASS | DOWNGRADED_<lý do>
   ▼
outputs/<case_id>.json · traces/trace.jsonl   (CLI ghi case_finalized)
```

Mọi lời gọi tool đi qua `ResilientGateway` (idempotency, retry, timeout) rồi tới MCP server.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (case_id, referenced_order_ids, customer_message, received_at) | Lấy `order_id` từ `referenced_order_ids` (không parse từ lời khách); chọn specialist theo `order_status` và ý định của lời khách; ghép `Finding` thành output. **Không gọi tool.** | `task_assigned` cho từng agent; output nháp cho verifier |
| Order/item | `order_id` | `get_order`, `get_order_items`. Phân biệt order không tồn tại (`found=false`) với order có thật; cung cấp item, seller, `shipping_limit_date`, tổng giá + phí ship | `handoff ORDER_NOT_FOUND` hoặc `ORDER_<STATUS>` |
| Payment | `order_id`, evidence item | `get_payments`. Gom capture theo `(authorization_id, amount)` để tìm trùng; so tổng capture với tổng `price + freight_value` | `handoff DUPLICATE_CAPTURE` / `OVERCHARGE` / `SPLIT_PAYMENT_VALID` / `SINGLE_CAPTURE_MATCHES` / `UNDERCHARGE` |
| Shipment | `order_id`, evidence order + item | `get_shipment`. Trễ hay không theo **ngày lịch** (`delivered_at` so với `estimated_delivery_date`); nếu trễ, so **thời điểm** `handed_to_carrier_at` với `shipping_limit_date` muộn nhất; phát hiện xung đột order ↔ shipment | `handoff SOURCE_CONFLICT_*`, rồi `LATE_SELLER_HANDOFF` / `LATE_IN_TRANSIT` / `DELIVERED_ON_TIME` / `NOT_DELIVERED` |
| Refund | `order_id` | `get_refunds`. Phân loại refund `failed` / `pending` / không có | `handoff REFUND_FAILED` / `REFUND_PENDING` / `NO_REFUND` |
| Policy | `topic`, khoá luật cần có | `get_policy(topic)`; xác nhận luật được áp tồn tại trong policy (ví dụ `duplicate_capture`, `failed_refund`); thiếu luật thì hạ cấp | `policy_decided APPLY_<RULE>`, `handoff POLICY_FOUND` |
| Verifier | output nháp + tập ref đã nhận trong case | Kiểm invariant (mục 6). **Không gọi tool.** | `verification_completed PASS` hoặc `DOWNGRADED_<lý do>` |

Quyền gọi tool là cố định theo bảng: mỗi specialist chỉ gọi tool của miền mình, coordinator và
verifier không gọi tool. `get_seller`, `get_customer`, `get_product` không được dùng vì không luật
nào cần chúng.

## 3. Giao tiếp giữa các agent

- **Envelope**: `CaseContext` mang `case_id`, `gateway`, `trace` và tập `consumed` (ref nhận
  được trong case này). Mỗi specialist trả về dict kết quả (`ok`, `evidence`, `code`, số liệu
  đã tính), coordinator chuyển thành `Finding` (issue, status, confidence, causes, parties,
  refund_lines, actions, cited refs, entities, conflicts).
- **Correlation**: mọi lời gọi tool và mọi event trace đều mang `case_id` của case hiện tại;
  `ResilientGateway.forget_case` xoá cache sau mỗi case nên evidence không đi qua case khác.
- **Điều kiện handoff**: specialist emit `handoff` ngay khi có kết luận của miền mình (mã quyết
  định ở mục 2). Thứ tự cố định: order → (refund → payment) hoặc (payment | shipment →
  policy data_sources) → policy → verifier.
- **Định tuyến**: lời khách chỉ dùng để chọn specialist cho đơn đã giao (regex thanh toán /
  giao hàng). Không khớp regex nào thì hỏi cả hai và lấy kết luận `action_required` nếu có.
- **Timeout và vòng lặp**: không có vòng lặp: mỗi agent được giao việc tối đa một lần cho mỗi
  topic. Timeout là của gateway (`call_timeout` 60 s, 3 lần thử).

## 4. Evidence lifecycle

1. `mcp_gateway.EvidenceGateway.call` kiểm envelope theo `mcp-evidence-response-v1`; sai thì
   `ValueError` → `INVALID_RESPONSE`.
2. `CaseContext.fetch` gọi `gateway.try_call`; thành công thì thêm `evidence_ref` vào
   `consumed` và emit `tool_result_consumed` (actor = agent gọi tool, `tool_name`, ref).
3. Coordinator chỉ đưa vào `Finding.cited` những ref hỗ trợ kết luận, theo bảng sau:

   | Loại vấn đề | Ref được trích dẫn |
   | --- | --- |
   | `canceled_order_paid` | order, payment, policy `refund` |
   | `unavailable_order_paid` | order, payment, item (kể cả `items: []`), policy `refund` |
   | `late_delivery_*` | order, item, shipment, policy `late_delivery` (+ `data_sources` khi xung đột) |
   | `unsupported_claim` (giao hàng) | order, shipment, policy `late_delivery` |
   | 3 loại thanh toán + `unsupported_claim` (thanh toán) | order, item, payment, policy `payments` |
   | `refund_pending` / `refund_failed` | order, refund, policy `refund_sla` |
   | `insufficient_evidence` | order với `found=false` (bằng chứng vắng mặt) |

4. Verifier chặn mọi ref không nằm trong `consumed` của case. Không ref nào được tạo, sửa hay
   chép.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | `get_order` dùng `gateway.call`: hết retry thì `GatewayError`, CLI ghi `insufficient_evidence` (`fallback.py`). Các tool khác dùng `try_call`: agent hạ cấp case thành `insufficient_evidence` / `needs_investigation`, confidence 0,2, giữ ref đã nhận | `verification_completed FALLBACK_TOOL_TRANSIENT` (CLI) hoặc `handoff TOOL_FAILED_TRANSIENT` + `verification_completed PASS` với cause `*_SOURCE_UNAVAILABLE` |
| Not found | Không: cache âm theo idempotency key | Entity vắng mặt trả `found=false`: order vắng → `insufficient_evidence` trích dẫn chính ref đó | `handoff ORDER_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` / `TOOL_FAILED_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Không áp dụng: hệ thống không dùng LLM, chỉ dùng luật | Luật là đường chính | Không có |
| Source conflict | Không | Shipment agent ghi `SOURCE_CONFLICT_<FIELD>`; policy agent lấy `get_policy(data_sources)`; dùng nguồn được tin (shipment); ghi `data_conflicts` và giảm confidence xuống 0,85. Không lấy được policy thì hạ cấp | `handoff SOURCE_CONFLICT_DELIVERED_AT`, `policy_decided APPLY_DELIVERY_DATE` |
| Invalid specialist result | Không | Kết quả không thuộc luật nào (`UNDERCHARGE`, `NOT_DELIVERED`, refund pending quá hạn, policy thiếu luật) → `insufficient_evidence` / `needs_investigation`, confidence 0,4; verifier không qua → hạ cấp | `handoff POLICY_RULE_MISSING_*`, `verification_completed DOWNGRADED_<lý do>` |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

## 6. Verification invariants

Verifier (`verify_and_finalize`) kiểm trước khi chốt; một mục không qua thì hạ cấp kết luận về
`insufficient_evidence` / `needs_investigation` (confidence 0,2, không tiền hoàn), không sửa số:

1. **Evidence ownership**: mọi ref trích dẫn nằm trong `consumed` của case này
   (`REF_NOT_FROM_THIS_CASE`); có ít nhất một ref (`NO_EVIDENCE`).
2. **Money totals**: không dòng refund âm; `recommended_refund_brl` luôn được tính bằng tổng
   `refund_lines` (làm tròn 2 chữ số) nên hai số không thể lệch.
3. **Status/refund/action**: `no_action` thì tiền hoàn = 0 (`REFUND_ON_NO_ACTION`);
   `action_required` thì phải có hành động và tiền hoàn > 0 (`ACTION_WITHOUT_REMEDY`).
4. **Confidence**: `insufficient_evidence` không có tiền hoàn và confidence ≤ 0,5; confidence
   trong [0, 1].
5. **Entity scope**: `order_ids` chỉ chứa order của `referenced_order_ids`
   (`ENTITY_OUT_OF_SCOPE`); seller chịu trách nhiệm phải nằm trong `seller_ids`.
6. **Schema**: output dựng từ một hàm duy nhất (`_build_output`) theo `l3a-output-v2`; CLI kiểm
   lại schema trước khi ghi file.

## 7. Reproducibility

- Python 3.12 (yêu cầu ≥ 3.11), dependency theo `pyproject.toml` (`pip install -e ".[dev]"`).
- Không LLM, không random trong `workflow.py`: cùng evidence cho cùng output (trừ chính các
  `evidence_ref`, do server cấp mới mỗi lần chạy). Jitter của retry dùng `random.Random()` trong
  `resilience.py`, chỉ ảnh hưởng thời gian chờ.
- Concurrency: CLI chạy tuần tự 100 case; trong một case các agent gọi tool tuần tự.
- Lệnh: `day24 mock-server [--fault-rate F]`, `day24 run --note "..."`, `day24 validate`,
  `day24 package`, `day24 verify --mssv 2A202603508`.
- Server local, `fault-rate` 0 khi chạy lần cuối; 100 case chạy trong vài giây.
