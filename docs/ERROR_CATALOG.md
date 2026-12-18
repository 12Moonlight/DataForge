# DataForge Error Catalog

**Scope warning:** this Markdown table is a partial historical snapshot; it
does not enumerate the full current runtime catalog. The executable source of
truth is `src/dataforge/diagnostics/catalog.py`. In particular, current
document/subtitle/teacher/review/dataset diagnostics from `DF230` onward are
not fully listed below. Do not use this partial table to allocate new codes.
The M9 `DF700–DF711` assignments are listed separately below.

Exact registered and Manager-locked per-code allocations take precedence over
broad diagnostic-family labels. Current exact allocations include
`DF450–DF456` for Dataset Split, `DF470–DF481` for Dataset Export,
`DF482–DF491` for the M10 review adapter, and `DF499` for Dataset internal
errors. These ranges are intentionally not renumbered to fit a coarse family
summary; the runtime catalog remains the executable source of truth.

M10 external-review adapter diagnostics use only the Manager-allocated
`DF482–DF491` range. `DF492–DF498` remain reserved and unallocated.

Core/state and M8 scheduler diagnostics use `DF000–DF099`; M8's bounded
scheduler allocation is `DF021–DF027`. M3 uses `DF100–DF199`. The `DF200–DF299`
numeric block contains media/ASR codes plus the later document and subtitle
codes. The exact per-code meanings are defined by the runtime catalog.

| Code | Safe summary | Severity | Auto-fix |
|---|---|---:|---|
| DF001 | `STATE_DB_NOT_FOUND` | CRITICAL | no |
| DF002 | `STATE_DB_OPEN_FAILED` | CRITICAL | no |
| DF003 | `STATE_SCHEMA_UNSUPPORTED` | CRITICAL | no |
| DF004 | `MIGRATION_HISTORY_INVALID` | CRITICAL | no |
| DF005 | `SQLITE_INTEGRITY_FAILED` | CRITICAL | no |
| DF006 | `SQLITE_FOREIGN_KEY_VIOLATION` | ERROR | no |
| DF007 | `STATE_ROW_INVALID` | ERROR | no |
| DF008 | `STAGE_SUCCESS_EVIDENCE_INVALID` | ERROR | no |
| DF009 | `ARTIFACT_ROOT_NOT_FOUND` | ERROR | no |
| DF010 | `ARTIFACT_FILE_MISSING` | ERROR | no |
| DF011 | `ARTIFACT_HASH_MISMATCH` | ERROR | no |
| DF012 | `ARTIFACT_SIZE_MISMATCH` | ERROR | no |
| DF013 | `ARTIFACT_INDEX_MISSING` | ERROR | no |
| DF014 | `CACHE_STALE` | WARNING | yes |
| DF015 | `CACHE_CORRUPT` | ERROR | no |
| DF016 | `CACHE_CONFLICT` | ERROR | no |
| DF017 | `CACHE_PRODUCER_INVALID` | WARNING | yes |
| DF018 | `TERMINAL_RUN_WITH_ACTIVE_STAGE` | WARNING | no |
| DF019 | `AUTO_FIX_REVALIDATION_FAILED` | WARNING | no |
| DF020 | `AUTO_FIX_APPLIED` | INFO | no |
| DF021 | `SCHEDULER_CLAIM_CONFLICT` | INFO | no |
| DF022 | `SCHEDULER_STALE_COMPLETION_REJECTED` | WARNING | no |
| DF023 | `SCHEDULER_OWNERSHIP_LOST` | WARNING | no |
| DF024 | `SCHEDULER_TASK_RETRYABLE_FAILURE` | WARNING | no |
| DF025 | `SCHEDULER_TASK_TERMINAL_FAILURE` | ERROR | no |
| DF026 | `SCHEDULER_ACCOUNTING_INCONSISTENCY` | CRITICAL | no |
| DF027 | `SCHEDULER_COORDINATOR_RECOVERY_FAILED` | CRITICAL | no |
| DF099 | `DIAGNOSTIC_INTERNAL_ERROR` | ERROR | no |
| DF100 | `CONNECTOR_KIND_UNKNOWN` | ERROR | no |
| DF101 | `CONNECTOR_KIND_DUPLICATE` | ERROR | no |
| DF102 | `LOCAL_SOURCE_NOT_FOUND` | ERROR | no |
| DF103 | `LOCAL_SOURCE_UNSUPPORTED` | ERROR | no |
| DF104 | `LOCAL_ENTRY_SKIPPED` | WARNING | no |
| DF105 | `SOURCE_CHANGED_DURING_INGESTION` | ERROR | no |
| DF106 | `SOURCE_ARTIFACT_INVALID` | ERROR | no |
| DF107 | `SOURCE_HISTORY_CONFLICT` | ERROR | no |
| DF108 | `SOURCE_LOCK_BUSY` | WARNING | no |
| DF109 | `SOURCE_STATE_INVALID` | ERROR | no |
| DF110 | `SOURCE_IDENTITY_COLLISION` | ERROR | no |
| DF111 | `SOURCE_MATERIALIZATION_FAILED` | ERROR | no |
| DF112 | `SOURCE_VERSION_CONTENT_MISMATCH` | WARNING | no |
| DF199 | `CONNECTOR_INTERNAL_ERROR` | ERROR | no |
| DF200 | `MEDIA_INPUT_UNSUPPORTED` | ERROR | no |
| DF201 | `FFMPEG_UNAVAILABLE` | ERROR | no |
| DF202 | `MEDIA_PROBE_FAILED` | ERROR | no |
| DF203 | `AUDIO_STREAM_NOT_FOUND` | ERROR | no |
| DF204 | `AUDIO_STREAM_SELECTION_INVALID` | ERROR | no |
| DF205 | `AUDIO_NORMALIZATION_FAILED` | ERROR | no |
| DF206 | `NORMALIZED_AUDIO_INVALID` | ERROR | no |
| DF210 | `ASR_BACKEND_UNAVAILABLE` | ERROR | no |
| DF211 | `ASR_MODEL_UNAVAILABLE` | ERROR | no |
| DF212 | `ASR_INFERENCE_FAILED` | ERROR | no |
| DF213 | `ASR_TIMESTAMP_INVALID` | ERROR | no |
| DF214 | `ASR_OUTPUT_INVALID` | ERROR | no |
| DF220 | `SEGMENTATION_INPUT_INVALID` | ERROR | no |
| DF221 | `SEGMENTATION_LINEAGE_INVALID` | ERROR | no |
| DF222 | `SEGMENTATION_OUTPUT_INVALID` | ERROR | no |
| DF299 | `MEDIA_INTERNAL_ERROR` | ERROR | no |

Only `DF014` and `DF017` may be fixed, and only by deleting the exact stale
`stage_cache_entries` mapping through explicit `dataforge doctor --fix`.

The architecture-reserved `DF312 HANDOFF_MISSING_IDS` remains outside M2 and
is not implemented by this catalog.

## M10 — Argilla external review adapter

| Code | Safe summary | Severity | Auto-fix |
|---|---|---:|---|
| DF482 | `REVIEW_ADAPTER_UNAVAILABLE` | ERROR | no |
| DF483 | `REVIEW_ADAPTER_CONFIG_INVALID` | ERROR | no |
| DF484 | `REVIEW_ADAPTER_AUTH_FAILED` | ERROR | no |
| DF485 | `REVIEW_ADAPTER_PUSH_FAILED` | ERROR | no |
| DF486 | `REVIEW_ADAPTER_PUSH_OUTCOME_UNCERTAIN` | ERROR | no |
| DF487 | `REVIEW_ADAPTER_RESPONSE_INVALID` | ERROR | no |
| DF488 | `REVIEW_ADAPTER_IDENTITY_UNKNOWN` | ERROR | no |
| DF489 | `REVIEW_ADAPTER_RESPONSE_STALE` | ERROR | no |
| DF490 | `REVIEW_ADAPTER_RESPONSE_DUPLICATE` | ERROR | no |
| DF491 | `REVIEW_ADAPTER_PULL_FAILED` | ERROR | no |

These codes describe only the optional M10 adapter boundary. DataForge review
state and decisions remain canonical; the Argilla SDK and server are not
required for core installation or ordinary review/repair operations.

## M9 Student / model lifecycle assignments

The bounded M9-v1 allocation is `DF700–DF711`. It adds diagnostics only; it
does not add state tables or change existing Artifact, Record, Stage, or
Executor contracts.

| Code | Safe summary | Meaning |
|---|---|---|
| DF700 | `STUDENT_MODEL_UNAVAILABLE` | Required local checkpoint cannot be resolved or opened. |
| DF701 | `STUDENT_MODEL_MANIFEST_INVALID` | Manifest schema or required semantic fields are invalid. |
| DF702 | `STUDENT_MODEL_FINGERPRINT_MISMATCH` | Checkpoint tree differs from the imported manifest. |
| DF703 | `STUDENT_TOKENIZER_MISMATCH` | Tokenizer content differs from the imported manifest. |
| DF704 | `STUDENT_RUNTIME_UNSUPPORTED` | Requested local runtime, backend, device, dtype, or quantization is unsupported. |
| DF705 | `STUDENT_INFERENCE_FAILED` | Local inference failed technically. |
| DF706 | `STUDENT_RESOURCE_EXHAUSTED` | Bounded resource envelope could not execute the request. |
| DF707 | `STUDENT_OUTPUT_VALIDATION_FAILED` | Student output violates its technical schema/identity contract. |
| DF708 | `STUDENT_EVALUATION_INCOMPATIBLE` | Candidate, baseline, corpus, or policy cannot be compared. |
| DF709 | `STUDENT_EVALUATION_FAILED` | Compatible evaluation execution failed technically. |
| DF710 | `STUDENT_MODEL_EVIDENCE_CORRUPT` | Model lifecycle evidence is internally inconsistent. |
| DF711 | `STUDENT_EVALUATION_EVIDENCE_CORRUPT` | Evaluation/promotion evidence is internally inconsistent. |

Candidate quality rejection is recorded in immutable promotion evidence; it
is not a technical diagnostic.

## M11 — Generic dataset profiles

The M11 profile allocation is `DF800–DF818`. `DF819` and `DF820–DF899` are
reserved and unallocated. Desktop V1.1 Plugin diagnostics use `DF900–DF911`.

| Code | Safe summary | Severity | Auto-fix |
|---|---|---:|---|
| DF800 | `PROFILE_INPUT_INVALID` | ERROR | no |
| DF801 | `PROFILE_GROUPING_INVALID` | ERROR | no |
| DF802 | `PROFILE_PAIRED_SIDE_MISSING` | ERROR | no |
| DF803 | `PROFILE_ALIGNMENT_AMBIGUOUS` | ERROR | no |
| DF804 | `PROFILE_ALIGNMENT_INVALID` | ERROR | no |
| DF805 | `PROFILE_EVIDENCE_CORRUPT` | ERROR | no |
| DF806 | `PROFILE_GROUP_LEAKAGE_DETECTED` | ERROR | no |
| DF807 | `CLEANUP_NORMALIZATION_FAILED` | ERROR | no |
| DF808 | `CLEANUP_CONTENT_UNSUPPORTED` | ERROR | no |
| DF809 | `CLEANUP_FILTER_FAILED` | ERROR | no |
| DF810 | `CLEANUP_DEDUP_INCONSISTENT` | ERROR | no |
| DF811 | `INSTRUCTION_SCHEMA_INVALID` | ERROR | no |
| DF812 | `INSTRUCTION_TARGET_MISSING` | ERROR | no |
| DF813 | `INSTRUCTION_PROVENANCE_INVALID` | ERROR | no |
| DF814 | `INSTRUCTION_TEMPLATE_INVALID` | ERROR | no |
| DF815 | `PROFILE_EXPORT_FAILED` | ERROR | no |
| DF816 | `PROFILE_ACCOUNTING_INCONSISTENT` | ERROR | no |
| DF817 | `GENERATION_EVIDENCE_INVALID` | ERROR | no |
| DF818 | `PROFILE_RUNTIME_UNAVAILABLE` | ERROR | no |

## Desktop V1.1 plugins

Plugin diagnostics do not expose raw URL values, filesystem paths, response
bodies, exceptions, or child-process stderr.

| Code | Safe summary | Severity | Auto-fix |
|---|---|---:|---|
| DF900 | `PLUGIN_MANIFEST_INVALID` | ERROR | no |
| DF901 | `PLUGIN_API_INCOMPATIBLE` | ERROR | no |
| DF902 | `PLUGIN_PERMISSION_DENIED` | ERROR | no |
| DF903 | `PLUGIN_UNAVAILABLE` | ERROR | no |
| DF904 | `PLUGIN_HEALTH_FAILED` | ERROR | no |
| DF905 | `PLUGIN_PROCESS_START_FAILED` | ERROR | no |
| DF906 | `PLUGIN_PROCESS_CRASHED` | ERROR | no |
| DF907 | `PLUGIN_PROTOCOL_INVALID` | ERROR | no |
| DF908 | `PLUGIN_OPERATION_TIMEOUT` | ERROR | no |
| DF909 | `PLUGIN_OPERATION_CANCELLED` | ERROR | no |
| DF910 | `PLUGIN_OPERATION_FAILED` | ERROR | no |
| DF911 | `PLUGIN_URL_UNSUPPORTED` | ERROR | no |

## M12 — Local tool and lexical search boundary

Exactly `DF600–DF613` are allocated to the bounded local tool API. `DF614–DF629`
are allocated to the bounded native desktop IPC boundary; `DF630–DF699` remain
reserved and unallocated. These allocations do not add remote capabilities.

| Code | Safe summary | Severity | Auto-fix |
|---|---|---:|---|
| DF600 | `TOOL_REQUEST_INVALID` | ERROR | no |
| DF601 | `TOOL_PERMISSION_DENIED` | ERROR | no |
| DF602 | `TOOL_LIMIT_INVALID` | ERROR | no |
| DF603 | `TOOL_CURSOR_INVALID` | ERROR | no |
| DF604 | `SEARCH_INDEX_UNAVAILABLE` | ERROR | no |
| DF605 | `SEARCH_INDEX_CORRUPT` | ERROR | no |
| DF606 | `SEARCH_INDEX_CORPUS_MISMATCH` | ERROR | no |
| DF607 | `SEARCH_EXECUTION_FAILED` | ERROR | no |
| DF608 | `SEARCH_MODE_UNSUPPORTED` | ERROR | no |
| DF609 | `JOB_REQUEST_UNSUPPORTED` | ERROR | no |
| DF610 | `REVIEW_QUERY_INVALID` | ERROR | no |
| DF611 | `TOOL_TRANSPORT_UNAVAILABLE` | ERROR | no |
| DF612 | `EXPORT_DESTINATION_CONFLICT` | ERROR | no |
| DF613 | `TOOL_TARGET_NOT_FOUND` | ERROR | no |

## D2 — Native desktop sidecar and typed IPC

Exactly `DF614–DF629` are allocated to protocol parsing, sidecar lifecycle, and
local IPC failures. They do not authorize a network transport or a generic
process-execution surface.

| Code | Safe summary | Severity | Auto-fix |
|---|---|---:|---|
| DF614 | `DESKTOP_PROTOCOL_VERSION_UNSUPPORTED` | ERROR | no |
| DF615 | `DESKTOP_FRAME_INVALID` | ERROR | no |
| DF616 | `DESKTOP_FRAME_TOO_LARGE` | ERROR | no |
| DF617 | `DESKTOP_JSON_INVALID` | ERROR | no |
| DF618 | `DESKTOP_REQUEST_INVALID` | ERROR | no |
| DF619 | `DESKTOP_METHOD_UNSUPPORTED` | ERROR | no |
| DF620 | `DESKTOP_SIDECAR_UNAVAILABLE` | ERROR | no |
| DF621 | `DESKTOP_SIDECAR_START_FAILED` | ERROR | no |
| DF622 | `DESKTOP_HANDSHAKE_FAILED` | ERROR | no |
| DF623 | `DESKTOP_HANDSHAKE_TIMEOUT` | ERROR | no |
| DF624 | `DESKTOP_SIDECAR_CRASHED` | ERROR | no |
| DF625 | `DESKTOP_CHANNEL_CLOSED` | ERROR | no |
| DF626 | `DESKTOP_REQUEST_TIMEOUT` | ERROR | no |
| DF627 | `DESKTOP_RESPONSE_INVALID` | ERROR | no |
| DF628 | `DESKTOP_SHUTDOWN_FAILED` | ERROR | no |
| DF629 | `DESKTOP_INTERNAL_ERROR` | ERROR | no |
