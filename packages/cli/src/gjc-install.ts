import { randomUUID } from "node:crypto";
import {
	access,
	chmod,
	lstat,
	mkdir,
	mkdtemp,
	opendir,
	readdir,
	readFile,
	readlink,
	realpath,
	rename,
	rm,
	symlink,
	writeFile,
} from "node:fs/promises";
import { join, sep } from "node:path";
import { homeLayout } from "@gajae-gateway/home";
import engineLock from "./gjc.lock.txt" with { type: "text" };

export interface GjcInstallRunResult {
	readonly exitCode: number;
	readonly stdout: string;
	readonly stderr: string;
}

export type GjcInstallRunner = (command: readonly string[], cwd: string) => Promise<GjcInstallRunResult>;

const VERSION_PATTERN = /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$/;

export async function readPinnedGjcVersion(path: string): Promise<string> {
	let parsed: unknown;
	try {
		parsed = JSON.parse(await readFile(path, "utf8"));
	} catch (error) {
		throw new Error(
			`could not read pinned gjc version from ${path}: ${error instanceof Error ? error.message : String(error)}`,
		);
	}
	if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed))
		throw new Error(`invalid release package metadata at ${path}`);
	const gjc = (parsed as { gjc?: unknown }).gjc;
	if (typeof gjc !== "object" || gjc === null || Array.isArray(gjc))
		throw new Error(`release package metadata at ${path} has no gjc.version`);
	const version = (gjc as { version?: unknown }).version;
	if (typeof version !== "string" || version.trim() === "")
		throw new Error(`release package metadata at ${path} has no gjc.version`);
	return version;
}

async function defaultRunner(command: readonly string[], cwd: string): Promise<GjcInstallRunResult> {
	const child = Bun.spawn([...command], { cwd, stdin: "ignore", stdout: "pipe", stderr: "pipe" });
	const [stdout, stderr, exitCode] = await Promise.all([
		new Response(child.stdout).text(),
		new Response(child.stderr).text(),
		child.exited,
	]);
	return { exitCode, stdout, stderr };
}

function assertSuccessful(command: readonly string[], result: GjcInstallRunResult): void {
	if (result.exitCode !== 0) {
		const detail = result.stderr.trim();
		throw new Error(
			`${command.join(" ")} exited with status ${result.exitCode}${detail.length === 0 ? "" : `: ${detail}`}`,
		);
	}
}

function versionFromOutput(output: string): string | undefined {
	return output.match(/\b\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\b/)?.[0];
}

async function verifyGjc(path: string, cwd: string, version: string, runner: GjcInstallRunner): Promise<void> {
	await access(path);
	const command = [path, "--version"];
	const result = await runner(command, cwd);
	assertSuccessful(command, result);
	const reported = versionFromOutput(`${result.stdout}\n${result.stderr}`);
	if (reported !== version)
		throw new Error(`gjc version verification failed: expected ${version}, got ${reported ?? "unknown"}`);
}

async function currentVersion(prefix: string, current: string): Promise<string | undefined> {
	try {
		const target = await readlink(current);
		if (target.includes("/") || !VERSION_PATTERN.test(target)) return undefined;
		const targetPath = join(prefix, target);
		if (!(await lstat(targetPath)).isDirectory()) return undefined;
		return target;
	} catch {
		return undefined;
	}
}

async function pruneVersions(prefix: string, keep: readonly string[]): Promise<void> {
	const retained = new Set(keep);
	const entries = await readdir(prefix, { withFileTypes: true });
	const versions = entries
		.filter((entry) => entry.isDirectory() && VERSION_PATTERN.test(entry.name))
		.map((entry) => entry.name)
		.sort((left, right) => Bun.semver.order(right, left));
	for (const version of versions) {
		if (retained.size >= 2) break;
		retained.add(version);
	}
	for (const version of versions)
		if (!retained.has(version)) await rm(join(prefix, version), { recursive: true, force: true });
}

// Compare against a fresh frozen installation, never a checksum stored beside the cached executable.
async function verifyTree(expected: string, actual: string): Promise<void> {
	const pending = [""];
	for (const relative of pending) {
		const from = join(expected, relative);
		const to = join(actual, relative);
		const entries = new Set(await readdir(to));
		for await (const entry of await opendir(from)) {
			const name = join(relative, entry.name);
			const left = join(expected, name);
			const right = join(actual, name);
			const mismatch = new Error(`cached gjc integrity mismatch: ${name}`);
			if (!entries.delete(entry.name)) throw mismatch;
			const [a, b] = await Promise.all([lstat(left), lstat(right)]);
			if (a.mode !== b.mode) throw mismatch;
			if (a.isDirectory()) pending.push(name);
			else if (a.isSymbolicLink()) {
				if ((await readlink(left)) !== (await readlink(right))) throw mismatch;
			} else if (!a.isFile() || a.size !== b.size || !(await readFile(left)).equals(await readFile(right))) {
				throw mismatch;
			}
		}
		if (entries.size) throw new Error(`unexpected files in cached gjc: ${relative}`);
	}
}

/** Install the gateway-pinned gjc into its versioned private prefix without flipping the current symlink. */
async function installGjcWithoutFlip(options: {
	readonly home: string;
	readonly version: string;
	readonly runner?: GjcInstallRunner;
}): Promise<string> {
	const { home, version } = options;
	if (!VERSION_PATTERN.test(version)) throw new Error(`invalid pinned gjc version: ${version}`);
	const lock = Bun.JSONC.parse(engineLock) as { workspaces: { "": { dependencies: { "gajae-code": string } } } };
	const pin = lock.workspaces[""].dependencies["gajae-code"];
	if (version !== pin) throw new Error(`no reviewed gjc dependency lock for ${version}`);
	const layout = homeLayout(home);
	const runner = options.runner ?? defaultRunner;
	await mkdir(layout.gjcPrefix, { recursive: true, mode: 0o700 });
	await chmod(layout.gjcPrefix, 0o700);

	const versionDir = join(layout.gjcPrefix, version);
	let staging: string | undefined;
	try {
		let installed = false;
		try {
			const info = await lstat(versionDir);
			if (!info.isDirectory()) throw new Error(`gjc version path is not a directory: ${versionDir}`);
			installed = true;
		} catch (error) {
			if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
		}

		staging = await mkdtemp(join(layout.gjcPrefix, ".staging-"));
		await chmod(staging, 0o700);
		await writeFile(join(staging, "bun.lock"), engineLock, { mode: 0o600 });
		await writeFile(
			join(staging, "package.json"),
			`${JSON.stringify({ private: true, dependencies: { "gajae-code": version } }, null, 2)}\n`,
			{ mode: 0o600 },
		);
		const installCommand = [
			"bun",
			"install",
			"--production",
			"--frozen-lockfile",
			"--ignore-scripts",
			"--backend",
			"copyfile",
			"--no-cache",
		];
		assertSuccessful(installCommand, await runner(installCommand, staging));
		const binDir = join(staging, "bin");
		await mkdir(binDir, { mode: 0o700 });
		await symlink("../node_modules/.bin/gjc", join(binDir, "gjc"), "file");
		const executable = join(binDir, "gjc");
		if (!(await realpath(executable)).startsWith(`${await realpath(staging)}${sep}node_modules${sep}`))
			throw new Error("gjc executable escapes the private install");
		if (installed) await verifyTree(staging, versionDir);
		await verifyGjc(executable, staging, version, runner);
		if (!installed) {
			await rename(staging, versionDir);
			staging = undefined;
		}

		return layout.gjcExecutable();
	} finally {
		if (staging !== undefined) await rm(staging, { recursive: true, force: true });
	}
}

/**
 * Flip the gjc/current symlink to point to the specified version.
 * The version must already exist in the versioned private prefix.
 */
export async function flipGjcPin(options: { readonly home: string; readonly version: string }): Promise<void> {
	const { home, version } = options;
	if (!VERSION_PATTERN.test(version)) throw new Error(`invalid pinned gjc version: ${version}`);
	const layout = homeLayout(home);

	const versionDir = join(layout.gjcPrefix, version);
	try {
		const info = await lstat(versionDir);
		if (!info.isDirectory()) throw new Error(`gjc version path is not a directory: ${versionDir}`);
	} catch (error) {
		if ((error as NodeJS.ErrnoException).code === "ENOENT")
			throw new Error(`gjc version ${version} is not installed at ${versionDir}`);
		throw error;
	}

	const previousVersion = await currentVersion(layout.gjcPrefix, layout.gjcCurrent);
	await pruneVersions(layout.gjcPrefix, [version, ...(previousVersion === undefined ? [] : [previousVersion])]);
	const temporaryLink = join(layout.gjcPrefix, `.current-${randomUUID()}`);
	try {
		await symlink(version, temporaryLink, "dir");
		await rename(temporaryLink, layout.gjcCurrent);
	} finally {
		await rm(temporaryLink, { force: true });
	}
}

/** Install the gateway-pinned gjc into its versioned private prefix and flip the pin immediately. */
export async function installPinnedGjc(options: {
	readonly home: string;
	readonly version: string;
	readonly runner?: GjcInstallRunner;
}): Promise<string> {
	const { home, version } = options;
	await installGjcWithoutFlip(options);
	await flipGjcPin({ home, version });
	return homeLayout(home).gjcExecutable();
}
