import { createHash } from "node:crypto";

export const SPREAD_WINDOW_MS = 3 * 60 * 60 * 1000;
export const MIN_SPREAD_CHATS = 5;
export const TEXT_SIMILARITY_THRESHOLD = 0.82;

const STATE_VERSION = 1;
const MIN_TEXT_LENGTH = 24;
const MIN_TEXT_TOKENS = 4;
const DEFAULT_SPAM_SCORE_THRESHOLD = 0.8;
const URL_PATTERN = /https?:\/\/[^\s<>]+|www\.[^\s<>]+/giu;
const TRACKING_PARAMETER = /^(utm_.+|fbclid|gclid|mc_cid|mc_eid)$/i;

function compareText(left, right) {
	return left < right ? -1 : left > right ? 1 : 0;
}

function asId(value) {
	if (typeof value !== "string" && typeof value !== "number" && typeof value !== "bigint") {
		return null;
	}
	const result = String(value).trim();
	return result.length > 0 ? result : null;
}

// Numeric timestamps below 1e12 are treated as Unix seconds; larger values are milliseconds.
function timestampMs(value) {
	if (typeof value === "number" && Number.isFinite(value)) {
		return Math.abs(value) < 1e12 ? value * 1000 : value;
	}
	if (typeof value !== "string" || value.trim().length === 0) return null;
	const trimmed = value.trim();
	if (/^-?\d+(?:\.\d+)?$/.test(trimmed)) {
		const numeric = Number(trimmed);
		if (Number.isFinite(numeric)) return Math.abs(numeric) < 1e12 ? numeric * 1000 : numeric;
	}
	const parsed = Date.parse(trimmed);
	return Number.isFinite(parsed) ? parsed : null;
}

function canonicalizeLink(value) {
	if (typeof value !== "string") return null;
	let candidate = value.trim().replace(/[)\]}>,.!?;:]+$/u, "");
	if (candidate.startsWith("www.")) candidate = `https://${candidate}`;
	let url;
	try {
		url = new URL(candidate);
	} catch {
		return null;
	}
	if ((url.protocol !== "http:" && url.protocol !== "https:") || url.username || url.password) return null;
	url.hash = "";
	const parameters = [...url.searchParams.entries()]
		.filter(([name]) => !TRACKING_PARAMETER.test(name))
		.sort(([leftName, leftValue], [rightName, rightValue]) =>
			compareText(leftName, rightName) || compareText(leftValue, rightValue),
		);
	url.search = "";
	for (const [name, parameterValue] of parameters) url.searchParams.append(name, parameterValue);
	if (url.pathname.length > 1) url.pathname = url.pathname.replace(/\/+$/u, "");
	return url.toString();
}

function linkCandidates(message) {
	const candidates = [];
	if (typeof message.link === "string") candidates.push(message.link);
	if (Array.isArray(message.links)) {
		for (const link of message.links) {
			if (typeof link === "string") candidates.push(link);
			else if (link && typeof link.url === "string") candidates.push(link.url);
		}
	}
	for (const entity of Array.isArray(message.entities) ? message.entities : []) {
		if (entity && typeof entity.url === "string") candidates.push(entity.url);
	}
	const text = typeof message.text === "string" ? message.text : "";
	for (const match of text.matchAll(URL_PATTERN)) candidates.push(match[0]);
	return [...new Set(candidates.map(canonicalizeLink).filter(Boolean))].sort();
}

function forwardOrigin(message) {
	const origin = message.forwardOrigin ?? message.forwardedFrom ?? message.forward;
	if (!origin || typeof origin !== "object") return null;
	const chatId = asId(origin.chatId ?? origin.chat_id ?? origin.chat?.id);
	const messageId = asId(origin.messageId ?? origin.message_id);
	return chatId && messageId ? { chatId, messageId } : null;
}

function normalizeMessage(message) {
	if (!message || typeof message !== "object") return null;
	const chatId = asId(message.chatId);
	const messageId = asId(message.messageId);
	const createdAtMs = timestampMs(message.timestamp ?? message.date);
	if (!chatId || !messageId || createdAtMs === null) return null;
	const editedAtMs = timestampMs(message.editDate ?? message.editedAt);
	const hasSpamScore = message.spamScore !== undefined && message.spamScore !== null;
	const spamScore = hasSpamScore &&
		(typeof message.spamScore === "number" ||
			(typeof message.spamScore === "string" && message.spamScore.trim().length > 0))
		? Number(message.spamScore)
		: null;
	const invalidSpamScore = hasSpamScore &&
		(!Number.isFinite(spamScore) || spamScore < 0 || spamScore > 1);
	return {
		chatId,
		messageId,
		senderId: asId(message.senderId),
		text: typeof message.text === "string" ? message.text : "",
		links: linkCandidates(message),
		forwardOrigin: forwardOrigin(message),
		timestampMs: createdAtMs,
		revisionMs: editedAtMs ?? createdAtMs,
		isOwn: message.isOwn === true || message.outgoing === true,
		isSpam: message.isSpam === true || message.spam === true || invalidSpamScore,
		spamScore: Number.isFinite(spamScore) ? spamScore : 0,
		deleted: message.deleted === true,
	};
}

function recordIdentity(message) {
	return JSON.stringify([message.chatId, message.messageId]);
}

/** Return a stable, opaque identity for a Telegram chat/message pair. */
export function messageIdentity(message) {
	if (!message || typeof message !== "object") return null;
	const chatId = asId(message.chatId);
	const messageId = asId(message.messageId);
	return chatId && messageId ? JSON.stringify([chatId, messageId]) : null;
}

function toIdSet(values) {
	if (values == null) return new Set();
	if (typeof values === "string" || typeof values[Symbol.iterator] !== "function") {
		throw new TypeError("chat and sender filters must be iterable");
	}
	return new Set([...values].map(asId).filter(Boolean));
}

function normalizeOptions(options = {}) {
	const threshold = options.textSimilarityThreshold ?? TEXT_SIMILARITY_THRESHOLD;
	if (!Number.isFinite(threshold) || threshold < 0.5 || threshold > 1) {
		throw new RangeError("textSimilarityThreshold must be between 0.5 and 1");
	}
	const spamThreshold = options.spamScoreThreshold ?? DEFAULT_SPAM_SCORE_THRESHOLD;
	if (!Number.isFinite(spamThreshold) || spamThreshold < 0 || spamThreshold > 1) {
		throw new RangeError("spamScoreThreshold must be between 0 and 1");
	}
	return {
		excludedChats: toIdSet(options.excludedChats),
		priorForwardedTargets: toIdSet(options.priorForwardedTargets),
		ownSenderIds: toIdSet(options.ownSenderIds),
		textSimilarityThreshold: threshold,
		spamScoreThreshold: spamThreshold,
	};
}

function isEligible(message, options) {
	return !message.deleted &&
		!message.isOwn &&
		!options.ownSenderIds.has(message.senderId) &&
		!options.excludedChats.has(message.chatId) &&
		!options.priorForwardedTargets.has(message.chatId) &&
		!message.isSpam &&
		message.spamScore < options.spamScoreThreshold;
}

function normalizedText(message) {
	return message.text
		.normalize("NFKC")
		.replace(new RegExp(URL_PATTERN.source, URL_PATTERN.flags), " ")
		.toLowerCase()
		.match(/[\p{L}\p{N}]+/gu)
		?.join(" ") ?? "";
}

function tokenSet(text) {
	return new Set(text.match(/[\p{L}\p{N}]+/gu) ?? []);
}

function textSimilarity(left, right) {
	if (left.normalized === right.normalized) return 1;
	const smaller = left.tokens.size <= right.tokens.size ? left.tokens : right.tokens;
	const larger = smaller === left.tokens ? right.tokens : left.tokens;
	let intersection = 0;
	for (const token of smaller) if (larger.has(token)) intersection += 1;
	const union = left.tokens.size + right.tokens.size - intersection;
	return union === 0 ? 0 : intersection / union;
}

function digest(value) {
	return createHash("sha256").update(value).digest("hex");
}

function addToGroup(groups, key, type, message, sampleText = "") {
	let group = groups.get(key);
	if (!group) {
		group = { key, type, messages: [], sampleText };
		groups.set(key, group);
	}
	group.messages.push(message);
}

function textGroups(messages, threshold) {
	const candidates = [];
	for (const message of messages) {
		const text = normalizedText(message);
		const tokens = tokenSet(text);
		if (text.length >= MIN_TEXT_LENGTH && tokens.size >= MIN_TEXT_TOKENS) {
			candidates.push({ message, normalized: text, tokens });
		}
	}
	const neighbors = candidates.map(() => new Set());
	for (let left = 0; left < candidates.length; left += 1) {
		for (let right = left + 1; right < candidates.length; right += 1) {
			if (textSimilarity(candidates[left], candidates[right]) >= threshold) {
				neighbors[left].add(right);
				neighbors[right].add(left);
			}
		}
	}
	const remaining = new Set(candidates.map((_, index) => index));
	const groups = [];
	while (remaining.size > 0) {
		let anchorIndex = null;
		let bestNeighborCount = -1;
		for (const index of remaining) {
			let neighborCount = 0;
			for (const neighbor of neighbors[index]) if (remaining.has(neighbor)) neighborCount += 1;
			if (neighborCount > bestNeighborCount) {
				anchorIndex = index;
				bestNeighborCount = neighborCount;
			}
		}
		const componentIndices = [anchorIndex, ...neighbors[anchorIndex].values()]
			.filter((index) => remaining.has(index));
		const component = componentIndices.map((index) => candidates[index]);
		for (const index of componentIndices) remaining.delete(index);
		const variants = [...new Set(component.map((item) => item.normalized))].sort();
		const anchor = candidates[anchorIndex];
		const sampleText = anchor.normalized;
		const key = `text:${digest(JSON.stringify([recordIdentity(anchor.message), sampleText]))}`;
		groups.push({
			key,
			type: "text",
			sampleText,
			sampleTexts: variants,
			messages: component.map((item) => item.message),
		});
	}
	return groups;
}

function buildGroups(messages, threshold) {
	const groups = new Map();
	const textOnly = [];
	for (const message of messages) {
		if (message.forwardOrigin) {
			const { chatId, messageId } = message.forwardOrigin;
			addToGroup(groups, `forward:${JSON.stringify([chatId, messageId])}`, "forward", message);
			continue;
		}
		if (message.links.length > 0) {
			for (const link of message.links) addToGroup(groups, `link:${link}`, "link", message);
			continue;
		}
		textOnly.push(message);
	}
	for (const group of textGroups(textOnly, threshold)) groups.set(group.key, group);
	return [...groups.values()];
}

function publicAlert(group, windowStartMs, evidence) {
	const matchFingerprint = digest(group.key);
	const alertKey = `spread:v1:${digest(`${group.key}\0${windowStartMs}`)}`;
	return {
		alertKey,
		matchType: group.type,
		matchFingerprint,
		windowStartMs,
		windowEndMs: windowStartMs + SPREAD_WINDOW_MS,
		distinctChatCount: evidence.length,
		evidence: evidence.map((message) => ({
			chatId: message.chatId,
			messageId: message.messageId,
			timestampMs: message.timestampMs,
		})),
	};
}

function mergeMessages(existingMessages, batch) {
	const records = new Map(existingMessages.map((message) => [recordIdentity(message), message]));
	for (const item of batch) {
		const message = normalizeMessage(item);
		if (!message) continue;
		const identity = recordIdentity(message);
		const old = records.get(identity);
		if (!old || message.revisionMs > old.revisionMs ||
			(message.revisionMs === old.revisionMs && stableRecord(message) > stableRecord(old))) {
			records.set(identity, message);
		}
	}
	return [...records.values()].sort((left, right) =>
		compareText(recordIdentity(left), recordIdentity(right)),
	);
}

function buildCandidates(messages, options) {
	const eligible = messages.filter((message) => isEligible(message, options));
	const groups = buildGroups(eligible, options.textSimilarityThreshold);
	const candidates = [];
	for (const group of groups) {
		const sorted = [...group.messages].sort((left, right) =>
			left.timestampMs - right.timestampMs || compareText(recordIdentity(left), recordIdentity(right)),
		);
		let nextAllowedStart = Number.NEGATIVE_INFINITY;
		for (let startIndex = 0; startIndex < sorted.length; startIndex += 1) {
			const start = sorted[startIndex].timestampMs;
			if (start <= nextAllowedStart) continue;
			const byChat = new Map();
			for (let index = startIndex; index < sorted.length; index += 1) {
				const message = sorted[index];
				if (message.timestampMs > start + SPREAD_WINDOW_MS) break;
				if (!byChat.has(message.chatId)) byChat.set(message.chatId, message);
			}
			if (byChat.size < MIN_SPREAD_CHATS) continue;
			const evidence = [...byChat.values()].sort((left, right) =>
				left.timestampMs - right.timestampMs || compareText(left.chatId, right.chatId),
			);
			candidates.push({
				alert: publicAlert(group, start, evidence),
				sampleText: group.sampleText,
				sampleTexts: group.sampleTexts ?? [],
			});
			nextAllowedStart = start + SPREAD_WINDOW_MS;
		}
	}
	return candidates.sort((left, right) =>
		left.alert.windowStartMs - right.alert.windowStartMs ||
		compareText(left.alert.matchFingerprint, right.alert.matchFingerprint),
	);
}

/**
 * Detect five-chat spread windows in a snapshot without changing the input.
 * Message records use chatId/messageId/timestamp plus optional editDate, text,
 * links, forwardOrigin, senderId, isOwn/outgoing, isSpam, and spamScore.
 * priorForwardedTargets should contain destinations already used for the
 * supplied content, not an unscoped list shared across unrelated content.
 */
export function detectSpreads(messages, options = {}) {
	if (!Array.isArray(messages)) throw new TypeError("messages must be an array");
	const normalizedOptions = normalizeOptions(options);
	const normalizedMessages = mergeMessages([], messages);
	return buildCandidates(normalizedMessages, normalizedOptions).map(({ alert }) => alert);
}

/** Create JSON-serializable state for resumable, idempotent batch ingestion. */
export function createSpreadState() {
	return { version: STATE_VERSION, messages: [], pendingAlerts: [], alertWindows: [] };
}

function validateState(state) {
	if (state == null) return createSpreadState();
	if (
		state.version !== STATE_VERSION ||
		!Array.isArray(state.messages) ||
		!Array.isArray(state.pendingAlerts) ||
		!Array.isArray(state.alertWindows)
	) {
		throw new TypeError("invalid spread state");
	}
	return state;
}

function stableRecord(message) {
	return JSON.stringify(message);
}

function textSamplesMatch(leftSamples, rightSamples, threshold) {
	return leftSamples.some((left) => rightSamples.some((right) =>
		textSimilarity(
			{ normalized: left, tokens: tokenSet(left) },
			{ normalized: right, tokens: tokenSet(right) },
		) >= threshold,
	));
}

function sameMatch(candidate, existing, threshold) {
	if (candidate.alert.matchFingerprint === existing.matchFingerprint) return true;
	if (candidate.alert.matchType !== "text" || existing.matchType !== "text") return false;
	const candidateSamples = candidate.sampleTexts?.length ? candidate.sampleTexts : [candidate.sampleText];
	const existingSamples = existing.sampleTexts?.length ? existing.sampleTexts : [existing.sampleText];
	return candidateSamples.every(Boolean) && existingSamples.every(Boolean) &&
		textSamplesMatch(candidateSamples, existingSamples, threshold);
}

function overlapsKnownWindow(candidate, windows, threshold) {
	return windows.some((existing) =>
		sameMatch(candidate, existing, threshold) &&
		candidate.alert.windowStartMs <= existing.windowEndMs &&
		candidate.alert.windowEndMs >= existing.windowStartMs,
	);
}

function hasCurrentCandidate(window, candidates, threshold) {
	return candidates.some((candidate) =>
		sameMatch(candidate, window, threshold) &&
		candidate.alert.windowStartMs <= window.windowEndMs &&
		candidate.alert.windowEndMs >= window.windowStartMs,
	);
}

/**
 * Merge a batch into persisted state and queue new alerts without performing I/O.
 * Persist the returned state before delivery; retry pendingAlerts by alertKey,
 * then acknowledge only after the delivery system has durably accepted the key.
 */
export function ingestSpreadMessages(state, batch, options = {}) {
	if (!Array.isArray(batch)) throw new TypeError("batch must be an array");
	const previous = validateState(state);
	const normalizedOptions = normalizeOptions(options);
	const storedMessages = mergeMessages(previous.messages.map(cloneMessage), batch);
	const alertWindows = previous.alertWindows.map(cloneWindow);
	const pendingAlerts = new Map(previous.pendingAlerts.map((alert) => [alert.alertKey, cloneAlert(alert)]));
	const candidates = buildCandidates(storedMessages, normalizedOptions);
	for (const alertKey of pendingAlerts.keys()) {
		const window = alertWindows.find((item) => item.alertKey === alertKey);
		if (!window || !hasCurrentCandidate(window, candidates, normalizedOptions.textSimilarityThreshold)) {
			pendingAlerts.delete(alertKey);
			for (let index = alertWindows.length - 1; index >= 0; index -= 1) {
				if (alertWindows[index].alertKey === alertKey) alertWindows.splice(index, 1);
			}
		}
	}
	const newAlerts = [];
	for (const candidate of candidates) {
		if (overlapsKnownWindow(candidate, alertWindows, normalizedOptions.textSimilarityThreshold)) continue;
		const alert = candidate.alert;
		const window = {
			alertKey: alert.alertKey,
			matchType: alert.matchType,
			matchFingerprint: alert.matchFingerprint,
			windowStartMs: alert.windowStartMs,
			windowEndMs: alert.windowEndMs,
			sampleText: candidate.sampleText,
			sampleTexts: [...candidate.sampleTexts],
		};
		alertWindows.push(window);
		pendingAlerts.set(alert.alertKey, alert);
		newAlerts.push(alert);
	}
	const nextState = {
		version: STATE_VERSION,
		messages: storedMessages,
		pendingAlerts: [...pendingAlerts.values()].sort((left, right) =>
			left.windowStartMs - right.windowStartMs || compareText(left.alertKey, right.alertKey),
		),
		alertWindows: alertWindows.sort((left, right) =>
			left.windowStartMs - right.windowStartMs || compareText(left.alertKey, right.alertKey),
		),
	};
	return {
		state: nextState,
		newAlerts: newAlerts.map(cloneAlert),
		pendingAlerts: nextState.pendingAlerts.map(cloneAlert),
	};
}

function cloneMessage(message) {
	return {
		...message,
		links: [...message.links],
		forwardOrigin: message.forwardOrigin ? { ...message.forwardOrigin } : null,
	};
}

function cloneAlert(alert) {
	return { ...alert, evidence: alert.evidence.map((evidence) => ({ ...evidence })) };
}

function cloneWindow(window) {
	return { ...window, sampleTexts: [...(window.sampleTexts ?? [])] };
}

/** Remove a durably delivered alert from the outbox; safe to repeat. */
export function acknowledgeSpreadAlert(state, alertKey) {
	const previous = validateState(state);
	return {
		version: STATE_VERSION,
		messages: previous.messages.map(cloneMessage),
		pendingAlerts: previous.pendingAlerts.filter((alert) => alert.alertKey !== alertKey).map(cloneAlert),
		alertWindows: previous.alertWindows.map(cloneWindow),
	};
}
