# pi-copilot-models

Keep GitHub Copilot models that [pi](https://github.com/earendil-works/pi) cannot see yet usable,
with a record of where each one's metadata came from.

```bash
pi install git:github.com/fatbigvictor/pi-copilot-models
```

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

## Commands

| Command | Does | Writes |
|---|---|---|
| `report` | Entitlement vs `pi --list-models` vs the manifest | nothing |
| `sync` | Derives entries for `entitled - visible`, cross-checks the adapter, writes them, then live-tests each one | `models.json`, manifest |
| `prune` | Deletes a managed entry when pi.dev now describes it, or the account no longer entitles it | `models.json`, manifest |
| `refresh` | `prune`, then `pi update --models`, then `sync` | all three |

Flags: `--dry-run`, `--no-smoke`, `--trust-family`.

## Provenance

`~/.pi/agent/copilot-models.manifest.json` records, per managed model, the `sibling` whose metadata was
cloned, the `api` adapter, `cost_source`, `pi_version`, and whether a live call succeeded. Prune only
ever deletes entries the manifest knows, so hand-written entries are never touched.

Inherited pricing is the known weak point: a copied cost never affects what is sent, only the money
shown in the footer, and `cost_source` names the model it came from.

## Why not an extension

An extension could build Copilot models from the live endpoint — the OpenCode approach — and retire
`models.json` entirely. It is not the default here because inference would move into the request path:
the adapter choice would be guessed every session, and a mistake surfaces as a failed request instead
of a missing entry. The skill records that upgrade path for the day `report` keeps showing misses.

## Requirements

- `pi` on `PATH` (the script reads `pi --list-models` and `pi update --models`)
- Python 3.12 or newer, stdlib only
- A Copilot login: `pi auth login github-copilot`, then `pi update --models` once so the entitlement
  cache exists
