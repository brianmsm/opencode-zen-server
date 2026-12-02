// OMP extension: runs the zen-free-proxy Python server as a child process and
// registers its OpenAI-compatible catalog as the "zen-free" provider.
//
// Env:
//   OMP_ZEN_PORT              proxy port (default 8787). One omp process owns the
//                             port; a concurrent second omp reports "port busy".
//   OMP_ZEN_PYTHON            python binary (default <repo>/.venv/bin/python)
//   OMP_ZEN_OPENCODE          real compiled OpenCode executable; auto-discovered
//                             from mise installs (newest version) when unset,
//                             else "opencode" on PATH. PATH launchers/shims may
//                             fail native startup (2.2.2 returned HTTP 503 where
//                             the compiled 2.2.5 binary works).
//   OMP_ZEN_BUN               real Bun executable (default "bun")
//   OMP_ZEN_TOKEN_PROVIDER    OMP provider whose stored credential is reused as
//                             the proxy upstream key via `omp token <provider>`
//                             (default "opencode-zen"). Skipped when OMP_ZEN_ARGS
//                             already selects --keyring/--api-key/--opencode-data-home.
//   OMP_ZEN_ARGS              extra CLI args for zen-free-proxy, split on spaces
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { spawn, type ChildProcess } from "node:child_process";
import { randomBytes } from "node:crypto";
import { closeSync, existsSync, mkdirSync, openSync, readFileSync, readdirSync, writeSync } from "node:fs";
import { dirname, join, resolve } from "node:path";

const REPO_ROOT = resolve(import.meta.dir, "../..");
const PORT = Number(process.env.OMP_ZEN_PORT ?? 8787) || 8787;
const PYTHON = process.env.OMP_ZEN_PYTHON ?? join(REPO_ROOT, ".venv/bin/python");
const LOG = join(REPO_ROOT, ".zen-proxy-extension.log");
const BASE_URL = `http://127.0.0.1:${PORT}/v1`;

function resolveOpenCodeCandidates(): string[] {
	const candidates: string[] = [];
	if (process.env.OMP_ZEN_OPENCODE) candidates.push(process.env.OMP_ZEN_OPENCODE);
	// mise npm layout: installs/npm-opencode-cli/<version>/node_modules/.mise/
	//   @opencode+cli@<version>/node_modules/@opencode/cli/bin/opencode.exe
	const base = join(process.env.HOME ?? "", ".local/share/mise/installs/npm-opencode-cli");
	try {
		const versions = readdirSync(base)
			.filter(v => /^\d+\.\d+\.\d+$/.test(v))
			.sort((a, b) => {
				const va = a.split(".").map(Number);
				const vb = b.split(".").map(Number);
				for (let i = 0; i < 3; i++) if (va[i] !== vb[i]) return vb[i]! - va[i]!;
				return 0;
			});
		for (const version of versions) {
			const exe = join(
				base,
				version,
				"node_modules/.mise",
				`@opencode+cli@${version}`,
				"node_modules/@opencode/cli/bin/opencode.exe",
			);
			if (existsSync(exe)) candidates.push(exe);
		}
	} catch {
		// no mise install visible: no PATH fallback — the stock launcher has
		// repeatedly failed native startup (503) and each doomed spawn aborts.
	}
	return [...new Set(candidates)];
}

// The newest native version is not always the working one: 2.4.x serves an
// empty /api/model where 2.3.x lists the free roster. Remember whichever
// candidate last admitted chat models and try it first; persist it so a fresh
// omp process does not re-pay the broken-candidate cycle on session start.
const KNOWN_GOOD_FILE = join(
	process.env.XDG_STATE_HOME ?? join(process.env.HOME ?? "", ".local/state"),
	"zen-free-proxy",
	"working-binary",
);
let knownGoodBinary = "";
let lastCycleFailure = 0;
try {
	const saved = readFileSync(KNOWN_GOOD_FILE, "utf8").trim();
	if (saved && existsSync(saved)) knownGoodBinary = saved;
} catch {
	// not saved yet
}
function persistKnownGood(binary: string): void {
	try {
		mkdirSync(dirname(KNOWN_GOOD_FILE), { recursive: true, mode: 0o700 });
		writeFileSync(KNOWN_GOOD_FILE, `${binary}\n`, { mode: 0o600 });
	} catch {
		// best-effort; the in-memory preference still holds
	}
}

function resolveUpstreamKey(): string | null {
	if (process.env.ZEN_API_KEY) return null; // already provided to the child
	const extra = (process.env.OMP_ZEN_ARGS ?? "").split(" ").filter(Boolean);
	if (extra.some(a => /^--(keyring|api-key|opencode-data-home)\b/.test(a))) return null;
	const provider = process.env.OMP_ZEN_TOKEN_PROVIDER ?? "opencode-zen";
	try {
		const result = Bun.spawnSync(["omp", "token", provider], { stdout: "pipe", stderr: "ignore" });
		const key = result.stdout.toString().trim();
		if (result.exitCode === 0 && key) return key;
	} catch {
		// no stored credential: anonymous native catalog still works
	}
	return null;
}

function proxyArgs(binary: string): [string, string[]] {
	const upstream = resolveUpstreamKey();
	const env = { ...process.env, PYTHONDONTWRITEBYTECODE: "1" };
	if (upstream) env.ZEN_API_KEY = upstream; // reused, never printed or persisted
	return [
		PYTHON,
		[
			"-m",
			"zen_free_proxy",
			"--port",
			String(PORT),
			"--opencode-binary",
			binary,
			"--allowed-client-keys",
			clientKey,
			"--watch-stdin",
			...(process.env.OMP_ZEN_BUN ? ["--bun-binary", process.env.OMP_ZEN_BUN] : []),
			...(process.env.OMP_ZEN_ARGS ?? "").split(" ").filter(Boolean),
		],
		env,
	];
}

// Shared across sessions AND omp processes: the key lives in a per-user runtime
// file so every omp authenticates against the single proxy that owns the port.
const KEY_FILE = join(process.env.XDG_RUNTIME_DIR ?? "/tmp", "omp-zen", `${PORT}.key`);

function loadSharedKey(): string {
	const valid = (value: string) => /^zen_[0-9a-f]{48}$/.test(value.trim()) && value.trim();
	try {
		const existing = valid(readFileSync(KEY_FILE, "utf8"));
		if (existing) return existing;
	} catch {
		// not created yet
	}
	const key = "zen_" + randomBytes(24).toString("hex");
	try {
		mkdirSync(dirname(KEY_FILE), { recursive: true, mode: 0o700 });
		const fd = openSync(KEY_FILE, "wx", 0o600); // atomic create; loser re-reads
		writeSync(fd, key);
		closeSync(fd);
		return key;
	} catch {
		try {
			const raced = valid(readFileSync(KEY_FILE, "utf8"));
			if (raced) return raced;
		} catch {
			// fall back to our own key; adoption probe will fail loudly
		}
	}
	return key;
}

let clientKey = loadSharedKey();
let child: ChildProcess | null = null;
let adopted = false;
let lastError = "";

async function healthy(): Promise<boolean> {
	try {
		const res = await fetch(`http://127.0.0.1:${PORT}/healthz`, {
			headers: { authorization: `Bearer ${clientKey}` },
			signal: AbortSignal.timeout(2000),
		});
		return res.ok;
	} catch {
		return false;
	}
}

const killGroup = () => {
	// Capture the pid NOW: the escalation timer must reach only the child this
	// call decided to kill, never a replacement spawned afterwards.
	const pid = child?.pid;
	if (pid == null || child!.exitCode !== null) return;
	const term = (signal: "SIGTERM" | "SIGKILL") => {
		for (const target of [-pid, pid]) {
			try {
				process.kill(target, signal);
			} catch {
				// group may not exist; pid signal is the fallback
			}
		}
	};
	term("SIGTERM"); // graceful: proxy cleanup kills its native/worker children
	setTimeout(() => term("SIGKILL"), 3000);
};
process.on("exit", killGroup);

async function spawnAndWait(): Promise<boolean> {
	// A concurrent caller (zen-restart, another request's ensure) may null or
	// replace `child` while we await: monitor the process we actually spawned.
	const proc = child;
	if (!proc) return false;
	const deadline = Date.now() + 20_000;
	while (Date.now() < deadline) {
		if (proc.exitCode !== null) {
			// A concurrent spawner may have won the bind: adopt if it serves us.
			if (await healthy()) {
				adopted = true;
				return true;
			}
			lastError = `proxy exited with code ${proc.exitCode} (see ${LOG})`;
			return false;
		}
		if (await healthy()) return true;
		const { promise, resolve } = Promise.withResolvers<void>();
		setTimeout(resolve, 300);
		await promise;
	}
	lastError = `proxy did not become healthy within 20s (see ${LOG})`;
	return false;
}

async function startProxy(): Promise<boolean> {
	// An adopted proxy may have died with its original parent: re-verify.
	if (adopted) {
		if (await healthy()) return true;
		adopted = false;
	}
	if (child && child.exitCode === null) return true;
	lastError = "";
	if (await healthy()) {
		// Another omp process already runs the proxy with our shared key.
		// Trust it only if its catalog actually admits chat models; a broken
		// native version (empty /api/model) gets a clear error, not silence.
		const models = await fetchChatModels().catch(() => []);
		if (models.length === 0) {
			lastError = `the proxy already on port ${PORT} serves an empty chat catalog (restart its omp)`;
			return false;
		}
		adopted = true;
		return true;
	}
	// Try each native binary candidate until one serves a catalog with chat
	// models: newer versions have shipped an empty /api/model before. Back off
	// a minute after a fully failed cycle: a request-driven loop here would
	// otherwise spawn+abort a doomed proxy per request.
	if (Date.now() - lastCycleFailure < 60_000) return false;
	const attempted: string[] = [];
	if (knownGoodBinary) attempted.push(knownGoodBinary);
	for (const candidate of [...attempted, ...resolveOpenCodeCandidates()]) {
		if (candidate !== knownGoodBinary && attempted.includes(candidate)) continue;
		child = spawn(...proxyArgs(candidate), {
			cwd: REPO_ROOT,
			// stdin pipe + --watch-stdin: when omp dies (even SIGKILLed), the pipe
			// closes and the child exits on its own. Backs up the exit hook below.
			stdio: ["pipe", "ignore", openSync(LOG, "a", 0o600)],
			detached: true, // own process group so exit cleanup can killpg
		});
		child.unref();
		if (!(await spawnAndWait())) {
			killGroup();
			child = null;
			continue;
		}
		const models = await fetchChatModels().catch(() => []);
		if (models.length > 0) {
			lastCycleFailure = 0;
			if (candidate !== knownGoodBinary) {
				knownGoodBinary = candidate;
				persistKnownGood(candidate);
			}
			return true;
		}
		lastError = `${candidate} serves an empty chat catalog`;
		killGroup();
		child = null;
		const { promise, resolve } = Promise.withResolvers<void>();
		setTimeout(resolve, 500);
		await promise;
	}
	lastError = `no native opencode candidate serves chat models; last: ${lastError}`;
	lastCycleFailure = Date.now();
	return false;
}

type ModelRow = {
	id: string;
	name: string;
	api: string;
	reasoning: boolean;
	input: string[];
	cost: { input: number; output: number; cacheRead: number; cacheWrite: number };
	contextWindow: number;
	maxTokens: number;
};

async function fetchChatModels(): Promise<ModelRow[]> {
	const res = await fetch(`${BASE_URL}/models`, {
		headers: { authorization: `Bearer ${clientKey}` },
		signal: AbortSignal.timeout(15_000),
	});
	if (!res.ok) throw new Error(`GET /models -> ${res.status}`);
	const payload = (await res.json()) as {
		data: Array<{
			id: string;
			kind: string;
			name?: string;
			limit?: { context?: number; output?: number };
			capabilities?: { input?: unknown; output?: unknown };
			modalities?: unknown;
		}>;
	};
	return payload.data
		.filter(entry => entry.kind === "chat") // decision models (Jev) must not register as chat
		.map(entry => {
			const caps = entry.capabilities;
			const modalities = Array.isArray(entry.modalities) ? entry.modalities : undefined;
			const capsInput = Array.isArray(caps?.input) ? caps.input.map(String) : [];
			const source: string[] = modalities ?? capsInput;
			// OMP drops rows with unsupported input modalities; the Bun chat worker
			// itself only handles text and inline images.
			const input: string[] = source.filter(m => m === "text" || m === "image");
			if (!input.includes("text")) input.unshift("text");
			const output = Array.isArray(caps?.output) ? caps.output.map(String) : [];
			return {
				id: entry.id,
				name: entry.name ?? entry.id,
				api: "openai-completions",
				reasoning: output.some(v => /reason/i.test(v)),
				input,
				cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
				contextWindow: entry.limit?.context ?? 131_072,
				maxTokens: entry.limit?.output ?? 8192,
			};
		});
}

async function ensureAndList(): Promise<ModelRow[]> {
	if (!(await startProxy())) return [];
	try {
		return await fetchChatModels();
	} catch (error) {
		lastError = error instanceof Error ? error.message : String(error);
		return [];
	}
}

function statusText(): string {
	if (child && child.exitCode === null) {
		return `running: port ${PORT}, pid ${child.pid} (key: ephemeral, not persisted)`;
	}
	return `not running${lastError ? `: ${lastError}` : ""}`;
}

export default function zenExtension(pi: ExtensionAPI) {
	pi.setLabel("OpenCode Zen free models");
	pi.registerProvider("zen-free", {
		baseUrl: BASE_URL,
		apiKey: clientKey,
		api: "openai-completions",
		fetchDynamicModels: async () => ensureAndList(),
		models: [], // filled at runtime by fetchDynamicModels; catalog is authoritative
	});

	// A model can be selected without discovery running (e.g. --model flag):
	// make sure the proxy is coming up before the first real request. The
	// session_start handler has a 30s budget and a cold candidate cycle can
	// exceed it, so this must not block the session.
	pi.on("session_start", () => {
		void ensureAndList().catch(() => {});
	});

	// The proxy may have died after this omp started (its owning omp exited);
	// re-ensure before each request. startProxy is a no-op when a child lives,
	// and one local healthz probe when an adopted proxy is serving.
	pi.on("before_provider_request", async () => {
		await startProxy();
	});

	pi.registerCommand("zen-status", {
		description: "Show OpenCode Zen proxy state and free-model count",
		handler: async (_args, ctx) => {
			const running = await startProxy();
			if (!running) {
				ctx.ui.notify(`zen-free: ${statusText()}`, "error");
				return;
			}
			const models = await fetchChatModels().catch(() => []);
			ctx.ui.notify(`zen-free: ${statusText()} · ${models.length} chat models`, "info");
		},
	});

	pi.registerCommand("zen-restart", {
		description: "Restart the OpenCode Zen proxy child process",
		handler: async (_args, ctx) => {
			killGroup();
			child = null;
			adopted = false;
			const ok = await startProxy();
			ctx.ui.notify(`zen-free: ${statusText()}`, ok ? "info" : "error");
		},
	});
}

// Exported for the offline selfcheck (bun extensions/omp-zen/selfcheck.ts).
export { REPO_ROOT, fetchChatModels, killGroup, startProxy, statusText };
export function proxyPid(): number | null {
	return child?.pid ?? null;
}
