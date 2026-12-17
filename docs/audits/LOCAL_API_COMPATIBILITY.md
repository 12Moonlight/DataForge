# Local API 1.1: kiểm tra hai client trên máy cục bộ

**B-API-04** | Hợp đồng Local API 1.1 · B-API-02 · B-API-03

Đây là hướng dẫn cho người vận hành phiên QA cục bộ, không phải tính năng đã phát hành.
Chỉ xác nhận hai luồng văn bản trên Linux x86-64, CPU, một model GGUF đã nạp.
Không suy ra tương thích OpenAI toàn bộ, tiếng Việt của model, Hermes, worker có adapter
hoặc Desktop đóng gói.

## Phạm vi đã kiểm

| Trường hợp | Fixture / mock | Model thật, bản stock | Desktop đóng gói |
| --- | --- | --- | --- |
| curl 8.14.1: danh sách model → JSON | Đạt, curl thật + owner giả | Đạt, ca sửa định dạng v2¹ | Chưa chạy |
| OpenAI Python 1.109.1 + HTTPX 0.29.0: danh sách model → SSE | Đạt, SDK thật + owner giả | Đạt, ca riêng | Chưa chạy |
| Sai khóa, ID sai, bận, lỗi giữa stream, hết thời gian | Kiểm qua HTTP loopback | Chưa chạy trong đợt này | Chưa chạy |
| Ngắt kết nối, xác nhận hủy và thử lại | Có kịch bản giả cho ngắt, chờ xác nhận, chặn dữ liệu cũ | Chưa chạy; không tự thử lại | Chưa chạy |
| Tắt HTTP khi rảnh, tách khỏi dừng worker | Đạt | Đạt ở hai ca kết thúc bình thường | Chưa chạy |
| Cố tình chiếm cổng | Chưa chạy | Chưa chạy | Chưa chạy |

¹ Lần curl đầu **HOLD** ở bước xác minh phản hồi: biến định dạng thống kê chuyển hướng sai.
Worker đã khởi động, nhưng không xác nhận được HTTP 200 của GET; mã dừng trước POST. Không gộp kết quả này thành lần đạt.
Chỉ sau khi đổi sang `%{num_redirects}` và kiểm lại trên fixture mới thực hiện ca v2 được duyệt riêng.
SDK là một phiên độc lập, không phải lần chạy lại của curl.

## Bật, dùng và tắt đúng phiên

1. Mặc định HTTP tắt. Host tin cậy nạp worker và xác minh danh tính, tệp, template,
   cấu hình hiệu lực và quyền điều khiển. Sau đó gọi
   [`open_review(..., enable_http=True)`](../../src/dataforge_workbench/local_serving_v11/entrypoint.py)
   trên vòng lặp của host, với `binding`, `receipt`, `authority` và `config_sha256` đã đối chiếu độc lập.
   Đây không phải lệnh tải model, công tắc giao diện hay lệnh CLI.
2. Chỉ nhận `session.base_url` do host cấp: IPv4 loopback, cổng tự cấp khác cổng worker, tiền tố `/v1`.
   Mỗi client nhận khóa Bearer riêng từ `session.issue_key()`; thu hồi bằng `session.revoke(key)`.
   Không chuyển khóa cho model, đặt vào dòng lệnh hoặc ghi URL, khóa, dữ liệu và trace vào biên bản.
3. `GET /v1/models` phải trả đúng một ID bằng `df-` ghép SHA-256 model **đã duyệt từ trước**.
   `POST /v1/chat/completions` chỉ nhận `model`, `messages`, `stream` (bool tùy chọn).
   `messages` có từ 1 đến 64 phần tử văn bản, mỗi phần tử có đúng `role` và
   `content`. Vai trò hợp lệ là `user`, `assistant`, `system` hoặc `developer`;
   chỉ phần tử đầu được dùng `system` hay `developer`, và phần tử cuối phải
   là `user`. Mỗi `content` phải là chuỗi không rỗng, không chỉ gồm khoảng
   trắng và không chứa ký tự NUL; tối đa 65.536 byte UTF-8. Thân JSON tối đa
   262.144 byte. Nội dung còn phải vừa ngân sách token của worker.
   Không gửi tools, tham số sampling, header dự án/tổ chức hoặc giả danh phiên bản SDK.
4. `await session.stop_http()` đóng listener, xóa khóa và chờ xử lý lượt API còn dở.
   Không dừng worker dùng chung. Với worker QA riêng, khi kết thúc gọi riêng
   `await session.owner.shutdown()` trong `finally`; đòi cả hai kết quả đúng,
   tiến trình thoát sạch và cả hai cổng từ chối kết nối. Thiếu bất kỳ dấu hiệu nào: **HOLD**.

### Hai ví dụ cho host đã có phiên

Dùng [hai hàm kiểm tra](../../tests/fixtures/local_api_clients.py) trong môi trường QA sạch,
không có biến tài khoản, proxy hoặc SDK ngoài phiên đã duyệt. Với thư mục `tests/fixtures`
trong đường dẫn import của harness, gọi **một** hàm cho mỗi phiên mới. Host giữ vòng lặp
phục vụ HTTP trong khi client đồng bộ chạy ở luồng riêng.

**Hết 25 giây: HOLD, không gửi lại.** `asyncio.wait_for` hết hạn không dừng luồng
client đang chạy. Ví dụ dưới chỉ minh họa lời gọi. Trong harness, tách
`key = session.issue_key()` ra trước và truyền `key` thay vì cấp khóa ngay trong lời gọi.
Trong `finally`, gọi `session.revoke(key)` rồi giữ vòng lặp hoạt động cho đến khi
`await session.stop_http()` hoàn tất. Chỉ với worker QA thuộc phiên này, dừng riêng
bằng `await session.owner.shutdown()` và kiểm tra tiến trình cùng hai cổng như bước 4.

```python
import asyncio
from local_api_clients import curl_json, sdk_sse

async def check_one(session, approved_model_sha256, *, stream):
    probe = sdk_sse if stream else curl_json
    return await asyncio.wait_for(
        asyncio.to_thread(probe, session.base_url, session.issue_key(),
                          "df-" + approved_model_sha256),
        timeout=25,
    )
```

- `stream=False`: curl dùng cấu hình qua stdin, không proxy, không chuyển hướng,
  nội dung mẫu cố định; yêu cầu HTTP 200, đúng model, một câu trả lời assistant không rỗng.
- `stream=True`: SDK đồng bộ, `max_retries=0`, HTTPX không đọc proxy môi trường,
  không theo redirect. Hook chỉ quan sát request và bọc luồng phản hồi để so **cùng một**
  lượt với dữ liệu SDK đã giải mã. Không thay header. Kiểm ID/chuỗi nội dung, một
  `stop` cuối, đúng một `[DONE]`, kết thúc thân HTTP. `length` là **TRUNCATED**, không phải đạt.
- Muốn ngắt trong một phép thử khác: thoát khối `with ...create(..., stream=True)` sau
  delta đầu hoặc đóng client. Đánh dấu lượt chưa hoàn tất. Đây chỉ là ngắt phía client:
  không chứng minh worker đã hủy, không dùng lại worker khi chưa xác nhận. Đường
  [R2 riêng](LOCAL_API_NATIVE_CANCEL.md) đòi xác nhận đúng yêu cầu, trạng thái tĩnh và
  reader cũ kết thúc. Hai ca stock trên không dùng R2.

## Khi không có kết quả

| Dấu hiệu | Cách xử lý |
| --- | --- |
| Chưa có URL, `Unavailable` khi bật | Kiểm model, quyền điều khiển và bind. Không mặc định do cổng bận. Không đổi sang cổng worker, mở LAN hay dừng tiến trình khác. Chỉ dùng URL mới sau khi host xác nhận. |
| 401 / 403 | Kiểm khóa riêng, Host và header. |
| 400 `invalid_request` | Yêu cầu không đúng hợp đồng; đối chiếu cấu trúc thân yêu cầu. |
| 400 `tool_calls_unavailable` | Profile văn bản stock không hỗ trợ gọi công cụ, kể cả khi khai báo đúng. Không tự gửi lại hoặc chuyển sang đường dự phòng. |
| 404 / 429 | Kiểm route và ID khi model sẵn sàng; nếu bận, không hủy lượt của client khác. |
| 503 `model_not_ready` | Phiên HTTP không còn xác nhận được model. Kiểm host trước khi gửi thêm. |
| 503 `dispatch_unconfirmed` | Worker có thể đã nhận việc. Không tự gửi lại. |
| 502 / 504 hoặc event lỗi sau HTTP 200 | Chưa có kết thúc hợp lệ. Lỗi giữa SSE không phát `[DONE]`. Không dùng văn bản dở làm kết quả. |

Xem [bộ đọc HTTP](../../src/dataforge_workbench/local_serving_v11/server.py) và
[vòng đời server](../../src/dataforge_workbench/local_serving_v11/server.py) cho các lỗi còn lại.

## Chạy lại fixture, không cần GGUF

Chạy từ gốc repo với Python 3.12. Cả hai lệnh đều bật HTTP loopback trên `127.0.0.1`.
Ở đây, **offline** nghĩa là không gọi dịch vụ bên ngoài và không nạp model thật.
Lệnh thứ hai bật thêm curl và SDK **chỉ với owner giả**. Cần cài sẵn đúng phiên bản trên:

```sh
PYTHONPATH=src DATAFORGE_V11_LOOPBACK_TESTS=1 python -m unittest discover -s tests -p 'test_local_serving_v11_*.py'
PYTHONPATH=src DATAFORGE_V11_LOOPBACK_TESTS=1 DATAFORGE_V11_CLIENT_FIXTURES=1 python -m unittest discover -s tests -p 'test_local_serving_v11_*.py'
```

Ở lần kiểm ban đầu của tác giả, lệnh thứ hai đạt **97/97**: 89 bài có sẵn, 6 bài mới kiểm dữ liệu
và tham số, 2 bài client thật với owner giả. Đây là số liệu lịch sử, không phải số bài hiện tại.
Lệnh đầu bỏ qua nhóm kiểm thử dùng curl và SDK. Cả hai lệnh đều không khởi động worker thật.
Lượt chạy thật cần cấp phép, host riêng và cấu hình mới được duyệt, không lấy từ fixture.

## Biên bản đã lọc · kiểm tra của tác giả

Nguồn ứng dụng `082864aa5da3c3efe8d4bc3a3a771c66f0377564`, tree
`3580c91feb01496e6b7e91817110c2999cce7792`. SmolLM2-135M-Instruct Q4_K_M,
llama.cpp b13171 stock, 19 tệp runtime, CPU 2 luồng, 1 slot, context 512,
tối đa 80 token, không adapter. Không có tải xuống hoặc gọi dịch vụ bên ngoài.

| Ca | Kết quả | Lượt sinh nhận | Idle sau lượt | Dừng HTTP / owner | Exit 0 / hai cổng từ chối |
| --- | --- | --- | --- | --- | --- |
| curl ban đầu | HOLD | Không xác nhận | Không xác nhận | Có / có | Có / có |
| SDK SSE riêng | PASS | 1 | Có | Có / có | Có / có |
| curl JSON v2 riêng | PASS | 1 | Có | Có / có | Có / có |

Mỗi ca đạt dùng một worker mới, một GET 200 và một POST 200, đúng model, có văn bản và
`stop`, không retry. Ca SSE còn khớp bản tin SDK với dữ liệu HTTP và có đúng một
`[DONE]` trước khi thân phản hồi kết thúc.
Kết quả giới hạn ở đường truyền và vòng đời, **không** phải điểm chất lượng mô hình,
duyệt độc lập, kết quả CI hoặc chấp thuận phát hành.

| Đối tượng | SHA-256 |
| --- | --- |
| GGUF | `2e8040ceae7815abe0dcb3540b9995eaa1fa0d2ca9e797d0a635ae4433c68c2d` |
| Gói runtime | `9dfd06783e12d2d03db426fa77497f380acea847b8b3ce1c24b9d6b11b401e9b` |
| Bản thực thi stock | `cadf98b72412985bf5504a512f158d7e422a14db81c07c1d14e0b55b8de81527` |
| Manifest runtime | `c2efd9d9bd47074b2bcb328c6a033039950905617c65a86547c8f3c16e1096e8` |
| Template | `872be49dbb638044ad01b60388f48d469ff2980e5f0dccdc22ec907db54d0788` |
| Cấu hình A17-stock-v1 | `825f2d2e3b4b6f4ecee657d978698cb775787207f83570e1cf4b13fb5b20881d` |
| Hai hàm client (toàn tệp) | `58d32f0b228f48eef71591c33af44b8e723223a4ceec5a0e7fec23cdd93141c2` |
| Trình kiểm lần đầu (HOLD) | `764b37c8dc03751fc932248c4ec577c9e6f1d99553a32276dd29caab26523a3d` |
| Bộ điều khiển worker QA | `6863d34cc0dc9afb72fbdce16957ab68accae2599e5dc2fa48fbc0276a4f0ff7` |
| Trình kiểm SDK riêng | `21fc36494262a18d80bb78e067aaafdfc06a013789a97b74dd75d76600fbec11` |
| Trình kiểm curl v2 riêng | `6b01aa13291a3f27085eb272687197ef67c292db901aa7977cafb67f5631289b` |
