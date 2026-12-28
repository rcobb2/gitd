"""Keeper fault regressions: python3 -I tests/sync_faults.py BIN [section ...].

Uses the cluster harness of tests/sync.py, one fresh cluster per section.
"""
import os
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
    assert "collision" in b.status(a.name)["error"]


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
                self.end_headers()
                self.wfile.write(b"one\ntwo\nthree\n" if host.startswith("yy.") else b"")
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


SECTIONS = [push_over_conflict, name_collisions, rename_under_prefix, killed_git_locks,
             broken_repo_does_not_block_secrets, stuck_ref, stopped_keeper,
             one_round_per_peer, wake_skips_backoff, conflict_on_a_very_long_name,
             unrelated_delete_ff, unrelated_delete_new, unrelated_delete_both, rolled_back_root_writes_offline,
             projects_only_usable_versions, upgrades_local_v1, one_repo_backs_off, secret_mutation_wakes_sync]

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
