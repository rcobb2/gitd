# gitd design

A Git server in Blood with three levels:

- **Remote** (GitHub or any Git host): finished branches only, published on purpose.
- **Keeper**: full copy of every repo. Keepers sync with each other. None is in charge.
- **Worker**: one task (usually an agent process) with one branch and recent history, hosted on a machine.

Machines reach each other over a Tailscale tailnet. Commits are ordinary SHA-1 Git commits; gitd never
rewrites or annotates them. Repos are ordinary bare repos that stock `git` (including `git gc`) can use.

## Ground rules

- Serving clone/fetch/push is pure Blood: no `git` subprocess in `pkt`, `httpd`, `repo`, `refs`, `packin`,
  `packout`, `reach`, `upload`, `receive`. Checkouts, keeper sync transport and publishing run the
  installed `git`; secrets run `age`.
- Never run hooks or any code that arrived by push.
- Fetch is protocol v2 only. Push is protocol v0/v1 `receive-pack` (v2 has no push).
- Validate before trusting: names, lengths, checksums, sizes. Bad input returns an error, never a trap.
- Everything a client can make grow has a limit constant at the top of its file.
- A crash at any point leaves refs pointing at complete objects. Order: pack fsync -> idx fsync ->
  connectivity check against the quarantined pack -> rename into `objects/pack` -> refs. A pack that no ref
  accepts is never installed.
- Untrusted keys go in `std.SecureMap`, not `Map`.

## On disk

```
<root>/repos/<name>.git/            bare repo; name = 1-3 segments of [a-zA-Z0-9._-], no leading '.', no '..'
    refs/heads/*, refs/tags/*       normal refs
    refs/gitd/*                     internal; never advertised to clients except keepers
    refs/gitd/kept/<unix>/<oid>     overwritten or deleted tips, kept 30 days
    gitd/tmp/                       quarantine for incoming packs, and replies being sent
    gitd/push-lock                  held shared by each running push
<root>/config                       key = value lines
<root>/maintenance-lock             held while one server maintains the repositories
```

A worker branch is `agent/<machine>/<worker>/<topic>`, i.e. `refs/heads/agent/...`.

## Modules (namespace `gitd.<module>`, one `<module>.blood` + `<module>_tests.blood` at the repo root)

`core.blood` (namespace `gitd`) holds `Error`, `In`, `Out`. Signatures below are the contract between
modules: `R` = `needs { std.sys.Fs } fails { gitd.Error, git.Error, std.sys.IoError }`.

### pkt
`enum Packet { Data { bytes: Vec<u8> }, Flush, Delim, ResponseEnd, Eof }`
`put(mut out: Bytes, data: [u8])`, `put_str`, `flush(mut out)`, `delim(mut out)`;
`struct Reader`, `Reader.new()`, `Reader.next(mut r) -> Packet needs { gitd.In } fails { gitd.Error, IoError }`,
`Reader.read_rest(mut r, mut into: Bytes, max) -> u64` (raw bytes after the packets: buffered ones first, then `In`).
`band(mut out: Bytes, channel: u8, data: [u8])` splits into side-band-64k packets (max 65515 data bytes each).

### httpd
Own small HTTP/1.1 server. `struct Request { method, path, query, headers, ... }`, one request per connection,
always `Connection: close`. Request bodies (Content-Length, chunked, `Content-Encoding: gzip`,
`Expect: 100-continue`) are exposed as a `gitd.In` layer that streams from the socket; responses as a
`gitd.Out` layer using chunked encoding. Strict parser: reject both CL+TE, duplicate CL, bare CR/LF, obs-fold.
Pool of acceptor tasks (`std.tasks.for_n_unordered`, in groups of 64, its maximum), header size/time limits.
A connection that stays silent for 120 s, or moves less than 60 kB in any 120 s the server spends blocked on
it (500 B/s), is dropped. Time spent making a reply is not blocked time.

### repo
`open(root: str, name: str) -> git.Repo R`, `init(root, name) R`, `list(root) -> Vec<str> R`,
`valid_name(name: str) -> bool`, `quarantine_dir(repo: git.Repo) -> str`.

### refs
`struct Update { name: str, old: git.Oid, new: git.Oid }` (zero oid = absent).
`list(repo, include_internal: bool) -> Vec<git.refs.Ref> R` sorted by name, peeled tags filled in.
`apply(repo, updates: Vec<Update>, keep_old: bool, now: i64) -> Vec<Result<(), gitd.Error>> R`
compare-and-swap per ref with Git-compatible `<ref>.lock` (O_EXCL), fsync, rename; deletes also rewrite
`packed-refs` under `packed-refs.lock`; D/F conflicts are errors; stale empty dirs removed.
`keep_old` records the old tip under `refs/gitd/kept/`. `expire_kept(repo, now) R`.

### packin
`struct Ingested { pack_path: str, idx_path: str, count: u32, tips... }`
`ingest(repo, spool_path: str, fsync: bool) -> Ingested R`: takes a file holding exactly one pack stream,
verifies header, every object, trailer SHA-1, resolves OFS and REF deltas (thin bases from the repo are appended
to complete the pack), writes `.idx` v2, all inside quarantine. `install(repo, move i: Ingested) R` renames both
into `objects/pack` (`pack-<hash>.pack` before `.idx`). `discard(i)`.
Memory must stay bounded: do not hold the whole pack or all inflated objects at once.

### packout
`write(repo, mut store: git.object.Store, objects: Vec<git.Oid>, progress...) needs { Fs, gitd.Out }`:
writes a valid pack stream (header, entries, SHA-1 trailer) to `gitd.Out`. v1 has no deltas; copying already
compressed bytes from existing packs is a later optimisation.

### reach
`struct Want { wants: Vec<git.Oid>, haves: Vec<git.Oid>, client_shallow: Vec<git.Oid>, depth: u64 (0 = none),
deepen_since: Option<i64>, deepen_not: Vec<git.Oid>, include_tag: bool, blob_none: bool }`
`struct Plan { objects: Vec<git.Oid>, shallow: Vec<git.Oid>, unshallow: Vec<git.Oid> }`
`plan(repo, mut store, w: Want) -> Plan R`; matches what stock `git rev-list --objects` would send (extra
objects are allowed only where stock git may send them). `connected(repo, mut store, new_tips, old_tips) -> bool R`:
everything reachable from `new_tips` exists. Iterative (no recursion on input depth).

### sync (pure part) - `syncstate`
An observed-remove map. Each live version is an object ID with a dot `(writer, counter)`. A repository's
causal context records the highest counter seen for each writer; dots from one writer are contiguous.
Recording a value removes only the versions the edit replaces and adds the next dot. A delete removes
the observed versions without adding a dot or a tombstone.

Merge keeps a version present on both sides, or present on one side if the other side's context does
not cover its dot. The contexts join by pointwise maximum. Covered absence means removal because
only an explicit edit removes a version from the state. Thus a stale copy cannot revive an observed
deletion, but a concurrent write has a dot the deletion could not have seen and survives. Merges are
commutative, associative, and idempotent. No rule depends on age, connectivity, or keeper membership.

### tailnet, config
`tailnet` turns a request proxied by `tailscale serve` into a `Caller` and answers `may_read` / `may_update`;
`config` parses `<root>/config`. Rules for whoever wires them to `httpd`:

- Local port: `local_caller()`, and **reject any `Host` that is not localhost/127.0.0.1/[::1]**. Without this a web
  page using DNS rebinding could act as the local user. Local clients do not see `refs/gitd/`, the secret store or
  `notify`, except with the header `X-Gitd-Peer`, which keepers send: that is how two keepers joined by an SSH
  tunnel sync. It allows no new writes, but with it any local account can also read what the refs no longer show,
  such as commits that were deleted or force-pushed away, and the encrypted secret snapshot.
- Tailnet port: `caller_from_headers`. A repeated `X-Forwarded-For` or `Tailscale-App-Capabilities` header counts
  as absent. (serve replaces both, so a tailnet client cannot supply them; checked in Tailscale 1.104.7
  `serve.go`. A process on this machine can connect to the port directly and can: local accounts are trusted.)
- Pass repo names without `.git`. Peer URLs use MagicDNS names, because serve routes by `Host`.
- Answer a repo the caller may not read exactly like one that does not exist.

### Protected branches, land
`receive.Policy.rejection` names why a ref may not change; `protect_default` guards the branch HEAD names against
deletion and any update that does not descend from the old tip (`reach.descends_from`, in the quarantined store).
`protect.<repo|*>` refuses every push to matching branches on both doors, `agent/*` excepted. `unsafe-push.<repo> =
yes` lifts both on the local door, but never allows deletion. Sync, `publish` fetches and `land` do not go through
`receive` and are not affected.

HEAD decides which branch that is. A new repository says `main`; while that does not exist, a push, a sync round or a
fetch from the followed remote calls `repo.adopt_head`: the other side's default, else main, master or the only
branch. `agent/*` and `conflict/*` never count. HEAD is not replicated afterwards; `gitd default` sets it per keeper.

`land` runs on the keeper: `merge-tree --write-tree` without a checkout, a connectivity check, then one
compare-and-swap under the repo lane after checking that the source has not moved. It never forces.

### upload, receive, serve
Fetch, push and HTTP routing. `serve.App(Site { root, capability, door }, gates, stop)` is one `httpd.Handler`
per listener. At startup `serve` removes the ref locks a killed server left (only those with a gitd witness).
`tests/e2e.py` drives the built binary with stock git; every change must keep it passing. `tests/server.py`
covers the limits and upkeep below.

`fetch --deepen=N` counts N commits beyond the shallowest boundary of the client that the wants reach, as
`upload-pack` 2.56 does.

#### Limits
- Connections: 96 acceptors per listener. One tailnet machine holds at most 32; over that the answer is 503 with
  `Retry-After`. The local door has no share of its own: git does not retry a 503, so callers queue in the backlog.
- Pack generation: clones take turns weighted by the repository's object count (room for 400k; each counts at
  least 100k), so four of an 80k repository run at once. Fetches of at most 2000 objects have 4 places of their
  own. A larger one found there starts over in the clone queue. The reply is written to a file in `gitd/tmp`
  under the turn and sent afterwards, so a slow reader holds neither turn nor caches. The gates are shared by
  both listeners. Pushes being ingested are not counted.
- glibc is held to two malloc arenas; without that, freed memory piles up per thread.
- Pushes are refused at 960 packs (`objread.MAX_PACKS` - 64).

#### Maintenance (`maintain`, config `maintenance = auto|off`)
Every minute `serve` looks for a repository with more than 50 packs (not counting kept ones) or 2000 loose
objects, and runs the installed git on it, one repository at a time, at nice 19 and idle disk priority:
`repack -d -l --cruft`, and removes day-old temporary files from `objects/pack`. Bitmaps, multi-pack-index and
commit-graph are not written; a cruft pack is an ordinary pack to our readers.

**It never deletes an object.** Unreachable ones stay in the cruft pack. Git does not read refs atomically
(`refs/gitd/` comes before `refs/heads/`), so a tip moved from a branch to a kept ref during a repack can be
seen under neither; with any expiry, two weeks included, an old tip is then lost. Reclaiming the space means
running `git gc` by hand while the server is stopped. A repository with a push running
is left for later, SIGTERM kills the run, and one that fails or stays over a limit rests for an hour.

### Commands
`gitd skill` prints `skill.blood`, the source of `skills/gitd/SKILL.md`; a test keeps the two the same.
Each area has `cli_<area>.blood` (namespace `gitd.cli_<area>`) exporting
`pub fn command(root: str, words: Vec<str>) -> u8 needs {...}`; `words` excludes the verb, keeps `--` and what
follows, and `help` prints usage. `main.blood` only dispatches. `--json` prints one JSON value on stdout and
nothing else there; human text and errors go to stderr when `--json` is set. Exit 0 ok, 1 failed, 2 usage.

### sync (keepers)
- Every `serve` start writes a fresh random incarnation to `<root>/node`. A repository adds it to the
  context on its first new value; idle restarts add nothing. A copied or rolled-back root therefore
  cannot reuse a previously published dot on a fresh start. While serving, the daemon remembers
  each repository's durable writer counter and rotates that repository's writer if its disk state
  goes backwards or disappears. Before capture, a jump of more than two seconds in wall time
  relative to monotonic time retires the active writers of all repositories. A VM restore that
  rewinds both memory and disk can still reuse a dot between restoration and clock correction,
  unless peer evidence has already triggered repair. The v2 wire format indexes a writer table
  of up to 65,536 entries. Local v1 state is discarded and current refs captured; peer v1 is refused.
- A round walks only versions this process has not walked in the last hour. A walked id counts only while its
  anchor under `TIP_PREFIX` exists, so a recreated repository is walked again at once. Objects lost under an
  anchor (corruption, a partial copy) can fail peers' fetches of that repository until that hour is over.
- Known cost: every opened object store parses and sorts each pack index, about 0.1 s for 180,000 objects.
- A peer counter ahead of a writer this process has used, or a conflicting payload at one of our dots,
  triggers repair. Stopping `serve`, restoring a repository from a backup and starting again is ordinary
  catch-up instead: later deletions and overwrites on the peers win, and only changes made after the
  backup and never replicated are lost. A VM rolled back while running and then restarted before a
  repair was saved looks the same, so changes it reused counters for in between can be dropped (kept 30 days).
  If memory certifies that an incarnation was retired before reusing a counter, delayed counters
  within that watermark are ordinary stale-state catch-up. Repair rotates the writer and copies the
  live values of affected incarnations from both states to fresh dots before retiring the old dots.
  This can leave an additional conflict or recover a deleted branch whose old dot was ambiguous;
  it does not silently discard a live payload from either input. Other keepers reject inconsistent
  states until the owner sends its repair. The authenticated keeper list reports the serving display
  name; peers claiming our own name are reported as a configuration error instead of triggering repair.
- Fetch stages peer heads, tags, state and keeper-only object anchors (`refs/gitd/tips/<oid>`). In
  particular, the anchors carry versions hidden by a fast-forward view. Decode and merge whole states
  or reject the whole incoming state. Missing objects, name collisions, unusable names and versions
  beyond what the view can show stay in state. `gitd sync status` reports them as `held`; available
  held tips also have `refs/gitd/held/<oid>` anchors. A local capture limit leaves that edit pending
  under `blocked` and the rest of the repository keeps syncing.
- A loose ref that cannot be read still counts as present. A local branch, tag or conflict ref whose
  value cannot be read or whose history is incomplete is `blocked`: capture and journal replay
  preserve its last applied view and leave the ref in place. It is reconsidered when the ref or its
  objects are repaired. Actual ref removal still captures a deletion. History checks stop at
  anchored, verified tips in the same repository directory. Replacing the directory invalidates
  that cache; damage behind an otherwise intact anchor may take up to the hourly recheck to detect.
  Fetch advertisements omit known damaged refs, while push advertisements include readable ref
  OIDs so a client can force-replace or delete a ref with a missing object.
  Push connectivity checks do not trust missing objects or tips marked damaged, even when a
  tracking, tip, or kept ref points to the same object. A push carrying the missing history
  can pass the normal connectivity check using its staged objects.
- After a Git fetch fails, check local ref files and object headers and retry once with
  `fetch.hideRefs` (Git 2.42+). Over 200 damaged refs, hide all `refs/` from the connectivity check.
  The retry itself removes no refs. An unreadable peer tracking destination cannot be updated by
  Git even with this option, so sync stages that peer's retry in a different namespace. Publishing
  and worker fetches also use the connectivity retry; an unreadable destination in their own
  caches still needs repair. Git's repack is separate and can still fail until broken refs are fixed.
- If a peer advertises a tip we hold incompletely, sync can fetch that specific object and its
  history again with `--refetch`, even when an ordinary fetch mistakenly treated our tip as
  complete. The keeper makes at most one repair fetch per repository and peer per hour.
  If repair is still pending, it can skip those tips on retry and negotiate from a healthy tip,
  while still taking in the peer's whole state and fetching its unrelated refs.
- `Everything up-to-date` can mean the damaged ref already advertises the pushed ID; no objects
  are sent. `missing necessary objects` can mean a push relied on history the keeper is missing.
  When another keeper has a complete copy, let sync repair it and retry. To repair directly, fetch
  the affected object without updating refs:
  `git -C <bare-repo> -c fetch.hideRefs=refs/ fetch --refetch --no-tags --no-write-fetch-head <healthy-peer-url> <oid>`.
  For an unreadable ref file itself, restore a valid ref file on the keeper before retrying.
- `gitd sync status` includes the last failed repack and the damaged refs found when it failed,
  including missing ancestors. An outstanding error triggers another check after five to sixty
  minutes, depending on how long the failed attempt took
  (or on the first maintenance pass after restart), even if a manual repack brought usage
  below the usual thresholds. A successful repack clears the report.
- Stock Git's `tmp_pack_*` names don't identify the owning fetch or repack. Maintenance ages
  them out after eight hours even in repos below the pack/loose-object thresholds. This grace
  period exceeds gitd's fetch and repack limits; there is no removal on fetch exit.
- Under the repository lock, capture edits against the last applied view before merging. Anchor complete
  tips and save a durable journal before changing refs by compare-and-swap, keeping replaced tips under
  `refs/gitd/kept/`. Replay records racing edits against the pre-merge state. The durable state blob and
  `refs/gitd/state` publish each counter together with its version; there is no separate counter write.
  Pushes share the repository lock during the ref commit and wait for journal replay (a push reaching
  an unfinished journal receives a retry error). The lock lives outside the bare directory so it
  also serializes operations across repository replacement. Direct stock Git writes do not take this lock.
- The view picks a common descendant if there is one, otherwise shows the other tips under
  `refs/heads/conflict/<keeper>/…` (or the tag equivalent). Display does not create dots or drop
  versions. A push replaces the displayed version and versions incorporated by it. Deleting a
  conflict ref accepts the displayed primary by removing the rejected dots; deleting a conflicted
  branch leaves its other side under that name. Publishing owns its separate `conflict/<remote>/…` refs.
- Pushes and secret changes wake sync; periodic rounds still run every 30 seconds. A repository error
  backs off that repository on that peer. Push notifications bypass backoff. `sync status` includes
  `running`, `held`, and pending local captures (`blocked`).
- Peer repository fetches (including repair) allow up to two hours and abort after five minutes
  below one byte per second. The upload side queues and spools a pack before sending bytes; it
  does not send keepalives during preparation. Advertisements, control calls, and secret fetches
  keep their short limits. Other repositories from the same peer wait for its round to advance.
  A keeper busy with such a fetch does not notify that peer of new pushes; the peer finds them at its next
  periodic round.
  Pushes, local capture, and other peers proceed independently. Secrets are tried before the
  repository fetches and also have independent per-peer polling and notifications, including
  revocations. A per-peer lock covers secret staging and import; the secret store serializes
  imports from different peers. Shutdown and peer
  removal or URL changes cancel an in-flight repository fetch. Configured peers are checked
  once a second; discovered peers change on the next successful tailnet scan.

### shadow (optional, keepers)

`shadow = /path` selects a dedicated directory, preferably on another filesystem. `shadow init`
explicitly binds an empty destination to the keeper's persistent random ID. The updater never
initializes or creates the destination. It checks the marker before writing and runs in that
directory in its own process, so an unmount cannot redirect writes to the underlying filesystem.
`shadow status` reports last success and pass start, checks the current binding, and warns about a
shared filesystem. The server signals the update's process group on shutdown without waiting on
an unresponsive destination.

Ref changes through gitd put displaced branch and tag tips into local durable
`refs/gitd/shadow-pending/` GC anchors before changing the ref. Gitd's serving ref scans skip
that subtree; stock Git can still protect it during GC. An outage grows the queue; status warns
when it gets large. The updater also retires copied anchors if stock Git packed them. Creation
and deletion boundaries are recorded when those ref changes succeed.
The low-priority updater, about every five seconds when idle, also observes current heads and tags.
It copies objects with stock Git (no hardlinks, alternates, pruning, or updates on the source's
public refs), appends `refs/shadow/history/<kind>/<time>/<heads-or-tags>/<name>`, then acknowledges pending
anchors on the primary. Each ref is staged outside `refs/` and published after its objects,
so a killed writer leaves no incomplete file for stock Git to treat as a ref. A checkpoint is published last,
and includes the matching sync state, applied view, complete tip anchors and default branch.
Checkpoints are checksummed manifests that share a single pin per referenced object. Capture does
not enumerate archived history each pass. History times advance even if the wall clock goes back.
`--at` with an exact log token selects that row. A wall-clock query selects the tip live in the
recorded interval, including an outage's final change before the next observation.
An interrupted update can leave extra objects or history but does not acknowledge an uncopied tip.
Direct writes by stock Git are seen at the next scan; transient refs written and removed entirely
between scans are outside this guarantee. Total loss of the primary before copying loses pending
work; a failed or missing shadow does not reject a push.

The shadow also saves the config and snapshots of the encrypted/signed secret data, trusted and
revoked keys, version bookkeeping and optional tool settings. It never copies the private identity
or signing key. Keep those two files in a separate, protected backup; without them the restored
keeper cannot decrypt its secrets or sign as its old identity.

`shadow check` verifies inventory, history receipts, metadata and checkpoint checksums, pinned
objects, and the Git object store, including unreachable objects. It distinguishes behind from
damaged. Restore reports skipped records and falls back to an earlier valid checkpoint or metadata
snapshot. The updater repairs missing manifests when it can reproduce the exact contents. To accept
the loss of a missing manifest after a newer one exists, use `shadow acknowledge <repo> <checkpoint>`
and run `shadow check`. A lost capture remains visible until `shadow acknowledge`.
Restore with the keeper stopped. A branch or tag restore creates
`restored/<time>/<branch>`; a missing repository or root is prepared beside its destination and
renamed into place. Whole-root restore lists skipped repos and exits nonzero after saving the
others. A restored checkpoint carries its original sync state and view, so later
observed deletions and edits on peers win as for an ordinary backup. Nothing on the shadow is
removed by restore. There is no retention policy: unique Git objects, history refs and checkpoint
metadata accumulate, including old ciphertext. To reclaim space, first stop shadow updates, make
a separate copy, then remove unwanted history refs with their receipts under `gitd/shadow-history`,
and old checkpoint manifests with their checksums.
Keep the shared object pins needed by every retained checkpoint before running stock Git's garbage
collector. Keep the latest complete checkpoint and the metadata snapshots you still need.

### publish (keepers)
Sends chosen branches/tags to an external remote with the installed git, never forcing, only on an explicit command.
Never sends `agent/*`, `conflict/*` or `refs/gitd/*`. Fetches the remote's branches back: fast-forward updates the
local branch, divergence becomes `conflict/<remote>/<branch>`. A per-repo mode `follow = remote` makes the keeper's branch
track the remote's (for repos that squash-merge pull requests). There, a branch deleted on the remote is deleted
on the keeper when its tip is still the last value seen there (`refs/gitd/seen/<remote>/…`, local to the keeper and
forgotten when the address of the remote changes)
and it is not the default branch; otherwise `publish status` shows it as `gone on remote`.

### worker
Checkouts tied to one task. `Ctx { root, machine, keeper }`: `keeper` is any keeper's URL (localhost on a keeper).
`machine` is `node` from the config, else the tailnet name; a record keeps the name it was made under. The keeper
is localhost when `role = keeper`, else the first `peer` that answers for the repo.

- Autosaves are a helper process (`gitd worker autosave`), not a thread; they upload the snapshot, never the branch.
- A worker is the checkout holding the current directory, else `$GITD_WORKER`.
- Results are `<commit>/<name>/<worker>.json` on `agent/<machine>/_results`; the machine comes from the branch.
- `start --branch` creates the branch on the keeper first, with a lease on its absence: only the keeper can say whether
  a name is free and may be pushed. From then on it is a worker on a shared branch, as after `open`.
- `discard.<repo>` adds to what closing treats as build output. It is matched against what `git status` calls ignored,
  so tracked and untracked files are never affected.
- After a clean close the snapshot is deleted and the work lives only in its branch; if someone force-pushes or
  deletes that branch, the old tip is kept for 30 days like any other.

### swarm
Keeps N agents working through a list on one machine. It has no way of its own to run, save or recover: an attempt is
`gitd worker start|resume --json … -- gitd swarm exec … -- cmd`, in its own session. Processes, outermost first:

- The **supervisor** (`swarm_run`) only decides what runs next. One per swarm, held by a lock.
- The **runner** is the ordinary `gitd worker`: autosave, secrets and their masking, save and close.
- **exec** (`swarm_exec`) is the worker's command: time limit, log limit, check, `gitd result`, outcome.
- The **agent** leads its own process group and has no stdin. When it ends, for whatever reason, the rest of its group
  is ended too. A child that starts a session of its own escapes this.

```
<root>/swarm/<name>/
    swarm.json                 repository, list file, supervisor's process, why it is paused
    swarm.lock, stop, stop-now
    tasks/<n>.json             state of a task; written only by the supervisor
    attempts/<n>.<a>.claim     exec's process and worker; made once, by a hard link
    attempts/<n>.<a>.agent     the agent's process; made once, by the process that becomes it or by a supervisor
                               giving up the attempt, and then no agent starts; `.check` is the same for the check
    attempts/<n>.<a>.outcome   how agent and check ended; written by exec
    attempts/<n>.<a>.result    what `worker --json` printed: whether it closed, and why not
    logs/<n>.<a>.log           first 16 MiB and last 256 KiB of output, masked by the runner
```

A task is its line in the list; its number stays the same when the list changes. Only `#` alone or before a space is a
comment. A swarm belongs to one list file unless `--name` says otherwise.

| State | Meaning |
|---|---|
| queued | to be started, or resumed after `not_before`: in its last checkout if that is still here, else from the keeper |
| running | an attempt was started; whether it still runs is read from its processes |
| closing | the agent is done, the checkout could not be closed; only closing is tried again, five times |
| done | agent exited 0, check passed, worker closed |
| failed | more failures than `--retries`; `--retry-failed` takes it up again, in its checkout if that is still here. One that never ran needs no asking |

**Crash rules.** `tasks/<n>.json` says `running` before anything is spawned. An agent runs only under its exec's
claim, and an attempt may be written off only by whoever holds its claim, so a supervisor that finds none takes it
and a late exec then does nothing. The same goes for the shell that becomes the agent and its `.agent` file. That is
what makes a second agent on one task impossible.

The worker's record names the agent too, and no checkout is closed while the process it names lives. So whatever dies
first, the order is always: the agent ends, its work is saved, the checkout goes.

- Supervisor killed: attempts go on to the end by themselves, limits and closing included. The next run waits for
  those alive and reads the files of those that ended. `stop --now` works without a supervisor, as exec looks for the file.
- Runner killed: the agent goes on; the supervisor closes the worker afterwards.
- Exec killed: nobody can learn the agent's exit status, so the supervisor ends the agent, saves, closes and resumes.
  With no supervisor either, the agent runs until the next `run`. A group is only signalled if its leader is there with
  the start time and boot noted for it; then all of it is ended, also what ignores SIGTERM. Children of an agent that
  was gone before cannot be told from strangers and are left alone.
- Attempts cut off like this, by a signal to exec or by a reboot, cost no retry up to five times per task, with a
  growing wait from the second on.
- An unfinished merge or rebase, or work inside a submodule, fits in no snapshot. It is not on the keeper, but its
  checkout stays and the next attempt goes on in it (`gitd worker run`).
- Could not be started (keeper away, a lock): waited for, doubling from `--wait` or 2 s, at no cost to the task. After
  seven tries in a row the task is given up.
- Ctrl-C and SIGTERM: the first starts nothing new, the second also ends the agents. SIGHUP is ignored.

**Pause.** Three different tasks in a row failing within 10 seconds, or not starting at all, are taken for a broken
setup. They get their retries back, and one task at a time is tried after `--wait`, doubling. An agent that outlives
10 seconds or succeeds ends the pause; after six tries the run ends with exit status 3.

**Log.** The cut after 16 MiB waits for the end of the line, up to 1 MiB more, because the runner outside masks secrets
and would not know half of one. Only in a single line longer than that could one be split.

**Disk.** Before each start `df` is asked for the space at the root (`--min-free`). State that cannot be written is
kept in memory and tried again. A run told to stop does not wait for that, and the next one sees it as a crash.

### secret
Named values handed to commands as environment variables, never written in the clear. `age` encrypts and
`ssh-keygen -Y` signs, so `age`, `age-keygen` and OpenSSH's `ssh-keygen` must be installed; other paths go in
`<root>/secret/tools` (`age = ...`, `age_keygen = ...`, `ssh_keygen = ...`). The machine's name is `node` from
`<root>/config`, else the host name. A scope is a repo name or `_all`; `run --repo R` prefers R's value.

```
<root>/secret/            0700, local, never replicated
    identity, signing     age and Ed25519 private keys (0600)
    trusted               machines approved here: name, age recipient, signing key, time
    revoked               keys revoked here, for good
    versions              newest version seen of each file, per writer
    tools                 optional tool paths
    data/                 replicated
        secrets/<scope, / written %>/<NAME>    header, age ciphertext, SSH signature
        machines/<writer>                      that machine's signed list of approvals and revocations
```

The signed header holds kind (`live` or `deleted`), scope, name, writer, version, parent digest, time, access
list, readers and who has had the value; it is repeated inside the ciphertext. A file is believed only if a key
pinned in `trusted` and not revoked signed it. Approval pins both keys (one fingerprint covers them), is per
machine, is typed by a person from the other machine's screen (`approve` never shows it), and is never implied by a tag or by another machine's list. A deletion is a
signed version; concurrent edits resolve the same way everywhere (version, then writer name). `data/`
replicates only through `secret.replicated` and `secret.import`; never merge or copy into it.

**Every approved machine is fully trusted.** It can write and delete any secret and revoke any machine;
`--only` limits who can read, not who can write.

Someone who can write `data/` without an approved key cannot forge, alter, move or delete a value unnoticed,
nor make a machine encrypt to them. They can still:
- stop a secret being used by damaging or removing its file (reported, and `run` stops rather than fall back);
- hold back newer files, or give a machine that never saw the newer version an older, genuine one;
- read names, scopes, machine names and keys, sizes and times (only values are encrypted), and keep
  ciphertext, which is why revoking a machine means rotating what it had.

## Style

Blood 0.0.25. Tests that compare against stock `git` build their fixtures with the installed `git` in a temp dir.
Comments say why, not what. Keep functions short and files under ~800 lines.
