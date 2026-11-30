# Unified `bnkctl` Dynamic FAR Release Migration Spec

Handoff specification for migrating `<bnkctl-repo-root>` (the unified Go CLI across `cmd/bnkctl`, `cmd/awsbnkctl`, `cmd/azrbnkctl`, and `cmd/gkebnkctl`) to zero-pinning dynamic release discovery aligned with `bnk-forge`, `bnk-forge-catalog-shared`, and `bnk-forge-catalog-aws-eks`.

> Scope note for executing agent: Work only inside `<bnkctl-repo-root>` on a dedicated branch. Do not modify `bnk-forge` or legacy per-cloud repos unless requested.

---

## 1. Verified Live FAR Ground Truth (`repo.f5.com`)

Verified live via OCI Distribution v2 against `repo.f5.com/v2/release/f5-bigip-k8s-manifest/tags/list` and chart pull:

| Selector / Track | Resolved Manifest Tag | Canonical `releases[0].version` | `f5-lifecycle-operator` | Notes |
| --- | --- | --- | --- | --- |
| `2.4` / `latest` | `2.4.3-3.3175.0-0.0.671` (or `2.4.3`) | `2.4.3` | `v2.30.0-0.11.8` | Latest GA in 2.4 track (`CWC 0.92.22-0.0.41`, `f5ingress v15.1016.2-0.9.79`, `f5-tmm/f5-dpf 15.1016.2-0.9.79`, `FIC v1.10.5-0.0.19`, `CRDs 14.91.12-0.19.4`, `f5-cert-manager 0.27.9-0.0.10`, `f5-dssm 1.81.14-0.0.30`). |
| `2.4.2` | `2.4.2-3.3175.0-0.0.608` | `2.4.2` | `v2.30.0-0.11.4` | Maintenance patch; superseded by `2.4.3`. |
| `2.4.1` | `2.4.1-3.3175.0-0.0.527` (or `2.4.1`) | `2.4.1` | `v2.30.0-0.11.4` | Superseded by `2.4.3` cumulative fixes. |
| `2.4.0` | `2.4.0-3.3075.0-0.0.107` | `2.4.0` | `v2.30.0-0.5.2` | Initial 2.4 GA. |
| Non-existent | `2.4.1-3.2850.1-0.0.9` / `v2.30.1-0.0.8` / `2.4.4` / `2.5.0` | Does not exist | Does not exist | Pre-GA/stale pins that must be removed everywhere. |

---

## 2. Tech Debt Identified in `<bnkctl-repo-root>`

1. **`pkg/bnk/manifest.go`**:
   - Hardcoded `KnownReleases` map pins `2.4.1` -> `v2.30.1-0.0.8` (does not exist on FAR) and carries a fabricated `2.5.0` entry (`v2.40.0-...` / nonexistent tag).
   - Tag listing / probing shells out or relies on static fallbacks rather than pure-Go HTTPS OCI v2 calls.
   - `ParseReleaseManifest` / `Probe` flows need to handle both full build tags (`2.4.3-3.3175.0-0.0.671`) and short GA tags (`2.4.3`), and normalize `releases[0].version` (`2.4.3`) for `CNEInstance.spec.manifestVersion`.
2. **`pkg/release/releases.yaml` & `kit/platform/releases/*.env`**:
   - Contains stale pre-GA `2.4.1` chart versions (`v2.30.1-0.0.8`) and unverified `2.5.0` release definitions.
   - Treated as authoritative BOMs instead of optional offline air-gapped cache snapshots generated from real FAR manifest charts.
3. **Credential Shape Handling**:
   - FAR credentials arrive in three real-world forms:
     - Format A: base64-encoded GCP Service Account JSON (`_json_key_base64` username, base64 password).
     - Raw SA JSON: unencoded `{"type": "service_account", "private_key": ...}` -> normalize cleanly to `_json_key_base64` + base64 payload without whitespace/newlines.
     - Format B: base64 or raw Docker config JSON (`{"auths": {"repo.f5.com": {"auth": "..."}}}` or `username`/`password`).
4. **`<bnkctl-repo-root>/AGENTS.md`**:
   - Needs explicit `NEVER` rules preventing re-introduction of fake versions or static BOM pinning.

---

## 3. Implementation Plan for `<bnkctl-repo-root>`

### Step A: Remove Hardcoded Pins & Fabricated Releases
1. Update `pkg/bnk/manifest.go`:
   - Delete `2.5.0` and `v2.30.1-0.0.8` / `2.4.1-3.2850.1-0.0.9` from any fallback tables.
   - Default BNK track selector to `"2.4"` (which resolves to newest stable `2.4.x` GA tag on FAR, currently `2.4.3`).
2. Update `pkg/release/releases.yaml` and `kit/platform/releases/`:
   - Remove `2.5.0` and replace `v2.30.1-0.0.8` with real verified `2.4.3` (`FLO v2.30.0-0.11.8`, `manifest 2.4.3-3.3175.0-0.0.671`) and `2.4.1` (`FLO v2.30.0-0.11.4`, `manifest 2.4.1-3.3175.0-0.0.527`) ONLY as optional `--offline` fallback snapshots.
   - Add minor-track structural compatibility metadata (`k8s_min: "1.32"`, `k8s_max: "1.35"`, `recommended_k8s: "1.33"`, `min_worker_vcpu: 4`, `min_worker_memory_gb: 8`, `hugepages_2mi_min_mb: 2048`, `min_tmm_enis: 3`, `dssm_quorum_nodes: 3`) matching `bnk-forge-catalog-shared/catalog/bnk-compatibility.json`.

### Step B: Pure-Go OCI Distribution v2 FAR Client (`pkg/bnk/manifest.go`)
1. Implement `NormalizeFARCredential(raw string) (username, password string, dockerConfigJSON []byte, err error)` handling raw SA JSON, base64 SA JSON, raw `dockerconfigjson`, and base64 `dockerconfigjson`.
2. Implement pure-Go HTTPS OCI v2 tag listing (zero `oras` binary requirement):
   - Request bearer token from `https://<host>/_token?service=<host>&scope=repository:release/f5-bigip-k8s-manifest:pull` using `Basic` auth (with `WWW-Authenticate` realm parsing fallback).
   - Fetch `GET https://<host>/v2/release/f5-bigip-k8s-manifest/tags/list?n=500` with `Authorization: Bearer <token>`.
3. Implement `ResolveManifestTag(tags []string, selector string) (string, error)`:
   - Reject `-rc`, `-alpha`, `-beta`, `-ehf` prerelease tags when resolving `"latest"`, `""`, or `"2.4"` / `"2.4.x"`.
   - Sort stable `major.minor.patch[-build...]` numerically descending.
   - `"2.4"` / `"2.4.x"` -> newest matching `^2\.4\.\d+(?:-|$)` (`2.4.3-3.3175.0-0.0.671`).
   - `"latest"` / `""` -> newest overall stable GA tag.
   - `"2.4.3"` or `"2.4.1"` -> exact tag if published else newest `^2\.4\.3-` / `^2\.4\.1-`.
   - Full build tag -> exact match.
4. Implement in-memory OCI manifest + chart `.tgz` layer pull using `net/http` + `archive/tar` + `compress/gzip` (with `helm pull` fallback only if OCI blob media-type varies) to extract `bigip-k8s-manifest-*.yaml` and parse canonical `releases[0].version`, Helm chart versions, and container image tags dynamically.

### Step C: CLI Surface, Brownfield Doctor Checks & Currency Warning
1. Update `manifest probe <selector>` across `bnkctl` / `awsbnkctl` / `azrbnkctl` / `gkebnkctl` to use `ResolveManifestTag` + live FAR pull and display both the resolved FAR tag and canonical `manifestVersion` (`2.4.3`).
2. In `doctor` / preflight checks for brownfield EKS clusters:
   - Validate K8s minor against the `2.4` compatibility bounds (`1.32–1.35`).
   - Check `aws-node` VPC CNI DaemonSet, EC2 instance max ENIs (`>= 3`), non-Fargate/non-Bottlerocket TMM workers, `role=bnk` labels, 3-node dSSM quorum, `ebs.csi.aws.com` / `gp3` StorageClass, and OIDC/IRSA readiness.
   - Emit an informational currency warning if an already-installed cluster is running `2.4.0` / `2.4.1` / `2.4.2` while live FAR reports a newer maintenance patch in the same `2.4` track (`2.4.3`).
3. Ensure destroyed brownfield attach/register flows never delete pre-existing EKS clusters, `cert-manager`, or `multus`, and ensure teardown cleans finalizers across all F5 CRD groups (`*.f5.com`, `*.f5net.com`).

### Step D: Update `<bnkctl-repo-root>/AGENTS.md` & Verify
1. Add explicit `NEVER` rules to `<bnkctl-repo-root>/AGENTS.md`:
   - NEVER hardcode fabricated or pre-GA F5 BNK / FLO / CWC versions (e.g. `v2.30.1-0.0.8` or `2.5.0`).
   - NEVER add cloud-specific workarounds when FAR OCI v2 resolution can resolve live BOMs generically across AWS/Azure/GCP/on-prem.
   - Always probe live `repo.f5.com` (or use verified unit-test HTTP fixtures) before claiming any release version exists.
2. Run verification in `<bnkctl-repo-root>`:
   ```bash
   go test ./...
   go vet ./...
   golangci-lint run   # if installed
   ```
