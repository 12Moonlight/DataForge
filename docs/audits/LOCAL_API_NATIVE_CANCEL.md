# Linux Local API 1.1: native cancellation QA

This is a one-shot, default-off Linux x86_64 CPU path for the private R2
worker. It does not enable stock worker cancellation, automatic retry,
Desktop integration, or distribution. The trusted native runner, not an HTTP
caller, supplies the dedicated inherited socket. The runner must authenticate
the child, its process birth and listener, mapped model and libraries,
effective configuration, and the inherited peer throughout the trial.

The four-input R2 closure is separate from the official 19-member runtime
distribution. Its content digest and executable digest are pinned in
`owner.py`. Standard `open_review` still uses the stock profile and fails
closed on unconfirmed cancellation. A trusted, exclusive runner can use
`LinuxHost.prepare(..., native_channel=channel)` with the reviewed R2 plan
and then construct the same `Owner` and `LocalServer`. No public flag,
route, environment control, or external fallback is added.

The private channel binds ACTIVE to the first nonblank delta and its
completion ID. On client disconnect the API fences output; a request to
cancel is not itself an acknowledgment. The original reader must observe the
exact cancellation terminal, complete framing and EOF. Owner will not clear
the attempt without matching CANCEL_APPLIED and QUIESCENT for its exact
ticket. Missing, stale, reordered, or unconfirmed proof remains fail closed.

The [native cancellation reader](../../src/dataforge_workbench/local_serving_v11/_native_cancel.py)
(`NativeCancel.request`, `retire`, and `poll`) uses one strict, monotonic two-second
deadline, set immediately before sending CANCEL. Both markers, retirement of
the original reader, and the final receipt check must complete before it;
polling does not extend the deadline. Proof completed at the deadline is
unconfirmed, even if both markers already arrived. The
[reader-retirement boundary test](../../tests/test_local_serving_v11_linux_host.py),
`test_delayed_chunk_cancel_retirement_at_deadline_is_too_late`, covers this case.
This is the receipt deadline, not the operator's overall trial or teardown
timeout.

## Verification

- Run `DATAFORGE_V11_LOOPBACK_TESTS=1 python -m unittest discover -s tests -p
  'test_local_serving_v11_*.py'` on Linux in the source environment.
- Real local trial: one bounded, exclusively owned R2 worker, pinned
  SmolLM2 GGUF, synthetic text only, standard DataForge HTTP API. Read the
  first nonblank delta via a separate HTTP client, close that connection, and
  record the exact attempt's matched cancellation, quiescence and reader
  retirement. Require the worker and API listeners closed and child reaped;
  do not record raw request, socket ID, credential or output.
- A stock runtime, a mock response, normal completion, or a terminated
  process alone is not positive evidence. Do not consider any retry,
  packaged Desktop, other OS or unpinned runtime accepted by this trial.
