import { createHash } from "node:crypto";

export const STATE_VERSION = 1;
export const MAX_SUBSCRIPTION_ID_LENGTH = 256;

const recordStatuses = new Set(["active", "retry", "in-flight", "uncertain"]);
const operations = new Set(["add", "remove"]);
const compareText = (left, right) => (left < right ? -1 : left > right ? 1 : 0);

export class ProviderWriteError extends Error {
	constructor(message, { outcome = "uncertain" } = {}) {
		super(message);
		this.name = "ProviderWriteError";
		if (outcome !== "rejected" && outcome !== "uncertain") {
			throw new TypeError("provider write outcome must be rejected or uncertain");
		}
		this.outcome = outcome;
	}
}

export function createEmptyState() {
	return { version: STATE_VERSION, records: Object.create(null), tombstones: Object.create(null) };
}

export function normalizeDesiredSubscriptions(candidates) {
	if (!Array.isArray(candidates)) throw new TypeError("desired subscriptions must be an array");
	const ids = new Set();
	for (const candidate of candidates) {
		if (!candidate || typeof candidate !== "object" || candidate.kind !== "long-form") continue;
		if (!isSubscriptionId(candidate.id)) throw new TypeError("long-form subscription has an invalid id");
		ids.add(candidate.id);
	}
	return [...ids].sort(compareText);
}

export function normalizeRemoteSubscriptions(ids) {
	if (!Array.isArray(ids)) throw new TypeError("provider subscription listing must be an array");
	const unique = new Set();
	for (const id of ids) {
		if (!isSubscriptionId(id)) throw new TypeError("provider subscription listing contains an invalid id");
		unique.add(id);
	}
	return [...unique].sort(compareText);
}

export function parseState(input) {
	let value = input;
	if (typeof value === "string") {
		try {
			value = JSON.parse(value);
		} catch {
			throw new TypeError("subscription state is not valid JSON");
		}
	}
	if (!isPlainObject(value) || value.version !== STATE_VERSION) {
		throw new TypeError(`subscription state version must be ${STATE_VERSION}`);
	}
	if (!isPlainObject(value.records) || !isPlainObject(value.tombstones)) {
		throw new TypeError("subscription state records and tombstones must be objects");
	}

	const records = Object.create(null);
	for (const id of Object.keys(value.records).sort(compareText)) {
		if (!isSubscriptionId(id)) throw new TypeError("subscription state contains an invalid record id");
		records[id] = normalizeRecord(value.records[id]);
	}
	const tombstones = Object.create(null);
	for (const id of Object.keys(value.tombstones).sort(compareText)) {
		if (!isSubscriptionId(id)) throw new TypeError("subscription state contains an invalid tombstone id");
		tombstones[id] = normalizeTombstone(value.tombstones[id]);
	}
	return { version: STATE_VERSION, records, tombstones };
}

export function serializeState(state) {
	return JSON.stringify(parseState(state));
}

export function retryDelayMs(attempt, baseDelayMs = 1_000, maxDelayMs = 300_000) {
	if (!Number.isSafeInteger(attempt) || attempt < 1) throw new RangeError("attempt must be a positive safe integer");
	if (!Number.isSafeInteger(baseDelayMs) || baseDelayMs < 1) throw new RangeError("base delay must be a positive safe integer");
	if (!Number.isSafeInteger(maxDelayMs) || maxDelayMs < baseDelayMs) {
		throw new RangeError("maximum delay must be a safe integer no smaller than the base delay");
	}
	return Math.min(maxDelayMs, baseDelayMs * 2 ** Math.min(attempt - 1, 52));
}

export function recoverInterruptedWrites(state, at) {
	assertTimestamp(at);
	const next = parseState(state);
	for (const id of Object.keys(next.records)) {
		const record = next.records[id];
		if (record.status !== "in-flight") continue;
		next.records[id] = {
			...record,
			status: "uncertain",
			retryAt: null,
			startedAt: null,
			quarantinedAt: at,
			reason: "process-interrupted-during-write",
		};
		if (record.operation === "remove") {
			const old = next.tombstones[id];
			next.tombstones[id] = {
				removedAt: old?.removedAt ?? at,
				generation: Math.max(old?.generation ?? 0, record.generation),
			};
		}
	}
	return parseState(next);
}

export function planReconciliation({ desired, remote, state, now }) {
	assertTimestamp(now);
	const desiredIds = normalizeDesiredSubscriptions(desired);
	const remoteIds = normalizeRemoteSubscriptions(remote);
	const wanted = new Set(desiredIds);
	const present = new Set(remoteIds);
	const current = recoverInterruptedWrites(state, now);
	const records = copyMap(current.records);
	const tombstones = copyMap(current.tombstones);

	for (const id of desiredIds) delete tombstones[id];
	for (const id of Object.keys(records)) {
		if (wanted.has(id)) continue;
		const old = tombstones[id];
		tombstones[id] = {
			removedAt: old?.removedAt ?? now,
			generation: Math.max(old?.generation ?? 0, records[id].generation),
		};
	}

	const allIds = new Set([...desiredIds, ...Object.keys(records), ...Object.keys(tombstones)]);
	const adds = [];
	const removes = [];
	for (const id of [...allIds].sort(compareText)) {
		let record = records[id];
		const isPresent = present.has(id);

		if (record?.operation === "add" && isPresent) {
			record = activeRecord(record.generation);
			records[id] = record;
		} else if (record?.operation === "remove" && !isPresent) {
			delete records[id];
			const old = tombstones[id];
			tombstones[id] = {
				removedAt: old?.removedAt ?? now,
				generation: Math.max(old?.generation ?? 0, record.generation),
			};
			record = undefined;
		}

		if (wanted.has(id)) {
			if (isPresent) {
				if (record?.status === "uncertain") continue;
				records[id] = activeRecord(record?.generation ?? 0);
				continue;
			}
			if (record?.status === "uncertain") continue;
			if (record?.status === "retry" && record.retryAt > now) continue;
			adds.push(makeAction(id, "add", record, tombstones[id]));
			continue;
		}

		if (!isPresent) {
			if (record?.status === "uncertain") continue;
			delete records[id];
			const old = tombstones[id];
			if (old) tombstones[id] = { removedAt: old.removedAt, generation: Math.max(old.generation, record?.generation ?? 0) };
			continue;
		}
		if (record?.status === "uncertain") continue;
		if (!record && !tombstones[id]) continue;
		if (record?.status === "retry" && record.retryAt > now) continue;
		removes.push(makeAction(id, "remove", record, tombstones[id]));
	}

	const nextState = parseState({ version: STATE_VERSION, records, tombstones });
	return { state: nextState, actions: [...removes, ...adds] };
}

export function beginWrite(state, action, at) {
	assertAction(action);
	assertTimestamp(at);
	const next = parseState(state);
	const old = next.records[action.id];
	next.records[action.id] = {
		status: "in-flight",
		operation: action.operation,
		attempts: action.attempt,
		generation: action.generation,
		retryAt: null,
		startedAt: at,
		quarantinedAt: null,
		reason: null,
	};
	if (action.operation === "remove") {
		const prior = next.tombstones[action.id];
		next.tombstones[action.id] = {
			removedAt: prior?.removedAt ?? at,
			generation: Math.max(prior?.generation ?? 0, action.generation),
		};
	} else {
		delete next.tombstones[action.id];
	}
	if (old && old.generation > action.generation) throw new TypeError("write generation is older than stored state");
	return parseState(next);
}

export function completeWrite(state, action) {
	assertAction(action);
	const next = parseState(state);
	if (action.operation === "add") {
		next.records[action.id] = activeRecord(action.generation);
		delete next.tombstones[action.id];
	} else {
		delete next.records[action.id];
		const prior = next.tombstones[action.id];
		next.tombstones[action.id] = {
			removedAt: prior?.removedAt ?? 0,
			generation: Math.max(prior?.generation ?? 0, action.generation),
		};
	}
	return parseState(next);
}

export function retryWrite(state, action, { at, baseDelayMs = 1_000, maxDelayMs = 300_000 } = {}) {
	assertAction(action);
	assertTimestamp(at);
	const next = parseState(state);
	const old = next.records[action.id];
	const delay = retryDelayMs(action.attempt, baseDelayMs, maxDelayMs);
	next.records[action.id] = {
		status: "retry",
		operation: action.operation,
		attempts: action.attempt,
		generation: action.generation,
		retryAt: Math.min(Number.MAX_SAFE_INTEGER, at + delay),
		startedAt: null,
		quarantinedAt: null,
		reason: "provider-definitively-rejected-write",
	};
	if (action.operation === "remove") {
		const prior = next.tombstones[action.id];
		next.tombstones[action.id] = {
			removedAt: prior?.removedAt ?? at,
			generation: Math.max(prior?.generation ?? 0, action.generation),
		};
	} else {
		delete next.tombstones[action.id];
	}
	if (old && old.generation > action.generation) throw new TypeError("write generation is older than stored state");
	return parseState(next);
}

export function quarantineWrite(state, action, at) {
	assertAction(action);
	assertTimestamp(at);
	const next = parseState(state);
	const old = next.records[action.id];
	next.records[action.id] = {
		status: "uncertain",
		operation: action.operation,
		attempts: action.attempt,
		generation: action.generation,
		retryAt: null,
		startedAt: null,
		quarantinedAt: at,
		reason: "provider-write-outcome-uncertain",
	};
	if (action.operation === "remove") {
		const prior = next.tombstones[action.id];
		next.tombstones[action.id] = {
			removedAt: prior?.removedAt ?? at,
			generation: Math.max(prior?.generation ?? 0, action.generation),
		};
	} else {
		delete next.tombstones[action.id];
	}
	if (old && old.generation > action.generation) throw new TypeError("write generation is older than stored state");
	return parseState(next);
}

/** Release a quarantine only after an external, authoritative subscription observation. */
export function resolveQuarantinedWrite(state, id, observedState, at) {
	assertTimestamp(at);
	if (!isSubscriptionId(id)) throw new TypeError("quarantined subscription id is invalid");
	if (observedState !== "present" && observedState !== "absent") {
		throw new TypeError("observedState must be present or absent");
	}
	const next = parseState(state);
	const record = next.records[id];
	if (record?.status !== "uncertain") throw new TypeError("subscription does not have an uncertain write");
	if (observedState === "present") {
		next.records[id] = activeRecord(record.generation);
	} else {
		delete next.records[id];
		const prior = next.tombstones[id];
		next.tombstones[id] = {
			removedAt: prior?.removedAt ?? at,
			generation: Math.max(prior?.generation ?? 0, record.generation),
		};
	}
	return parseState(next);
}

function makeAction(id, operation, record, tombstone) {
	const isRetry = record?.status === "retry" && record.operation === operation;
	const generation = isRetry
		? record.generation
		: Math.max(record?.generation ?? 0, tombstone?.generation ?? 0) + 1;
	const attempt = isRetry ? record.attempts + 1 : 1;
	if (!Number.isSafeInteger(generation) || generation < 1 || !Number.isSafeInteger(attempt)) {
		throw new RangeError("subscription write counters exceed the safe integer range");
	}
	return {
		id,
		operation,
		attempt,
		generation,
		idempotencyKey: createHash("sha256")
			.update(JSON.stringify([STATE_VERSION, operation, id, generation]))
			.digest("hex"),
	};
}

function activeRecord(generation) {
	return {
		status: "active",
		operation: null,
		attempts: 0,
		generation,
		retryAt: null,
		startedAt: null,
		quarantinedAt: null,
		reason: null,
	};
}

function normalizeRecord(value) {
	if (!isPlainObject(value) || !recordStatuses.has(value.status)) throw new TypeError("subscription state contains an invalid record");
	const status = value.status;
	const operation = value.operation;
	if ((status === "active" && operation !== null) || (status !== "active" && !operations.has(operation))) {
		throw new TypeError("subscription state record status and operation do not match");
	}
	const attempts = value.attempts;
	const generation = value.generation;
	if (!Number.isSafeInteger(attempts) || attempts < 0 || !Number.isSafeInteger(generation) || generation < 0) {
		throw new TypeError("subscription state record counters are invalid");
	}
	const retryAt = nullableTimestamp(value.retryAt, "retryAt");
	const startedAt = nullableTimestamp(value.startedAt, "startedAt");
	const quarantinedAt = nullableTimestamp(value.quarantinedAt, "quarantinedAt");
	if (status === "retry" && retryAt === null) throw new TypeError("retry record must include a retry timestamp");
	if (status !== "retry" && retryAt !== null) throw new TypeError("non-retry record cannot include a retry timestamp");
	if (status === "in-flight" && startedAt === null) throw new TypeError("in-flight record must include a start timestamp");
	if (status !== "in-flight" && startedAt !== null) throw new TypeError("non-in-flight record cannot include a start timestamp");
	if (status === "uncertain" && quarantinedAt === null) throw new TypeError("uncertain record must include a quarantine timestamp");
	if (status !== "uncertain" && quarantinedAt !== null) throw new TypeError("non-uncertain record cannot include a quarantine timestamp");
	const reason = value.reason;
	if (reason !== null && (typeof reason !== "string" || reason.length > 100)) throw new TypeError("subscription state reason is invalid");
	return { status, operation, attempts, generation, retryAt, startedAt, quarantinedAt, reason };
}

function normalizeTombstone(value) {
	if (!isPlainObject(value) || !Number.isSafeInteger(value.removedAt) || value.removedAt < 0) {
		throw new TypeError("subscription state contains an invalid tombstone");
	}
	if (!Number.isSafeInteger(value.generation) || value.generation < 0) {
		throw new TypeError("subscription state tombstone generation is invalid");
	}
	return { removedAt: value.removedAt, generation: value.generation };
}

function assertAction(action) {
	if (
		!isPlainObject(action) ||
		!isSubscriptionId(action.id) ||
		!operations.has(action.operation) ||
		!Number.isSafeInteger(action.attempt) ||
		action.attempt < 1 ||
		!Number.isSafeInteger(action.generation) ||
		action.generation < 1 ||
		typeof action.idempotencyKey !== "string"
	) {
		throw new TypeError("invalid subscription write action");
	}
}

function nullableTimestamp(value, name) {
	if (value !== null && (!Number.isSafeInteger(value) || value < 0)) {
		throw new TypeError(`subscription state ${name} is invalid`);
	}
	return value;
}

function assertTimestamp(value) {
	if (!Number.isSafeInteger(value) || value < 0) throw new RangeError("timestamp must be a non-negative safe integer");
}

function isSubscriptionId(value) {
	return (
		typeof value === "string" &&
		value.length > 0 &&
		value.length <= MAX_SUBSCRIPTION_ID_LENGTH &&
		value.trim() === value &&
		!/[\u0000-\u001f\u007f]/u.test(value)
	);
}

function isPlainObject(value) {
	if (value === null || typeof value !== "object" || Array.isArray(value)) return false;
	const prototype = Object.getPrototypeOf(value);
	return prototype === Object.prototype || prototype === null;
}

function copyMap(map) {
	const result = Object.create(null);
	for (const key of Object.keys(map)) result[key] = map[key];
	return result;
}
