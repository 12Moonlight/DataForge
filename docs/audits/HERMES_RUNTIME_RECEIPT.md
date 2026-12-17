# DF-031 · Future Hermes runtime receipt (not an upstream config or command)

This receipt complements the static profile checker and the generic DF-031 normalized text validator. It has no authority to issue a listener, start Hermes or the runtime, inspect network state, or record a live verdict itself. Run neither Hermes nor this as release acceptance until approved. The adapter only reads an already normalized bounded JSON document on stdin, prints fixed status/reason fields, and marks `execution_by_adapter` as `NOT_RUN`: it never starts a Hermes process.

For the reviewed [v1.0.4 parser](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/subcommands/config.py#L17-L25), `config get --json` prints a selected [merged setting](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/config.py#L3087-L3120), not the final route for this command. It can consult the environment, and secret masking depends on configuration. [Config show](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/config_show.py#L166-L190) prints paths and credential metadata. Do not scrape, include, or run either against a real profile here. A checked declaration, merged setting, successful exit alone, or zero observed outbound in an incomplete window cannot be converted into a runtime receipt.

For a future approved isolation only, the independently trusted operator obtains the separately pinned approved executable/image, exact checked profile bytes and nonzero host-approved GGUF digest; the existing DataForge host must separately issue the exact loopback URL and listener generation. The private ephemeral credential never goes in arguments, receipt, stdout or a retained log. Verify the installed upstream source against the fixed tag commit before pinning the client image; digest equality alone is not provenance. Do not reuse real profiles, managed config, proxies, dotenv, profile/auth state or unrelated keys. A real runtime observer or operator must be able to witness the effective provider, API mode, verified model/port, no override and normalized empty fallback chain across the one approved synthetic text-only command, including legacy fallback append. A broader merged dump, self-attestation, or `fallback_count: 0` without that witness is not evidence. Do not disable secret redaction, dump command output, launch a relay, force compatibility by stripping requests, or create an observer during this prep. If there is no trusted route or outbound observer, leave the relevant receipt unknown: HOLD.

### Input fields — project helper only, not Hermes settings

Use a test fixture for examples. An authorized operator supplies an independently retained plan and independently observed receipt, using one monotonic clock. Bind each scope (run ID, client OS-incarnation label, exact listener identity, generation and a fresh per-command attempt ID) to the approved session; raw PID alone does not identify a process. Issue a distinct attempt ID for each command, even on the same live listener generation. Never copy pins into observations or compute the plan from the receipt. This validator checks internal consistency only and cannot authenticate the source, isolation, or prevent replay outside the independently bound run context.

| JSON object | Required keys |
| --- | --- |
| Root | `schema` fixed `dataforge.hermes-offline-receipt.v1`, `plan`, `effective`, `command`, `dispatch`, `network`, `text` |
| Shared scope | `run_id`, `client_instance`, `listener_id`, `generation` (positive), `attempt_id` (fresh per command) |
| Plan | `scope`, `issued_port`, `model_sha256`, `client_image_sha256`, `profile_sha256`, predeclared monotonic `cutoff_ns` (exclusive) |
| Effective | `scope`, `basis` (declaration/merged_config/request_runtime_observation), `version`, `upstream_commit`, `client_image_sha256`, `profile_sha256`, `observed_ns` (after actual route resolution and fallback application, before first chat dispatch), `base_url`, `model_id`, `provider`, `api_mode`, `streaming`, `fallback_count`, `isolated_overrides`, `same_route_through_exit` |
| Command | `scope`, `started_ns`, `finished_ns`, `outcome` (exited/timed_out/interrupted), `exit_code`, independently observed `synthetic_text_only` |
| Dispatch | `scope`, `dispatch_id`, `at_ns`, `method`, `path`, `single_chat_dispatch`, `client_binding_verified` |
| Network | `scope`, `observed_from_ns`, `observed_through_ns`, `blocked_non_loopback`, `non_loopback_attempts`, `complete`, `client_tree_covered`, `host_runtime_tree_covered` |
| Text | `scope`, `dispatch_id`, `started_ns`, `finished_ns`, `discovery_model_id`, `response_model_id`, `observed_loaded_model_sha256`, `desktop_chat_closed`, `reply_nonempty`, `terminal` |

Use the actual process launch as command start. Hermes can resolve the runtime and [reapply the effective fallback chain during the turn](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/cli_chat_turn_mixin.py#L204-L217), so never backdate runtime observation or label a preflight display as the route. The observer must place route resolution plus fallback application after launch and strictly before the first authorized `POST /v1/chat/completions` from that same client incarnation. Link that dispatch and its text terminal with an opaque `dispatch_id`. A completed discovery GET, local HTTP response without process attribution, missing binding, second chat POST, or text from another request cannot pass. [Operator evidence preflight](HERMES_OPERATOR_EVIDENCE.md) explains evidence ownership and stop conditions.

A positive needs continuous no-egress observation of both trees from before or at command start until at or after command exit. Include the real client and the Desktop host, sidecar, worker and their descendants. An attempted outbound connection is not success even if the block works. Command exit must be zero, before the approved cutoff, with complete normal text and exact discovery/reply/loaded model identities; racing a cutoff, an interrupt or truncated text is not success. Input uncertainty can be expressed with an unknown nullable field or a null missing receipt object where applicable; no free-form command lines, prompt/reply strings, keys, stdout, stderr or raw hashes except the explicitly pinned image/profile/model digests.

```sh
python3 -B apps/desktop/scripts/check_hermes_offline_receipt.py < sanitized-fixture.json
```

For a receipt check, require both exit 0 and JSON `status: RECEIPT_PASS`;
that means only structurally consistent **supplied** text evidence. The helper's
`--help` also exits 0, but prints usage without reading stdin or producing a receipt.
`HOLD` is exit 3; `REJECT` is exit 2. Synthetic tests do not waive WAITING,
certify a package, prove tool support, or mean Hermes ran. Keep real DF-031
and live Hermes **NOT_RUN** in this prep.
