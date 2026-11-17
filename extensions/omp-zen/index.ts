// OMP extension: runs the zen-free-proxy Python server as a child process and
// registers its OpenAI-compatible catalog as the "zen-free" provider.
//
// Env:
//   OMP_ZEN_PORT     proxy port (default 8787). One omp process owns the port;
//                    a concurrent second omp instance reports "port busy".
//   OMP_ZEN_PYTHON   python binary (default <repo>/.venv/bin/python)
//   OMP_ZEN_OPENCODE real compiled OpenCode executable (default "opencode").
//                    PATH launchers/shims may fail: e.g. native 2.2.2 returned
//                    HTTP 503 on startup where the compiled 2.2.5 binary worked.
//   OMP_ZEN_BUN      real Bun executable (default "bun")
//   OMP_ZEN_ARGS     extra CLI args passed to zen-free-proxy, split on spaces
//                    (e.g. "--keyring --opencode-data-home $HOME/.local/share")
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";
import { spawn, type ChildProcess } from "node:child_process";
import { randomBytes } from "node:crypto";
import { openSync } from "node:fs";
import { join, resolve } from "node:path";

const REPO_ROOT = resolve(import.meta.dir, "../..");
const PORT = Number(process.env.OMP_ZEN_PORT ?? 8787) || 8787;
const PYTHON = process.env.OMP_ZEN_PYTHON ?? join(REPO_ROOT, ".venv/bin/python");
const EXTRA_ARGS = [
	...(process.env.OMP_ZEN_OPENCODE ? ["--opencode-binary", process.env.OMP_ZEN_OPENCODE] : []),
	...(process.env.OMP_ZEN_BUN ? ["--bun-binary", process.env.OMP_ZEN_BUN] : []),
	...(process.env.OMP_ZEN_ARGS ?? "").split(" ").filter(Boolean),
];
const LOG = join(REPO_ROOT, ".zen-proxy-extension.log");
const BASE_URL = `http://127.0.0.1:${PORT}/v1`;

// Shared across sessions (child sessions rebind fresh APIs over these module vars).
let clientKey = "";
let child: ChildProcess | null = null;
let lastError = "";
let starting: Promise<boolean> | null = null;

const killGroup = () => {
	if (child && child.exitCode === null) {
		try {
			process.kill(-child.pid!, "SIGKILL");
		} catch {
			// already gone
		}
	}
};
process.on("exit", killGroup);

function startProxy(): Promise<boolean> {
	if (child && child.exitCode === null) return Promise.resolve(true);
	lastError = "";
	if (!clientKey) clientKey = "zen_" + randomBytes(24).toString("hex");
	child = spawn(
		PYTHON,
		["-m", "zen_free_proxy", "--port", String(PORT), "--allowed-client-keys", clientKey, ...EXTRA_ARGS],
		{
			cwd: REPO_ROOT,
			env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
			stdio: ["ignore", "ignore", openSync(LOG, "a", 0o600)],
			detached: true, // own process group so exit cleanup can killpg
		},
	);
	child.unref();
	starting = (async () => {
		const deadline = Date.now() + 20_000;
		while (Date.now() < deadline) {
			if (child && child.exitCode !== null) {
				lastError = `proxy exited with code ${child.exitCode} (see ${LOG})`;
				return false;
			}
			try {
				const res = await fetch(`http://127.0.0.1:${PORT}/healthz`, {
					headers: { authorization: `Bearer ${clientKey}` },
					signal: AbortSignal.timeout(2000),
				});
				if (res.ok) return true;
				if (res.status === 401 || res.status === 403) {
					lastError = `port ${PORT} is owned by another zen-free-proxy with a different key; set OMP_ZEN_PORT`;
					return false;
				}
			} catch {
				// not up yet
			}
			const { promise, resolve } = Promise.withResolvers<void>();
			setTimeout(resolve, 300);
			await promise;
		}
		lastError = `proxy did not become healthy within 20s (see ${LOG})`;
		return false;
	})();
	return starting;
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
	// Ephemeral client key, generated once per omp process and handed to the child.
	// Never stored, never logged: a restart generates a fresh one.
	if (!clientKey) clientKey = "zen_" + randomBytes(24).toString("hex");

	pi.setLabel("OpenCode Zen free models");
	pi.registerProvider("zen-free", {
		baseUrl: BASE_URL,
		apiKey: clientKey,
		api: "openai-completions",
		fetchDynamicModels: async () => ensureAndList(),
		models: [], // filled at runtime by fetchDynamicModels; catalog is authoritative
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
			starting = null;
			const ok = await startProxy();
			ctx.ui.notify(`zen-free: ${statusText()}`, ok ? "info" : "error");
		},
	});
}

// Exported for the offline selfcheck (bun extensions/omp-zen/selfcheck.ts).
export { REPO_ROOT, fetchChatModels, killGroup, startProxy, statusText };
