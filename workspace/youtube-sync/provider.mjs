import { ProviderWriteError } from "./lib.mjs";

export const YOUTUBE_READONLY_SCOPE = "https://www.googleapis.com/auth/youtube.readonly";
export const YOUTUBE_WRITE_SCOPE = "https://www.googleapis.com/auth/youtube";
export const DEFAULT_SHORT_MAX_SECONDS = 180;
export const DEFAULT_YOUTUBE_API_BASE_URL = "https://www.googleapis.com/youtube/v3/";

const DEFAULT_PAGE_SIZE = 50;
const DEFAULT_MAX_PAGES = 1_000;
const MAX_RESPONSE_BYTES = 2 * 1024 * 1024;
const safeIdentifier = /^[^\u0000-\u001f\u007f]{1,256}$/u;

/** A non-write API failure. The response body, token, and request headers are never exposed. */
export class YouTubeApiError extends Error {
	constructor(message, { status = null, reason = "unknown", quota = false, retryable = false, retryAfterMs = null } = {}) {
		super(message);
		this.name = "YouTubeApiError";
		this.status = status;
		this.reason = reason;
		this.quota = quota;
		this.retryable = retryable;
		this.retryAfterMs = retryAfterMs;
	}
}

/** A YouTube write failure understood by reconcileOnce's retry/quarantine policy. */
export class YouTubeWriteError extends ProviderWriteError {
	constructor(message, { outcome, status = null, reason = "unknown", quota = false, retryAfterMs = null } = {}) {
		super(message, { outcome });
		this.name = "YouTubeWriteError";
		this.status = status;
		this.reason = reason;
		this.quota = quota;
		this.retryAfterMs = retryAfterMs;
	}
}

/**
 * Create a YouTube Data API v3 provider for sync.mjs. Tokens are requested just in time,
 * separately for read-only and write operations, and are sent only in Authorization headers.
 * The API has no idempotency-key parameter; uncertain writes must remain quarantined by sync.mjs.
 * fetchImpl is injectable so tests can use local synthetic fixtures; the API origin is fixed.
 */
export function createYouTubeProvider({
	getAccessToken,
	fetchImpl = globalThis.fetch,
	pageSize = DEFAULT_PAGE_SIZE,
	maxPages = DEFAULT_MAX_PAGES,
	shortMaxSeconds = DEFAULT_SHORT_MAX_SECONDS,
}) {
	if (typeof getAccessToken !== "function") throw new TypeError("getAccessToken must be a function returning a scoped bearer token");
	if (typeof fetchImpl !== "function") throw new TypeError("fetchImpl must be a fetch-compatible function");
	if (!Number.isSafeInteger(pageSize) || pageSize < 1 || pageSize > DEFAULT_PAGE_SIZE) {
		throw new RangeError("pageSize must be an integer from 1 to 50");
	}
	if (!Number.isSafeInteger(maxPages) || maxPages < 1) throw new RangeError("maxPages must be a positive safe integer");
	if (!Number.isSafeInteger(shortMaxSeconds) || shortMaxSeconds < 0) {
		throw new RangeError("shortMaxSeconds must be a non-negative safe integer");
	}
	const base = new URL(DEFAULT_YOUTUBE_API_BASE_URL);

	async function requestJson(endpoint, params, { method = "GET", body, write = false } = {}) {
		const scope = write ? YOUTUBE_WRITE_SCOPE : YOUTUBE_READONLY_SCOPE;
		let token;
		try {
			token = await getAccessToken({ scope, operation: method === "GET" ? "read" : "write" });
		} catch {
			if (write) {
				throw new YouTubeWriteError("YouTube write token unavailable", { outcome: "rejected", reason: "token_unavailable" });
			}
			throw new YouTubeApiError("YouTube read token unavailable", { reason: "token_unavailable", retryable: true });
		}
		if (typeof token !== "string" || token.length === 0 || token.length > 16_384 || /[\u0000-\u0020\u007f]/u.test(token)) {
			if (write) {
				throw new YouTubeWriteError("YouTube write token unavailable", { outcome: "rejected", reason: "invalid_token" });
			}
			throw new YouTubeApiError("YouTube read token unavailable", { reason: "invalid_token", retryable: true });
		}

		const url = new URL(endpoint, base);
		for (const [key, value] of Object.entries(params)) {
			if (value !== undefined && value !== null) url.searchParams.set(key, String(value));
		}
		let response;
		try {
			response = await fetchImpl(url, {
				method,
				redirect: "error",
				headers: {
					accept: "application/json",
					authorization: `Bearer ${token}`,
					...(body === undefined ? {} : { "content-type": "application/json" }),
				},
				...(body === undefined ? {} : { body: JSON.stringify(body) }),
			});
		} catch {
			if (write) {
				throw new YouTubeWriteError("YouTube write transport failed; outcome is uncertain", {
					outcome: "uncertain",
					reason: "transport_failure",
				});
			}
			throw new YouTubeApiError("YouTube read transport failed", { reason: "transport_failure", retryable: true });
		}

		if (write && response.ok) {
			try {
				await response.body?.cancel();
			} catch {
				// A successful HTTP status already confirms the write; body cleanup cannot undo it.
			}
			return null;
		}

		let data;
		try {
			data = await readJsonResponse(response);
		} catch {
			if (!response.ok) {
				const details = getApiErrorDetails(null, response);
				if (write) {
					throw new YouTubeWriteError("YouTube Data API write was rejected", {
						outcome: writeOutcomeForStatus(response.status),
						status: response.status,
						reason: details.reason,
						quota: details.quota,
						retryAfterMs: details.retryAfterMs,
					});
				}
				throw new YouTubeApiError("YouTube Data API read failed", {
					status: response.status,
					reason: details.reason,
					quota: details.quota,
					retryable: details.retryable,
					retryAfterMs: details.retryAfterMs,
				});
			}
			throw new YouTubeApiError("YouTube API response could not be read", {
				status: response.status,
				reason: "invalid_response",
				retryable: response.status >= 500,
			});
		}
		if (!response.ok) {
			const details = getApiErrorDetails(data, response);
			if (write) {
				throw new YouTubeWriteError("YouTube Data API write was rejected", {
					outcome: writeOutcomeForStatus(response.status),
					status: response.status,
					reason: details.reason,
					quota: details.quota,
					retryAfterMs: details.retryAfterMs,
				});
			}
			throw new YouTubeApiError("YouTube Data API read failed", {
				status: response.status,
				reason: details.reason,
				quota: details.quota,
				retryable: details.retryable,
				retryAfterMs: details.retryAfterMs,
			});
		}
		return data;
	}

	async function pages(endpoint, params) {
		const allItems = [];
		const seenTokens = new Set();
		let pageToken;
		for (let page = 0; page < maxPages; page++) {
			const data = await requestJson(endpoint, { ...params, maxResults: pageSize, pageToken });
			if (!data || !Array.isArray(data.items)) {
				throw new YouTubeApiError("YouTube API returned an invalid page", { reason: "invalid_page" });
			}
			allItems.push(...data.items);
			const next = data.nextPageToken;
			if (next === undefined || next === null || next === "") return allItems;
			if (typeof next !== "string" || next.length > 2_048 || seenTokens.has(next)) {
				throw new YouTubeApiError("YouTube API returned an invalid pagination token", { reason: "invalid_page_token" });
			}
			seenTokens.add(next);
			pageToken = next;
		}
		throw new YouTubeApiError("YouTube API pagination limit exceeded", { reason: "page_limit", retryable: true });
	}

	async function listChannelSubscriptions() {
		const items = await pages("subscriptions", { part: "snippet", mine: "true" });
		const channels = new Set();
		for (const item of items) {
			const channelId = item?.snippet?.resourceId?.channelId;
			if (!isIdentifier(channelId)) {
				throw new YouTubeApiError("YouTube returned a subscription without a channel id", { reason: "invalid_subscription" });
			}
			channels.add(channelId);
		}
		return [...channels].sort(compareText);
	}

	async function subscribe(channelId) {
		assertIdentifier(channelId, "channelId");
		await requestJson(
			"subscriptions",
			{ part: "snippet" },
			{
				method: "POST",
				write: true,
				body: { snippet: { resourceId: { kind: "youtube#channel", channelId } } },
			},
		);
	}

	async function unsubscribe(channelId) {
		assertIdentifier(channelId, "channelId");
		let items;
		try {
			items = await pages("subscriptions", { part: "snippet", mine: "true" });
		} catch (error) {
			throw new YouTubeWriteError("YouTube subscription listing failed before unsubscribe", {
				outcome: "rejected",
				status: error instanceof YouTubeApiError ? error.status : null,
				reason: error instanceof YouTubeApiError ? error.reason : "subscription_listing_failed",
				quota: error instanceof YouTubeApiError ? error.quota : false,
				retryAfterMs: error instanceof YouTubeApiError ? error.retryAfterMs : null,
			});
		}
		const subscriptionIds = new Set();
		for (const item of items) {
			if (item?.snippet?.resourceId?.channelId === channelId) {
				if (!isIdentifier(item.id)) {
					throw new YouTubeWriteError("YouTube subscription listing failed before unsubscribe", {
						outcome: "rejected",
						reason: "invalid_subscription",
					});
				}
				subscriptionIds.add(item.id);
			}
		}
		for (const subscriptionId of [...subscriptionIds].sort(compareText)) {
			await requestJson("subscriptions", { id: subscriptionId }, { method: "DELETE", write: true });
		}
	}

	async function listUploads(channelId) {
		assertIdentifier(channelId, "channelId");
		const channelData = await requestJson("channels", { part: "contentDetails", id: channelId });
		if (!channelData || !Array.isArray(channelData.items)) {
			throw new YouTubeApiError("YouTube API returned invalid channel details", { reason: "invalid_channel" });
		}
		const channel = channelData.items.find((item) => item?.id === channelId);
		const uploadsPlaylistId = channel?.contentDetails?.relatedPlaylists?.uploads;
		if (!isIdentifier(uploadsPlaylistId)) return [];

		const playlistItems = await pages("playlistItems", {
			part: "contentDetails,snippet",
			playlistId: uploadsPlaylistId,
		});
		const videoIds = [];
		const seenVideoIds = new Set();
		for (const item of playlistItems) {
			const videoId = item?.contentDetails?.videoId ?? item?.snippet?.resourceId?.videoId;
			if (!isIdentifier(videoId) || seenVideoIds.has(videoId)) continue;
			seenVideoIds.add(videoId);
			videoIds.push(videoId);
		}
		const videosById = new Map();
		for (let index = 0; index < videoIds.length; index += DEFAULT_PAGE_SIZE) {
			const batch = videoIds.slice(index, index + DEFAULT_PAGE_SIZE);
			const data = await requestJson("videos", {
				part: "contentDetails,snippet",
				id: batch.join(","),
			});
			if (!data || !Array.isArray(data.items)) {
				throw new YouTubeApiError("YouTube API returned invalid video details", { reason: "invalid_video_page" });
			}
			for (const video of data.items) {
				if (isIdentifier(video?.id)) videosById.set(video.id, video);
			}
		}

		const results = [];
		for (const id of videoIds) {
			const video = videosById.get(id);
			if (!video) continue; // Deleted, private, or otherwise unavailable videos are not eligible.
			const durationSeconds = parseYouTubeDuration(video.contentDetails?.duration);
			if (durationSeconds === null) {
				throw new YouTubeApiError("YouTube returned a video with an invalid duration", { reason: "invalid_duration" });
			}
			// The Data API does not expose a definitive Shorts flag. Treating durations up to
			// shortMaxSeconds as short is an explicit conservative length filter, not format proof.
			results.push({
				id,
				channelId: isIdentifier(video.snippet?.channelId) ? video.snippet.channelId : channelId,
				title: typeof video.snippet?.title === "string" ? video.snippet.title : "",
				publishedAt: typeof video.snippet?.publishedAt === "string" ? video.snippet.publishedAt : null,
				durationSeconds,
				kind: durationSeconds <= shortMaxSeconds ? "short-form" : "long-form",
			});
		}
		return results;
	}

	return Object.freeze({
		listSubscriptions: listChannelSubscriptions,
		subscribe,
		unsubscribe,
		listChannelUploads: listUploads,
		listLongFormVideos: async (channelId) => (await listUploads(channelId)).filter((video) => video.kind === "long-form"),
	});
}

/** Parse the ISO 8601 duration returned by videos.list, returning null for malformed or unsafe values. */
export function parseYouTubeDuration(value) {
	if (typeof value !== "string") return null;
	const match = /^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$/u.exec(value);
	if (!match || (match[1] === undefined && match[2] === undefined && match[3] === undefined && match[4] === undefined)) {
		return null;
	}
	if (value.includes("T") && match[2] === undefined && match[3] === undefined && match[4] === undefined) return null;
	const parts = match.slice(1).map((part) => (part === undefined ? 0 : Number(part)));
	if (parts.some((part) => !Number.isSafeInteger(part))) return null;
	const seconds = parts[0] * 86_400 + parts[1] * 3_600 + parts[2] * 60 + parts[3];
	return Number.isSafeInteger(seconds) ? seconds : null;
}

function getApiErrorDetails(data, response) {
	const reasonValue = data?.error?.errors?.[0]?.reason;
	const reason = typeof reasonValue === "string" && /^[A-Za-z0-9_.-]{1,80}$/u.test(reasonValue) ? reasonValue : "unknown";
	const quota = response.status === 429 || isQuotaReason(reason);
	const retryAfter = response.headers.get("retry-after");
	const retrySeconds = retryAfter !== null && /^\d+(?:\.\d+)?$/u.test(retryAfter) ? Number(retryAfter) : null;
	const retryAfterMs = retrySeconds !== null && Number.isFinite(retrySeconds) ? Math.min(Number.MAX_SAFE_INTEGER, Math.ceil(retrySeconds * 1_000)) : null;
	return {
		reason,
		quota,
		retryAfterMs,
		retryable: quota || response.status === 429 || response.status >= 500,
	};
}

function isQuotaReason(reason) {
	return /(?:quota|rateLimit|dailyLimit)/iu.test(reason);
}

function writeOutcomeForStatus(status) {
	return status >= 400 && status < 500 && status !== 408 ? "rejected" : "uncertain";
}

async function readJsonResponse(response) {
	if (!response.body) return null;
	const reader = response.body.getReader();
	const chunks = [];
	let byteLength = 0;
	try {
		while (true) {
			const { done, value } = await reader.read();
			if (done) break;
			byteLength += value.byteLength;
			if (byteLength > MAX_RESPONSE_BYTES) {
				try {
					await reader.cancel();
				} catch {
					// Oversized data is rejected independent of cancellation outcome.
				}
				throw new Error("response too large");
			}
			chunks.push(value);
		}
	} finally {
		reader.releaseLock();
	}
	if (byteLength === 0) return null;
	const bytes = new Uint8Array(byteLength);
	let offset = 0;
	for (const chunk of chunks) {
		bytes.set(chunk, offset);
		offset += chunk.byteLength;
	}
	return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
}

function isIdentifier(value) {
	return typeof value === "string" && safeIdentifier.test(value) && value.trim() === value;
}

function assertIdentifier(value, name) {
	if (!isIdentifier(value)) throw new TypeError(`${name} must be a non-empty printable identifier of at most 256 characters`);
}

const compareText = (left, right) => (left < right ? -1 : left > right ? 1 : 0);
