# DataForge local API · API cục bộ

## Start / Bắt đầu

1. Install the model and runtime first. For an offline check, set `HF_HUB_OFFLINE=1` **before** launching Desktop and the client. Disable external networking while keeping loopback available. The flag alone only controls Hub access.
2. In **Local AI**, select and load a GGUF. **Chat here / Trò chuyện tại đây** focuses chat. **Serve locally / Phục vụ API cục bộ** starts the API for that model. Use the displayed port in `http://127.0.0.1:<port>/v1`.
3. Open **Connect client → Copy endpoint and model**. Each copy also creates a **new bearer key**. Privately map the clipboard fields `OPENAI_BASE_URL`, `OPENAI_MODEL`, `OPENAI_API_KEY` to process variables `DATAFORGE_URL`, `DATAFORGE_MODEL`, `DATAFORGE_LOCAL_API_KEY` respectively. Clear the clipboard. Keep keys out of source, shell history, logs and screenshots.
4. Close the chat view, leave Desktop running and run the check below. **Revoke keys / Thu hồi khóa** invalidates all issued keys. Expect HTTP 401 on the next request with an old key. **Stop serving** releases the port and invalidates keys. Quitting Desktop also stops the model. Refresh the profile after restarting.

Rời màn hình chat vẫn dùng được API. Thoát ứng dụng sẽ dừng API. Mỗi lần sao chép tạo thêm một khóa. Hãy thu hồi khóa sau khi thử.

## OpenAI Python · Kiểm tra mô hình

Set `GGUF_FILE` to the original local file. The stable ID is `df-` plus the 64 lowercase SHA-256 digits of its bytes. Compare the file hash with a trusted publisher digest as well. The check below rejects a different model before sending text. It uses one loopback URL, no environment proxies, redirects, retries or remote fallback.

```python
import hashlib, os, re
import httpx
from openai import OpenAI

url = os.environ["DATAFORGE_URL"]
if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/v1", url):
    raise ValueError("Expected DataForge loopback URL")
with open(os.environ["GGUF_FILE"], "rb") as gguf:
    model = "df-" + hashlib.file_digest(gguf, "sha256").hexdigest()
if model != os.environ["DATAFORGE_MODEL"]:
    raise ValueError("Profile and GGUF differ")
with OpenAI(base_url=url, api_key=os.environ["DATAFORGE_LOCAL_API_KEY"],
            max_retries=0, http_client=httpx.Client(trust_env=False, follow_redirects=False)) as client:
    if [item.id for item in client.models.list().data] != [model]:
        raise ValueError("Unexpected served model")
    reply = client.chat.completions.create(
        model=model, messages=[{"role": "user", "content": "Say OK"}], stream=False)
    if reply.model != model or not reply.choices[0].message.content:
        raise ValueError("Unexpected chat reply")
    print("Local chat OK")
```

Tested with Python 3.14, OpenAI 2.54.0 and HTTPX 0.28.1 against the Rust gateway with a mock worker. Python 3.11+ required. The gateway supports `GET /v1/models` and `POST /v1/chat/completions` (JSON or streaming events). Workspace, training and MCP controls are outside this API.

## Hermes Agent · Cấu hình riêng

Use a fresh, isolated `config.yaml`. Replace the port and full model ID with the verified values. Leave the key reference literal. Remove legacy `fallback_model`, provider overrides and remote credentials. Confirm the effective provider is custom and the fallback chain is empty.

```yaml
model:
  provider: custom
  default: "df-<sha256>"
  base_url: "http://127.0.0.1:<port>/v1"
  api_mode: chat_completions
  api_key: "${DATAFORGE_LOCAL_API_KEY}"
  streaming: false
fallback_providers: []
```

Checked with an isolated installed Hermes Agent build reporting version `0.0.0`. Its resolver selected the custom loopback route, chat completions and an empty fallback chain. A live Hermes conversation with a real GGUF remains unverified.

## Chat vs client-side tool calling · Gọi công cụ

**Chat** can work even when tools fail. **Probe tools** asks the worker for one structured `get_local_time` call with `{"format":"short"}`. It executes nothing. Plain text, a finish reason alone or malformed arguments do not pass. Only the client can choose to run a tool. For a harmless client check, return a fixed time string locally for that exact call and reject everything else.

Chỉ coi gọi công cụ là đã kiểm chứng cho đúng mô hình, mẫu chat và runtime vừa thử. Đổi một trong ba thì thử lại. A passing probe does not certify a full Hermes tool loop.
