import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Worker } from "node:worker_threads";
import { DatabaseSync } from "node:sqlite";
import { afterEach, test } from "node:test";
import {
	openTelegramApprovalInbox,
	telegramApprovalCallbackData,
} from "./inbox.mjs";

const OWNER = "424242";
const directories = new Set();
const inboxes = new Set();

function digest(value) {
	return createHash("sha256").update(value).digest("hex");
}

function fixture() {
	const directory = mkdtempSync(join(tmpdir(), "tg-approval-inbox-"));
	directories.add(directory);
	const databasePath = join(directory, "approval.sqlite");
	const inbox = openTelegramApprovalInbox(databasePath, { ownerId: OWNER });
	inboxes.add(inbox);
	return { directory, databasePath, inbox };
}

function approval(inbox, properties = {}) {
	const now = Date.now();
	return inbox.createApproval({
		chatId: OWNER,
		threadId: 7,
		messageId: 91,
		digest: digest("synthetic-job-payload"),
		expiresAtMs: now + 60_000,
		...properties,
	});
}

test("authenticated update binds the sending bot, private owner and topic exactly once", () => {
	const { inbox } = fixture();
	const record = approval(inbox);
	const botId = 8181;
	const message = {
		date: 1700000000, message_id: record.messageId, message_thread_id: record.threadId,
		chat: { id: Number(OWNER), type: "private" }, from: { is_bot: true, id: botId },
	};
	const query = {
		id: "test", from: { id: Number(OWNER), is_bot: false }, message, data: record.callbackData.approve,
	};
	const decide = (patch) => inbox.decideUpdate({ update_id: 123, callback_query: { ...query, ...patch } }, botId);
	for (const patch of [
		{ inline_message_id: "other" }, { from: { id: 1, is_bot: false } },
		{ message: { ...message, date: 0 } },
		{ message: { ...message, from: { is_bot: true, id: 1 } } },
		{ message: { ...message, message_thread_id: 8 } },
		{ message: { ...message, chat: { ...message.chat, type: "group" } } },
	]) assert.equal(decide(patch).outcome, "rejected");
	assert.equal(decide({}).outcome, "decided");
	assert.equal(decide({}).outcome, "rejected");
});

function pressFor(record, properties = {}) {
	return {
		data: record.callbackData.approve,
		fromId: OWNER,
		chatId: OWNER,
		messageId: record.messageId,
		threadId: record.threadId,
		...properties,
	};
}

afterEach(() => {
	for (const inbox of inboxes) inbox.close();
	inboxes.clear();
	for (const directory of directories) rmSync(directory, { recursive: true, force: true });
	directories.clear();
});

test("records one owner-private adapter callback decision bound to message, topic, digest, and expiry", () => {
	const { inbox } = fixture();
	const record = approval(inbox);
	assert.ok(Buffer.byteLength(record.callbackData.approve, "utf8") <= 64);
	assert.ok(Buffer.byteLength(record.callbackData.reject, "utf8") <= 64);
	assert.equal(record.callbackData.approve, telegramApprovalCallbackData(record.digest, "approve"));
	assert.equal(record.callbackData.reject, telegramApprovalCallbackData(record.digest, "reject"));
	const originalNow = Date.now;
	const now = record.createdAtMs + 1;
	let result;
	Date.now = () => now;
	try {
		result = inbox.decide(pressFor(record));
	} finally {
		Date.now = originalNow;
	}
	assert.equal(result.outcome, "decided");
	assert.equal(result.decision, "approved");
	assert.deepEqual(result.approval, {
		digest: record.digest,
		ownerId: OWNER,
		chatId: OWNER,
		threadId: 7,
		messageId: 91,
		expiresAtMs: record.expiresAtMs,
		state: "approved",
		createdAtMs: record.createdAtMs,
		decidedAtMs: now,
	});
	assert.equal(inbox.get(record.digest)?.state, "approved");
	assert.equal(inbox.decide(pressFor(record)).outcome, "rejected");
	assert.throws(() => approval(inbox), /approval_digest_already_used/);
	assert.deepEqual(Object.keys(result).sort(), ["approval", "decision", "outcome"]);
});

test("wrong owner, chat, topic, message, or digest cannot decide or consume an approval", () => {
	const { inbox } = fixture();
	const record = approval(inbox);
	const wrongDigestData = telegramApprovalCallbackData(digest("different-payload"), "approve");
	for (const identity of [
		{ fromId: "424243" },
		{ chatId: "424243" },
		{ threadId: 8 },
		{ threadId: null },
		{ messageId: 92 },
		{ data: wrongDigestData },
		{ fromId: "0424242" },
	]) {
		assert.equal(inbox.decide(pressFor(record, identity)).outcome, "rejected");
		assert.equal(inbox.get(record.digest)?.state, "pending");
	}
	assert.equal(inbox.decide(pressFor(record)).decision, "approved");
	assert.throws(() => approval(inbox, { chatId: "424243" }), /owner_private_chat_mismatch/);
});

test("a direct-message approval binds the absence of a topic", () => {
	const { inbox } = fixture();
	const record = approval(inbox, { threadId: null, messageId: 92, digest: digest("direct-message-payload") });
	assert.equal(inbox.decide(pressFor(record, { threadId: 7 })).outcome, "rejected");
	assert.equal(inbox.decide(pressFor(record)).decision, "approved");
});

test("reject decisions are durable and never submit jobs", () => {
	const { inbox } = fixture();
	const record = approval(inbox);
	const result = inbox.decide({ ...pressFor(record), data: record.callbackData.reject });
	assert.equal(result.outcome, "decided");
	assert.equal(result.decision, "rejected");
	assert.equal(result.approval.state, "rejected");
	assert.equal(inbox.get(record.digest)?.state, "rejected");
	assert.equal(inbox.decide({ ...pressFor(record), data: record.callbackData.approve }).outcome, "rejected");
});

test("malformed callback payloads fail closed without consuming the stored approval", () => {
	const { inbox } = fixture();
	const record = approval(inbox);
	const valid = pressFor(record);
	for (const malformed of [
		null,
		{},
		{ ...valid, data: "approve" },
		{ ...valid, data: `${valid.data}=` },
		{ ...valid, fromId: 424242 },
		{ ...valid, chatId: null },
		{ ...valid, messageId: null },
		{ ...valid, threadId: 0 },
		{ ...valid, unexpected: true },
	]) {
		assert.equal(inbox.decide(malformed).outcome, "rejected");
	}
	assert.equal(inbox.get(record.digest)?.state, "pending");
	assert.equal(inbox.decide(valid).decision, "approved");
});

test("expired callbacks transition once and the exact expiry boundary is closed", () => {
	const { inbox } = fixture();
	const expiresAtMs = Date.now() + 10_000;
	const record = approval(inbox, { expiresAtMs });
	const originalNow = Date.now;
	let result;
	Date.now = () => expiresAtMs;
	try {
		result = inbox.decide(pressFor(record));
	} finally {
		Date.now = originalNow;
	}
	assert.deepEqual(result, {
		outcome: "expired",
		digest: record.digest,
	});
	assert.equal(inbox.get(record.digest)?.state, "expired");
	assert.equal(inbox.decide(pressFor(record)).outcome, "rejected");
});

test("malformed persisted rows cannot produce a decision", () => {
	const { databasePath, inbox } = fixture();
	const record = approval(inbox);
	const raw = new DatabaseSync(databasePath);
	raw.exec("PRAGMA ignore_check_constraints = ON");
	raw.prepare("UPDATE telegram_approvals SET state = 'corrupt' WHERE digest = ?").run(record.digest);
	raw.close();
	assert.equal(inbox.get(record.digest), null);
	assert.equal(inbox.decide(pressFor(record)).outcome, "rejected");
});

test("the same database cannot be reopened under another owner", () => {
	const { databasePath } = fixture();
	assert.throws(
		() => openTelegramApprovalInbox(databasePath, { ownerId: "515151" }),
		/owner_mismatch/,
	);
});

async function concurrentWorkerDecisions(databasePath, press) {
	const source = `
		const { parentPort, workerData } = require("node:worker_threads");
		(async () => {
			const { openTelegramApprovalInbox } = await import(workerData.moduleUrl);
			const inbox = openTelegramApprovalInbox(workerData.databasePath, { ownerId: workerData.ownerId });
			parentPort.postMessage({ type: "ready" });
			await new Promise((resolve) => parentPort.once("message", resolve));
			const result = inbox.decide(workerData.press);
			inbox.close();
			parentPort.postMessage({ type: "result", result });
		})().catch((error) => {
			parentPort.postMessage({ type: "error", message: String(error) });
			process.exitCode = 1;
		});
	`;
	const workers = Array.from({ length: 2 }, () => new Worker(source, {
		eval: true,
		execArgv: [],
		workerData: {
			moduleUrl: new URL("./inbox.mjs", import.meta.url).href,
			databasePath,
			ownerId: OWNER,
			press,
		},
	}));
	let readyCount = 0;
	const exits = Promise.all(workers.map((worker) => new Promise((resolve, reject) => {
		worker.once("error", reject);
		worker.once("exit", (code) => {
			if (code === 0) resolve();
			else reject(new Error(`approval worker exited with status ${code}`));
		});
	})));
	const resultPromises = workers.map((worker) => new Promise((resolve, reject) => {
		let resultReceived = false;
		worker.on("message", (message) => {
			if (message.type === "ready") {
				readyCount += 1;
				if (readyCount === workers.length) workers.forEach((candidate) => candidate.postMessage("decide"));
			} else if (message.type === "result") {
				resultReceived = true;
				resolve(message.result);
			} else if (message.type === "error") {
				reject(new Error(message.message));
			}
		});
		worker.once("exit", (code) => {
			if (code === 0 && !resultReceived) reject(new Error("approval worker exited without a result"));
		});
	}));
	try {
		const [results] = await Promise.all([Promise.all(resultPromises), exits]);
		return results;
	} finally {
		await Promise.all(workers.map((worker) => worker.terminate()));
	}
}

test("concurrent independent connections can commit only one decision", async () => {
	const { databasePath, inbox } = fixture();
	const record = approval(inbox);
	const results = await concurrentWorkerDecisions(databasePath, pressFor(record));
	assert.equal(results.filter((result) => result.outcome === "decided").length, 1);
	assert.equal(results.filter((result) => result.outcome === "rejected").length, 1);
	assert.equal(inbox.get(record.digest)?.state, "approved");
});
