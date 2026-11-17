// Offline selfcheck: starts the real proxy child (native catalog only, no
// hosted chat), exercises the same start/list/stop logic the extension uses,
// verifies the child actually dies, then cleans up. Run:
//   bun extensions/omp-zen/selfcheck.ts
import { existsSync } from "node:fs";
import { setTimeout as sleep } from "node:timers/promises";
import { fetchChatModels, killGroup, proxyPid, startProxy, statusText } from "./index.ts";

const up = await startProxy();
console.log(statusText());
if (!up) process.exit(1);
const pid = proxyPid();
let summary = "";
let failure: unknown = null;
let cleanupOk = false;
try {
	const models = await fetchChatModels();
	if (!models.length) throw new Error("no chat models returned");
	const bad = models.filter(m => m.id.startsWith("jev") || m.api !== "openai-completions");
	if (bad.length) throw new Error(`unexpected rows: ${bad.map(m => m.id).join(", ")}`);
	summary = `selfcheck pass: ${models.length} chat models, no decision rows`;
} catch (error) {
	failure = error;
} finally {
	killGroup();
	let dead = false;
	for (let i = 0; i < 30 && !dead; i++) {
		await sleep(200);
		dead = pid === null || !existsSync(`/proc/${pid}`);
	}
	cleanupOk = dead;
}
if (failure) throw failure; // surfaced after cleanup, never masked by it
if (!summary) process.exit(1);
console.log(summary);
if (!cleanupOk) throw new Error(`proxy pid ${pid} survived killGroup`);
console.log(`cleanup done: pid ${pid} gone`);
