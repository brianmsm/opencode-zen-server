// Offline selfcheck: starts the real proxy child (native catalog only, no
// hosted chat), exercises the same start/list/stop logic the extension uses,
// then cleans up. Run: bun extensions/omp-zen/selfcheck.ts
import { setTimeout as sleep } from "node:timers/promises";
import { fetchChatModels, killGroup, startProxy, statusText } from "./index.ts";

const up = await startProxy();
console.log(statusText());
if (!up) process.exit(1);
try {
	const models = await fetchChatModels();
	if (!models.length) throw new Error("no chat models returned");
	const bad = models.filter(m => m.id.startsWith("jev") || m.api !== "openai-completions");
	if (bad.length) throw new Error(`unexpected rows: ${bad.map(m => m.id).join(", ")}`);
	console.log(`selfcheck pass: ${models.length} chat models, no decision rows`);
} finally {
	killGroup();
	await sleep(500);
	console.log("cleanup done");
}
