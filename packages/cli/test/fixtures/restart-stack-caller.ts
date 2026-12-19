// A persona turn that asks for a stack restart and then keeps running, so the
// gateway restart is what ends it. Run in its own process group by the test.
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { launchRestartStack } from "../../src/restart-stack";

const home = process.env.SEOYU_HOME;
if (!home) throw new Error("fixture needs SEOYU_HOME");

// Fail loudly if SEOYU_HOME is not a temporary test directory.
// This prevents the fixture from accidentally touching real system files like ~/Library/LaunchAgents.
// Test directories are created by mkdtemp and will contain "seoyu-restart" in their path.
if (!home.includes("seoyu-restart")) {
	throw new Error(`fixture SEOYU_HOME must be a test temp directory (should contain 'seoyu-restart'), got: ${home}`);
}

const launchAgentsDir = join(home, "Library", "LaunchAgents");
await mkdir(launchAgentsDir, { recursive: true });

await launchRestartStack({
	home,
	platform: "darwin",
	uid: 501,
	launchAgentsDir,
	worker: [process.execPath, join(import.meta.dir, "restart-stack-worker.ts"), "ops", "restart-stack"],
	env: { ...process.env, FIXTURE_CALLER_PGID: String(process.pid) },
});
console.log("launched");
await Bun.sleep(60_000);
