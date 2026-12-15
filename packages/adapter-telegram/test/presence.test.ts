import { expect, test } from "bun:test";
import { settleTelegramDelivery, type TelegramBotApi } from "../src/main";
import { TelegramPresence } from "../src/presence";
import type { TelegramAdapterState } from "../src/state";

const origin = { platform: "telegram", kind: "dm", conversationId: "10.42", peerId: "10" } as const;
const route = { chatId: "10", messageThreadId: 42 };
const reply = {
	origin,
	turnId: "turn-one",
	role: "assistant",
	text: "Answer",
	final: true,
	deliveryId: "delivery-one",
} as const;

function setup() {
	const calls: { method: string; args: Record<string, unknown> }[] = [];
	const bot = {
		async call(method: string, args: Record<string, unknown>) {
			calls.push({ method, args });
			return { message_id: 123 };
		},
	} as unknown as TelegramBotApi;
	return { calls, presence: new TelegramPresence(bot, async () => ["10"]) };
}

test("typing precedes admission, fast replies remove no status, and declined turns stop", async () => {
	const { calls, presence } = setup();
	expect(await presence.begin(origin, "11", route, 77)).toBeUndefined();
	expect(await presence.begin({ ...origin, peerId: "11" }, "11", { chatId: "11" }, 77)).toBeUndefined();
	expect(calls).toHaveLength(0);
	const ticket = await presence.begin(origin, "10", route, 77);
	expect(calls[0]).toEqual({
		method: "sendChatAction",
		args: { chat_id: "10", message_thread_id: 42, action: "typing" },
	});
	ticket?.accepted("turn-one");
	const fast = presence.delivery(reply);
	expect(fast?.question).toBe(77);
	fast?.sent();
	(await presence.begin(origin, "10", route, 77))?.accepted(null);
	expect(presence.turns.size).toBe(0);
	expect(calls.map((call) => call.method)).toEqual(["sendChatAction", "sendChatAction"]);
});

test("silent status replies to the original topic message and delivery cleans it only after success", async () => {
	const { calls, presence } = setup();
	(await presence.begin(origin, "10", route, 77))?.accepted("turn-one");
	await Bun.sleep(10_200);
	expect(calls.filter((call) => call.method === "sendChatAction").length).toBeGreaterThanOrEqual(3);
	expect(calls.filter((call) => call.method === "sendMessage")).toHaveLength(1);
	expect(calls.at(-1)?.args).toMatchObject({
		message_thread_id: 42,
		reply_parameters: { message_id: 77 },
		disable_notification: true,
	});
	expect(presence.delivery({ ...reply, turnId: "other-turn" })).toBeUndefined();
	const tick = { origin, turnId: "turn-one", elapsedMs: 31_000, toolCalls: 1, outputTokens: 0 };
	presence.tick(tick);
	await Bun.sleep(1);
	presence.tick({ ...tick, final: true });
	expect(calls.find((call) => call.method === "sendMessage")?.args.reply_parameters).toEqual({ message_id: 77 });

	const state = { routeFor: () => route } as unknown as TelegramAdapterState;
	const gateway = { request: async <T>() => undefined as T };
	await settleTelegramDelivery(
		gateway,
		{ sendMessage: async () => Promise.reject(new Error("network")) },
		state,
		reply,
		{ presence },
	);
	await Bun.sleep(1);
	expect(calls.some((call) => call.method === "deleteMessage")).toBe(false);
	expect(presence.turns.size).toBe(1);

	const targets: unknown[] = [];
	await settleTelegramDelivery(
		gateway,
		{
			sendMessage: async (...args) => {
				targets.push(args);
			},
		},
		state,
		{ ...reply, redelivered: true },
		{ presence },
	);
	await Bun.sleep(1);
	expect(targets).toEqual([["10", "Answer", 42, "HTML", 77]]);
	expect(calls.at(-1)).toEqual({ method: "deleteMessage", args: { chat_id: "10", message_id: 123 } });
	expect(presence.turns.size).toBe(0);
}, 20_000);
