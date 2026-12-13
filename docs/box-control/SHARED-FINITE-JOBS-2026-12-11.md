# Shared finite-job client and I/O contract (PR25 successor)

The exact root-control #65 3f5e5ed4 protected store is not a complete
server: no shared daemon dispatcher, independent admission or systemd
shared job adapter exists there. The exact producer #44 0cf9a469 still
uses isolated controller metadata paths. Do not enable CLIENT_COMPLETE.

Box-control adds distinct shared job APIs, with a separate flat job store
and request signing domain. Existing BuildJobs observation/cleanup logic
is reused; durable starting precedes dispatch and is never resent on
refresh. Shared RPCs carry root_id, workspace_id, workspace_request,
job_id, request_id (controller-issued ordinary command token), and the
exact ordinary command body on prepare/start. No isolated register/copy.
Workspace release/integration/root release require locally released and
cleaned jobs; server must independently prove process and mount cleanup.
Unknown outcome cannot authorize integration. Cgroup I/O evidence must be
bound to job, boot, InvocationID and retained before unit removal; missing
evidence remains missing, never zero. Job logs/process readback and
privileged cgroup evidence producer still need agreement.

Root status proposed exact response: root_id,state,binding,pending,prefix,
import_io,integrations,footprint_absent,jobs,cleanup_verified. Retain #65
import and integration fields; cleanup_verified is independent cross-store
job/process/mount proof, NOT #65 storage-only absence. Include retained
job records (IDs, workspace, process_cleanup_complete, resources_released,
cgroup_io). Need authenticated absence when local row is missing, including
retained tombstone/foreign-peer handling. Release receipt commits locally
only after root cleanup proof. Reclamation status is read-only evidence;
destructive pruning remains disabled until actual server proof and retention
transaction are reviewed. Status is a snapshot, not a writer fence.

For oversized integrate requests keep 1 MiB transport frame. Replace only
output_inventory in wire request by inventory_ref={kind:package-result-v1,
rows_sha256,rows_count,rows_bytes}. Logical request_id unchanged, hashes
canonical full request. Receiver must derive exact package result.json from
bound workspace, validate protected path/inode/peer and bounded file size,
read once (max 64 MiB canonical rows; independently cap full result record),
validate result identity/rows/count/bytes/digest, reconstruct full request
and compare request_id before any intent, use the same reference for status.
No arbitrary reference path or partial inventory. Requires reviewed server
decoder before capability advertisement. Capabilities add
inventory-reference-v1 and root-cleanup-proof-v1.

Source pair test uses actual #65 SharedStore filesystem through actual Unix
socket, test-only dispatcher, and simulated finite-job mechanism/authority.
Eight package integrations, one compiler import, exact pending integration
retry, zero development hash bytes. Not production daemon or native PID1
proof. Separate exact producer integration and native acceptance required.

## Recovery successor, exact #65 770f2825

Keep the final wire and protected storage unchanged. The local client now
supports cancel_shared_build_request with the original token and canonical
command for a producer checkpoint preceding a local job. It writes
cancellation intent, reconciles prepare if no start could have been sent,
requires cancel(None) (privileged non-attempted start and unit/slice absence),
cleanup and historical not-started evidence. No submission from cleanup.
Uncertain starts never dispatch again; observe, bind the actual invocation
before cancellation, or hold unknown if the daemon cannot prove non-attempt.
A bounded retry covers only the exact transient child PID/cgroup observation
error; all other failures retain original state.

Historical observe after cleanup verifies terminal job/boot/invocation and
retains the final slice and earlier raw I/O evidence (None is unavailable,
not zero). Individual release requires this evidence; retained receipts
and fresh cross-store cleanup_verified + footprint_absent prove reclamation
without deleting records.

An unresolved first open may be followed only by abandoned release. Never
replay that open after abandonment intent. If a retained protected opening
exists, ordinary release disposes it without completing import. For a
genuinely unaccepted opening use shared_abandon_unaccepted_open(exact_open,
request_id), which writes both intent records then stores an independent
root-status absence proof (state absent, both cleanup booleans, no jobs,
prefix, import or integrations). It does NOT fabricate a privileged
release receipt. Producer must retain a separately typed absence
disposition; if absence is refused because opening exists, use exact
abandoned release; other ambiguity holds. Reclamation rechecks status.

Activation remains a separate reviewed change: CLIENT_COMPLETE false and
root-control CAPABILITY_COMPLETE false, no production daemon configuration.
Only exact independently reviewed Box/root/producer tuple plus build-record
and installed import/grant/STATE/peer selection may enable the two gates;
producer property already checks both via exact capabilities. Require
actual producer checkpoint abandonment and reclamation tests, complete
combined graph/publication review, native systemd252 and journal/exit-hook
acceptance before live use. No environment override or capability fallback.

### Newer privileged recovery successor

Root-control cf74b972 adds direct cancel(None) for a never-prepared job
and a protected retirement receipt for unpublished roots. Prefer direct
cancel; only the exact old 770f2825 refusal "shared job was not prepared"
permits same-ID preparation reconciliation under durable no-start intent.
Use shared_abandon_open(exact_open,request_id) to persist both local intents
and request actual abandoned release, without ever issuing open. The
absence-only proof API remains separate for the older 770f2825 contract.
Image-build b080ea0d consumes checkpoint-only cancellation. Retain
producer opening identity and route opening-only abandonment through
shared_abandon_open on the newer server. Test matrix pins both server
revisions and this exact combined producer reference.

The newer server's protected /etc/zog/shared-execution.json configuration
selects recovery or enabled mode, with a daemon lease and selected
journal broker required for enabled mode. It refuses root execution
peers in enabled mode. Local client gate stays false until independent
tuple acceptance; recovery mode must not advertise new work. Deployment
must attest nonroot peer, installed imports, grants, STATE and writer
fence and preserve historical records. No deployment or mode changes here.

### Recovery-mode client gate

After independently enabling the static client gate, new root/workspace
admission, integration and command preparation/start still require the
full remote capability. Already-bound observation, cancellation, release
and reclamation use the exact authenticated recovery RPCs even when the
new daemon's recovery mode refuses capability advertisement. No generic
error fallback or new command starts. Producer must likewise distinguish
an explicitly selected recovery-only port from the full execution
capability in abandonment (do not relax new-build require_port). Hosted
recovery-mode test restarts the actual daemon without execution capability
and verifies checkpoint-only retirement, no prepare/start and final
cleanup status. This does not enable production CLIENT_COMPLETE.
