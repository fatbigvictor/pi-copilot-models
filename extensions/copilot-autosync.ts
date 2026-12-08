/**
 * Copilot model auto-sync.
 *
 * Runs the pi-copilot-models maintenance pass (prune + sync, no smoke test) shortly
 * after a session starts, then reloads the model registry so the new entries are
 * usable in the same session.
 *
 * Environment:
 *   PI_COPILOT_AUTOSYNC=0                 disable the startup pass (command still works)
 *   PI_COPILOT_AUTOSYNC_TTL_HOURS=3       skip startup work if a good run is this fresh
 *   PI_COPILOT_SYNC_SCRIPT=<path>         override the copilot-models.py location
 *   PI_PYTHON=<path>                      override the interpreter (default: py -3.12)
 *
 * Command:
 *   /copilot-sync [--smoke] [--dry-run]
 *     --smoke    also make one live call per new model (spends Copilot premium requests)
 *     --dry-run  print the plan, write nothing
 */

import { type ChildProcess, spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { readFile, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const PROVIDER = "github-copilot";
const STATUS_KEY = "copilot-autosync";

const ENABLED_VAR = "PI_COPILOT_AUTOSYNC";
const TTL_VAR = "PI_COPILOT_AUTOSYNC_TTL_HOURS";
const SCRIPT_VAR = "PI_COPILOT_SYNC_SCRIPT";
const PYTHON_VAR = "PI_PYTHON";

const DEFAULT_TTL_HOURS = 3;
const FAILURE_RETRY_MINUTES = 30;
const SCRIPT_TIMEOUT_MS = 180_000;

// Resolved next to this file so the extension works from any install of the package:
// a local checkout, or the clone Pi keeps under its package cache after `pi install`.
const EXTENSION_DIR = dirname(fileURLToPath(import.meta.url));
const DEFAULT_SCRIPT = join(EXTENSION_DIR, "..", "scripts", "copilot-models.py");

const AGENT_DIR = process.env.PI_CODING_AGENT_DIR?.trim() || join(homedir(), ".pi", "agent");
const STATE_PATH = join(AGENT_DIR, "copilot-autosync.state.json");
const LOG_PATH = join(AGENT_DIR, "copilot-autosync.log");

/** One script run's outcome, captured for the state file and notifications. */
interface SyncState {
	lastRunAt?: string;
	ok?: boolean;
	changes?: string[];
}

interface ScriptRun {
	code: number;
	stdout: string;
	stderr: string;
}

interface SyncOutcome {
	ok: boolean;
	changes: string[];
	dryRun: boolean;
	log: string;
	warnings: string[];
}

const runtime: { busy: boolean; child?: ChildProcess } = { busy: false };

function scriptPath(): string {
	return process.env[SCRIPT_VAR]?.trim() || DEFAULT_SCRIPT;
}

function interpreter(): { command: string; args: string[] } {
	const override = process.env[PYTHON_VAR]?.trim();
	if (override) return { command: override, args: [] };
	return process.platform === "win32" ? { command: "py", args: ["-3.12"] } : { command: "python3", args: [] };
}

function enabled(): boolean {
	const raw = process.env[ENABLED_VAR]?.trim().toLowerCase();
	return !(raw === "0" || raw === "false" || raw === "no" || raw === "off");
}

function ttlHours(): number {
	const raw = process.env[TTL_VAR]?.trim();
	if (!raw) return DEFAULT_TTL_HOURS;
	const parsed = Number(raw);
	return Number.isFinite(parsed) && parsed >= 0 ? parsed : DEFAULT_TTL_HOURS;
}

async function readState(): Promise<SyncState> {
	try {
		const parsed: unknown = JSON.parse(await readFile(STATE_PATH, "utf8"));
		return parsed && typeof parsed === "object" ? (parsed as SyncState) : {};
	} catch {
		// Advisory cache only: an unreadable or corrupt file just means "run now".
		return {};
	}
}

async function writeState(state: SyncState): Promise<void> {
	try {
		await writeFile(STATE_PATH, `${JSON.stringify(state, null, 2)}\n`, "utf8");
	} catch {
		// Losing the timestamp costs one extra sync next launch; never fail the session over it.
	}
}

async function writeLog(text: string): Promise<void> {
	try {
		await writeFile(LOG_PATH, text, "utf8");
	} catch {
		// The log is diagnostic only.
	}
}

function skipByTtl(state: SyncState): boolean {
	const hours = ttlHours();
	if (hours <= 0) return false;
	const last = state.lastRunAt ? Date.parse(state.lastRunAt) : Number.NaN;
	if (!Number.isFinite(last)) return false;
	const windowMs = state.ok === false ? FAILURE_RETRY_MINUTES * 60_000 : hours * 3_600_000;
	return Date.now() - last < windowMs;
}

function runScript(args: string[]): Promise<ScriptRun> {
	const script = scriptPath();
	if (!existsSync(script)) {
		return Promise.reject(new Error(`copilot-models.py not found at ${script} (set ${SCRIPT_VAR})`));
	}
	const python = interpreter();
	return new Promise<ScriptRun>((resolve, reject) => {
		let settled = false;
		let timedOut = false;
		const child = spawn(python.command, [...python.args, script, ...args], {
			cwd: dirname(script),
			env: process.env,
			windowsHide: true,
		});
		runtime.child = child;

		const stdout: string[] = [];
		const stderr: string[] = [];
		const timer = setTimeout(() => {
			timedOut = true;
			child.kill();
		}, SCRIPT_TIMEOUT_MS);

		child.stdout?.on("data", (chunk: Buffer) => stdout.push(chunk.toString()));
		child.stderr?.on("data", (chunk: Buffer) => stderr.push(chunk.toString()));

		child.on("error", (error: Error) => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			runtime.child = undefined;
			reject(new Error(`cannot start ${python.command}: ${error.message}`));
		});

		child.on("close", (code: number | null) => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			runtime.child = undefined;
			const out = stdout.join("");
			const err = stderr.join("").trim();
			if (timedOut) {
				const note = `[WARNING] copilot-models.py ${args[0]} timed out after ${Math.round(SCRIPT_TIMEOUT_MS / 1000)}s`;
				resolve({ code: 124, stdout: out, stderr: err ? `${err}\n${note}` : note });
				return;
			}
			resolve({ code: code ?? 1, stdout: out, stderr: err });
		});
	});
}

/**
 * Reload the registry. With network access this re-fetches the pi.dev catalogue and,
 * through the credential path, the Copilot entitlement cached in auth.json; without
 * it, this simply re-reads models.json.
 */
async function refreshRegistry(ctx: ExtensionContext, allowNetwork: boolean): Promise<Error | undefined> {
	try {
		const result = await ctx.modelRegistry.refresh({ allowNetwork, force: allowNetwork, providers: [PROVIDER] });
		return result.errors.get(PROVIDER);
	} catch (error) {
		return error instanceof Error ? error : new Error(String(error));
	}
}

const CHANGE_LINE = /^\s{2}(add|adopt|update|remove)\s+(\S+)/;

function changedModels(stdout: string): string[] {
	return stdout
		.split(/\r?\n/)
		.filter((line) => CHANGE_LINE.test(line))
		.map((line) => line.trim());
}

async function runSync(
	ctx: ExtensionContext,
	options: { smoke: boolean; dryRun: boolean },
): Promise<SyncOutcome> {
	if (runtime.busy) throw new Error("a Copilot model sync is already running");
	runtime.busy = true;
	if (ctx.hasUI) ctx.ui.setStatus(STATUS_KEY, "syncing copilot models...");

	const log: string[] = [];
	const warnings: string[] = [];
	try {
		// The script reads models-store.json (pi.dev catalogue) and auth.json (entitlement),
		// so refresh both before it decides anything.
		const catalogError = await refreshRegistry(ctx, true);
		if (catalogError) warnings.push(`catalogue refresh: ${catalogError.message}`);

		const dryRunArgs = options.dryRun ? ["--dry-run"] : [];
		const runs: Array<{ label: string; result: ScriptRun }> = [];
		for (const [label, args] of [
			["prune", ["prune", ...dryRunArgs]],
			["sync", ["sync", ...dryRunArgs, ...(options.smoke ? [] : ["--no-smoke"])]],
		] as const) {
			const result = await runScript([...args]);
			runs.push({ label, result });
			log.push(`$ copilot-models.py ${args.join(" ")}`, result.stdout.trimEnd(), result.stderr.trimEnd());
		}

		const failed = runs.filter(({ result }) => result.code !== 0);
		const changes = changedModels(runs.map(({ result }) => result.stdout).join("\n"));
		const ok = failed.length === 0;

		if (ok && !options.dryRun) {
			const localError = await refreshRegistry(ctx, false);
			if (localError) warnings.push(`model reload: ${localError.message}`);
		}
		for (const { label, result } of failed) {
			warnings.push(`${label} exited ${result.code}: ${result.stderr.split("\n").pop() ?? "no output"}`);
		}

		return { ok, changes, dryRun: options.dryRun, log: log.filter(Boolean).join("\n"), warnings };
	} finally {
		runtime.busy = false;
		if (ctx.hasUI) ctx.ui.setStatus(STATUS_KEY, undefined);
	}
}

function describe(outcome: SyncOutcome): string {
	if (!outcome.ok) return `Copilot model sync failed: ${outcome.warnings[0] ?? "unknown error"} (log: ${LOG_PATH})`;
	if (outcome.changes.length === 0) return outcome.dryRun ? "Copilot model sync: nothing to do" : "Copilot model sync: already up to date";
	const head = outcome.dryRun ? "Copilot model sync plan" : "Copilot model sync";
	const body = outcome.changes.slice(0, 3).join("; ");
	const more = outcome.changes.length > 3 ? `; +${outcome.changes.length - 3} more` : "";
	return `${head}: ${body}${more}`;
}

export default function copilotAutosync(pi: ExtensionAPI) {
	pi.on("session_start", async (event, ctx) => {
		if (event.reason !== "startup" && event.reason !== "reload") return;
		// Interactive only: `pi -p` invocations (including the script's own smoke test)
		// must not trigger a nested sync, and short-lived runs get their child killed.
		if (!ctx.hasUI) return;
		if (!enabled()) return;
		if (skipByTtl(await readState())) return;

		// Fire and forget: never hold up the prompt behind a network round-trip.
		void runSync(ctx, { smoke: false, dryRun: false })
			.then(async (outcome) => {
				await writeState({ lastRunAt: new Date().toISOString(), ok: outcome.ok, changes: outcome.changes });
				if (!outcome.ok) await writeLog(outcome.log);
				if (!ctx.hasUI) return;
				if (outcome.changes.length > 0 && outcome.ok) {
					ctx.ui.notify(`${describe(outcome)} (/model lists them)`, "info");
				} else if (!outcome.ok) {
					ctx.ui.notify(describe(outcome), "warning");
				}
			})
			.catch((error: unknown) => {
				const message = error instanceof Error ? error.message : String(error);
				void writeState({ lastRunAt: new Date().toISOString(), ok: false, changes: [] });
				if (ctx.hasUI) ctx.ui.notify(`Copilot model sync failed: ${message}`, "warning");
			});
	});

	pi.on("session_shutdown", () => {
		runtime.child?.kill();
		runtime.child = undefined;
	});

	pi.registerCommand("copilot-sync", {
		description: "Sync hand-added GitHub Copilot models (prune + sync; --smoke for live calls, --dry-run to preview)",
		handler: async (args, ctx) => {
			const flags = args.split(/\s+/).filter(Boolean);
			const unknown = flags.filter((flag) => flag !== "--smoke" && flag !== "--dry-run");
			if (unknown.length > 0) {
				ctx.ui.notify(`unknown argument(s): ${unknown.join(" ")}; use --smoke and/or --dry-run`, "error");
				return;
			}
			try {
				const outcome = await runSync(ctx, { smoke: flags.includes("--smoke"), dryRun: flags.includes("--dry-run") });
				await writeState({ lastRunAt: new Date().toISOString(), ok: outcome.ok, changes: outcome.changes });
				await writeLog(outcome.log);
				ctx.ui.notify(describe(outcome), outcome.ok ? "info" : "warning");
				for (const warning of outcome.warnings) ctx.ui.notify(warning, "warning");
			} catch (error) {
				ctx.ui.notify(`Copilot model sync failed: ${error instanceof Error ? error.message : String(error)}`, "error");
			}
		},
	});
}
