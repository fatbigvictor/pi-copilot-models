#!/usr/bin/env python3
"""Maintain the hand-added GitHub Copilot model entries in models.json.

Pi's Copilot picker shows the intersection of its own model catalog (bundled plus the
pi.dev overlay cached in models-store.json) and the models the signed-in Copilot account
is entitled to (availableModelIds in auth.json). When GitHub ships a model that pi.dev
does not describe yet, the model is entitled but invisible. This script finds that gap,
clones metadata from the nearest sibling, and records provenance so the entries can be
pruned later.

Subcommands:
    report    Diff entitlement against what Pi actually lists.
    sync      Add derived entries for entitled models Pi cannot show yet.
    prune     Delete entries this script manages once upstream describes them.
    refresh   prune, run `pi update --models`, then sync.

Subcommands print a plan first and only touch disk when not in --dry-run mode.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import fnmatch
import json
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PROVIDER = "github-copilot"
PROVIDER_LABEL = "GitHub Copilot"

AGENT_DIR = Path.home() / ".pi" / "agent"
AUTH_PATH = AGENT_DIR / "auth.json"
MODELS_STORE_PATH = AGENT_DIR / "models-store.json"
MODELS_JSON_PATH = AGENT_DIR / "models.json"
MANIFEST_PATH = AGENT_DIR / "copilot-models.manifest.json"

SMOKE_PROMPT = "Reply with exactly: OK"
SMOKE_TIMEOUT_S = 90
CATALOG_TIMEOUT_S = 60
LIVE_MODELS_URL = "https://api.githubcopilot.com/models"

# Fields a models.json chat entry accepts. Anything else in the upstream record
# (provider, baseUrl, type) is dropped, because the built-in provider and the
# credential resolve those at call time.
CHAT_FIELDS = (
    "id",
    "name",
    "api",
    "reasoning",
    "thinkingLevelMap",
    "input",
    "inputLimits",
    "cost",
    "contextWindow",
    "maxTokens",
    "samplingParams",
    "samplingParamsByThinkingLevel",
    "promptCache",
    "headers",
    "compat",
)

# Model family to Pi transport adapter. This is the field that fails silently if
# wrong: a Responses-only model sent to /chat/completions answers 400.
FAMILY_API = (
    ("claude", "anthropic-messages"),
    ("gemini", "openai-completions"),
    ("gpt-", "openai-responses"),
    ("grok-", "openai-responses"),
    ("mai-code", "openai-responses"),
    ("codex", "openai-responses"),
    ("kimi", "openai-completions"),
)

TOKEN_CASE = {"gpt": "GPT", "mai": "MAI", "ai": "AI"}


class CliError(Exception):
    """A failure worth printing without a traceback."""


# --------------------------------------------------------------------------- io


def load_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CliError(f"{path} is not valid JSON: {exc}") from exc


def save_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


# ------------------------------------------------------------------- pi helpers


def pi_executable() -> str:
    found = shutil.which("pi")
    if not found:
        raise CliError("pi is not on PATH; cannot read the visible model list.")
    return found


def run_pi(args: list[str], timeout: int = CATALOG_TIMEOUT_S) -> subprocess.CompletedProcess:
    return subprocess.run(
        [pi_executable(), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def pi_version() -> str:
    try:
        result = run_pi(["--version"], timeout=30)
    except (subprocess.TimeoutExpired, CliError):
        return "unknown"
    text = (result.stdout or result.stderr).strip().splitlines()
    return text[0].strip() if text else "unknown"


def live_model_catalog() -> dict[str, dict]:
    """Read authoritative Copilot capabilities without exposing OAuth credentials."""
    auth = load_json(AUTH_PATH)
    credential = (auth or {}).get(PROVIDER) or {}
    token = credential.get("access") if isinstance(credential, dict) else None
    if not isinstance(token, str) or not token:
        raise CliError(f"{AUTH_PATH} has no {PROVIDER} access token")
    request = urllib.request.Request(
        LIVE_MODELS_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "GitHubCopilotChat/0.35.0",
            "Editor-Version": "vscode/1.107.0",
            "Editor-Plugin-Version": "copilot-chat/0.35.0",
            "Copilot-Integration-Id": "vscode-chat",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=CATALOG_TIMEOUT_S) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        raise CliError(f"Copilot /models returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise CliError("cannot read Copilot /models capabilities") from exc
    models = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(models, list):
        raise CliError("Copilot /models returned an unexpected payload")
    return {model["id"]: model for model in models if isinstance(model, dict) and "id" in model}


def visible_model_ids() -> set[str]:
    """Model ids Pi currently lists for Copilot, straight from the CLI."""
    result = run_pi(["--list-models", PROVIDER])
    if result.returncode != 0:
        raise CliError(f"`pi --list-models {PROVIDER}` failed: {(result.stderr or '').strip()}")
    ids: set[str] = set()
    for line in result.stdout.splitlines():
        columns = re.split(r"\s{2,}", line.strip())
        if len(columns) >= 2 and columns[0] == PROVIDER:
            ids.add(columns[1])
    return ids


def smoke_test(model_id: str) -> tuple[bool, str]:
    """One minimal live call. Catches a wrong `api` adapter, which nothing else does."""
    try:
        result = run_pi(
            [
                "-p",
                "--no-tools",
                "--no-session",
                "--provider",
                PROVIDER,
                "--model",
                model_id,
                SMOKE_PROMPT,
            ],
            timeout=SMOKE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {SMOKE_TIMEOUT_S}s"
    output = (result.stdout or "").strip()
    if result.returncode == 0 and output:
        return True, output.splitlines()[-1].strip()
    detail = (result.stderr or output or "no output").strip().splitlines()
    return False, detail[-1].strip() if detail else "no output"


# ----------------------------------------------------------------- state files


def account_entitlement() -> list[str]:
    auth = load_json(AUTH_PATH)
    if not auth or PROVIDER not in auth:
        raise CliError(f"{AUTH_PATH} has no {PROVIDER} credential; run `pi auth login {PROVIDER}`.")
    credential = auth[PROVIDER]
    ids = credential.get("availableModelIds")
    if not isinstance(ids, list) or not ids:
        raise CliError(
            f"no availableModelIds cached for {PROVIDER}; run `pi update --models` to refresh it."
        )
    return [model_id for model_id in ids if isinstance(model_id, str)]


def upstream_pool() -> dict[str, dict]:
    store = load_json(MODELS_STORE_PATH)
    entry = (store or {}).get(PROVIDER) or {}
    models = entry.get("models") or []
    return {model["id"]: model for model in models if isinstance(model, dict) and "id" in model}


def models_json_document() -> dict:
    document = load_json(MODELS_JSON_PATH)
    return document if isinstance(document, dict) else {}


def models_json_entries(document: dict) -> list[dict]:
    provider = (document.get("providers") or {}).get(PROVIDER) or {}
    entries = provider.get("models") or []
    return [entry for entry in entries if isinstance(entry, dict) and "id" in entry]


def with_models_json_entries(document: dict, entries: list[dict]) -> dict:
    """Rewrite the provider's entries, dropping the provider block when none remain.

    Pi rejects a provider block with `"models": []` (it must specify baseUrl, headers,
    compat, modelOverrides, or models), so an emptied provider is removed entirely and
    `providers` is left as an empty object.
    """
    updated = copy.deepcopy(document)
    providers = updated.setdefault("providers", {})
    if entries:
        providers.setdefault(PROVIDER, {})["models"] = entries
    else:
        providers.pop(PROVIDER, None)
    return updated


def load_manifest() -> dict:
    manifest = load_json(MANIFEST_PATH)
    if not isinstance(manifest, dict):
        manifest = {}
    manifest.setdefault("version", 1)
    manifest.setdefault("provider", PROVIDER)
    manifest.setdefault("excluded", [])
    manifest.setdefault("generated", {})
    return manifest


def excluded_patterns(manifest: dict) -> list[str]:
    raw = manifest.get("excluded")
    if not isinstance(raw, list):
        return []
    return [item.strip() for item in raw if isinstance(item, str) and item.strip()]


def is_excluded(model_id: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(model_id, pattern) for pattern in patterns)


# ------------------------------------------------------- metadata derivation


def api_for_family(model_id: str) -> str | None:
    for prefix, api in FAMILY_API:
        if model_id.startswith(prefix):
            return api
    return None


def family_group(model_id: str) -> str:
    """Tokens before the first numeric token: gpt-6.2-sol -> gpt, mai-code-2 -> mai-code."""
    head: list[str] = []
    for token in model_id.split("-"):
        if re.search(r"\d", token):
            break
        head.append(token)
    return "-".join(head) or model_id.split("-")[0]


def variant(model_id: str) -> str:
    """Alpha tokens after the last numeric token: gpt-6.2-sol -> sol."""
    tail: list[str] = []
    for token in reversed(model_id.split("-")):
        if re.search(r"\d", token):
            break
        tail.append(token)
    return "-".join(reversed(tail))


def version_tuple(model_id: str) -> tuple[float, ...]:
    return tuple(float(token) for token in re.findall(r"\d+(?:\.\d+)?", model_id))


def choose_sibling(target: str, pool_ids: list[str]) -> str:
    group = family_group(target)
    candidates = [model_id for model_id in pool_ids if model_id != target and family_group(model_id) == group]
    if not candidates:
        raise CliError(
            f"no sibling in the pi.dev catalog shares the {group!r} family with {target}; "
            "add the entry to models.json by hand."
        )
    wanted = variant(target)
    same_variant = [model_id for model_id in candidates if variant(model_id) == wanted]
    if same_variant:
        candidates = same_variant
    target_norm = re.sub(r"[\d.]+", "", target)
    target_version = version_tuple(target)

    def rank(model_id: str):
        ratio = difflib.SequenceMatcher(None, target_norm, re.sub(r"[\d.]+", "", model_id)).ratio()
        version = version_tuple(model_id)
        # Prefer the closest earlier release, then the highest version overall.
        earlier = version <= target_version
        return (ratio, earlier, version)

    return max(candidates, key=rank)


def display_name(model_id: str) -> str:
    tokens = model_id.split("-")
    cased = [TOKEN_CASE.get(token) or (token[:1].upper() + token[1:]) for token in tokens]
    if model_id.startswith("mai-code"):
        return "-".join(cased)
    if model_id.startswith("gpt-") and len(cased) > 1:
        head = f"{cased[0]}-{cased[1]}"
        return f"{head} {' '.join(cased[2:])}" if len(cased) > 2 else head
    return " ".join(cased)


def overlay_live_capabilities(entry: dict, live: dict) -> bool:
    """Replace sibling-derived token limits with the target model's live values."""
    capabilities = live.get("capabilities") or {}
    limits = capabilities.get("limits") or {}
    updates: dict = {}
    context = limits.get("max_context_window_tokens")
    output = limits.get("max_output_tokens")
    if isinstance(context, int) and context > 0:
        updates["contextWindow"] = context
    if isinstance(output, int) and output > 0:
        updates["maxTokens"] = output

    reasoning = (capabilities.get("supports") or {}).get("reasoning_effort")
    if isinstance(reasoning, list):
        levels = copy.deepcopy(entry.get("thinkingLevelMap") or {})
        for level in ("low", "medium", "high", "xhigh", "max"):
            levels[level] = level if level in reasoning else None
        updates["thinkingLevelMap"] = levels

    changed = any(entry.get(key) != value for key, value in updates.items())
    entry.update(updates)
    return changed


def derive_entry(target: str, sibling_id: str, sibling: dict, trust_family: bool) -> dict:
    family_api = api_for_family(target)
    sibling_api = sibling.get("api")
    if family_api and sibling_api and family_api != sibling_api:
        if not trust_family:
            raise CliError(
                f"{target} maps to {family_api} by family but sibling {sibling_id} uses {sibling_api}; "
                "re-run with --trust-family to accept the family rule."
            )
        api = family_api
    else:
        api = family_api or sibling_api
    if not api:
        raise CliError(f"cannot determine a transport adapter for {target}.")

    entry = {field: copy.deepcopy(sibling[field]) for field in CHAT_FIELDS if field in sibling}
    entry["id"] = target
    entry["name"] = display_name(target)
    entry["api"] = api
    return entry


# ------------------------------------------------------------------ reporting


def diff_state():
    entitlement = account_entitlement()
    visible = visible_model_ids()
    pool = upstream_pool()
    manifest = load_manifest()
    document = models_json_document()
    entries = models_json_entries(document)
    managed = manifest["generated"]
    excluded_list = excluded_patterns(manifest)

    entitled_set = set(entitlement)
    excluded = [
        model_id
        for model_id in entitlement
        if model_id not in visible and is_excluded(model_id, excluded_list)
    ]
    return {
        "entitlement": entitlement,
        "entitled_set": entitled_set,
        "visible": visible,
        "pool": pool,
        "manifest": manifest,
        "entries": entries,
        "managed": managed,
        "excluded": excluded,
        "missing": [
            model_id
            for model_id in entitlement
            if model_id not in visible and not is_excluded(model_id, excluded_list)
        ],
        "upstream_only": sorted(set(pool) - entitled_set),
        "shadowing": sorted(
            model_id
            for model_id in managed
            if model_id in pool and model_id in {entry["id"] for entry in entries}
        ),
        "unmanaged": [
            entry["id"]
            for entry in entries
            if entry["id"] not in managed and entry["id"] not in pool
        ],
    }


def print_report() -> int:
    state = diff_state()
    print(f"{PROVIDER_LABEL} model catalog")
    print(f"  entitlement (auth.json)         : {len(state['entitlement'])}")
    print(f"  visible in pi --list-models     : {len(state['visible'])}")
    print(f"  missing (entitled, not visible) : {len(state['missing'])}")
    print(f"  excluded (manifest)             : {len(state['excluded'])}")
    print(f"  managed by this script          : {len(state['managed'])}")

    print("\nMISSING:")
    for model_id in state["missing"]:
        print(f"  {model_id}")
    if not state["missing"]:
        print("  (none)")

    if state["excluded"]:
        print("\nEXCLUDED (ignored by manifest):")
        for model_id in state["excluded"]:
            print(f"  {model_id}")

    print("\nSHADOWING UPSTREAM (managed entries pi.dev now describes; prune removes them):")
    for model_id in state["shadowing"]:
        print(f"  {model_id}")
    if not state["shadowing"]:
        print("  (none)")

    print("\nUNMANAGED ENTRIES (in models.json, not upstream, not in the manifest):")
    for model_id in state["unmanaged"]:
        print(f"  {model_id}")
    if not state["unmanaged"]:
        print("  (none)")

    print("\nUPSTREAM ONLY (pi.dev describes them, the account does not entitle them):")
    print("  " + (", ".join(state["upstream_only"]) or "(none)"))
    return 0


# --------------------------------------------------------------------- adopt


def adopt(manifest: dict, entries: list[dict], pool: dict[str, dict]) -> list[str]:
    """Record unmanaged entries so a later prune is allowed to touch them."""
    adopted: list[str] = []
    pool_ids = list(pool)
    for entry in entries:
        model_id = entry["id"]
        if model_id in manifest["generated"] or model_id in pool:
            continue
        try:
            sibling = choose_sibling(model_id, pool_ids)
        except CliError:
            sibling = None
        manifest["generated"][model_id] = {
            "origin": "pre-existing",
            "sibling": sibling,
            "api": entry.get("api"),
            "cost_source": sibling or "hand-written",
            "capabilities_source": "unverified",
            "added_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pi_version": pi_version(),
            "live_ok": True,
        }
        adopted.append(model_id)
    return adopted


# ---------------------------------------------------------------------- sync


def cmd_sync(args) -> int:
    state = diff_state()
    manifest = state["manifest"]
    document = models_json_document()
    entries = state["entries"]
    pool = state["pool"]
    existing_ids = {entry["id"] for entry in entries}
    pi_ver = pi_version()

    adopted = adopt(manifest, entries, pool)
    try:
        live_models = live_model_catalog()
        print(f"  live capabilities loaded: {len(live_models)} models")
    except CliError as exc:
        live_models = {}
        print(f"  [WARN] {exc}; keeping sibling-derived limits")

    planned: list[tuple[str, dict, str]] = []
    for model_id in state["missing"]:
        if model_id in existing_ids:
            continue
        sibling_id = choose_sibling(model_id, list(pool))
        entry = derive_entry(model_id, sibling_id, pool[sibling_id], args.trust_family)
        if model_id in live_models:
            overlay_live_capabilities(entry, live_models[model_id])
        planned.append((model_id, entry, sibling_id))

    planned_ids = {model_id for model_id, _, _ in planned}
    refreshed: list[str] = []
    for entry in entries:
        model_id = entry["id"]
        if model_id not in manifest["generated"] or model_id in planned_ids or model_id not in live_models:
            continue
        if overlay_live_capabilities(entry, live_models[model_id]):
            refreshed.append(model_id)

    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for model_id in [*adopted, *refreshed, *(model_id for model_id, _, _ in planned)]:
        if model_id not in live_models or model_id not in manifest["generated"]:
            continue
        manifest["generated"][model_id]["capabilities_source"] = LIVE_MODELS_URL
        manifest["generated"][model_id]["capabilities_checked_at"] = checked_at

    print(f"{PROVIDER_LABEL} sync")
    for model_id in adopted:
        print(f"  adopt  {model_id} (origin=pre-existing, sibling={manifest['generated'][model_id]['sibling']})")
    for model_id, entry, sibling_id in planned:
        print(
            f"  add    {model_id}  api={entry['api']}  sibling={sibling_id}  "
            f"context={entry.get('contextWindow')}"
        )
    for model_id in refreshed:
        print(f"  update {model_id}  capabilities from {LIVE_MODELS_URL}")
    if not adopted and not planned and not refreshed:
        print("  nothing to do")

    if args.dry_run:
        print("  dry run: no files written")
        return 0

    for model_id, entry, sibling_id in planned:
        entries = [existing for existing in entries if existing["id"] != model_id] + [entry]
        manifest["generated"][model_id] = {
            "origin": "derived",
            "sibling": sibling_id,
            "api": entry["api"],
            "cost_source": sibling_id,
            "capabilities_source": LIVE_MODELS_URL if model_id in live_models else "sibling",
            "added_at": checked_at,
            "pi_version": pi_ver,
            "live_ok": False,
        }
        if model_id in live_models:
            manifest["generated"][model_id]["capabilities_checked_at"] = checked_at

    if adopted or planned or refreshed:
        save_json(MODELS_JSON_PATH, with_models_json_entries(document, entries))
        save_json(MANIFEST_PATH, manifest)
    if not planned:
        return 0

    visible = visible_model_ids()
    unseen = [model_id for model_id, _, _ in planned if model_id not in visible]
    for model_id, _, _ in planned:
        print(f"  [{'PASS' if model_id in visible else 'FAIL'}] listed after write: {model_id}")
    if unseen:
        print(f"  [ERROR] written but not listed: {', '.join(unseen)}")
        return 1

    if args.no_smoke:
        print("  smoke test skipped (--no-smoke)")
        return 0

    failures = 0
    for model_id, _, _ in planned:
        ok, detail = smoke_test(model_id)
        manifest["generated"][model_id]["live_ok"] = ok
        print(f"  [{'PASS' if ok else 'FAIL'}] live call {model_id}: {detail}")
        failures += 0 if ok else 1
    save_json(MANIFEST_PATH, manifest)
    if failures:
        print(f"  [ERROR] {failures} model(s) failed a live call; try the other adapter or --trust-family")
        return 1
    return 0


# --------------------------------------------------------------------- prune


def cmd_prune(args) -> int:
    state = diff_state()
    manifest = state["manifest"]
    document = models_json_document()
    entries = state["entries"]
    pool = state["pool"]
    entitled = state["entitled_set"]
    excluded_list = excluded_patterns(manifest)

    doomed: list[tuple[str, str]] = []
    for model_id in sorted(manifest["generated"]):
        in_models_json = any(entry["id"] == model_id for entry in entries)
        if not in_models_json:
            doomed.append((model_id, "entry already gone; dropping manifest record"))
        elif is_excluded(model_id, excluded_list):
            doomed.append((model_id, "excluded in manifest"))
        elif model_id in pool:
            doomed.append((model_id, "pi.dev now describes it; the local copy shadows upstream"))
        elif model_id not in entitled:
            doomed.append((model_id, "the account no longer entitles it"))

    print(f"{PROVIDER_LABEL} prune")
    for model_id, reason in doomed:
        print(f"  remove {model_id}: {reason}")
    if not doomed:
        print("  nothing to do")
        return 0

    if args.dry_run:
        print("  dry run: no files written")
        return 0

    doomed_ids = {model_id for model_id, _ in doomed}
    remaining = [entry for entry in entries if entry["id"] not in doomed_ids]
    save_json(MODELS_JSON_PATH, with_models_json_entries(document, remaining))
    for model_id in doomed_ids:
        manifest["generated"].pop(model_id, None)
    save_json(MANIFEST_PATH, manifest)
    print(f"  removed {len(doomed_ids)} entr{'y' if len(doomed_ids) == 1 else 'ies'}")
    return 0


# ------------------------------------------------------------------- refresh


def cmd_refresh(args) -> int:
    status = cmd_prune(args)
    if status != 0:
        return status
    if args.dry_run:
        print("  dry run: skipping `pi update --models` and sync")
        return 0
    print("\nrefreshing catalogs from pi.dev")
    result = run_pi(["update", "--models"], timeout=180)
    output = (result.stdout or result.stderr).strip()
    if result.returncode != 0:
        print(f"  [ERROR] pi update --models failed: {output}")
        return 1
    print(f"  {output or 'ok'}")
    print()
    return cmd_sync(args)


# ---------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="copilot-models",
        description="Maintain the hand-added GitHub Copilot model entries in models.json.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_common(subparser, smoke) -> None:
        subparser.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
        subparser.add_argument(
            "--trust-family",
            action="store_true",
            help="accept the family transport rule when it disagrees with the sibling's api",
        )
        if smoke:
            subparser.add_argument(
                "--no-smoke", action="store_true", help="skip the one-prompt live call per new model"
            )

    add_common(subparsers.add_parser("report", help="diff entitlement against the visible list"), False)
    add_common(subparsers.add_parser("sync", help="add entries for entitled but invisible models"), True)
    add_common(subparsers.add_parser("prune", help="delete managed entries upstream now describes"), False)
    add_common(subparsers.add_parser("refresh", help="prune, refresh pi.dev catalogs, then sync"), True)
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        "report": lambda _args: print_report(),
        "sync": cmd_sync,
        "prune": cmd_prune,
        "refresh": cmd_refresh,
    }
    try:
        return handlers[args.command](args)
    except CliError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except subprocess.TimeoutExpired as exc:
        print(f"[ERROR] command timed out: {exc.cmd}", file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
