import { createHash, randomUUID } from "node:crypto";
import { link, open, readFile, unlink } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { pathToFileURL } from "node:url";

import { detectSpreads, messageIdentity } from "./spread.mjs";

const URL_PATTERN = /https?:\/\/[^\s<>]+|www\.[^\s<>]+/giu;
const TRACKING_PARAMETER = /^(utm_.+|fbclid|gclid|mc_cid|mc_eid)$/iu;
const SENSITIVE_QUERY_PARAMETER = /(?:^|[^a-z0-9])(?:access.?token|token|secret|password|passwd|auth|authorization|signature|credential|api.?key|private.?key|session)(?:$|[^a-z0-9])/iu;
const CHAT_IDENTIFIER_QUERY_PARAMETER = /(?:^|[^a-z0-9])(?:chat|message|msg)[_.-]?id(?:$|[^a-z0-9])/iu;
const MAX_TITLE_LENGTH = 256;
const MAX_URL_LENGTH = 4096;
const MAX_SUMMARY_LENGTH = 10000;

function isRecord(value) {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

function compareText(left, right) {
	return left < right ? -1 : left > right ? 1 : 0;
}

function timestampMs(value) {
	if (typeof value === "number" && Number.isFinite(value)) {
		return Math.abs(value) < 1e12 ? value * 1000 : value;
	}
	if (typeof value !== "string" || value.trim().length === 0) return null;
	const trimmed = value.trim();
	if (/^-?\d+(?:\.\d+)?$/u.test(trimmed)) {
		const numeric = Number(trimmed);
		if (Number.isFinite(numeric)) return Math.abs(numeric) < 1e12 ? numeric * 1000 : numeric;
	}
	const parsed = Date.parse(trimmed);
	return Number.isFinite(parsed) ? parsed : null;
}

function revisionMs(message) {
	const createdAtMs = timestampMs(message.timestamp ?? message.date);
	if (createdAtMs === null) return null;
	return timestampMs(message.editDate ?? message.editedAt) ?? createdAtMs;
}

function latestMessages(messages) {
	const latest = new Map();
	for (const message of messages) {
		const identity = messageIdentity(message);
		const revision = revisionMs(message);
		if (!identity || revision === null) continue;
		const stableRecord = JSON.stringify(message);
		const previous = latest.get(identity);
		if (!previous || revision > previous.revision ||
			(revision === previous.revision && stableRecord > previous.stableRecord)) {
			latest.set(identity, { message, revision, stableRecord });
		}
	}
	return latest;
}

function escapedRegExp(value) {
	return value.replace(/[.*+?^${}()|[\]\\]/gu, "\\$&");
}

function idText(value) {
	if (typeof value !== "string" && typeof value !== "number" && typeof value !== "bigint") return "";
	return String(value).trim();
}

function redactEvidenceIds(text, records) {
	const identifiers = new Set();
	for (const { evidence } of records) {
		identifiers.add(idText(evidence.chatId));
		identifiers.add(idText(evidence.messageId));
	}
	let result = text;
	for (const identifier of [...identifiers].filter(Boolean).sort((left, right) =>
		right.length - left.length || compareText(left, right))) {
		const matcher = new RegExp(
			`(^|[^\\p{L}\\p{N}_])${escapedRegExp(identifier)}(?=$|[^\\p{L}\\p{N}_])`,
			"giu",
		);
		result = result.replace(matcher, "$1");
	}
	return result.replace(/\s+/gu, " ").trim();
}

function cleanMessageText(message, records) {
	const text = typeof message.text === "string" ? message.text.normalize("NFKC") : "";
	return redactEvidenceIds(text.replace(new RegExp(URL_PATTERN.source, URL_PATTERN.flags), " "), records);
}

function messageLinks(message, records) {
	const values = [];
	if (typeof message.link === "string") values.push(message.link);
	if (Array.isArray(message.links)) {
		for (const item of message.links) {
			if (typeof item === "string") values.push(item);
			else if (isRecord(item) && typeof item.url === "string") values.push(item.url);
		}
	}
	if (Array.isArray(message.entities)) {
		for (const entity of message.entities) {
			if (isRecord(entity) && typeof entity.url === "string") values.push(entity.url);
		}
	}
	const text = typeof message.text === "string" ? message.text : "";
	for (const match of text.matchAll(URL_PATTERN)) values.push(match[0]);
	return [...new Set(values.map((value) => safeUrl(redactEvidenceIds(value, records))).filter(Boolean))]
		.sort(compareText);
}

function safeUrl(value) {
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
		.filter(([name]) =>
			!TRACKING_PARAMETER.test(name) &&
			!SENSITIVE_QUERY_PARAMETER.test(name) &&
			!CHAT_IDENTIFIER_QUERY_PARAMETER.test(name))
		.sort(([leftName, leftValue], [rightName, rightValue]) =>
			compareText(leftName, rightName) || compareText(leftValue, rightValue));
	url.search = "";
	for (const [name, value] of parameters) url.searchParams.append(name, value);
	if (url.pathname.length > 1) url.pathname = url.pathname.replace(/\/+$/u, "");
	const safeValue = url.toString();
	return safeValue.length <= MAX_URL_LENGTH ? safeValue : null;
}

function commonLink(records) {
	if (records.length === 0) return "";
	let candidates = new Set(messageLinks(records[0].message, records));
	for (const record of records.slice(1)) {
		const links = new Set(messageLinks(record.message, records));
		candidates = new Set([...candidates].filter((candidate) => links.has(candidate)));
	}
	return [...candidates].sort(compareText)[0] ?? "";
}

function publishedAt(alert) {
	const date = new Date(alert.windowStartMs);
	return Number.isNaN(date.valueOf()) ? "" : date.toISOString();
}

function itemForAlert(alert, latest) {
	const records = alert.evidence.map((evidence) => {
		const identity = JSON.stringify([evidence.chatId, evidence.messageId]);
		const record = latest.get(identity);
		return record ? { evidence, message: record.message } : null;
	});
	if (records.some((record) => record === null)) return null;

	const cleanedTexts = records
		.map(({ message }) => cleanMessageText(message, records))
		.filter(Boolean)
		.sort((left, right) => right.length - left.length || compareText(left, right));
	const summary = cleanedTexts[0] ?? "";
	const url = commonLink(records);
	const title = (summary.slice(0, MAX_TITLE_LENGTH) || (url ? "Shared link" : "Repeated message"));
	const time = publishedAt(alert);
	const id = createHash("sha256")
		.update(JSON.stringify(["tg-spread-feed-v1", alert.matchType, time, url, title]))
		.digest("hex");
	const item = { id: `spread-v1-${id}`, title };
	if (url) item.url = url;
	if (summary) item.summary = summary.slice(0, MAX_SUMMARY_LENGTH);
	if (time) item.published_at = time;
	return item;
}

/** Build a digest-compatible local feed without exporting message provenance. */
export function buildDigestFeed(messages, options = {}) {
	const latest = latestMessages(messages);
	const items = detectSpreads(messages, options)
		.map((alert) => itemForAlert(alert, latest))
		.filter(Boolean);
	return { items };
}

function inputPayload(raw) {
	if (Array.isArray(raw)) return { messages: raw, options: {} };
	if (!isRecord(raw) || !Array.isArray(raw.messages)) {
		throw new TypeError("input JSON must be an array or contain a messages array");
	}
	if (raw.options !== undefined && !isRecord(raw.options)) {
		throw new TypeError("input options must be an object");
	}
	return { messages: raw.messages, options: raw.options ?? {} };
}

async function writePrivateFeed(outputPath, feed) {
	const temporaryPath = resolve(dirname(outputPath), `.tg-digest-feed-${randomUUID()}.tmp`);
	let handle;
	try {
		handle = await open(temporaryPath, "wx", 0o600);
		await handle.writeFile(`${JSON.stringify(feed, null, 2)}\n`, "utf8");
		await handle.sync();
		await handle.close();
		handle = null;
		await link(temporaryPath, outputPath);
	} finally {
		if (handle) await handle.close().catch(() => {});
		await unlink(temporaryPath).catch((error) => {
			if (error.code !== "ENOENT") throw error;
		});
	}
}

/** Read an explicit local input path and create a new owner-private feed file. */
export async function exportDigestFeed(inputPath, outputPath) {
	if (typeof inputPath !== "string" || !inputPath.trim()) throw new TypeError("input path is required");
	if (typeof outputPath !== "string" || !outputPath.trim()) throw new TypeError("output path is required");
	const inputFile = resolve(inputPath);
	const outputFile = resolve(outputPath);
	if (inputFile === outputFile) throw new TypeError("input and output paths must differ");
	const raw = JSON.parse(await readFile(inputFile, "utf8"));
	const { messages, options } = inputPayload(raw);
	const feed = buildDigestFeed(messages, options);
	await writePrivateFeed(outputFile, feed);
	return { itemCount: feed.items.length };
}

async function runCli() {
	const [inputPath, outputPath, ...extra] = process.argv.slice(2);
	if (!inputPath || !outputPath || extra.length > 0) {
		console.error("usage: node oci/tg/feed.mjs INPUT.json OUTPUT.json");
		process.exitCode = 2;
		return;
	}
	try {
		const result = await exportDigestFeed(inputPath, outputPath);
		console.log(`private digest feed written: items=${result.itemCount}`);
	} catch {
		console.error("digest feed export failed; input contents were not logged");
		process.exitCode = 2;
	}
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
	await runCli();
}
