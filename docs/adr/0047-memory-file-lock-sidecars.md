# ADR-0047: Cleanup and placement of memory-file lock sidecars

**Status:** Proposed (deferred pending trigger)

**Date:** 2026-12-04

**Tracking:** [#2395](https://github.com/memtomem/memtomem/issues/2395)

## Proposal

Keep the adjacent lock for writable managed memory files. Leave cleanup to an
operator who can keep every participant stopped for the whole operation.
The [indexing guide](../guides/configuration.md#lock-sidecars-namelock)
gives the ignore rule for users who only want a clean Git status.
[PR #2393](https://github.com/memtomem/memtomem/pull/2393) introduced
that rule in the guide and left cleanup and relocation open.

### Cleanup

The lock file has to retain its identity across replacement of the data
file and across handoffs between processes. On POSIX, a waiter can already
have the sidecar open while another process holds the exclusive lock.
Unlinking it under that lock leaves the waiter with a reference to the old
inode. A later caller can create a different inode at the same name. Both
callers can then acquire an exclusive lock. The same problem applies to an
old sidecar whose data file has disappeared.

On Windows the current open mode denies delete sharing. Even the sweeper's
own open handle blocks deletion with a sharing violation (WinError 32).
While deletion is pending, a new open can fail with access denied (WinError 5).
A Windows-only sweep could skip busy files, but it would give users on
different platforms different cleanup guarantees. A filename matching
`.*.lock` is also insufficient evidence that memtomem owns the file.

**Revisit a cleanup command** when it can identify the sidecars it owns,
drain existing holders and waiters, and exclude new opens until the last
sidecar has been removed. That requires either a gate observed by all
callers (including synchronous
`_file_lock` users and older binaries), or an external maintenance window
that the command can verify and that prevents restarts on every sharing
host. An empty instance registry, a presence-marker check and an operator
passing `--all-stopped` each leave concurrent CLI startup possible.

### Relocation

Writable managed sources retain the adjacent sidecar, including on shared
filesystems. Memory-file writers that acquire this sidecar, including the
LangChain projection writer and synchronous repair, take the per-user runtime
lock first. A bulk mutation takes the distinct runtime locks in key order
before taking any adjacent sidecars. A missing parent still withholds
permission to write source bytes where the adjacent open requires it.

For [#2501](https://github.com/memtomem/memtomem/issues/2501), registering a
root in `read_only_memory_dirs` explicitly opts it into an exception to
condition 2 below. Indexing and namespace changes take the runtime lock and
open an existing adjacent sidecar for reading without creating one. Processes using
the same runtime lock and resolved source path can therefore exclude a writer
that follows this protocol even on its first write.

**Concurrent writes to a read-only root by a memtomem process outside that
runtime lock's domain are unsupported.** This includes older adjacent-only
versions, other OS users or hosts, and processes using different runtime
directories or mount paths. Pre-creating the sidecar on the writable side can
mitigate the risk for peers that honor it on a filesystem supporting advisory
locks. This mitigation does not establish first-acquire interoperability.

**Revisit relocation for managed files** when a design for a concrete
case such as #2501 meets the following conditions. Condition 2 continues
to apply in full to writable sources, which create the adjacent sidecar.

- **Who shares the key?** A central store such as
  `~/.memtomem/locks/<hash-of-resolved-path>` splits two OS users
  who access the same source. The current `0600` sidecar can refuse a
  second user, whereas separate locks could let both writes succeed. A
  local lock directory also splits hosts sharing NFS or SMB. Different
  mount paths can hash differently even with a shared lock directory.
- **How do versions interoperate?** Show how an older adjacent-only writer
  and a new process exclude each other from the first acquire, including
  after a rollback. Specify who owns the new store and what keeps a
  cleaner or directory replacement from changing a live lock's identity.
- **What authorizes a write if the source directory vanishes?** Today
  `async_memory_file_lock` confirms a missing parent after the adjacent
  open fails with `ENOENT` or `ENOTDIR`. Its callers can still remove index
  rows but must refrain from writing source bytes for that acquisition.
  Success opening a central lock says nothing about the source directory.
  Preserve that decision even if the directory reappears during the operation.

A relocation proposal should show that an old writer and a new indexer
contend even on first use for a writable source, that aliases converge on one lock, and that a
delete can remove index rows without recreating a vanished directory.
Keep multi-file acquisitions in the documented order and update the
`IndexEngine._locked_index` entry in
[the acquisition guard](../../packages/memtomem/tests/test_context_c0_prelude_guard.py)
if the acquire changes. This decision concerns the memory-file domain.
Context artifacts, settings and configuration have their own adjacent locks.
