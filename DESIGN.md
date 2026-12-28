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
  rename into `objects/pack` -> connectivity check -> refs. (The check may run on quarantined packs first.)
- Untrusted keys go in `std.SecureMap`, not `Map`.

## On disk

```
<root>/repos/<name>.git/            bare repo; name = 1-3 segments of [a-zA-Z0-9._-], no leading '.', no '..'
    refs/heads/*, refs/tags/*       normal refs
    refs/gitd/*                     internal; never advertised to clients except keepers
    refs/gitd/kept/<unix>/<oid>     overwritten or deleted tips, kept 30 days
    gitd/tmp/                       quarantine for incoming packs
<root>/config                       key = value lines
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
Pool of acceptor tasks (`std.tasks.for_n_unordered`), per-read idle timeout, header size/time limits.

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
Per-ref version vectors. `struct Entry { oid: Option<git.Oid> (None = deleted), clock: Vec<(str, u64)> (sorted by node) }`,
`struct State { refs: ref name -> Vec<Entry> (concurrent siblings) }`. `merge(a, b) -> State` is commutative,
associative, idempotent; dominated entries drop. `record(mut s, node, ref, oid)`; `resolve(siblings, is_ancestor)
-> view` picks the descendant if one sibling contains the others, else reports a conflict with a deterministic order.
Text encoding with `encode`/`decode` that rejects malformed input.

### tailnet, config
`tailnet` turns a request proxied by `tailscale serve` into a `Caller` and answers `may_read` / `may_update`;
`config` parses `<root>/config`. Rules for whoever wires them to `httpd`:

- Local port: `local_caller()`, and **reject any `Host` that is not localhost/127.0.0.1/[::1]**. Without this a web
  page using DNS rebinding could act as the local user.
- Tailnet port: `caller_from_headers`. A repeated `X-Forwarded-For` or `Tailscale-App-Capabilities` header counts
  as absent. (serve replaces both, so a client cannot supply them; checked in Tailscale 1.104.7 `serve.go`.)
- Pass repo names without `.git`. Peer URLs use MagicDNS names, because serve routes by `Host`.
- Answer a repo the caller may not read exactly like one that does not exist.

### upload, receive, serve
Fetch, push and HTTP routing. `serve.App(Site { root, capability, door })` is one `httpd.Handler` per listener.
`tests/e2e.py` drives the built binary with stock git; every change must keep it passing.

### Commands
Each area has `cli_<area>.blood` (namespace `gitd.cli_<area>`) exporting
`pub fn command(root: str, words: Vec<str>) -> u8 needs {...}`; `words` excludes the verb, keeps `--` and what
follows, and `help` prints usage. `main.blood` only dispatches. `--json` prints one JSON value on stdout and
nothing else there; human text and errors go to stderr when `--json` is set. Exit 0 ok, 1 failed, 2 usage.

### sync (keepers)
- `<root>/node` holds this keeper's name and random incarnation. State per repo is `syncstate.encode` text, stored as
  a blob under `refs/gitd/state`, so one ordinary `git fetch` carries both history and state.
- One round for a repo, under a lock: (1) capture: any normal ref that differs from the last view was changed locally
  (by a push or by stock git), so `record` it; (2) fetch each peer's `refs/heads/*`, `refs/tags/*` and
  `refs/gitd/state` into `refs/gitd/peers/<peer>/*` with the installed git; (3) `merge`, then `resolve`; (4) apply the view
  with `refs.apply` (compare-and-swap; a lost race just waits for the next round), keeping overwritten tips;
  (5) write the new state. Never act on an entry whose object is not present locally and complete.
- `refs/heads/conflict/<node>/...` for known keepers is derived from state and belongs to sync. Deleting one means
  "accept ours". `conflict/<remote>/...` belongs to publish and is not replicated.
- Pushes wake a round and notify peers; a periodic round (30 s) catches everything else.

### publish (keepers)
Sends chosen branches/tags to an external remote with the installed git, never forcing, only on an explicit command.
Never sends `agent/*`, `conflict/*` or `refs/gitd/*`. Fetches the remote's branches back: fast-forward updates the
local branch, divergence becomes `conflict/<remote>/<branch>`. A per-repo mode `follow = remote` makes the keeper's branch
track the remote's (for repos that squash-merge pull requests).

### worker
Checkouts tied to one task. `Ctx { root, machine, keeper }`: `keeper` is any keeper's URL (localhost on a keeper).

### secret
`age` encrypts, `ssh-keygen -Y` signs; both must be installed. `<root>/secret/data` replicates only through
`secret.replicated` and `secret.import`; never merge or copy into it. Approval is per machine and never implied by a tag.

## Style

Blood 0.0.25. Tests that compare against stock `git` build their fixtures with the installed `git` in a temp dir.
Comments say why, not what. Keep functions short and files under ~800 lines.
