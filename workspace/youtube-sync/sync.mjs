import { createHash, createHmac, timingSafeEqual } from "node:crypto";
import {
	ProviderWriteError,
	beginWrite,
	completeWrite,
	createEmptyState,
	parseState,
	planReconciliation,
	quarantineWrite,
	recoverInterruptedWrites,
	retryWrite,
	serializeState,
} from "./lib.mjs";

/**
 * readDesired returns { id, kind: "long-form" } candidates. The provider listing must be authoritative;
 * writes resolve only when confirmed, with ProviderWriteError(outcome: "rejected") reserved for known no-effect failures.
 * Provider credentials, HTTP calls, and platform-specific response mapping are supplied by the caller.
 */
export async function reconcileOnce({
	readDesired,
	provider,
	stateStore,
	now = Date.now,
	retryBaseMs = 1_000,
	retryMaxMs = 300_000,
}) {
	if (typeof readDesired !== "function") throw new TypeError("readDesired must be a function");
	assertProvider(provider);
	assertStateStore(stateStore);
	if (typeof now !== "function") throw new TypeError("now must be a function");
	if (!Number.isSafeInteger(retryBaseMs) || retryBaseMs < 1) throw new RangeError("retryBaseMs must be a positive safe integer");
	if (!Number.isSafeInteger(retryMaxMs) || retryMaxMs < retryBaseMs) {
		throw new RangeError("retryMaxMs must be a safe integer no smaller than retryBaseMs");
	}

	const stored = await stateStore.load();
	let state = stored === null || stored === undefined ? createEmptyState() : parseState(stored);
	const runAt = now();
	if (!Number.isSafeInteger(runAt) || runAt < 0) throw new RangeError("now must return a non-negative safe integer");
	const recovered = recoverInterruptedWrites(state, runAt);
	if (serializeState(recovered) !== serializeState(state)) {
		state = recovered;
		await persist(stateStore, state);
	}

	const desired = await readDesired();
	const remote = await provider.listSubscriptions();
	const plan = planReconciliation({ desired, remote, state, now: runAt });
	state = plan.state;
	await persist(stateStore, state);

	const outcomes = [];
	for (const action of plan.actions) {
		state = beginWrite(state, action, runAt);
		await persist(stateStore, state);
		try {
			if (action.operation === "add") {
				await provider.subscribe(action.id, { idempotencyKey: action.idempotencyKey });
			} else {
				await provider.unsubscribe(action.id, { idempotencyKey: action.idempotencyKey });
			}
			state = completeWrite(state, action);
			outcomes.push({ id: action.id, operation: action.operation, status: "confirmed" });
		} catch (error) {
			if (error instanceof ProviderWriteError && error.outcome === "rejected") {
				state = retryWrite(state, action, { at: runAt, baseDelayMs: retryBaseMs, maxDelayMs: retryMaxMs });
				outcomes.push({ id: action.id, operation: action.operation, status: "retry-scheduled", retryAt: state.records[action.id].retryAt });
			} else {
				state = quarantineWrite(state, action, runAt);
				outcomes.push({ id: action.id, operation: action.operation, status: "quarantined" });
			}
		}
		await persist(stateStore, state);
	}

	return { state, serializedState: serializeState(state), actions: plan.actions, outcomes };
}

export function startPeriodicReconciliation({
	run,
	intervalMs,
	immediate = true,
	onError = () => {},
	setTimer = setTimeout,
	clearTimer = clearTimeout,
}) {
	if (typeof run !== "function") throw new TypeError("run must be a function");
	if (!Number.isSafeInteger(intervalMs) || intervalMs < 1) throw new RangeError("intervalMs must be a positive safe integer");
	if (typeof onError !== "function" || typeof setTimer !== "function" || typeof clearTimer !== "function") {
		throw new TypeError("onError, setTimer, and clearTimer must be functions");
	}

	let stopped = false;
	let timer = null;
	let active = null;

	const schedule = () => {
		if (stopped) return;
		timer = setTimer(() => {
			timer = null;
			void trigger();
		}, intervalMs);
	};
	const trigger = () => {
		if (stopped) return Promise.resolve(undefined);
		if (active) return active;
		if (timer !== null) {
			clearTimer(timer);
			timer = null;
		}
		const current = (async () => {
			try {
				return await run();
			} catch (error) {
				try {
					onError(error);
				} catch {
					// A reporting failure must not disable later reconciliation runs.
				}
				return undefined;
			}
		})();
		active = current;
		void current.finally(() => {
			if (active === current) active = null;
			schedule();
		});
		return current;
	};

	if (immediate) void trigger();
	else schedule();

	return {
		runNow: trigger,
		stop() {
			stopped = true;
			if (timer !== null) {
				clearTimer(timer);
				timer = null;
			}
			return active ?? Promise.resolve(undefined);
		},
	};
}

export function createWebSubHandler({
	topic,
	verifyToken,
	secret,
	onNotification,
	now = Date.now,
	maxBodyBytes = 1_048_576,
	maxSeenNotifications = 1_024,
}) {
	if (typeof topic !== "string" || topic.length === 0) throw new TypeError("topic must be a non-empty string");
	if (typeof verifyToken !== "string" || verifyToken.length === 0) throw new TypeError("verifyToken must be a non-empty string");
	if (typeof secret !== "string" || secret.length === 0) throw new TypeError("secret must be a non-empty string");
	if (typeof onNotification !== "function") throw new TypeError("onNotification must be a function");
	if (typeof now !== "function") throw new TypeError("now must be a function");
	if (!Number.isSafeInteger(maxBodyBytes) || maxBodyBytes < 1) throw new RangeError("maxBodyBytes must be a positive safe integer");
	if (!Number.isSafeInteger(maxSeenNotifications) || maxSeenNotifications < 1) {
		throw new RangeError("maxSeenNotifications must be a positive safe integer");
	}

	const seen = new Map();
	const inFlight = new Map();
	return async function handleWebSubRequest(request) {
		if (!(request instanceof Request)) throw new TypeError("request must be a Request");
		const url = new URL(request.url);
		if (request.method === "GET") {
			const mode = url.searchParams.get("hub.mode");
			const requestedTopic = url.searchParams.get("hub.topic");
			const token = url.searchParams.get("hub.verify_token");
			const challenge = url.searchParams.get("hub.challenge");
			if (
				(mode !== "subscribe" && mode !== "unsubscribe") ||
				requestedTopic !== topic ||
				!constantTimeEqualText(token ?? "", verifyToken) ||
				challenge === null ||
				challenge.length === 0 ||
				challenge.length > 4_096
			) {
				return new Response("verification rejected", { status: 403 });
			}
			return new Response(challenge, {
				status: 200,
				headers: { "cache-control": "no-store", "content-type": "text/plain; charset=utf-8" },
			});
		}
		if (request.method !== "POST") return new Response("method not allowed", { status: 405, headers: { allow: "GET, POST" } });

		const contentLength = Number(request.headers.get("content-length"));
		if (Number.isFinite(contentLength) && contentLength > maxBodyBytes) return new Response("payload too large", { status: 413 });
		const body = await readLimitedBody(request, maxBodyBytes);
		if (body === null) return new Response("payload too large", { status: 413 });
		if (body.byteLength === 0) return new Response("empty notification", { status: 400 });
		if (!verifySignature(request.headers.get("x-hub-signature") ?? "", body, secret)) {
			return new Response("signature rejected", { status: 401 });
		}

		const eventKey = createHash("sha256").update(body).digest("hex");
		if (seen.has(eventKey)) return new Response(null, { status: 202 });
		let processing = inFlight.get(eventKey);
		if (!processing) {
			processing = (async () => {
				try {
					const receivedAt = now();
					if (!Number.isSafeInteger(receivedAt) || receivedAt < 0) throw new RangeError("now must return a non-negative safe integer");
					await onNotification({ topic, body: new Uint8Array(body), eventKey, receivedAt });
					seen.set(eventKey, receivedAt);
					while (seen.size > maxSeenNotifications) seen.delete(seen.keys().next().value);
					return true;
				} catch {
					return false;
				}
			})();
			inFlight.set(eventKey, processing);
		}
		const accepted = await processing;
		if (inFlight.get(eventKey) === processing) inFlight.delete(eventKey);
		return accepted
			? new Response(null, { status: 202 })
			: new Response("notification processing unavailable", { status: 503 });
	};
}

async function persist(stateStore, state) {
	await stateStore.save(serializeState(state));
}

function assertProvider(provider) {
	if (
		!provider ||
		typeof provider.listSubscriptions !== "function" ||
		typeof provider.subscribe !== "function" ||
		typeof provider.unsubscribe !== "function"
	) {
		throw new TypeError("provider must implement listSubscriptions, subscribe, and unsubscribe");
	}
}

function assertStateStore(stateStore) {
	if (!stateStore || typeof stateStore.load !== "function" || typeof stateStore.save !== "function") {
		throw new TypeError("stateStore must implement load and save");
	}
}

function verifySignature(header, body, secret) {
	const match = /^(sha1|sha256)=([0-9a-f]+)$/iu.exec(header);
	if (!match) return false;
	const algorithm = match[1].toLowerCase();
	const provided = Buffer.from(match[2], "hex");
	const expected = createHmac(algorithm, secret).update(body).digest();
	return provided.length === expected.length && timingSafeEqual(provided, expected);
}

function constantTimeEqualText(left, right) {
	const a = Buffer.from(left, "utf8");
	const b = Buffer.from(right, "utf8");
	return a.length === b.length && timingSafeEqual(a, b);
}

async function readLimitedBody(request, maxBodyBytes) {
	if (!request.body) return new Uint8Array();
	const reader = request.body.getReader();
	const chunks = [];
	let total = 0;
	try {
		while (true) {
			const { done, value } = await reader.read();
			if (done) break;
			total += value.byteLength;
			if (total > maxBodyBytes) {
				try {
					await reader.cancel();
				} catch {
					// The body is already rejected; cancellation errors do not change that result.
				}
				return null;
			}
			chunks.push(value);
		}
	} finally {
		reader.releaseLock();
	}
	const body = new Uint8Array(total);
	let offset = 0;
	for (const chunk of chunks) {
		body.set(chunk, offset);
		offset += chunk.byteLength;
	}
	return body;
}
