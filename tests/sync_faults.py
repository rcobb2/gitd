"""Keeper fault regressions: python3 -I tests/sync_faults.py BIN [section ...].

Uses the cluster harness of tests/sync.py, one fresh cluster per section.
"""
import os
import fcntl
import hashlib
import pathlib
import select
import subprocess
import sys

binary, wanted = pathlib.Path(sys.argv[1]).resolve(), sys.argv[2:]
harness = pathlib.Path(__file__).resolve().with_name("sync.py").read_text()
head = harness[:harness.index("nodes = [Keeper(name)")]
middle = harness[harness.index('src = tmp / "source"'):harness.index("def section(name):")]
sys.argv = ["sync.py", str(binary)]
exec(head)
exec(middle)


def pair(name, count=2):
    """Fresh keepers holding `project` at one base commit."""
    global nodes, links
    nodes = [Keeper(f"{name}-{letter}") for letter in "abc"[:count]]
    a = nodes[0]
    links = {(x.name, y.name): Proxy(y.tail) for x in nodes for y in nodes if x != y}
    for x in nodes:
        x.configure({y.name: links[x.name, y.name] for y in nodes if x != y})
    for node in nodes:
        node.start()
    a.cli("init", "project")
    base = commit()
    a.push(base)
    converged(base)
    return (*nodes, base)


def contains(node, oid, repo="project"):
    """The refs a person can see that contain `oid`."""
    out = git("for-each-ref", "--contains", oid, "--format=%(refname)", "refs/heads", cwd=node.bare(repo), ok=None)
    return out.splitlines()


def conflict(a, b, base, ref="refs/heads/main"):
    turn(False)
    x, y = commit(base), commit(base)
    a.push(x, ref)
    b.push(y, ref)
    captured(a, ref, x)
    captured(b, ref, y)
    turn(True)
    side = ref.replace("refs/heads/", f"refs/heads/conflict/{b.name}/")
    wait(lambda: a.ref(side) == y)
    return x, y, side


def push_over_conflict():
    a, b, base = pair("over")
    x, y, side = conflict(a, b, base)
    ahead = commit(x)
    a.push(ahead)
    captured(a, "refs/heads/main", ahead)
    a.now()
    b.now()
    wait(lambda: b.ref(side.replace(b.name, a.name)) == ahead)
    assert a.ref() == ahead and a.ref(side) == y, "an ordinary push dropped the other side"
    assert b.ref() == y
    merged = commit(ahead, y)
    a.push(merged)
    converged(merged)
    wait(lambda: not a.ref(side) and not b.ref(side.replace(b.name, a.name)))
    # Deleting the branch and its conflict ref together removes both.
    x, y, side = conflict(a, b, base, "refs/heads/gone")
    git("push", "-q", a.url(), ":refs/heads/gone", ":" + side, cwd=src)
    a.now()
    wait(lambda: all(not n.ref("refs/heads/gone") for n in nodes))
    time.sleep(2)
    assert not contains(a, y) and not contains(b, y)


def name_collisions():
    for first, second in (("feature", "feature/x"), ("Topic", "topic")):
        a, b, base = pair("names-" + first.lower())
        turn(False)
        u, v, w = commit(base), commit(base), commit(base)
        one, two = f"refs/heads/{first}", f"refs/heads/{second}"
        a.push(u, one)
        b.push(v, two)
        captured(a, one, u)
        captured(b, two, v)
        a.push(w, "refs/heads/other")
        turn(True)
        converged(w, "refs/heads/other")
        wait(lambda: json.loads(a.cli("sync", "status", "--json"))["held"] == [{"repo": "project", "ref": two}])
        assert a.ref(one) == u and b.ref(two) == v and not a.ref(two)
        assert a.ref(f"refs/gitd/held/{v}") == v
        git("gc", "--quiet", "--prune=now", cwd=a.bare())
        # Removing the blocker lets the held branch in.
        git("push", "-q", a.url(), ":" + one, cwd=src)
        a.now()
        wait(lambda: a.ref(two) == v and b.ref(two) == v and not b.ref(one))
        assert json.loads(a.cli("sync", "status", "--json"))["held"] == []
        assert not a.ref(f"refs/gitd/held/{v}")
        for node in nodes:
            node.stop()


def rename_under_prefix():
    a, b, base = pair("rename")
    u = commit(base)
    a.push(u, "refs/heads/feature")
    converged(u, "refs/heads/feature")
    turn(False)
    git("push", "-q", a.url(), ":refs/heads/feature", cwd=src)
    captured(a, "refs/heads/feature", "-")
    v = commit(u)
    a.push(v, "refs/heads/feature/x")
    captured(a, "refs/heads/feature/x", v)
    turn(True)
    converged(v, "refs/heads/feature/x")


def killed_git_locks():
    a, b, base = pair("locks")
    (b.bare() / f"refs/gitd/peers/{a.name}/state.lock").touch()
    u = commit(base)
    a.push(u, "refs/heads/later")
    converged(u, "refs/heads/later")
    wait(lambda: b.status(a.name)["failures"] == 0)


def broken_repo_does_not_block_secrets():
    a, b, base = pair("broken")
    turn(False)
    a.cli("init", "Twin")
    b.cli("init", "twin")
    key = tmp / "faults_signer"
    run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key)
    statement = tmp / "faults_statement"
    statement.write_text(f"gitd-machines 1\nwriter {a.name}\nversion 1\nparent -\n\n")
    run("ssh-keygen", "-Y", "sign", "-n", "gitd-secret-v1", "-f", key, statement)
    signed = statement.read_bytes() + statement.with_suffix(".sig").read_bytes()
    machines = a.root / "secret" / "data" / "machines"
    machines.mkdir(parents=True)
    (machines / a.name).write_bytes(signed)
    turn(True)
    wait(lambda: (b.root / "secret/data/machines" / a.name).exists())
    # The secrets travel on their own and may well arrive first.
    wait(lambda: "collision" in b.status(a.name)["error"])


def stuck_ref():
    a, b, base = pair("stuck")
    lock = b.bare() / "refs/heads/x.lock"
    lock.touch()
    u, v = commit(base), commit(base)
    a.push(u, "refs/heads/x")
    wait(lambda: "cannot apply sync ref update" in b.status(a.name)["error"])
    b.push(v, "refs/heads/y")
    a.now()
    wait(lambda: a.ref("refs/heads/y") == v, 60)
    assert a.ref("refs/heads/x") == u
    lock.unlink()
    b.now()
    wait(lambda: b.ref("refs/heads/x") == u, 60)


def stopped_keeper():
    a, b, base = pair("stopped")
    assert json.loads(a.cli("sync", "status", "--json"))["running"]
    a.stop()
    assert not json.loads(a.cli("sync", "status", "--json"))["running"]
    refused = subprocess.run([str(binary), "--root", str(a.root), "sync", "now", "--json"], env=env, capture_output=True)
    assert refused.returncode == 1 and not json.loads(refused.stdout)["ok"], refused


def one_round_per_peer():
    """A peer whose URL changes while its round runs moves to another slot; rounds must not overlap."""
    hold, busy, peak, lock = threading.Event(), [0], [0], threading.Lock()
    hold.set()

    class Tailnet(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            host = urlsplit(self.path).netloc
            if "/_gitd/repos" in self.path:
                self.send_response(200)
                self.send_header("X-Gitd-Keeper", host.split(".")[0])
                self.end_headers()
                self.wfile.write(b"one\ntwo\nthree\n" if host.startswith("yy.") else b"")
                return
            if "/_gitd/.secrets/" in self.path:
                self.send_error(404)
                return
            if host.startswith("yy."):
                with lock:
                    busy[0] += 1
                    peak[0] = max(peak[0], busy[0])
                # Count a request only while git is still waiting for it.
                while hold.is_set() and time.monotonic() < deadline:
                    if select.select([self.connection], [], [], 0.1)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                        break
                with lock:
                    busy[0] -= 1
            self.send_error(503)

    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Tailnet)
    proxy.daemon_threads = True
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    listing = tmp / "overlap-tailnet.json"

    def tailnet(suffix, names):
        peers = {n: {"DNSName": f"{n}.{suffix}.", "TailscaleIPs": [f"100.0.1.{i + 1}"], "Tags": ["tag:gitd-keeper"]}
                 for i, n in enumerate(names)}
        draft = listing.with_suffix(".new")
        draft.write_text(json.dumps({"Self": {"DNSName": f"test.{suffix}.", "TailscaleIPs": ["100.0.0.1"]},
                                     "CurrentTailnet": {"MagicDNSSuffix": suffix}, "Peer": peers}))
        draft.replace(listing)

    fake_tailscale = tools / "tailscale"
    original = fake_tailscale.read_text()
    fake_tailscale.write_text('#!/bin/sh\nexec cat "$TEST_TAILNET"\n')
    fake_tailscale.chmod(0o755)
    keeper = Keeper("overlap")
    nodes.append(keeper)
    keeper.configure({})
    env.update(TEST_TAILNET=str(listing), http_proxy=f"http://127.0.0.1:{proxy.server_port}", no_proxy="127.0.0.1")
    tailnet("old.ts.net", ["xx", "yy"])
    deadline = time.monotonic() + 100
    try:
        keeper.start()
        wait(lambda: busy[0] >= 1, 90)
        # xx leaves and yy is renamed: the new yy takes xx's slot while the old round is mid-fetch.
        time.sleep(35)
        tailnet("new.ts.net", ["yy"])
        wait(lambda: time.monotonic() > deadline or peak[0] > 1, 90)
        assert peak[0] == 1, f"{peak[0]} rounds for one peer ran at once"
    finally:
        hold.clear()
        del env["TEST_TAILNET"], env["http_proxy"], env["no_proxy"]
        fake_tailscale.write_text(original)
        proxy.shutdown()

def wake_skips_backoff():
    a, b, base = pair("backoff")
    link = links[a.name, b.name]
    link.enabled = False
    # Three failures leave the lane backing off for 16 seconds or more.
    for attempt in (1, 2, 3):
        a.now()
        wait(lambda: a.status(b.name)["failures"] >= attempt, 30)
    link.enabled = True
    started = time.monotonic()
    a.now()
    wait(lambda: a.status(b.name)["failures"] == 0, 8)
    assert time.monotonic() - started < 8


def conflict_on_a_very_long_name():
    a, b, base = pair("longname")
    name = "refs/heads/" + "/".join(["n" * 200] * 5)
    turn(False)
    x, y = commit(base), commit(base)
    a.push(x, name)
    b.push(y, name)
    captured(a, name, x)
    captured(b, name, y)
    turn(True)
    later = commit(base)
    a.push(later, "refs/heads/later")
    converged(later, "refs/heads/later")
    wait(lambda: y in git("for-each-ref", "--format=%(objectname)", f"refs/heads/conflict/{b.name}", cwd=a.bare()))
    assert a.ref(name) == x and b.ref(name) == y


def unrelated_delete(mode):
    a, b, c, base = pair(f"removed-{mode}", 3)
    old = "refs/heads/old-topic"
    tip = commit(base)
    a.push(tip, old)
    converged(tip, old)
    for node in nodes:
        captured(node, old, tip)
    if mode == "both":
        # Both disconnected keepers remove the same observed version.
        turn(False)
        a.push("", old)
        b.push("", old)
        captured(a, old, "-")
        captured(b, old, "-")
        writer, ref = a, "refs/heads/main"
    else:
        for key, link in links.items():
            if b.name in key:
                link.enabled = False
        a.push("", old)
        captured(a, old, "-")
        c.now()
        captured(c, old, "-")
        writer, ref = b, "refs/heads/" + ("main" if mode == "ff" else "feature")
    new = commit(base)
    git("push", "-q", writer.url(), f"{new}:{ref}", cwd=src)
    captured(writer, ref, new)
    turn(True)
    converged(new, ref)
    converged("", old)
    for node in nodes:
        captured(node, ref, new)
        captured(node, old, "-")


def unrelated_delete_ff():
    unrelated_delete("ff")


def unrelated_delete_new():
    unrelated_delete("new")


def unrelated_delete_both():
    unrelated_delete("both")


def rolled_back_root_writes_offline():
    a, b, base = pair("rollback")
    ref = "refs/heads/w"
    seed = commit(base)
    b.push(seed, ref)
    converged(seed, ref)
    b.stop()
    backup = tmp / "rollback-snapshot"
    shutil.copytree(b.root, backup)
    b.start()
    writer = (b.root / "node").read_text()
    original = commit(seed)
    b.push(original, ref)
    captured(b, ref, original)
    converged(original, ref)
    b.stop()
    turn(False)
    inode = b.root.stat().st_ino
    for child in b.root.iterdir():
        shutil.rmtree(child) if child.is_dir() else child.unlink()
    shutil.copytree(backup, b.root, dirs_exist_ok=True)
    assert b.root.stat().st_ino == inode
    b.start()
    assert (b.root / "node").read_text() != writer
    restored = commit(seed)
    b.push(restored, ref)
    captured(b, ref, restored)
    turn(True)
    for node in nodes:
        wait(lambda: contains(node, original) and contains(node, restored))
    probe = commit(base)
    a.push(probe, "refs/heads/probe")
    converged(probe, "refs/heads/probe")


def projects_only_usable_versions():
    a, b, base = pair("unusable")
    turn(False)
    links[a.name, b.name].enabled = True
    genuine = sync_state(b)
    header, versions = genuine.split("\n\n", 1)
    index = len(header.splitlines()) - 1
    future = commit(base)
    actor = "zz-fixture@" + "1" * 32
    lines = sorted(versions.splitlines() + [
        f"refs/gitd/evil\t{index}\t1\t{base}",
        f"refs/heads/../../escape\t{index}\t2\t{base}",
        f"refs/heads/future\t{index}\t3\t{future}",
    ])
    offered = (f"{header}\n{actor}\t3\n\n" + "\n".join(lines) + "\n").encode()
    state = git("hash-object", "-w", "--stdin", cwd=b.bare(), inp=offered)
    git("update-ref", "refs/gitd/state", state, cwd=b.bare())
    a.now()
    captured(a, "refs/heads/future", future)
    for name in ("refs/gitd/evil", "refs/heads/../../escape", "refs/heads/future"):
        assert name + "\t" in sync_state(a)
        assert not a.ref(name)
    held = json.loads(a.cli("sync", "status", "--json"))["held"]
    assert {item["ref"] for item in held} >= {"refs/gitd/evil", "refs/heads/../../escape", "refs/heads/future"}
    b.push(future, "refs/heads/public")
    turn(True)
    converged(future, "refs/heads/future")
    symbolic = "refs/heads/symbolic"
    git("symbolic-ref", symbolic, "refs/heads/main", cwd=a.bare())
    b.push(future, symbolic)
    captured(b, symbolic, future)
    a.now()
    captured(a, symbolic, future)
    wait(lambda: {"repo": "project", "ref": symbolic} in json.loads(a.cli("sync", "status", "--json"))["held"])
    assert git("symbolic-ref", symbolic, cwd=a.bare()) == "refs/heads/main"
    git("symbolic-ref", "--delete", symbolic, cwd=a.bare())
    a.now()
    converged(future, symbolic)


def upgrades_local_v1():
    a, b, base = pair("upgrade")
    turn(False)
    a.stop()
    old = git("hash-object", "-w", "--stdin", cwd=a.bare(), inp=b"gitd-syncstate 1\n")
    git("update-ref", "refs/gitd/state", old, cwd=a.bare())
    extra = commit(base)
    git("push", "-q", a.bare(), f"{extra}:refs/heads/stock", cwd=src)
    a.start()
    captured(a, "refs/heads/main", base)
    captured(a, "refs/heads/stock", extra)
    turn(True)
    converged(extra, "refs/heads/stock")


def one_repo_backs_off():
    a, b, base = pair("repo-backoff")
    link = links[a.name, b.name]
    link.refused_repo = "broken"
    b.cli("init", "broken")
    b.push(base, repo="broken")
    for attempt in (1, 2, 3):
        a.now()
        wait(lambda: a.status(b.name)["failures"] >= attempt, 20)
    old_attempts = link.refused_count
    healthy = commit(base)
    b.push(healthy, "refs/heads/healthy")
    wait(lambda: a.ref("refs/heads/healthy") == healthy, 8)
    assert link.refused_count == old_attempts


def secret_mutation_wakes_sync():
    a, b, _ = pair("secret-wake")
    a.cli("secret", "init")
    assert (a.root / "sync-secret-dirty").exists()
    wait(lambda: (b.root / "secret/data/machines" / a.name).exists(), 12)


def revocations_pass_stalled_fetches():
    a, b, base = pair("secret-lanes")
    for keeper in (a, b):
        keeper.cli("secret", "init")

    def approve(owner, guest):
        identity = guest.cli("secret", "id").split()
        fingerprint = json.loads(guest.cli("secret", "id", "--json"))["fingerprint"]
        owner.cli("secret", "approve", *identity, "--fingerprint", fingerprint)

    approve(a, b)
    approve(b, a)
    targets = [Keeper(f"guest-{i}") for i in range(2)]
    for keeper, target in zip((a, b), targets):
        target.configure({})
        approve(keeper, target)
    for owner, peer in ((a, b), (b, a)):
        exported = owner.root / "secret/data/machines" / owner.name
        imported = peer.root / "secret/data/machines" / owner.name
        wait(lambda: imported.exists() and imported.read_bytes() == exported.read_bytes(), 15)
    for owner, peer in ((a, b), (b, a)):
        links[owner.name, peer.name].mode = "pack-stall"
    for keeper in (a, b):
        keeper.push(commit(base), f"refs/heads/{keeper.name}")
    # Only now: a keeper already stalled in a fetch cannot tell its peer about a later push.
    for keeper in (a, b):
        keeper.now()
    for link in links.values():
        wait(link.entered.is_set, 8)

    for keeper, target in zip((a, b), targets):
        keeper.cli("secret", "revoke", target.name)
    for owner, peer in ((a, b), (b, a)):
        exported = owner.root / "secret/data/machines" / owner.name
        imported = peer.root / "secret/data/machines" / owner.name
        wait(lambda: imported.read_bytes() == exported.read_bytes(), 15)
        assert not links[peer.name, owner.name].disconnected.is_set()


def writer_rows(node, ref):
    header, versions = sync_state(node).split("\n\n", 1)
    context = [line.split("\t", 1)[0] for line in header.splitlines()[1:]]
    return {oid: context[int(index)] for name, index, counter, oid in
            (line.split("\t") for line in versions.splitlines()) if name == ref}


def running_restore(mode):
    a, b, base = pair(f"live-{mode}")
    ref = "refs/heads/w"
    seed = commit(base)
    b.push(seed, ref)
    captured(b, ref, seed)
    converged(seed, ref)
    writer = writer_rows(b, ref)[seed]
    saved_state = b.ref("refs/gitd/state")
    snapshot = tmp / f"{mode}-snapshot"
    shutil.copytree(b.bare(), snapshot)
    first = commit(seed)
    if mode != "recreated":
        b.push(first, ref)
        captured(b, ref, first)
        converged(first, ref)
    if mode == "superseded":
        latest = commit(first)
        a.push(latest, ref)
        captured(a, ref, latest)
        converged(latest, ref)
    turn(False)
    pid = b.proc.pid
    if mode == "metadata":
        git("update-ref", "refs/gitd/state", saved_state, cwd=b.bare())
    elif mode == "missing":
        (b.bare() / "refs/gitd/state").write_text("a" * 40 + "\n")
    else:
        b.bare().rename(tmp / f"{mode}-removed")
        if mode == "recreated":
            b.cli("init", "project")
        else:
            shutil.copytree(snapshot, b.bare())
    target = ref if mode == "conflict" else "refs/heads/fresh"
    fresh = commit(seed)
    b.push(fresh, target)
    captured(b, target, fresh)
    assert writer_rows(b, target)[fresh] != writer
    assert b.proc.pid == pid and b.proc.poll() is None
    turn(True)
    if mode == "conflict":
        for node in nodes:
            wait(lambda: contains(node, first) and contains(node, fresh))
    else:
        converged(fresh, target)
        expected = latest if mode == "superseded" else first if mode in ("metadata", "missing") else seed
        converged(expected, ref)


def running_restore_conflict():
    running_restore("conflict")


def running_restore_superseded():
    running_restore("superseded")


def running_recreation():
    running_restore("recreated")


def running_state_only_restore():
    running_restore("metadata")


def running_missing_state():
    running_restore("missing")


def fork_local_state(node, source, ref, old, fresh, target):
    # Simulate a VM that retained its old writer ID long enough to reuse a dot.
    # Install the forked snapshot and its visible refs without racing the daemon.
    git("push", "-q", node.bare(), f"{fresh}:refs/scratch/fork", cwd=src)
    node.proc.send_signal(signal.SIGSTOP)
    try:
        header, body = source.split("\n\n", 1)
        rows = [line.split("\t") for line in body.splitlines()]
        victim = next(row for row in rows if row[0] == ref and row[3] == old)
        victim[0], victim[3] = target, fresh
        offered = header + "\n\n" + "\n".join("\t".join(row) for row in sorted(rows)) + "\n"
        blob = git("hash-object", "-w", "--stdin", cwd=node.bare(), inp=offered.encode())
        git("update-ref", "refs/gitd/state", blob, cwd=node.bare())
        tips = {name: oid for name, index, counter, oid in rows}
        if ref not in tips:
            git("update-ref", "-d", ref, cwd=node.bare())
        git("update-ref", target, fresh, cwd=node.bare())
        git("update-ref", "-d", "refs/scratch/fork", cwd=node.bare())
        view = [{"name": name, "oid": oid} for name, oid in sorted(tips.items())]
        (node.bare() / "gitd/sync-view").write_text(json.dumps(view))
    finally:
        node.proc.send_signal(signal.SIGCONT)


def contact_repairs_collision():
    owner, peer, base = pair("contact")
    ref = "refs/heads/w"
    original = commit(base)
    owner.push(original, ref)
    captured(owner, ref, original)
    converged(original, ref)
    original_writer = writer_rows(owner, ref)[original]
    source = sync_state(owner)
    turn(False)
    target = ref
    fresh = commit(base)
    fork_local_state(owner, source, ref, original, fresh, target)
    links[peer.name, owner.name].enabled = True
    peer.now()
    wait(lambda: "inconsistent sync writer history" in peer.status(owner.name)["error"])
    assert peer.ref(ref) == original
    links[owner.name, peer.name].enabled = True
    owner.now()
    wait(lambda: fresh in writer_rows(owner, target) and writer_rows(owner, target)[fresh] != original_writer)
    peer.now()
    wait(lambda: peer.status(owner.name)["error"] == "")
    for node in nodes:
        wait(lambda: contains(node, original) and contains(node, fresh))


def ordinary_restore():
    """Stop, restore a backup, start: what peers deleted or overwrote since must stay that way."""
    a, b, base = pair("backup")
    old, keep = commit(base), commit(base)
    b.push(old, "refs/heads/gone")
    b.push(keep, "refs/heads/w")
    converged(old, "refs/heads/gone")
    converged(keep, "refs/heads/w")
    time.sleep(2)
    snap = tmp / "backup-snap"
    shutil.copytree(b.bare(), snap)
    later, new = commit(base), commit(base)
    b.push(later, "refs/heads/later")
    converged(later, "refs/heads/later")
    git("push", "-q", "-f", a.url(), f"{new}:refs/heads/w", ":refs/heads/gone", cwd=src)
    converged(new, "refs/heads/w")
    wait(lambda: not b.ref("refs/heads/gone"))
    time.sleep(2)
    b.stop()
    shutil.rmtree(b.bare())
    shutil.copytree(snap, b.bare())
    b.start()
    converged(later, "refs/heads/later")
    b.now()
    a.now()
    time.sleep(3)
    for node in nodes:
        heads = git("for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads", cwd=node.bare()).split("\n")
        assert set(heads) == {f"main {base}", f"w {new}", f"later {later}"}, (node.name, heads)


def torn_backup():
    """A backup copied from a live keeper may hold peer tracking refs without their objects."""
    a, b, base = pair("torn")
    b.stop()
    parent = "1" * 40
    text = git("cat-file", "commit", base, cwd=b.bare()).replace("\nauthor", f"\nparent {parent}\nauthor", 1) + "\n"
    orphan = git("hash-object", "-t", "commit", "-w", "--stdin", "--literally", cwd=b.bare(), inp=text.encode())
    for name, oid in ((f"{a.name}/state", ""), ("gone/heads/x", orphan)):
        path = b.bare() / "refs/gitd/peers" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(oid + "\n")
    b.start()
    later = commit(base)
    a.push(later, "refs/heads/later")
    converged(later, "refs/heads/later")
    assert b.ref("refs/gitd/peers/gone/heads/x") == orphan
    assert (b.bare() / f"refs/gitd/peers/{a.name}/state").read_text().strip() == ""
    b.push(commit(later), "refs/heads/from-restored")
    converged(b.ref("refs/heads/from-restored"), "refs/heads/from-restored")


def blocked_damage(node, name):
    return any(item["ref"] == name and "damaged ref:" in item["reason"]
               for item in json.loads(node.cli("sync", "status", "--json"))["blocked"])


def loose_ref(node, name, payload):
    path = node.bare() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload)
    return path


def restore_objects(node, tip):
    # Restore objects without making any ref change or going through receive-pack.
    pack = subprocess.run(["git", "pack-objects", "--stdout", "--revs"], cwd=src, env=env,
                          input=(tip + "\n").encode(), check=True, capture_output=True).stdout
    git("index-pack", "--stdin", cwd=node.bare(), inp=pack)
    node.now()


def damaged_case(kind):
    a, b, base = pair(f"damage-{kind}")
    w = "refs/heads/w"
    old = commit(base)
    a.push(old, w)
    captured(a, w, old)
    converged(old, w)
    name, expect, repair = w, old, commit(base)
    pack_tip = repair
    if kind == "new":
        name, expect = "refs/heads/torn", ""
    elif kind == "parent":
        pack_tip = commit(repair)
    elif kind == "tag":
        name = "refs/tags/torn"
        a.push(old, name)
        converged(old, name)
        git("tag", "-am", "restored annotation", "torn", repair, cwd=src)
        pack_tip = git("rev-parse", "refs/tags/torn", cwd=src)
    elif kind == "conflict":
        left, right, _ = conflict(a, b, old, w)
        name, expect = f"refs/heads/conflict/{a.name}/w", ""
        wait(lambda: b.ref(name) == left)
    elif kind in ("tips", "held", "kept", "peers"):
        suffix = f"1900000000/{repair}" if kind == "kept" else f"missing/heads/branch" if kind == "peers" else repair
        name, expect = f"refs/gitd/{kind}/{suffix}", ""
    turn(False)
    b.stop()
    git_tip = old if kind == "empty" else pack_tip
    damaged = loose_ref(b, name, "" if kind == "empty" else git_tip + "\n")
    if kind == "parent":
        child = git("cat-file", "commit", pack_tip, cwd=src)
        assert git("hash-object", "-t", "commit", "-w", "--stdin", cwd=b.bare(),
                   inp=(child + "\n").encode()) == pack_tip
    b.start()
    turn(True)
    if kind == "tips":
        # Nothing needs this commit: the leftover goes, or it would stop `git repack` for good.
        wait(lambda: not damaged.exists() and not blocked_damage(b, name))
        git("repack", "-d", "-l", "--cruft", cwd=b.bare())
        return
    wait(lambda: blocked_damage(b, name))
    incoming, outgoing = commit(base), commit(base)
    a.push(incoming, "refs/heads/incoming")
    b.push(outgoing, "refs/heads/outgoing")
    converged(incoming, "refs/heads/incoming")
    converged(outgoing, "refs/heads/outgoing")
    assert a.ref(name) == expect
    assert damaged.read_text().strip() == ("" if kind == "empty" else git_tip)
    if kind == "parent":
        clone = tmp / "clone-with-damaged-source"
        git("clone", "-q", b.url(), clone)
        assert git("rev-parse", "refs/remotes/origin/incoming", cwd=clone) == incoming
    if kind == "empty":
        loose_ref(b, name, old + "\n")
        b.now()
    else:
        restore_objects(b, pack_tip)
    wait(lambda: not blocked_damage(b, name))
    if kind in ("new", "moved", "parent", "tag", "empty"):
        converged(git_tip, name)
        b.push("", name)
        converged("", name)
    else:
        a.push("", "refs/heads/incoming")
        converged("", "refs/heads/incoming")


def damaged_new_branch(): damaged_case("new")
def damaged_moved_branch(): damaged_case("moved")
def damaged_history(): damaged_case("parent")
def damaged_empty_ref(): damaged_case("empty")
def damaged_tag(): damaged_case("tag")
def damaged_conflict(): damaged_case("conflict")
def damaged_tips(): damaged_case("tips")
def damaged_kept(): damaged_case("kept")
def damaged_held(): damaged_case("held")
def damaged_peers(): damaged_case("peers")


def push_repairs_damage():
    a, b, base = pair("push-repair")
    ref = "refs/heads/w"
    old, repair = commit(base), commit(base)
    a.push(old, ref)
    converged(old, ref)
    loose_ref(b, ref, "3" * 40 + "\n")
    denied = subprocess.run(["git", "push", b.url(), f"{repair}:{ref}"], cwd=src, env=env,
                            capture_output=True, timeout=30)
    assert denied.returncode and b"fetch first" in denied.stderr, denied.stderr
    b.push(repair, ref)
    converged(repair, ref)
    loose_ref(b, ref, "3" * 40 + "\n")
    b.push("", ref)
    converged("", ref)


def linked_through_local_ports():
    """Keepers joined by an SSH tunnel reach each other's local port, without Tailscale identity."""
    a, b, base = pair("local")
    class Plain:
        def __init__(self, port): self.url = f"http://127.0.0.1:{port}"
    for node, other in ((a, b), (b, a)):
        node.configure({other.name: Plain(other.local)})
    time.sleep(2)
    for node, other in ((a, b), (b, a)):
        tip = commit(base)
        node.push(tip, "refs/heads/w")
        converged(tip, "refs/heads/w", seconds=10)
        git("push", "-q", other.url(), ":refs/heads/w", cwd=src)
        wait(lambda: not node.ref("refs/heads/w"), 10)
    # A server that is no keeper must not look like a healthy peer.
    b.stop()
    text = (b.root / "config").read_text()
    (b.root / "config").write_text(text.replace("role = keeper", "role = worker"))
    b.start()
    wait(lambda: "does not answer as a keeper" in a.status(b.name)["error"], 45)


def idle_keeper_is_cheap():
    """Rounds that find nothing new must not walk the whole history again (that took over 1000 ticks)."""
    a, b, base = pair("idle")
    count = 60000
    stream = "".join(f"commit refs/heads/long\ncommitter t <t@example.com> {1700000000 + i} +0000\ndata 1\nx\n"
                     f"M 644 inline n\ndata <<E\n{i}\nE\n\n" for i in range(count))
    git("fast-import", "--quiet", "--force", cwd=src, inp=stream.encode())
    tip = git("rev-parse", "refs/heads/long", cwd=src)
    a.push(tip, "refs/heads/long")
    converged(tip, "refs/heads/long", seconds=120)
    time.sleep(3)

    def ticks():
        fields = pathlib.Path(f"/proc/{a.proc.pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[11]) + int(fields[12])
    before = ticks()
    for _ in range(10):
        a.now()
        time.sleep(1)
    used = ticks() - before
    assert used < 750, f"{used} ticks for ten idle rounds"


def quiet_repo_still_notices():
    """A repository in which nothing moved is skipped, but not one that somebody changed by hand."""
    a, b, base = pair("quiet")

    def seen(name):  # by a round: `sync status` also looks for missing objects itself
        file = a.bare() / "gitd/sync-blocked"
        return file.exists() and name in file.read_text()
    git("push", "-q", a.url(), *[f"{base}:refs/heads/many/{i}" for i in range(400)], cwd=src)
    tip, moved = commit(base), commit(base)
    a.push(tip, "refs/heads/w")
    a.push(moved, "refs/heads/spare")
    converged(tip, "refs/heads/w")
    converged(moved, "refs/heads/spare")
    time.sleep(70)

    def read():
        return int(pathlib.Path(f"/proc/{a.proc.pid}/io").read_text().split()[1])
    before = read()
    time.sleep(65)
    used = read() - before
    assert used < 6_000_000, f"{used} bytes read while nothing happened"
    # A peer's notice right after `gitd sync now` must not turn it into an ordinary round.
    alone = commit(base)
    text = git("cat-file", "commit", alone, cwd=src)
    assert git("hash-object", "-t", "commit", "-w", "--stdin", cwd=a.bare(), inp=(text + "\n").encode()) == alone
    loose_ref(a, "refs/heads/extra", alone + "\n")
    converged(alone, "refs/heads/extra")
    time.sleep(80)  # until it is quiet for the peer's state too
    file = a.bare() / "objects" / alone[:2] / alone[2:]
    whole = file.read_bytes()
    file.chmod(0o644)
    file.write_bytes(whole[:9])
    a.now()
    (a.root / "sync-wake").write_text("1\tproject")
    wait(lambda: seen("refs/heads/extra"), 15)
    file.write_bytes(whole)
    a.now()
    wait(lambda: not seen("refs/heads/extra"), 15)
    git("push", "-q", a.url(), ":refs/heads/extra", cwd=src)
    # Neither is announced: only the next periodic round can see them.
    (a.bare() / "refs/heads/w").write_text(moved + "\n")
    wait(lambda: b.ref("refs/heads/w") == moved, 45)
    time.sleep(65)
    lost = a.bare() / "objects" / moved[:2] / moved[2:]
    if lost.exists():
        lost.unlink()
    else:
        for f in (a.bare() / "objects/pack").iterdir():
            f.unlink()
    wait(lambda: seen("refs/heads/w"), 45)


def duplicate_keeper_name():
    a, b, _ = pair("names")
    turn(False)
    b.stop()
    path = b.root / "config"
    path.write_text(path.read_text().replace(f"node = {b.name}\n", f"node = {a.name}\n"))
    b.start()
    turn(True)
    wait(lambda: "duplicate keeper display name" in a.status(b.name)["error"])
    wait(lambda: "duplicate keeper display name" in b.status(a.name)["error"])


def push_waits_for_recovery():
    a, b, base = pair("replay")
    turn(False)
    b.stop()
    ref = "refs/heads/arrived"
    arrived = commit(base)
    a.push(arrived, ref)
    captured(a, ref, arrived)
    git("push", "-q", b.bare(), f"{arrived}:{ref}", cwd=src)
    journal = b.bare() / "gitd/sync-journal"
    journal.write_text(json.dumps({
        "base": sync_state(b) + "\n", "state": sync_state(a) + "\n",
        "view": [{"name": ref, "oid": arrived}, {"name": "refs/heads/main", "oid": base}],
        "changes": [{"name": ref, "old": "0" * 40, "new": arrived}], "finish": False,
    }))
    key = hashlib.sha256(b"project").hexdigest()
    args = ["git", "push", "-q", b.url(), f":{ref}"]
    with (b.root / "sync-status" / f".{key}.repo.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        b.start()
        pushing = subprocess.Popen(args, cwd=src, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            pushing.wait(timeout=0.8)
        except subprocess.TimeoutExpired:
            pass
        else:
            assert pushing.returncode != 0, "push undid a partially applied journal before replay"
    out, err = pushing.communicate(timeout=20)
    if pushing.returncode:
        assert b"recovering this repository" in err, (out, err)
        wait(lambda: not journal.exists())
        git("push", "-q", b.url(), f":{ref}", cwd=src)
    captured(b, ref, "-")
    turn(True)
    converged("", ref)


def push_refused_while_recovery_fails():
    a, _, base = pair("stuck-journal")
    lock = a.bare() / "refs/gitd/state.lock"
    journal = a.bare() / "gitd/sync-journal"
    lock.write_text("")
    a.push(commit(base), "refs/heads/one")
    a.now()
    wait(lambda: journal.exists())
    args = ["git", "push", "-q", a.url(), f"{commit(base)}:refs/heads/two"]
    refused = subprocess.run(args, cwd=src, env=env, capture_output=True, timeout=30)
    assert refused.returncode != 0 and not a.ref("refs/heads/two")
    assert b"recovering this repository" in refused.stderr, refused.stderr
    # A recovery that comes through meanwhile is waited for, by a push and by `gitd land`.
    two = commit(base)
    args = [["git", "push", "-q", a.url(), f"{two}:refs/heads/two"],
            [str(binary), "--root", str(a.root), "land", "project", "one", "--onto", "landed", "--create"]]
    waiting = [subprocess.Popen(x, cwd=src, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for x in args]
    time.sleep(1)
    assert all(p.poll() is None for p in waiting)
    lock.unlink()
    a.now()
    for p in waiting:
        assert p.wait(timeout=20) == 0, p.communicate()
    assert a.ref("refs/heads/two") == two and a.ref("refs/heads/landed")
    wait(lambda: not journal.exists(), 45)


def replay_damaged_deletion():
    a, b, base = pair("lost-journal-objects")
    ref = "refs/heads/w"
    old = commit(base)
    a.push(old, ref)
    converged(old, ref)
    captured(b, ref, old)
    b.stop()
    before = sync_state(b)
    applied = commit(old)
    a.push(applied, ref)
    captured(a, ref, applied)
    (b.bare() / "gitd/sync-journal").write_text(json.dumps({
        "base": before + "\n", "state": sync_state(a) + "\n",
        "view": [{"name": "refs/heads/main", "oid": base}, {"name": ref, "oid": applied}],
        "changes": [{"name": ref, "old": old, "new": applied}], "finish": False,
    }))
    loose_ref(b, ref, applied + "\n")
    a.push("", ref)
    captured(a, ref, "-")
    a.now()
    wait(lambda: not a.ref(f"refs/gitd/tips/{applied}"))
    b.start()
    b.now()
    wait(lambda: blocked_damage(b, ref))
    captured(b, ref, "-")
    restore_objects(b, applied)
    converged("", ref)
    captured(a, ref, "-")
    assert not blocked_damage(b, ref)


def refetch_missing_parent():
    a, b, base = pair("refetch")
    ref = "refs/heads/w"
    old = commit(base)
    a.push(old, ref)
    converged(old, ref)
    b.stop()
    parent = commit(old)
    tip = commit(parent)
    assert git("hash-object", "-t", "commit", "-w", "--stdin", cwd=b.bare(),
               inp=(git("cat-file", "commit", tip, cwd=src) + "\n").encode()) == tip
    loose_ref(b, ref, tip + "\n")
    loose_ref(b, f"refs/gitd/kept/1900000000/{tip}", tip + "\n")
    a.push(tip, ref)
    captured(a, ref, tip)
    turn(False)
    b.start()
    wait(lambda: blocked_damage(b, ref))
    assert git("cat-file", "-t", parent, cwd=b.bare(), ok=None) == ""
    same = subprocess.run(["git", "push", b.url(), f"{tip}:{ref}"], cwd=src, env=env,
                          capture_output=True, timeout=30)
    assert same.returncode == 0 and b"Everything up-to-date" in same.stderr, same.stderr
    newer = commit(tip)
    push = ["git", "push", "--force", b.url(), f"{newer}:{ref}"]
    refused = subprocess.run(push, cwd=src, env=env, capture_output=True, timeout=30)
    assert refused.returncode and b"missing necessary objects" in refused.stderr, (refused.stdout, refused.stderr)
    assert b"retry" in refused.stderr
    unrelated = commit(base)
    a.push(unrelated, "refs/heads/unrelated")
    turn(True)
    b.now()
    converged(unrelated, "refs/heads/unrelated")
    wait(lambda: git("cat-file", "-t", parent, cwd=b.bare(), ok=None) == "commit")
    wait(lambda: not blocked_damage(b, ref))
    captured(b, ref, tip)
    stamps = list((b.root / "sync-status").glob("*.refetch"))
    assert len(stamps) == 1
    before = stamps[0].stat().st_mtime_ns
    subprocess.run(push, cwd=src, env=env, capture_output=True, timeout=30, check=True)
    converged(newer, ref)
    assert stamps[0].stat().st_mtime_ns == before
    # A second damaged tip must not cause another refetch inside the hour,
    # or block other updates while the first repair is on cooldown.
    next_ref = "refs/heads/next-damage"
    next_tip = commit(commit(old))
    git("hash-object", "-t", "commit", "-w", "--stdin", cwd=b.bare(),
        inp=(git("cat-file", "commit", next_tip, cwd=src) + "\n").encode())
    loose_ref(b, next_ref, next_tip + "\n")
    a.push(next_tip, next_ref)
    captured(a, next_ref, next_tip)
    after = commit(unrelated)
    a.push(after, "refs/heads/unrelated")
    captured(a, "refs/heads/unrelated", after)
    b.now()
    converged(after, "refs/heads/unrelated")
    assert a.ref(next_ref) == next_tip and stamps[0].stat().st_mtime_ns == before


def maintenance_reports_damage():
    import zlib

    a, b, base = pair("upkeep-damaged")
    turn(False)
    b.stop()
    bare = b.bare()
    body = git("cat-file", "commit", base, cwd=bare) + "\n"
    missing = "3" * 40
    damaged = body.replace("\nauthor", f"\nparent {missing}\nauthor", 1)
    orphan = git("hash-object", "-t", "commit", "-w", "--stdin", cwd=bare, inp=damaged.encode())
    loose_ref(b, "refs/heads/torn", missing + "\n")
    loose_ref(b, "refs/heads/orphan", orphan + "\n")
    for i in range(2001):
        value = f"maintenance fixture {i}".encode()
        raw = f"blob {len(value)}\0".encode() + value
        oid = hashlib.sha1(raw).hexdigest()
        path = bare / "objects" / oid[:2] / oid[2:]
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(zlib.compress(raw))
    b.start()

    def reported():
        status = json.loads(b.cli("sync", "status", "--json"))
        return any(item["repo"] == "project" and item["reason"] and
                   set(item["refs"]) >= {"refs/heads/torn", "refs/heads/orphan"}
                   for item in status.get("maintenance", []))

    wait(reported, 35)
    assert b.ref("refs/heads/torn") == missing and b.ref("refs/heads/orphan") == orphan
    b.stop()
    (bare / "refs/heads/torn").unlink()
    (bare / "refs/heads/orphan").unlink()
    git("repack", "-d", "-l", "-q", "--cruft", cwd=bare)
    git("prune-packed", cwd=bare)
    b.start()
    wait(lambda: not json.loads(b.cli("sync", "status", "--json"))["maintenance"], 30)


def ages_out_fetch_temporaries():
    a, b, _ = pair("fetch-leftovers")
    b.stop()
    pack_dir = b.bare() / "objects/pack"
    stale = pack_dir / "tmp_pack_old"
    recent = pack_dir / "tmp_pack_recent"
    other = pack_dir / "tmp_other"
    aged = time.time() - 9 * 3600
    for path in (stale, recent, other):
        path.touch()
    for path in (stale, other):
        os.utime(path, (aged, aged))
    b.start()
    wait(lambda: not stale.exists(), 25)
    assert recent.exists() and other.exists()


def long_fetch_keeps_moving():
    a, b, c, base = pair("slow-fetch", 3)
    links[c.name, a.name].enabled = False
    links[a.name, c.name].enabled = False
    link = links[b.name, a.name]
    link.mode = "pack-throttle"
    blob = git("hash-object", "-w", "--stdin", cwd=src, inp=os.urandom(128 * 1024))
    big_tree = git("mktree", cwd=src, inp=f"100644 blob {blob}\tpayload\n".encode())
    incoming = git("commit-tree", big_tree, "-p", base, "-m", "slow payload", cwd=src)
    a.push(incoming, "refs/heads/slow")
    captured(a, "refs/heads/slow", incoming)
    b.now()
    wait(link.entered.is_set, 8)
    started = time.monotonic()
    local = commit(base)
    b.push(local, "refs/heads/local")
    captured(b, "refs/heads/local", local)
    wait(lambda: c.ref("refs/heads/local") == local, 10)
    wait(lambda: b.ref("refs/heads/slow") == incoming, max(1, 60 - (time.monotonic() - started)))
    assert time.monotonic() - started > 45


def stalled_fetch_is_cancellable():
    a, b, base = pair("stalled-fetch")
    b.stop()
    # libcurl's usual environment override keeps the stall test short.
    b.extra["GIT_HTTP_LOW_SPEED_TIME"] = "3"
    b.start()
    link = links[b.name, a.name]
    link.mode = "pack-stall"
    incoming = commit(base)
    a.push(incoming, "refs/heads/incoming")
    captured(a, "refs/heads/incoming", incoming)
    b.now()
    wait(link.entered.is_set, 8)
    wait(lambda: "Operation too slow" in b.status(a.name)["error"], 10)
    assert link.disconnected.is_set()
    link.mode = "normal"
    b.now()
    converged(incoming, "refs/heads/incoming")

    b.stop()
    del b.extra["GIT_HTTP_LOW_SPEED_TIME"]
    b.start()
    link.mode = "pack-stall"
    link.entered.clear()
    link.disconnected.clear()
    next_tip = commit(incoming)
    a.push(next_tip, "refs/heads/incoming")
    captured(a, "refs/heads/incoming", next_tip)
    b.now()
    wait(link.entered.is_set, 8)
    replacement = Proxy(a.tail)
    links[b.name, "replacement"] = replacement
    b.configure({a.name: replacement})
    wait(link.disconnected.is_set, 8)
    converged(next_tip, "refs/heads/incoming")

    replacement.mode = "pack-stall"
    last = commit(next_tip)
    a.push(last, "refs/heads/incoming")
    captured(a, "refs/heads/incoming", last)
    b.now()
    wait(replacement.entered.is_set, 8)
    b.configure({})
    wait(replacement.disconnected.is_set, 8)
    replacement.entered.clear()
    replacement.disconnected.clear()
    b.configure({a.name: replacement})
    wait(replacement.entered.is_set, 8)
    t = time.monotonic()
    b.stop()
    assert time.monotonic() - t < 6
    wait(replacement.disconnected.is_set, 4)


SECTIONS = [push_over_conflict, name_collisions, rename_under_prefix, killed_git_locks,
             broken_repo_does_not_block_secrets, stuck_ref, stopped_keeper,
             one_round_per_peer, wake_skips_backoff, conflict_on_a_very_long_name,
             unrelated_delete_ff, unrelated_delete_new, unrelated_delete_both, rolled_back_root_writes_offline,
             projects_only_usable_versions, upgrades_local_v1, one_repo_backs_off, secret_mutation_wakes_sync,
             revocations_pass_stalled_fetches,
             running_restore_conflict, running_restore_superseded, running_recreation,
             running_state_only_restore, running_missing_state,
             contact_repairs_collision, ordinary_restore, torn_backup, linked_through_local_ports, idle_keeper_is_cheap, quiet_repo_still_notices, duplicate_keeper_name, push_waits_for_recovery, push_refused_while_recovery_fails,
             damaged_new_branch, damaged_moved_branch, damaged_history, damaged_empty_ref, damaged_tag,
             damaged_conflict, damaged_tips, damaged_kept, damaged_held, damaged_peers, push_repairs_damage,
             replay_damaged_deletion, refetch_missing_parent, maintenance_reports_damage, ages_out_fetch_temporaries,
             long_fetch_keeps_moving, stalled_fetch_is_cancellable]

ran = 0
for test in SECTIONS:
    if wanted and test.__name__ not in wanted:
        continue
    nodes, links = [], {}
    try:
        test()
        ran += 1
        print(f"ok {test.__name__}", flush=True)
    except BaseException:
        print(f"FAILED {test.__name__}, logs: {tmp}", flush=True)
        raise
    finally:
        for node in nodes:
            with contextlib.suppress(Exception):
                node.stop()
        for link in links.values():
            link.server_close()
print(f"{ran} sync fault sections passed")
shutil.rmtree(tmp)
