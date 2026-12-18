# DataForge Plugin Architecture Contract v1

Status: implemented for Desktop V1.1 E0–E3. This contract extends the existing
desktop sidecar boundary; it does not replace DataForge's canonical data model,
Pipeline, Stage, Executor, ArtifactStore, scheduler, review, or QA contracts.

## Canonical data and ownership

Plugins are acquisition/extraction capabilities, not data owners. Their output
is normalized by DataForge into the existing `SourceAsset` → `Record` → QA →
Dataset flow. Artifacts are published by the existing ArtifactStore. Plugin
registry state is user-local JSON; no SQLite migration or canonical schema is
added.

## Manifest and compatibility

Every plugin has one UTF-8 TOML file named `dataforge-plugin.toml` with one
`[plugin]` table and exactly these keys: `id`, `name`, `version`, `plugin_api`,
`description`, `author`, `license`, `entrypoint`, `capabilities`,
`permissions`, `platforms`, `dataforge_compatibility`, `source`, `revision`,
`dependencies`, and `health_check`. Unknown, missing, duplicate, malformed, or
wrongly typed fields fail closed. `id` is lowercase ASCII kebab-case; version is
`major.minor.patch`; `plugin_api` is the integer `1`; arrays contain unique
strings from the locked vocabularies below. Dependency entries are exact
`name==version` pins. E0–E3 ship no third-party plugin dependencies.

`PLUGIN_API_VERSION = 1`; process protocol is `dataforge.plugin.v1`. A plugin
whose API is not exactly supported is `INCOMPATIBLE` and is never launched.
DataForge compatibility is a strict PEP 440-style range string and must include
the running DataForge version.

## Process model and protocol

Normal plugin execution is out of process:

`DataForge sidecar → PluginHost → plugin child process`

The child is started with a sanitized environment, bounded operation deadline,
stdin/stdout pipes, and stderr drained but never copied into user-facing
diagnostics. It receives no shell command. The protocol is a 4-byte unsigned
big-endian length followed by one strict UTF-8 JSON object, maximum 1 MiB.
Duplicate JSON keys, non-finite numbers, unknown fields, wrong request IDs, bad
frames, and unknown operations fail closed. Each request is correlated by a
UUID. A child is shut down gracefully after each operation; a timeout/cancel
terminates only that child and leaves DataForge running.

The Desktop product protocol exposes `plugin.invoke` only for the installed
plugin's `process` operation and an object payload. The sidecar forwards this
through `PluginHost`; operation routing and the required `transform`
capability remain host-controlled. Callers cannot supply an entrypoint,
executable, module, arguments, or working directory.

Supported operations are `hello`, `capabilities`, `health`, `inspect_source`,
`acquire`, `extract`, `process`, `cancel`, and `shutdown`. There is no
`exec`, `run_shell`, or `run_python` operation. E1 launches only the bundled
first-party entrypoint allowlist. A valid manifest alone never authorizes
arbitrary repository code execution.

Out-of-process execution provides crash/dependency separation, not a formal OS
sandbox. E0–E3 do not install or execute community repository plugins. Future
per-plugin runtime directories are versioned and separate; any repository
install requires explicit trust/permission review and is an E4+ feature.

## Capability taxonomy

Locked capability names are `source.file`, `source.url.inspect`,
`source.url.direct-file`, `source.url.web`, `source.url.media`,
`extract.text`, `extract.document`, `extract.media`, `asr`, `transform`, `qa`,
and `export`. A capability is routable only when the plugin is compatible,
enabled, healthy, and declares every permission required by that operation.

E3 supports only ordinary public direct TXT/MD/HTML files and one ordinary
public HTML page. Media-platform, feed/collection, repository/documentation,
unknown, and unsupported direct-file classes report unavailable/unsupported;
they are not silently routed to another backend.

## Permission vocabulary and enforcement

The normal permissions are `network`, `plugin_storage`, `workspace.read`,
`workspace.write`, `user_selected_file.read`,
`user_selected_directory.write`, `ffmpeg`, and `model_download`. The names
`arbitrary_shell`, `filesystem_unrestricted`, and `subprocess_unrestricted`
are invalid. Host-side capability checks happen before dispatch and the
Owner-visible Analyze result lists the selected handler and all permissions.
Only operations explicitly requested by the Owner can cause network access.
Plugins cannot receive workspace paths from E3 acquisition calls.

These checks are an application policy boundary, not kernel-enforced sandboxing.
Unverified arbitrary code remains dangerous. GitHub presence and a valid
manifest are not trust evidence.

## Registry and storage

The registry is an atomically replaced, versioned JSON file under the current
user's DataForge application-support directory at `plugins/registry.json`.
Plugin data/runtimes live below `plugins/`; they never enter the system Python,
the packaged sidecar environment, or a workspace. No secrets, downloaded
models, or source payloads are stored in the registry.

The effective registry state is one of `INSTALLED`, `ENABLED`, `DISABLED`,
`READY`, `MISSING_DEPENDENCY`, `NEEDS_DOWNLOAD`, `FAILED`, or `INCOMPATIBLE`.
Enablement and last health result are persisted. Health is revalidated at
launch and before routing; stale `READY` state alone never authorizes execution.
Registry read/write failures fail closed for that plugin, not for local core
use.

E0 defines but does not ship repository-install UI. Future lifecycle is
`inspect → compatibility/permission review → separate versioned install →
health check → enable`; updates install N+1 separately and switch only after
health succeeds, with rollback to N. Removing a plugin never deletes historical
DataForge data or provenance.

## Provenance

Plugin-produced source history uses the existing SourceAsset and
source-materialization schema. Provenance schema is
`dataforge.plugin.provenance.v1` and records plugin ID/version/source/revision,
operation, original URL, acquisition time, response content type, original
response SHA-256, and a deterministic configuration fingerprint where
applicable. The source Artifact hash remains the hash of the bytes actually
published. No successful fetch implies rights or reuse permission.

## URL inspector, router, and extraction

The inspector classifies without executing page scripts into `DIRECT_FILE`,
`WEB_PAGE`, `MEDIA_PLATFORM`, `FEED / COLLECTION`,
`REPOSITORY / DOCUMENTATION`, or `UNKNOWN`. The router selects by declared
capability through the registry, never through an unbounded provider switch in
React. Direct URLs support TXT, MD, and HTML/text only. Web extraction is one
page, strips script/style/navigation chrome, and preserves title, headings,
block order, normalized text, canonical URL, acquisition time, content type,
and hashes. It does not follow links, authenticate, bypass paywalls/CAPTCHA, or
execute site JavaScript. HTTP redirects are bounded and every destination is
revalidated as a public address. Request/body sizes and operation time are
bounded by implementation constants documented in the runtime module.

## Diagnostics and failure states

`APPLICATION-LEVEL DIAGNOSTIC != SIDECAR PROCESS FAILURE`.

- Application error: return a structured diagnostic for the valid request and
  keep the canonical sidecar alive.
- Plugin failure: report a structured plugin failure and isolate it to the
  plugin child; keep the canonical sidecar and Desktop process alive.
- Protocol violation: reject malformed or uncorrelated traffic using the
  versioned protocol error path.
- Fatal sidecar failure: reserve process termination for genuinely
  unrecoverable runtime or transport conditions.

Plugin diagnostics use `DF900–DF911` and never include raw URL credentials,
filesystem paths, response bodies, traceback, or raw stderr. They distinguish
manifest invalidity, API incompatibility, permission denial, unavailable
capability, health failure, child start/crash, protocol invalidity, timeout,
cancellation, operation failure, and unsupported URL class. Core readiness is
reported independently from URL capability/network readiness.

## First-party plugins and scope

E0–E3 include `dataforge-plugin-direct-url` and
`dataforge-plugin-web-content`, both stdlib-only. YouTube/media acquisition,
OCR, ASR, document parsing, repository installation, marketplace, automatic
updates, and bounded crawling are not supported in this contract version.
