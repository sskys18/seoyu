import { createHash } from "node:crypto";
import assert from "node:assert/strict";
import { existsSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { afterEach, test } from "node:test";
import { openSpreadDeliveryLedger } from "./delivery.mjs";
import { SPREAD_WINDOW_MS } from "./spread.mjs";

const BASE = 2_000_000_000_000;
const OWNER = "private:owner-synthetic";
const directories = new Set();
const ledgers = new Set();

function fingerprint(value) {
	return createHash("sha256").update(value).digest("hex");
}

function syntheticAlert(seed, options = {}) {
	const windowStartMs = options.windowStartMs ?? BASE;
	const evidence = Array.from({ length: 5 }, (_, index) => ({
		chatId: `synthetic-chat-${index + 1}`,
		messageId: `synthetic-message-${index + 1}`,
		timestampMs: windowStartMs + index,
	}));
	return {
		alertKey: `spread:v1:${fingerprint(seed)}`,
		matchFingerprint: fingerprint(options.matchFingerprint ?? "synthetic-cluster"),
		matchType: options.matchType ?? "link",
		windowStartMs,
		windowEndMs: windowStartMs + SPREAD_WINDOW_MS,
		distinctChatCount: 5,
		evidence,
	};
}

function fixture(providerOverrides = {}) {
	const directory = mkdtempSync(join(tmpdir(), "tg-spread-delivery-"));
	directories.add(directory);
	const calls = { sends: [], edits: [], verifications: [] };
	const provider = {
		async send(request) {
			calls.sends.push(request);
			return { messageId: `synthetic-owner-message-${calls.sends.length}`, recipient: request.recipient };
		},
		async edit(request) {
			calls.edits.push(request);
			return { ...request.receipt, recipient: request.recipient };
		},
		async verifyReceipt(request) {
			calls.verifications.push(request);
			return true;
		},
		...providerOverrides,
	};
	const ledger = openSpreadDeliveryLedger(join(directory, "spread.sqlite"), {
		ownerPrivateRecipient: OWNER,
		isOwnerPrivateRecipient: (recipient) => recipient === OWNER,
		provider,
	});
	ledgers.add(ledger);
	return { directory, ledger, calls, provider, databasePath: join(directory, "spread.sqlite") };
}

afterEach(() => {
	for (const ledger of ledgers) ledger.close();
	ledgers.clear();
	for (const directory of directories) rmSync(directory, { recursive: true, force: true });
	directories.clear();
});

test("only injected owner-private provider sends and verified receipt settles the alert", async () => {
	const { ledger, calls } = fixture();
	const queued = ledger.queueAlert(syntheticAlert("event-one"));
	assert.equal(queued.outcome, "queued");
	assert.equal(queued.delivery.state, "queued");
	const claim = ledger.claimNext();
	assert.equal(claim?.operation, "send");
	assert.equal(claim?.payload.kind, "telegram-spread-alert");
	const result = await ledger.deliverClaim(claim);
	assert.equal(result.outcome, "delivered");
	assert.equal(result.delivery.state, "delivered");
	assert.equal(result.delivery.attempts, 1);
	assert.equal(result.delivery.receipt.recipient, OWNER);
	assert.equal(typeof result.delivery.receiptVerifiedAtMs, "number");
	assert.equal(calls.sends.length, 1);
	assert.equal(calls.sends[0].recipient, OWNER);
	assert.equal(calls.verifications.length, 1);
	assert.equal(calls.verifications[0].operation, "send");
});

test("duplicate event delivery is idempotent and never replays a verified send", async () => {
	const { ledger, calls } = fixture();
	const alert = syntheticAlert("event-duplicate");
	const first = ledger.queueAlert(alert);
	const duplicate = ledger.queueAlert(alert);
	assert.equal(duplicate.outcome, "duplicate");
	assert.equal(duplicate.delivery.deliveryId, first.delivery.deliveryId);
	await ledger.deliverClaim(ledger.claimNext());
	assert.equal(ledger.queueAlert(alert).outcome, "duplicate");
	assert.equal(ledger.claimNext(), null);
	assert.equal(calls.sends.length, 1);
});

test("edited cluster preserves delivery identity and edits the existing owner message", async () => {
	const { ledger, calls } = fixture();
	const original = syntheticAlert("event-original");
	const first = ledger.queueAlert(original);
	await ledger.deliverClaim(ledger.claimNext());
	const edited = syntheticAlert("event-edited", { matchFingerprint: "edited-cluster" });
	const update = ledger.queueAlert(edited);
	assert.equal(update.outcome, "edit_queued");
	assert.equal(update.delivery.deliveryId, first.delivery.deliveryId);
	const editClaim = ledger.claimNext();
	assert.equal(editClaim?.operation, "edit");
	const result = await ledger.deliverClaim(editClaim);
	assert.equal(result.outcome, "delivered");
	assert.equal(result.delivery.receipt?.messageId, "synthetic-owner-message-1");
	assert.equal(calls.sends.length, 1);
	assert.equal(calls.edits.length, 1);
	assert.equal(calls.edits[0].receipt.messageId, "synthetic-owner-message-1");
	assert.equal(calls.verifications[1].operation, "edit");
	assert.equal(ledger.queueAlert(edited).outcome, "duplicate");
	assert.equal(ledger.claimNext(), null);
});

test("ambiguous provider acknowledgement is quarantined and never automatically replayed", async () => {
	const { directory, ledger, calls } = fixture({
		async send(request) {
			calls.sends.push(request);
			throw new Error("synthetic response lost after remote acceptance");
		},
	});
	const alert = syntheticAlert("event-ambiguous");
	const queued = ledger.queueAlert(alert);
	const result = await ledger.deliverClaim(ledger.claimNext());
	assert.equal(result.outcome, "quarantined");
	assert.equal(result.delivery.state, "quarantined");
	assert.equal(result.delivery.quarantineReason, "provider_acknowledgement_ambiguous");
	assert.equal(result.delivery.attempts, 1);
	assert.equal(ledger.queueAlert(alert).outcome, "duplicate");
	assert.equal(ledger.get(queued.delivery.deliveryId).state, "quarantined");
	assert.equal(ledger.claimNext(), null);
	assert.equal(calls.sends.length, 1);
	ledger.close();
	const resumed = openSpreadDeliveryLedger(join(directory, "spread.sqlite"), {
		ownerPrivateRecipient: OWNER,
		isOwnerPrivateRecipient: (recipient) => recipient === OWNER,
		provider: {
			async send(request) {
				calls.sends.push(request);
				return { messageId: "synthetic-replayed-message", recipient: request.recipient };
			},
			async edit() { return {}; },
			async verifyReceipt() { return true; },
		},
	});
	ledgers.add(resumed);
	assert.equal(resumed.queueAlert(alert).outcome, "duplicate");
	assert.equal(resumed.claimNext(), null);
	assert.equal(calls.sends.length, 1);
});

test("unverified or mismatched receipts are quarantined rather than marked delivered", async () => {
	const { ledger, calls } = fixture({
		async verifyReceipt(request) {
			calls.verifications.push(request);
			return false;
		},
	});
	ledger.queueAlert(syntheticAlert("event-unverified"));
	const result = await ledger.deliverClaim(ledger.claimNext());
	assert.equal(result.delivery.state, "quarantined");
	assert.equal(result.delivery.quarantineReason, "receipt_not_verified");
	assert.equal(calls.sends.length, 1);
	assert.equal(ledger.claimNext(), null);
});

test("concurrent claims cannot claim one queued event twice", async () => {
	const { ledger, provider, databasePath } = fixture();
	ledger.queueAlert(syntheticAlert("event-concurrent"));
	const competingWriter = () => openSpreadDeliveryLedger(databasePath, {
		ownerPrivateRecipient: OWNER,
		isOwnerPrivateRecipient: (recipient) => recipient === OWNER,
		provider,
	});
	assert.throws(competingWriter, /writer_already_active/);
	const claims = await Promise.all([
		Promise.resolve().then(() => ledger.claimNext()),
		Promise.resolve().then(() => ledger.claimNext()),
	]);
	assert.equal(claims.filter(Boolean).length, 1);
	assert.equal(claims.filter(Boolean)[0].deliveryId, ledger.getByAlertKey(syntheticAlert("event-concurrent").alertKey).deliveryId);
});

test("crash recovery quarantines an interrupted claim and does not replay it", () => {
	const first = fixture();
	first.ledger.queueAlert(syntheticAlert("event-crash"));
	const claim = first.ledger.claimNext();
	assert.notEqual(claim, null);
	const raw = new DatabaseSync(first.databasePath);
	raw.prepare("UPDATE spread_delivery_owner SET owner_pid = ? WHERE singleton = 1").run(-1);
	raw.prepare("UPDATE spread_deliveries SET state = 'sending', attempts = 1 WHERE delivery_id = ?").run(claim.deliveryId);
	raw.close();
	const recoveryLedger = openSpreadDeliveryLedger(first.databasePath, {
		ownerPrivateRecipient: OWNER,
		isOwnerPrivateRecipient: (recipient) => recipient === OWNER,
		provider: first.provider,
	});
	ledgers.add(recoveryLedger);
	const delivery = recoveryLedger.get(claim.deliveryId);
	assert.equal(delivery.state, "quarantined");
	assert.equal(delivery.quarantineReason, "writer_crashed_during_attempt");
	assert.equal(recoveryLedger.claimNext(), null);
	assert.equal(first.calls.sends.length, 0);
});

test("rejects a route that is not verified as owner-private before opening storage", () => {
	const directory = mkdtempSync(join(tmpdir(), "tg-spread-private-route-"));
	directories.add(directory);
	const path = join(directory, "spread.sqlite");
	assert.throws(() => openSpreadDeliveryLedger(path, {
		ownerPrivateRecipient: "unverified-destination",
		isOwnerPrivateRecipient: () => false,
		provider: { send() {}, edit() {}, verifyReceipt() {} },
	}), /owner_private_route_not_verified/);
	assert.equal(existsSync(path), false);
});
