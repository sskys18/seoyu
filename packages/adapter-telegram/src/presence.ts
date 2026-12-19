import type { ChatMessagePayload, ChatProgressPayload, OriginRef } from "@gajae-gateway/protocol";
import type { TelegramBotApi } from "./main";

type Route = { chatId: string; messageThreadId?: number };
const received = "접수 완료 · 응답 대기 중";
const uncertain = "응답 상태 확인 불가 · 잠시 후 확인 필요";

class Ticket {
	id: number | undefined;
	stopped = false;
	checked = false;
	delivering = false;
	pending = Promise.resolve();
	last = Date.now();
	readonly timer: ReturnType<typeof setInterval>;
	readonly delay: ReturnType<typeof setTimeout>;

	constructor(
		readonly bot: Pick<TelegramBotApi, "call">,
		readonly route: Route,
		readonly question: number,
		readonly forget: () => void,
	) {
		this.typing();
		this.timer = setInterval(() => {
			if (Date.now() - this.last > 90_000) this.finish(uncertain);
			else this.typing();
		}, 4_000);
		this.delay = setTimeout(() => this.status(received), 10_000);
	}

	target() {
		return { chat_id: this.route.chatId, message_thread_id: this.route.messageThreadId };
	}

	typing() {
		void this.bot.call("sendChatAction", { ...this.target(), action: "typing" }, undefined, 3_000).catch(() => {});
	}

	status(text: string) {
		this.pending = this.pending
			.then(async () => {
				if (this.stopped) return;
				if (this.id === undefined) {
					const sent = await this.bot.call<{ message_id: number }>(
						"sendMessage",
						{
							...this.target(),
							reply_parameters: { message_id: this.question },
							text,
							disable_notification: true,
						},
						undefined,
						5_000,
					);
					this.id = sent.message_id;
				} else await this.edit(text);
			})
			.catch(() => {});
	}

	edit(text: string) {
		return this.bot.call(
			"editMessageText",
			{ chat_id: this.route.chatId, message_id: this.id, text },
			undefined,
			5_000,
		);
	}

	stop() {
		this.stopped = true;
		clearTimeout(this.delay);
		clearInterval(this.timer);
		this.forget();
	}

	finish(reason?: string) {
		if (this.stopped) return;
		this.stop();
		void this.pending
			.then(async () => {
				if (this.id !== undefined) {
					if (reason) await this.edit(reason);
					else await this.remove();
				} else if (reason) {
					await this.bot.call(
						"sendMessage",
						{
							...this.target(),
							reply_parameters: { message_id: this.question },
							text: reason,
							disable_notification: true,
						},
						undefined,
						5_000,
					);
				}
			})
			.catch(() => {});
	}

	remove() {
		return this.bot
			.call("deleteMessage", { chat_id: this.route.chatId, message_id: this.id }, undefined, 3_000)
			.catch(() => {});
	}
}

export class TelegramPresence {
	readonly turns = new Map<string, Ticket>();

	constructor(
		readonly bot: Pick<TelegramBotApi, "call">,
		readonly allowed: () => Promise<string[]>,
	) {}

	async begin(origin: OriginRef, sender: string, route: Route | undefined, question: number) {
		if (
			origin.platform !== "telegram" ||
			origin.kind !== "dm" ||
			!route ||
			route.chatId !== sender ||
			origin.peerId !== sender
		)
			return;
		if (!(await this.allowed().catch(() => [] as string[])).includes(sender)) return;
		let key = "";
		const ticket = new Ticket(this.bot, route, question, () => this.turns.delete(key));
		return {
			accepted: (turn: string | null) => {
				if (!turn || ticket.stopped) {
					ticket.finish();
					return;
				}
				key = JSON.stringify([origin.conversationId, turn]);
				this.turns.set(key, ticket);
			},
			failed: () => ticket.finish("게이트웨이 접수 확인 실패 · 처리 여부 미확인"),
		};
	}

	find(event: ChatProgressPayload | ChatMessagePayload) {
		if (event.origin.platform !== "telegram" || event.origin.kind !== "dm") return;
		return this.turns.get(JSON.stringify([event.origin.conversationId, event.turnId]));
	}

	tick(event: ChatProgressPayload) {
		const ticket = this.find(event);
		if (!ticket || ticket.stopped) return;
		ticket.last = Date.now();
		if (event.final) {
			clearInterval(ticket.timer);
			clearTimeout(ticket.delay);
			// A terminal delivery can be enqueued just after the final heartbeat.
			setTimeout(() => {
				if (!ticket.delivering) ticket.finish();
			}, 10_000).unref();
		} else if (!ticket.checked && event.toolCalls > 0 && event.elapsedMs >= 30_000) {
			ticket.checked = true;
			ticket.status("도구 실행 확인 · 답변 준비 중");
		}
	}

	delivery(message: ChatMessagePayload) {
		const ticket = this.find(message);
		if (!ticket || ticket.stopped) return;
		ticket.delivering = true;
		return {
			question: ticket.question,
			sent: () => ticket.finish(),
			failed: () => {
				clearInterval(ticket.timer);
				clearTimeout(ticket.delay);
				ticket.status("답변 전송 미확인 · 전송 상태 확인 필요");
				setTimeout(() => ticket.stop(), 30 * 60 * 1_000).unref();
			},
		};
	}
}
