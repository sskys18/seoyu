import { expect, test } from "bun:test";
import { telegramMessageOrigin } from "../src/origin";

test("maps private forum topics into isolated DM conversations", () => {
	expect(
		telegramMessageOrigin({
			chat: { id: 101, type: "private" },
			from: { id: 101 },
			message_thread_id: 42,
			is_topic_message: true,
		}),
	).toEqual({ platform: "telegram", kind: "dm", conversationId: "101.42", peerId: "101" });
});

test("keeps ordinary private chats and group topics on their existing origin shapes", () => {
	expect(telegramMessageOrigin({ chat: { id: 101, type: "private" }, from: { id: 202 } })).toEqual({
		platform: "telegram",
		kind: "dm",
		conversationId: "101",
		peerId: "202",
	});
	expect(
		telegramMessageOrigin({
			chat: { id: -100456, type: "supergroup" },
			from: { id: 202 },
			message_thread_id: 37,
			is_topic_message: true,
		}),
	).toEqual({ platform: "telegram", kind: "topic", conversationId: "-100456.37", parentId: "-100456" });
});

test.each([
	{ chatId: "101", fromId: "202", threadId: 42 },
	{ chatId: "101", fromId: "101", threadId: 0 },
	{ chatId: "101", fromId: "101", threadId: -1 },
	{ chatId: "101", fromId: "101", threadId: Number.MAX_SAFE_INTEGER + 1 },
	{ chatId: "0101", fromId: "0101", threadId: 42 },
] as const)("rejects malformed private topic identity: $chatId/$fromId/$threadId", ({ chatId, fromId, threadId }) => {
	expect(() => {
		telegramMessageOrigin({
			chat: { id: chatId, type: "private" },
			from: { id: fromId },
			message_thread_id: threadId,
			is_topic_message: true,
		});
	}).toThrow("Invalid private Telegram topic");
});
