# Scoring Service Operations Guide

Operations reference for the Dynamic UNL Scoring service on devnet and testnet.

## How the Pipeline Works

The scoring service evaluates PFT Ledger validators and publishes a signed Validator List (VL) that determines which validators are trusted for consensus. A single scoring round progresses through ten stages:

```
┌────────────────────────────────────────────────────────────────────┐
│                                                                    │
│  ┌──────────────┐   VHS validators   ┌────────────────┐            │
│  │              │◄── VHS topology ───│  External      │            │
│  │  1. COLLECT  │◄── /crawl IPs   ───│  Data Sources  │            │
│  │              │◄── ASN + GeoIP  ───│                │            │
│  └──────┬───────┘                    └────────────────┘            │
│         │ inputs/validator_evidence.json                           │
│         ▼                                                          │
│  ┌──────────────┐   anonymized       ┌────────────────┐            │
│  │  2. FREEZE   │── input package ──►│  IPFS + DB     │            │
│  └──────┬───────┘                    └────────────────┘            │
│         │ input_package_cid                                         │
│         ▼                                                          │
│  ┌──────────────┐   frozen request   ┌────────────────┐            │
│  │  3. SCORE    │── profiles ───────►│  Modal LLM     │            │
│  │              │◄── scores ─────────│  (Qwen3.6 27B) │            │
│  └──────┬───────┘                    └────────────────┘            │
│         │ outputs/validator_scores.json                            │
│         ▼                                                          │
│  ┌──────────────┐                                                  │
│  │  4. FORMULA  │── deterministic final scores from sub-scores     │
│  └──────┬───────┘                                                  │
│         │ outputs/final_scores.json                                │
│         ▼                                                          │
│  ┌──────────────┐                                                  │
│  │  5. SELECT   │── cutoff ≥ 40, max size, churn control           │
│  └──────┬───────┘                                                  │
│         │ outputs/selected_unl.json                                │
│         ▼                                                          │
│  ┌──────────────┐   manifests        ┌────────────────┐            │
│  │  6. VL SIGN  │◄── from RPC ───────│  postfiatd     │            │
│  │              │   secp256k1 sig    │  RPC node      │            │
│  └──────┬───────┘                    └────────────────┘            │
│         │ outputs/signed_validator_list.json → served at /vl.json  │
│         ▼                                                          │
│  ┌──────────────┐   pin directory   ┌────────────────┐             │
│  │              │──────────────────►│  Primary IPFS  │             │
│  │  7. IPFS     │   pin-by-CID      ├────────────────┤             │
│  │              │──────────────────►│  Pinata        │             │
│  └──────┬───────┘                   └────────────────┘             │
│         │ bundle.json + runtime/execution_manifest.json            │
│         ▼                                                          │
│  ┌──────────────┐   Contents API    ┌───────────────────────────┐  │
│  │  8. DISTRIB  │── commit VL ─────►│  postfiatorg.github.io    │  │
│  │              │                   │  → postfiat.org/*.vl.json │  │
│  └──────┬───────┘                   └───────────────────────────┘  │
│         │ github_pages_commit_url                                  │
│         ▼                                                          │
│  ┌──────────────┐   1-drop Payment   ┌────────────────┐            │
│  │  9. ON-CHAIN │── + memo ─────────►│  PFT Ledger    │            │
│  └──────┬───────┘                    └────────────────┘            │
│         │                                                          │
│         ▼                                                          │
│  ┌──────────────┐                                                  │
│  │  10. COMPLETE│── round finalized, all artifacts persisted       │
│  └──────────────┘                                                  │
│                                                                    │
│  Any stage failure → round marked FAILED                           │
│                                                                    │
└────────────────────────────────────────────────────────────────────┘
```

Normal rounds first publish a frozen input package, then score from that exact package. Final review artifacts are persisted in PostgreSQL and served via public API endpoints. Full rounds additionally pin the final audit bundle to IPFS before VL distribution. Dry-runs use a private `dry_run_id` namespace and admin-only artifact endpoints, so they do not consume public round numbers or appear in Explorer-facing round lists. If any public round stage fails, the round is marked `FAILED`. Failures before VL sequence confirmation release the reservation for reuse; failures after `VL_SIGNED` may leave the signed VL and confirmed sequence persisted for audit/debugging even though canonical GitHub Pages distribution did not complete.

**VL distribution path.** Validators consume their signed VL from `postfiat.org/{env}_vl.json`, which is served by GitHub Pages from `postfiatorg/postfiatorg.github.io`. Stage 8 `VL_DISTRIBUTED` uses the GitHub Contents API to commit the newly-signed VL to the repo at the configured path (`content/devnet_vl.json` or `content/testnet_vl.json`). Pages rebuilds within 1-2 minutes of the commit, which is well inside the configured `effective_lookahead_hours` for both deployed environments, so every validator's next poll-interval fetch (default 5 minutes) picks up the pending blob and caches it for simultaneous activation at the scheduled effective time. The scoring service also continues to serve a live copy at `/vl.json` on its own domain (`scoring-{env}.postfiat.org/vl.json`) for tooling and debugging, but validators do not consume this endpoint.

**Artifacts per round:**

| File | Contents |
|---|---|
| `bundle.json` | Bundle version, entrypoints, file hashes, gateway URLs, and DB-IP attribution |
| `inputs/validator_evidence.json` | Normalized validator evidence used to render the prompt, including keys/IPs for audit |
| `inputs/model_request.json` | Exact OpenAI-compatible request payload sent to the scoring model |
| `inputs/validator_map.json` | Anonymous prompt IDs mapped to validator master and signing keys |
| `inputs/diversity_inputs.json` | Per-validator country and provider-family counts and the resolved-endpoint total that diversity formula v1 reads (see `docs/DeterministicDiversity.md`) |
| `runtime/execution_manifest.json` | Model, runtime, request, code, collector exclusion policy and minimum safe version, and canonicalization contract for this execution |
| `outputs/model_response.json` | Raw unparsed model response consumed by the response parser |
| `outputs/validator_scores.json` | Parsed LLM output: advisory overall + 5 dimension scores, per-validator reasoning, network summary |
| `outputs/final_scores.json` | Deterministic final scores computed from the sub-scores by score formula v1, with the formula parameters; the scores selection consumes (see `docs/DeterministicFinalScore.md`). Since diversity formula v1 each entry also carries the model's advisory `model_diversity` and the computed `diversity` that fed the formula (see `docs/DeterministicDiversity.md`) |
| `outputs/selected_unl.json` | Selected UNL validators + alternates |
| `outputs/signed_validator_list.json` | Signed Validator List (v2 format, served at `/vl.json`); not present for dry-runs |
| `outputs/verification_hashes.json` | Canonical SHA-256 hashes for verifier-relevant output files present in the bundle |

Existing immutable rounds may still expose the previous flat file names. New
rounds use the staged bundle shape above.

---

## Environments

| | Devnet | Testnet |
|---|---|---|
| Scoring service | `scoring-devnet.postfiat.org` | `scoring-testnet.postfiat.org` |
| RPC node | `rpc.devnet.postfiat.org` | `rpc.testnet.postfiat.org` |
| VHS | `vhs.devnet.postfiat.org` | `vhs.testnet.postfiat.org` |
| Scoring host (SSH) | `root@<DEVNET_SCORING_HOST_IP>` | `root@<TESTNET_SCORING_HOST_IP>` |
| Cadence | Every 4 weeks (672 hours) | Weekly (168 hours) |
| VL effective lookahead | 0.5 hours | 1 hour |
| UNL max size | 3 | 25 |

---

## Trigger a Scoring Round

Rounds can be triggered manually via the admin endpoint or run automatically by the built-in scheduler.

**Manual trigger:**

Normal rounds require an explicit `reanchor` choice — the request is rejected with `400` and a short explanation when the flag is missing, before any lock acquisition or round work begins:

- `reanchor=false` — emergency/extra run: the round runs now and the automated schedule stays untouched. If the next scheduled round is close, it still fires at its planned time, so the two rounds can run back-to-back.
- `reanchor=true` — the schedule rebuilds around this trigger: the next automated round runs exactly one cadence after it. Use this when the manual round should replace the scheduled one or to move the standing weekly slot to a new time.

```bash
# Devnet — emergency run, schedule unchanged
curl -X POST "https://scoring-devnet.postfiat.org/api/scoring/trigger?reanchor=false" \
  -H "X-API-Key: <DEVNET_ADMIN_API_KEY>"

# Testnet — move the standing slot: next round exactly one cadence after this trigger
curl -X POST "https://scoring-testnet.postfiat.org/api/scoring/trigger?reanchor=true" \
  -H "X-API-Key: <TESTNET_ADMIN_API_KEY>"
```

Returns `202 Accepted` with `{"dry_run": false, "reanchor": <bool>, "status": "started"}`. The round runs in a background thread.

**Dry run (private review run, stops after UNL selection, stores admin-only artifacts, no VL signing or publishing):**

```bash
# Devnet
curl -X POST "https://scoring-devnet.postfiat.org/api/scoring/trigger?dry_run=true" \
  -H "X-API-Key: <DEVNET_ADMIN_API_KEY>"

# Testnet
curl -X POST "https://scoring-testnet.postfiat.org/api/scoring/trigger?dry_run=true" \
  -H "X-API-Key: <TESTNET_ADMIN_API_KEY>"
```

Returns `202 Accepted` with `{"dry_run": true, "dry_run_id": <ID>, "status": "started"}`. Dry-runs never touch the schedule, so `reanchor` is not required and is ignored if supplied. They do not reserve a public round number, reserve a VL sequence, sign a VL, pin to IPFS, update GitHub Pages, or publish an on-chain memo. They do store the same staged review bundle as normal rounds, without `outputs/signed_validator_list.json`, and they check that a manifest is available for every selected validator (RPC node first, then the service's own manifest store), recording the outcome as `manifest_check` (`from_rpc`, `from_store`, `missing`) on the dry-run row served by `GET /api/scoring/admin/dry-runs/{id}`. A non-empty `missing` list means the real round would fail at `VL_SIGNED`.

---

## Watch Progress

Poll the latest public round's status:

```bash
# Devnet
curl "https://scoring-devnet.postfiat.org/api/scoring/rounds?limit=1" | jq '.rounds[0].status'

# Testnet
curl "https://scoring-testnet.postfiat.org/api/scoring/rounds?limit=1" | jq '.rounds[0].status'
```

Expected full-round progression: `COLLECTING` → `INPUT_FROZEN` → `SCORED` → `SELECTED` → `VL_SIGNED` → `IPFS_PUBLISHED` → `VL_DISTRIBUTED` → `ONCHAIN_PUBLISHED` → `COMPLETE`

Dry-run status is private and available through the admin dry-run endpoints. Expected progression: `COLLECTING` → `SCORED` → `SELECTED` → `DRY_RUN_COMPLETE`

---

## Get Latest Round Detail

Returns the most recent round with all fields (round number, status, final bundle CID, memo tx hash, timestamps):

```bash
# Devnet
curl "https://scoring-devnet.postfiat.org/api/scoring/rounds?limit=1" | jq '.rounds[0]'

# Testnet
curl "https://scoring-testnet.postfiat.org/api/scoring/rounds?limit=1" | jq '.rounds[0]'
```

---

## Inspect Results

The round detail endpoint uses the database `id` field. Audit trail file endpoints use `round_number`.

**Round detail:**

```bash
# Devnet
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<ID> | jq

# Testnet
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<ID> | jq
```

**Current UNL (from the last successful round):**

```bash
# Devnet
curl https://scoring-devnet.postfiat.org/api/scoring/unl/current | jq

# Testnet
curl https://scoring-testnet.postfiat.org/api/scoring/unl/current | jq
```

**Signed Validator List:**

```bash
# Devnet
curl https://scoring-devnet.postfiat.org/vl.json | jq

# Testnet
curl https://scoring-testnet.postfiat.org/vl.json | jq
```

---

## Audit Trail Files

Each public scoring round's final evidence chain is available via HTTPS fallback. Replace `<N>` with the public round number.

```bash
# Devnet
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/bundle.json | jq
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/inputs/model_request.json | jq
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/runtime/execution_manifest.json | jq
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/outputs/model_response.json | jq
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/outputs/validator_scores.json | jq
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/outputs/selected_unl.json | jq
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/outputs/verification_hashes.json | jq

# Testnet
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/bundle.json | jq
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/inputs/model_request.json | jq
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/runtime/execution_manifest.json | jq
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/outputs/model_response.json | jq
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/outputs/validator_scores.json | jq
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/outputs/selected_unl.json | jq
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/outputs/verification_hashes.json | jq
```

Frozen input package files are available under the `/input/` namespace and do not contain model outputs:

```bash
# Devnet
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/input/bundle.json | jq
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/input/inputs/model_request.json | jq
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N>/input/runtime/execution_manifest.json | jq

# Testnet
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/input/bundle.json | jq
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/input/inputs/model_request.json | jq
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N>/input/runtime/execution_manifest.json | jq
```

Dry-run artifacts are private. Replace `<ID>` with the `dry_run_id` returned by the trigger response.

```bash
# Devnet
curl https://scoring-devnet.postfiat.org/api/scoring/admin/dry-runs/<ID> \
  -H "X-API-Key: <DEVNET_ADMIN_API_KEY>" | jq
curl https://scoring-devnet.postfiat.org/api/scoring/admin/dry-runs/<ID>/bundle.json \
  -H "X-API-Key: <DEVNET_ADMIN_API_KEY>" | jq

# Testnet
curl https://scoring-testnet.postfiat.org/api/scoring/admin/dry-runs/<ID> \
  -H "X-API-Key: <TESTNET_ADMIN_API_KEY>" | jq
curl https://scoring-testnet.postfiat.org/api/scoring/admin/dry-runs/<ID>/bundle.json \
  -H "X-API-Key: <TESTNET_ADMIN_API_KEY>" | jq
```

---

## Verify via IPFS

For full rounds, the frozen input CID is in the round detail response (`input_package_cid` field), and the final IPFS audit bundle CID is in `final_bundle_cid` and in the on-chain memo. Both pinned directories are pinned to the primary IPFS node and Pinata for redundancy. Because `bundle.json` is part of each pinned directory, it does not self-reference the root CID; use the round record or memo as the CID source of truth. Dry-runs are intentionally not pinned to IPFS.

```
# Primary gateway
https://ipfs-testnet.postfiat.org/ipfs/<CID>

# Pinata public gateway
https://gateway.pinata.cloud/ipfs/<CID>
```

To fetch a specific file from the pinned directory:

```
https://ipfs-testnet.postfiat.org/ipfs/<CID>/outputs/validator_scores.json
https://ipfs-testnet.postfiat.org/ipfs/<CID>/outputs/verification_hashes.json
https://gateway.pinata.cloud/ipfs/<CID>/bundle.json
```

---

## Verify On-Chain Memo

The memo transaction hash is in the round detail response (`memo_tx_hash` field). Look it up via RPC:

```bash
# Devnet
curl -X POST https://rpc.devnet.postfiat.org \
  -d '{"method":"tx","params":[{"transaction":"<TX_HASH>"}]}' | jq '.result.Memos'

# Testnet
curl -X POST https://rpc.testnet.postfiat.org \
  -d '{"method":"tx","params":[{"transaction":"<TX_HASH>"}]}' | jq '.result.Memos'
```

The memo data (hex-decoded) contains `{"final_bundle_cid":"<CID>","round_number":<N>,"type":"pf_dynamic_unl","vl_sequence":<N>}`. Historical Phase 1 memos used `ipfs_cid` for the same final bundle CID value.

---

## Tail Live Logs

Stream the scoring service container logs during a round for real-time progress and error visibility:

```bash
# Devnet
ssh root@<DEVNET_SCORING_HOST_IP> "docker logs -f dynamic-unl-scoring-scoring-1"

# Testnet
ssh root@<TESTNET_SCORING_HOST_IP> "docker logs -f dynamic-unl-scoring-scoring-1"
```

---

## Diagnose Failed Rounds

If a round shows `status: FAILED`, check the error message:

```bash
# Devnet
curl https://scoring-devnet.postfiat.org/api/scoring/rounds/<N> | jq '.error_message'

# Testnet
curl https://scoring-testnet.postfiat.org/api/scoring/rounds/<N> | jq '.error_message'
```

For more detail, check the container logs:

```bash
# Devnet
ssh root@<DEVNET_SCORING_HOST_IP> "docker logs dynamic-unl-scoring-scoring-1 2>&1 | tail -80"

# Testnet
ssh root@<TESTNET_SCORING_HOST_IP> "docker logs dynamic-unl-scoring-scoring-1 2>&1 | tail -80"
```

Common failure points:
- **Modal cold start timeout** — the LLM endpoint takes ~2-3 minutes to cold-start if idle for 20+ minutes. The scoring request has a 35-minute timeout, so this should resolve on its own. If it doesn't, check Modal dashboard.
- **Modal proxy auth missing** — the scoring service reads `MODAL_KEY` and `MODAL_SECRET` from its runtime `.env`, which the deploy workflow writes from GitHub secrets. If either value is missing, scoring fails before sending an unauthenticated request to Modal. For direct Modal debugging with `scripts/query.py` or `scripts/score_validators.py`, put both variables in the repository `.env` or export both in the shell so the helper sends `Modal-Key` and `Modal-Secret`.
- **IPFS pin failure** — check IPFS credentials and node reachability.
- **GitHub Pages push failure** — the `VL_DISTRIBUTED` stage retries transient 5xx, network errors, and SHA conflicts with exponential backoff (4xx including rate limits fail fast). Persistent failure points: expired or revoked `GITHUB_PAGES_TOKEN`, SHA conflict with a concurrent commit to the repo, or 4xx from invalid repo/branch/path configuration. Check the service logs for the Contents API response body, then verify the PAT is current under the `postfiat-scoring-bot` account's fine-grained token list. The round fails before the on-chain memo is submitted, so no transaction is spent on a failed Pages publish.
- **On-chain memo failure** — check wallet balance (`server_info` on the RPC node) and memo destination account reserve (needs 10+ PFT).
- **VHS returns no data** — check VHS crawler is running: `ssh root@<VHS_HOST> "docker logs vhs-crawler 2>&1 | tail -20"`.
- **Too few known endpoints resolved** — the error reads `COLLECTING: only N of M validators with a known endpoint resolved at it`. Most validators that were located in earlier rounds did not answer at their stored address, so the `/crawl` probes from this host are failing or the stored endpoints are wrong; scoring on that evidence would give nearly every validator the unknown-endpoint diversity score. Check the failed round's `crawl_probes` rows in `raw_evidence` (archived before the check), the service log for the probe warnings, and outbound connectivity from the scoring host to port 2559; fix the cause, then trigger the round again with `reanchor=false`. See Known Validator Endpoints.

Failures before `VL_SIGNED` do not consume VL sequence numbers. Failures after `VL_SIGNED` may already have confirmed a sequence number, even if later GitHub Pages or on-chain publication fails.

---

## Distribution Failure Playbook

When a round fails at `VL_DISTRIBUTED` because GitHub itself is unavailable (5xx after the bounded retries — distinct from the PAT-expiry and configuration causes listed above), the response is an operator decision, not an automatic recovery. This section standardizes that decision.

### What the failure leaves behind

- The canonical `postfiat.org/{env}_vl.json` is untouched — validators keep the previously published VL, which stays valid (500-day expiration). Nothing partial ever publishes.
- The round's frozen input package and final audit bundle are already pinned: `input_package_cid` and `final_bundle_cid` are populated on the round detail.
- When the round announced (announcement emission is best-effort), its announcement memo was spent at `INPUT_FROZEN`; the final `pf_dynamic_unl` receipt was never submitted — the stage fails before the memo by design.
- Validator commit-reveal is independent of Pages: sidecars that committed and revealed verify normally, and the round's convergence report can still seal and anchor on chain despite the failure.
- The VL sequence reserved at `VL_SIGNED` is released by the failure — confirmation happens only after the Pages commit succeeds — so the next signed VL reuses the same number, which is still strictly greater than the canonical sequence. The failed round's row keeps the released number in its `vl_sequence` field for audit.
- The schedule slot is consumed: the next automatic round is a full cadence period away, not a quick retry.

### Decision procedure

First confirm the cause really is GitHub-side: the Contents API response body in `error_message`, plus the incident record at `https://www.githubstatus.com/api/v2/incidents.json`. A PAT or configuration problem is fixed per the diagnosis bullet above instead — no decision needed.

Then verify what is actually live at the canonical URL — a commit whose success response was lost is retried as a transient error, so in rare cases the write can have landed even though the round failed. Decode the blob and confirm its sequence still matches the previous round before deciding anything:

```bash
curl -s https://postfiat.org/<env>_vl.json | jq -r '.blobs_v2[0].blob' | base64 -d | jq '.sequence'
```

Then diff the failed round's selection against what is live:

```bash
curl -s https://scoring-<env>.postfiat.org/api/scoring/rounds/<N>/outputs/selected_unl.json | jq -S '.unl'
curl -s https://scoring-<env>.postfiat.org/api/scoring/unl/current | jq -S '.unl'
```

Choose one of three responses:

- **Identical or immaterial difference → wait.** The failed round changed nothing worth publishing; the next scheduled round supersedes it. Verify GitHub is healthy before that round fires.
- **Material difference → republish the failed round's UNL** once GitHub is healthy, via the from-round override (see Emergency Operations → Rollback to a historical round). This works for a `VL_DISTRIBUTED`-failed round: the endpoint requires only the stored selected-UNL artifact, which exists because the audit bundle was stored at `IPFS_PUBLISHED` — before distribution runs (a round failed at an earlier stage would 404 here). Use the `id` field from the round detail response as the path parameter — it is the database id, not necessarily the round number — and choose `effective_lookahead_hours` per the lookahead guidance below. The republish carries override provenance (`pf_dynamic_unl_override` memo, `inference_performed: false` in the manifest), an intentionally visible manual act; when the failed round's convergence report sealed valid, cite that in the override `reason` — the republished UNL is then a network-verified result. This is the right choice especially when the failed round would have removed a degraded or misbehaving validator: do not leave it seated for a full cadence period because of a third-party outage.
- **Evidence has gone stale → run a fresh round** with `POST /api/scoring/trigger` and an explicit `reanchor` choice (`true` if it replaces the scheduled round, `false` to leave the schedule untouched). A new round always collects fresh evidence and freezes a new input package; there is deliberately no mechanism to re-run a round from an old frozen package — the on-chain announcement binds each commit-reveal cycle to its own package.

---

## Refresh the ASN Routing Table

Validator IPs are resolved to providers with the pyasn table in `data/asn/` (`ipasn_<date>.dat` plus `asnames.json`), built from a public RouteViews snapshot. Prefix allocations move, and an IP the table does not know gets no provider, which diversity formula v1 scores as an unknown axis (10 points instead of up to 50). The collector logs `validator IP(s) could not be mapped to an ASN ... refresh the ASN table` when that happens.

The `refresh-asn-table.yml` workflow runs on the first of every month (and on demand from the Actions tab): it downloads the latest snapshot, converts it, refreshes the AS names, swaps the dated file in, updates every reference, and opens a pull request. It pushes and opens the pull request as the `dynamic-unl-scoring-asn-refresh` GitHub App (secrets `ASN_REFRESH_APP_CLIENT_ID` and `ASN_REFRESH_APP_PRIVATE_KEY`), because pull requests opened with the default workflow token never trigger CI and so can never pass the required checks. To rotate the key, generate a new private key on the App's settings page, replace the `ASN_REFRESH_APP_PRIVATE_KEY` secret, and delete the old key. Review and merge the pull request, then deploy devnet and testnet as usual, not while a round is between input freeze and publication. `python scripts/refresh_asn_table.py` does the same by hand.

---

## Known Validator Endpoints

A node's `/crawl` page names its validator key without proving it, so any node can claim any validator. The collector therefore remembers the address each validator was first resolved at in the `validator_endpoints` table and applies these rules when it resolves endpoints:

- A validator with a stored address resolves only when that address claims it. A claim from any other address is ignored, and the validator is unresolved for the round if its stored address does not claim it.
- A validator without a stored address resolves when exactly one address claims it; a public round then stores that address. When several addresses claim it, it stays unresolved and nothing is stored.
- The stored addresses of the round's validators are probed first, whether or not the topology lists them, then the topology's addresses, up to 500 in total. So a broken or padded topology cannot hide a validator that is already located; it can only keep validators without a stored address unresolved.
- Only public IPv4 addresses are probed, in one canonical spelling, always on the peer port, each address once and 16 at a time. A probe has a 30 second wall-clock limit and reads at most 1 MB of uncompressed body; redirects are not followed, and a node whose answer fails in any way counts as unreachable.

Dry-runs read the table but never write to it.

Collection fails when fewer than `ENDPOINT_CONFIRMATION_MIN_RATIO` (default `0.5`) of the validators that have a stored address and a VHS 24-hour agreement score above zero resolved at it. When fewer than 10 validators have such a score, for example while VHS has no agreement data, every validator with a stored address counts instead. The check applies once at least 10 validators count, so a small network is not failed by one closed peer port; the service logs a warning when it skips the check for that reason. The round's raw evidence is archived before the check, so a failed round keeps the topology and probe results it saw. `0` disables the check; use that only for a round where a mass move is expected and confirmed. The default lives in the code: to change it, add `ENDPOINT_CONFIRMATION_MIN_RATIO` to the `.env` block of the deploy workflow, next to `MINIMUM_SAFE_VERSION`.

Two limits remain. The first address that alone claims a validator without a stored address is trusted, so an empty table gives no protection: seed it right after this table is first deployed to an environment, before the next public round. And a validator that really moves is unresolved until its row is corrected. Delete the row and the next public round stores the address it then resolves at:

```bash
# List the stored endpoints
ssh root@<SCORING_HOST_IP> "docker exec dynamic-unl-scoring-postgres-1 psql -U postgres -d dynamic_unl_scoring -c \"SELECT master_key, ip, learned_round, created_at FROM validator_endpoints ORDER BY master_key\""

# Forget one validator's endpoint after a confirmed move
ssh root@<SCORING_HOST_IP> "docker exec dynamic-unl-scoring-postgres-1 psql -U postgres -d dynamic_unl_scoring -c \"DELETE FROM validator_endpoints WHERE master_key = '<MASTER_KEY>'\""
```

Before deleting, confirm the move: the old address is gone from the topology, and only the new address claims the validator in the latest round's `crawl_probes` evidence.

To seed the table from a round whose evidence is known to be clean, copy that round's resolved addresses into it. Stored addresses are never replaced, and a stored value that is not a public IPv4 address is ignored with a warning:

```sql
INSERT INTO validator_endpoints (master_key, ip, learned_round)
SELECT validator->>'master_key', validator->>'ip', round_number
FROM input_package_files, jsonb_array_elements(content->'validators') AS validator
WHERE round_number = <ROUND_NUMBER>
  AND file_path = 'inputs/validator_evidence.json'
  AND validator->>'ip' IS NOT NULL
ON CONFLICT (master_key) DO NOTHING;
```

---

## Raise the Minimum Safe Version

`MINIMUM_SAFE_VERSION` is the oldest `postfiatd` release without a known security hole. The collector compares every validator's `server_version` against it and writes the result into the validator's evidence as `fails_minimum_safe_version`; since scoring prompt v11 the model sets the software sub-score of every validator that fails it to 0. The validator is still scored, stays visible in the round, and can still hold a UNL seat when too few safe validators exist to fill the list, so the rule never shrinks the UNL. A validator that reports no readable version cannot be shown to be safe, so it fails the minimum too. An empty value disables the rule.

Raise it after every `postfiatd` release that closes a security hole:

1. Change `MINIMUM_SAFE_VERSION` in `.github/workflows/deploy-devnet.yml` and `.github/workflows/deploy-testnet.yml`, and in the `.env.devnet` / `.env.testnet` reference files. The value must be a plain release number such as `1.0.8`; the service refuses to start on anything else.
2. Merge to the environment branch. The deploy workflow writes the new value into the host's `.env` and recreates the container.
3. Run a dry run (`POST /api/scoring/trigger?dry_run=true`, see Trigger a Scoring Round) and check how many seats would change before the next scheduled round.

Each round records the value it ran with in `runtime/execution_manifest.json` under `code.collector.parameters.minimum_safe_version` (`null` when disabled).

---

## Operational Notes

**Modal cold start:** The LLM runs on Modal serverless with a 20-minute scaledown window. The first round after idle takes ~2-3 minutes for model weights to load. Subsequent rounds within the window complete in ~15-30 seconds.

**Modal proxy auth:** Scoring API callers only use the scoring service admin key. They do not send Modal auth headers. The scoring service authenticates to Modal internally with `MODAL_KEY` and `MODAL_SECRET`; local direct-endpoint scripts read those same variable names from `.env` or the shell environment when you need to test Modal itself.

**Scoring cadence:** The built-in scheduler checks every 5 minutes whether the persisted `round_schedule.next_due_at` timestamp has been reached. When a scheduled round starts, the timestamp advances by whole cadence periods (default: 168 hours = weekly) until it is in the future, so a round's own duration never shifts the schedule, a failed round still consumes its slot, and after downtime at most one catch-up round runs before the schedule snaps back to its fixed phase. Dry-runs and admin override rounds never touch the schedule; manual triggers require the explicit `reanchor` flag described above. The timestamp is seeded on the first post-deploy check from the legacy last-attempt + cadence formula (a scheduling no-op) and is visible as `scheduler.next_due_at` on `/api/scoring/health`. Changing `SCORING_CADENCE_HOURS` takes effect at the next advance; trigger with `reanchor=true` to apply a new cadence immediately. The first check happens after `SCHEDULER_STARTUP_DELAY_SECONDS` plus the 5-minute check interval.

**Validator manifests:** VL signing needs each selected validator's manifest. The service asks the RPC node (`RPC_URL`) first and remembers every answer in the `validator_manifests` table; when the node has no manifest for a selected validator it falls back to the stored copy and logs a warning naming the round and the keys (`signing with stored manifests for ...`). If the node is unreachable the service resolves from the store only, after a single probe, instead of timing out per key. A round fails at `VL_SIGNED` only when neither source has a manifest. Since postfiatd 1.0.6 nodes keep only a bounded set of manifests for validators outside their list and drop them on restart, so this fallback is what keeps a newly selected candidate signable; the store is refreshed with every validator seen at collection time. A dry run reports the same check as `manifest_check`.

**Round numbers vs VL sequence numbers:** Public round numbers increment on every public attempt (including failures). Dry-runs use private `dry_run_id` values instead. A round's `vl_sequence` field is `null` until the `VL_SIGNED` stage completes. If a round fails before `VL_SIGNED`, the reserved sequence is released. If a round fails after `VL_SIGNED`, the sequence may already be confirmed.

**Health check:**

```bash
# Devnet
curl https://scoring-devnet.postfiat.org/health

# Testnet
curl https://scoring-testnet.postfiat.org/health
```

Returns `{"status":"ok"}` when the service is running and the database is connected.

---

## Emergency Operations

The scoring service exposes two admin-guarded override endpoints that publish a signed VL without running the automated pipeline. They are for foundation use only while the foundation remains the sole publisher. Every invocation writes a staged IPFS bundle whose execution manifest has `round.kind = "override"`, `round.inference_performed = false`, and an `override` object with the operator-supplied type and reason. The on-chain memo uses the distinct type `pf_dynamic_unl_override`.

Both endpoints reuse the `X-API-Key: <ADMIN_API_KEY>` auth header, respect the same PostgreSQL advisory lock as the automated scheduler (so overrides never race a scheduled round), and consume the next VL sequence from the `vl_sequence` reserve/confirm/release path.

### Emergency republish with an explicit UNL

Use this when the automated scoring output is unusable or when the first-round seed / parity transition requires a specific validator set.

```bash
# Devnet example — republish the current 4-validator foundation set
curl -X POST https://scoring-devnet.postfiat.org/api/scoring/admin/publish-unl/custom \
  -H "X-API-Key: <DEVNET_ADMIN_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "master_keys": [
      "nHUDXa2bH68Zm5Fmg2WaDSeyEYbiqzMLXussLMyK3t6bTCNiHKY2",
      "nHBgo2xSUVPy4zsWb1NM7CYmyYeobx7Swa3gFgoB55ipuyJwRdKX",
      "nHBg5iGpnvmbckhEUkY1oTnNqr8RbzRwKyW8x5NoGJYPVT4iS7um",
      "nHBXSCTwVUbvZg5EAZsXXTtads2ZVd8UwLsuniGcLBgH9pP8EeBc"
    ],
    "reason": "Devnet parity transition — seed VL matching the static UNL",
    "effective_lookahead_hours": 0
  }'
```

Returns `202 Accepted` with the synthetic round number. Poll the rounds endpoint to confirm the seven-stage pipeline completed:

```bash
curl "https://scoring-devnet.postfiat.org/api/scoring/rounds?limit=1" | jq '.rounds[0] | {round_number, status, override_type, override_reason, vl_sequence, final_bundle_cid, memo_tx_hash}'
```

The response should show `override_type: "custom"` and a populated `final_bundle_cid` and `memo_tx_hash`.

### Rollback to a historical round

Use this when a recently-published automated round must be superseded by the known-good UNL from a previous completed round. Because the VL sequence is monotonically increasing, the rollback blob is issued with the next sequence number (not the historical round's sequence). Validators accept it because it is strictly newer.

```bash
# Rollback the current testnet UNL to whatever was published in round 41
curl -X POST https://scoring-testnet.postfiat.org/api/scoring/admin/publish-unl/from-round/41 \
  -H "X-API-Key: <TESTNET_ADMIN_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "reason": "Rolling back round 43 — anomalous LLM reasoning on validator nHxyz",
    "effective_lookahead_hours": 0.5
  }'
```

For fast rollback of a blob that is still pending (lookahead has not yet elapsed on the offending round), use `effective_lookahead_hours: 0` in the request so the rollback activates immediately rather than waiting for the configured lookahead.

### Choosing the lookahead parameter

| Scenario | `effective_lookahead_hours` |
|---|---|
| Automated weekly round | Environment config (`0.5` devnet, `1` testnet) |
| Devnet parity-transition seed VL (static UNL → URL mechanism) | 0 |
| First testnet live round | 0.5 |
| Rollback of a round whose activation window has already passed | Environment config (`1` testnet) |
| Rollback of a round that is still pending (supersede before activation) | 0 |

### Dry-run exercise (required before declaring Phase 1 complete)

Both endpoints must be invoked at least once against a non-production-impacting target before Phase 1 is declared complete. The payloads below are safe on devnet: the custom endpoint republishes the current UNL unchanged, and the rollback endpoint replays the previous completed round.

```bash
# Look up the current UNL and an earlier completed round to target
curl -s https://scoring-devnet.postfiat.org/api/scoring/unl/current | jq
curl -s "https://scoring-devnet.postfiat.org/api/scoring/rounds?limit=5" | jq '.rounds[] | {round_number, status}'

# Invoke both endpoints with the values gathered above, then confirm
# override_type, final bundle CID, and memo transaction via the round detail query
```

---

## GitHub Pages PAT Rotation

The `VL_DISTRIBUTED` stage authenticates to the GitHub Contents API with a fine-grained PAT issued under the `postfiat-scoring-bot` service account. The PAT has a maximum lifetime of one year and must be rotated before expiration. Failure to rotate will cause every scoring round to fail at the `VL_DISTRIBUTED` stage once the token expires.

**Rotation checklist (perform ~60 days before current expiration):**

1. Log in as `postfiat-scoring-bot` on GitHub. Generate a new fine-grained PAT. Repository access: **only** `postfiatorg/postfiatorg.github.io`. Repository permissions: `Contents: Read and write`. Expiration: 1 year.
2. Update the scoring service's deployment secrets:
   - Replace `DEVNET_GITHUB_PAGES_TOKEN` in the `deploy-devnet.yml` workflow's secrets.
   - Replace `TESTNET_GITHUB_PAGES_TOKEN` in the `deploy-testnet.yml` workflow's secrets.
3. Trigger both deploy workflows to redeploy the scoring service with the new token.
4. Trigger an admin override republish of the current UNL on each environment to verify the new token authenticates successfully against the Contents API. A successful `VL_DISTRIBUTED` stage in the round detail response confirms rotation.
5. Revoke the old PAT from the `postfiat-scoring-bot` token list.
6. Update the calendar reminder to ~60 days before the new expiration.

If a rotation is missed and the token expires, rounds fail at `VL_DISTRIBUTED`. Rotate the PAT, redeploy, and use the admin override endpoint to republish the current UNL manually (the override path goes through the same `VL_DISTRIBUTED` stage with the new credentials).

---

## Publisher Key Rotation (Skeleton)

A full rotation procedure will be detailed before Phase 2. This section captures the invariants that any future rotation must respect.

Postfiatd rejects blobs signed by a publisher key that is not in the validator's `[validator_list_keys]` configuration. The rejection is silent (no loud error) — the validator simply continues trusting whichever prior VL it has cached until that VL's `validUntil` elapses, at which point consensus halts (see expired-list recovery below). For this reason, a key rotation is operationally hazardous on any network with validators the foundation does not control (testnet onward).

The only safe rotation pattern is the multi-publisher overlap:

1. Generate a new publisher key pair via `validator-keys create_keys` + `validator-keys create_token`. Load the new token into the scoring service's secret store alongside the existing one.
2. Announce the rotation to community validator operators with a coordinated window of at least 2 weeks.
3. Ship a postfiatd config update that adds the new publisher master key to `[validator_list_keys]` alongside the existing key. During the overlap, `[validator_list_threshold]` remains at 0 (auto-computed: 1 when there are <3 keys), so a blob from either publisher is accepted.
4. For the duration of the overlap window, the scoring service signs each VL twice — one blob with each publisher — and emits both in the same `blobs_v2` array. This ensures a validator with either key configured accepts the VL.
5. After the overlap window and confirmation that every cooperating validator has picked up the new key, ship a second postfiatd config update that removes the old publisher master key. The scoring service switches to single-publisher signing with the new key.
6. Retire the old publisher key material from the secret store.

Skip any step and you create a silent-rejection failure mode that cannot be diagnosed from a validator's logs without explicit search.

---

## Recover From an Expired VL

If the scoring service's publication path is offline long enough for the current VL's `validUntil` to pass on a validator, that validator invokes `setUNLBlocked()` and halts consensus, serving `warnRPC_EXPIRED_VALIDATOR_LIST` on RPC responses. Postfiatd does not silently fall back to the local `[validators]` block — the local list is additive into `keyListings_` and trust requires the list threshold to be met.

The default `VL_EXPIRATION_DAYS` is 500, which gives a very large margin. An expiration is therefore either the result of deliberately shortening the window or a sustained service outage.

**Diagnose:**

```bash
# Check whether any RPC node is serving the expired-VL warning
curl -X POST https://rpc.testnet.postfiat.org \
  -d '{"method":"server_info"}' | jq '.result.info.warnings // empty'
```

A `warning: "This server needs to update its list of trusted validators"` entry confirms the expiration. Check the latest VL's `expiration` field via `/vl.json` to identify when it lapsed.

**Recover:**

1. Bring the scoring service back online and confirm `/health` returns `ok`.
2. Republish a VL with the current known-good UNL via the custom admin endpoint with `effective_lookahead_hours: 0` so it activates immediately:
   ```bash
   curl -X POST https://scoring-testnet.postfiat.org/api/scoring/admin/publish-unl/custom \
     -H "X-API-Key: <TESTNET_ADMIN_API_KEY>" \
     -H "Content-Type: application/json" \
     -d '{
       "master_keys": [...current-UNL...],
       "reason": "Recovery from expired VL",
       "effective_lookahead_hours": 0,
       "expiration_days": 500
     }'
   ```
3. Within the validators' next 5-minute poll interval, the new blob is fetched, accepted, and activated. Consensus resumes.

**Prevent:** keep `VL_EXPIRATION_DAYS` at the default 500, monitor the scoring service's scheduler, and ensure the weekly round publishes a fresh blob with a rolling expiration.
