# DataForge — Connector Contract

**Architecture baseline:** v4.1
**Status:** M0 contract

---

## 1. Purpose

Connector framework tách:

```text
discover source
≠
download/materialize source
```

Canonical architecture:

```text
ConnectorRegistry
├── AccessConfig
├── ConnectionConfig
├── Indexer
└── Materializer
```

Mục tiêu:

```text
enumerate without downloading everything
detect source changes before expensive materialization
keep secrets outside normal config/signature
allow remote resume
make connector components independently testable
```

---

## 2. AccessConfig

`AccessConfig` chứa **secret only**.

Ví dụ:

```text
token
API key
cookie secret
OAuth credential reference
username/password secret
```

Không đặt normal semantic configuration ở đây.

Secret values:

```text
must redact in repr/log
must not enter cache signature
must not enter provenance
must not enter normal diagnostics
```

---

## 3. ConnectionConfig

`ConnectionConfig` chứa non-secret connection semantics:

```text
host
project
account name/id
bucket
repository
dataset
base URL
region
options
```

và reference tới `AccessConfig`.

Conceptually:

```python
@dataclass(frozen=True)
class ConnectionConfig:
    ...
    access: Secret[AccessConfig] | None
```

Normalized non-secret ConnectionConfig MAY tham gia connector/stage signature.

Secret value không tham gia.

---

## 4. SourceDescriptor

`SourceDescriptor` là connector DTO, không phải canonical Record.

Minimum conceptual form:

```python
@dataclass(frozen=True)
class SourceDescriptor:
    source_id: str
    kind: str
    locator: str

    source_version: str | None = None
    content_hash: str | None = None
    modified_at: datetime | None = None

    metadata: Mapping[str, Any] = ...
```

`locator` là provider/source identity, không nhất thiết là local file path.

SourceDescriptor không chứa bulk source content.

---

## 5. Indexer

```python
class Indexer(Protocol):

    def index(
        self,
        connection: ConnectionConfig,
    ) -> Iterable[SourceDescriptor]:
        ...
```

Indexer owns:

```text
remote/local enumeration
source identity discovery
version/change metadata discovery
lightweight metadata
```

Indexer MUST NOT materialize/download every full source merely to enumerate it unless provider API makes that technically unavoidable.

Enumeration phải streaming được.

---

## 6. Materializer

```python
class Materializer(Protocol):

    def materialize(
        self,
        descriptor: SourceDescriptor,
        ctx: MaterializeContext,
    ) -> MaterializedSource:
        ...
```

Conceptually:

```python
@dataclass(frozen=True)
class MaterializedSource:
    asset: SourceAsset
    artifact: ArtifactRef
```

Materializer owns:

```text
fetch/download/read source payload
verify acquired object
create immutable source Artifact
attach source provenance
```

It does not parse the document/media into downstream Records.

Parsing/extraction là Stage/parser responsibility.

---

## 7. SourceAsset relationship

`SourceAsset` là canonical asset-level domain model.

SourceDescriptor cung cấp source-side identity/version metadata.

Materialization tạo immutable Artifact và canonical `SourceAsset` representation with:

```text
id/source_id
kind
source locator
source_version
content_hash when known
metadata
provenance
```

`Record` chỉ xuất hiện sau extract/parse/partition.

---

## 8. ConnectorRegistry

Conceptually:

```python
ConnectorRegistry.register(
    kind="youtube",
    indexer=YouTubeIndexer,
    materializer=YouTubeMaterializer,
    connection_config=YouTubeConnectionConfig,
)
```

Registry resolves connector implementation from logical source kind.

Registry MUST NOT instantiate every optional connector eagerly.

---

## 9. Optional dependency policy

Connector optional dependencies MUST lazy-load.

Installing core DataForge must not require every remote SDK.

Example future extras:

```text
dataforge[gdrive]
dataforge[s3]
dataforge[unstructured]
```

Missing optional dependency must produce clear diagnostic, not import-time failure for unrelated profiles.

---

## 10. Change detection

Connector path must support source version/change detection.

Canonical rule:

```text
same source_id
+ same reliable content hash/version
→ reuse existing materialization where valid
```

Changed hash/version:

```text
→ new source identity version
→ downstream dependency invalidation
```

Filename alone is insufficient.

When provider supplies both version and content hash, implementation MAY preserve both.

---

## 11. Cache/resume

Connector itself does not own global Stage cache.

Control plane decides reuse based on:

```text
source_id
source_version
content_hash when available
published Artifact
```

Remote resume must not require re-download of already-valid immutable Artifact.

Partial/unpublished download does not count as complete materialization.

---

## 12. Error semantics

Connector errors use `DF100–199`.

Known errors SHOULD include safe fields only.

Examples:

```text
authentication failed
source not found
permission denied
rate limited
temporary network failure
source changed during materialization
unsupported source
optional dependency missing
```

Raw provider exception text must not be exposed automatically.

Provider request ID may be preserved if safe.

---

## 13. Ownership

### Registry

```text
implementation discovery
logical connector kind mapping
```

### AccessConfig

```text
secrets only
```

### ConnectionConfig

```text
normal provider connection semantics
```

### Indexer

```text
enumeration
SourceDescriptor
change metadata
```

### Materializer

```text
payload acquisition
immutable source Artifact
SourceAsset materialization provenance
```

### ArtifactStore

```text
temp write
atomic publication
hash/integrity
```

### SQLite/control plane

```text
source index
version history
Artifact refs
materialization state
resume/cache state
diagnostics
```

---

## 14. Security/provenance

Secret values MUST NOT appear in:

```text
SourceDescriptor
SourceAsset metadata
Artifact metadata
cache signature
durable path
logs
diagnostic bundle
```

Source provenance should retain:

```text
connector kind
source_id
safe locator
source_version
content hash
acquisition timestamp
Materializer version/config identity where relevant
```

Credential-bearing URLs must be sanitized before persistence.

---

## 15. Acceptance tests — S5

Implement a mock remote connector.

Verify:

```text
Indexer enumerates without full download
Materializer handles one descriptor independently
secret never appears in repr/log/signature
same version/hash reuses valid Artifact
changed version/hash invalidates materialization dependency
remote enumeration streams
interrupted temp materialization does not become complete
optional connector dependency lazy-loads
```

Also test:

```text
LocalIndexer
LocalMaterializer
```

using the same interface.

---

## 16. Implementation MUST NOT

Connector implementation MUST NOT:

1. merge AccessConfig and ConnectionConfig;
2. include secret values in cache/signature;
3. require downloading all items during index;
4. make Indexer also perform document parsing;
5. make Materializer also become global parser/chunker;
6. use filename alone for change detection;
7. write bulk payload into SQLite;
8. expose credential-bearing locator;
9. eagerly import every connector dependency;
10. treat temp/partial download as complete;
11. replace ConnectorRegistry with provider-specific conditionals throughout core;
12. hard-code Unstructured's full ETL chain as DataForge global pipeline.

---

## 17. ADR relationship

Implements existing v4.1 locked connector architecture.

No new ADR required.

If an ADR exists for source architecture, record explicitly:

```text
enumeration separated from materialization
secrets separated from normal connection config
SourceDescriptor is connector DTO, SourceAsset is canonical domain object
```
