# R5 pre-job release interruption contract

Separate successor to box-control #21 b5903779, paired for this operation only
with root-control #59 37dec2d88e48dd35ed7fe8faf7052a698261a83a.
The old schema-3 exact resource marker is atomically replaced by a release
interlock containing the same resource entity and canonical intent digest.
Only the exact public release operation can pass this marker. No generic
recovery, registration retry, or retention runs in the dedicated recovery
lane; no associated job or unrelated pending record publication is admitted.
An unrelated ordinary admission with a registering resource marker fails
closed rather than retrying registration. Existing explicit same-resource
registration recovery before release intent is unaffected.

The release interlock remains until the resource's released record has been
durably synchronized. On retry, a visible interlock is re-fsynced; a
releasing row reissues only the idempotent #56 release, and a released row
only re-establishes the local barrier and removes the marker. Unexpected
pending publications or mismatched intent remain held; no forced cleanup.
The operator must keep all old clients, producers and other writers fenced
through the operation, including restart, and not downgrade while the new
marker is present. This narrowly covers the retained registering/no-job
shape; not a general legacy or partial-import recovery mechanism.

Run the exact-pair CI using disposable resources, separate client processes,
real kernel peer, real daemon handler and #56 absence backend. Baseline
tests reproduce the two original unlink windows. No live Host operation or
R5 authorization follows from source CI. Keep Fonts #40 pins separate.
