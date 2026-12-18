# DataForge — Stage Contract

**Architecture baseline:** v4.1
**Status:** M0 contract
**Scope:** contract giữa `Stage`, `Pipeline`, `Executor`, `ArtifactStore` và control plane.

---

## 1. Purpose

`Stage` là đơn vị biến đổi nhỏ nhất trong Pipeline.

Stage định nghĩa:

- nó nhận loại dữ liệu gì;
- tạo loại dữ liệu gì;
- cần resource gì;
- chạy streaming hay bounded batch;
- có cache được hay không;
- có resumable hay không;
- là internal hay external;
- logic transformation của chính nó.

Stage **không quyết định cách hoặc nơi execution xảy ra**.

```text
Pipeline = WHAT
Executor = HOW / WHERE
Stage    = TRANSFORMATION
```

Mục tiêu của contract là để cùng một Stage có thể chạy dưới `LocalExecutor` ở V1 và executor khác sau này mà không rewrite transformation logic.

---

## 2. Core data types

### 2.1 `IOContract`

```python
@dataclass(frozen=True)
class IOContract:
    type_id: str
    schema_version: str
    required_fields: tuple[str, ...] = ()
```

Ví dụ `type_id`:

```text
source_asset
record
artifact_ref
teacher_input
teacher_result
candidate
qa_result
```

`SourceAsset + Record` vẫn là canonical data model chính.

Các DTO chuyên biệt không được trở thành canonical model thay thế.

---

### 2.2 `ResourceSpec`

M0 dùng resource declaration nhỏ:

```python
@dataclass(frozen=True)
class ResourceSpec:
    cpu: float = 1.0
    memory_mb: int | None = None
    gpu: int = 0
    gpu_memory_mb: int | None = None
    network: bool = False
```

Đây là requirement/hint của Stage.

Stage MUST NOT chọn:

```text
thread/process
worker id
machine
LocalExecutor/RayExecutor/ProcessExecutor
concurrency toàn pipeline
```

Executor sở hữu các quyết định trên.

---

### 2.3 `BatchPolicy`

```python
@dataclass(frozen=True)
class BatchPolicy:
    mode: Literal["stream", "batch"] = "stream"
    max_items: int | None = None
```

`stream` là mặc định.

`batch` chỉ dùng khi thuật toán/provider thực sự cần bounded batch.

`max_items` là upper bound, không phải guarantee rằng Executor luôn đưa đúng số item đó.

Budget đặc thù của external provider như token/character limit thuộc `EXTERNAL_STAGE_CONTRACT`.

---

### 2.4 `CachePolicy`

```python
@dataclass(frozen=True)
class CachePolicy:
    enabled: bool = True
```

Stage chỉ **khai** cache policy.

Stage MUST NOT tự quản global Stage cache.

---

### 2.5 `StageSpec`

```python
@dataclass(frozen=True)
class StageSpec:
    name: str
    stage_class: str
    stage_version: str

    input: IOContract
    output: IOContract | None

    resources: ResourceSpec
    batch: BatchPolicy
    cache: CachePolicy

    execution_kind: Literal["internal", "external"]
    resumable: bool
```

`stage_class` phải là stable logical implementation identifier.

Không được dùng:

```text
repr(instance)
memory address
PID
temporary path
```

làm identifier.

`stage_version` phải đổi khi code thay đổi theo cách có thể làm thay đổi output semantics với cùng input/config.

Config thay đổi bình thường không bắt buộc bump `stage_version` vì config đã tham gia Stage signature.

---

## 3. Stage interface

### Streaming Stage

```python
class Stage(Protocol):

    @property
    def spec(self) -> StageSpec:
        ...

    def setup(self, ctx: StageContext) -> None:
        ...

    def process(
        self,
        inputs: Iterable[Any],
        ctx: StageContext,
    ) -> Iterator[Any]:
        ...

    def teardown(
        self,
        ctx: StageContext,
    ) -> None:
        ...
```

### Bounded batch Stage

Stage có `BatchPolicy.mode == "batch"` MAY implement:

```python
def process_batch(
    self,
    batch: Sequence[Any],
    ctx: StageContext,
) -> Iterable[Any]:
    ...
```

Stage không cần implement cả hai processing modes.

---

## 4. Streaming invariant

Đường mặc định là:

```text
Iterable input
→ Stage
→ yield output
```

Stage xử lý dataset lớn MUST NOT yêu cầu load toàn dataset vào RAM chỉ vì implementation convenience.

Không được làm mặc định:

```python
records = list(all_records)
```

với dataset có thể lớn không giới hạn.

Bounded batching được phép.

Large structured artifacts ưu tiên JSONL/NDJSON + iterator.

---

## 5. StageContext

`StageContext` là execution context hạn chế do Executor cấp.

M0 cần cung cấp logical capability cho:

```text
run_id
stage_run_id
attempt
temporary ArtifactStore writes
published Artifact reads
secret resolution
diagnostics / telemetry
cancellation
```

Stage MUST NOT phụ thuộc vào concrete `LocalExecutor`.

Stage MUST NOT được cấp unrestricted SQLite connection như normal Stage API.

---

## 6. Invariants

### 6.1 Immutable input

Stage coi:

```text
SourceAsset
Record
published Artifact
```

là immutable input.

Không mutate object canonical tại chỗ.

Transform tạo output object mới.

---

### 6.2 Lineage

Derived `Record` phải giữ nguồn gốc.

Tối thiểu khi applicable:

```text
asset_id
parent_ids
producer stage
transform information
```

Stage segmentation/chunking phải giữ parent lineage.

Subtitle/media canonical path phải giữ timestamp và source lineage.

Stage làm mất invariant này không được dùng trong canonical subtitle path.

---

### 6.3 Deterministic identity

Nếu một deterministic Stage tạo nhiều output từ cùng input, output identity phải deterministic.

Không được phụ thuộc vào:

```text
worker scheduling order
PID
wall-clock time
temporary path
```

---

### 6.4 No hidden durable state

Python memory, local class fields hoặc temp files không phải durable resume state.

Durable completion phải dựa trên:

```text
published Artifact
+
SQLite/control-plane state
```

---

## 7. Canonical lifecycle

Một Stage execution attempt chạy theo thứ tự:

```text
precondition
→ immutable input
→ validate input contract
→ compute stage signature
→ cache lookup
→ allocate resources
→ setup
→ execute
→ write temp output
→ validate output
→ teardown
→ atomic publish
→ state transition
```

### Cache hit

Nếu Stage cache hợp lệ:

```text
setup()      không chạy
process()    không chạy
teardown()   không chạy
```

Executor reuse immutable published Artifacts.

---

### Setup

`setup()` chỉ dành cho execution-local resources, ví dụ:

```text
load model
initialize parser
open client
allocate temporary resource
```

Không dùng `setup()` để quyết định scheduling/backend.

---

### Execute

Stage có thể:

```text
1 → 1
1 → N
1 → 0
N → M bounded batch
```

Filter là output zero hợp lệ nếu đó là semantics đã khai báo của Stage.

---

### Teardown

Nếu `setup()` thành công, Executor phải cố gọi `teardown()` khi attempt kết thúc, kể cả khi processing fail.

`teardown()` không được publish partial successful state.

Cleanup failure phải trở thành diagnostic riêng.

---

### Publish

Processing logic không được biến temp output thành final Artifact trực tiếp.

Executor phối hợp ArtifactStore để:

```text
temp
→ validate
→ publish_atomic
→ SQLite success state
```

Stage chỉ được coi là success sau khi required outputs đã publish thành công.

---

## 8. Stage signature

Canonical Stage cache identity:

```text
stage_signature =
SHA256(
    stage_class
    + stage_version
    + normalized_non_secret_config
    + schema_version
    + ordered_input_dependency_hashes
)
```

`ordered_input_dependency_hashes` là:

```text
Artifact content hashes
```

hoặc source content/version identity khi input boundary chưa phải Artifact.

Secret MUST NOT tham gia signature.

Output Artifact lưu:

```text
producer_stage_signature
```

---

## 9. Cache semantics

Stage cache được sở hữu bởi Executor/cache layer.

Cache hit chỉ hợp lệ khi:

```text
signature match
all output Artifacts exist
Artifact integrity valid
schema compatible
```

Path hoặc filename không đủ làm cache identity.

Changing downstream Stage config:

```text
upstream Artifact reused
downstream rerun
```

Changing upstream input content/source version:

```text
affected dependency chain invalidated
```

---

## 10. Resume semantics

`resumable=True` nghĩa là Stage có thể được tiếp tục/reused dựa trên durable completed work.

Resume MUST dựa trên:

```text
published Artifact
deterministic shard/batch identity khi có
SQLite/control state
```

Temp files không chứng minh completion.

Process memory không chứng minh completion.

Executor sở hữu quyết định resume.

---

## 11. Failure semantics

Known Stage failures SHOULD dùng structured error:

```python
@dataclass
class StageError(Exception):
    code: str
    safe_summary: str
    retryable: bool = False
    item_id: str | None = None
    provider_request_id: str | None = None
```

`code` dùng DataForge `DFxxx`.

Unknown exception được Executor normalize thành safe diagnostic.

Raw exception text MUST NOT tự động dump ra user-facing diagnostics.

Nếu Stage execution fail:

```text
temp outputs remain unpublished
Stage state != success
downstream does not execute from failed output
```

Retry policy thuộc Executor/profile, không thuộc Stage.

Stage MUST NOT implement infinite retry loops.

---

## 12. Ownership

### Stage owns

```text
transformation logic
StageSpec
input/output semantics
resource declaration
stream/batch transformation
lineage produced by transformation
known error classification
```

### Pipeline owns

```text
ordered Stage composition
profile Stage configuration
WHAT must run
```

### Executor owns

```text
HOW/WHERE execution
worker/backend selection
resource allocation
input contract enforcement
batch scheduling
cache lookup
retry
resume
cancellation
Stage lifecycle
publication coordination
state transition
```

### ArtifactStore owns

```text
temp storage
published Artifact bytes
hash/stat/open
atomic publication
```

### SQLite/control plane owns

```text
run state
Stage attempt state
Artifact index
cache index
locks
diagnostics
metrics
```

SQLite does not own bulk dataset/media payload.

---

## 13. Security and provenance

Secrets:

```text
MUST NOT enter cache signature
MUST NOT enter provenance
MUST NOT enter normal logs
MUST NOT enter diagnostic bundle
```

Stage output provenance must make it possible to recover:

```text
producer Stage
stage_version
producer_stage_signature
source/input Artifact identity
run/stage attempt
Record parent/source lineage
```

without relying on chat history.

---

## 14. Acceptance tests

### S1 baseline

```text
Reader → Uppercase → Writer
```

Verify:

```text
same Pipeline works with LocalExecutor
Stage resources visible
setup/teardown called
invalid input rejected before process
Stage has no LocalExecutor dependency
```

### Streaming

Synthetic large iterable:

```text
input consumed incrementally
output yielded incrementally
memory bounded relative to batch size
```

### Cardinality

Verify:

```text
1→1
1→N
filter / 1→0
bounded batch
```

### Cache

Verify:

```text
same config/input → cache hit
change downstream config → upstream reuse
change input content/version → correct invalidation
secret change alone → signature unchanged
```

### Failure

Verify:

```text
processing exception → no final publish
temp output != completed output
retry controlled by Executor
diagnostic uses safe code/summary
```

### Resume

Verify:

```text
published completed work reusable
temp-only work reruns
```

### Provenance

Every derived Record/Artifact remains traceable to producer and upstream identity.

---

## 15. Implementation MUST NOT

Implementation MUST NOT:

1. let Stage choose Executor/backend;
2. let Stage own global worker scheduling;
3. let Stage write directly into SQLite state tables;
4. let Stage own global Stage cache;
5. use path/filename alone as cache identity;
6. include secrets in signatures;
7. mutate published Artifact;
8. mutate canonical input in place;
9. publish output before validation;
10. treat temp output as resumable completion;
11. require unbounded whole-dataset memory;
12. silently discard invalid records;
13. silently destroy timestamp/source lineage;
14. implement provider-specific waiting state inside generic Stage core;
15. introduce DAG-specific Stage semantics in M0;
16. use process-local memory as authoritative checkpoint.

---

## 16. ADR relationship

This contract implements existing decisions in:

```text
ADR-0001 Pipeline-Executor separation
ADR-0002 Record data model
ADR-0003 Artifact immutability
ADR-0004 Stage signature cache
ADR-0008 Diagnostic-first
```

No new ADR is required.

Existing ADRs should explicitly mention:

```text
Stage processing ABI is streaming-first
Executor owns Stage cache/resume/retry/publication coordination
Stage never chooses execution backend
Stage success happens only after atomic Artifact publication
```
