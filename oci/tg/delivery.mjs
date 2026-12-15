import { createHash, randomUUID } from "node:crypto";
import { chmodSync, lstatSync, mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { MIN_SPREAD_CHATS, SPREAD_WINDOW_MS } from "./spread.mjs";

const SCHEMA_VERSION = 1;
const CONTINUITY_MIN_SHARED_MESSAGES = 3;
const CONTINUITY_MIN_SHARED_RATIO = 0.6;

export class SpreadDeliveryError extends Error {
	constructor(code) {
		super(code);
		this.name = "SpreadDeliveryError";
		this.code = code;
	}
}

function hash(value) {
	return createHash("sha256").update(value).digest("hex");
}

function compareText(left, right) {
	return left < right ? -1 : left > right ? 1 : 0;
}

function requireString(value, field) {
	if (typeof value !== "string" || value.trim().length === 0) {
		throw new TypeError(`${field} must be a non-empty string`);
	}
	return value.trim();
}

function safeAlert(alert) {
	if (!alert || typeof alert !== "object") throw new TypeError("spread alert must be an object");
	const alertKey = requireString(alert.alertKey, "alertKey");
	const matchFingerprint = requireString(alert.matchFingerprint, "matchFingerprint");
	if (!/^spread:v1:[a-f0-9]{64}$/.test(alertKey)) throw new TypeError("alertKey is not a spread alert key");
	if (!/^[a-f0-9]{64}$/.test(matchFingerprint)) throw new TypeError("matchFingerprint must be a SHA-256 fingerprint");
	if (!["link", "forward", "text"].includes(alert.matchType)) throw new TypeError("unsupported spread matchType");
	if (!Number.isSafeInteger(alert.windowStartMs) || !Number.isSafeInteger(alert.windowEndMs)) {
		throw new TypeError("spread window must use safe integer timestamps");
	}
	if (alert.windowEndMs !== alert.windowStartMs + SPREAD_WINDOW_MS) {
		throw new TypeError("spread window must be exactly three hours");
	}
	if (!Array.isArray(alert.evidence)) throw new TypeError("spread evidence must be an array");
	const evidence = alert.evidence.map((item) => {
		if (!item || typeof item !== "object") throw new TypeError("invalid spread evidence");
		const chatId = requireString(item.chatId, "evidence.chatId");
		const messageId = requireString(item.messageId, "evidence.messageId");
		if (!Number.isSafeInteger(item.timestampMs)) throw new TypeError("evidence timestamp must be a safe integer");
		return { chatId, messageId, timestampMs: item.timestampMs };
	}).sort((left, right) =>
		left.timestampMs - right.timestampMs ||
		compareText(left.chatId, right.chatId) ||
		compareText(left.messageId, right.messageId),
	);
	const distinctChats = new Set(evidence.map(({ chatId }) => chatId));
	if (distinctChats.size < MIN_SPREAD_CHATS || distinctChats.size !== alert.distinctChatCount || evidence.length !== distinctChats.size) {
		throw new TypeError("spread evidence must prove five distinct chats");
	}
	if (evidence.some((item) => item.timestampMs < alert.windowStartMs || item.timestampMs > alert.windowEndMs)) {
		throw new TypeError("spread evidence is outside its declared window");
	}
	return {
		alertKey,
		matchFingerprint,
		matchType: alert.matchType,
		windowStartMs: alert.windowStartMs,
		windowEndMs: alert.windowEndMs,
		distinctChatCount: distinctChats.size,
		evidence,
	};
}

function buildPayload(alert) {
	return {
		kind: "telegram-spread-alert",
		text: `Telegram spread detected across ${alert.distinctChatCount} distinct chats.`,
		alert,
	};
}

function memberRows(alert) {
	return alert.evidence.map((item) => ({
		messageKey: hash(JSON.stringify([item.chatId, item.messageId])),
		chatKey: hash(item.chatId),
	}));
}

function processIsAlive(pid) {
	if (!Number.isSafeInteger(pid) || pid <= 0) return false;
	try {
		process.kill(pid, 0);
		return true;
	} catch (error) {
		return error?.code !== "ESRCH";
	}
}

function secureDatabasePath(databasePath) {
	if (typeof databasePath !== "string" || databasePath.trim().length === 0 || databasePath === ":memory:") {
		throw new TypeError("a durable SQLite database path is required");
	}
	const absolutePath = resolve(databasePath);
	mkdirSync(dirname(absolutePath), { recursive: true, mode: 0o700 });
	const parent = lstatSync(dirname(absolutePath));
	if (!parent.isDirectory() || parent.isSymbolicLink() || (parent.mode & 0o077) !== 0) {
		throw new SpreadDeliveryError("database_directory_not_private");
	}
	try {
		const existing = lstatSync(absolutePath);
		if (!existing.isFile() || existing.isSymbolicLink()) throw new SpreadDeliveryError("database_path_not_regular");
	} catch (error) {
		if (error?.code !== "ENOENT") throw error;
	}
	return absolutePath;
}

function initializeSchema(database) {
	database.exec("PRAGMA busy_timeout = 5000; PRAGMA journal_mode = WAL; PRAGMA synchronous = FULL; PRAGMA foreign_keys = ON;");
	database.exec(`
		CREATE TABLE IF NOT EXISTS spread_delivery_meta (
			singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
			version INTEGER NOT NULL
		);
		CREATE TABLE IF NOT EXISTS spread_delivery_owner (
			singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
			owner_token TEXT,
			owner_pid INTEGER,
			acquired_at_ms INTEGER
		);
		CREATE TABLE IF NOT EXISTS spread_deliveries (
			delivery_id TEXT PRIMARY KEY,
			alert_key TEXT NOT NULL,
			match_fingerprint TEXT NOT NULL,
			match_type TEXT NOT NULL CHECK(match_type IN ('link', 'forward', 'text')),
			window_start_ms INTEGER NOT NULL,
			window_end_ms INTEGER NOT NULL,
			payload_json TEXT NOT NULL,
			payload_hash TEXT NOT NULL,
			state TEXT NOT NULL CHECK(state IN ('queued', 'claimed', 'sending', 'delivered', 'quarantined')),
			operation TEXT NOT NULL CHECK(operation IN ('send', 'edit')),
			receipt_json TEXT,
			receipt_verified_at_ms INTEGER,
			claim_token TEXT,
			claim_owner TEXT,
			attempts INTEGER NOT NULL DEFAULT 0,
			quarantine_reason TEXT,
			created_at_ms INTEGER NOT NULL,
			updated_at_ms INTEGER NOT NULL
		);
		CREATE INDEX IF NOT EXISTS spread_deliveries_queue_idx ON spread_deliveries(state, created_at_ms);
		CREATE TABLE IF NOT EXISTS spread_delivery_events (
			alert_key TEXT PRIMARY KEY,
			delivery_id TEXT NOT NULL REFERENCES spread_deliveries(delivery_id),
			payload_hash TEXT NOT NULL,
			created_at_ms INTEGER NOT NULL
		);
		CREATE INDEX IF NOT EXISTS spread_delivery_events_delivery_idx ON spread_delivery_events(delivery_id);
		CREATE TABLE IF NOT EXISTS spread_delivery_members (
			delivery_id TEXT NOT NULL REFERENCES spread_deliveries(delivery_id),
			message_key TEXT NOT NULL,
			chat_key TEXT NOT NULL,
			PRIMARY KEY(delivery_id, message_key)
		);
		INSERT OR IGNORE INTO spread_delivery_owner(singleton, owner_token, owner_pid, acquired_at_ms)
		VALUES (1, NULL, NULL, NULL);
	`);
	const metadata = database.prepare("SELECT version FROM spread_delivery_meta WHERE singleton = 1").get();
	if (metadata && metadata.version !== SCHEMA_VERSION) throw new SpreadDeliveryError("schema_version_mismatch");
	if (!metadata) {
		database.prepare("INSERT INTO spread_delivery_meta(singleton, version) VALUES (1, ?)").run(SCHEMA_VERSION);
	}
}

function cloneReceipt(receipt) {
	return receipt ? { ...receipt } : null;
}

function decodeDelivery(row) {
	if (!row) return null;
	return {
		deliveryId: row.delivery_id,
		alertKey: row.alert_key,
		matchFingerprint: row.match_fingerprint,
		matchType: row.match_type,
		windowStartMs: row.window_start_ms,
		windowEndMs: row.window_end_ms,
		payload: JSON.parse(row.payload_json),
		state: row.state,
		operation: row.operation,
		receipt: row.receipt_json ? JSON.parse(row.receipt_json) : null,
		receiptVerifiedAtMs: row.receipt_verified_at_ms,
		attempts: row.attempts,
		quarantineReason: row.quarantine_reason,
		createdAtMs: row.created_at_ms,
		updatedAtMs: row.updated_at_ms,
	};
}

/**
 * A private local outbox for spread alerts. No default transport exists: all
 * side effects cross the injected owner-private provider, and receipts must be
 * explicitly verified before a row can become delivered. A claim is never
 * reclaimed; interrupted or ambiguous attempts are quarantined instead.
 */
export class SpreadDeliveryLedger {
	#database;
	#ownerToken;
	#ownerRecipient;
	#provider;
	#closed = false;
	#activeDeliveries = 0;

	constructor(databasePath, options) {
		if (!options || typeof options !== "object") throw new TypeError("delivery options are required");
		const ownerRecipient = requireString(options.ownerPrivateRecipient, "ownerPrivateRecipient");
		if (typeof options.isOwnerPrivateRecipient !== "function" || options.isOwnerPrivateRecipient(ownerRecipient) !== true) {
			throw new SpreadDeliveryError("owner_private_route_not_verified");
		}
		const provider = options.provider;
		if (!provider || typeof provider.send !== "function" || typeof provider.edit !== "function" ||
			typeof provider.verifyReceipt !== "function") {
			throw new TypeError("provider must inject send, edit, and verifyReceipt functions");
		}
		const path = secureDatabasePath(databasePath);
		this.#database = new DatabaseSync(path);
		this.#ownerRecipient = ownerRecipient;
		this.#provider = provider;
		this.#ownerToken = randomUUID();
		try {
			chmodSync(path, 0o600);
			initializeSchema(this.#database);
			this.#acquireWriterLease();
		} catch (error) {
			this.#database.close();
			throw error;
		}
	}

	#transaction(callback) {
		this.#database.exec("BEGIN IMMEDIATE");
		try {
			const result = callback();
			this.#database.exec("COMMIT");
			return result;
		} catch (error) {
			this.#database.exec("ROLLBACK");
			throw error;
		}
	}

	#assertOpen() {
		if (this.#closed) throw new SpreadDeliveryError("ledger_closed");
	}

	#assertLease() {
		this.#assertOpen();
		const owner = this.#database.prepare("SELECT owner_token FROM spread_delivery_owner WHERE singleton = 1").get();
		if (owner?.owner_token !== this.#ownerToken) throw new SpreadDeliveryError("writer_lease_lost");
	}

	#acquireWriterLease() {
		this.#transaction(() => {
			const owner = this.#database.prepare("SELECT owner_token, owner_pid FROM spread_delivery_owner WHERE singleton = 1").get();
			if (owner?.owner_token && processIsAlive(owner.owner_pid)) {
				throw new SpreadDeliveryError("writer_already_active");
			}
			if (owner?.owner_token) {
				this.#database.prepare(`
					UPDATE spread_deliveries
					SET state = 'quarantined', quarantine_reason = 'writer_crashed_during_attempt',
						claim_token = NULL, claim_owner = NULL, updated_at_ms = ?
					WHERE state IN ('claimed', 'sending')
				`).run(Date.now());
			}
			this.#database.prepare(`
				UPDATE spread_deliveries
				SET state = 'quarantined', quarantine_reason = 'orphaned_attempt_without_writer',
					claim_token = NULL, claim_owner = NULL, updated_at_ms = ?
				WHERE state IN ('claimed', 'sending')
			`).run(Date.now());
			this.#database.prepare(`
				UPDATE spread_delivery_owner SET owner_token = ?, owner_pid = ?, acquired_at_ms = ?
				WHERE singleton = 1
			`).run(this.#ownerToken, process.pid, Date.now());
		});
	}

	queueAlert(input) {
		this.#assertLease();
		const alert = safeAlert(input);
		const payload = buildPayload(alert);
		const payloadJson = JSON.stringify(payload);
		const payloadHash = hash(payloadJson);
		const members = memberRows(alert);
		const now = Date.now();
		return this.#transaction(() => {
			this.#assertLease();
			const existingEvent = this.#database.prepare(`
				SELECT e.payload_hash AS event_payload_hash, d.* FROM spread_delivery_events e
				JOIN spread_deliveries d USING (delivery_id) WHERE e.alert_key = ?
			`).get(alert.alertKey);
			if (existingEvent?.event_payload_hash === payloadHash) {
				return { outcome: "duplicate", delivery: decodeDelivery(existingEvent) };
			}

			let delivery = existingEvent ?? null;
			if (!delivery) {
				const candidates = this.#database.prepare(`
					SELECT * FROM spread_deliveries
					WHERE window_start_ms <= ? AND window_end_ms >= ?
					ORDER BY created_at_ms, delivery_id
				`).all(alert.windowEndMs, alert.windowStartMs);
				const incomingKeys = new Set(members.map((item) => item.messageKey));
				const incomingChats = new Set(members.map((item) => item.chatKey));
				const matches = [];
				for (const candidate of candidates) {
					const persistedMembers = this.#database.prepare(`
						SELECT message_key, chat_key FROM spread_delivery_members WHERE delivery_id = ?
					`).all(candidate.delivery_id);
					const sharedMessages = persistedMembers.filter((item) => incomingKeys.has(item.message_key));
					const sharedChats = new Set(sharedMessages.filter((item) => incomingChats.has(item.chat_key)).map((item) => item.chat_key));
					const ratio = sharedMessages.length / Math.max(1, Math.min(persistedMembers.length, members.length));
					const exactContentOverlap = candidate.match_fingerprint === alert.matchFingerprint && sharedMessages.length > 0;
					const enoughEvidence = sharedChats.size >= CONTINUITY_MIN_SHARED_MESSAGES && ratio >= CONTINUITY_MIN_SHARED_RATIO;
					if (exactContentOverlap || enoughEvidence) matches.push(candidate);
				}
				if (matches.length === 1) delivery = matches[0];
				if (matches.length > 1) {
					const deliveryId = randomUUID();
					this.#database.prepare(`
						INSERT INTO spread_deliveries (
							delivery_id, alert_key, match_fingerprint, match_type, window_start_ms, window_end_ms,
							payload_json, payload_hash, state, operation, quarantine_reason, created_at_ms, updated_at_ms
						) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'quarantined', 'send', 'ambiguous_cluster_continuity', ?, ?)
					`).run(deliveryId, alert.alertKey, alert.matchFingerprint, alert.matchType, alert.windowStartMs,
						alert.windowEndMs, payloadJson, payloadHash, now, now);
					this.#recordEvent(alert.alertKey, deliveryId, payloadHash, now);
					this.#recordMembers(deliveryId, members);
					return { outcome: "quarantined", delivery: this.#getDelivery(deliveryId) };
				}
			}

			if (!delivery) {
				const deliveryId = randomUUID();
				this.#database.prepare(`
					INSERT INTO spread_deliveries (
						delivery_id, alert_key, match_fingerprint, match_type, window_start_ms, window_end_ms,
						payload_json, payload_hash, state, operation, created_at_ms, updated_at_ms
					) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'send', ?, ?)
				`).run(deliveryId, alert.alertKey, alert.matchFingerprint, alert.matchType, alert.windowStartMs,
					alert.windowEndMs, payloadJson, payloadHash, now, now);
				delivery = this.#getDeliveryRow(deliveryId);
				this.#recordEvent(alert.alertKey, deliveryId, payloadHash, now);
				this.#recordMembers(deliveryId, members);
				return { outcome: "queued", delivery: decodeDelivery(delivery) };
			}

			if (delivery.state === "quarantined") {
				this.#recordEvent(alert.alertKey, delivery.delivery_id, payloadHash, now);
				return { outcome: "quarantined", delivery: decodeDelivery(delivery) };
			}
			if (delivery.state === "claimed" || delivery.state === "sending") {
				this.#database.prepare(`
					UPDATE spread_deliveries SET state = 'quarantined',
						quarantine_reason = 'cluster_changed_during_delivery', claim_token = NULL,
						claim_owner = NULL, updated_at_ms = ? WHERE delivery_id = ?
				`).run(now, delivery.delivery_id);
				this.#recordEvent(alert.alertKey, delivery.delivery_id, payloadHash, now);
				return { outcome: "quarantined", delivery: this.#getDelivery(delivery.delivery_id) };
			}

			const operation = delivery.receipt_json ? "edit" : "send";
			const state = delivery.state === "delivered" ? "queued" : delivery.state;
			this.#database.prepare(`
				UPDATE spread_deliveries SET alert_key = ?, match_fingerprint = ?, match_type = ?,
					window_start_ms = ?, window_end_ms = ?, payload_json = ?, payload_hash = ?,
					state = ?, operation = ?, quarantine_reason = NULL, updated_at_ms = ?
				WHERE delivery_id = ?
			`).run(alert.alertKey, alert.matchFingerprint, alert.matchType, alert.windowStartMs, alert.windowEndMs,
				payloadJson, payloadHash, state, operation, now, delivery.delivery_id);
			this.#recordEvent(alert.alertKey, delivery.delivery_id, payloadHash, now);
			this.#recordMembers(delivery.delivery_id, members);
			return { outcome: state === "queued" ? operation === "edit" ? "edit_queued" : "queued" : "updated", delivery: this.#getDelivery(delivery.delivery_id) };
		});
	}

	#recordEvent(alertKey, deliveryId, payloadHash, now) {
		this.#database.prepare(`
			INSERT INTO spread_delivery_events(alert_key, delivery_id, payload_hash, created_at_ms)
			VALUES (?, ?, ?, ?)
			ON CONFLICT(alert_key) DO UPDATE SET delivery_id = excluded.delivery_id, payload_hash = excluded.payload_hash
		`).run(alertKey, deliveryId, payloadHash, now);
	}

	#recordMembers(deliveryId, members) {
		const insert = this.#database.prepare(`
			INSERT OR IGNORE INTO spread_delivery_members(delivery_id, message_key, chat_key) VALUES (?, ?, ?)
		`);
		for (const member of members) insert.run(deliveryId, member.messageKey, member.chatKey);
	}

	#getDeliveryRow(deliveryId) {
		return this.#database.prepare("SELECT * FROM spread_deliveries WHERE delivery_id = ?").get(deliveryId);
	}

	#getDelivery(deliveryId) {
		return decodeDelivery(this.#getDeliveryRow(deliveryId));
	}

	claimNext() {
		this.#assertLease();
		return this.#transaction(() => {
			this.#assertLease();
			const row = this.#database.prepare(`
				SELECT * FROM spread_deliveries WHERE state = 'queued'
				ORDER BY created_at_ms, delivery_id LIMIT 1
			`).get();
			if (!row) return null;
			const claimToken = randomUUID();
			const now = Date.now();
			const update = this.#database.prepare(`
				UPDATE spread_deliveries SET state = 'claimed', claim_token = ?, claim_owner = ?, updated_at_ms = ?
				WHERE delivery_id = ? AND state = 'queued'
			`).run(claimToken, this.#ownerToken, now, row.delivery_id);
			if (update.changes !== 1) return null;
			return {
				deliveryId: row.delivery_id,
				claimToken,
				alertKey: row.alert_key,
				operation: row.operation,
				payload: JSON.parse(row.payload_json),
				receipt: row.receipt_json ? JSON.parse(row.receipt_json) : null,
			};
		});
	}

	async deliverClaim(claim) {
		this.#assertLease();
		if (!claim || typeof claim !== "object" || typeof claim.claimToken !== "string") {
			throw new TypeError("a ledger claim is required");
		}
		const attempt = this.#transaction(() => {
			this.#assertLease();
			const row = this.#database.prepare(`
				SELECT * FROM spread_deliveries
				WHERE delivery_id = ? AND state = 'claimed' AND claim_token = ? AND claim_owner = ?
			`).get(claim.deliveryId, claim.claimToken, this.#ownerToken);
			if (!row) return null;
			this.#database.prepare(`
				UPDATE spread_deliveries SET state = 'sending', attempts = attempts + 1, updated_at_ms = ?
				WHERE delivery_id = ? AND state = 'claimed' AND claim_token = ?
			`).run(Date.now(), row.delivery_id, claim.claimToken);
			return {
				row,
				payload: JSON.parse(row.payload_json),
				receipt: row.receipt_json ? JSON.parse(row.receipt_json) : null,
				operation: row.operation,
			};
		});
		if (!attempt) return { outcome: "claim_lost", delivery: this.#getDelivery(claim.deliveryId) };
		this.#activeDeliveries += 1;
		try {
			const request = {
				recipient: this.#ownerRecipient,
				idempotencyKey: attempt.row.alert_key,
				payload: attempt.payload,
			};
			const receipt = attempt.operation === "send"
				? await this.#provider.send(request)
				: await this.#provider.edit({ ...request, receipt: cloneReceipt(attempt.receipt) });
			if (!receipt || typeof receipt !== "object" || Array.isArray(receipt) ||
				typeof receipt.messageId !== "string" || receipt.messageId.trim().length === 0 ||
				receipt.recipient !== this.#ownerRecipient) {
				return this.#quarantineAttempt(claim, "invalid_provider_receipt");
			}
			if (attempt.operation === "edit" && receipt.messageId !== attempt.receipt?.messageId) {
				return this.#quarantineAttempt(claim, "edit_receipt_target_mismatch");
			}
			let verified = false;
			try {
				verified = await this.#provider.verifyReceipt({
					operation: attempt.operation,
					recipient: this.#ownerRecipient,
					idempotencyKey: attempt.row.alert_key,
					payload: attempt.payload,
					receipt: { ...receipt, messageId: receipt.messageId.trim() },
				});
			} catch {
				return this.#quarantineAttempt(claim, "receipt_verification_ambiguous");
			}
			if (verified !== true) return this.#quarantineAttempt(claim, "receipt_not_verified");
			const storedReceipt = { messageId: receipt.messageId.trim(), recipient: this.#ownerRecipient };
			const result = this.#transaction(() => {
				this.#assertLease();
				const update = this.#database.prepare(`
					UPDATE spread_deliveries SET state = 'delivered', receipt_json = ?, receipt_verified_at_ms = ?,
						claim_token = NULL, claim_owner = NULL, quarantine_reason = NULL, updated_at_ms = ?
					WHERE delivery_id = ? AND state = 'sending' AND claim_token = ? AND claim_owner = ?
				`).run(JSON.stringify(storedReceipt), Date.now(), Date.now(), claim.deliveryId, claim.claimToken, this.#ownerToken);
				return update.changes === 1;
			});
			if (!result) return { outcome: "quarantined", delivery: this.#getDelivery(claim.deliveryId) };
			return { outcome: "delivered", delivery: this.#getDelivery(claim.deliveryId) };
		} catch {
			return this.#quarantineAttempt(claim, "provider_acknowledgement_ambiguous");
		} finally {
			this.#activeDeliveries -= 1;
		}
	}

	#quarantineAttempt(claim, reason) {
		this.#transaction(() => {
			this.#assertLease();
			this.#database.prepare(`
				UPDATE spread_deliveries SET state = 'quarantined', quarantine_reason = ?,
					claim_token = NULL, claim_owner = NULL, updated_at_ms = ?
				WHERE delivery_id = ? AND state = 'sending' AND claim_token = ? AND claim_owner = ?
			`).run(reason, Date.now(), claim.deliveryId, claim.claimToken, this.#ownerToken);
		});
		return { outcome: "quarantined", delivery: this.#getDelivery(claim.deliveryId) };
	}

	get(deliveryId) {
		this.#assertLease();
		return this.#getDelivery(requireString(deliveryId, "deliveryId"));
	}

	getByAlertKey(alertKey) {
		this.#assertLease();
		const row = this.#database.prepare(`
			SELECT d.* FROM spread_delivery_events e JOIN spread_deliveries d USING (delivery_id)
			WHERE e.alert_key = ?
		`).get(requireString(alertKey, "alertKey"));
		return decodeDelivery(row);
	}

	close() {
		if (this.#closed) return;
		if (this.#activeDeliveries > 0) throw new SpreadDeliveryError("delivery_attempt_still_active");
		try {
			this.#transaction(() => {
				const now = Date.now();
				this.#database.prepare(`
					UPDATE spread_deliveries SET state = 'quarantined',
						quarantine_reason = 'writer_closed_with_unresolved_attempt',
						claim_token = NULL, claim_owner = NULL, updated_at_ms = ?
					WHERE claim_owner = ? AND state IN ('claimed', 'sending')
				`).run(now, this.#ownerToken);
				this.#database.prepare(`
					UPDATE spread_delivery_owner SET owner_token = NULL, owner_pid = NULL, acquired_at_ms = NULL
					WHERE singleton = 1 AND owner_token = ?
				`).run(this.#ownerToken);
			});
		} finally {
			this.#closed = true;
			this.#database.close();
		}
	}
}

/** Open the owner-private, durable spread delivery ledger. */
export function openSpreadDeliveryLedger(databasePath, options) {
	return new SpreadDeliveryLedger(databasePath, options);
}
