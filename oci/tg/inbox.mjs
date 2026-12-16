import { Buffer } from "node:buffer";
import { createHash } from "node:crypto";
import { chmodSync, lstatSync, mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { DatabaseSync } from "node:sqlite";

const SCHEMA_VERSION = 1;
const DIGEST_PATTERN = /^[a-f0-9]{64}$/;
const TELEGRAM_ID_PATTERN = /^[1-9]\d*$/;
const CALLBACK_PATTERN = /^tgai:v1:(approve|reject):([A-Za-z0-9_-]{43})$/;

export class TelegramApprovalInboxError extends Error {
	constructor(code) {
		super(code);
		this.name = "TelegramApprovalInboxError";
		this.code = code;
	}
}

function isRecord(value) {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

function requireOwnerId(value) {
	if (typeof value !== "string" || !TELEGRAM_ID_PATTERN.test(value)) {
		throw new TypeError("ownerId must be a canonical positive Telegram user id");
	}
	return value;
}

function requireDigest(value) {
	if (typeof value !== "string" || !DIGEST_PATTERN.test(value)) {
		throw new TypeError("digest must be a lowercase SHA-256 hex digest");
	}
	return value;
}

function requirePositiveInteger(value, field) {
	if (!Number.isSafeInteger(value) || value <= 0) {
		throw new TypeError(`${field} must be a positive safe integer`);
	}
	return value;
}

function requireTopicId(value) {
	if (value !== null && (!Number.isSafeInteger(value) || value <= 0)) {
		throw new TypeError("threadId must be null or a positive safe integer");
	}
	return value;
}

function secureDatabasePath(databasePath) {
	if (typeof databasePath !== "string" || databasePath.trim().length === 0 || databasePath === ":memory:") {
		throw new TypeError("a durable SQLite database path is required");
	}
	const absolutePath = resolve(databasePath);
	mkdirSync(dirname(absolutePath), { recursive: true, mode: 0o700 });
	const parent = lstatSync(dirname(absolutePath));
	if (!parent.isDirectory() || parent.isSymbolicLink() || (parent.mode & 0o077) !== 0) {
		throw new TelegramApprovalInboxError("database_directory_not_private");
	}
	try {
		const existing = lstatSync(absolutePath);
		if (!existing.isFile() || existing.isSymbolicLink()) {
			throw new TelegramApprovalInboxError("database_path_not_regular");
		}
	} catch (error) {
		if (error?.code !== "ENOENT") throw error;
	}
	return absolutePath;
}

function verifyColumns(database, table, expected) {
	const columns = database.prepare(`PRAGMA table_info(${table})`).all();
	if (columns.length !== expected.length || columns.some((column, index) =>
		column.name !== expected[index][0] || column.type !== expected[index][1] || column.pk !== expected[index][2])) {
		throw new TelegramApprovalInboxError("schema_mismatch");
	}
}

function initializeSchema(database, ownerId) {
	database.exec("PRAGMA busy_timeout = 5000; PRAGMA journal_mode = WAL; PRAGMA synchronous = FULL; PRAGMA foreign_keys = ON;");
	database.exec(`
		CREATE TABLE IF NOT EXISTS telegram_approval_meta (
			singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
			version INTEGER NOT NULL,
			owner_id TEXT NOT NULL
		);
		CREATE TABLE IF NOT EXISTS telegram_approvals (
			digest TEXT PRIMARY KEY CHECK(length(digest) = 64 AND digest NOT GLOB '*[^a-f0-9]*'),
			owner_id TEXT NOT NULL,
			chat_id TEXT NOT NULL,
			thread_id INTEGER,
			message_id INTEGER NOT NULL CHECK(message_id > 0),
			expires_at_ms INTEGER NOT NULL,
			state TEXT NOT NULL CHECK(state IN ('pending', 'approved', 'rejected', 'expired')),
			created_at_ms INTEGER NOT NULL,
			decided_at_ms INTEGER,
			CHECK(chat_id = owner_id),
			CHECK(thread_id IS NULL OR thread_id > 0),
			CHECK(expires_at_ms > created_at_ms),
			CHECK(decided_at_ms IS NULL OR decided_at_ms >= created_at_ms),
			CHECK((state = 'pending' AND decided_at_ms IS NULL) OR
				(state IN ('approved', 'rejected', 'expired') AND decided_at_ms IS NOT NULL))
		);
		CREATE UNIQUE INDEX IF NOT EXISTS telegram_approvals_message_idx
			ON telegram_approvals(owner_id, chat_id, IFNULL(thread_id, 0), message_id);
	`);
	verifyColumns(database, "telegram_approval_meta", [
		["singleton", "INTEGER", 1],
		["version", "INTEGER", 0],
		["owner_id", "TEXT", 0],
	]);
	verifyColumns(database, "telegram_approvals", [
		["digest", "TEXT", 1],
		["owner_id", "TEXT", 0],
		["chat_id", "TEXT", 0],
		["thread_id", "INTEGER", 0],
		["message_id", "INTEGER", 0],
		["expires_at_ms", "INTEGER", 0],
		["state", "TEXT", 0],
		["created_at_ms", "INTEGER", 0],
		["decided_at_ms", "INTEGER", 0],
	]);
	const metadata = database.prepare("SELECT version, owner_id FROM telegram_approval_meta WHERE singleton = 1").get();
	if (metadata && metadata.version !== SCHEMA_VERSION) {
		throw new TelegramApprovalInboxError("schema_version_mismatch");
	}
	if (metadata && metadata.owner_id !== ownerId) {
		throw new TelegramApprovalInboxError("owner_mismatch");
	}
	if (!metadata) {
		const existingApprovals = database.prepare("SELECT COUNT(*) AS count FROM telegram_approvals").get();
		if (existingApprovals?.count !== 0) throw new TelegramApprovalInboxError("schema_mismatch");
		database.prepare("INSERT INTO telegram_approval_meta(singleton, version, owner_id) VALUES (1, ?, ?)")
			.run(SCHEMA_VERSION, ownerId);
	}
}

function decodeApproval(row, ownerId) {
	if (!row || typeof row.digest !== "string" || !DIGEST_PATTERN.test(row.digest) ||
		row.owner_id !== ownerId || row.chat_id !== ownerId ||
		(row.thread_id !== null && (!Number.isSafeInteger(row.thread_id) || row.thread_id <= 0)) ||
		!Number.isSafeInteger(row.message_id) || row.message_id <= 0 ||
		!Number.isSafeInteger(row.expires_at_ms) || row.expires_at_ms <= 0 ||
		!Number.isSafeInteger(row.created_at_ms) || row.created_at_ms <= 0 ||
		row.expires_at_ms <= row.created_at_ms ||
		!['pending', 'approved', 'rejected', 'expired'].includes(row.state) ||
		(row.state === "pending" ? row.decided_at_ms !== null :
			!Number.isSafeInteger(row.decided_at_ms) || row.decided_at_ms < row.created_at_ms ||
			(row.state === "expired" ? row.decided_at_ms < row.expires_at_ms : row.decided_at_ms >= row.expires_at_ms))) {
		return null;
	}
	return {
		digest: row.digest,
		ownerId: row.owner_id,
		chatId: row.chat_id,
		threadId: row.thread_id,
		messageId: row.message_id,
		expiresAtMs: row.expires_at_ms,
		state: row.state,
		createdAtMs: row.created_at_ms,
		decidedAtMs: row.decided_at_ms,
	};
}

/** Return a Telegram callback_data value for one decision and SHA-256 digest. */
export function telegramApprovalCallbackData(digest, decision) {
	const safeDigest = requireDigest(digest);
	if (decision !== "approve" && decision !== "reject") {
		throw new TypeError("decision must be approve or reject");
	}
	const compactDigest = Buffer.from(safeDigest, "hex").toString("base64url");
	return `tgai:v1:${decision}:${compactDigest}`;
}

function parseCallbackData(value) {
	if (typeof value !== "string" || Buffer.byteLength(value, "utf8") > 64) return null;
	const match = CALLBACK_PATTERN.exec(value);
	if (!match) return null;
	const bytes = Buffer.from(match[2], "base64url");
	if (bytes.length !== 32 || bytes.toString("base64url") !== match[2]) return null;
	return {
		decision: match[1] === "approve" ? "approved" : "rejected",
		digest: bytes.toString("hex"),
	};
}

function safeCallbackPress(press, ownerId) {
	try {
		if (!isRecord(press) || Object.getPrototypeOf(press) !== Object.prototype) return null;
		const keys = Object.keys(press).sort();
		if (keys.length !== 5 || keys.join(",") !== "chatId,data,fromId,messageId,threadId") return null;
		if (press.fromId !== ownerId || press.chatId !== ownerId ||
			!Number.isSafeInteger(press.messageId) || press.messageId <= 0 ||
			(press.threadId !== null && (!Number.isSafeInteger(press.threadId) || press.threadId <= 0))) {
			return null;
		}
		const payload = parseCallbackData(press.data);
		return payload ? { ...payload, chatId: press.chatId, messageId: press.messageId, threadId: press.threadId } : null;
	} catch {
		return null;
	}
}

/**
 * Owner-private Telegram approval state only. The configured owner ID must be
 * the direct-message chat ID; callers must pass the adapter's TelegramCallbackPress
 * unchanged. A decision is recorded locally and never submits or starts work.
 */
export class TelegramApprovalInbox {
	#database;
	#ownerId;
	#closed = false;

	constructor(databasePath, options) {
		if (!isRecord(options)) throw new TypeError("approval inbox options are required");
		this.#ownerId = requireOwnerId(options.ownerId);
		const path = secureDatabasePath(databasePath);
		let database;
		try {
			database = new DatabaseSync(path);
			chmodSync(path, 0o600);
			initializeSchema(database, this.#ownerId);
			this.#database = database;
		} catch (error) {
			database?.close();
			throw error;
		}
	}

	#assertOpen() {
		if (this.#closed) throw new TelegramApprovalInboxError("inbox_closed");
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

	#select(digest) {
		return this.#database.prepare("SELECT * FROM telegram_approvals WHERE digest = ?").get(digest);
	}

	/** Bind one SHA-256 payload digest to its exact owner-private message and expiry. */
	createApproval(input) {
		this.#assertOpen();
		if (!isRecord(input)) throw new TypeError("approval input must be an object");
		const digest = requireDigest(input.digest);
		const chatId = requireOwnerId(input.chatId);
		if (chatId !== this.#ownerId) throw new TelegramApprovalInboxError("owner_private_chat_mismatch");
		const threadId = input.threadId === undefined ? null : requireTopicId(input.threadId);
		const messageId = requirePositiveInteger(input.messageId, "messageId");
		const expiresAtMs = requirePositiveInteger(input.expiresAtMs, "expiresAtMs");
		const createdAtMs = Date.now();
		if (expiresAtMs <= createdAtMs) throw new TelegramApprovalInboxError("approval_expiry_not_future");

		const approval = this.#transaction(() => {
			if (this.#select(digest)) throw new TelegramApprovalInboxError("approval_digest_already_used");
			const collision = this.#database.prepare(`
				SELECT digest FROM telegram_approvals
				WHERE owner_id = ? AND chat_id = ? AND IFNULL(thread_id, 0) = IFNULL(?, 0) AND message_id = ?
			`).get(this.#ownerId, chatId, threadId, messageId);
			if (collision) throw new TelegramApprovalInboxError("approval_message_already_bound");
			this.#database.prepare(`
				INSERT INTO telegram_approvals (
					digest, owner_id, chat_id, thread_id, message_id, expires_at_ms,
					state, created_at_ms, decided_at_ms
				) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
			`).run(digest, this.#ownerId, chatId, threadId, messageId, expiresAtMs, createdAtMs);
			return {
				digest,
				ownerId: this.#ownerId,
				chatId,
				threadId,
				messageId,
				expiresAtMs,
				state: "pending",
				createdAtMs,
				decidedAtMs: null,
			};
		});
		return {
			...approval,
			callbackData: {
				approve: telegramApprovalCallbackData(digest, "approve"),
				reject: telegramApprovalCallbackData(digest, "reject"),
			},
		};
	}

	/** Accept parsed Telegram updates only from the authenticated, single ingress. */
	decideUpdate(update, botId) {
		this.#assertOpen();
		const query = update?.callback_query;
		const message = query?.message;
		if (!Number.isSafeInteger(botId) || botId <= 0 ||
			!Number.isSafeInteger(update?.update_id) || update.update_id < 0 ||
			!isRecord(query) || typeof query.id !== "string" || !query.id ||
			"inline_message_id" in query || "game_short_name" in query ||
			query.from?.is_bot !== false || !Number.isSafeInteger(query.from.id) ||
			message?.chat?.type !== "private" || message.chat.id !== query.from.id ||
			message.from?.is_bot !== true || message.from.id !== botId ||
			!Number.isSafeInteger(message.date) || message.date <= 0) {
			return { outcome: "rejected" };
		}
		return this.decide({
			fromId: String(query.from.id),
			chatId: String(message.chat.id),
			messageId: message.message_id,
			threadId: message.message_thread_id ?? null,
			data: query.data,
		});
	}

	/**
	 * Atomically decide one pending approval from an adapter callback press.
	 * Malformed, mismatched, expired, or replayed presses fail closed.
	 */
	decide(press) {
		this.#assertOpen();
		const callback = safeCallbackPress(press, this.#ownerId);
		if (!callback) return { outcome: "rejected" };

		return this.#transaction(() => {
			const nowMs = Date.now();
			const row = this.#select(callback.digest);
			const approval = decodeApproval(row, this.#ownerId);
			if (!approval || approval.chatId !== callback.chatId || approval.threadId !== callback.threadId ||
				approval.messageId !== callback.messageId || approval.state !== "pending" || approval.createdAtMs > nowMs) {
				return { outcome: "rejected" };
			}
			if (approval.expiresAtMs <= nowMs) {
				const expired = this.#database.prepare(`
					UPDATE telegram_approvals SET state = 'expired', decided_at_ms = ?
					WHERE digest = ? AND owner_id = ? AND chat_id = ? AND thread_id IS ? AND message_id = ?
						AND state = 'pending' AND expires_at_ms <= ?
				`).run(nowMs, callback.digest, this.#ownerId, callback.chatId, callback.threadId, callback.messageId, nowMs);
				return expired.changes === 1 ? { outcome: "expired", digest: callback.digest } : { outcome: "rejected" };
			}
			const updated = this.#database.prepare(`
				UPDATE telegram_approvals SET state = ?, decided_at_ms = ?
				WHERE digest = ? AND owner_id = ? AND chat_id = ? AND thread_id IS ? AND message_id = ?
					AND state = 'pending' AND expires_at_ms > ?
			`).run(callback.decision, nowMs, callback.digest, this.#ownerId, callback.chatId,
				callback.threadId, callback.messageId, nowMs);
			if (updated.changes !== 1) return { outcome: "rejected" };
			return {
				outcome: "decided",
				decision: callback.decision,
				approval: { ...approval, state: callback.decision, decidedAtMs: nowMs },
			};
		});
	}

	get(digest) {
		this.#assertOpen();
		const row = this.#select(requireDigest(digest));
		return decodeApproval(row, this.#ownerId);
	}

	close() {
		if (this.#closed) return;
		this.#closed = true;
		this.#database.close();
	}
}

/** Open an owner-private, durable Telegram callback approval inbox. */
export function openTelegramApprovalInbox(databasePath, options) {
	return new TelegramApprovalInbox(databasePath, options);
}
