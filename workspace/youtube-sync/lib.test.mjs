import assert from "node:assert/strict";
import test from "node:test";
import {
	beginWrite,
	completeWrite,
	createEmptyState,
	normalizeDesiredSubscriptions,
	parseState,
	planReconciliation,
	quarantineWrite,
	resolveQuarantinedWrite,
	retryWrite,
	serializeState,
} from "./lib.mjs";

const longForm = (id) => ({ id, kind: "long-form" });

test("desired subscription normalization is long-form only, unique, and sorted", () => {
	assert.deepEqual(
		normalizeDesiredSubscriptions([
			longForm("channel-zeta"),
			{ id: "short-item", kind: "short-form" },
			longForm("channel-alpha"),
			longForm("channel-zeta"),
			{ id: "unclassified-item" },
		]),
		["channel-alpha", "channel-zeta"],
	);
	assert.throws(() => normalizeDesiredSubscriptions([longForm(" padded-id ")]), /invalid id/);
});

test("reconciliation changes only managed subscriptions and makes removals tombstones", () => {
	const seeded = planReconciliation({
		desired: [longForm("channel-old")],
		remote: ["channel-old", "foreign-channel"],
		state: createEmptyState(),
		now: 10,
	}).state;
	const plan = planReconciliation({
		desired: [longForm("channel-new"), { id: "short-item", kind: "short-form" }],
		remote: ["channel-old", "foreign-channel"],
		state: seeded,
		now: 20,
	});
	assert.deepEqual(
		plan.actions.map(({ id, operation }) => [operation, id]),
		[["remove", "channel-old"], ["add", "channel-new"]],
	);
	assert.equal(plan.state.tombstones["channel-old"].removedAt, 20);

	let removed = beginWrite(plan.state, plan.actions[0], 20);
	assert.ok(removed.tombstones["channel-old"]);
	removed = completeWrite(removed, plan.actions[0]);
	assert.equal(removed.records["channel-old"], undefined);
	assert.ok(removed.tombstones["channel-old"]);
	const staleRemote = planReconciliation({
		desired: [],
		remote: ["channel-old", "foreign-channel"],
		state: removed,
		now: 30,
	});
	assert.deepEqual(staleRemote.actions.map(({ id, operation }) => [operation, id]), [["remove", "channel-old"]]);
	assert.equal(staleRemote.actions.some(({ id }) => id === "foreign-channel"), false);
});

test("known rejections retry with stable keys while uncertain writes stay quarantined", () => {
	const first = planReconciliation({ desired: [longForm("channel-retry")], remote: [], state: createEmptyState(), now: 100 });
	const action = first.actions[0];
	let state = beginWrite(first.state, action, 100);
	state = retryWrite(state, action, { at: 100, baseDelayMs: 10, maxDelayMs: 40 });
	assert.equal(state.records["channel-retry"].retryAt, 110);
	assert.deepEqual(
		planReconciliation({ desired: [longForm("channel-retry")], remote: [], state, now: 109 }).actions,
		[],
	);
	const retry = planReconciliation({ desired: [longForm("channel-retry")], remote: [], state, now: 110 }).actions[0];
	assert.equal(retry.idempotencyKey, action.idempotencyKey);
	assert.equal(retry.attempt, 2);

	state = beginWrite(state, retry, 110);
	state = quarantineWrite(state, retry, 111);
	assert.equal(state.records["channel-retry"].status, "uncertain");
	assert.deepEqual(
		planReconciliation({ desired: [longForm("channel-retry")], remote: [], state, now: 10_000 }).actions,
		[],
	);
	const observed = planReconciliation({
		desired: [longForm("channel-retry")],
		remote: ["channel-retry"],
		state,
		now: 10_001,
	});
	assert.equal(observed.state.records["channel-retry"].status, "active");
	assert.deepEqual(observed.actions, []);
});

test("an explicit authoritative observation can release a quarantined write", () => {
	const action = planReconciliation({
		desired: [longForm("channel-confirmed-absent")],
		remote: [],
		state: createEmptyState(),
		now: 10,
	}).actions[0];
	const uncertain = quarantineWrite(beginWrite(createEmptyState(), action, 10), action, 11);
	const resolved = resolveQuarantinedWrite(uncertain, action.id, "absent", 12);
	assert.equal(resolved.records[action.id], undefined);
	assert.ok(resolved.tombstones[action.id]);
	assert.equal(
		planReconciliation({
			desired: [longForm(action.id)],
			remote: [],
			state: resolved,
			now: 13,
		}).actions[0].operation,
		"add",
	);
});

test("state serialization has stable key order and round-trips tombstones", () => {
	const first = planReconciliation({
		desired: [],
		remote: [],
		state: {
			version: 1,
			records: {},
			tombstones: {
				"channel-zeta": { removedAt: 5, generation: 2 },
				"channel-alpha": { removedAt: 4, generation: 1 },
			},
		},
		now: 6,
	}).state;
	const serialized = serializeState(first);
	assert.equal(serialized, serializeState(parseState(serialized)));
	assert.ok(serialized.indexOf("channel-alpha") < serialized.indexOf("channel-zeta"));
});
