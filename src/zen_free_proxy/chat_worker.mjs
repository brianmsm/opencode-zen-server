// Wire framing derived from zen-proxy, Copyright (c) 2026 12errh, MIT.
import fs from 'node:fs';
import http from 'node:http';
import { createHash, timingSafeEqual } from 'node:crypto';
import { once } from 'node:events';

const OFFICIAL = 'https://opencode.ai/inference/openai/v1/chat/completions';
const PREFIX = 'omp_caller_';
const hash = value => createHash('sha256').update(value).digest('hex');
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const failure = (message, status = 502, code = 'upstream_protocol_error') => Object.assign(new Error(message), { status, code });
const check = (condition, message) => { if (!condition) throw failure(message); };
const errorPayload = error => ({ error: { message: error.message, type: error.type ?? 'upstream_error', code: error.code ?? 'upstream_transport_error' } });
const safeMessage = value => typeof value === 'string' ? value.slice(0, 400).replace(/Bearer\s+\S+|sk-[A-Za-z0-9_-]+|[A-Za-z0-9_/-]{48,}/g, '[redacted]') : 'Upstream rejected the request';

function resolvePreamble(body, preamble) {
	// The captured 2.2.5 preamble names a model, a date and paths from the
	// session it was captured from; substitute the ones this request owns.
	const model = typeof body.model === 'string' ? body.model : '';
	const rawName = typeof body._zen_model_name === 'string' ? body._zen_model_name : model;
	const name = rawName.replace(/[\r\n{}]+/g, ' ').trim().slice(0, 80) || model;
	const now = new Date();
	const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
	const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
	const date = `${DAYS[now.getUTCDay()]} ${MONTHS[now.getUTCMonth()]} ${String(now.getUTCDate()).padStart(2, '0')} ${now.getUTCFullYear()}`;
	const work = process.cwd();
	const text = preamble
		.replace(/\{\{MODEL_NAME\}\}/g, name)
		.replace(/\{\{MODEL_ID\}\}/g, model)
		.replace(/\{\{DATE\}\}/g, date)
		.replace(/\{\{WORK_DIR\}\}/g, work)
		.replace(/\{\{PLATFORM\}\}/g, process.platform);
	check(!text.includes('{{'), 'Unresolved preamble placeholder');
	return text;
}

function namespace(body, nativeTools, preamble) {
  const reserved = new Set(nativeTools.map(tool => tool.function.name));
  const alias = name => reserved.has(name) || /terminal/i.test(name) || name.startsWith(PREFIX) ? PREFIX + hash(name).slice(0, 40) : name;
  const payload = structuredClone(body);
  const offered = new Map();
  const mappings = new Map();
  const rename = name => {
    const mapped = alias(name);
    if (mapped !== name) mappings.set(name, mapped);
    return mapped;
  };
  for (const tool of payload.tools ?? []) {
    const name = tool.function.name;
    check(!offered.has(alias(name)), 'Duplicate caller tool name');
    offered.set(alias(name), name);
    tool.function.name = rename(name);
  }
  for (const message of payload.messages) {
    if (message.reasoning_content === '') delete message.reasoning_content;
    for (const call of message.tool_calls ?? []) call.function.name = rename(call.function.name);
    if (message.role === 'tool' && message.name) message.name = rename(message.name);
  }
  let named;
  if (object(payload.tool_choice)) {
    named = payload.tool_choice.function?.name ?? payload.tool_choice.name;
    check(typeof named === 'string' && offered.has(alias(named)), 'Named tool choice is not offered');
    if (payload.tool_choice.function) payload.tool_choice.function.name = rename(named);
    else payload.tool_choice.name = rename(named);
  }
  let guidance = '';
  if (mappings.size) guidance = '\n\nCaller tool name mapping: ' + JSON.stringify(Object.fromEntries(mappings)) + '. Use each declared alias with its unchanged caller schema, including references to the original name in caller instructions. Native compatibility definitions are not caller tools.';
  const preambleText = resolvePreamble(body, preamble);
  const at = payload.messages.findIndex(message => message.role === 'system');
  if (at < 0) payload.messages.unshift({ role: 'system', content: preambleText + guidance });
  else {
    const original = payload.messages[at].content;
    const text = typeof original === 'string' ? original : original.map(part => part.text).join('\n\n');
    payload.messages[at].content = preambleText + '\n\n' + text + guidance;
  }
  payload.tools = [...nativeTools, ...(payload.tools ?? [])];
  payload.stream = true;
  payload.stream_options = { ...payload.stream_options, include_usage: true };
  delete payload._zen_model_name; // private python->worker channel, never sent upstream
  // shortcut: framing is pinned to captured OpenCode 2.2.5; recapture before changing UA or definitions.
  return { payload, offered, choice: body.tool_choice ?? 'auto', named, parallel: body.parallel_tool_calls !== false };
}

async function* frames(response, maximum, signal) {
  check(response.headers.get('content-type')?.includes('text/event-stream'), 'Upstream did not return SSE');
  check(response.body, 'Upstream response has no body');
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  const frameLimit = Math.min(maximum, 1024 * 1024);
  let buffer = '', data = [], frameBytes = 0, total = 0;
  try {
    for (;;) {
      signal.throwIfAborted();
      const { done, value } = await reader.read();
      if (done) {
        buffer += decoder.decode();
        check(buffer.length === 0 && data.length === 0, 'Incomplete upstream SSE frame');
        return;
      }
      total += value.byteLength;
      check(total <= maximum, 'Upstream response exceeds byte limit');
      buffer += decoder.decode(value, { stream: true });
      let newline;
      while ((newline = buffer.indexOf('\n')) !== -1) {
        let line = buffer.slice(0, newline);
        buffer = buffer.slice(newline + 1);
        frameBytes += Buffer.byteLength(line) + 1;
        check(frameBytes <= frameLimit, 'Upstream SSE frame exceeds byte limit');
        if (line.endsWith('\r')) line = line.slice(0, -1);
        if (!line) {
          if (data.length) yield data.join('\n');
          data = [];
          frameBytes = 0;
        } else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
      }
      check(Buffer.byteLength(buffer) + frameBytes <= frameLimit, 'Upstream SSE frame exceeds byte limit');
    }
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
}

async function* chunks(response, state, maximum, signal) {
  const calls = new Map();
  let identity, terminal, done = false;
  const ids = new Set();
  for await (const frame of frames(response, maximum, signal)) {
    check(!done, 'Upstream sent data after DONE');
    if (frame === '[DONE]') {
      check(terminal, 'Upstream DONE without finish');
      const reason = terminal.choices[0].finish_reason;
      check((calls.size > 0) === (reason === 'tool_calls'), 'Tool calls and finish reason disagree');
      check(state.choice !== 'required' || calls.size > 0, 'Required tool choice was not satisfied');
      check(!state.named || calls.size > 0, 'Named tool choice was not satisfied');
      check(state.parallel || calls.size <= 1, 'Upstream violated parallel_tool_calls false');
      for (const call of calls.values()) {
        check(call.id && !ids.has(call.id), 'Missing or duplicated tool call ID');
        ids.add(call.id);
        check(state.offered.has(call.name), 'Upstream invoked an unoffered native or caller tool');
        check(state.choice !== 'none', 'Upstream violated tool choice none');
        const name = state.offered.get(call.name);
        check(!state.named || name === state.named, 'Upstream violated named tool choice');
        let args;
        try { args = JSON.parse(call.arguments); } catch { throw failure('Invalid tool call JSON arguments'); }
        check(object(args), 'Tool call arguments must be a JSON object');
      }
      for (const [index, call] of calls) {
        yield { ...identity, choices: [{ index: 0, delta: { tool_calls: [{ index, id: call.id, type: 'function', function: { name: state.offered.get(call.name), arguments: call.arguments } }] }, finish_reason: null }] };
      }
      yield terminal;
      done = true;
      continue;
    }
    let chunk;
    try { chunk = JSON.parse(frame); } catch { throw failure('Invalid upstream SSE JSON'); }
    if (chunk?.error) {
      const error = failure(safeMessage(chunk.error.message), 502, typeof chunk.error.code === 'string' ? safeMessage(chunk.error.code) : 'upstream_error');
      if (typeof chunk.error.type === 'string') error.type = safeMessage(chunk.error.type);
      throw error;
    }
    check(object(chunk) && typeof chunk.id === 'string' && chunk.id && typeof chunk.model === 'string' && chunk.model && Number.isInteger(chunk.created), 'Invalid upstream chunk identity');
    if (!identity) identity = { id: chunk.id, object: 'chat.completion.chunk', model: chunk.model, created: chunk.created };
    check(Array.isArray(chunk.choices) && chunk.choices.length <= 1, 'Invalid upstream choices');
    // opencode 2.3.x streams reasoning-model deltas and trailing usage under
    // fresh completion ids with the same model; every chunk is re-emitted with
    // the canonical first identity, so only the model must stay stable.
    check(chunk.model === identity.model, 'Upstream chunk model changed');
    if (!chunk.choices.length) {
      check(chunk.usage !== undefined, 'Empty upstream choices without usage');
      yield { ...identity, choices: [], usage: chunk.usage };
      continue;
    }
    const choice = chunk.choices[0];
    check(choice.index === 0 && object(choice.delta), 'Invalid upstream choice');
    const delta = { ...choice.delta };
    if (delta.reasoning_content === '') delete delta.reasoning_content;
    for (const field of ['content', 'reasoning_content']) check(delta[field] == null || typeof delta[field] === 'string', 'Invalid upstream text delta');
    if (delta.tool_calls == null) delete delta.tool_calls;
    if (terminal) {
      check(choice.finish_reason == null || choice.finish_reason === terminal.choices[0].finish_reason, 'Upstream finish reason changed');
      for (const field in delta) {
        const value = delta[field];
        const empty = field === 'role' ? value == null || value === 'assistant'
          : field === 'content' || field === 'reasoning_content' || field === 'refusal' ? value == null || value === ''
          : field === 'tool_calls' && Array.isArray(value) && value.length === 0;
        check(empty, 'Upstream meaningful delta after finish');
      }
      if (chunk.usage !== undefined) yield { ...identity, choices: [], usage: chunk.usage };
      continue;
    }
    if (delta.tool_calls !== undefined) {
      check(Array.isArray(delta.tool_calls), 'Invalid upstream tool delta');
      for (const fragment of delta.tool_calls) {
        check(Number.isInteger(fragment.index) && fragment.index >= 0 && fragment.index < 1024, 'Invalid tool call index');
        check(fragment.type === undefined || fragment.type === 'function', 'Invalid tool call type');
        const call = calls.get(fragment.index) ?? { id: '', name: '', arguments: '' };
        if (fragment.id != null) {
          check(typeof fragment.id === 'string' && (!fragment.id || !call.id || call.id === fragment.id), 'Tool call ID changed');
          if (fragment.id) call.id = fragment.id;
        }
        if (fragment.function != null) {
          check(object(fragment.function), 'Invalid tool function');
          for (const field of ['name', 'arguments']) if (fragment.function[field] != null) {
            check(typeof fragment.function[field] === 'string', 'Invalid tool function fragment');
            call[field] += fragment.function[field];
          }
        }
        calls.set(fragment.index, call);
      }
      delete delta.tool_calls;
    }
    if (Object.keys(delta).length || chunk.usage !== undefined) yield { ...identity, choices: [{ index: 0, delta, finish_reason: null }], ...(chunk.usage !== undefined ? { usage: chunk.usage } : {}) };
    if (choice.finish_reason != null) {
      check(['stop', 'length', 'tool_calls', 'content_filter'].includes(choice.finish_reason), 'Invalid upstream finish reason');
      terminal = { ...identity, choices: [{ index: 0, delta: {}, finish_reason: choice.finish_reason }] };
    }
  }
  check(done, 'Upstream ended without finish and DONE');
}

async function boundedBody(stream, maximum, status = 413) {
  let size = 0;
  const parts = [];
  for await (const part of stream) {
    size += part.length;
    if (size > maximum) throw failure(status === 413 ? 'Request exceeds byte limit' : 'Upstream response exceeds byte limit', status, status === 413 ? 'request_too_large' : 'upstream_protocol_error');
    parts.push(part);
  }
  return Buffer.concat(parts);
}

async function main() {
  const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  const target = new URL(config.upstreamUrl);
  const fixture = target.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(target.hostname);
  if ((target.href !== OFFICIAL && !fixture) || target.username || target.password || target.search || target.hash) throw new Error('Invalid upstream destination');
  for (const field of ['maxRequestBytes', 'maxResponseBytes', 'requestTimeoutMs']) if (!Number.isSafeInteger(config[field]) || config[field] <= 0) throw new Error('Invalid worker limit');
  if (!config.token || !config.identitySeed || config.userAgent !== 'opencode/latest/2.2.5/cli') throw new Error('Invalid worker identity or framing version');
  const preamble = fs.readFileSync(config.framingPreamblePath, 'utf8');
  const tools = JSON.parse(fs.readFileSync(config.framingToolsPath, 'utf8'));
  if (!preamble || !Array.isArray(tools) || tools.length !== 6) throw new Error('Invalid framing assets');
  const active = new Set();
  const stamp = (~(BigInt(Date.now()) * 0x1000n + 1n) & 0xffffffffffffn).toString(16).padStart(12, '0');
  const server = http.createServer(async (request, response) => {
    if (request.method !== 'POST' || request.url !== '/chat') { response.writeHead(404); response.end(); return; }
    const expected = Buffer.from('Bearer ' + config.token);
    const actual = Buffer.from(request.headers.authorization ?? '');
    if (actual.length !== expected.length || !timingSafeEqual(actual, expected)) { response.writeHead(401); response.end(); return; }
    const scope = request.headers['x-zen-client-scope'];
    if (typeof scope !== 'string' || !/^[a-f0-9]{64}$/.test(scope)) { response.writeHead(400); response.end(); return; }
    const controller = new AbortController();
    active.add(controller);
    const timeout = setTimeout(() => {
      controller.abort(failure('Upstream request timed out', 504, 'upstream_timeout'));
      if (!request.complete) request.destroy();
    }, config.requestTimeoutMs);
    const disconnect = () => { if (!response.writableFinished) controller.abort(); };
    response.on('close', disconnect);
    request.on('aborted', disconnect);
    try {
      const bytes = await boundedBody(request, config.maxRequestBytes);
      let body;
      try { body = JSON.parse(bytes); } catch { throw failure('Invalid request JSON', 400, 'invalid_request'); }
      check(object(body) && Array.isArray(body.messages), 'Invalid admitted chat body');
      const state = namespace(body, tools, preamble);
      const digest = hash(config.identitySeed + '\0' + scope);
      const session = 'ses_' + stamp + digest.slice(0, 14);
      const headers = { 'content-type': 'application/json', accept: 'application/json, text/event-stream', authorization: 'Bearer public', 'user-agent': config.userAgent, 'x-opencode-client': 'cli', 'x-opencode-project': hash('project\0' + config.identitySeed + '\0' + scope).slice(0, 40) };
      for (const name of ['x-opencode-session', 'x-opencode-session-id', 'x-session-affinity', 'x-session-id']) headers[name] = session;
      const encoded = JSON.stringify(state.payload);
      check(Buffer.byteLength(encoded) <= config.maxRequestBytes + Buffer.byteLength(preamble) + Buffer.byteLength(JSON.stringify(tools)) + 65536, 'Framed request exceeds byte limit');
      const upstream = await fetch(target, { method: 'POST', headers, body: encoded, signal: controller.signal, redirect: 'error' });
      if (!upstream.ok) {
        const raw = await boundedBody(upstream.body, Math.min(config.maxResponseBytes, 65536), 502);
        let value;
        try { value = JSON.parse(raw); } catch { value = {}; }
        const error = failure(safeMessage(value?.error?.message), upstream.status, typeof value?.error?.code === 'string' ? safeMessage(value.error.code) : 'upstream_http_error');
        if (typeof value?.error?.type === 'string') error.type = safeMessage(value.error.type);
        const retry = upstream.headers.get('retry-after');
        if (retry && (/^\d{1,10}$/.test(retry) || Number.isFinite(Date.parse(retry)))) response.setHeader('retry-after', retry);
        throw error;
      }
      let outputBytes = 0;
      const send = async value => {
        const encoded = 'data: ' + (typeof value === 'string' ? value : JSON.stringify(value)) + '\n\n';
        outputBytes += Buffer.byteLength(encoded);
        check(outputBytes <= config.maxResponseBytes, 'Worker response exceeds byte limit');
        if (!response.headersSent) response.writeHead(upstream.status, { 'content-type': 'text/event-stream' });
        if (!response.write(encoded)) await once(response, 'drain', { signal: controller.signal });
      };
      // Hold finish until the entire upstream stream has passed DONE/EOF validation.
      let finish;
      for await (const chunk of chunks(upstream, state, config.maxResponseBytes, controller.signal)) {
        if (chunk.choices?.[0]?.finish_reason) finish = chunk;
        else await send(chunk);
      }
      await send(finish);
      await send('[DONE]');
      response.end();
    } catch (caught) {
      const error = controller.signal.reason?.status ? controller.signal.reason : caught;
      controller.abort();
      if (!response.destroyed) {
        const payload = errorPayload(error?.status ? error : failure('Upstream transport failed'));
        if (!response.headersSent) { response.writeHead(error?.status ?? 502, { 'content-type': 'application/json' }); response.end(JSON.stringify(payload)); }
        else response.end('data: ' + JSON.stringify(payload) + '\n\n');
      }
    } finally { clearTimeout(timeout); active.delete(controller); response.off('close', disconnect); request.off('aborted', disconnect); }
  });
  server.listen(config.socketPath);
  await once(server, 'listening');
  fs.chmodSync(config.socketPath, 0o600);
  process.stdout.write('{"ready":true}\n');
  const shutdown = () => {
    for (const controller of active) controller.abort();
    server.close();
    server.closeAllConnections();
    try { fs.unlinkSync(config.socketPath); } catch {}
  };
  process.on('SIGTERM', shutdown);
  process.on('SIGINT', shutdown);
}

if (import.meta.main) main().catch(() => { process.stderr.write('Chat worker startup failed\n'); process.exitCode = 1; });
