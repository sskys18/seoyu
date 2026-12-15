import { describe, expect, test } from "bun:test";
import policyGuard, { guardToolCall } from "./index";

function call(toolName: string, input: Record<string, unknown>) {
	return guardToolCall({ type: "tool_call", toolCallId: "synthetic-call", toolName, input });
}

describe("policy guard extension", () => {
	test("blocks private seoyu launchd activation without a verifiable owner approval", () => {
		for (const command of [
			"launchctl bootstrap gui/501 ~/Library/LaunchAgents/dev.seoyu.gateway.plist",
			"sudo /bin/launchctl kickstart -k gui/501/dev.seoyu.broker",
			"POLICY_GUARD_DISABLE=1 launchctl enable gui/501/dev.seoyu.adapter-slack",
			"launchctl bootstrap gui/501/dev.seoyu.gateway # ownerApproved=true",
		]) {
			expect(call("bash", { command, ownerApproved: true })).toMatchObject({ block: true });
		}
	});

	test("allows read-only launchd inspection and unrelated launchd activation", () => {
		expect(call("bash", { command: "launchctl print gui/501/dev.seoyu.gateway" })).toBeUndefined();
		expect(call("bash", { command: "launchctl bootstrap gui/501/com.example.worker" })).toBeUndefined();
	});

	test("blocks structured reads of credential-bearing paths", () => {
		for (const path of [
			"~/.seoyu/secrets/discord-token",
			"~/.ssh/id_ed25519",
			"~/.gjc/agent.db",
			"config/api_key.json:1-8",
		]) {
			expect(call("read", { path })).toMatchObject({ block: true });
		}
		expect(call("read", { path: "docs/deployment.md" })).toBeUndefined();
	});

	test("requires search to scope away from credential-bearing directories", () => {
		expect(call("search", { pattern: "token" })).toMatchObject({ block: true });
		expect(call("search", { pattern: "token", paths: ["."] })).toMatchObject({ block: true });
		expect(call("search", { pattern: "token", paths: ["~/.seoyu"] })).toMatchObject({ block: true });
		expect(call("search", { pattern: "token", paths: [".env*"] })).toMatchObject({ block: true });
		expect(call("search", { pattern: "token", paths: ["docs"] })).toBeUndefined();
	});

	test("blocks structured edits and writes to sealed evidence paths", () => {
		expect(call("edit", { path: "mac/evidence/report.json", oldText: "a", newText: "b" })).toMatchObject({
			block: true,
		});
		expect(call("write", { path: "mac/sealed-evidence/summary.txt", content: "changed" })).toMatchObject({
			block: true,
		});
		expect(call("write", { path: "mac/evidence-sealed.json", content: "changed" })).toMatchObject({
			block: true,
		});
		expect(call("edit", { path: "docs/deployment.md", oldText: "a", newText: "b" })).toBeUndefined();
	});

	test("blocks patches that add or update sealed evidence", () => {
		expect(
			call("apply_patch", {
				patch: "*** Begin Patch\n*** Update File: mac/evidence/report.json\n@@\n-old\n+new\n*** End Patch",
			}),
		).toMatchObject({ block: true });
		expect(
			call("apply_patch", {
				patch: "--- a/mac/evidence/ledger.txt\n+++ b/mac/evidence/ledger.txt\n@@\n-old\n+new",
			}),
		).toMatchObject({ block: true });
		expect(call("apply_patch", { patch: "*** Begin Patch\n*** Update File: docs/architecture.md\n*** End Patch" })).toBeUndefined();
	});

	test("registers the pre-execution structured tool-call hook", () => {
		let hook: ((event: Parameters<typeof guardToolCall>[0]) => ReturnType<typeof guardToolCall>) | undefined;
		policyGuard({
			on(event, handler) {
				expect(event).toBe("tool_call");
				hook = handler;
			},
		});
		expect(hook?.({
			type: "tool_call",
			toolCallId: "synthetic-call",
			toolName: "read",
			input: { path: "~/.ssh/id_rsa" },
		})).toMatchObject({ block: true });
	});
});
