import { expect, test } from "bun:test";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";

const root = resolve(import.meta.dir, "../../..");

test("every Seoyu workspace is local-only and has no publish hooks", () => {
	const workspaces = readdirSync(join(root, "packages"), { withFileTypes: true })
		.filter((entry) => entry.isDirectory())
		.map((entry) => join(root, "packages", entry.name));
	expect(workspaces.length).toBeGreaterThan(0);
	for (const directory of [root, ...workspaces]) {
		const path = join(directory, "package.json");
		if (!existsSync(path)) continue;
		const manifest = JSON.parse(readFileSync(path, "utf8"));
		expect(manifest.private, directory).toBe(true);
		expect(manifest.publishConfig).toBeUndefined();
		for (const [name, command] of Object.entries(manifest.scripts ?? {})) {
			expect(name).not.toMatch(/publish|release:/i);
			expect(String(command)).not.toMatch(/\b(?:npm|bun|pnpm)\s+publish\b/);
		}
	}
});
