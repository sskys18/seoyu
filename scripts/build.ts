import { execFileSync } from "node:child_process";
import { copyFileSync } from "node:fs";

const args = process.argv.slice(2);
const defines: string[] = [];
if (args.length) {
	const [mode, commit] = args;
	if (args.length !== 2 || mode !== "--release" || !commit || !/^[0-9a-f]{40}$/.test(commit)) {
		throw new Error("expected --release <full commit>");
	}
	const git = (...command: string[]) => execFileSync("git", command, { encoding: "utf8" }).trim();
	if (git("rev-parse", "HEAD") !== commit || git("status", "--porcelain", "--untracked-files=all")) {
		throw new Error("release requires the clean expected commit");
	}
	const url = `https://github.com/sskys18/seoyu/archive/${commit}.tar.gz`;
	defines.push("--define", `SEOYU_CORRESPONDING_SOURCE=${JSON.stringify(url)}`);
}
for (const name of ["gateway", "adapter-discord", "adapter-telegram", "adapter-slack", "admin", "cli"]) {
	const binary = name === "cli" ? "seoyu" : `seoyu-${name.replace(/^adapter-/, "")}`;
	execFileSync(
		process.execPath,
		["build", "--compile", ...defines, `packages/${name}/src/main.ts`, "--outfile", `dist/${binary}`],
		{ stdio: "inherit" },
	);
}
copyFileSync("packages/gateway/package.json", "dist/package.json");
