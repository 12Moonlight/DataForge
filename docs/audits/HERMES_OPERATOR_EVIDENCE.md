# DF-031 · What an approved operator can and cannot establish

**Offline preparation only. No Hermes job, listener, installation, capture, or network test is authorized by this note.** Do not paste commands, credentials, environment dumps, response bodies, or packet contents into a receipt. These are evidence boundaries for a separately authorized run, not a new Hermes option or permission to turn on Desktop serving.

## Start with three independent records

| Who attests | Minimal record | Do not confuse it with |
| --- | --- | --- |
| Release/QA operator | Approved DataForge build, exact Hermes image and upstream source v1.0.4 at commit `3158e0779add50282a6fa69e16e4eb2a26a9a623`, exact static-checked profile digest, expected GGUF SHA, fresh attempt ID, original monotonic deadline | A version string, a successful static checker or a prior SDK run |
| DataForge host | Active original Owner/listener/generation, one intended host-issued local grant, expected port and independently measured loaded model hash for that Owner, tied to the attempt | A port number, the model's name, an application log, or a grant proving who used it |
| Approved observer | Actual client incarnation, full launch-to-exit interval, route and fallback from inside the real turn, exact first and only chat request+reply correlation, complete egress coverage of both trees | Reviewing the config file, viewing a green reply, or a single final socket count |

A host grant identifies which Owner/model and permitted grant were used, not which operating-system process used the credential. In this integration [profile issuance](../../src/dataforge_workbench/local_serving_v11/server.py#L473-L504) binds the grant to the exact Owner and model tuple, and [routing](../../src/dataforge_workbench/local_serving_v11/server.py#L770-L794) rechecks that binding. Record no key or fingerprint. Record only a trusted assertion that the first chat dispatch belongs to the pinned Hermes process incarnation and matches the original authorized listener/generation, based on approved OS/client+host observations, not solely the bearer key, shared local address, or raw PID. If the observer cannot make that linkage, leave `client_binding_verified` unknown (HOLD).

An authenticated read-only model discovery may verify the host-side model ID for this attempt. Keep its provenance separate: the tagged [startup code only auto-detects a local model when none is pinned](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/cli_init_mixin.py#L229-L261). An operator's discovery receipt is not evidence Hermes sent a discovery GET, nor proof that the GGUF file was actually loaded. Independently verify the exact host-loaded digest and match the chat reply's model. Do not substitute a second client for a mismatched Hermes reply.

## First valid evidence sequence (one clock, one attempt)

1. **Before starting:** obtain the separate approved plan/import trust and predeclared cutoff; check controls for an empty disposable client scope (including credentials, profile, auth store, proxy, no unapproved side effects). Arm independent outgoing connection observation and blocking before actual launch. The coverage must include both the client tree and the Desktop host/sidecar/runtime descendants through exit. Once either tree or a class of attempted non-loopback connections falls outside observation, mark incomplete. A firewall blocking an attempt is not zero attempts.
2. **After launch and inside this turn, before the first chat POST:** record only route equality booleans/project fields from an authorized runtime witness. The tagged [credential/route resolver](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/cli_agent_setup_mixin.py#L268-L290) can fall back while resolving. The tagged [turn code](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/cli_chat_turn_mixin.py#L258-L271) initializes the agent and then [reapplies the effective fallback chain](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/cli_chat_turn_mixin.py#L204-L217); failed reload keeps the previous chain. Require an independently observed empty applied chain including both [new and legacy entries](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/fallback_config.py#L208-L225), the same primary route through terminal outcome, and a trusted normalizer. No fallback is stronger than no observed egress: another localhost route could be selected with no outbound connection. A merged config, a post-run dump, or endpoint result cannot fill this observation. Do not use timestamps from before launch to “fit” the receipt.
3. **Dispatch and completion:** capture only the opaque request correlation ID and protocol classifications for the single original `POST /v1/chat/completions` from that caller. The text terminal receipt must carry the same dispatch ID. Treat observed additional chat POST/retries in this bounded trial as outside scope rather than cherry-pick the final reply. Inspect only safe field/status classifications: tagged transport [can include tools and optional parameters](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/agent/transports/chat_completions.py#L297-L342), while the current [DataForge parser](../../src/dataforge_workbench/local_serving_v11/server.py#L254-L278) limits the body and rejects tools. On an unsupported shape, save the fixed rejection category only, do not inject a relay, drop fields, or widen the production parser. Normal in-scope text, correct model and zero exit before the same deadline are needed. A timeout or terminal with another request ID is not success.
4. **After exit:** independently close/revoke through the authorized host; do not infer closure from client exit. Produce the separate lifecycle receipt when required. Transfer only the sanitized normalized receipt, not logs or credential material. The receipt checker cannot create a trustworthy route/egress witness or verify installation/package authority by itself.

**Practical go/no-go now:** static preflight and synthetic validation can run without Hermes. An ordinary one-shot CLI against a trusted test host could eventually produce a wire result under separate approval, but an uninstrumented CLI result cannot establish effective fallback, exact caller attribution or no egress. No suitable approved route+caller observer or real run is currently evidenced. Until then DF-031 live remains **NOT_RUN**, even if the local checker validates a fixture.

## Report text chat and tool calling separately (DF-031 and DF-032)

A normal Hermes text reply is evidence for DF-031 only. The DF-031 text
receipt and its checker do not observe a tool round trip. The
[roadmap](../ROADMAP.md#local-models-local-serving-and-clients) requires a
separate result for each exact model, effective chat template and runtime.

For a future separately approved DF-032 run, record the build, client version,
GGUF SHA-256, effective chat-template digest, runtime version and outcome.
Evidence must show a complete benign round trip from this same attempt: the
model issued the call, the client alone handled the harmless action, and the
model completed a reply from the matching result. Use sanitized outcome labels
only; do not retain arguments, results, prompts or credentials.

| Tool result | When to report it |
| --- | --- |
| `NOT_RUN` | No approved round trip was attempted. This is the current live status. |
| `HOLD` | An approved attempt started but the configuration or evidence cannot be verified. |
| `UNSUPPORTED` | The exact profile does not offer tool calling. This does not make text chat fail. |
| `FAIL` | A verified supported configuration missed a criterion in an observed run. |
| `PASS` | The complete independently observed round trip met the criteria on that exact configuration. |

The [inert client fixture](../../tests/test_local_serving_v11_clients.py#L112-L130)
checks result matching without a model or service. The
[stock-text refusal fixture](../../tests/test_local_serving_v11_tool_wire.py#L91-L104)
checks that a tool declaration does not start an Owner turn. Neither fixture
certifies installed-client or packaged Desktop tool support.
