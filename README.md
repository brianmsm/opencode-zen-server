# zen-free-proxy — hybrid OpenCode bridge

Local OpenAI-compatible bridge for generic chat and native Jev typed decisions. Maintained at [brianmsm/opencode-zen-server](https://github.com/brianmsm/opencode-zen-server); the upstream PyPI package does **not** contain this fork. Install this checkout.

The compiled **OpenCode SDK server supplies model metadata/prices and Jev** (`/api/experimental/generate/decisions`). A separate **Bun worker sends anonymous generic chat** to the official OpenCode chat endpoint using pinned native 2.2.5 framing. This is client emulation, not a native chat session or an opaque agent delegation. **Jev is not a chat model.** Neither the worker nor proxy executes caller tools. No paid fallback, automatic login, token export, identity rotation or implicit binary download is provided. The proxy/Bun path adds no inference retries; native SDK retry policy is independent.

## Install and start

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), already installed compiled OpenCode and Bun executables. Pass the **actual ELF, Mach-O or PE binaries**, not shell/npm launchers or mise shims. Set `--opencode-binary /absolute/path/to/real/opencode` and `--bun-binary /absolute/path/to/real/bun` when they are not directly available on PATH.

```sh
uv sync --frozen
```

### Reuse an existing Console OAuth connection (explicit opt-in)

**Security tradeoff for native catalog/Jev calls only:** this shares OpenCode's existing native data store, not just authentication. Native OpenCode itself reads/refreshes OAuth and may write native request/session logs there. The native store uses filesystem permissions (0600), **not GNOME Keyring**. `store:false` does not remove native local history. Generic chat is stateless full-history HTTP through Bun: neither chat history nor native OAuth/account credentials are sent to the native SDK chat/session APIs. This is not a same-UID/root sandbox.

The Console OAuth connection must already exist and be active. With `secret-tool` and an unlocked Secret Service session, store **only the local client key** interactively, then select the data home explicitly:

```sh
secret-tool store --label='Zen proxy client' application zen-free-proxy credential client
uv run --frozen zen-free-proxy --keyring \
  --opencode-binary /absolute/path/to/real/opencode \
  --opencode-data-home "$HOME/.local/share"
```

The path is the existing absolute **XDG data parent containing `opencode/`**, not the `opencode` application directory itself. Adjust it to your installation. Only `XDG_DATA_HOME` is shared; HOME, config/cache/state and cwd remain private. The proxy neither reads/exports tokens, copies the database, starts a login, nor deletes the shared store on shutdown. This does not install a daemon or modify OMP configuration.

Startup waits for native activation using public `GET /api/integration` list metadata and requires the first OpenCode connection to be active OAuth. Missing, non-OAuth or `needs_auth` connections fail with 503, **without API-key or public fallback**. With this mode, `--keyring` reads only `client`; no `upstream` item is required. Stale account-key environment/`.env` values are ignored before credential validation; explicit CLI `--api-key` is rejected. Local client authentication remains mandatory.

### Private API-key mode: GNOME Keyring

Install `secret-tool` (usually `libsecret` / `libsecret-tools`) and use an unlocked desktop Secret Service session. Store a genuine OpenCode account API key and a **different**, privately generated random local client key at these interactive prompts. Never append keys to commands or pipe them through shell history.

```sh
secret-tool store --label='Zen proxy upstream' application zen-free-proxy credential upstream
secret-tool store --label='Zen proxy client' application zen-free-proxy credential client
uv run --frozen zen-free-proxy --keyring --opencode-binary /absolute/path/to/real/opencode
```

Without `--opencode-data-home`, labels and attributes are public; secrets go only into the prompts. `--keyring` (or `ZEN_PROXY_USE_KEYRING=1`) makes these **two required items authoritative**, without environment/`.env` credential fallback. Missing, empty, invalid, equal or inaccessible credentials prevent startup. Keys must be single-line printable ASCII without whitespace. The account key goes to native OpenCode as `OPENCODE_API_KEY`; the client key authenticates OMP locally and is not forwarded to the provider.

Keyring mode cannot be combined with `--api-key` / `--allowed-client-keys`, including when enabled by environment. Development `--reload` passes only the mode and non-secret CLI overrides; each worker repeats the required lookup(s). Keyring protects storage **at rest**, not a compromised desktop, root, or another process running as your UID.

Use a command-backed OMP `apiKey`, not a literal or exported secret:

```yaml
apiKey: "!secret-tool lookup application zen-free-proxy credential client"
```

OMP captures its output with a 10-second command timeout and no literal fallback on failure. Do not manually print the lookup result or export it into a login shell. Only public lookup attributes appear in the configuration.

### Development: environment / `.env`

Keyring is opt-in. For development only:

```sh
cp .env.example .env
chmod 600 .env
# Privately edit the two credential fields before starting.
uv run --frozen zen-free-proxy --opencode-binary /absolute/path/to/real/opencode
```

Set `ZEN_API_KEY` and a different random `ZEN_PROXY_ALLOWED_CLIENT_KEYS` in the untracked file for private API-key mode. Do not commit keys or put them in prompts, logs or process arguments. Keyring mode does not need a repository `.env` or production secret file; do not create one by default or duplicate Keyring secrets there. Without a selected data home, environment mode permits an absent account key, but native public access is not guaranteed; local client keys are always required. To reuse native OAuth, select the data home instead of supplying an account key.

All endpoints require `Authorization: Bearer <local-client-key>`. The default listener is `http://127.0.0.1:8787`, with no browser CORS grant. Keep it on loopback: sharing requires authenticated TLS, network restrictions and per-user account/resource policies; this is not a multi-tenant gateway.

## Hybrid isolation and caller-tool handoff

The managed native metadata/Jev server uses loopback plus a fresh verified Basic Auth password, private temporary HOME/config/cache/state/cwd and (unless explicitly selected) private XDG data. It does not copy a personal profile or OAuth tokens. Project configuration is disabled; system configuration under `/etc/opencode` still applies and must be trusted. Shutdown cleans up owned processes/temporary state, never a shared native data store.

The Bun worker uses actual Bun `fetch` to `https://opencode.ai/inference/openai/v1/chat/completions`, without redirects, alternate transports, inference retries or fallback. No native settings, account API key, OAuth store, local client key or private worker token is forwarded upstream. Its private lifecycle seed plus hashed client scope produces stable native-shaped identity, never rotated after errors. A private authenticated Unix socket connects Python to Bun; worker configuration is mode 0600 in a mode 0700 temporary directory. This is isolation from accidental profile use, not an OS sandbox.

Chat requests carry full caller history and actual caller function schemas/descriptions. The bundled **2.2.5** preamble and six native tool definitions are framing only: the worker executes none of them. Reserved native names (including caller `read`), terminal-like names and the `omp_caller_` namespace are deterministically aliased; returned names are restored for OMP. History and named choices use the same mapping, including tools no longer declared. An unoffered native/gate call is an explicit error, not a dropped call, fake result or hidden native execution. Only the caller executes its offered tools and returns their original call IDs/results in the next full-history request.

No native chat child/session, MCP callback, pending conversation store or private `AGENTS.md` is used. Nonempty historical reasoning, tool arguments and IDs are preserved; empty historical `reasoning_content` is omitted. Cancellation closes the actual request and owned worker resources. Provider retention/training policies still apply. Framing is version-pinned, not an assertion of future SDK compatibility; update the assets and matching user agent together. See `THIRD_PARTY_NOTICES`.

## Endpoints and supported subset

| Method | Path | Meaning |
| --- | --- | --- |
| GET | `/` | Service information and admitted model IDs |
| GET | `/healthz` | Native server availability/version; 503 when unavailable |
| GET | `/v1/models` | Admitted native models and metadata |
| GET | `/v1/models/{id}` | One admitted model; otherwise 404 |
| POST | `/v1/chat/completions` | Bun generic Chat Completions, including caller tools/streaming |
| POST | `/v1/responses` | **Locally adapted** Responses subset over the same supported chat-family bridge |
| POST | `/v1/systemone` | Native typed decisions, not assistant text |

Responses is a local adapter for supported Chat Completions models, **not a native Responses backend**. It is not forwarded to a native Responses endpoint and does not enable Responses-native models. Supply full history: stored response IDs/conversations, background generation, `store:true`, automatic truncation, encrypted reasoning, non-function tools and unsupported fields return 400. Chat supports one completion (`n:1`). User images must be inline base64 PNG/JPEG/WEBP/GIF at automatic detail, and the model must advertise image input; remote image URLs are not fetched. Other media and image tool results are unsupported.

`store:false`, function tool choice (`auto`, `none`, `required` or a declared named function), sampling/token controls and JSON Schema are validated at the caller boundary. Unsupported controls return 400 rather than being silently removed. Required/named tool selection must actually be satisfied. Function arguments and requested JSON output are validated locally, including `strict` schemas, with no external schema references. This does not promise provider-constrained generation or provider retention guarantees.

Truncated, malformed or interrupted streams fail rather than fabricate successful `[DONE]`. Errors before the first meaningful output retain their HTTP status and valid supplied `Retry-After`; after output begins they become SSE errors **without success completion**. Bun does not retry inference POSTs or switch models/keys/identities. Disable OMP session retries/fallback when probing limits, but note that **stock OMP 18.16 HTTP transport retries are separate**: `retry.enabled:false` / `maxRetries:0` do not disable them, and its custom transport ignores `x-should-retry`. There is no supported profile knob for its internal `maxHttpAttempts`. A bounded probe must externally stop its owned OMP process after the first completed proxy rejection rather than assume the session settings prevent HTTP replay.

Native Jev `ProviderRequestError` may wrap a provider 429 in HTTP 502. The native adapter preserves a valid declared provider status and can derive `Retry-After` from native `retryAfterMs`; generic Bun chat instead preserves the actual upstream HTTP status/header. Public JSON/SSE contains sanitized message/type/code, not raw provider payloads. Do not log whole `NativeError.payload` objects.

Native SDK internal wire retries are a separate policy and are not instrumented by this proxy. One local typed API invocation must not be reported as one upstream HTTP attempt without wire evidence.

## Model authorization and account context

The **native catalog**, not the worker, a model-name heuristic or external pricing override, is authoritative. Only enabled `providerID: opencode` chat/decision entries with explicit zero `input`, `output`, `cache.read` and `cache.write` in **every price tier** are admitted. Missing prices, new/unknown cost dimensions, duplicate IDs and positive prices are denied. Required refreshes withdraw permissions before I/O and remain closed on failure. There are no unknown-price exceptions.

Catalog visibility and supported request protocols are separate. Both generic chat endpoints require the exact native package `@opencode/ai/providers/openai-compatible`. Responses-native, unknown or unidentified API families return **400 before Bun startup or any chat fetch**, even when listed as enabled and free. Their catalog entries/metadata remain visible; no pricing exception or silent protocol substitution is made. Typed Jev retains its separate native route.

Zero catalog metadata is **not a provider billing or access guarantee**. Native API keys/OAuth are used only for the native catalog/Jev path; Bun chat is anonymous/public and does not inherit account eligibility. Set provider-side spending controls separately. A 401 or 429 does not prove the user's entire allowance is exhausted or that buying a plan fixes it.

OpenCode's [model documentation](https://opencode.ai/v2/docs/console/models/) restricts free-tier chat to OpenCode rather than other clients or proxies. **This emulation is unsupported and may violate upstream client policy or stop working at any time.** Running the native SDK is not permission to proxy free models. Jev is documented separately on typed SystemOne; evaluate its eligibility independently. See also the [official free-tier tracker](https://github.com/anomalyco/opencode/issues/59387).

### Bounded hosted evidence — 2026-11-06

Eight predeclared independent chat-model cases completed **two actual chat HTTP 200 responses, one actual OMP Eval execution, a correlated caller tool result and a verified final marker**, with no Jev call, automatic retry or fallback. Owned-process/runtime cleanup passed. These are integrated hosted results, not synthetic-provider output:

| Model | Maintainer evidence artifact |
| --- | --- |
| `big-pickle` | `free-model-matrix-20261106/case-1.json` |
| `nemotron-3.5-super-vl-free` | `free-model-matrix-20261106/case-7.json` |
| `beam-free` | `free-model-subset-v2-20261106/case-0.json` |
| `deepseek-v4.1-flash-free` | `free-model-subset-v2-20261106/case-1.json` |
| `glm-5.3-flash-free` | `free-model-sse-fixed-20261106/case-1.json` |
| `nemotron-3.5-lightning-free` | `free-model-sse-fixed-20261106/case-3.json` |
| `flint-40b-free` | `free-model-sse-final-20261106/case-0.json` |
| `mimo-v2.6-flash-free` | `free-model-sse-final-20261106/case-1.json` |

These private maintainer artifacts are retained under `~/.local/state/zen-native-probe/`, not distributed with the package. Local tests and controlled exact-entity stream replays additionally cover the corrected SSE variants; they are not substitutes for the hosted results above. Earlier GLM rejection/prototype evidence remains historical, and no causal claim is made that an identity-format correction fixed an upstream limit. Results do not guarantee future availability or every advertised model/control.

- **Caller-read alias:** a separate integrated GLM run completed the actual caller `read` alias and chat continuation, then failed at native Jev with 429 (`integrated-format14-20261106/live-evidence.json`). It did not finish a combined caller-read/Eval/Jev cycle.
- **Jev remains unavailable in the latest bounded hosted tests.** The final native typed Console-key test with the same seven public identity fields returned **429**, with actual `Retry-After: 65821` seconds (`jev-console-identity-20261106/live-evidence.json`). Default-identity and other bounded credential/transport-context tests also returned 429. The eligibility/quota cause remains unknown; these results do not prove the account credential is wrong, the entire allowance is exhausted, or payment would fix it. Native typed protocol/configuration validation is not current hosted access.
- **Crouton:** its native API family is Responses, which this product does not implement. A separate, source-derived one-fetch diagnostic at the [documented Responses endpoint](https://opencode.ai/v2/docs/console/api/inference/) returned **403 `RegionError`: “This model is not available in your country”** (`crouton-responses-20261106/live-evidence.json`), with no native inference/tools and complete cleanup. This identifies the current correct-route rejection, not the cause of the earlier wrong-route 403. The product now fails closed locally with 400 for this unsupported family while retaining its free catalog listing.
- **Pulse:** the observed chat-route 403 remains unexplained. Do not attribute it to Crouton's country restriction or substitute another protocol.

There is **no successful current hosted chat/Eval/Jev coupled cycle** to report. No regional/IP/account/session workaround, paid fallback or opaque native-agent/task cutover is implemented. Normal OMP profiles and keyring contents were unchanged.

## OMP integration

Try a separate profile or temporary HOME / `PI_CODING_AGENT_DIR`, not your normal profile. In `models.yml`, configure **both** ordinary chat and a separate judge provider:

> **Example only:** chat and judge access are independent. The current hosted Jev tests return 429; configuring the judge below does not make it available, and judge-dependent workflows can fail even when chat works. Protocol/configuration verification is not a promise of current provider access. Do not add paid fallback to conceal that failure.

```yaml
providers:
  zen-chat:
    baseUrl: http://127.0.0.1:8787/v1
    api: openai-completions
    apiKey: "!secret-tool lookup application zen-free-proxy credential client"
    models:
      - id: glm-5.3-flash-free
        name: OpenCode generic chat
        reasoning: true
        compat:
          reasoningContentField: reasoning_content
          requiresReasoningContentForToolCalls: true
          allowsSyntheticReasoningContentForToolCalls: false
  zen-decisions:
    baseUrl: http://127.0.0.1:8787
    api: typesafe
    apiKey: "!secret-tool lookup application zen-free-proxy credential client"
    models:
      - id: jev-1.13-free
        name: Native Jev decisions
        kind: judge
```

In `config.yml`:

```yaml
modelRoles:
  default: zen-chat/glm-5.3-flash-free
  judge: zen-decisions/jev-1.13-free
retry:
  enabled: false
  maxRetries: 0
  modelFallback: false
  fallbackChains:
    default: []
    judge: []
```

The chat base ends in `/v1`; `typesafe` appends `/v1/systemone` to the **server root**. Model IDs must be present in the admitted native catalog; examples do not grant access. Keep Jev out of the default conversational role, and do not configure fallback chains to paid providers.

### OMP extension

`extensions/omp-zen/` registers the proxy as a runtime OMP provider (`zen-free/<model id>`) and starts/stops the proxy child itself. Enable it in `~/.omp/agent/config.yml`:

```yaml
extensions:
  - /absolute/path/to/opencode-zen-server/extensions/omp-zen
```

Environment (all optional): `OMP_ZEN_PORT` (8787), `OMP_ZEN_PYTHON`, `OMP_ZEN_OPENCODE`/`OMP_ZEN_BUN` (real compiled executables; OpenCode is auto-discovered from mise installs, newest version first — the stock PATH `opencode` may fail native startup, e.g. 2.2.2 returned HTTP 503 where the compiled 2.2.5 binary works) and `OMP_ZEN_ARGS` (extra proxy CLI args, split on spaces, e.g. `--keyring --opencode-data-home $HOME/.local/share`). The proxy reuses your stored OMP credential (`omp token opencode-zen`, override with `OMP_ZEN_TOKEN_PROVIDER`) as its upstream key; set keyring/`--api-key`/`--opencode-data-home` via `OMP_ZEN_ARGS` to use a different credential source. The client key is shared across OMP processes via `$XDG_RUNTIME_DIR/omp-zen/<port>.key` (0600, never logged); the first OMP process spawns the proxy and the rest adopt it — one proxy serves every concurrent OMP. The proxy child exits with the OMP that spawned it (`--watch-stdin`): a killed parent closes the pipe and the server shuts down; another OMP adopts or respawns on demand. One port per machine; a second OMP reports "port busy" if keys disagree (set `OMP_ZEN_PORT`). Commands: `/zen-status`, `/zen-restart`. Chat models only are registered; decision models (Jev) are excluded from discovery. Offline check: `bun extensions/omp-zen/selfcheck.ts` (starts the real proxy child, no hosted chat).

OMP also uses the judge role for semantic `find` and enabled automatic judgments, not only explicit Eval calls. A semantic search can make several provider requests. Account for this traffic when diagnosing a free-tier limit; prefer literal `grep`/`glob` or LSP while waiting for a reset, and keep the judge fallback chain explicitly empty if paid fallback is unwanted.

Use a compatible OMP build: **18.14 and 18.16 were verified for the native typed protocol/configuration**, not arbitrary Pi/OMP formats or current hosted Jev eligibility. The GLM reasoning settings above preserve original assistant `reasoning_content` on tool-result continuation; do not synthesize placeholders. Supply full preceding history and exact call IDs/results. Generic chat is stateless, not a resumable native session.

Empty historical `reasoning_content` is normalized to omission. Nonempty reasoning is preserved, never synthesized.

Jev `bool`/`noul` answers are probabilities from 0 to 1, not JavaScript booleans, and `score` can be fractional. Use application-appropriate thresholds rather than requiring exact 0/1 endpoints; see [TypeSafe's primitives](https://docs.typesafe.ai/primitives).

From OMP Eval (OMP 18.14/18.16), `judge` returns a **flat `{questionId: answer}` map**, not assistant text or a nested `answers` wrapper:

```js
const answers = await judge(
  { operation: "read", modifiesFiles: false },
  { read_only: { type: "bool", instructions: "Is this operation read-only?" } },
);
print(answers.read_only.bool); // typed answer field, not a JavaScript boolean
```

OMP maps convenience `bool` to the System One wire type `noul`; `choice` and `score` are also supported. The bridge translates these to native decision question types (`predicate`, `choice`, `score`), preserving typed results. No chat prompt is used to imitate Jev.

## Settings

Settings load environment / `.env` with prefix `ZEN_PROXY_`, except `ZEN_API_KEY`. CLI overrides win. Client-key lists accept CSV or JSON arrays.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ZEN_PROXY_USE_KEYRING` | `0` | Authoritative desktop lookup: both credentials in private mode, client only with a data home |
| `ZEN_API_KEY` | empty | Genuine native API key in private mode; ignored with a data home |
| `ZEN_PROXY_ALLOWED_CLIENT_KEYS` | empty | Required local client keys, different from account key |
| `ZEN_PROXY_OPENCODE_BINARY` | `opencode` | Real compiled executable; use an absolute path |
| `ZEN_PROXY_BUN_BINARY` | `bun` | Actual Bun executable for anonymous generic chat; `--bun-binary` |
| `ZEN_PROXY_OPENCODE_DATA_HOME` | unset | Explicit existing absolute XDG data parent containing `opencode/`; reuse active native OAuth and persistent store |
| `ZEN_PROXY_HOST` | `127.0.0.1` | Proxy listener |
| `ZEN_PROXY_PORT` | `8787` | Proxy port |
| `ZEN_PROXY_REQUEST_TIMEOUT` | `600` | Total request deadline including body/stream, seconds |
| `ZEN_PROXY_CONNECT_TIMEOUT` | `15` | Native/Bun startup and connection timeout, seconds |
| `ZEN_PROXY_MAX_REQUEST_BYTES` | `8388608` | Request limit (8 MiB); excess 413 |
| `ZEN_PROXY_MAX_RESPONSE_BYTES` | `33554432` | Buffered/streaming response limit (32 MiB) |
| `ZEN_PROXY_MAX_CONCURRENT_REQUESTS` | `4` | Proxy active-request admission |
| `ZEN_PROXY_CATALOG_TTL` | `900` | Catalog refresh interval, seconds |
| `ZEN_PROXY_LOG_LEVEL` | `INFO` | Logging level |

Timeouts/limits must be positive; TTL may be zero. Proxy admission exhaustion returns 503. There is no native pending-chat capacity or idle conversation expiration. TTL `0` caches the initial catalog rather than refreshing on ordinary reads; it is not live-price assurance.

## Verification

```sh
uv run --frozen pytest -q
uv run --frozen ruff check src tests scripts
uv run --frozen ruff format --check src tests scripts
```

For **real compiled OMP + Bun generic chat + compiled OpenCode typed Jev**, with only upstream providers replaced by controlled local fixtures, use Linux user/network namespaces. All three paths below must identify actual installed executables, not launchers; `PATH` must also provide `unshare`, `sh` and `ip`, and `.venv/bin/python` must exist from `uv sync`.

```sh
OMP_BIN=/absolute/path/to/real/omp \
OPENCODE_BIN=/absolute/path/to/real/opencode \
BUN_BIN=/absolute/path/to/real/bun \
unshare --user --map-root-user --net \
  sh -c 'ip link set lo up && exec .venv/bin/python scripts/smoke_omp.py'
```

The script requires exactly `lo`, temporary HOME/XDG/agent configuration/cwd and no user credentials/extensions/skills/context. Only actual OMP `read` and `eval` tools are enabled. The synthetic provider requests a caller-read alias and Eval; the **real OMP tools** read a synthetic file and verify fractional typed bool/noul, choice and score results through native Jev. Assertions require exactly **two chat POSTs + one System One POST**, two actual tool results, preserved reasoning and a complete final `OMP_PROXY_SMOKE_OK` line (not exact incidental commentary). A second isolated run returns an actual upstream 429 and observes the **complete public proxy HTTP 429 response** through an ASGI send wrapper. A bounded test controller then terminates only its owned OMP process group before OMP's transport backoff can replay it. Assertions require exactly one provider POST/429, one completed proxy 429, controller cancellation, no second attempt, judge/tool execution or success marker, and cleanup. This proves the test's external first-rejection stop, **not** that stock OMP naturally makes no HTTP retries; no final CLI error/terminal record is required after deliberate cancellation. No response headers or retry hints are invented. Processes and temporary state are cleaned up. This is **not hosted model/account/free-quota proof**; fake provider tool selection is not advertised as real model output. If namespaces are unavailable, use an equivalent loopback-only container, not a disabled check.

## Fork changes

- Generic chat clean-cutover to a minimal anonymous Bun transport, pinned native framing and deterministic caller-tool aliases; obsolete native MCP chat implementation removed.
- Native zero-price catalog authorization and typed Jev preserved, with opaque native credential storage separate from generic chat.
- Required local authentication, bounded admission/deadlines/bytes, strict stream/error termination, cancellation and caller-owned execution.
- Local Chat/Responses adaptation and isolated real-binary OMP smoke. No public proxy UI/admin/autoprobes or normal profile/keyring changes.

No release of this fork has been published to PyPI. Do not publish under the upstream package's name or reuse its Trusted Publishing configuration without an explicit release decision.
