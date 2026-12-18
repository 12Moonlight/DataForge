# DataForge — Artifact Contract

**Architecture baseline:** v4.1
**Status:** M0 contract

---

## 1. Purpose

`Artifact` là immutable durable data-plane object của DataForge.

Ví dụ:

```text
source snapshot
media
audio
JSONL/NDJSON
parsed document output
teacher request
teacher raw response
manifest
candidate batch
QA evidence
final/master dataset
training export
subtitle export
audit evidence
```

Artifact cung cấp boundary cho:

```text
resume
cache
audit
provenance
external handoff
crash recovery
reproducibility
```

---

## 2. Core types

```python
@dataclass(frozen=True)
class ArtifactRef:
    artifact_id: str
    content_hash: str
```

`artifact_id` là opaque logical ID.

Không giả định:

```text
artifact_id == path
artifact_id == filename
artifact_id == SHA256
```

---

```python
@dataclass(frozen=True)
class Artifact:
    artifact_id: str
    content_hash: str
    size_bytes: int
    media_type: str

    schema_id: str | None = None
    schema_version: str | None = None

    producer_stage_signature: str | None = None
    source_asset_id: str | None = None

    metadata: Mapping[str, Any] = ...
    provenance: Mapping[str, Any] = ...
```

`metadata/provenance` phải nhỏ.

Bulk payload không nằm trong metadata.

---

## 3. Hash

M0 dùng algorithm-qualified SHA-256:

```text
sha256:<hex>
```

Hash tính trên exact published bytes.

Filename không thay thế content hash.

Source version có thể bổ sung dependency identity nhưng không thay thế Artifact content hash sau materialization.

---

## 4. ArtifactStore

Minimum contract:

```python
class ArtifactStore(Protocol):

    def put_temp(...) -> TempArtifactWriter:
        ...

    def publish_atomic(...) -> ArtifactRef:
        ...

    def open(ref: ArtifactRef) -> BinaryIO:
        ...

    def exists(ref: ArtifactRef) -> bool:
        ...

    def hash(ref: ArtifactRef) -> str:
        ...

    def stat(ref: ArtifactRef) -> ArtifactStat:
        ...
```

V1:

```text
LocalArtifactStore
```

Future:

```text
FsspecArtifactStore
S3ArtifactStore
```

Physical storage layout không thuộc domain contract.

---

## 5. Immutable publication

Canonical lifecycle:

```text
put_temp
→ streaming write
→ close
→ validate
→ hash/stat
→ publish_atomic
→ SQLite index/state
```

Final Artifact chỉ được observable ở hai trạng thái:

```text
absent
published + complete
```

Không có valid state:

```text
published-but-half-written
```

---

## 6. Temp semantics

Temp artifact:

```text
is not canonical
is not cacheable completion
is not resumable completion
is not downstream input
```

Crash trước publish:

```text
final Artifact absent
Stage not successful
```

Abandoned temp objects MAY được cleanup sau.

---

## 7. Immutability invariant

Sau `publish_atomic()`:

```text
payload bytes immutable
content hash immutable
producer provenance immutable
```

Muốn thay content:

```text
create a new Artifact
```

Không sửa file rồi giữ nguyên logical published identity.

---

## 8. Streaming/bounded memory

`put_temp()` phải hỗ trợ incremental write.

JSONL/NDJSON artifact helpers phải hỗ trợ:

```text
record iterator
streaming writer
streaming reader
streaming validator
```

Large Artifact MUST NOT yêu cầu giữ toàn payload trong RAM.

---

## 9. Artifact and Stage boundary

Không bắt mọi tiny Python transform serialize ra file.

Nhưng Stage boundary có ý nghĩa cho:

```text
resume
cache
external handoff
audit
expensive computation
```

phải tạo published Artifact.

Executor/profile xác định boundary theo contract, không dựa vào implementation accident.

---

## 10. Cache

Stage cache mapping:

```text
stage_signature
→ ArtifactRef[]
```

chỉ được trỏ tới published Artifacts.

Cache hit invalid nếu:

```text
Artifact missing
hash mismatch
schema incompatible
only temp object exists
```

Output lưu:

```text
producer_stage_signature
```

ArtifactStore không tự quyết định Stage cache policy.

---

## 11. Resume

Sau restart:

```text
published + valid → reusable
temp only         → incomplete
```

Không đoán completion từ tên file như:

```text
final
done
complete
```

mà chưa verify Artifact/index/hash.

---

## 12. SQLite ownership

SQLite MAY lưu:

```text
artifact_id
content_hash
size
media_type
schema
producer signature
provenance index
storage locator
references
state
```

SQLite MUST NOT là canonical store cho:

```text
media
large document
bulk JSONL
teacher batch payload
training dataset payload
```

---

## 13. Error semantics

Minimum Artifact failure classes:

```text
ARTIFACT_NOT_FOUND
ARTIFACT_CORRUPT
ARTIFACT_VALIDATION_FAILED
ARTIFACT_PUBLISH_FAILED
ARTIFACT_STORE_UNAVAILABLE
ARTIFACT_COLLISION
```

Các lỗi map về `DF000–099`.

Corrupt Artifact:

```text
must fail closed
must not be accepted as cache hit
```

---

## 14. Provenance

Derived Artifact phải trace được ít nhất:

```text
producer Stage
stage_version
producer_stage_signature
input Artifact IDs/hashes
SourceAsset/source version nếu applicable
schema version
run/stage attempt
```

Raw provider response và normalized output là hai Artifacts khác nhau khi cần audit.

---

## 15. Security

Artifact metadata/path/index MUST NOT chứa:

```text
password
API key
cookie
access token
credential-bearing URL
long-lived signed URL as canonical locator
```

Credentials được resolve riêng.

Diagnostic không dump Artifact contents mặc định.

Payload bản thân Artifact có thể chứa private training/source data; secrecy của payload là policy riêng, không phải lý do phá immutable Artifact semantics.

---

## 16. Source of truth

Hierarchy:

```text
raw source / source snapshot
        ↓
immutable canonical Artifact
        ↓
reviewed final/master records
```

Không phải source of truth:

```text
SQLite
Argilla
ChatGPT chat
vector DB
RAG index
```

---

## 17. Acceptance tests

### Atomicity

```text
write temp
crash
```

Expected:

```text
no final Artifact
no cache success
no completed Stage state
```

### Integrity

After publish:

```text
open() bytes
hash() == Artifact.content_hash
stat().size == actual size
```

### Immutability

Attempt overwrite different bytes:

```text
reject
or publish as new Artifact
```

### Cache

Verify:

```text
same config/input → reuse
downstream config change → upstream Artifact untouched
input content change → new dependency chain
```

### Corruption

Modify published test bytes.

Expected:

```text
hash mismatch
cache rejected
DF0xx diagnostic
```

### Streaming

Large JSONL:

```text
incremental write/read/validate
bounded memory
```

### Resume

```text
published A + temp B
restart
→ A reusable
→ B incomplete
```

---

## 18. Implementation MUST NOT

Implementation MUST NOT:

1. mutate published Artifact;
2. expose temp as final;
3. publish before validation;
4. use filename alone as Artifact identity;
5. use local absolute path as domain identity;
6. place bulk payload in SQLite;
7. assume payload fits RAM;
8. accept hash mismatch silently;
9. change published provenance in place;
10. delete upstream Artifact merely because downstream config changed;
11. embed secrets in metadata/path;
12. require all future ArtifactStore implementations to expose filesystem paths;
13. make Argilla/vector DB/provider chat canonical storage;
14. repair corrupt published content in place under the same identity.

---

## 19. Explicitly out of scope for M0

Not locked yet:

```text
directory layout
S3 key layout
content-addressed physical storage
deduplication strategy
GC algorithm
retention duration
compression policy
encryption implementation
multi-region storage
```

These require evidence/use case before becoming architecture constraints.

---

## 20. ADR relationship

Implements:

```text
ADR-0003 Artifact immutability
ADR-0004 Stage signature cache
```

No new ADR required.

ADR-0003 should explicitly record:

```text
temp → validate → atomic publish
published Artifact immutable
temp does not count as durable completion
```
