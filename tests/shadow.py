"""Shadow black-box tests: python3 -I tests/shadow.py BIN [section ...]."""
import errno
import hashlib
import os
import pathlib
import signal
import subprocess
import sys
import textwrap

binary, wanted = pathlib.Path(sys.argv[1]).resolve(), sys.argv[2:]
os.environ.setdefault("GITD_SYNC_SCRATCH", "/tmp/opencode/gitd-work/scratch/shadow")
harness = pathlib.Path(__file__).with_name("sync.py").read_text()
sys.argv = ["sync.py", str(binary)]
exec(harness[:harness.index("nodes = [Keeper(name)")])
exec(harness[harness.index('src = tmp / "source"'):harness.index("def section(name):")])


def cli(node, *words, ok=True, extra=None, cwd=None, timeout=120):
    result = subprocess.run([binary, "--root", node.root, *words], cwd=cwd or tmp,
                            env={**env, **(extra or {})}, capture_output=True, text=True, timeout=timeout)
    if ok is not None:
        assert (result.returncode == 0) == ok, (words, result.returncode, result.stderr)
    return result


def provision(name, *, start=True, mount=False):
    node = Keeper(name)
    nodes.append(node)
    node.configure({})
    node.archive = tmp / ("archive-" + name)
    node.archive.mkdir()
    if mount:
        mounted = subprocess.run(["mount", "-t", "tmpfs", "-o", "size=1m", "tmpfs", node.archive],
                                 capture_output=True)
        if mounted.returncode:
            print(mounted.stderr.decode(), file=sys.stderr)
            raise SystemExit(77)
    with (node.root / "config").open("a") as cfg:
        cfg.write(f"shadow = {node.archive}\n")
    cli(node, "shadow", "init")
    node.cli("init", "project")
    if start:
        node.start()
    return node


def update(node, *, extra=None, ok=True, timeout=120):
    return cli(node, "shadow", "_update", cwd=node.archive, extra=extra, ok=ok, timeout=timeout)


def status(node):
    return cli(node, "shadow", "status", ok=None)


def entries(node, branch=None):
    args = ["shadow", "log", "project"]
    if branch is not None:
        args.append(branch)
    result = cli(node, *args, ok=None)
    return [tuple(line.split("\t")) for line in result.stdout.splitlines()]


def checkpoint(node, refs):
    def saved():
        directory = node.archive / "repos/project.git/gitd/shadow-checkpoints"
        for path in sorted(directory.glob("[0-9]*"), reverse=True):
            snapshot = json.loads(path.read_text())
            return {r["name"]: r["oid"] for r in snapshot["refs"]} == refs
        return False
    wait(saved, 60)


def object_path(repo, oid):
    return repo / "objects" / oid[:2] / oid[2:]


def basic_history():
    node = provision("history")
    base = commit()
    node.push(base)
    node.push(base, "refs/heads/work")
    git("tag", "-am", "tag one", "v1", base, cwd=src)
    tag = git("rev-parse", "v1", cwd=src)
    node.push(tag, "refs/tags/v1")
    checkpoint(node, {"refs/heads/main": base, "refs/heads/work": base, "refs/tags/v1": tag})
    archived = node.archive / "repos/project.git"
    assert "same filesystem" in status(node).stderr
    when, _, _ = next(e for e in entries(node, "work") if e[1] == base)

    newer = commit(base)
    node.push(newer, "refs/heads/work")
    wait(lambda: any(e[1] == newer for e in entries(node, "work")))
    cli(node, "shadow", "restore", "project", "work", ok=False)
    node.push("", "refs/heads/work")
    node.push("", "refs/tags/v1")
    checkpoint(node, {"refs/heads/main": base})
    node.stop()
    cli(node, "shadow", "restore", "project", "work", "--at", when)
    assert node.ref(f"refs/heads/restored/{when}/work") == base
    assert not node.ref("refs/heads/work")
    cli(node, "shadow", "restore", "project", "work", "--at", when, ok=False)
    assert git("cat-file", "-t", tag, cwd=archived) == "tag"
    assert not (archived / "objects/info/alternates").exists()
    assert all(p.stat().st_nlink == 1 for p in (archived / "objects").rglob("*") if p.is_file())
    cli(node, "shadow", "check")


def unavailable_shadow():
    node = provision("availability")
    base = commit()
    node.push(base)
    checkpoint(node, {"refs/heads/main": base})
    volume = node.archive.with_suffix(".mounted")
    node.archive.rename(volume)
    node.archive.mkdir()  # the empty directory left behind by an unmount
    tip = commit(base)
    node.push(tip)
    assert node.ref() == tip
    assert "unmounted" in status(node).stderr
    wait(lambda: (node.root / "shadow-status").read_text().startswith("ERROR:"))
    assert list(node.archive.iterdir()) == []
    node.archive.rmdir()
    assert "unmounted" in status(node).stderr
    node.stop()
    assert status(node).returncode != 0
    volume.rename(node.archive)
    foreign = Keeper("other")
    nodes.append(foreign)
    foreign.configure({})
    with (foreign.root / "config").open("a") as cfg:
        cfg.write(f"shadow = {node.archive}\n")
    assert "another keeper" in status(foreign).stderr
    cli(foreign, "shadow", "init", ok=False)
    node.archive.chmod(0o500)
    try:
        node.start()
        wait(lambda: "Denied" in status(node).stdout or "permission denied" in status(node).stdout.lower())
        node.push(commit(tip))
        node.stop()
        assert status(node).returncode != 0
    finally:
        node.archive.chmod(0o700)
    node.start()
    wait(lambda: status(node).returncode == 0 and status(node).stdout.startswith("ok:"))
    assert {e[1] for e in entries(node, "main")} >= {base, tip}


def damaged_shadow():
    node = provision("damage")
    blob = git("hash-object", "-w", "--stdin", cwd=src, inp=b"shadow integrity")
    contents = git("mktree", cwd=src, inp=f"100644 blob {blob}\tn\n".encode())
    tip = git("commit-tree", contents, "-m", "integrity", cwd=src)
    node.push(tip)
    checkpoint(node, {"refs/heads/main": tip})
    node.stop()
    archived = node.archive / "repos/project.git"
    primary_pack = next((node.bare() / "objects/pack").glob("*.pack"))
    primary_pack.chmod(0o600)
    with primary_pack.open("r+b") as stream:
        stream.write(b"BROKEN")
    cli(node, "shadow", "check", "project")
    node.bare().rename(node.root / "damaged-project.git")
    cli(node, "shadow", "restore", "project")
    assert node.ref() == tip
    git("fsck", "--full", cwd=node.bare())

    # Deliberately corrupt an unreachable loose object: check must scan more
    # than the tips that log or restore can currently see.
    loose = git("hash-object", "-w", "--stdin", cwd=archived, inp=b"unreachable")
    bad = object_path(archived, loose)
    bad.chmod(0o600)
    bad.write_bytes(b"bad object")
    result = cli(node, "shadow", "check", "project", ok=False)
    assert loose in result.stderr, result.stderr
    assert status(node).returncode != 0
    assert bad.read_bytes() == b"bad object"
    assert any(e[1] == tip for e in entries(node))


def load_fault_library():
    """Inject an error or SIGKILL exactly at a durable rename, without product hooks."""
    library = tmp / "rename_fault.so"
    if library.exists():
        return library
    source = tmp / "rename_fault.c"
    source.write_text(textwrap.dedent(r"""
        #define _GNU_SOURCE
        #include <dlfcn.h>
        #include <errno.h>
        #include <signal.h>
        #include <stdlib.h>
        #include <string.h>
        #include <unistd.h>

        static int arm(const char *path) {
            const char *match = getenv("SHADOW_FAULT_MATCH");
            const char *mode = getenv("SHADOW_FAULT_MODE");
            if (!match || !mode || !strstr(path, match)) return 0;
            if (!strcmp(mode, "full")) { errno = ENOSPC; return -1; }
            if (!strcmp(mode, "before")) kill(getpid(), SIGKILL);
            return 1;
        }
        int rename(const char *src, const char *dest) {
            int (*real)(const char *, const char *) = dlsym(RTLD_NEXT, "rename");
            int active = arm(dest);
            if (active < 0) return -1;
            int result = real(src, dest);
            if (active) kill(getpid(), SIGKILL);
            return result;
        }
        int renameat(int sfd, const char *src, int dfd, const char *dest) {
            int (*real)(int, const char *, int, const char *) = dlsym(RTLD_NEXT, "renameat");
            int active = arm(dest);
            if (active < 0) return -1;
            int result = real(sfd, src, dfd, dest);
            if (active) kill(getpid(), SIGKILL);
            return result;
        }
    """))
    run("cc", "-shared", "-fPIC", "-o", library, source, "-ldl")
    return library


def fault(match, mode):
    return {"LD_PRELOAD": str(load_fault_library()), "SHADOW_FAULT_MATCH": match, "SHADOW_FAULT_MODE": mode}


def full_shadow():
    unshare = shutil.which("unshare")
    if unshare:
        result = subprocess.run([unshare, "-Ur", "--mount", "--propagation", "private", sys.executable, "-I",
                                 pathlib.Path(__file__).resolve(), binary, "tmpfs_child"],
                                env=env, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            print("     disk full: 1 MiB tmpfs in a private unprivileged mount namespace")
            return
        if result.returncode != 77 and "unshare failed" not in result.stderr:
            raise AssertionError((result.stdout, result.stderr))
    node = provision("full-fault", start=False)
    node.extra.update(fault("probe", "full"))
    node.start()
    tip = commit()
    node.push(tip)
    wait(lambda: status(node).returncode != 0 and "NoSpace" in status(node).stdout, 25)
    node.stop()
    assert status(node).returncode != 0
    node.extra.clear()
    node.start()
    checkpoint(node, {"refs/heads/main": tip})


def tmpfs_child():
    node = provision("full-tmpfs", start=False, mount=True)
    try:
        node.start()
        base = commit()
        node.push(base)
        checkpoint(node, {"refs/heads/main": base})
        fill = node.archive / "fill"
        try:
            with fill.open("wb") as fp:
                fp.write(b"x" * 2 * 1024 * 1024)
        except OSError as exc:
            assert exc.errno == errno.ENOSPC
        else:
            raise AssertionError("fixture did not fill the 1 MiB tmpfs")
        newer = commit(base)
        node.push(newer)
        wait(lambda: status(node).returncode != 0 and status(node).stdout.startswith("ERROR:"), 30)
        assert node.ref() == newer
        node.stop()
        assert status(node).returncode != 0
        fill.unlink()
        node.start()
        checkpoint(node, {"refs/heads/main": newer})
    finally:
        node.stop()
        run("umount", node.archive)


def interrupted_updates():
    node = provision("update-crash")
    base = commit()
    node.push(base)
    checkpoint(node, {"refs/heads/main": base})
    for phase, match, mode in (
        ("before transfer", "probe", "after"),
        ("after objects before an archive ref", "/refs/shadow/history/", "before"),
        ("after an archive ref before acknowledgment", "/refs/shadow/history/", "after"),
        ("before publishing the checkpoint", "/gitd/shadow-checkpoints/", "before"),
        ("after publishing the checkpoint", "/gitd/shadow-checkpoints/", "after"),
    ):
        node.stop()
        # Use a stock ref creation while offline and let sync create its view.
        # The manual update under fault is the only shadow writer.
        tip = commit(base)
        git("-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "--no-write-fetch-head", str(src), tip, cwd=node.bare())
        git("update-ref", "refs/heads/main", tip, cwd=node.bare())
        # Publish a coherent old-state checkpoint by letting capture act once,
        # with writes to the shadow path refused until the faulted update.
        detached = node.archive.with_suffix(".detached")
        node.archive.rename(detached)
        node.archive.mkdir()
        node.start()
        captured(node, "refs/heads/main", tip)
        node.stop()
        node.archive.rmdir()
        detached.rename(node.archive)
        crashed = update(node, extra=fault(match, mode), ok=None)
        assert crashed.returncode == -signal.SIGKILL, (phase, crashed)
        cli(node, "shadow", "check")
        update(node)
        checkpoint(node, {"refs/heads/main": tip})
        assert any(e[1] == tip for e in entries(node))
        base = tip


def interrupted_restore():
    node = provision("restore-crash")
    node.cli("secret", "init")
    tip = commit()
    node.push(tip)
    checkpoint(node, {"refs/heads/main": tip})
    node.stop()
    for i, (match, mode) in enumerate((
        ("/config", "before"),
        ("/refs/heads/main", "before"),
        ("/gitd/sync-view", "after"),
        ("/lost-3", "before"),
        ("/lost-4", "after"),
    )):
        lost = Keeper(f"lost-{i}")
        lost.root.rmdir()
        crash = cli(lost, "shadow", "restore", "--from", node.archive, extra=fault(match, mode), ok=None)
        assert crash.returncode == -signal.SIGKILL, (match, mode, crash)
        if i != 4:
            assert not lost.root.exists()
            cli(lost, "shadow", "restore", "--from", node.archive)
        assert lost.ref() == tip
        git("fsck", "--full", cwd=lost.bare())
        assert not (lost.root / "secret/identity").exists() and not (lost.root / "secret/signing").exists()


def storm():
    node = provision("storm")
    base = commit()
    node.push(base)
    checkpoint(node, {"refs/heads/main": base})
    held = node.archive.with_suffix(".off")
    node.archive.rename(held)
    ref = "refs/heads/storm"
    started = time.monotonic()
    tips = set()
    for i in range(200):
        tip = commit(base)
        tips.add(tip)
        node.push(tip, ref)
        if i % 4 == 3:
            node.push("", ref)
    write_time = time.monotonic() - started
    node.archive.mkdir()
    assert status(node).returncode != 0 and not list(node.archive.iterdir())
    node.archive.rmdir()
    held.rename(node.archive)
    started = time.monotonic()
    wait(lambda: {row[1] for row in entries(node, "storm")} == tips, 100)
    cli(node, "shadow", "check")
    print(f"     {len(tips)} storm tips; writes {write_time:.2f}s, archive catch-up {time.monotonic() - started:.2f}s")


def total_loss_and_peer_catchup():
    a = provision("keeper", start=False)
    b = Keeper("peer")
    nodes.append(b)
    links[a.name, b.name] = Proxy(b.tail)
    links[b.name, a.name] = Proxy(a.tail)
    a.configure({b.name: links[a.name, b.name]})
    with (a.root / "config").open("a") as cfg:
        cfg.write(f"shadow = {a.archive}\n")
    b.configure({a.name: links[b.name, a.name]})
    a.start()
    b.start()
    a.cli("secret", "init")
    run(binary, "--root", a.root, "secret", "set", "SAMPLE", inp=b"offline fixture\n")
    base = commit()
    a.push(base)
    a.push(base, "refs/heads/old")
    converged(base, "refs/heads/old")
    checkpoint(a, {"refs/heads/main": base, "refs/heads/old": base})
    wait(lambda: any(saved["name"] == "data/secrets/_all/SAMPLE"
                     for file in (a.archive / "metadata").glob("[0-9]*")
                     for saved in json.loads(file.read_text())["secrets"]), 30)
    cipher = (a.root / "secret/data/secrets/_all/SAMPLE").read_bytes()
    config = (a.root / "config").read_bytes()
    keys = {name: (a.root / "secret" / name).read_bytes() for name in ("identity", "signing")}
    a.stop()
    b.push("", "refs/heads/old")
    captured(b, "refs/heads/old", "-")
    newest = commit(base)
    b.push(newest)
    captured(b, "refs/heads/main", newest)
    shutil.rmtree(a.root)
    cli(a, "shadow", "restore", "--from", a.archive)
    assert a.ref() == base and a.ref("refs/heads/old") == base
    assert (a.root / "config").read_bytes() == config
    assert (a.root / "secret/data/secrets/_all/SAMPLE").read_bytes() == cipher
    assert all(not (a.root / "secret" / name).exists() for name in keys)
    for name, contents in keys.items():
        path = a.root / "secret" / name
        path.write_bytes(contents)
        path.chmod(0o600)
    digest = a.cli("secret", "run", "-s", "SAMPLE", "--", "sh", "-c", 'printf %s "$SAMPLE" | sha256sum')
    assert digest.split()[0] == hashlib.sha256(b"offline fixture").hexdigest()
    a.start()
    converged(newest)
    converged("", "refs/heads/old")
    checkpoint(a, {"refs/heads/main": newest})
    a.stop()
    shutil.rmtree(a.bare())
    cli(a, "shadow", "restore", "project")
    assert a.ref() == newest


def cost():
    node = provision("cost", start=False)
    target = node.bare()
    files = []
    size = 240
    for i in range(30):
        oid = git("hash-object", "-w", "--stdin", cwd=target, inp=os.urandom(8 * 1024 * 1024))
        files.append(f"100644 blob {oid}\tfile-{i}\n")
    contents = git("mktree", cwd=target, inp="".join(files).encode())
    tip = git("commit-tree", contents, "-m", "large fixture", cwd=target)
    git("update-ref", "refs/heads/main", tip, cwd=target)
    start = time.monotonic()
    update(node, timeout=300)
    first = time.monotonic() - start
    start = time.monotonic()
    update(node)
    idle = time.monotonic() - start
    newer = git("commit-tree", contents, "-p", tip, "-m", "small increment", cwd=target)
    git("update-ref", "refs/heads/main", newer, cwd=target)
    start = time.monotonic()
    update(node)
    incremental = time.monotonic() - start
    used = sum(p.stat().st_size for p in (node.archive / "repos/project.git/objects").rglob("*") if p.is_file())
    assert {e[1] for e in entries(node, "main")} == {tip, newer}
    print(f"     {size} MiB: initial {first:.2f}s, idle {idle:.3f}s, one small commit {incremental:.3f}s, archive {used / 1048576:.1f} MiB")


sections = ((tmpfs_child,) if wanted == ["tmpfs_child"] else
            (basic_history, unavailable_shadow, damaged_shadow, full_shadow, interrupted_updates,
             interrupted_restore, storm, total_loss_and_peer_catchup, cost))
ran = 0
for test in sections:
    if wanted and test.__name__ not in wanted:
        continue
    nodes, links = [], {}
    passed = False
    try:
        test()
        passed = True
        ran += 1
        print("ok", test.__name__, flush=True)
    finally:
        for node in nodes:
            node.stop(hard=not passed)
        for link in links.values():
            link.shutdown()
            link.server_close()
        if not passed:
            print(f"FAILED {test.__name__}; logs: {tmp}", file=sys.stderr)
assert ran, "no shadow tests selected"
shutil.rmtree(tmp)
print(f"{ran} shadow sections passed")
