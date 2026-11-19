---
name: copilot-models
description: Maintain the hand-added GitHub Copilot model entries in ~/.pi/agent/models.json. Use when the user says "refresh the copilot models", "delete that model entry", "which copilot models am I missing", "why does opencode show more copilot models", "the copilot model is not in the picker", or after GitHub ships a Copilot model that Pi cannot see. Covers the report/sync/prune/refresh workflow, provenance in the manifest, and the wrong-adapter symptoms.
---

# GitHub Copilot model entries

## Why entries exist at all

Pi's Copilot picker is the intersection of two sets:

1. **Pi's catalogue** — the bundled table (`GITHUB_COPILOT_MODELS`) plus the pi.dev overlay
   cached in `~/.pi/agent/models-store.json`, refreshed by `pi update --models`.
2. **Account entitlement** — `availableModelIds` in `~/.pi/agent/auth.json`, written when the
   Copilot OAuth token refreshes.

`filterModels` keeps only models in both. When GitHub ships a model before pi.dev describes it,
the account entitles it but Pi has no transport adapter, thinking map, or pricing for it, so it
stays invisible. Hand-written entries in `~/.pi/agent/models.json` close that gap by cloning
metadata from the nearest sibling. During `sync`, the script queries Copilot's authenticated
`GET /models` catalogue and replaces sibling-derived context/output limits and reasoning levels
with the target model's live capabilities.

OpenCode reads `GET {baseUrl}/models` at runtime, so it lists such models immediately. That is the
whole difference — not a Pi bug and not a stale cache. Copilot can also advertise a context window
larger than the closest older sibling; never answer a context-limit question or hand-edit a derived
entry using only sibling metadata when the live catalogue is available.

## Resolve the interpreter first

`scripts/copilot-models.py` sits next to this file; resolve it relative to the skill directory. Use a
full interpreter path, never a remembered one:

```bash
py -0p                                  # Windows: pick a 3.12+ path from the list
command -v python3                      # macOS/Linux
```

Then run, for example:

```bash
"C:/path/to/python.exe" "scripts/copilot-models.py" report        # Windows
/usr/bin/python3 "scripts/copilot-models.py" report               # macOS/Linux
```

Python 3.12 or newer, stdlib only. The script needs `pi` on `PATH`.

## Commands

| Command | Does | Writes |
|---|---|---|
| `report` | Entitlement vs `pi --list-models` vs manifest. Lists missing ids, entries shadowing upstream, unmanaged entries, and upstream models the account is not entitled to. | nothing |
| `sync` | Adopts unmanaged entries, derives `entitled - visible`, overlays live `/models` capabilities, reconciles existing managed entries, cross-checks the adapter, writes `models.json`, re-lists, and live-tests each new model. | `models.json`, manifest |
| `prune` | Deletes a manifest-known entry when pi.dev now describes the id, or the account no longer entitles it. Never touches unmanaged entries. | `models.json`, manifest |
| `refresh` | `prune`, then `pi update --models`, then `sync`. This is the usual "bring it up to date" command. | all three |

Flags: `--dry-run` (print the plan, write nothing), `--no-smoke` (skip the live call), `--trust-family`
(accept the family adapter rule when it disagrees with the sibling's `api`).

## How to answer the common requests

- **"Refresh the Copilot models"** — `refresh --dry-run` first and show the user what would change;
  then `refresh` if they agree. If the gap is empty, say so and quote the entitlement count; do not
  re-derive by hand.
- **"Delete that model entry"** — `prune --dry-run` and show the reason for each candidate. Delete
  only ids the manifest knows. If the user names an unmanaged entry, remove it from
  `models.json` explicitly and say it was not script-managed.
- **"Which do I have that Pi cannot see"** — `report`, and read the MISSING block.
- **"Why does OpenCode show more"** — the section above; OpenCode reads the live endpoint.

## Guardrails

- Never print `access`, `refresh`, or `expires` from `auth.json`. The script also reads `access`
  only to authenticate `GET /models`; never log, persist, or include the token in errors.
- Never delete an entry that is absent from the manifest without explicit confirmation.
- Ask before a smoke test that would cover more than three models; each one spends a Copilot
  premium request.
- Do not hand-edit `models-store.json`. It is a cache owned by `pi update --models`.

## Reading the manifest

`~/.pi/agent/copilot-models.manifest.json` records one entry per script-managed model:
`origin` (`derived` or `pre-existing`), `sibling` (the model whose metadata was cloned),
`api`, `cost_source`, `capabilities_source`, `capabilities_checked_at`, `added_at`, `pi_version`,
and `live_ok`. Read it before answering questions about where a model's price or limits came
from: pricing is inherited and `cost_source` names the donor, while live context/output and
reasoning metadata is identified by `capabilities_source`.

## Troubleshooting

| Symptom | Meaning | Fix |
|---|---|---|
| Live call returns `400` / unsupported endpoint | wrong `api` adapter | flip between `openai-completions` and `openai-responses` for that entry, retest |
| Live call returns `401` / `403` | entry missing the Copilot headers | copy the `headers` block from any sibling |
| `sync` says a model is not listed after write | `models.json` did not parse, or the account is not entitled | run `pi --list-models copilot` and read the startup warning |
| Model stays missing after `sync` | id is not in `availableModelIds` | the account/plan does not include it; `pi update --models` refreshes entitlement |
| Context differs from the sibling | new model advertises different live limits | run `sync` and check `capabilities_source` plus `capabilities_checked_at` in the manifest |
| `report` shows SHADOWING entries | pi.dev now describes the id | run `prune` |
| `no sibling in the pi.dev catalog shares the family` | genuinely new family | add the entry by hand, then `sync` adopts it as `pre-existing` |
| `no availableModelIds cached` | entitlement cache missing on this machine | `pi auth login github-copilot`, then `pi update --models` |

## Upgrade path, if upstream keeps lagging

An extension could make all of this unnecessary: `pi.registerProvider("github-copilot", { ... })`
with `refreshModels`, using `ctx.modelRegistry.getProviderAuth("github-copilot")` for the token and
base URL, then building models from `GET {baseUrl}/models` — the OpenCode approach — mapping
`capabilities.limits`, `capabilities.supports.reasoning_effort`, and `billing.token_prices` onto Pi's
model fields. That removes `models.json` and the manifest, and it refreshes without a maintainer
publishing metadata.

It is not the default here because inference moves into the request path: the adapter choice would
be guessed on every session, `supported_endpoints` interpretation would need to be right, and a
mistake surfaces as a failed request rather than as a missing entry. Revisit it only if `report`
keeps showing misses for weeks at a time.
