# DF-027 · Linux x64 QA command handoff (before approving any run)

The collector is not a live CLI. The existing [`check_df027_pss_receipt.py`](../../apps/desktop/scripts/check_df027_pss_receipt.py) command **postchecks receipts only**: it reads normalized JSON from stdin and does not collect samples or read process data. It has no `--live` option. A real DF-027 run still needs separate authorization.

## Go/no-go on the designated Linux lab

- **Release/source:** pin the approved source commit and the SHA-256 of its exact Linux x64 `.deb`. Verify the signed build-to-archive and installed-file assertions separately, keep the installed runtime immutable, and independently verify the GGUF SHA. Then confirm the native Owner path on that installed binary. Passing CI and checking assertion formats do not prove an installed Owner session.
- **Native authority and identity:** trusted existing harness, not caller JSON, supplies the original loop's app/Owner ID + lease + unload, listener endpoint namespace/socket, exact app and worker PID + proc start identity and boot UUID. Authorize observation of only those pinned processes on verified procfs for that namespace. No permissions/runner changes, no raw logs.
- **Policy:** prescribe a sampling budget, clocks, actual cutoffs and retained listener quiet/reap reasons independently before acquisition; no defaults from synthetic examples. Collect idle before actual Ready, loaded before actual unload, and start every post-unload read at or after exact old worker reap and the scoped quiet deadline, plus the declared settle interval; retain continuous endpoint coverage through the read. Sampled load is not an unsampled peak. Missing PSS stays unobserved.
- **Recovery:** require a trusted failure observation for A strictly after at least one completed loaded observation from that same window; bind its old worker/listener. Before B accept exact non-forced worker reap, continuous endpoint quiet including sampling, independently observed B start and fresh model/Owner, socket/start identity. This preparatory adapter models A after a witnessed loaded phase; if A failed before resources were observed, use separate proof or HOLD.
- **Missing any of the above:** no live command, no placeholder witness, real DF-027 NOT_RUN. Linux x64 only for procfs capture. macOS/Windows passing CI counts fixtures only.

## How the pieces connect once a real harness is approved

1. The trusted harness directly calls `collect_sample(Window(...), observe)` on Linux with the read-only default *only after authorization*. Its `observe` callback must deliver real current scope and continuous observer coverage for the entire sample, not reconstruct what the caller expected. Preserve each returned `Captured` and real monotonic markers. Native lifecycle observers separately retain closure/reap.
2. Retain an independent `Plan` and normalized JSON inputs. Top-level keys: `schema` (`dataforge.df027.pss-receipt.v1`), `plan`, `worker`, `listener`, `samples`, `retry`. Serialize the real typed records as dataclass field names, not scraped strings. The `samples` object has exactly idle/loaded/unloaded; each value is an array of `Captured` objects or null. `retry` is null if not attempted or contains `old_failure_observed` (trusted boolean or null), `old_failed_ns`, `failed_window` (exact captured A Window), `successor` (approved independently observed B Window), and `successor_started_ns` from the same clock. Keep the full normalized receipt local to the authorized QA operator; keep only sanitized resulting status/measurement metadata in report.
3. Feed the checked, separately sourced metadata (not raw procfs) to the postcheck:
   ```sh
   python3 -B apps/desktop/scripts/check_df027_pss_receipt.py < approved-normalized-receipt.json
   ```
   The JSON result records the receipt status, not the result of a live QA run:

   | Exit | `status` | Meaning |
   | --- | --- | --- |
   | `0` | `CONSISTENT` | The supplied observations agree. This does not establish who collected them or certify DF-027. |
   | `3` | `HOLD` | Required observations or a predeclared measurement budget are missing or uncertain. |
   | `2` | `REJECT` | The input is invalid or the observations contradict the expected scope or timing. |

   Every JSON result reports `live_execution_by_postcheck: NOT_RUN` and `provenance: EXTERNAL_REQUIRED`. Review `retry_cut` separately from unload and memory: a consistent unload receipt does not establish that retry was attempted.

To rehearse with known fictional fixture data only, use the tests in a scratch checkout. Nothing in this guide supplies a real scoped native observer, budget, or approved installer.
