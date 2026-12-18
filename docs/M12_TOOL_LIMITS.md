# M12 tool limits

This page records the Worker implementation's alignment with the locked M12
limits. The approved M12 specification remains authoritative; this page is not
a replacement contract.

| Surface | Limit |
|---|---:|
| Structured tool response | 64 KiB maximum |
| Search query | 1–512 Unicode code points |
| Search page | default 10, maximum 50 |
| Search SourceAsset filters | maximum 64 |
| Search cursor | 2 KiB maximum |
| Search snippet | 240 Unicode code points maximum |
| Search corpus Record Artifacts | maximum 64 |
| Search corpus Records | maximum 100,000 |
| Search canonical input | maximum 1 GiB |
| Canonical Record NDJSON line | maximum 1 MiB |
| Review page | default 20, maximum 50 |
| Review cursor | 1 KiB maximum |
| Diagnostic findings page | default and maximum 20 |
| Diagnostic cursor | 2 KiB maximum |
| `start_job` IDs | 1–100 unique IDs per submission |
| `start_job` synchronous progress | default 1, maximum 10 tasks |
| `ingest_source` local file | maximum 1 GiB; checked before and after ingestion |

The following are implementation safety/parser bounds, not independent
Manager-approved semantic limits:

- request JSON: 64 KiB maximum;
- canonical dataset manifest: 1 MiB maximum;
- derived index Artifact: 1 GiB maximum;
- derived index NDJSON row: 8 MiB maximum, derived from the 1 MiB Record-line
  ceiling to allow lexical-term expansion;
- index construction and export copy use bounded streaming; exports do not add
  a per-file size limit.

The implementation does not apply the previous Worker-only 8,192-term limit
or 128-character token limit, since those could reject searchable content
within the locked Record/query boundaries.
