import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { buildDigestFeed, exportDigestFeed } from "./feed.mjs";

const BASE = 2_000_000_000_000;
const directories = new Set();

function spreadMessages(count = 5) {
	return Array.from({ length: count }, (_, index) => ({
		chatId: `synthetic-chat-${index + 1}`,
		messageId: `synthetic-message-${index + 1}`,
		timestamp: BASE + index,
		text: `Public notice synthetic-message-${index + 1} https://news.example/story?chat_id=synthetic-chat-1&message_id=synthetic-message-1&access_token=private-secret&fbclid=tracking&utm_source=private-feed`,
		chatTitle: "private-chat-name",
		sourceName: "private-source-name",
	}));
}

async function fixture() {
	const directory = await mkdtemp(join(tmpdir(), "tg-feed-test-"));
	directories.add(directory);
	return directory;
}

test.afterEach(async () => {
	await Promise.all([...directories].map((directory) => rm(directory, { recursive: true, force: true })));
	directories.clear();
});

test("exports grouped eligible items using the digest feed story schema without provenance", () => {
	const feed = buildDigestFeed(spreadMessages());
	assert.equal(feed.items.length, 1);
	const [item] = feed.items;
	assert.deepEqual(Object.keys(item).sort(), ["id", "published_at", "summary", "title", "url"]);
	assert.match(item.id, /^spread-v1-[a-f0-9]{64}$/u);
	assert.equal(item.title, "Public notice");
	assert.equal(item.summary, "Public notice");
	assert.equal(item.url, "https://news.example/story");
	assert.equal(item.published_at, new Date(BASE).toISOString());
	const serialized = JSON.stringify(feed);
	for (const secret of [
		"synthetic-chat-1",
		"synthetic-message-1",
		"private-chat-name",
		"private-source-name",
		"private-secret",
		"chat_id",
		"message_id",
		"fbclid",
		"utm_source",
	]) {
		assert.equal(serialized.includes(secret), false);
	}
	assert.equal("sources" in item, false);
});

test("does not export a group that fails eligibility or distinct-chat count", () => {
	assert.deepEqual(buildDigestFeed(spreadMessages(4)), { items: [] });
	const ineligible = spreadMessages().map((message, index) => ({
		...message,
		isSpam: index === 4,
	}));
	assert.deepEqual(buildDigestFeed(ineligible), { items: [] });
});

test("reads an explicit local input and creates a new owner-private digest feed file", async () => {
	const directory = await fixture();
	const inputPath = join(directory, "synthetic-messages.json");
	const outputPath = join(directory, "private-feed.json");
	await writeFile(inputPath, JSON.stringify({ messages: spreadMessages(), options: {} }), "utf8");

	const result = await exportDigestFeed(inputPath, outputPath);
	assert.deepEqual(result, { itemCount: 1 });
	const feed = JSON.parse(await readFile(outputPath, "utf8"));
	assert.equal(feed.items.length, 1);
	assert.equal((await stat(outputPath)).mode & 0o077, 0);
});

test("refuses to overwrite an existing output and requires explicit paths", async () => {
	const directory = await fixture();
	const inputPath = join(directory, "synthetic-messages.json");
	const outputPath = join(directory, "existing-feed.json");
	await writeFile(inputPath, JSON.stringify(spreadMessages()), "utf8");
	await writeFile(outputPath, "keep-existing-output", "utf8");

	await assert.rejects(exportDigestFeed(inputPath, outputPath));
	assert.equal(await readFile(outputPath, "utf8"), "keep-existing-output");
	await assert.rejects(exportDigestFeed("", outputPath), /input path is required/u);
	await assert.rejects(exportDigestFeed(inputPath, ""), /output path is required/u);
});
