import assert from "node:assert/strict";
import test from "node:test";
import { ProviderWriteError } from "./lib.mjs";
import {
	DEFAULT_SHORT_MAX_SECONDS,
	YOUTUBE_READONLY_SCOPE,
	YOUTUBE_WRITE_SCOPE,
	YouTubeApiError,
	YouTubeWriteError,
	createYouTubeProvider,
	parseYouTubeDuration,
} from "./provider.mjs";

const channelId = "synthetic-channel";

function jsonResponse(value, status = 200, headers = {}) {
	return new Response(JSON.stringify(value), {
		status,
		headers: { "content-type": "application/json", ...headers },
	});
}

function createFixtureProvider(fetchFixture, options = {}) {
	const scopes = [];
	const requests = [];
	const provider = createYouTubeProvider({
		getAccessToken: async ({ scope, operation }) => {
			scopes.push({ scope, operation });
			return "synthetic-bearer-token";
		},
		fetchImpl: async (input, init) => {
			const url = new URL(input);
			requests.push({ url, init });
			return fetchFixture(url, init);
		},
		...options,
	});
	return { provider, scopes, requests };
}

test("duration parser handles ISO 8601 values and rejects malformed or unsafe durations", () => {
	assert.equal(DEFAULT_SHORT_MAX_SECONDS, 180);
	assert.equal(parseYouTubeDuration("PT0S"), 0);
	assert.equal(parseYouTubeDuration("PT3M"), 180);
	assert.equal(parseYouTubeDuration("PT3M1S"), 181);
	assert.equal(parseYouTubeDuration("P1DT1H2M3S"), 90_123);
	assert.equal(parseYouTubeDuration("PT"), null);
	assert.equal(parseYouTubeDuration("P1M"), null);
	assert.equal(parseYouTubeDuration("PT1.5S"), null);
	assert.equal(parseYouTubeDuration("P999999999999999999999D"), null);
});

test("subscription and upload playlist pagination is complete, deduplicated, and short-aware", async () => {
	const calls = [];
	const { provider, requests, scopes } = createFixtureProvider(async (url, init) => {
		calls.push({ path: url.pathname, params: url.searchParams, method: init.method });
		if (url.pathname.endsWith("/subscriptions")) {
			if (!url.searchParams.has("pageToken")) {
				return jsonResponse({
					items: [
						{ id: "subscription-b", snippet: { resourceId: { channelId: "channel-zeta" } } },
						{ id: "subscription-c", snippet: { resourceId: { channelId: "channel-zeta" } } },
					],
					nextPageToken: "subscription-page-two",
				});
			}
			assert.equal(url.searchParams.get("pageToken"), "subscription-page-two");
			return jsonResponse({
				items: [
					{ id: "subscription-a", snippet: { resourceId: { channelId: "channel-alpha" } } },
					{ id: "subscription-d", snippet: { resourceId: { channelId: "channel-zeta" } } },
				],
			});
		}
		if (url.pathname.endsWith("/channels")) {
			assert.equal(url.searchParams.get("id"), channelId);
			return jsonResponse({
				items: [{ id: channelId, contentDetails: { relatedPlaylists: { uploads: "uploads-list" } } }],
			});
		}
		if (url.pathname.endsWith("/playlistItems")) {
			if (!url.searchParams.has("pageToken")) {
				return jsonResponse({
					items: [
						{ contentDetails: { videoId: "video-long" } },
						{ contentDetails: { videoId: "video-short" } },
					],
					nextPageToken: "playlist-page-two",
				});
			}
			return jsonResponse({
				items: [
					{ contentDetails: { videoId: "video-long" } },
					{ snippet: { resourceId: { videoId: "video-medium" } } },
				],
			});
		}
		if (url.pathname.endsWith("/videos")) {
			assert.equal(url.searchParams.get("part"), "contentDetails,snippet");
			return jsonResponse({
				items: [
					{ id: "video-short", contentDetails: { duration: "PT3M" }, snippet: { title: "short" } },
					{ id: "video-long", contentDetails: { duration: "PT3M1S" }, snippet: { title: "long", publishedAt: "2026-01-01T00:00:00Z" } },
					{ id: "video-medium", contentDetails: { duration: "PT1H" }, snippet: { title: "medium" } },
				],
			});
		}
		throw new Error("unexpected fixture URL");
	});

	assert.deepEqual(await provider.listSubscriptions(), ["channel-alpha", "channel-zeta"]);
	const uploads = await provider.listChannelUploads(channelId);
	assert.deepEqual(uploads.map(({ id, durationSeconds, kind }) => [id, durationSeconds, kind]), [
		["video-long", 181, "long-form"],
		["video-short", 180, "short-form"],
		["video-medium", 3_600, "long-form"],
	]);
	assert.equal(uploads[0].publishedAt, "2026-01-01T00:00:00Z");
	assert.deepEqual((await provider.listLongFormVideos(channelId)).map(({ id }) => id), ["video-long", "video-medium"]);
	assert.ok(calls.filter(({ path }) => path.endsWith("/subscriptions")).length >= 2);
	assert.ok(calls.some(({ path, params }) => path.endsWith("/playlistItems") && params.has("pageToken")));
	assert.ok(requests.every(({ url }) => url.origin === "https://www.googleapis.com" && !url.search.includes("token")));
	assert.ok(requests.every(({ init }) => init.redirect === "error" && init.headers.authorization === "Bearer synthetic-bearer-token"));
	assert.ok(scopes.every(({ scope, operation }) => scope === YOUTUBE_READONLY_SCOPE && operation === "read"));
});

test("write methods use injected write-scoped bearer credentials and YouTube subscription resources", async () => {
	const { provider, requests, scopes } = createFixtureProvider(async (url, init) => {
		if (init.method === "POST") {
			assert.equal(url.pathname.endsWith("/subscriptions"), true);
			assert.deepEqual(JSON.parse(init.body), {
				snippet: { resourceId: { kind: "youtube#channel", channelId } },
			});
			return jsonResponse({ id: "created-subscription" });
		}
		if (url.pathname.endsWith("/subscriptions") && init.method === "GET") {
			return jsonResponse({
				items: [{ id: "provider-subscription-resource", snippet: { resourceId: { channelId } } }],
			});
		}
		if (init.method === "DELETE") {
			assert.equal(url.searchParams.get("id"), "provider-subscription-resource");
			return new Response(null, { status: 204 });
		}
		throw new Error("unexpected fixture request");
	});
	await provider.subscribe(channelId, { idempotencyKey: "ignored-by-YouTube-API" });
	await provider.unsubscribe(channelId);
	assert.deepEqual(scopes.map(({ scope, operation }) => [scope, operation]), [
		[YOUTUBE_WRITE_SCOPE, "write"],
		[YOUTUBE_READONLY_SCOPE, "read"],
		[YOUTUBE_WRITE_SCOPE, "write"],
	]);
	assert.deepEqual(requests.map(({ init }) => init.method), ["POST", "GET", "DELETE"]);
	assert.ok(requests.every(({ url }) => url.origin === "https://www.googleapis.com" && !url.search.includes("synthetic-bearer-token")));
});

test("quota rejections are retryable without implying a completed write", async () => {
	const body = {
		error: {
			code: 403,
			errors: [{ reason: "quotaExceeded" }],
		},
	};
	const { provider } = createFixtureProvider(async () => jsonResponse(body, 403, { "retry-after": "60" }));
	await assert.rejects(provider.subscribe(channelId), (error) => {
		assert.ok(error instanceof ProviderWriteError);
		assert.ok(error instanceof YouTubeWriteError);
		assert.equal(error.outcome, "rejected");
		assert.equal(error.quota, true);
		assert.equal(error.reason, "quotaExceeded");
		assert.equal(error.retryAfterMs, 60_000);
		assert.equal(error.message.includes("synthetic-bearer-token"), false);
		return true;
	});

	const readProvider = createFixtureProvider(async () => jsonResponse(body, 403))["provider"];
	await assert.rejects(readProvider.listSubscriptions(), (error) => {
		assert.ok(error instanceof YouTubeApiError);
		assert.equal(error.quota, true);
		assert.equal(error.retryable, true);
		return true;
	});
});

test("transport failures and server errors quarantine writes, while invalid tokens never send", async () => {
	const ambiguous = createFixtureProvider(async () => {
		throw new Error("synthetic transport diagnostic must not escape");
	});
	await assert.rejects(ambiguous.provider.subscribe(channelId), (error) => {
		assert.ok(error instanceof YouTubeWriteError);
		assert.equal(error.outcome, "uncertain");
		assert.equal(error.message.includes("synthetic transport diagnostic"), false);
		assert.equal(error.message.includes("synthetic-bearer-token"), false);
		return true;
	});

	const timeout = createFixtureProvider(async () => jsonResponse({ error: { errors: [{ reason: "requestTimeout" }] } }, 408));
	await assert.rejects(timeout.provider.subscribe(channelId), (error) => {
		assert.equal(error.outcome, "uncertain");
		assert.equal(error.status, 408);
		return true;
	});

	const serverError = createFixtureProvider(async () => jsonResponse({ error: { errors: [{ reason: "backendError" }] } }, 500));
	await assert.rejects(serverError.provider.subscribe(channelId), (error) => {
		assert.equal(error.outcome, "uncertain");
		assert.equal(error.status, 500);
		return true;
	});

	let sent = false;
	const missingToken = createYouTubeProvider({
		getAccessToken: async () => "not a valid bearer token",
		fetchImpl: async () => {
			sent = true;
			return jsonResponse({});
		},
	});
	await assert.rejects(missingToken.subscribe(channelId), (error) => {
		assert.equal(error.outcome, "rejected");
		assert.equal(error.reason, "invalid_token");
		return true;
	});
	assert.equal(sent, false);
});

test("unsubscribe is idempotent when no matching remote subscription exists", async () => {
	const { provider, requests } = createFixtureProvider(async () => jsonResponse({ items: [] }));
	await provider.unsubscribe(channelId);
	assert.equal(requests.length, 1);
	assert.equal(requests[0].init.method, "GET");
});
