import { expect, test } from "bun:test";
import { mkdir, mkdtemp, readdir, readFile, readlink, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { homeLayout } from "@gajae-gateway/home";
import { type GjcInstallRunner, installPinnedGjc, readPinnedGjcVersion } from "../src/gjc-install";

async function home(): Promise<string> {
	return await mkdtemp(join(tmpdir(), "seoyu-gjc-install-"));
}

function installRunner(): { runner: GjcInstallRunner; commands: string[][] } {
	const commands: string[][] = [];
	const runner: GjcInstallRunner = async (command, cwd) => {
		commands.push([...command]);
		if (command[0] === "bun") {
			const binDir = join(cwd, "node_modules", ".bin");
			await mkdir(binDir, { recursive: true });
			await writeFile(join(binDir, "gjc"), "gjc shim");
			return { exitCode: 0, stdout: "", stderr: "" };
		}
		const packageJson = JSON.parse(await readFile(join(cwd, "package.json"), "utf8")) as {
			dependencies: { "gajae-code": string };
		};
		return { exitCode: 0, stdout: `gjc/${packageJson.dependencies["gajae-code"]}`, stderr: "" };
	};
	return { runner, commands };
}

test("readPinnedGjcVersion reads the release manifest pin", async () => {
	const directory = await home();
	const manifest = join(directory, "package.json");
	try {
		await writeFile(manifest, JSON.stringify({ gjc: { version: "0.22.0" } }));
		expect(await readPinnedGjcVersion(manifest)).toBe("0.22.0");
	} finally {
		await rm(directory, { recursive: true, force: true });
	}
});

test("readPinnedGjcVersion reports unreadable and pin-less manifests", async () => {
	const directory = await home();
	const manifest = join(directory, "package.json");
	try {
		await writeFile(manifest, "not json");
		await expect(readPinnedGjcVersion(manifest)).rejects.toThrow(`could not read pinned gjc version from ${manifest}`);
		await writeFile(manifest, JSON.stringify({ gjc: { version: " " } }));
		await expect(readPinnedGjcVersion(manifest)).rejects.toThrow(
			`release package metadata at ${manifest} has no gjc.version`,
		);
	} finally {
		await rm(directory, { recursive: true, force: true });
	}
});

test("installPinnedGjc installs in a versioned prefix, verifies it, and flips current", async () => {
	const directory = await home();
	const { runner, commands } = installRunner();
	try {
		const executable = await installPinnedGjc({ home: directory, version: "0.22.0", runner });
		const layout = homeLayout(directory);
		expect(executable).toBe(layout.gjcExecutable());
		expect(await readlink(layout.gjcCurrent)).toBe("0.22.0");
		expect(await readlink(layout.gjcExecutable("0.22.0"))).toBe("../node_modules/.bin/gjc");
		expect(commands[0]).toEqual([
			"bun",
			"install",
			"--production",
			"--frozen-lockfile",
			"--ignore-scripts",
			"--backend",
			"copyfile",
			"--no-cache",
		]);
		expect(commands[1]?.[0]).toMatch(/\/\.staging-[^/]+\/bin\/gjc$/);
		expect(commands[1]?.[1]).toBe("--version");
		expect(await readdir(layout.gjcPrefix)).toContain("0.22.0");
		expect((await readdir(layout.gjcPrefix)).some((entry) => entry.startsWith(".staging-"))).toBe(false);
	} finally {
		await rm(directory, { recursive: true, force: true });
	}
});

test("a failed isolated install leaves the active current link unchanged and removes staging", async () => {
	const directory = await home();
	const { runner } = installRunner();
	try {
		const layout = homeLayout(directory);
		await installPinnedGjc({ home: directory, version: "0.22.0", runner });
		const failing: GjcInstallRunner = async () => ({ exitCode: 1, stdout: "", stderr: "registry unavailable" });
		await expect(installPinnedGjc({ home: directory, version: "0.22.0", runner: failing })).rejects.toThrow(
			"registry unavailable",
		);
		expect(await readlink(layout.gjcCurrent)).toBe("0.22.0");
		expect((await readdir(layout.gjcPrefix)).sort()).toEqual(["0.22.0", "current"]);
	} finally {
		await rm(directory, { recursive: true, force: true });
	}
});

test("installPinnedGjc prunes old versions while retaining current and its predecessor", async () => {
	const directory = await home();
	const { runner } = installRunner();
	try {
		const prefix = homeLayout(directory).gjcPrefix;
		await mkdir(join(prefix, "0.18.8"), { recursive: true });
		await mkdir(join(prefix, "0.19.0"));
		await installPinnedGjc({ home: directory, version: "0.22.0", runner });
		const layout = homeLayout(directory);
		expect(await readlink(layout.gjcCurrent)).toBe("0.22.0");
		expect((await readdir(layout.gjcPrefix)).sort()).toEqual(["0.19.0", "0.22.0", "current"]);
	} finally {
		await rm(directory, { recursive: true, force: true });
	}
});

test("rejects unreviewed pins and altered cached executables before running them", async () => {
	const directory = await home();
	const { runner, commands } = installRunner();
	try {
		const options = { home: directory, version: "0.22.0", runner };
		await expect(installPinnedGjc({ ...options, version: "0.23.0" })).rejects.toThrow("no reviewed");
		expect(commands).toHaveLength(0);
		const executable = await installPinnedGjc(options);
		await installPinnedGjc(options);
		await writeFile(executable, "bad shim");
		commands.length = 0;
		await expect(installPinnedGjc(options)).rejects.toThrow("integrity mismatch");
		expect(commands).toHaveLength(1);
		expect(commands[0]?.[0]).toBe("bun");
	} finally {
		await rm(directory, { recursive: true, force: true });
	}
});
