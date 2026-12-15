import { Database } from "bun:sqlite";
import { expect, test } from "bun:test";
import { createHash } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { MonitorRecord, MonitorSpec } from "@gajae-gateway/protocol";
import { MonitorRegistry } from "../src/monitors/registry";
import { LATEST_SCHEMA_VERSION, Store } from "../src/store";

function monitorContractHash(record: MonitorRecord): string {
	return createHash("sha256").update(JSON.stringify(record)).digest("hex");
}

/** Rebuild the three tables changed by migrations 44 and 45 in their v43 shape. */
function restoreVersion43Tables(path: string): void {
	const database = new Database(path);
	try {
		database.exec(`
			DROP TABLE lane_jobs;
			CREATE TABLE lane_jobs (
				job_id TEXT PRIMARY KEY, lane_key TEXT NOT NULL UNIQUE, branch TEXT NOT NULL, worktree_path TEXT NOT NULL,
				state TEXT NOT NULL CHECK(state IN ('running','attempt_ended','awaiting_operator','awaiting_checks','stalled','done','aborted')),
				record_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
			);
			CREATE TRIGGER lane_jobs_quarantine_update BEFORE UPDATE ON lane_jobs
			WHEN EXISTS (SELECT 1 FROM broker_quarantine WHERE kind = 'work' AND subject_id = OLD.job_id)
			BEGIN SELECT RAISE(ABORT, 'broker authority: quarantined'); END;
			CREATE TRIGGER lane_jobs_quarantine_delete BEFORE DELETE ON lane_jobs
			WHEN EXISTS (SELECT 1 FROM broker_quarantine WHERE kind = 'work' AND subject_id = OLD.job_id)
			BEGIN SELECT RAISE(ABORT, 'broker authority: quarantined'); END;

			DROP TABLE work_journal;
			CREATE TABLE work_journal (
				seq INTEGER PRIMARY KEY AUTOINCREMENT,
				entity TEXT NOT NULL CHECK(entity IN ('attempt','lane_job','delivery')),
				entity_key TEXT NOT NULL,
				event_type TEXT NOT NULL CHECK(event_type IN (
					'baseline',
					'attempt_started','attempt_accepted','attempt_terminal','attempt_updated','attempt_settled','attempt_reconciled',
					'lane_job_running','lane_job_attempt_ended','lane_job_awaiting_operator','lane_job_awaiting_checks','lane_job_stalled','lane_job_done','lane_job_aborted',
					'delivery_queued','delivery_inflight','delivery_confirmed','delivery_failed','delivery_expired','delivery_requeued','delivery_deleted'
				)),
				row_json TEXT CHECK(row_json IS NULL OR json_valid(row_json)), recorded_at TEXT NOT NULL
			);
			CREATE INDEX work_journal_entity_key ON work_journal(entity, entity_key, seq);
			CREATE INDEX work_journal_recorded_at ON work_journal(recorded_at);

			DROP TABLE conversation_context;
			CREATE TABLE conversation_context (
				message_id TEXT PRIMARY KEY, origin_key TEXT NOT NULL, author_id TEXT, author_name TEXT,
				body TEXT NOT NULL, received_at TEXT NOT NULL, consumed_at TEXT
			);
			CREATE INDEX conversation_context_unread ON conversation_context (origin_key, consumed_at, received_at);
			DELETE FROM schema_migrations WHERE version > 43;
		`);
	} finally {
		database.close();
	}
}

test("v43 to v45 migration preserves monitor registry identities and contracts", async () => {
	const directory = await mkdtemp(join(tmpdir(), "seoyu-monitor-schema-continuity-"));
	const path = join(directory, "gateway.db");
	let database: Store | undefined;
	try {
		database = await Store.open(path);
		const registry = new MonitorRegistry(database);
		const specs: MonitorSpec[] = [];
		for (const enabled of [true, false]) {
			const state = enabled ? "enabled" : "disabled";
			for (const kind of ["cron", "watcher", "webhook"] as const) {
				const trigger: MonitorSpec["trigger"] =
					kind === "cron"
						? { kind, schedule: "0 */6 * * *", timezone: "UTC" }
						: kind === "watcher"
							? { kind, root: "synthetic-watcher-root", debounceMs: 250 }
							: { kind, route: `synthetic-${state}` };
				specs.push({
					name: `${kind}-${state}`,
					trigger,
					eventTypes: [`continuity.${kind}.${state}`],
					enabled,
					instruction: `Synthetic ${kind} monitor contract (${state}).`,
				});
			}
		}

		for (const spec of specs) registry.add(spec);
		const before = registry.list();
		expect(before).toHaveLength(specs.length);
		const expected = before.map((record) => ({
			name: record.name,
			monitorId: record.monitorId,
			enabled: record.enabled,
			triggerKind: record.trigger.kind,
			contractHash: monitorContractHash(record),
		}));
		for (const kind of ["cron", "watcher", "webhook"] as const) {
			const enabledStates = before
				.filter((record) => record.trigger.kind === kind)
				.map((record) => record.enabled)
				.sort((left, right) => Number(left) - Number(right));
			expect(enabledStates).toEqual([false, true]);
		}

		database.close();
		database = undefined;
		restoreVersion43Tables(path);

		database = await Store.open(path);
		expect(database.schemaVersion).toBe(LATEST_SCHEMA_VERSION);
		const after = new MonitorRegistry(database).list();
		expect(after).toHaveLength(expected.length);
		const afterByName = new Map(after.map((record) => [record.name, record]));
		for (const baseline of expected) {
			const migrated = afterByName.get(baseline.name);
			if (!migrated) throw new Error(`monitor missing after migration: ${baseline.name}`);
			expect(baseline.monitorId).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
			expect(migrated.monitorId).toBe(baseline.monitorId);
			expect(migrated.enabled).toBe(baseline.enabled);
			expect(migrated.trigger.kind).toBe(baseline.triggerKind);
			expect(monitorContractHash(migrated)).toBe(baseline.contractHash);
		}
	} finally {
		database?.close();
		await rm(directory, { recursive: true, force: true });
	}
});
