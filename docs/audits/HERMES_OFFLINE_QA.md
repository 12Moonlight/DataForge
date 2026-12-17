# DF-031 · Offline reference-client QA

**Status: WAITING / NOT_RUN. Hermes version not verified.** This is a QA
check sheet, not instructions to enable serving or a claim that Hermes works
with the current Desktop. DF-030 must be accepted first. Follow the existing
[Local API QA scope](LOCAL_API_COMPATIBILITY.md); those curl/SDK runs do not
count as a Hermes or packaged Desktop run.

## Static profile preflight for the reviewed Hermes release

One **upstream source** is reviewed here: [Hermes Agent `v1.0.4`](https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.4), commit `3158e0779add50282a6fa69e16e4eb2a26a9a623`. No installed Hermes instance was checked. Do not use `main`, a different tag, or a version string alone as the pin.

- The [tagged model example](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/cli-config.yaml.example#L87-L137) names `model.default`, `provider: custom`, `base_url`, `api_key` and `streaming`; the [resolver](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/runtime_provider.py#L227-L237) reads `model.api_mode`.
- Use an explicit empty `fallback_providers` list. The [tagged reader](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/fallback_config.py#L208-L225) also appends legacy `fallback_model` entries. The checker rejects the legacy key, other routing sections and additional model fields instead of trying to merge them.
- Supply only the literal credential placeholder. [Tagged config](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/config.py#L1381-L1389) supports environment references. The checker never reads the referenced value. If a real run is later authorized, supply only the exact per-listener ephemeral credential through its isolated QA environment, never inline or in a log. Do not reuse the main profile, dotenv, proxy, auth store, or managed/CLI overrides.

Prepare a separate **declaration** in the JSON subset of `config.yaml` (not a dump of effective config or an existing real profile). This example has fictional port and hash values:

```json
{
  "model": {
    "provider": "custom",
    "default": "df-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "base_url": "http://127.0.0.1:41000/v1",
    "api_mode": "chat_completions",
    "api_key": "${DATAFORGE_LOCAL_QA_KEY}",
    "streaming": false
  },
  "fallback_providers": []
}
```

Check it from the repo root with the model SHA from trusted host evidence and the **issued** loopback port, not by reading them back from the profile:

```sh
python3 -B apps/desktop/scripts/check_hermes_offline_profile.py \
  --upstream-tag v1.0.4 --upstream-commit 3158e0779add50282a6fa69e16e4eb2a26a9a623 \
  --port "$APPROVED_PORT" --model-sha256 "$APPROVED_GGUF_SHA256" < qa-profile.json
```

`PROFILE_PASS` means the declaration matches those independent pins. It does not inspect a live profile, resolve a credential, verify the executable, observe egress, or establish that the actual model is loaded. Use the scoped effective-config and network receipts below for a later approved run. Never waive an unknown fallback or incomplete host/worker/client visibility.

Compatibility is also **NOT_RUN**. The [tagged Hermes transport](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/agent/transports/chat_completions.py#L297-L331) can add tools or other request fields depending on runtime. DataForge's [current text parser](../../src/dataforge_workbench/local_serving_v11/server.py) rejects unsupported fields and will not serve tool calls. Check the actual request and response only during separately authorized QA; keep HOLD if Hermes sends anything unsupported rather than stripping fields, adding a relay, or substituting a successful SDK fixture.

## Once an exact local QA session is approved

1. Record the pinned build, actual client version and source, runtime build,
   effective template/config hash, and an independently approved full GGUF
   SHA-256. Record Hermes and any second client separately. Do not record
   native client settings until their exact installed version is independently known.
2. Use the host-issued loopback URL (`http://127.0.0.1:<port>/v1`) and a private,
   ephemeral credential. Verify the **effective** client configuration uses
   that endpoint and remote fallback is explicitly disabled. Do not infer this
   from a default or digests. If the client cannot prove its effective fallback
   setting, mark HOLD. Do not add a proxy, LAN binding, or token to a transcript.
3. In **Chat here**, select **Close chat**. Keep Desktop open and verify that
   the authorized listener is still serving. Do not select **Stop serving**
   or **Quit Desktop** at this step. In the approved isolation, block outbound
   routes independently of the client. Start observing before discovery and no
   later than client launch. Record completeness and non-loopback attempt counts
   through client exit. Require trusted coverage of the client, Desktop host,
   sidecar, runtime worker and their descendants. Partial coverage is HOLD, not zero
   attempts; an attempted outbound connection is not success even if blocked.
4. Check discovery **before** sending the one synthetic text prompt. From
   the already approved GGUF SHA-256, compute `df-<approved GGUF SHA-256>`
   independently. An authorized read-only `GET /v1/models` on the issued
   listener must return exactly that one ID; also independently confirm the
   Owner's actual loaded model hash. Do not take the first result as your
   expected model, use a filename or alias, switch profiles, or retry if
   they disagree. Check the actual discovery list; the normalized receipt
   carries only the observed ID. A separate operator's GET is host evidence,
   not a discovery request by Hermes. If it precedes the observed client
   command window, treat it as preflight only, not that command's witness.
5. Require the authorized Hermes instance to send exactly one direct
   `POST /v1/chat/completions` with a JSON body containing the exact approved
   `model` ID and text-only `messages`, no tools and no retry. A `curl`
   or manual POST is not a substitute for the Hermes request. Require the same
   model ID in the reply, nonempty assistant text, and a normal `finish_reason: "stop"`
   before the deadline. `length` can be valid for the stock text API, but it
   is not successful completion of this Hermes guide check. Stop and revoke
   through the trusted host; client exit alone does not prove listener closure.

The pure `apps/desktop/scripts/validate_offline_client.py` helper checks only
normalized, already trusted observations. Its field names are **not Hermes
configuration keys**. `fixture-version-1` in tests is synthetic. The helper
does not acquire credentials, launch anything, prove provenance, or establish
production support. Record real text, tool calling, and release status
separately. Save only sanitized scope IDs/digests and status, not actual keys,
raw prompts, response bodies or environment dumps.

Example fixture-only test, using an already prepared Python test environment
from the repo root:

```sh
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider tests/desktop/test_validate_offline_client.py
```

This exercises a pure Python receipt over fictional endpoint/version/model
values. It creates no network listener and does not run Hermes.
