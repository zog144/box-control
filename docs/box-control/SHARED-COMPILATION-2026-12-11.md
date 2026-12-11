# Shared compilation issue #24 — provisional source slice

Producer reference: image-build 9175bacb29798f9186969c51efc282f7debabec8.
Base is the Fonts box-control b5903779 revision, not the recovery-only R5
runtime. Do not change either installed selection.

The exact producer JSON request operations are open, workspace-open,
workspace-release, integrate and release. The proposed separate privileged
RPC envelope is shared_compilation_{capabilities,call,status} with
shared_contract=zog-shared-compilation-v1, canonical Project and (except
capabilities) complete request and SHA256 request_id. Status must be
serialized by the daemon and must never mutate. An absent result must
prove that the precise operation was never accepted, with no pending
effects. Pending or ambiguous returns hold. Peer is kernel-authenticated
by the daemon; the client expects a receipt binding with project_root,
uid and gid, never sends identity selectors. The exact terminal receipt
must remain stable on retry. This wire proposal awaits independent
root-control #64 agreement.

Local ledger uses flat per-operation JSON under state/build-shared and
the existing ProjectLock. Save request and sequence before call, receipt
after. Retry visible intent with directory barrier and authoritative status
before any same-ID send. A lost terminal reply reconciles via status.
Rebuild integration prefix from retained receipts, refuse stale prefix,
foreign attempt workspace, changed result/replacement identity, incomplete
completion, unresolved operations and other shared roots. While any root
is retained or ambiguous, ordinary Project mutation is fenced. No root
content traversal, copying, mutation or hashing in this client. Existing
ordinary wire and job records remain unchanged.

**Not complete, not enabled:** CLIENT_COMPLETE remains False; no producer
capability is advertised. Need independent privileged implementation,
finite command job routing with workspace identity and existing authenticated
job/cgroup evidence, authoritative root/pruned-row absence, actual adapter
routing and reclamation integration, negative and exact real-client/daemon
tests. Do not flip the gate just because mocked lifecycle tests pass.
Missing local record yields unresolved, not absence. Existing 1 MiB RPC
framing is enforced before intent; large inventories need a jointly
reviewed bounded transfer format. No fallback or live execution. Ordinary
Project writers must be fenced through native operation including old
client versions; source ledger is not a global Host writer fence.
