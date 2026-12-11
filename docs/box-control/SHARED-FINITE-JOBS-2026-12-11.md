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
