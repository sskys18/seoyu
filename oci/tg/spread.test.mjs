import assert from "node:assert/strict";
import test from "node:test";

import {
	acknowledgeSpreadAlert,
	createSpreadState,
	detectSpreads,
	ingestSpreadMessages,
	MIN_SPREAD_CHATS,
	SPREAD_WINDOW_MS,
} from "./spread.mjs";

const BASE = 2_000_000_000_000;

function message(chatId, messageId, timestamp, properties = {}) {
	return { chatId, messageId, timestamp, ...properties };
}

function linkWave(count = MIN_SPREAD_CHATS, timestamp = BASE, link = "https://news.example/story") {
	return Array.from({ length: count }, (_, index) =>
		message(`chat-${index + 1}`, `message-${index + 1}`, timestamp + index, { text: `Read this update ${link}` }),
	);
}

test("requires five distinct eligible chats and counts each chat once", () => {
	const fourChats = linkWave(4);
	assert.deepEqual(detectSpreads([...fourChats, message("chat-1", "duplicate", BASE + 5, { link: "https://news.example/story" })]), []);
	const alerts = detectSpreads(linkWave());
	assert.equal(alerts.length, 1);
	assert.equal(alerts[0].distinctChatCount, 5);
	assert.equal(alerts[0].evidence.length, 5);
});

test("uses an inclusive three-hour window and separates posts beyond it", () => {
	const inWindow = linkWave(MIN_SPREAD_CHATS, BASE).map((item, index) => ({
		...item,
		timestamp: index === 4 ? BASE + SPREAD_WINDOW_MS : item.timestamp,
	}));
	assert.equal(detectSpreads(inWindow).length, 1);
	const outsideWindow = linkWave(MIN_SPREAD_CHATS, BASE).map((item, index) => ({
		...item,
		timestamp: index === 4 ? BASE + SPREAD_WINDOW_MS + 1 : item.timestamp,
	}));
	assert.deepEqual(detectSpreads(outsideWindow), []);
});

test("canonicalizes identical links with tracking parameters and fragments", () => {
	const messages = linkWave().map((item, index) => ({
		...item,
		text: `Read this update https://news.example/story/?utm_source=feed&b=2&a=1#part${index}`,
	}));
	assert.equal(detectSpreads(messages).length, 1);
});

test("groups copies of the same forwarded post regardless of message text", () => {
	const messages = Array.from({ length: MIN_SPREAD_CHATS }, (_, index) =>
		message(`chat-${index + 1}`, `copy-${index + 1}`, BASE + index, {
			text: `Forwarded copy number ${index}`,
			forwardOrigin: { chatId: "source-chat", messageId: "source-post" },
		}),
	);
	const alerts = detectSpreads(messages);
	assert.equal(alerts.length, 1);
	assert.equal(alerts[0].matchType, "forward");
});

test("groups near-identical text while ignoring a single changed token", () => {
	const originals = [
		"Important public notice about the community meeting scheduled for next Thursday evening",
		"Important public notice about the community meeting scheduled for next Friday evening",
		"Important public notice about the community meeting scheduled for next Saturday evening",
		"Important public notice about the community meeting scheduled for next Sunday evening",
		"Important public notice about the community meeting scheduled for next Monday evening",
	];
	const messages = originals.map((text, index) => message(`chat-${index + 1}`, `notice-${index + 1}`, BASE + index, { text }));
	const alerts = detectSpreads(messages);
	assert.equal(alerts.length, 1);
	assert.equal(alerts[0].matchType, "text");
});

test("excludes own posts, configured chats, prior targets, and spam", () => {
	const messages = linkWave().map((item, index) => ({
		...item,
		senderId: index === 0 ? "our-sender" : `sender-${index}`,
		isOwn: index === 1,
		isSpam: index === 2,
	}));
	assert.deepEqual(detectSpreads(messages, {
		ownSenderIds: ["our-sender"],
		excludedChats: ["chat-2"],
		priorForwardedTargets: ["chat-4"],
	}), []);
	assert.equal(detectSpreads(linkWave(6), { excludedChats: ["chat-6"] }).length, 1);
});

test("applies spam scores when an upstream classifier marks likely spam", () => {
	const messages = linkWave().map((item, index) => ({
		...item,
		spamScore: index === 0 ? 0.95 : index === 1 ? "invalid" : 0,
	}));
	assert.deepEqual(detectSpreads(messages), []);
});

test("edits replace prior message content and stale revisions cannot roll it back", () => {
	const initial = linkWave(4);
	initial.push(message("chat-5", "message-5", BASE + 10, { link: "https://other.example/story" }));
	const first = ingestSpreadMessages(createSpreadState(), initial);
	assert.equal(first.newAlerts.length, 0);
	const edited = message("chat-5", "message-5", BASE + 10, {
		editDate: BASE + 20,
		link: "https://news.example/story",
	});
	const second = ingestSpreadMessages(first.state, [edited]);
	assert.equal(second.newAlerts.length, 1);
	const retried = ingestSpreadMessages(second.state, [initial[4]]);
	assert.equal(retried.newAlerts.length, 0);
	assert.equal(retried.state.pendingAlerts[0].alertKey, second.newAlerts[0].alertKey);
});

test("an edit cancels an undelivered alert when the spread no longer qualifies", () => {
	const first = ingestSpreadMessages(createSpreadState(), linkWave());
	assert.equal(first.pendingAlerts.length, 1);
	const edit = message("chat-5", "message-5", BASE + 4, {
		editDate: BASE + 20,
		link: "https://other.example/story",
	});
	const updated = ingestSpreadMessages(first.state, [edit]);
	assert.equal(updated.newAlerts.length, 0);
	assert.equal(updated.pendingAlerts.length, 0);
	assert.equal(updated.state.alertWindows.length, 0);
});

test("prior forwarded targets do not supply distinct-chat evidence", () => {
	const messages = linkWave();
	assert.deepEqual(detectSpreads(messages, { priorForwardedTargets: ["chat-5"] }), []);
});

test("resumption preserves pending alerts and stable idempotency keys", () => {
	const first = ingestSpreadMessages(createSpreadState(), linkWave());
	assert.equal(first.newAlerts.length, 1);
	const resumedState = JSON.parse(JSON.stringify(first.state));
	const retry = ingestSpreadMessages(resumedState, linkWave());
	assert.equal(retry.newAlerts.length, 0);
	assert.equal(retry.pendingAlerts.length, 1);
	assert.equal(retry.pendingAlerts[0].alertKey, first.newAlerts[0].alertKey);
	assert.deepEqual(acknowledgeSpreadAlert(retry.state, first.newAlerts[0].alertKey).pendingAlerts, []);
	const acknowledged = acknowledgeSpreadAlert(retry.state, first.newAlerts[0].alertKey);
	assert.equal(ingestSpreadMessages(acknowledged, linkWave()).newAlerts.length, 0);
});

test("distinct spread waves beyond three hours receive separate alert keys", () => {
	const messages = [
		...linkWave(MIN_SPREAD_CHATS, BASE),
		...Array.from({ length: MIN_SPREAD_CHATS }, (_, index) =>
			message(`later-chat-${index + 1}`, `later-message-${index + 1}`, BASE + SPREAD_WINDOW_MS + 1 + index, {
				link: "https://news.example/story",
			}),
		),
	];
	const alerts = detectSpreads(messages);
	assert.equal(alerts.length, 2);
	assert.notEqual(alerts[0].alertKey, alerts[1].alertKey);
});

test("invalid records are ignored and caller-owned inputs are not mutated", () => {
	const input = linkWave();
	const before = structuredClone(input);
	const alerts = detectSpreads([...input, { chatId: "missing-time", messageId: "bad", text: "ignored" }]);
	assert.equal(alerts.length, 1);
	assert.deepEqual(input, before);
	assert.throws(() => detectSpreads("not-an-array"), /messages must be an array/);
});
