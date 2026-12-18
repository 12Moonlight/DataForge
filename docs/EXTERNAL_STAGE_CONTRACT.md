# DataForge — External Stage Contract

**Architecture baseline:** v4.1
**Status:** M0 contract

---

## 1. Purpose

External Stage xử lý transformation mà execution hoàn thành bên ngoài current DataForge process.

Examples:

```text
ChatGPT file handoff
OpenAI/Gemini batch API
human translation/review
future remote teacher provider
```

Pipeline không cần biết provider là:

```text
browser/chat
API
human
remote worker
```

Tất cả dùng generic `ExternalJob`.

---

## 2. ExternalJobState

Canonical states:

```python
class ExternalJobState(str, Enum):
    PREPARED = "PREPARED"
    PENDING = "PENDING"
    PARTIAL = "PARTIAL"
    READY = "READY"
    IMPORTED = "IMPORTED"
    INVALID = "INVALID"
    FAILED = "FAILED"
```

Không thêm:

```text
WAITING_FOR_CHATGPT
CHATGPT_DONE
HUMAN_FINISHED
```

vào generic core state model.

Provider-specific UI labels có thể tồn tại ở adapter layer.

---

## 3. ExternalJob

Minimum logical schema:

```python
@dataclass
class ExternalJob:
    id: str
    job_id: str
    stage_id: str

    provider: str
    batch_identity: str

    request_artifact_id: str
    response_artifact_id: str | None

    provider_job_id: str | None

    expected_records: int
    received_records: int

    attempt: int
    status: ExternalJobState

    metadata: Mapping[str, Any]
```

`batch_identity` deterministic từ input item identities/version + relevant batch contract.

Không dùng worker slot hoặc temp filename làm batch identity.

---

## 4. Request Artifact

External execution request phải được materialize thành Artifact khi batch đủ lớn/cần audit.

Request package tối thiểu có:

```text
request payload
manifest
batch identity
expected record count
prompt/provider version info
input hash
```

ChatGPT handoff dùng filesystem/ArtifactStore.

Không truyền batch lớn qua process-local queue làm sole durable representation.

---

## 5. Lifecycle

Canonical successful flow:

```text
PREPARED
→ PENDING
→ READY
→ IMPORTED
```

Partial provider result:

```text
PENDING
→ PARTIAL
→ READY
→ IMPORTED
```

Validation failure:

```text
READY
→ INVALID
```

Execution failure:

```text
PREPARED/PENDING/PARTIAL
→ FAILED
```

`PENDING` là valid waiting state, không phải error.

---

## 6. State meanings

### PREPARED

DataForge đã tạo và validate:

```text
request Artifact
manifest
batch identity
expected record set/count
```

nhưng request chưa được coi là handed/submitted.

---

### PENDING

Request đã được giao cho external system/worker.

Không có nghĩa provider bị treo.

Không auto-resubmit chỉ vì job đang PENDING.

---

### PARTIAL

Một phần output đã có nhưng chưa đủ contract hoàn tất.

Partial output phải được giữ làm evidence khi cần, nhưng không được merge như complete result.

---

### READY

Response Artifact đã có đủ để chạy import validation.

`READY` không có nghĩa output semantic-valid.

---

### IMPORTED

Response đã:

```text
structurally validated
normalized
mapped by ID
persisted as valid downstream output
```

Chỉ `IMPORTED` mới là successful completed external result.

---

### INVALID

Response tồn tại nhưng vi phạm hard contract.

Examples:

```text
missing ID
extra ID
duplicate ID
wrong schema
malformed JSONL
unsafe wrapper normalization
```

INVALID result không được merge.

---

### FAILED

External execution attempt thất bại trước valid import.

Raw evidence SHOULD được giữ nếu có.

---

## 7. Attempt/retry model

Mỗi external submission attempt phải giữ audit evidence riêng.

Retry MUST NOT overwrite previous request/response evidence.

New attempt uses:

```text
same logical batch identity when retrying same batch
attempt = previous + 1
new request/response Artifact identities
```

Repair subset là batch identity mới vì item set khác.

Only latest valid `IMPORTED` attempt may feed downstream result selection.

---

## 8. Core validation

External importer MUST fail closed.

At minimum verify:

```text
expected count
exact ID set
no duplicate IDs
no unknown IDs
schema valid
```

ChatGPT handoff **does not require output order equality**.

Importer:

```text
map by ID
→ reorder by canonical input index
```

Legacy adapter may enforce exact order if its legacy contract requires it.

---

## 9. ChatGPT adapter responsibilities

ChatGPT-specific adapter may do:

```text
prepare(records)
write request Artifact
write manifest
assign worker label optional
detect/import response
validate provider schema
normalize TeacherResult
```

It MUST NOT change generic ExternalJob state names.

Provider schema:

```text
id
text
changed
meaning_risk
notes
```

is adapter-level schema, not generic Record schema.

---

## 10. Batch policy

External batch splitter must consider multiple bounds.

Minimum supported concept:

```text
max_rows
max_estimated_tokens
max_chars
```

No global assumption such as:

```text
always 600 rows
```

may become core contract.

Batch size is operational/provider/profile configuration.

---

## 11. Request-level cache

Expensive external/inference calls have request cache separate from Stage cache.

Canonical pattern:

```text
request_hash =
SHA256(
    normalized_payload
    + provider
    + model/provider identity when known
    + prompt/version
)
```

Secret not included.

Only structurally valid result can become reusable request-cache output.

Retry/resume must not resubmit when valid cached/imported output already exists.

---

## 12. Resume behavior

On restart:

### IMPORTED

```text
reuse downstream output
do not resubmit
```

### READY

```text
run validator/import
do not resubmit first
```

### PENDING/PARTIAL

```text
inspect provider/outbox state
do not blindly create duplicate request
```

### INVALID/FAILED

Retry only according to explicit provider/profile policy.

No blind infinite retries.

---

## 13. Artifact ownership

Large external handoff uses ArtifactStore for:

```text
request
manifest
raw response
normalized response
validation evidence
```

SQLite stores:

```text
ExternalJob state
Artifact references
counts
attempt
provider identifiers
worker assignment
diagnostics
timestamps
```

SQLite does not store bulk teacher response payload as canonical data plane.

---

## 14. Provenance

Imported teacher result must retain enough provenance for:

```text
provider
ExternalJob id
attempt
batch identity
request Artifact hash
response Artifact hash
prompt version
worker/provider request id where applicable
```

Canonical source fields such as:

```text
source text
speaker
timestamp
source lineage
```

must not be overwritten by teacher adapter.

---

## 15. Security

External adapters MUST NOT persist:

```text
API key
session cookie
password
credential-bearing request header
secret-bearing signed URL
```

into:

```text
manifest
Artifact metadata
ExternalJob metadata
logs
diagnostics
cache signature
```

Provider error text must be sanitized.

Allowlisted machine fields MAY include:

```text
status
error code
provider request ID
safe summary
```

---

## 16. Acceptance tests — S3

Synthetic 20 Records:

```text
prepare
→ PREPARED
→ PENDING
→ mock response
→ READY
→ import
→ IMPORTED
```

Verify:

```text
reordered output accepted
missing ID rejected
duplicate ID rejected
extra ID rejected
wrong schema rejected
resume does not create second request
valid imported output reused
```

Additional tests:

```text
PENDING is not automatically FAILED
PARTIAL not mergeable
READY does not equal IMPORTED
retry preserves previous raw response
repair subset gets separate batch identity
secret absent from manifest/signature/log
```

---

## 17. Implementation MUST NOT

External implementation MUST NOT:

1. put ChatGPT-specific states into generic core;
2. treat PENDING as failure;
3. resubmit blindly on restart;
4. accept incomplete result because file exists;
5. merge PARTIAL result;
6. normalize missing/unknown IDs by guessing;
7. renumber output IDs;
8. require response order equality for ChatGPT;
9. overwrite raw response on retry;
10. put API credentials into request hash;
11. store large handoff payload primarily in SQLite;
12. let provider change canonical source/timestamp/speaker;
13. use worker slot as logical batch identity;
14. retry forever;
15. treat external provider chat/history as canonical source of truth.

---

## 18. ADR relationship

Implements:

```text
ADR-0005 External stage lifecycle
ADR-0003 Artifact immutability
ADR-0004 Stage/request cache
ADR-0008 Diagnostic-first
```

No new ADR required.

ADR-0005 should explicitly record:

```text
PENDING is a valid non-error state
READY != IMPORTED
retry preserves prior attempt evidence
ChatGPT order is not a hard gate; exact ID set/count is
resume must not duplicate already completed external requests
```
