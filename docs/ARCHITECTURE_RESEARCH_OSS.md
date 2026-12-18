# DataForge — Architecture Research from Open-Source Projects

**Ngày:** 2026-09-20
**Mục đích:** Ghi lại những gì DataForge nên dùng trực tiếp, nên mượn pattern, và không nên copy từ các project OSS đã nghiên cứu trước khi bắt đầu implementation.

---

## 1. Kết luận tổng quát

Không có repo duy nhất bao trọn mục tiêu của DataForge:

```text
multi-source ingest
+ media/ASR
+ training-data curation
+ external ChatGPT handoff
+ deterministic QA
+ human review
+ subtitle
+ fine-tuning export
+ future RAG/harness plugin
```

Chiến lược tốt nhất:

```text
DataForge = thin opinionated orchestration + contracts + provenance + diagnostics

reuse:
  Docling
  Argilla
  FFmpeg/Whisper
  optional Unstructured
  RAG frameworks

borrow architecture:
  NeMo Curator
  DataTrove
  Distilabel
  Unstructured-Ingest
```

---

## 2. NeMo Curator

Repo:
https://github.com/NVIDIA-NeMo/Curator

### Điều đáng học

NeMo Curator tách rõ:

```text
ProcessingStage
Pipeline
Executor/backend
Task
Resources
```

Stage khai:

```text
process/process_batch
resources
batch_size
setup/teardown
input/output requirements
resumability
```

Pipeline mô tả chuỗi stage; executor quyết định cách chạy.

### Áp dụng vào DataForge

**Nên áp dụng:**

```text
Pipeline != Executor
Stage resource declaration
input/output validation
setup/teardown
batch processing interface
is_resumable capability
```

**Không copy nguyên:**

```text
Ray/Xenna complexity ở MVP
LMDB/Ray checkpoint mechanism
GPU auto-scaling backend
```

DataForge V1 chỉ cần `LocalExecutor`, nhưng interface phải cho phép executor khác về sau.

---

## 3. DataTrove

Repo:
https://github.com/huggingface/datatrove

### Điều đáng học

DataTrove có canonical object rất nhỏ:

```text
Document:
  text
  id
  media
  metadata
```

Pipeline step nhận generator Document và yield Document.

Executor tách khỏi pipeline.

Khái niệm:

```text
job
task
shard
worker
completion markers
```

cho phép retry task nhỏ thay vì rerun toàn job.

### Áp dụng vào DataForge

**Nên áp dụng:**

```text
simple canonical Record
streaming iterable
step statistics
task/shard model khi scale
executor abstraction
small retry unit
```

**Điều chỉnh:**

DataForge cần asset-level provenance và training semantics nên không chỉ có `Document`.

Canonical model:

```text
SourceAsset
Record
Artifact
Candidate
```

### Không nên

Không biến DataForge thành text-only pipeline.

---

## 4. Distilabel

Repo:
https://github.com/argilla-io/distilabel

### Điều đáng học nhất

Distilabel có:

```text
Pipeline/DAG
Step
StepResources
cache/signatures
batch manager
offline batch generation
filesystem batch passing
```

Offline batch lifecycle đặc biệt phù hợp ChatGPT handoff:

```text
submit/prepare
→ save external job identity/state
→ stop/pending
→ rerun
→ recover cache
→ retrieve result
```

### Áp dụng vào DataForge

**Nên áp dụng:**

```text
generic ExternalJob lifecycle
stage signatures
partial cache reuse
filesystem passing for large batch
resource metadata
```

### Không nên copy ngay

Full DAG engine của Distilabel quá lớn cho M0.
DataForge dùng ordered pipeline trước; chỉ mở DAG khi có use case branch/fan-in thật.

---

## 5. Docling

Repo:
https://github.com/docling-project/docling

Docs:
https://docling-project.github.io/docling/

### Điều đáng học/dùng

`DocumentConverter`:

```text
input format
→ format-specific backend
→ format-specific pipeline
→ DoclingDocument
```

Document parsing là một subsystem độc lập và có output representation thống nhất.

### Quyết định

Docling là **default document parsing dependency dự kiến** cho:

```text
PDF
DOCX
PPTX
HTML
Markdown
và rich local docs khác
```

DataForge adapter:

```text
DoclingDocument
→ Record[]
```

Không đưa Docling object xuyên toàn core.

---

## 6. Unstructured + Unstructured-Ingest — phân tích sâu

Repos:
https://github.com/Unstructured-IO/unstructured
https://github.com/Unstructured-IO/unstructured-ingest

### 6.1. Vì sao repo này rất đáng tham khảo

Unstructured đã giải nhiều phần DataForge tương lai cần:

```text
file type dispatch
partitioning
rich element model
chunking
audio STT elements
remote connectors
source/destination registry
async vs multiprocessing
staging
embedding
vector DB upload
optional dependencies
error taxonomy
telemetry
```

### 6.2. Element model

`Element`/`ElementMetadata` có metadata rất rộng:

```text
source URL/version/locator
page
parent_id
coordinates
table information
languages
audio segment start/end
enrichment provenance
```

Điểm đáng lấy:

```text
metadata + lineage/provenance đi cùng unit dữ liệu
```

Không lấy giant schema làm core DataForge.

DataForge:

```text
Record.metadata = common metadata
Record.extensions = backend/profile extras
Record.lineage = parents + producer
```

### 6.3. Partition architecture

`partition_auto` detect file type rồi dispatch tới partitioner phù hợp.

DataForge nên dùng pattern:

```text
ParserRegistry
content_type → ParserBackend
```

Nhưng default rich-document path có thể dùng Docling trước.

### 6.4. Audio

Unstructured `partition_audio` tạo `NarrativeText` theo STT segment và giữ:

```text
segment_start_seconds
segment_end_seconds
```

Điểm quan trọng: code/docs cảnh báo generic chunking có thể drop segment timestamps.

Do DataForge subtitle coi timeline là canonical:

```text
không dùng generic Unstructured audio chunker làm canonical v1.
```

Chỉ benchmark nó như alternate extractor.

### 6.5. Chunking

`chunk_by_title` có:

```text
semantic title boundary
page boundary optional
soft max
hard max
token or char budget
overlap
original-elements lineage
streaming iterator
```

DataForge nên lấy pattern “semantic boundary first, size budget second”.

Subtitle không dùng text overlap vì sẽ tạo duplicate training semantics.

### 6.6. Ingest ETL

Unstructured-Ingest flow:

```text
Indexer
→ Downloader
→ Uncompressor
→ Partitioner
→ Chunker
→ Embedder
→ Stager
→ Uploader
```

Nó còn chọn:

```text
async → I/O heavy
multiprocessing → CPU heavy
```

Đây là pattern rất tốt.

Nhưng DataForge không dùng fixed chain này làm core; profile compose stage riêng.

### 6.7. Connector architecture

Đây là phần nên học mạnh nhất.

Tách:

```text
AccessConfig       # secrets
ConnectionConfig   # normal connection info + Secret access
IndexerConfig
Indexer
DownloaderConfig
Downloader
Uploader/Stager
Registry
```

DataForge nên gần như giữ tư tưởng này.

Tên `Downloader` có thể đổi thành `Materializer` vì nguồn DB/API có thể không download “file” theo nghĩa hẹp.

### 6.8. Deterministic working files

Unstructured-Ingest tạo intermediate files và hash config/identity để skip output đã có.

Điểm nên lấy:

```text
artifactized stages
deterministic IDs
working directory as resumable evidence
```

Điểm cần cải thiện:

Một số cache key dựa nhiều vào config + filename.
DataForge phải đưa **input artifact content hash/source version** vào stage signature.

### 6.9. Batch identity

`BatchFileData` tạo identifier deterministic từ ordered/sorted item identifiers + versions.

Nên tham khảo để tạo:

```text
ExternalBatch.batch_identity
```

### 6.10. Streaming/bounded memory

Unstructured staging hỗ trợ NDJSON streaming và ijson để tránh load file lớn toàn bộ vào RAM.

DataForge nên ưu tiên:

```text
NDJSON
iterator
streaming validator
streaming stager/exporter
```

cho artifact lớn.

### 6.11. Error safety

Unstructured không đưa raw exception text bừa bãi vào user-facing logs.
Nó allowlist machine-readable fields như status/error/request id để giảm nguy cơ leak credentials.

DataForge nên áp dụng:

```text
safe_error_summary()
secret-redacted diagnostic bundle
Secret config types
```

### 6.12. OpenTelemetry

Unstructured instrument step execution bằng spans và có thể export OTLP.

DataForge nên thiết kế metrics/span interface từ đầu, bật OTEL backend sau.

### 6.13. Điều không nên copy

```text
fixed RAG ETL chain
status dict thay durable state DB
cache key yếu hơn content-addressed dependency signature
non-atomic write path
early cache deletion
generic chunking làm mất timeline
ElementMetadata giant schema làm core
```

### 6.14. Dùng trực tiếp Unstructured ở đâu

Khuyến nghị:

```text
optional UnstructuredParserBackend
optional UnstructuredIngestExternalConnector
reuse chunk algorithms cho document/RAG profile nếu benchmark tốt
```

Không để `unstructured` thành bắt buộc cho media/subtitle profile.

### 6.15. So với Docling

**Docling mạnh hơn cho:**

```text
rich local document conversion
unified document representation
layout/table/document structure
```

**Unstructured mạnh hơn cho:**

```text
ETL/connectors
many source/destination integrations
element metadata
partition/chunk ecosystem
RAG-ready pipeline
```

DataForge nên hỗ trợ cả hai qua adapter, không cho chúng cạnh tranh làm core.

---

## 7. Argilla

Repo:
https://github.com/argilla-io/argilla

### Nên dùng

Review queue của DataForge có thể map:

```text
Candidate source/target → fields
QA flags/provenance → metadata
model proposal → suggestion
human decision/edit → response
```

DataForge giữ source of truth.
Argilla là review surface.

### Không nên

Không phụ thuộc Argilla để pipeline hoàn tất.
Không lưu canonical dataset chỉ trong Argilla.

---

## 8. Haystack

Repo:
https://github.com/deepset-ai/haystack

Nên học:

```text
component contracts
pipeline components
document converters/preprocessors
document-store adapters
```

DataForge chỉ cần exporter/adapter.

Không dùng Haystack làm core orchestration vì DataForge còn training-data semantics, external handoff và artifact audit riêng.

---

## 9. LlamaIndex

Docs:
https://developers.llamaindex.ai/

Nên học:

```text
Document → Node relationship
Transformation interface
node + transformation cache
docstore hash-based duplicate/change detection
vector store integration
```

Áp dụng:

```text
source_id + source hash/version
record parent lineage
RAG index as derived artifact
```

Không dùng LlamaIndex ingestion cache thay DataForge core cache.

---

## 10. Build vs Reuse

### Build ourselves

```text
domain contracts
Pipeline/Executor minimal core
ArtifactStore
SQLite state
stage/request cache
ExternalJob lifecycle
ChatGPT handoff
diagnostics/error catalog
quality/SILVER/GOLD
profiles
training exporters
plugin SDK
```

### Reuse directly

```text
FFmpeg
yt-dlp
Whisper/ASR backend
Docling
Argilla later
Haystack/LlamaIndex adapters later
```

### Optional reuse

```text
Unstructured parser/chunker
Unstructured-Ingest connector backend
DataTrove blocks for text dedup/filter at scale
Distilabel for API-based synthetic generation profile if useful later
```

---

## 11. Architecture changes accepted into DataForge v4

```text
V3 StageRunner
→ V4 Pipeline + Executor

many canonical units
→ SourceAsset + central Record + DTOs

ChatGPT-specific wait states
→ generic ExternalJob lifecycle

ad-hoc cache keys
→ stage signature + input artifact hashes
  + request-level expensive inference cache

simple source adapter
→ registry + AccessConfig + ConnectionConfig + Indexer + Materializer

custom document parsers
→ Docling/Unstructured parser adapters

future self-built review UI
→ Argilla adapter

RAG integrated into core
→ Haystack/LlamaIndex adapters outside core
```

---

## 12. Trước khi code chính thức

Chạy architecture spikes:

```text
S1 Pipeline/Executor
S2 artifact/cache
S3 external handoff
S4 Docling vs Unstructured
S5 connector mock
S6 Argilla round-trip
```

Chỉ sau khi S1–S5 pass mới khóa M0/M1 implementation.

---

## 13. Sources nghiên cứu

- NeMo Curator: https://github.com/NVIDIA-NeMo/Curator
- DataTrove: https://github.com/huggingface/datatrove
- Distilabel: https://github.com/argilla-io/distilabel
- Docling: https://github.com/docling-project/docling
- Docling architecture: https://docling-project.github.io/docling/concepts/architecture/
- Unstructured: https://github.com/Unstructured-IO/unstructured
- Unstructured Ingest: https://github.com/Unstructured-IO/unstructured-ingest
- Argilla: https://github.com/argilla-io/argilla
- Haystack: https://github.com/deepset-ai/haystack
- LlamaIndex: https://github.com/run-llama/llama_index
