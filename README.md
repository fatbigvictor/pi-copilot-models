# pi-copilot-models

Keep GitHub Copilot models that [pi](https://github.com/earendil-works/pi) cannot see yet usable,
with a record of where each one's metadata came from.

Maintenance runs automatically. The package ships one Pi extension,
`extensions/copilot-autosync.ts`, which drives `scripts/copilot-models.py` shortly after each
interactive Pi session starts, so there is nothing to run by hand in the normal case.

## Install and update

```bash
pi install git:github.com/fatbigvictor/pi-copilot-models
pi update --extensions      # reconcile the clone with GitHub
```

Installed from git, Pi keeps its own clone and loads the extension and the script from there, so code
updates arrive through GitHub, not through whatever copy happens to sit on this machine. The extension
resolves the script relative to its own location, which is why the same code works from a checkout and
from the clone. Edits made in a local checkout only take effect once they are pushed and the clone is
reconciled.

`PI_COPILOT_SYNC_SCRIPT` still overrides the script path for experiments.

## The gap this closes

Pi's Copilot picker is the intersection of two sets:

1. **Pi's catalogue** — the bundled table plus the pi.dev overlay cached in `~/.pi/agent/models-store.json`.
2. **Your account's entitlement** — `availableModelIds` in `~/.pi/agent/auth.json`, written when the
   Copilot OAuth token refreshes.

A model that GitHub ships before pi.dev describes it is entitled but invisible: pi has no transport
adapter, thinking map, or pricing for it, so it will not offer it. `models.json` entries close that
gap by cloning metadata from the nearest catalog sibling.

OpenCode shows those models immediately because it builds its list from `GET {baseUrl}/models` at
runtime. That is the entire difference — not a stale cache.

## Automated path

On `session_start` with reason `startup` or `reload`, and only when the session is interactive:

1. Skip if a good run is younger than the TTL (3 hours). After a failed run, retry no sooner than 30 minutes.
2. Refresh the registry over the network for `github-copilot`, which re-fetches the pi.dev catalogue
   and pulls the entitlement through the credential path.
3. Run `prune`, then `sync --no-smoke` — never a live call, so no Copilot premium requests are spent.
4. Reload `models.json` in the running process, so new entries are usable without a restart.
5. Stay silent when nothing changed; notify once when something did, and warn (plus a log) on failure.

State and diagnostics:

| Path | Holds |
|---|---|
| `~/.pi/agent/copilot-autosync.state.json` | last run time, success flag, change summary (drives the TTL) |
| `~/.pi/agent/copilot-autosync.log` | full output of the last command run, or of a failed automatic run |

Environment switches: `PI_COPILOT_AUTOSYNC=0` disables the startup pass only,
`PI_COPILOT_AUTOSYNC_TTL_HOURS` overrides the 3-hour window, `PI_COPILOT_SYNC_SCRIPT` points at a
different copy of the script, `PI_PYTHON` overrides the interpreter (default `py -3.12` on Windows).

### Choosing the TTL

The TTL does not control how fast a brand-new model appears. Entitlement is only rewritten when the
Copilot OAuth token refreshes, which in practice is many hours apart, so a shorter window cannot
discover a new entitlement any sooner. What the window does control is how fast pi.dev metadata
corrections land (context and output limits, and whether a local entry becomes prunable) and how often
the live `GET /models` capabilities are re-read. A pass costs roughly five seconds of background work.
3 hours is the default; lower it only if stale limits are actually noticed in `/model`.

If `report` shows `MISSING` right after a launch, the TTL is too long. If it shows `UPSTREAM ONLY`,
the account is behind, and no TTL setting changes that.

## Manual path

Command inside Pi:

```bash
/copilot-sync              # prune + sync, no live calls
/copilot-sync --dry-run    # print the plan, write nothing
/copilot-sync --smoke      # also make one live call per new model (premium requests)
```

Script directly:

```bash
py -3.12 scripts/copilot-models.py report
py -3.12 scripts/copilot-models.py sync --no-smoke
py -3.12 scripts/copilot-models.py refresh --dry-run
```

| Command | Does | Writes |
|---|---|---|
| `report` | Entitlement vs `pi --list-models` vs the manifest | nothing |
| `sync` | Derives entries for `entitled - visible`, cross-checks the adapter, writes them, then live-tests each one | `models.json`, manifest |
| `prune` | Deletes a managed entry when pi.dev now describes it, or the account no longer entitles it | `models.json`, manifest |
| `refresh` | `prune`, then `pi update --models`, then `sync` | all three |

Flags: `--dry-run`, `--no-smoke`, `--trust-family`. Do not run `refresh` from inside a Pi session: it
shells out to `pi update --models` while Pi is running. The automated path gets the same catalogue
refresh through the registry instead.

### Verification, and when it matters

`--smoke` is the only check that catches a wrong `api` adapter, because nothing else does: a
Responses-only model sent to `/chat/completions` answers `400` at the first real request. The
automated path deliberately skips it, so run `/copilot-sync --smoke` after a model arrives in a
genuinely new family, and ask before smoking more than three models at once — each call spends a
Copilot premium request.

A new family that shares no prefix with anything pi.dev describes cannot be derived. Add that entry to
`models.json` by hand, then run `sync`: it adopts the entry as `origin: pre-existing` and records it in
the manifest. Alternatively, to skip an entitled model family you do not want to sync, add its ID or
glob pattern (e.g. `"kimi-*"`) to `"excluded"` in `~/.pi/agent/copilot-models.manifest.json`.

## Provenance

`~/.pi/agent/copilot-models.manifest.json` records, per managed model, the `sibling` whose metadata was
cloned, the `api` adapter, `cost_source`, `capabilities_source`, `capabilities_checked_at`,
`pi_version`, and whether a live call succeeded. Prune only ever deletes entries the manifest knows, so
hand-written entries are never touched.

Inherited pricing is the known weak point: a copied cost never affects what is sent, only the money
shown in the footer, and `cost_source` names the model it came from.

## Invariants

- **An emptied provider block is dropped, not emptied.** Pi rejects a provider entry with
  `"models": []` — it must specify `baseUrl`, `headers`, `compat`, `modelOverrides`, or `models` — so
  when `prune` removes the last managed entry the `github-copilot` block is deleted and `providers`
  is left as an empty object. `providers` itself is required by the schema and cannot be removed.
- **Secrets stay in the runtime.** The script and the extension read `access` only to authenticate the
  `GET /models` request. Never print, log, or paste `access`, `refresh`, or `expires`.
- **`models-store.json` is Pi's cache.** Only the registry refresh or `pi update --models` writes it;
  nothing here does.
- **Prune is manifest-scoped.** An entry absent from the manifest is never deleted automatically.

## Why not a full provider extension

A provider extension with `refreshModels` could build Copilot models from the live endpoint — the
OpenCode approach — and drop `models.json` entirely. That is not done here because inference would
move into the request path: the adapter choice would be guessed on every session and a mistake
surfaces as a failed request rather than as a missing entry. The `copilot-autosync` extension only
maintains entries; it never registers models. Revisit the provider approach if `report` keeps showing
misses for weeks.

## Requirements

- `pi` on `PATH` (the script reads `pi --list-models` and `pi update --models`)
- Python 3.12 or newer, stdlib only
- A Copilot login: `pi auth login github-copilot`, then `pi update --models` once so the entitlement
  cache exists
- The `copilot-autosync` extension, for the automatic path (installed with the package)

## Troubleshooting

| Symptom | Meaning | Fix |
|---|---|---|
| Live call returns `400` / unsupported endpoint | wrong `api` adapter | flip between `openai-completions` and `openai-responses` for that entry, retest |
| Live call returns `401` / `403` | entry missing the Copilot headers | copy the `headers` block from any sibling |
| Startup warning `must specify "baseUrl", "headers", "compat", ...` | an empty `github-copilot` block in `models.json` | fixed by the emptied-provider rule; delete the block by hand if an older copy wrote it |
| Model stays missing after `sync` | id is not in `availableModelIds` | the account/plan does not include it; `pi update --models` refreshes entitlement |
| Context differs from the sibling | new model advertises different live limits | run `sync`, then check `capabilities_source` and `capabilities_checked_at` in the manifest |
| `report` shows SHADOWING entries | pi.dev now describes the id | `prune` |
| `no sibling in the pi.dev catalog shares the family` | genuinely new family | add the entry by hand, then `sync` adopts it as `pre-existing` |
| `no availableModelIds cached` | entitlement cache missing on this machine | `pi auth login github-copilot`, then `pi update --models` |
