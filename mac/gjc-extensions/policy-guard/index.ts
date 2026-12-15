type ToolCallEvent = {
	type: "tool_call";
	toolCallId: string;
	toolName: string;
	input: Record<string, unknown>;
};

type ToolCallEventResult = {
	block?: boolean;
	reason?: string;
};

type PolicyGuardApi = {
	on(
		event: "tool_call",
		handler: (event: ToolCallEvent) => ToolCallEventResult | undefined,
	): void;
};

const BLOCKED_DEPLOYMENT_REASON =
	"Blocked private seoyu launchd activation because this extension has no verifiable owner-approval signal.";
const BLOCKED_CREDENTIAL_REASON = "Blocked structured read of a credential-bearing path.";
const BLOCKED_CREDENTIAL_SEARCH_REASON = "Blocked search scope that could expose credential-bearing files.";
const BLOCKED_EVIDENCE_REASON = "Blocked modification of sealed evidence.";

const CREDENTIAL_NAME =
	/^(?:\.env(?:\..*)?|\.gjc|\.seoyu|\.config|\.ssh|\.aws|\.azure|\.npmrc|\.pypirc|\.netrc|\.git-credentials|credentials?(?:\..*)?|secrets?(?:\..*)?|tokens?(?:\..*)?|api[-_.]?keys?(?:\..*)?|access[-_.]?tokens?(?:\..*)?|auth(?:entication)?(?:\..*)?|passwords?(?:\..*)?|private[-_.]?keys?(?:\..*)?|id_(?:rsa|ed25519|ecdsa)(?:\.pub)?|agent\.db)$/i;
const CREDENTIAL_WORD = /(?:^|[._-])(?:credential|credentials|secret|token|password|api[-_]?key|access[-_]?token|private[-_]?key)(?:[._-]|$)/i;
const CREDENTIAL_EXTENSION = /\.(?:pem|key|p12|pfx|keystore|jks)$/i;

const SEALED_EVIDENCE_NAME = /^(?:(?:sealed[-_]?)?evidence|evidence[-_]sealed)(?:\.[a-z0-9._-]+)?$/i;
const LAUNCHD_ACTIVATION = /^(?:bootstrap|kickstart|load|enable|start|submit)$/i;
const PRIVATE_DEPLOYMENT_TARGET =
	/(?:dev\.seoyu\.|\/\.seoyu\/gjc(?:\/|\b)|~\/\.seoyu\/gjc(?:\/|\b)|\$SEOYU_HOME\/gjc(?:\/|\b)|\$\{SEOYU_HOME\}\/gjc(?:\/|\b)|seoyu-(?:gateway|discord|slack|telegram|admin)\b)/i;

function pathComponents(value: string): string[] {
	let path = value.trim();
	if (/^https?:\/\//i.test(path)) return [];
	if (/^file:\/\//i.test(path)) {
		try {
			path = new URL(path).pathname;
		} catch {
			return [];
		}
	}
	try {
		path = decodeURIComponent(path);
	} catch {
		// Keep malformed escapes literal; they cannot conceal a matched component.
	}
	path = path.replace(/\\/g, "/").replace(/:(?:raw|\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)$/i, "");
	return path.split(/[/:]/).map((component) => component.trim()).filter(Boolean);
}

function isCredentialPath(path: string): boolean {
	return pathComponents(path).some((component) => {
		const name = component.toLowerCase().replace(/[*?]/g, "");
		return CREDENTIAL_NAME.test(name) || CREDENTIAL_WORD.test(name) || CREDENTIAL_EXTENSION.test(name);
	});
}

function isSealedEvidencePath(path: string): boolean {
	return pathComponents(path).some((component) => SEALED_EVIDENCE_NAME.test(component));
}

function shellStatements(command: string): string[] {
	const statements: string[] = [];
	let quote: "'" | '"' | undefined;
	let escaped = false;
	let start = 0;
	for (let index = 0; index < command.length; index++) {
		const character = command[index];
		if (escaped) {
			escaped = false;
			continue;
		}
		if (quote !== undefined) {
			if (quote === '"' && character === "\\") escaped = true;
			else if (character === quote) quote = undefined;
			continue;
		}
		if (character === "\\") {
			escaped = true;
			continue;
		}
		if (character === "'" || character === '"') {
			quote = character;
			continue;
		}
		if (character === "`" || character === "(" || character === ")" || character === ";" || character === "\n" || character === "|" || character === "&") {
			statements.push(command.slice(start, index));
			if ((character === "|" || character === "&") && command[index + 1] === character) index++;
			start = index + 1;
		}
	}
	statements.push(command.slice(start));
	return statements;
}

function hasPrivateLaunchdActivation(command: string): boolean {
	const launchctlInvocation = /(?:^|[\s;&|()])(?:[^\s;&|()]*\/)?launchctl\s+(?:(?:--?[^\s;&|()]+)\s+)*([a-z][a-z-]*)\b/gi;
	for (const statement of shellStatements(command)) {
		const normalized = statement.replace(/\\\r?\n/g, " ").replace(/["'`]/g, "");
		for (const match of normalized.matchAll(launchctlInvocation)) {
			if (LAUNCHD_ACTIVATION.test(match[1]) && PRIVATE_DEPLOYMENT_TARGET.test(normalized)) return true;
		}
	}
	return false;
}

function inputPath(input: Record<string, unknown>): string | undefined {
	for (const key of ["path", "filePath", "file"]) {
		if (typeof input[key] === "string") return input[key] as string;
	}
	return undefined;
}

function searchMayIncludeCredentials(input: Record<string, unknown>): boolean {
	const paths = input.paths;
	if (!Array.isArray(paths) || paths.length === 0) return true;
	return paths.some((path) => {
		if (typeof path !== "string") return true;
		const normalized = path.trim().replace(/\\/g, "/");
		if (/^(?:\.|\.\/|\.\.\/?|~|~\/|\/|\*|\*\*|\.\.\/\*\*)$/.test(normalized)) return true;
		return isCredentialPath(path);
	});
}

function patchTouchesSealedEvidence(patch: string): boolean {
	for (const line of patch.split(/\r?\n/)) {
		const patchHeader = /^\s*\*\*\*\s+(?:Add|Update|Delete) File:\s*(.*?)\s*$/.exec(line);
		if (patchHeader && isSealedEvidencePath(patchHeader[1])) return true;

		const diffHeader = /^\s*(?:---|\+\+\+)\s+(.+?)\s*$/.exec(line);
		if (diffHeader) {
			const filePath = diffHeader[1].replace(/^[ab]\//, "");
			if (filePath !== "/dev/null" && isSealedEvidencePath(filePath)) return true;
		}
	}
	return false;
}

export function guardToolCall(event: ToolCallEvent): ToolCallEventResult | undefined {
	if (event.toolName === "bash") {
		const command = event.input.command;
		if (typeof command === "string" && hasPrivateLaunchdActivation(command)) {
			return { block: true, reason: BLOCKED_DEPLOYMENT_REASON };
		}
		return undefined;
	}

	if (event.toolName === "read") {
		const path = inputPath(event.input);
		if (path !== undefined && isCredentialPath(path)) return { block: true, reason: BLOCKED_CREDENTIAL_REASON };
		return undefined;
	}

	if (event.toolName === "search" && searchMayIncludeCredentials(event.input)) {
		return { block: true, reason: BLOCKED_CREDENTIAL_SEARCH_REASON };
	}

	if (event.toolName === "edit" || event.toolName === "write") {
		const path = inputPath(event.input);
		if (path !== undefined && isSealedEvidencePath(path)) return { block: true, reason: BLOCKED_EVIDENCE_REASON };
		return undefined;
	}

	if (event.toolName === "apply_patch") {
		const path = inputPath(event.input);
		const patch = event.input.patch;
		if ((path !== undefined && isSealedEvidencePath(path)) || (typeof patch === "string" && patchTouchesSealedEvidence(patch))) {
			return { block: true, reason: BLOCKED_EVIDENCE_REASON };
		}
	}

	return undefined;
}

export default function policyGuard(api: PolicyGuardApi): void {
	api.on("tool_call", (event) => guardToolCall(event));
}
