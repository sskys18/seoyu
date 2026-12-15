import { expect, test } from "bun:test";
import { readdirSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";

const root = resolve(import.meta.dir, "../../../.github/workflows");
const workflow = (file: string) => readFileSync(join(root, file), "utf8");

for (const file of readdirSync(root).filter((file) => /\.ya?ml$/.test(file))) {
	test(`${file}: read-only, pinned, bounded hosted jobs`, () => {
		const text = workflow(file);
		expect(text).toContain("contents: read");
		expect(text).toContain("github.event.repository.private == false");
		expect(text).not.toMatch(/self-hosted|secrets\.|:\s*write\b|actions\/(?:cache|upload-artifact|download-artifact)@/);
		for (const action of text.matchAll(/uses:\s*(\S+)/g)) expect(action[1]).toMatch(/@[a-f0-9]{40}$/);
		for (const timeout of text.matchAll(/timeout-minutes:\s*(\d+)/g))
			expect(Number(timeout[1])).toBeLessThanOrEqual(60);
		expect(text.match(/timeout-minutes:/g)?.length).toBe(text.match(/runs-on:/g)?.length);
		if (text.includes("actions/checkout@")) expect(text).toContain("persist-credentials: false");
	});
}

test("privileged event inspects objects without executing the proposed tree", () => {
	const policy = workflow("policy.yml");
	expect(policy).toContain("pull_request_target:");
	expect(policy).toContain('git checkout --detach "$BASE"');
	expect(policy).toContain('test "$(git rev-parse refs/policy/proposed)" = "$HEAD_SHA"');
	expect(policy).toContain('python3 -I ops/change_policy.py "$BASE" "$HEAD_SHA"');
	expect(policy).not.toMatch(/uses:|github\.token|bun install|pip install/);
	expect(workflow("build.yml")).not.toContain("pull_request_target");
});

test("release qualification checks the protected branch, signed tag and source commit", () => {
	const release = workflow("release.yml");
	expect(release).not.toMatch(/pull_request|npm publish|gh release create/);
	for (const check of ["github.ref_protected", "refs/heads/main", ".verification.verified", "git get-tar-commit-id"]) {
		expect(release).toContain(check);
	}
});
