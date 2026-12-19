# Changelog

All notable changes to BNK-Forge.

---

## v4.13.2 (2026-12-19) — patch bump

- Merge pull request #92 from JLCode-tech/staging
- fix(backend): preload ORM mappers, middleware stack, and worker graph before gc.freeze (#91)

## v4.13.1 (2026-12-19) — patch bump

- Merge pull request #90 from JLCode-tech/staging
- fix(backend): Gunicorn CoW preload (gc.freeze) + breaker-aware UI prewarm (#89)

## v4.13.0 (2026-12-19) — minor bump

- Merge pull request #88 from JLCode-tech/staging
- feat: deduplicate 4-worker background loops, add /api/capabilities, and add compose profiles (#86)
- feat(benchmarks): replace modal wizard with full-page /benchmarks/run and self-host Inter font (#87)
- feat(benchmarks): harden fresh-install turnkey backend, dist compose & simulator lifecycle (#85)

## v4.12.2 (2026-12-18) — patch bump

- Merge pull request #84 from JLCode-tech/staging
- fix(benchmarks): polish legacy redirects, agent filtering, scope sync, and runs table width (#83)

## v4.12.1 (2026-12-18) — patch bump

- Merge pull request #82 from JLCode-tech/staging
- fix(benchmarks): drop unsupported _content_type on F5EPP merge-patch and relay check_target_result across workers (#81)

## v4.12.0 (2026-12-18) — minor bump

- Merge pull request #80 from JLCode-tech/staging
- feat(benchmarks-ui): top-level Benchmarks nav, Native F5 wiring, 3-step Validate, F5EPP picker & simulator presets (#79)
- feat(benchmarks): consolidate native F5 wiring, 3-step validate, BNK version resolver, F5EPP picker & simulator presets (#78)

## v4.11.2 (2026-12-18) — patch bump

- Merge pull request #77 from JLCode-tech/staging
- fix(benchmarks): pass Go duration units to llm-d-sim v1.1.0 and BearerToken on CRD discovery (#76)

## v4.11.1 (2026-12-18) — patch bump

- Merge pull request #75 from JLCode-tech/staging
- fix(benchmarks): bundle forge_agent.py in backend image and harden simulator CRD discovery (#74)

## v4.11.0 (2026-12-18) — minor bump

- chore(release): promote staging to main for v4.11.0 (#73)
- feat(benchmarks): redesign frontend UX, fleet readiness, and wizard (#72)
- feat(benchmarks): add F5EPP parity, cluster agent, and GPU sims (#71)

## v4.10.1 (2026-12-17) — patch bump

- Merge pull request #70 from JLCode-tech/staging
- fix(bnk): resolve CNF resource unwrapping, CNEInstance 2.4.3 BOM/telemetry, and TMM route check (#69)

## v4.10.0 (2026-12-17) — minor bump

- chore(release): promote staging to main for v4.10.0 (#68)
- feat(bnk): ship BNK 2.4.3 frontend parity, builders, and CNEInstance Day-2 controls (#67)
- feat(bnk): add BNK 2.4.3 CRD discovery, health, and security parity (#64)

## v4.9.3 (2026-12-17) — patch bump

- Merge pull request #66 from JLCode-tech/staging
- fix(bnk): sequence CNEInstance before CNEManifest wait and support split FLO upgrades (#65)

## v4.9.2 (2026-12-17) — patch bump

- Merge pull request #63 from JLCode-tech/staging
- fix(bnk): harden in-cluster BNK 2.4.1 to 2.4.3+ FLO upgrade and rollback (#62)

## v4.9.1 (2026-12-16) — patch bump

- Merge pull request #61 from JLCode-tech/staging
- fix(security): refactor Security Plane to Forge UI conventions and runtime policy CRUD (#60)

## v4.9.0 (2026-12-16) — minor bump

- Merge pull request #59 from JLCode-tech/staging
- feat(security): add dedicated SECURITY sidebar plane and DOCA Argus containment API (#58)

## v4.8.2 (2026-12-16) — patch bump

- Merge pull request #57 from JLCode-tech/staging
- fix(bnk): report offline cluster reachability honestly on /bnk and /f5bnk (#56)

## v4.8.1 (2026-12-15) — patch bump

- Merge pull request #55 from JLCode-tech/staging
- fix(deploy): isolate docker-socket-proxy onto collision-safe bridge network (#54)

## v4.8.0 (2026-12-15) — minor bump

- Merge pull request #53 from JLCode-tech/staging
- perf(backend): remove dead modules, enforce zero-mock honesty, unblock event loop, and harden SSH TOFU (#52)
- feat(frontend): wave 2a subtractive diet, zero-mock honesty, tab RBAC, and chunk splitting (#51)
- fix(security): harden v4.7.1 RBAC, kubeconfig exec, runtime isolation, and SA preservation (#50)

## v4.7.0 (2026-12-14) — minor bump

- Merge pull request #49 from JLCode-tech/staging
- feat(k8s): add 2-phase cluster steady-state auth handoff and SA rotation (#48)

## v4.6.7 (2026-12-14) — patch bump

- promote(staging): v4.6.7 passive License CR/DB fallback, header layout, RBAC CTAs & AI empty states (#47)
- fix(licensing,ux): passive License CR/DB fallback, header layout, RBAC CTAs & AI empty states (#46)

## v4.6.6 (2026-12-14) — patch bump

- promote(staging): v4.6.6 guided SA/SE walkthrough, 4-stage readiness, Multus/Infra recovery & dead-code cleanup (#45)
- fix(ux,recovery): guided SA/SE walkthrough, 4-stage readiness, Multus/Infra recovery & dead-code cleanup (#44)

## v4.6.5 (2026-12-14) — patch bump

- fix(release): promote staging to main for v4.6.5 (#43)
- fix(ci): grant release e2e-gate actions:read and proxy /mcp on frontend nginx (#42)
- fix(security): enforce /mcp bearer auth, 3-role estate protection, and zero-403 UI (#41)
- fix(infra,swr): harden CVE/container hygiene, external I/O resilience, and 45s SWR pre-warming (#40)

## v4.6.4 (2026-12-11) — patch bump

- Merge pull request #39 from JLCode-tech/staging
- fix(resilience): bound K8s/DB pools, multi-worker uvicorn, and token-governance fallbacks (#38)

## v4.6.3 (2026-12-04) — patch bump

- Merge pull request #37 from JLCode-tech/staging
- fix(catalog): harden catalog git host-switch auth, curation dedup, and BNK 2.4.3 GA defaults (#36)

## v4.6.2 (2026-12-04) — patch bump

- Merge pull request #35 from JLCode-tech/staging
- fix(catalog,upgrade): fix GUI upgrade container, host-scoped private GitHub auth, and BNK 2.4.3 GA curation (#34)

## v4.6.1 (2026-12-03) — patch bump

- Merge pull request #33 from JLCode-tech/staging
- Merge pull request #32 from JLCode-tech/fix/catalog-active-blueprint-filter
- fix(catalog): filter hidden blueprint releases by default and align 2.4 family metadata

## v4.6.0 (2026-12-02) — minor bump

- Merge pull request #31 from JLCode-tech/staging
- Merge pull request #30 from JLCode-tech/int/hardening-staging
- test(mcp): align governed tool auth markers with project/module read-access boundary
- fix(deps): bump transitive dev dep cross-spawn 7.0.6 -> 7.1.2 (GHSA-ghv9-86vm-4v8m)
- chore(security): defer react-router 6.x advisories with no 6.x fix in npm audit gate
- fix(bnk): bound large CWC expiry day windows and require applied cne_install status
- fix(lifecycle): close dual-field CWC expiry check and receipt/upgrade sync edge cases
- fix(lifecycle): enforce stack-scoped verification, selector lock injection, and upgrade sync
- feat(stacks,licensing,upgrade): enforce non-collapsed verification lifecycle and resolve-once BNK release lock
- test(catalog): fold Package E round-3 assertions into existing E2E workflows
- fix(catalog): close PKG-E-R2-01..05 sibling digest backfill, subpath symlink containment, legacy JWT remediation and preflight parity
- test(catalog): fold Package E round-2 assertions into E2E workflows and align legacy read-boundary test
- fix(catalog): close PKG-E-01..13 upgrade-safe tree digests, symlink containment and complete credential preflight
- test(catalog): add consolidated Package E HTTP-to-workspace E2E suite
- feat(catalog): scope supply-chain manifests and verify module tree and artifact digests before execution
- feat(cred): unify BNK credential normalization with fail-closed preflight and source-aware blueprint resolution
- chore(merge): combine converged pkg-a (908e03d) and pkg-d (2eb2bd1) base
- fix(secrets,ws): close R3-01..R3-05 template-ref retarget, WS subprotocol, state, and log gaps
- test(secrets): consolidate Package A suite into 5 E2E workflows and scope global secret presence
- fix(catalog): close worker guards and consolidate lifecycle journeys
- fix(ops): quarantine non-active conflicts, warn on template stripping, and add R2-01..R2-11 tests
- fix(secrets): close template-ref forgery, override dedup, state/snapshot, log, and ws auth gaps
- fix(catalog): validate lifecycle before execution side effects
- fix(ops): harden conflict-safe remediation, template/log scrubbing, and cold-probe regressions
- fix(auth): enforce snapshot/task/export boundaries and state/log/template redaction
- fix(secrets): close provenance, array, placeholder, rotation, and fail-closed gaps
- fix(catalog): converge lifecycle and release identity review findings
- docs(ops): add secret containment remediation runbook, helper, and acceptance tests
- feat(auth): enforce project read-access boundary and scoped token checks
- fix(secrets): route sensitive variables to encrypted storage and redact reads
- fix(catalog): preserve lifecycle opt-outs and exact OCI release identities

## v4.5.3 (2026-12-01) — patch bump

- Merge pull request #29 from JLCode-tech/staging
- Merge pull request #28 from JLCode-tech/fix/v453-catalog-oci-and-scan-fixes
- fix(catalog,k8s): retire system stack templates, fix FAR OCI upsert, prune orphan blueprints, and expose scan readiness

## v4.5.2 (2026-11-30) — patch bump

- Merge pull request #27 from JLCode-tech/staging
- Merge pull request #26 from JLCode-tech/fix/gui-upgrade-timeout-and-reexec
- fix(upgrade): self-re-exec updated upgrade.sh and extend UI polling timeout to 15m

## v4.5.1 (2026-11-30) — patch bump

- Merge pull request #25 from JLCode-tech/staging
- Merge pull request #24 from JLCode-tech/fix/gui-upgrade-sigpipe-and-staging-sync
- fix(upgrade): eliminate SIGPIPE exit 141, preserve restart state, and sync staging on release

## v4.5.0 (2026-11-30) — minor bump

- Merge pull request #23 from JLCode-tech/staging
- feat(catalog): remove hardcoded BNK pins and harden brownfield EKS flows (#22)

## v4.4.0 (2026-11-30) — minor bump

- Merge pull request #21 from JLCode-tech/staging
- Merge pull request #20 from JLCode-tech/feat/ci-parallel-attest-and-trivy-guard
- fix(tests): guard mock truthiness in upgrade status route and prevent celery_app import poisoning under xdist
- feat(ci): parallelize CI DAG, add tree-SHA attestation, trivyignore guard, and fix detached GUI upgrade

## v4.3.8 (2026-11-30) — patch bump

- Merge pull request #19 from JLCode-tech/staging
- Merge pull request #18 from JLCode-tech/fix/gui-upgrade-docker-and-paths
- fix(security): upgrade perl-base in mcp/operator images and refresh trivyignore
- fix(system): include docker CLI in api image and harden GUI upgrade paths

## v4.3.7 (2026-11-29) — patch bump

- Merge pull request #17 from JLCode-tech/staging
- Merge pull request #16 from JLCode-tech/fix/eks-discovery-and-bnk241-readiness
- test(selector): scope legacy SR-IOV missing-warning tests to non-EKS clusters
- fix(k8s): resolve AWS SSO/EKS discovery, kubeconfig exec auth, and BNK 2.4.1 readiness

## v4.3.6 (2026-11-27) — patch bump

- Merge pull request #15 from JLCode-tech/staging
- Merge pull request #14 from JLCode-tech/fix/pin-kombu-5.4.2
- fix(deps): pin kombu==5.4.2 for celery 5.4.0 and redis 5.2.1 compatibility

## v4.3.5 (2026-11-27) — patch bump

- Merge pull request #13 from JLCode-tech/staging
- Merge pull request #12 from JLCode-tech/fix/governance-persistence-fleet-ui
- fix(governance,fleet,ui): persist AI Gateway governance state in PostgreSQL and harden fleet/SSO UI

## v4.3.4 (2026-11-17) — patch bump

- Merge pull request #11 from JLCode-tech/staging
- fix(bnk,observability): all-clusters view, node count fallback, and token governance fixes (#10)
- Merge branch 'main' into staging
- fix(bnk): correct BNK 2.4.1 version resolution, blueprint catalog metadata, and dependencies (#8)

## v4.3.3 (2026-11-05) — patch bump

- fix(bnk): correct BNK 2.4.1 version resolution, blueprint catalog metadata, and dependencies (v4.3.3) (#9)

## v4.3.2 (2026-10-30) — patch bump

- fix(eks): close E2E secret, credential, and cluster-registration edge cases

## v4.3.1 (2026-10-30) — patch bump

- fix(eks): resolve colleague E2E deployment blockers across cluster lifecycle, STS auth, and secrets (#7)

## v4.3.0 (2026-10-29) — minor bump

- feat(catalog): seed and auto-import default blueprint and module catalog sources on release/2.4.1 (#6)

## v4.2.2 (2026-10-28) — patch bump

- fix(opentofu): normalize BNK 2.4.1 manifest_version to 2.4.1 in prereqs hotfix and add component test
- fix(execution): skip auto-wiring cert_manager_version and support SA key in helm OCI login
- fix(opentofu): resolve BNK 2.4.1 manifest version to published FAR tag 2.4.1-3.3175.0-0.0.527
- fix(opentofu): apply download-manifest.sh hotfix to eks-cluster-install-bnk-prereqs
- fix(opentofu): exclude opted-in AWS Local/Wavelength Zones in eks-cluster-create hotfix
- fix(credentials): attach AWS CLI JSONFileCache (~/.aws/cli/cache) to profile boto3 sessions
- fix(secrets): exclude cloud credential template inputs from required project secrets
- fix(aws): support AWS SSO/profile credential resolution, rw ~/.aws mount, and VPC quota preflight

## v4.2.1 (2026-10-26) — patch bump

- fix(release): emit SLSA v0.2 predicate JSON for cosign attest
- fix(bnk): seed bnk-2.4.1 deployable release in v2_163 and set min_k8s=1.32

## v4.2.0 (2026-10-26) — minor bump

- test(bnk): update expected template flag and builtin blueprint counts for BNK 2.4.1
- ci: defer GHSA-mrhx-c7xc-m3w5 (zod <4.6.6) in frontend-v2 prod audit
- feat(bnk): add BNK 2.4.1 bundled blueprints, stack templates, and release registry migration
- fix(ci): ignore build-env setuptools GHSA-xmj3-9gf7-h52w in mcp-server security-audit
- fix(licensing): resolve CWC admin token before client pod creation in _cwc_request
- fix(licensing,bnk): harden read-only/passive CWC checks and drop formatting churn
- fix(licensing,docs): complete passive/read-only CWC licensing flow and RBAC docs
- fix(bnk,k8s,licensing): fix AddClusterFlowDialog project listing, licensing pod creation & cache, cross-ns SecPolicy, and Pydantic v2 deprecations
- fix(bnk,k8s,ci): resolve Forge findings, CWC/read-only kubeconfig handling, and Add Cluster project active default
- feat(bnk): inference pools, F5BnkGateway and other controllers on the topology canvas
- docs(bnk): topology canvas guide, screenshots and findings
- feat(bnk): traffic counters, path tracing and SVG export on the topology canvas
- docs(atlas-canvas): record Forge issues found while building the canvas
- style(bnk): keep the kubernetes API client formatting unchanged
- fix(bnk): label unread canvas placeholders as not read
- feat(bnk): topology canvas view
- feat(bnk): topology canvas graph builder and endpoint
- docs(atlas-canvas): plan for a topology canvas view

## v4.1.1 (2026-10-23) — patch bump

- chore(repo): consolidate root directories and config files into subdirectories

## v4.1.0 (2026-10-23) — minor bump

- chore(repo): declutter root directory by relocating community and doc files
- Merge pull request #4 from JLCode-tech/staging
- docs(readme): remove mermaid diagrams for clean visual flow matching bnkctl
- Merge pull request #3 from JLCode-tech/feat/docs-visual-tour-system-upgrade-v4
- fix(security): bump gitpython to 3.2.1 and dompurify to 3.4.17 for P4 security audit
- docs: align front README, visual tour, F5 BNK AI Service Plane terminology, and bnkctl integration
- fix(ci): keep MIN_UPGRADE_FROM at v3.1.6 tag and remove unused shellcheck variable
- feat(docs,system,release): visual tour docs, Forge brand typography, GHCR fork packaging, and v4.0.0 upgrade verification
- Merge pull request #2 from JLCode-tech/feat/bnk-241-ai-governance-cnf-topology
- fix(ci): bump follow-redirects to 1.16.1 to resolve high severity npm audit
- fix(ci): update multi-cluster latency histogram component test for percentile aggregation
- fix(ci): resolve backend lint/mypy, openapi types, and frontend unit tests
- feat(ai-gateway): align BNK 2.4.1 manual schema, live multi-cloud telemetry, and A2A/EPP observability
- feat(ui): replace hardcoded f5-bnk input with discovered namespace dropdown defaulting to all
- fix(system): restore celery worker heartbeat resilience, container status fallback, and cluster health checks
- refactor(ui): consolidate FinOps spend share and budget utilization into Model Rankings and Access & Virtual Keys
- fix(ai): unify token governance telemetry, separate inference router tabs, and fix f5-bnk namespace filter
- feat(ai): move AI Gateway governance to /ai/token-governance and restore Intelligent Inference
- fix(cnf): filter CNF CRD counts, support composite OpenAPIV3Schema, and fix branch tests/lint
- feat: complete BNK 2.4.1 CNF CRUD, CRD schema inspector, and topology upgrades
- fix(ai-gateway): complete Polaris multi-cluster console, RBAC, and cross-CRD fabric
- feat(ai-gateway): add BNK 2.4.1 multi-cluster AI governance console and Dependency Fabric topology
- Merge pull request #1 from JLCode-tech/perf/ui-load-caching-and-async
- perf(ui,backend): lazy-load monaco, deduplicate queries, unblock async routes, and add redis caching
- fix(ui,fleet): resolve phases 1-3 navigation, deep-link, and live-data audit findings
- fix(fleet,qkview): isolate worker db sessions, short-circuit failed connection probes, and guard cwc meta key
- test(benchmarks): seed registered agent rows for agent-bound token unit tests
- fix(ui): preserve bnk sidebar crd group filtering from human-tip baseline
- fix(benchmarks): add arrival_pattern and warmup_duration flags to forge_agent (#225)
- fix(benchmarks): restore admin gate for unscoped agent deletion and enforce bound agent validation
- fix(benchmarks): allow operator deletion of global agents and handle test token decoding
- fix(benchmarks): resolve backend mypy assignment and sync generated api types
- fix(benchmarks): address review findings for agent token lifecycle and revocation
- fix(perf): address review findings for caching, routing, and crd discovery (#224)
- fix(bnk): address review findings for bnk 2.4 resources and fleet observability
- fix(bnk): remove unused import and avoid caching partial fetch failures
- fix(k8s): harden global search, fleet observability, and a2a discovery
- fix(bnk): resolve staging regressions from v4 migration (#228)
- security: bump PyJWT to 2.15.0, urllib3 to 2.8.0 and axios to 1.20.0
- feat(ui): unify sidebar navigation, collapsible inner rails, and cluster scope selectors
- feat(benchmarks): add Poisson scenario catalog, model server stats, and inference pool discovery
- feat(fleet): add fleet deployable configs API and harden error handling
- feat(cli): add azrbnkctl and gkebnkctl multi-cloud CLI wrappers and credential validation
- feat(bnk): add EPP runtime telemetry, traffic stats, and policy associations
- perf(backend): bound topology/qkview builders and remove unauthenticated debug route
- docs: add DevCentral overview, agent guidelines, and remove archived spec docs
- fix(ui): remediate navigation, title harmonization, and cluster scope bugs (Phase 0)
- docs(ui): add frontend UI consistency audit and remediation plan
- fix(benchmarks): accept null in handleClusterChange to match ClusterPicker onChange signature
- merge: fold PR #201 (stream opentofu task logs incrementally)
- merge: fold PR #200 (cluster inventory never syncs)
- merge: fold PR #221 (benchmark agent token endpoint)
- merge: fold PR #217 (proxy discovery, k8s hardening, benchmarks stack)
- merge: incorporate Fleet 3-tab layout from PR #206 (38cbabd)
- feat(fleet): restore Overview, BNK Resources, and Fleets 3-tab layout
- fix(bnk): export and finalizer-clean BNK 2.4 and GAIE resources
- fix(frontend): key Kubernetes-page describe/edit/delete by apiVersion
- fix(discovery): match Forge proxies in the target namespace; auth failure closes half-open breaker
- Merge branch 'feat/benchmarks-external-url-and-fleet-filtering' into feat/proxy-discovery-and-k8s-hardening
- fix(benchmarks): protect the built-in agent row; bind bootstrap token on WS layer 2
- Merge branch 'feat/v4-multi-cloud-ux-enhancements' into feat/bnk-24-resources
- fix(bnk): probe A2A pod fallback on the Service targetPort
- Merge branch 'feat/azure-auth-templates' into feat/v4-multi-cloud-ux-enhancements
- Merge branch 'work/v4-localhost' into feat/azure-auth-templates
- fix(frontend): force BNK data refetch after builder apply
- Merge branch 'fix/agent-ws-reconnect-drain' into feat/benchmarks-external-url-and-fleet-filtering
- fix(benchmarks): spare runs sent on the new connection; park superseded agent
- fix(benchmarks): close a removed agent host's live WebSocket
- fix(discovery): tie proxy Services to their Deployment; breaker check before kubeconfig
- Merge branch 'feat/benchmarks-external-url-and-fleet-filtering' into feat/proxy-discovery-and-k8s-hardening
- fix(benchmarks): make the built-in agent marker server-owned
- Merge branch 'feat/v4-multi-cloud-ux-enhancements' into feat/bnk-24-resources
- Merge branch 'feat/azure-auth-templates' into feat/v4-multi-cloud-ux-enhancements
- Merge branch 'fix/agent-ws-reconnect-drain' into feat/benchmarks-external-url-and-fleet-filtering
- fix(benchmarks): fail only runs whose connection is gone; one connection per agent
- Merge branch 'work/v4-localhost' into feat/azure-auth-templates
- fix(bnk): BNK 2.4 edit/delete keys, Infra health card, topology cleanups
- fix(frontend): module-first cluster detection, targeted BNK force refresh
- fix(backend): keep route serviceSettings in topology responses; always clear CWC caches after resync
- fix(auth): keep Entra ID SSO templates out of provisioning defaults
- docs(bnk): finish the shared fetch executor comment
- fix(llm-observability): skip clusters the reachability probe marks unreachable
- fix(a2a): interleave service and pod proxy probes per port and path
- fix(benchmarks): close a deleted agent's WebSocket and signal re-mint with 4401
- Merge branch 'feat/v4-multi-cloud-ux-enhancements' into feat/bnk-24-resources
- Merge branch 'feat/azure-auth-templates' into feat/v4-multi-cloud-ux-enhancements
- Merge branch 'feat/benchmarks-external-url-and-fleet-filtering' into feat/proxy-discovery-and-k8s-hardening
- Merge branch 'fix/benchmark-target-cluster-uniqueness' into feat/benchmarks-external-url-and-fleet-filtering
- Merge branch 'fix/agent-ws-reconnect-drain' into feat/benchmarks-external-url-and-fleet-filtering
- Merge branch 'fix/gitpython-3.1.60' into fix/agent-ws-reconnect-drain
- Merge branch 'work/v4-localhost' into feat/azure-auth-templates
- Merge branch 'fix/benchmark-target-cluster-uniqueness' into work/v4-localhost
- Merge branch 'fix/gitpython-3.1.60' into work/v4-localhost
- Merge branch 'fix/gitpython-3.1.60' into feat/benchmark-agent-token-endpoint
- Merge branch 'fix/gitpython-3.1.60' into fix/benchmark-target-cluster-uniqueness
- security: bump gitpython to 3.1.60
- fix(discovery): exact proxy matching, scoped ConfigMap parsing, restored cluster breaker
- fix(bnk): expose BNK 2.4 fields in typed responses and search
- Merge branch 'feat/azure-auth-templates' into feat/v4-multi-cloud-ux-enhancements
- chore(migrations): renumber Azure credential template migration to v2_159
- Merge branch 'work/v4-localhost' into feat/azure-auth-templates
- chore(migrations): renumber cluster discovery migrations after v2_156
- chore(openapi): regenerate spec and types for search project ids and the scoped cluster delete
- fix(ui): scope the embedded operations KPIs to the project and map on-prem aliases
- fix(clusters): enforce the project on the project-scoped cluster delete
- fix(llm-observability): default to one cluster and bound fleet queries
- fix(scanner): mark clusters the scan did not reach as unreachable
- fix(a2a): cap agent-card probes and match fallback pods by Service selector
- fix(bnk): give the BNK data fetch one deadline and cache partial results briefly
- fix(search): bound the live cluster scan and deep-link hits with their project
- Merge branch 'fix/benchmark-target-cluster-uniqueness' into work/v4-localhost
- fix(k8s): signal a missing bound template with a reason code
- fix(bnk): align BNK 2.4 support with live CRD shapes
- Merge branch 'feat/benchmarks-external-url-and-fleet-filtering' into feat/proxy-discovery-and-k8s-hardening
- fix(benchmarks): bind the bootstrap WS bypass to the built-in agent and tighten URL matching
- Merge branch 'fix/agent-ws-reconnect-drain' into feat/benchmarks-external-url-and-fleet-filtering
- fix(frontend): cluster detection confirm, BNK cache keys, per-cluster placeholders
- fix(auth): scope Azure credentials to the chosen auth method
- fix(backend): BNK data pipeline, credential discovery and cache correctness
- fix(benchmarks): claim single runs before dispatch and unwedge the agent queue
- fix(benchmarks): bind agent tokens to their agent and never to a user
- fix(benchmarks): include cluster id in target picker labels
- fix(migrations): v2_156 downgrade restores unique ix_benchmark_targets_name
- fix(scanner): stamp last_synced_at and connected only when the scan reached the cluster
- merge: bring in #199 credential-template provider validation (fix/191 1ad1099)
- feat(benchmarks): mint agent-bound tokens for external benchmark agents
- fix(ui): type the BNK 2.4 Infra, GatewaySettings and F5EPP detail components
- fix(ui): use accent design tokens for the Azure provider badge
- chore(openapi): regenerate spec and types for the consumption badges and project-scoped cluster delete
- feat(ux): fold the localhost v4 tuning into the multi-cloud UX branch
- feat(bnk): surface BNK 2.4 resources across registry, scanner, topology and UI
- fix: lint import hygiene and agent auth test import
- fix(discovery): address review findings on linear envoy parsing, scoped inventory query, and k8s logging
- fix(k8s): add --disable-openapi-validation to Helm, auto-export SSL_CERT_FILE, and optimize connection pools
- feat(discovery): classify standalone proxy deployments and parse ConfigMap backends for HAProxy, NGINX, and Envoy
- fix(benchmarks): log the K8s validation fallback miss at debug level
- fix(benchmarks): fix missing group_id signature parameter and regenerate stale OpenAPI/TypeScript definitions
- fix(benchmarks): restrict claimless ws token bypass to builtin agent and update test fixtures
- feat(benchmarks): add multi-cluster fleet filtering and cluster badging to benchmarks UI
- feat(benchmarks): resolve external routable nodeport URLs for deployed proxies and align HAProxy 10080 port mapping
- fix(benchmarks): serialize sibling claims and release locks before ws send
- fix(#209): close double-dispatch + concurrent-sibling races in ws-connect drain
- fix(test): use proper BenchmarkAgent fixture for get_first_pending_run_for_agent tests
- fix(benchmarks): auto-drain and dispatch pending runs on agent ws connect
- chore(api): update openapi.json and generated typescript types
- fix(benchmarks): scope target name uniqueness to cluster and add name filter
- fix(dashboard): resolve merge conflict and align multi-cloud dashboard view
- chore(openapi): regenerate openapi spec and sync credentials service
- fix(#206): correct fleet distinct-model stat + cover k8s search-scan core
- fix(f5bnk): use functional state updates in search params effect
- fix(bnk,a2a): route egress search to traffic flow and fix a2a card probe fallback
- fix(frontend): optional placement props and node zone types on HealthPodDetail
- chore(openapi): regenerate openapi spec and frontend types for pr branch
- fix(ci): format backend imports, fix boolean filter, and sync openapi types
- fix(ui): resolve search kind routing, azure zone formatting, and a2a probe discovery
- refactor(frontend): centralize cloud provider normalization and deduplicate filter logic
- fix(obs): resolve thread-safe DB session access and prevent N+1 query in search
- feat(observability): add multi-cluster latency breakdown and fleet-wide log aggregation
- chore(types): update frontend api-generated.ts from openapi schema
- chore(openapi): update backend openapi schema and sort imports
- fix(ux): decouple multi-cloud UX from other branches and resolve search concurrency
- feat(ux): streamline multi-cloud estate, global omni-search, and bnk topology views
- fix(auth): update openapi spec and frontend api types for azure auth method
- fix(auth): address review findings for azure auth templates
- fix(#207): self-review — tz-naive expiry crash, drop token-leaking SSO routes, doc SSO/terraform split
- fix(auth): deduplicate 24-hour credential expiry notification and align alembic docstring
- fix(auth): set migration revision to v2_156 for independent branch on staging
- fix(auth): rebase migration to v2_157 and harden azure sso token refresh
- feat(auth): add Microsoft Azure Service Principal and Entra ID SSO credential templates
- fix(frontend): fail closed when blueprint template load errors in deploy dialog
- fix(#205 r*): assert kubeconfig encryption-at-rest (M1) + normalize Azure api_server (M3)
- fix(fleet): remove unused re import
- refactor(bnk): consolidate bnk version extraction and coordinate query invalidation
- fix(system): isolate thread db sessions in bnk consumption and harden ca bundle
- fix(ci): suppress upstream CVE-2026-56854 in bundled Go binaries
- perf: optimize F5 BNK diagnostics data caching and cross-tab navigation
- perf(k8s,f5bnk,fleet): eliminate blocking spinners and redundant fetches across tab navigation
- feat(system): add node capacity fallback for bnk resources and polish deploy dialog
- feat(f5bnk): show per-listener connection counters in Traffic Flow
- perf(bnk): cache shared BNK state across tabs, diagnostics, and license endpoints; fix project-switch refresh
- test(f5bnk): return real cluster from mocked KubernetesService.get_cluster
- feat(k8s): expose cluster metadata fields end-to-end
- perf(bnk): cap thread pools and cache expensive cloud/BNK/license work
- fix(f5bnk): evaluate BNK 2.3 policy refs, route parent conditions, and CNE available state
- perf(system): parallelize bnk-consumption cluster collection with 30s timeout
- perf(f5bnk): stop blocking health dashboard on unified data; skip configview probes when no VS rows
- fix(module-library): honor git_ref tag refs and reconcile official source with settings
- feat: support custom TLS CA certificates for corporate SSL inspection proxies
- feat: add operational-state polish to App Delivery (Slice 7)
- feat: add TMM traffic stats to BNK gateway/listener/egress views
- refactor: relocate BNK Resources, MCP, and Benchmarks navigation
- feat: add BNK Resources fleet consumption dashboard to System page
- feat: credential-template-driven cluster auto-detection
- feat: BNK Health dashboard connectivity and integration status
- refactor: DRY operator connectivity, node enrichment, and region selector
- feat: enrich BNK Health dashboard with node/AZ placement metadata
- feat: allow free-form cloud regions and add cluster discovery metadata
- Merge pull request #208 from f5devcentral/feat/unified-cloud-k8s-access
- Merge pull request #203 from f5devcentral/fix/202-multus-openshift-namespace
- security(deps): bump js-yaml 4.3.1 -> 4.3.2 (P4 Security Audit npm HIGH)
- security(deps): bump gitpython 3.1.58 -> 3.1.59 (P4 Security Audit gate)
- security(trivy): suppress CVE-2026-56854 (x/crypto/ssh) until helm 3.22.0 stable
- Merge pull request #215 from f5devcentral/security/trivyignore-cve-2026-56854
- security(deps): bump js-yaml 4.3.1 -> 4.3.2 (P4 Security Audit npm HIGH)
- security(deps): bump gitpython 3.1.58 -> 3.1.59 (P4 Security Audit gate)
- security(trivy): suppress CVE-2026-56854 (x/crypto/ssh) until helm 3.22.0 stable
- fix(#201 r2): close self-review minors in _stream_subprocess (M1 EOF-alive timeout, M2 multibyte-timeout, M3 newline parity)
- fix(#194 r2): clear bonnyr-f5 minors — remove /resync, fix health-gate row-lock, align stamp/comment
- fix(#195 r1): enforce the streaming timeout past a grandchild-held pipe + kill the child on any abrupt exit (B-1, B-2); stop the retry log rewind (F1)
- fix(#208): fail closed on mismatched credential template + self-review nits
- fix(#191 r2): constrain provider via Literal to close the 422 body-leak + wire the enum into the contract
- fix(#202 review r1): shared ranked Multus DaemonSet picker; file the class follow-ups
- fix(#194 r2): stamp last_synced_at only on a scan that reached the cluster + forward-compat #203
- fix(k8s): load kubeconfig purely in-memory and isolate project credential templates
- fix(k8s): correct AKS AAD server app id and extract multi-cloud badge utilities
- fix(frontend): sync version to 4.0.0 in package-lock.json for npm audit
- chore(deps): bump GitPython to 3.1.59, mcp urllib3, and ignore CVE-2026-56854
- fix(deps): pin urllib3>=2.6.4 to remediate CVE-2026-21441
- chore(security): allowlist microsoft public azure cli client id in gitleaks
- fix(backend,frontend): fix boolean filter syntax and design tokens
- feat(frontend): add multi-cloud provider badges and flags for gke and azure
- fix(k8s): retry cloud OAuth token minting on corporate proxy SSL interception
- feat(k8s): support pure-Python GCP and Azure OAuth token generation with fallback
- fix(#202): deterministic Multus DaemonSet selection + document the pod-count scope (self-review)
- chore(#194): regenerate OpenAPI spec + TS types after the resync docstring edit
- fix(#202): count Multus pods in the DaemonSet's namespace so OpenShift reports correctly
- test(#195): make the streaming handshake test non-vacuous (self-review)
- fix(#194): correct the misleading pod-inventory test + drop redundant 404 (self-review)
- docs(#191): correct the azure/gcp consumer comment per self-review
- chore(#194): regenerate OpenAPI spec + TS types for the new resync endpoint
- fix(#195): stream opentofu task logs incrementally and expose log fields in the task list
- fix(#194): stamp last_synced_at on scan completion and add an explicit resync trigger
- fix(#191): validate credential-template provider against the injection set

## v4.0.0 (2026-08-24) — major bump

### ⚠️ Breaking Changes

- **Integrate #177 follow-up stack: #179 #180 #181 #182 #183 #186 #188 (#193)**
  BREAKING CHANGE: MCP_SERVICE_PASSWORD is now required — the backend SystemExits under ENVIRONMENT=staging|production when it is unset or a known default; the shipped admin/changeme default is removed and rotated out on upgrade; the dist bundle renames MCP_USERNAME/MCP_PASSWORD to MCP_SERVICE_USERNAME/MCP_SERVICE_PASSWORD; and the Helm chart ships mcpUsername=mcp with a generated mcpPassword instead of admin/changeme.
- **Container runner hardening: non-root gate bypass, outputs_file traversal, secret leaks, destroy/action time limits (#2)**
  BREAKING CHANGE, called out deliberately. This also refuses named users — USER nonroot, the distroless convention, must become USER 65532. That is the point: a name cannot be resolved to a uid without the image's own /etc/passwd, so USER toor mapped to uid 0 previously sailed through the gate that exists to stop exactly that, and it was documented as a known gap rather than fixed. The Kubernetes substrate already enforces this (runAsNonRoot is kubelet-checked against a resolved numeric uid), so the two backends now agree instead of disagreeing on the same security property. The rejection message says what to change. A pre-existing test asserting named users pass was rewritten to assert the new behaviour, with the cost recorded in its docstring rather than deleted.

- Merge pull request #198 from f5devcentral/staging
- Integrate #177 follow-up stack: #179 #180 #181 #182 #183 #186 #188 (#193)
- Merge pull request #177 from f5devcentral/staging
- Version derivation and release notes must read commit bodies (→ 4.0.0) (#178)
- Redact bnk_config from the instance-wide global cluster list (#174)
- test: hold the Login loading-state request open without a live timer (#163)
- fix: give every MCP tool result one universal outcome key (ok) (#66) (#173)
- Surface backend error code/details as JSON fields, not a Python repr (#166)
- f5spkegress create template emits the current snatType/pseudoCNIConfig shape (#171)
- fix: warn (per-project) when sync deactivates a still-pinned module version (#170)
- Mount DriftDetailPanel in the drift-check dialog so Reconcile is reachable (#169)
- test: reset the reachability circuit-breaker registry between tests (#168)
- Scope KubernetesCluster name uniqueness to (project_id, name) (#167)
- fix: skip blueprint auto-sync when the linked blueprint source is inactive (#165)
- fix: record the failure cause as the state-transition reason (#164)
- Make the staging auto-close parser accept the PR template's own form (#158)
- Resolve the registry-host allowlist fail-closed at runtime, same as ingest (#162)
- Container-runner hardening remainder: cluster ownership, mount_path, route hygiene (#161)
- Make container (and every engine's) step output discoverable from the module (#159)
- RunModuleActionDialog: submit re-guard, reports invalidation on completion, escaping guards (#160)
- Set secret-file mode via fchmod on the open descriptor, not chmod by path (#157)
- Restore @pytest.mark.unit on TestRootUserGate; guard this file against it recurring (#156)
- Derive container time limits from the canonical step-set (#155)
- Stop SSOAuthDialog updating state after unmount; mock the real endpoint (#152)
- Never delete an interrupted-apply module without attempting a destroy (#151)
- Verify TLS on SSH-tunnelled clusters via tls-server-name (#150)
- Require an agent-class token on the benchmark ingest/register endpoints (#149)
- Bind the benchmark agent WS token to the agent identity (#41 F5) (#142)
- Report the flashed DPU's allocated tmfifo address, not a constant (#147)
- Resolve path-only module references through one canonical ordering (#146)
- Reset modules stuck in a transient state when their worker dies (#145)
- Release the helm advisory lock even from an aborted transaction (#144)
- Contain a failed initial blueprint sync in a SAVEPOINT (#143)
- Enforce risk_class at runtime for destructive MCP tools (#141)
- Destroy cli-bnkctl modules from the applied config, not the current form (#140)
- Pair the dist proxy conf with an unprivileged container port mapping (#139)
- Package the dist tarball from the tracked set, not the working tree (#138)
- Refuse project deletion while modules still own cloud resources (#129)
- Narrow the dist/nginx un-ignore rule to the two tracked confs (#132)
- Run the 746 integration tests CI never executed (#131)
- Container runner hardening: non-root gate bypass, outputs_file traversal, secret leaks, destroy/action time limits (#2)
- Merge pull request #126 from f5devcentral/fix/v2152-regression-test
- Merge pull request #123 from f5devcentral/fix/container-runner-hardening-2
- Merge pull request #1 from f5devcentral/fix/module-lifecycle-control
- docs: record the residual adoption race rather than shipping an unverified mitigation
- self-review fix: the derived-host patterns refused real provider endpoints
- self-review fix: a scratch-database failure must not skip past the required-tests guard
- review fixes: adopt in-flight destroys into the run, resolve the substrate, filter rather than raise
- fix(ci): scope the migration-test guard to its own job, and exclude the directory from the legacy suite
- review fixes: one canonical step resolver, canonical host comparison, derived-host constraint
- review fixes: give the migration tests their own database, and stop the CI step skipping silently
- safety: refuse to run the migration regression tests against a non-disposable database
- test: pin the v2_152 unique-index invariant, and correct its downgrade comment
- style: fix import ordering in the new hardening tests (ruff I001)
- review fixes: kill on the worker, scope from the executing run, fail closed on unknown scope, gate at the chokepoint
- review fixes: unconditional credential clearing, scoped egress, precise collision check, scalar check at the render point
- test: pin the invariant that a project destroy still tears down DISABLED modules
- review fix: clear EVERY credential family on a registry host change, not just basic-auth
- style: split multi-statement lines flagged by ruff (E702)
- fix(container-runner): registry credential exfil, deny-all egress, non-scalar action inputs, secret_files collision
- Merge remote-tracking branch 'f5dc/staging' into ci-fix/pr1
- Merge pull request #122 from f5devcentral/fix/v2152-unique-index-guard
- fix(migrations): stop v2_152 dropping the unique index on container_registries.name
- Merge remote-tracking branch 'f5dc/staging' into ci-fix/pr1
- Merge pull request #121 from f5devcentral/fix/restore-mirror-dropped-files
- fix(mirror): restore files the public export silently dropped, and fix the rules that dropped them
- review fixes: close three more enabled bypasses, fix the cancel guard regression, truncate on bytes
- fix: module lifecycle control — destroy blast radius, disabled gating, real cancel, step output
- chore: integration branch snapshot (internal origin/staging)

## v3.1.6 (2026-08-10) — 3.1.x line

Milestone `v3.1.6` — the last release before 4.0.0, and the initial public
release tag on `f5devcentral`. This mirror is squashed: the `v3.1.6` tag is a
single `feat: initial public release` commit, so there is no per-change history
behind it to link here. Work that came *after* this tag — including the
container-runner hardening series (#2, #123, #161) and the ADR-424 bare-metal/DPU
work — is part of 4.0.0, not v3.1.6, and is recorded under the 4.0.0 entry when
that release is cut.

> **Heads-up for the 4.0.0 upgrade — two breaking changes:**
>
> 1. **Container runner non-root gate:** it now refuses *named* users — an image
>    using the distroless-standard `USER nonroot` is rejected. Switch it to a
>    numeric uid. Use **`USER 1000`**: the workspace is mounted from the host
>    and chowned `1000:1000`, so uid 1000 is the only value that clears the gate
>    *and* can write it. A higher uid such as `65532` passes the non-root gate but
>    cannot write the workspace, so the step fails on its first write.
> 2. **`MCP_SERVICE_PASSWORD` becomes required in 4.0.0 (via bonnyr-f5 #188):**
>    starting with 4.0.0 the backend refuses to boot in staging/production if it
>    is unset or still a shipped default (`changeme` / `mcp-service-changeme`).
>    That boot-time check ships in #188 — it is *not* in the 3.1.x line and is
>    called out here only so the upgrade step is ready before #188 lands. Every
>    existing install still carries one of those defaults, so before upgrading to
>    4.0.0 **set `MCP_SERVICE_PASSWORD` to a real secret** (the same value the MCP
>    server receives as `BNK_FORGE_PASSWORD`); once #188 is in the tree, leaving
>    it at a default will `SystemExit` the stack at startup.
>
> **Merge ordering (integration dependency).** The dist-bundle wiring these two
> steps assume — the dedicated `mcp` service account for the bundled MCP server,
> and the `MCP_SERVICE_PASSWORD` boot check — arrives in **bonnyr-f5 #186** (service
> account + removal of the shipped `changeme` / `mcp-service-changeme` defaults) and
> **#188** (boot check). This release documents them forward-looking and is therefore
> sequenced to merge **with or after #186 + #188**. Merged ahead of them, the
> `MCP_SERVICE_PASSWORD` guidance is inert for the dist stack (the compose file does
> not pass that variable to the backend) and #186 will conflict in
> `user-pack/install-guide.html` — resolve by taking #186's credential model, not by
> re-adding the `changeme` default this guide describes as a stopgap.

## v3.0.1 — 3.0.x line

The first 3.x release after the 2.x line below (upstream tag dated 2026-04-09).
Bridged entry; this repo is a squashed public mirror, so the `v3.0.1` tag and its
per-change history live upstream, not here.

## v2.10.74 (2026-03-04) — TMM Debug Panel Enhancements: F5 Docs Commands, Netkvest, Bug Fix

### Bug Fixes
- **Config View UUID picker** — UUID picker now hides when clicking any other command card (tmctl, bdt_cli, raw exec). Previously it stayed visible after opening Config View.

### Frontend
- **7 new tmctl command cards** from F5 BNK debug sidecar docs: DOCA Flow Entries, DOCA Flow Forward, Flow Redirect, UDP Profile Stats, Protocol Inspection, DNS Cache, DoS Stats
- **2 new bdt_cli command cards**: L2 Forwarding (l2forward), TMM Health Check (gRPC connection check)
- **Netkvest connectivity section** — new UI with SNAT pool source, destination IP, ping/traceroute toggle for network connectivity checks from TMM
- **Config View** moved to its own "Configuration (configview)" section header for better organization
- **13 tmctl cards** (was 6), **5 bdt_cli cards** (was 3), plus netkvest section

### Tests
- 2 new component tests: UUID picker hiding behavior, netkvest connectivity check
- Updated command card section test for all new cards
- 1,839 tests across 227 files — all passing, TypeScript clean

---

## v2.10.73 (2026-03-03) — Fleet Page Fixes: BNK Version, Uptime, Navigation

### Backend
- **BNK version extraction** — fleet health now extracts BNK version from TMM/FLO pod container image tags (e.g. `spk-tmm:v1.23.1` → `1.23.1`)
- **Uptime from pod startTime** — computes cluster uptime from the oldest running TMM or FLO pod start time instead of relying on operator `uptime_seconds`
- **Pod startTime in pod_to_dict()** — added `startTime` field to pod discovery for uptime calculation
- **cluster_id in fleet response** — added `cluster_id` to `FleetOperatorHealth` for frontend deep linking

### Frontend
- **View Health** → navigates to `/bnk` page with cluster pre-selected (was: switched to Operators tab)
- **View Config** → navigates to `/kubernetes` page with cluster pre-selected (was: switched to Operators tab)
- **Operators tab** — removed ConnectClusterDialog, token generation UI, and token list. Replaced with kubeconfig-first info banner and "Add Cluster" button pointing to `/kubernetes`
- **Page description** updated: "Monitor fleet health across all clusters via kubeconfig"

---

## v2.10.72 (2026-03-03) — Kubeconfig-First Fleet Health (D3)

### Features
- **Kubeconfig-first fleet health** — rewrote `GET /api/operators/fleet-health` to query all `KubernetesCluster` records directly via kubeconfig instead of relying on operator health reports. Fleet health now works immediately for any added cluster — no operator installation required. Uses `fetch_all_bnk_data()` + `analyze_health()` with parallel queries (ThreadPoolExecutor, max 10 workers). Unreachable clusters gracefully marked as "offline". Operator metadata enriched when available.
- **Fleet compare endpoint** — tries cluster-based config diff first, falls back to operator health report comparison
- **Persistent agent pod** — upgraded ephemeral QKView/licensing pod from `sleep 3600` to `sleep infinity`, unified label `app=bnk-forge-agent` (was `bnk-forge-qkview-client`), added dual-label cleanup for migration

### Frontend
- **Fleet Overview tab** — "Connect Cluster" button replaced with "Add Cluster" (navigates to /kubernetes cluster management). Removed `ConnectClusterDialog` from Overview tab. Added "kubeconfig" connectivity mode label (green K8s badge). Updated empty state messaging for kubeconfig-first approach.

---

## v2.10.71 (2026-03-03) — K8s UX Sprint Complete + Licensing Legacy Fallback

### K8s UX Sprint (10/10 tasks)
- **K8S-UX-001 to K8S-UX-003** — initial K8s UX improvements
- **K8S-UX-004** — Helm integrated into K8s page (no more standalone Helm page)
- **K8S-UX-005** — Fleet + Operators merged into unified Fleet page with tabs
- **K8S-UX-006** — Activity renamed to "Operations Log"
- **K8S-UX-007** — Blueprints page simplified
- **K8S-UX-008** — Module Catalog layout refresh
- **K8S-UX-009** — Command Center dashboard rework
- **K8S-UX-010** — Unified operator pod with CWC integration (Decision D2)
  - Operator: 14 CWC commands via aiohttp mTLS (setup, QKView, licensing, generic)
  - Backend: 5 licensing endpoints, QKView operator dispatch with legacy fallback
  - Frontend: LicenseStatusCard, LicensingPanel, 6 React Query hooks, 14 new tests

### Features
- **Licensing legacy fallback** — licensing routes now use operator-first, legacy-fallback pattern (same as QKView). When no operator is connected, licensing operations fall back to the ephemeral curl pod infrastructure. Eliminates "operator required" blocker for license status viewing.
- **CWC raw body support** — `_cwc_request()` extended with `raw_body` parameter for CWC `/reactivate` (JWT) and `/receipt` (manifest) endpoints that require non-JSON payloads

### Bug Fixes
- **BUG-001, BUG-002** — resolved
- **LicensingPanel** — no longer shows OperatorRequiredBanner when legacy CWC path is available; shows contextual CWC connectivity status instead

---

## v2.10.70 (2026-03-02) — Tech Debt Cleanup

### Cleanup
- **Removed deprecated cost estimation feature** — deleted 13 files (routes, service, components, hooks, types, API client, tests), cleaned 17 files of cost references, added Alembic migration v2_042 to drop `cost_estimates` table and denormalized columns from `project_modules`
- **Removed deprecated sync endpoint** — deleted `POST /api/sync/trigger` tombstone route (returned 410 since v2.0.0) and its integration test
- **Removed Infracost config** — cleaned `INFRACOST_API_KEY` from `.env` and `.env.example`
- **Dashboard stat card** — replaced "Est. Cost" with "Modules" count (active module count was already fetched but not displayed)

---

## v2.10.70 (2026-03-01) — K8s First-Class Citizen Sprint Complete

### Features
- **Pod exec terminal** — WebSocket-based interactive shell (`/bin/sh`) into K8s containers with JWT auth, proper binary framing, and terminal resize support
- **Pod logs live streaming** — real-time log follow with auto-scroll, buffered line splitting, and `urllib3` stream iterator fix
- **QKView diagnostic collection** — full CWC integration with cert-manager setup, mTLS client certs, tar-stream binary download, and ephemeral client pod lifecycle
- **Auto-detect clusters** — after creating a K8s project, automatically discovers clusters from the connected operator
- **SSH auto-key-setup** — password-first UX with automatic Ed25519 key bootstrap for on-prem clusters

### K8s Sprint (16/16 tasks)
- **K8S-001 to K8S-005** — removed legacy SSH credential template references from all code paths
- **K8S-006 to K8S-009** — streamlined K8s cluster addition via SSH with auto-detect
- **K8S-010 to K8S-016** — feature parity with AWS, legacy cleanup, UX copy updates, OpenAPI regeneration

### Bug Fixes
- **Pod exec reconnect loop** — removed `connectionStatus` from `useCallback` deps (caused infinite WebSocket reconnects via effect re-fires); replaced with `useRef`
- **Distroless container handling** — catch `ValueError` from `WSClient.returncode` when exec fails on shell-less containers; show clear "no shell available" error
- **Pod logs scroll** — fixed `max-h` vs `h` flexbox overflow issue; used fixed `h-[90vh]` so `flex-1` children can calculate their share
- **Radix DialogContent warning** — suppressed `aria-describedby` console warning
- **QKView: 10+ fixes** — CWC pod label (`app=cwc`), curl connection failure detection, protobuf unknown field rejection, tar-stream binary encoding, server cert CA mismatch

---

## v2.10.67 (2026-02-27) — Docker Diet + Bulletproof Upgrades

### Docker Diet Sprint (13/14 tasks)
- **Multi-target Dockerfile** — split monolithic image into `api`, `worker`, `beat` targets; API image excludes git/tofu/helm/kubectl (150MB+ savings)
- **Infracost made opt-in** — `INSTALL_INFRACOST` build arg, no longer installed by default
- **Trimmed apt packages** — removed build-essential, python3-dev, and other unnecessary packages from production image
- **CI Docker layer caching** — `docker/build-push-action` with GitHub Actions cache backend
- **Image size gates** — CI fails if image exceeds threshold
- **Root `.dockerignore`** — excludes `.git`, `node_modules`, `__pycache__`, docs
- **SHA256 checksums** — all downloaded binaries verified against pinned checksums
- **Lazy boto3 imports** — CLI-only deps imported inside functions, not at module level (prevents API container crashes)

### Upgrade Sprint (14/14 tasks)
- **Bulletproof upgrade flow** — pre-upgrade safety checks, post-upgrade verification, global upgrade lock indicator
- **Upgrade state persistence** — stored in `ApplicationSetting` DB table, survives container restarts
- **Frontend upgrade UI** — `BnkUpgradePanel` with live progress, lock indicator, and rollback support

---

## v2.10.63 (2026-02-27) — Contract Testing Sprint

### Contract Testing (31 tasks, 4 phases)
- **OpenAPI type generation pipeline** — `scripts/generate-openapi.py` produces `openapi.json`, `openapi-to-ts` generates TypeScript types
- **264 payload assertion tests** — every frontend mutation now captures `request.json()` and asserts shape against backend Pydantic schemas
- **6 payload bugs found and fixed** — including `PUT /api/settings` body wrapping, `importClusterConfig` missing wrapper
- **Negative schema tests** — 8 test suites covering system, projects, K8s, Helm, operators, drift, stacks, auth domains
- **CI gates** — OpenAPI freshness check + TypeScript type check added to pipeline

---

## v2.10.60 (2026-02-26) — Multi-User Ownership

### Features
- **User management page** — admin-only `/users` with full CRUD, React Query hooks
- **Project ownership** — `user_id` FK on Project model, Alembic migration v2_041 with backfill
- **3 ownership dependencies** — `require_project_owner`, `require_module_owner`, `require_cluster_owner`
- **~80 endpoints enforced** — all mutating endpoints gated by ownership (admin bypasses)
- **Ownership transfer** — `POST /api/projects/{id}/transfer` with audit trail
- **"My Projects" filter** — sidebar toggle between owned and all projects

### Bug Fixes
- **Auth test regression** — `getUsers` returns `{users, total}` not array after MU-006
- **Radix focus-scope flaky** — `dispatchEvent` TypeError fix with `vi.useFakeTimers`
- **Cost estimate test** — create real module entity for `require_module_owner` dependency

---

## v2.10.53 (2026-02-25) — Test Coverage Expansion

### Testing
- **4,830+ tests total** (up from ~860) across backend and frontend
- **Frontend Phase 2** — 788 tests across 91 files (hooks, pages, dialogs, widgets, layouts, integration)
- **Backend Phase 3** — 92 integration route tests across 8 domains
- **Backend component tests** — 6 waves covering execution engine, services, and edge cases
- **E2E Phase 4** — 10 Tier 1 Playwright specs (51 tests), 7 page objects, Tier 1/2 split

### CI
- **Phased CI pipeline** — 4 phases (lint → component → integration → security/docker) with merge gates
- **8 parallel CI jobs** — including operator, proxy, and DB migration tests
- **Coverage thresholds** — frontend 15%, backend 40% (enforced in CI)
- **ESLint zero warnings** — 645 warnings eliminated across the frontend

### Bug Fixes
- **Memory leak** — kubeconfig temp files never deleted in health monitor task
- **SSH credential visibility** — `ssh_credential_id` missing from project API responses (Pydantic response model silently stripped it)
- **Ed25519 key generation** — switched from paramiko (lacks `.generate()`) to cryptography library

---

## v2.10.47 (2026-02-23) — Test Coverage Phase 2: Backend Unit Tests

### Testing
- **6 new backend unit test suites** covering core service modules:
  - `test_variable_assembler.py` — 47 tests (7-layer chain, transforms, JWT guard, destroy mode)
  - `test_opentofu_runtime.py` — 21 tests (workspace prep, init, plan, apply, destroy)
  - `test_secrets_service.py` — 25 tests (encrypt, decrypt, file upload, validation)
  - `test_kubernetes_engine.py` — 20 tests (apply, destroy, placeholder injection, KNOWN_PLURALS, error suggestions, helm ops)
  - `test_helm_service.py` — 21 tests (install, upgrade, rollback, uninstall, repo management)
  - `test_routes_execution.py` — 23 tests (plan, apply, destroy endpoints, auth, concurrency)
- **Total: 861 backend tests passing** (up from 704), 154 frontend tests passing
- Zero regressions

---

## v2.10.42 (2026-02-23) — Docker Image Security Fix (All 5 CI Jobs Green)

### Docker
- **Tool upgrades** — OpenTofu 1.11.4→1.11.5, Helm 3.17.0→3.20.0, kubectl 1.32.2→1.32.12, Infracost 0.10.39→0.10.43
- **Trivy scan now passes** — added `.trivyignore` for Go stdlib CVE-2025-68121 (no upstream fix available, all tools built with Go < 1.25.7) and CVE-2024-45337 (not exploitable in our context)
- **Infracost go-git fix** — v0.10.43 includes updated go-git dependency fixing CVE-2025-21613

### CI
- **All 5 CI jobs now pass:** Backend Tests, Frontend Checks, Security Audit, Docker Build, Docker Image Scan ✅

---

## v2.10.41 (2026-02-23) — CI Pipeline Fix

### Backend
- **Ruff lint clean** — fixed 4,700+ lint errors across 272 files (I001 import sorting, W293 whitespace, F401 unused imports, E722 bare excepts, E741 ambiguous variables, UP035 deprecated typing, F821 undefined names)
- **Per-file-ignores expanded** — `pyproject.toml` now properly ignores E402 for files with intentional deferred imports (main.py, celery_app.py, routes, services, tasks, modules)

### Frontend
- **ThemeProvider in test wrapper** — `test-utils.tsx` now wraps with ThemeProvider, fixing Login component tests
- **Login test assertions fixed** — updated to match actual component text and zod-based validation (not HTML required)
- **Hook error test timeouts fixed** — changed MSW error status codes from 502/503 (which trigger axios retry interceptor) to 500 for immediate error propagation

### CI
- All 4 CI jobs now pass: Backend Tests (ruff + pytest), Frontend Checks (lint + test + build), Security Audit, Docker Build

---

## v2.10.40 (2026-02-23) — Codebase Review & Architecture Improvements

### Architecture
- **BaseService pattern** — `services/base_service.py` with shared `get_or_raise()`, `_get_project()`, `_get_module()`, `_get_cluster()` helpers; 5 services refactored to extend it
- **ProjectCRUDService** — extracted ~500 lines from fat `routes/projects.py` controller into dedicated service
- **Project model decomposition** — extracted `ProjectBackendConfig`, `ProjectCloudConfig`, `ProjectEncryptionConfig`, `ProjectInfraConfig` from 64-column god-model via 4 new Alembic migrations (v2_035–v2_038)
- **Association tables** — replaced JSON columns (`deployed_modules`, `successful_modules`, etc.) with proper relational tables
- **Startup decomposition** — `main.py` lifespan split into testable `startup_steps.py`
- **16 string enums** — `models/enums.py` with type-safe `(str, Enum)` classes for all status fields (no DB migration needed)

### Backend
- **Celery retry config** — `autoretry_for`, `retry_backoff`, `retry_jitter` on all infrastructure tasks
- **Session management migration** — all Celery tasks use `get_db_context()` context manager
- **CallbackTask consolidation** — 3 duplicate implementations merged into one (bug fix)
- **Silent exception swallowing fixed** — task files now properly log and re-raise
- **Pydantic schemas** — new `schemas/drift.py` and `schemas/stacks.py` for typed API responses
- **Dead AWS SSO columns removed** — Alembic migration v2_035
- **Codebase review document** — `docs/CODEBASE_REVIEW.md` with prioritized findings

### Frontend
- **K8s hooks split** — monolithic `useK8s.ts` (859 lines) decomposed into 6 domain-specific hooks (`useBnk`, `useClusterCRUD`, `usePods`, `useResources`, `useRollouts`, `useTunnels`)
- **react-hook-form + zod** — `CreateProjectDialog` wired with schema validation
- **Frontend logger** — `lib/logger.ts` for structured client-side logging
- **Constants centralized** — `lib/constants.ts` for shared magic values

### CI/CD
- **Security audit enforcement** — CI pipeline now fails on security audit issues (IMP-024)
- **Docker compose override** — `docker-compose.override.example.yml` for dev customization

### Branch Cleanup
- Merged PR #40 (codebase review fixes) and PR #41 (BaseService + model extraction)
- Resolved 43 merge conflicts across overlapping PRs
- Merged `agent/sprint-15-phase-4` (8 LOW priority fixes) and `agent/sprint-15-e2e-tests` (E2E tests)
- Deleted all feature branches — main is the only branch

---

## v2.10.32 (2026-02-19) — Safety & Integration Fixes

### Backend
- Fixed CRD plural derivation — moved `KNOWN_PLURALS` to a shared module-level dict in `kubernetes_engine.py`, used by config export, config promotion, and snapshot restore (previously each site guessed with `kind.lower() + "s"`, breaking hyphenated CRDs like `network-attachment-definitions`)
- Added JWT authentication to WebSocket endpoints (`pod exec`, `log follow`) — validates token query param before accepting the connection, closes with `4401` on failure
- Removed `/health` from operator polling bypass list in auth middleware (operator health checks now go through standard JWT auth)
- Fixed transaction boundaries in config promotion — helper `_log_promotion` now flushes instead of committing; route-level `db.commit()` added to both success and error paths
- Changed audit user fallback from `"admin"` to `"system"` in operators and config promotion routes
- Fixed operator install YAML — `CONTROL_PLANE_URL` now resolves dynamically from ngrok tunnel or request Host header instead of the placeholder `<BNK_FORGE_HOST>`
- Implemented terminal resize for pod exec WebSocket via K8s exec channel 4

### Frontend
- Fixed drift check history — response is a flat array, not `{ checks: [] }`
- Fixed Helm chart values dialog — removed extra `.data` nesting on `valuesData` access
- Fixed credentials API extractor — added missing `.then(res => res.data)`
- Fixed Helm values API calls — added proper type annotations and `.then(res => res.data)` extractors
- Added `ErrorBoundary` component — catches chunk-load failures with a "new version available" prompt, generic error recovery, and a `NotFound` (404) catch-all route
- Added error states to Fleet health page and Snapshot history (shows message instead of silent failure)
- Removed dead `useWebSocket` hook and its 184-line test file (WebSocket connections are handled by `NotificationProvider` and the new authenticated WS endpoints)

### Cleanup
- Replaced `console.log` / `console.error` calls with user-facing toast notifications in `KubernetesV2`, `ProjectDetailV2`, `ModuleOutputsViewer`, `NotificationProvider`, and `SSOAuthDialog`
- Fixed Command Palette navigation — `/deployments` → `/tasks` (matching current route structure)
- Disabled placeholder "Environment settings" menu item (was logging to console on click)
- Tightened `moduleToAction` type from `any` to `ProjectModule | null` across project detail components

---

## v2.10.6 (2026-02-18) — Documentation Overhaul & Vision

### Documentation
- **New:** `docs/PRODUCT_VISION.md` — Where BNK-Forge is heading (three horizons, success metrics, architecture principles)
- **New:** `docs/UX_ROADMAP.md` — Making K8s + network functions ridiculously easy (4 phases, detailed UX improvements with progressive disclosure)
- **New:** `docs/ENGINEERING_IMPROVEMENTS.md` — Technical debt, testing strategy, reliability improvements (12 prioritized items)
- **New:** `docs/archive/OPERATOR_GUIDE.md` — Operator deployment guide retained as archived reference after kubeconfig-first became the primary path
- **Updated:** README.md — New identity ("Deploy, Operate, Monitor BNK"), updated architecture diagram, v2.10.6 version, restructured features around Day 1/Day 2
- **Updated:** Documentation sweep at the time refreshed INSTALLATION, USER_GUIDE, TROUBLESHOOTING, and `docs/architecture/README.md`
- **Updated:** Architecture README now links to new vision docs

### Cleanup
- **Removed:** `configs/README.md` — referenced Terragrunt/TerraDash (dead project names, wrong tool)
- **Removed:** `configs/example/sample-module/terragrunt.hcl` — legacy sample from v1
- **Removed:** Root `TROUBLESHOOTING.md` — was a dev session log, not user documentation
- **Removed:** `backend/seed_stack_templates.py` — dead code, replaced by `services/stack_template_seed.py`

---

## v2.10.0 (2026-02-17) — Sprint 8: Enterprise Readiness

### Sprint 8.3 — Operator Production Hardening (`30f3204`)
- Operator TLS: SSL context for wss/https, CA cert support, `TLS_INSECURE` for dev
- Polling auth: `register-poll` endpoint, token validation on all polling paths
- Heartbeat: exponential backoff with jitter (±30%), missed heartbeat detection, stale cleanup
- Multi-cluster fan-out: `send_command_to_multiple()`, fan-out API (by IDs/labels/all)
- Metrics: 8 Prometheus-compatible metrics, structured JSON logging (`LOG_FORMAT=json`)
- Health watcher: shared handlers, configurable intervals
- Helm chart v1.1.0: TLS, ServiceMonitor, PDB, NetworkPolicy, TLS CA Secret
- Celery Beat: `operator-cleanup` task every 2 minutes
- Tests: 42 new (token, connection, fan-out, auth, schemas)

### Sprint 8.2 — BNK Upgrade Workflow (`5d94cb3`)
- `BnkUpgrade` model with full status lifecycle (planning→ready→in_progress→completed/failed/rolled_back)
- `BnkUpgradeService` (~650 lines): version parsing, pre-checks, 9-step upgrade plan, rolling execution, health gates, rollback
- 8 API endpoints for version listing, plan creation, execution, rollback, history
- `BNKUpgradePanel` frontend component (~470 lines) with live progress
- Tests: 54 new (version parsing, pre-checks, plan generation, health evaluation)

### Sprint 8.1 — RBAC Enforcement (`1747cf0`, `83d7139`)
- `require_role()` dependency factory applied to ALL 200+ routes across 22 files
- Frontend: `RoleGuard` component, `useRole` hook, role-filtered sidebar
- Health endpoint fix: `/api/system/health` exempt from admin requirement
- Config export rewritten to use kubernetes client (removed kr8s dependency)

---

## v2.9.0 (2026-02-16) — Sprint 6-7: Day 2 Operations

### Sprint 7.3 — Config Export (`cb28691`)
- Export 27 BNK resource types as YAML/JSON snapshots
- Import config to target cluster via server-side apply
- Diff two cluster configurations

### Sprint 7.2 — Drift Detection (`cb28691`)
- K8s-engine drift: renders desired manifests, fetches live state, diffs spec-level fields
- Helm drift: compares rendered values against deployed release values
- Alert wiring: fires `drift_detected` events to configured channels
- Dashboard drift banner with per-module status

### Sprint 7.1 — Webhook Alerting (`2e4d0c2`)
- `AlertChannel` model: webhook/slack/msteams/email, rate limiting, delivery stats
- Alert dispatch service: Slack Block Kit, MS Teams Adaptive Cards, generic webhook
- Health monitor task (60s Celery beat): fires alerts on severity change
- AlertChannels UI on System page

### Sprint 6.3 — Region Rename (`2e4d0c2`)
- Alembic migration: `aws_region` → `region` on projects, credential_templates, environments
- 40+ backend + 30+ frontend references updated
- Backward compat: OpenTofu modules still receive `aws_region` (aliased)

### Sprint 6.1 — Dead Code Removal (`2e4d0c2`)
- Deleted `AWSAuthConfig.tsx` (283 lines, never imported)
- Renamed ~15 AWS-branded labels to provider-neutral
- Removed hardcoded `us-west-2`/`us-east-1` defaults from 12 files

---

## v2.8.1 (2026-02-16) — Weeks 1-5: Foundation

### Week 5 — Provider-Neutral Refactor
- `project_type` model field with conditional Create Project dialog
- On-prem stack template ("F5 BNK 2.2 on On-Premises (Bare Metal / VM)")
- Provider-neutral error messages, workflow guides, location badges

### Week 4 — Operator + Connectivity
- Operator skeleton (~750 lines): 8 command handlers, Helm chart, health monitoring
- 5 connectivity modes: direct WS, reverse SSH, polling, ngrok, in-cluster
- Cluster linking UI, OperatorEngine for operator-mode deployments
- SSH tunnel management: per-cluster SSH credentials, managed tunnels in backend container
- Cluster scanner (16 parallel K8s API calls), adaptive module selection
- Built-in module catalog (self-registering at startup, no Git sync)

### Week 2-3 — K8s Engine + Health Dashboard
- 20 Python module definitions (18 manifest + 2 Helm) — zero OpenTofu for BNK
- K8s engine via kr8s (server-side apply), 7-layer variable assembler
- BNK Health Dashboard (default landing page)
- Helm OCI registry auth for repo.f5.com
- 364 unit tests

### Week 1 — Auth + Quick Wins
- JWT authentication (24h tokens, HS256, admin/operator/viewer roles)
- Visual refresh: blue accent, dark mode default, zinc grays
- Audit trail: middleware, user attribution, paginated UI
- 17 quick wins: dead code, DRY Docker Compose, version management, error consistency
