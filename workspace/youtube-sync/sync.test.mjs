import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import test from "node:test";
import { ProviderWriteError, createEmptyState, parseState, planReconciliation, serializeState } from "./lib.mjs";
import { createWebSubHandler, reconcileOnce, startPeriodicReconciliation } from "./sync.mjs";

const longForm = (id) => ({ id, kind: "long-form" });

function memoryStore(initial = null, trace = []) {
	return {
		value: initial,
		async load() {
			return this.value;
		},
		async save(serialized) {
			parseState(serialized);
			this.value = serialized;
			trace.push({ kind: "save", state: parseState(serialized) });
		},
	};
}

test("reconciliation persists intents before deterministic provider writes", async () => {
	const initial = planReconciliation({
		desired: [longForm("channel-old")],
		remote: ["channel-old", "foreign-channel"],
		state: createEmptyState(),
		now: 1,
	}).state;
	const trace = [];
	const store = memoryStore(serializeState(initial), trace);
	const remote = ["channel-old", "foreign-channel"];
	const provider = {
		async listSubscriptions() {
			trace.push({ kind: "list" });
			return remote;
		},
		async unsubscribe(id, options) {
			assert.equal(parseState(store.value).records[id].status, "in-flight");
			trace.push({ kind: "unsubscribe", id, key: options.idempotencyKey });
			remote.splice(remote.indexOf(id), 1);
		},
		async subscribe(id, options) {
			assert.equal(parseState(store.value).records[id].status, "in-flight");
			trace.push({ kind: "subscribe", id, key: options.idempotencyKey });
			remote.push(id);
		},
	};
	const result = await reconcileOnce({
		readDesired: async () => [longForm("channel-new"), { id: "short-item", kind: "short-form" }],
		provider,
		stateStore: store,
		now: () => 10,
	});
	assert.deepEqual(
		trace.filter(({ kind }) => kind === "unsubscribe" || kind === "subscribe").map(({ kind, id }) => [kind, id]),
		[["unsubscribe", "channel-old"], ["subscribe", "channel-new"]],
	);
	assert.equal(remote.includes("foreign-channel"), true);
	assert.deepEqual(result.outcomes.map(({ status }) => status), ["confirmed", "confirmed"]);
	assert.ok(result.state.tombstones["channel-old"]);
	assert.equal(result.state.records["channel-new"].status, "active");
});

test("uncertain provider failures are not retried until an observation resolves them", async () => {
	const store = memoryStore();
	let writeCalls = 0;
	let remote = [];
	const provider = {
		async listSubscriptions() {
			return remote;
		},
		async subscribe() {
			writeCalls++;
			throw new Error("synthetic connection lost after write");
		},
		async unsubscribe() {},
	};
	const run = (at) =>
		reconcileOnce({ readDesired: async () => [longForm("channel-uncertain")], provider, stateStore: store, now: () => at });
	const first = await run(100);
	assert.equal(first.outcomes[0].status, "quarantined");
	assert.equal(first.state.records["channel-uncertain"].status, "uncertain");
	assert.deepEqual((await run(50_000)).actions, []);
	assert.equal(writeCalls, 1);

	remote = ["channel-uncertain"];
	const observed = await run(50_001);
	assert.equal(observed.state.records["channel-uncertain"].status, "active");
	assert.equal(writeCalls, 1);
});

test("definitive provider rejection retries after backoff using the same key", async () => {
	const store = memoryStore();
	const keys = [];
	let calls = 0;
	const provider = {
		async listSubscriptions() {
			return [];
		},
		async subscribe(_id, { idempotencyKey }) {
			keys.push(idempotencyKey);
			calls++;
			if (calls === 1) throw new ProviderWriteError("synthetic rejection", { outcome: "rejected" });
		},
		async unsubscribe() {},
	};
	const run = (at) =>
		reconcileOnce({
			readDesired: async () => [longForm("channel-retry")],
			provider,
			stateStore: store,
			now: () => at,
			retryBaseMs: 50,
			retryMaxMs: 100,
		});
	assert.equal((await run(1_000)).outcomes[0].status, "retry-scheduled");
	assert.deepEqual((await run(1_049)).actions, []);
	assert.equal((await run(1_050)).outcomes[0].status, "confirmed");
	assert.equal(calls, 2);
	assert.equal(keys[0], keys[1]);
});

test("periodic reconciliation is single-flight and stops its timer", async () => {
	const timers = new Map();
	let timerId = 0;
	let finish;
	let calls = 0;
	const loop = startPeriodicReconciliation({
		intervalMs: 25,
		immediate: false,
		run: () => {
			calls++;
			return new Promise((resolve) => {
				finish = resolve;
			});
		},
		setTimer(callback, delay) {
			const id = ++timerId;
			timers.set(id, { callback, delay });
			return id;
		},
		clearTimer(id) {
			timers.delete(id);
		},
	});
	assert.equal(timers.size, 1);
	const first = loop.runNow();
	assert.equal(loop.runNow(), first);
	assert.equal(calls, 1);
	finish("done");
	await first;
	assert.equal(timers.size, 1);
	assert.equal([...timers.values()][0].delay, 25);
	await loop.stop();
	assert.equal(timers.size, 0);
});

test("WebSub verifies challenges and signed notifications before deduplicated delivery", async () => {
	const secret = "synthetic-secret";
	const topic = "urn:synthetic:feed";
	const received = [];
	const handler = createWebSubHandler({
		topic,
		verifyToken: "synthetic-token",
		secret,
		now: () => 55,
		onNotification: async (event) => received.push(event),
	});
	const challengeUrl = new URL("http://local.invalid/callback");
	challengeUrl.searchParams.set("hub.mode", "subscribe");
	challengeUrl.searchParams.set("hub.topic", topic);
	challengeUrl.searchParams.set("hub.verify_token", "synthetic-token");
	challengeUrl.searchParams.set("hub.challenge", "synthetic-challenge");
	const challenge = await handler(new Request(challengeUrl));
	assert.equal(challenge.status, 200);
	assert.equal(await challenge.text(), "synthetic-challenge");

	const body = new TextEncoder().encode("<entry><id>synthetic-entry</id></entry>");
	const signature = createHmac("sha256", secret).update(body).digest("hex");
	const notification = () =>
		new Request("http://local.invalid/callback", {
			method: "POST",
			body,
			headers: { "x-hub-signature": `sha256=${signature}` },
		});
	assert.equal((await handler(notification())).status, 202);
	assert.equal((await handler(notification())).status, 202);
	assert.equal(received.length, 1);
	assert.equal(received[0].topic, topic);
	assert.equal(received[0].receivedAt, 55);
	assert.equal(received[0].eventKey.length, 64);

	const tampered = await handler(
		new Request("http://local.invalid/callback", {
			method: "POST",
			body: "tampered",
			headers: { "x-hub-signature": `sha256=${signature}` },
		}),
	);
	assert.equal(tampered.status, 401);
	assert.equal(received.length, 1);

	const invalidChallengeUrl = new URL(challengeUrl);
	invalidChallengeUrl.searchParams.set("hub.verify_token", "wrong-token");
	assert.equal((await handler(new Request(invalidChallengeUrl))).status, 403);
});
