# Multi-worker cục bộ (M8)

M8 điều phối nhiều tiến trình Worker trên **một workspace DataForge cục bộ**.
Đây là lớp điều phối quanh các Pipeline/Stage và API đã có, không phải hàng
đợi job tổng quát. M8 không cung cấp Worker từ xa, mạng điều phối, shell job,
Kubernetes, Redis, Celery, Kafka hay model-training job.

## Đơn vị công việc và dữ liệu

- Task thông thường là một cặp nguồn đã materialize + profile xác định.
- Task sửa dữ liệu là một ReviewItem đã có quyết định `EDIT`.
- SOURCE_PROFILE chỉ đọc M3 SourceAsset/materialization và Artifact đã ghim;
  Worker không mở lại đường dẫn nguồn ban đầu.
- Work spec `dataforge.m8-work-spec.json@1` là Artifact JSON bất biến, tối đa
  1 MiB. Nó lưu cấu hình xử lý hữu hạn và tham chiếu materialization, không lưu
  byte nguồn, media, transcript hay nội dung Record.
- SQLite chứa task, claim, attempt, audit event và tham chiếu Artifact. Payload
  tiếp tục thuộc ArtifactStore.
- `REVIEW_REPLACEMENT` dùng Review/DecisionEvidence hiện có, chạy
  ReplacementCandidateStage rồi DeterministicQAStage M7; human EDIT không bỏ
  qua QA.

## Lệnh

Khởi tạo workspace một lần, rồi ingest nguồn bằng luồng hiện có. Dùng ID
materialization trả về để gửi profile:

```bash
dataforge multiworker submit-source --workspace ./my-dataforge \
  --materialization MATERIALIZATION_ID --profile text
dataforge multiworker run --workspace ./my-dataforge --job JOB_ID --max-tasks 1
dataforge multiworker status --workspace ./my-dataforge --job JOB_ID
```

Có thể truyền `--materialization` nhiều lần để gửi nhiều task cùng profile.
Profile được giới hạn ở `text`, `document`, `subtitle`, `media`; tham số runtime
cục bộ được cung cấp qua các cờ tương ứng của `run` đơn-worker, ví dụ
`--asr-model` hoặc `--teacher nllb`. Runtime tùy chọn phải được provision sẵn;
M8 không tải model.

Review/Repair và thao tác điều khiển:

```bash
dataforge multiworker submit-replacement --workspace ./my-dataforge \
  --review-id REVIEW_ID
dataforge multiworker cancel --workspace ./my-dataforge --job JOB_ID
dataforge multiworker recover --workspace ./my-dataforge --job JOB_ID
```

`--review-id` có thể lặp lại. `run` mặc định xử lý một task; `--max-tasks`
chấp nhận số nguyên từ 1 đến 1000 cho mỗi lần gọi. Worker process tự sinh
`owner_instance_id` mới khi khởi động; nó không đi vào task identity.

## Ownership, recovery, retry, cancellation

SQLite `BEGIN IMMEDIATE` cùng compare-and-swap cấp fencing generation tăng
đơn điệu. Kết quả chỉ được chấp nhận nếu task, attempt, owner và generation
vẫn là bản ghi có thẩm quyền. Stale completion bị từ chối và ghi event
`DF022`; lần reclaim sau interruption ghi `DF023`.

Không lấy thời gian trôi qua làm bằng chứng Worker đã chết. Lệnh `recover` chỉ
đánh dấu interruption sau khi đã lấy được POSIX task lock cục bộ; task đang có
Worker giữ lock sẽ bị bỏ qua. Recovery không xóa Artifact hay sửa Artifact đã
publish. Nếu M1 đã thành công trước khi M8 ghi completion, task tiếp theo kiểm
tra và tái dùng kết quả M1 đã lưu.

Retry policy `local-transient-v1` cho phép tối đa hai lần thực thi lại sau lần
đầu, chỉ khi lỗi là đúng `RunLockBusyError` trực tiếp từ source-lock contention
M3 được bọc thành `DF108`. Mã `DF108` đơn lẻ, lỗi dữ liệu, lỗi validation và
lỗi I/O chung không đủ điều kiện retry.

`cancel` ghi trạng thái `CANCELLING`, chặn claim mới và hủy task còn chờ. Task
đang chạy có thể hoàn tất nếu generation còn hợp lệ; nếu bị interruption sau
khi hủy, nó được kết thúc `CANCELLED`. Job cuối cùng là `COMPLETE`, `PARTIAL`,
`FAILED` hoặc `CANCELLED` theo kết quả task đã lưu. Ý định hủy tồn tại qua lần
khởi động lại coordinator.

## Chẩn đoán và trạng thái triển khai

`DF021–DF027` là nhóm chẩn đoán scheduler: tranh claim, từ chối completion cũ,
reclaim sau mất ownership, lỗi retryable/terminal, sai lệch accounting và lỗi
recovery. Chi tiết lưu trong report/event là mã và dữ liệu điều khiển an toàn,
không chứa payload.

Đây là ghi chú vận hành cho implementation M8 local-v1. Architecture v4.1 và
các ABI M0–M7 không đổi. Worker implementation cần Lead review; tài liệu này
không tuyên bố project acceptance. Milestone vẫn `UNASSIGNED`; M9+ vẫn đóng.
