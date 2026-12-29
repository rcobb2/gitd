"""Shadow black-box tests: python3 -I tests/shadow.py BIN [section ...]."""
import errno
import hashlib
import os
import pathlib
import random
import signal
import stat
import statistics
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
    return [tuple(line.split("\t")[:3]) for line in result.stdout.splitlines()]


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
    restored = cli(node, "shadow", "restore", "project", "work", "--at", when).stdout.split()[-1]
    assert node.ref(restored) == base
    assert not node.ref("refs/heads/work")
    again = cli(node, "shadow", "restore", "project", "work", "--at", when)
    assert "already restored" in again.stdout
    restored_tag = cli(node, "shadow", "restore", "project", "refs/tags/v1").stdout.split()[-1]
    assert node.ref(restored_tag) == tag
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
        #include <fcntl.h>
        #include <signal.h>
        #include <stdlib.h>
        #include <string.h>
        #include <sys/stat.h>
        #include <time.h>
        #include <unistd.h>

        int clock_gettime(clockid_t clock, struct timespec *ts) {
            int (*real)(clockid_t, struct timespec *) = dlsym(RTLD_NEXT, "clock_gettime");
            int result = real(clock, ts);
            if (result == 0 && clock == CLOCK_REALTIME && getenv("SHADOW_FUTURE")) ts->tv_sec += 86400;
            return result;
        }
        int lstat(const char *path, struct stat *out) {
            int (*real)(const char *, struct stat *) = dlsym(RTLD_NEXT, "lstat");
            const char *hung = getenv("SHADOW_HANG");
            if (hung && !strcmp(hung, path)) {
                int fd = open(getenv("SHADOW_HANG_MARKER"), O_WRONLY | O_CREAT, 0600);
                if (fd >= 0) close(fd);
                for (;;) pause();
            }
            return real(path, out);
        }

        static int arm(const char *path) {
            const char *match = getenv("SHADOW_FAULT_MATCH");
            const char *mode = getenv("SHADOW_FAULT_MODE");
            const char *at = match ? strstr(path, match) : NULL;
            if (!at || !mode) return 0;
            if (getenv("SHADOW_FAULT_TIME")) {
                const char *suffix = at + strlen(match);
                if (!*suffix || suffix[strspn(suffix, "0123456789-")]) return 0;
            }
            if (!strcmp(mode, "pause")) { raise(SIGSTOP); return 0; }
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
        ("after publishing the checksum", "/gitd/shadow-checkpoints/.hashes/", "after"),
        ("before publishing the checkpoint", "/gitd/shadow-checkpoints/", "before"),
        ("after publishing the checkpoint", "/gitd/shadow-checkpoints/", "after"),
    ):
        middle = commit(base)
        tip = commit(middle)
        node.stop()
        detached = node.archive.with_suffix(".detached")
        node.archive.rename(detached)
        node.archive.mkdir()
        node.start()
        node.push(middle)
        node.push(tip)
        captured(node, "refs/heads/main", tip)
        node.stop()
        node.archive.rmdir()
        detached.rename(node.archive)
        if "archive ref" in phase:
            queued = git("for-each-ref", "--format=%(objectname) %(refname)",
                         "refs/gitd/shadow-pending", cwd=node.bare())
            anchor = next(line.split()[1] for line in queued.splitlines() if line.startswith(middle + " "))
            stamp = anchor.split("/")[3]
            match = f"/{stamp}/heads/main"
        failure = fault(match, mode)
        if "publishing" in phase:
            failure["SHADOW_FAULT_TIME"] = "1"
        crashed = update(node, extra=failure, ok=None)
        assert crashed.returncode == -signal.SIGKILL, (phase, crashed)
        cli(node, "shadow", "check")
        update(node)
        checkpoint(node, {"refs/heads/main": tip})
        assert any(e[1] == tip for e in entries(node))
        assert any(e[1] == middle for e in entries(node)), "acknowledged a queued tip before archiving it"
        base = tip


def destination_changed():
    node = provision("changed", start=False)
    other = tmp / "same-marker-other-inode"
    other.mkdir()
    shutil.copy(node.archive / ".gitd-shadow", other)
    result = cli(node, "shadow", "_update", cwd=other, ok=None)
    assert result.returncode and "destination changed" in result.stderr, result
    assert sorted(p.name for p in other.iterdir()) == [".gitd-shadow"]


def historical_interval():
    node = provision("interval")
    a, b, c = commit(), commit(), commit()
    node.push(a)
    node.push(a, "refs/heads/work")
    wait(lambda: any(row[1] == a for row in entries(node, "work")))
    detached = node.archive.with_suffix(".offline")
    node.archive.rename(detached)
    node.push(b, "refs/heads/work")
    during_b = time.time_ns()
    time.sleep(.05)
    node.push(c, "refs/heads/work")
    node.stop()
    detached.rename(node.archive)
    update(node)
    result = cli(node, "shadow", "restore", "project", "work", "--at", str(during_b))
    restored = result.stdout.strip().split()[-1]
    assert node.ref(restored) == b, (restored, entries(node, "work"))


def timeline_model():
    rng = random.Random(143)
    node = provision("timeline")
    main = commit()
    node.push(main)
    live = {"refs/heads/main": main}
    points = []
    refs = ["refs/heads/work", "refs/heads/side", "refs/heads/never"]

    def sample():
        points.append((time.time_ns(), live.copy()))

    def push(ref, oid):
        node.push(oid or "", ref)
        if oid:
            live[ref] = oid
        else:
            live.pop(ref)
        sample()

    sample()
    push(refs[0], commit())
    checkpoint(node, live.copy())
    hidden = node.archive.with_suffix(".offline")
    for _ in range(4):
        node.archive.rename(hidden)
        for _ in range(9):
            ref = rng.choice(refs[:2])
            old = live.get(ref)
            if old and rng.randrange(4) == 0:
                push(ref, None)
            else:
                push(ref, commit(old) if old and rng.randrange(2) else commit())
        # Sample the final push in the outage before the archive can observe it.
        node.stop()
        hidden.rename(node.archive)
        update(node)
        node.start()
    node.stop()
    for at, expected in rng.sample(points, len(points)):
        for ref in refs:
            result = cli(node, "shadow", "restore", "project", ref, "--at", str(at), ok=ref in expected)
            if ref in expected:
                assert node.ref(result.stdout.split()[-1]) == expected[ref], (at, ref, result.stdout)
    until = next(line.split("\t") for line in cli(node, "shadow", "log", "project").stdout.splitlines()
                 if line.endswith("\tuntil"))
    result = cli(node, "shadow", "restore", "project", until[2], "--at", until[0])
    assert node.ref(result.stdout.split()[-1]) == until[1]


def timeline_push_during_scan():
    node = provision("timeline-scan", start=False)
    marker = tmp / "background-pass-stalled"
    node.extra.update(LD_PRELOAD=str(load_fault_library()), SHADOW_HANG=str(node.archive),
                      SHADOW_HANG_MARKER=str(marker))
    node.start()
    node.push(commit())
    wait(marker.exists)
    worker = subprocess.Popen([binary, "--root", node.root, "shadow", "_update"],
                              cwd=node.archive, env={**env, **fault("./clock", "pause")})
    try:
        wait(lambda: pathlib.Path(f"/proc/{worker.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "T")
        before_creation = time.time_ns()
        node.push(commit(), "refs/heads/created-during-scan")
        worker.send_signal(signal.SIGCONT)
        assert worker.wait(timeout=30) == 0
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()
    node.stop()
    update(node)
    cli(node, "shadow", "restore", "project", "created-during-scan", "--at", str(before_creation), ok=False)


def damaged_archive_indexes():
    node = provision("indexes")
    tip = commit()
    node.push(tip)
    checkpoint(node, {"refs/heads/main": tip})
    node.stop()
    config = node.root / "config"
    config.write_text(config.read_text() + "\n# second metadata version\n")
    secret = node.root / "secret"
    secret.mkdir(exist_ok=True, mode=0o700)
    for name in ("trusted", "revoked", "versions"):
        (secret / name).write_text("\n")
    update(node)
    newest = max((node.archive / "metadata").glob("[0-9]*"))
    clock = node.archive / "clock"
    clock.write_bytes(b"2" + clock.read_bytes()[1:])
    assert "clock" in cli(node, "shadow", "check", ok=False).stderr
    newest.write_bytes(b"x" + newest.read_bytes()[1:])
    lost = Keeper("indexes-lost")
    lost.root.rmdir()
    restored = cli(lost, "shadow", "restore", "--from", node.archive, ok=None)
    assert newest.name in restored.stderr and "skipped" in restored.stderr, restored
    assert lost.ref() == tip
    fixed = Keeper("indexes-with-trust")
    fixed.root.rmdir()
    clock.write_bytes(b"broken\n")
    catalog = node.archive / "catalog" / hashlib.sha256(b"project").hexdigest()
    catalog.write_bytes(b"broken\n")
    update(node)
    cli(fixed, "shadow", "restore", "--from", node.archive)
    for name in ("trusted", "revoked", "versions"):
        assert stat.S_IMODE((fixed.root / "secret" / name).stat().st_mode) == 0o600
    assert not clock.exists() or clock.read_bytes() != b"broken\n"
    assert all(row.read_bytes() != b"broken\n" for row in (node.archive / "catalog").iterdir() if row.is_file())


def persistent_capture_warning():
    node = provision("capture-warning")
    tip = commit()
    node.push(tip)
    checkpoint(node, {"refs/heads/main": tip})
    warning = node.root / "shadow-capture-error"
    warning.write_text("a displaced tip could not be queued\n")
    later = commit(tip)
    node.push(later)
    checkpoint(node, {"refs/heads/main": later})
    assert warning.exists()
    assert "could not be queued" in status(node).stderr
    cli(node, "shadow", "acknowledge")
    assert not warning.exists()


def check_inventory_and_hashes():
    node = provision("inventory")
    tip = commit()
    node.push(tip)
    checkpoint(node, {"refs/heads/main": tip})
    node.stop()
    bare = node.archive / "repos/project.git"
    saved = max((bare / "gitd/shadow-checkpoints").glob("[0-9]*"))
    metadata = max((node.archive / "metadata").glob("[0-9]*"))
    for path, transform in ((saved, lambda original: original + b"\n"),
                            (saved, lambda _: b"{ broken"),
                            (metadata, lambda _: b"garbage")):
        original = path.read_bytes()
        path.write_bytes(transform(original))
        cli(node, "shadow", "check", ok=False)
        path.write_bytes(original)
    refs = bare / "refs/shadow"
    refs.rename(bare / "hidden-refs")
    cli(node, "shadow", "check", ok=False)
    (bare / "hidden-refs").rename(refs)
    (refs / "history").rename(bare / "hidden-history")
    cli(node, "shadow", "check", ok=False)
    (bare / "hidden-history").rename(refs / "history")
    bare.rename(node.archive / "hidden-repo")
    cli(node, "shadow", "check", ok=False)
    (node.archive / "hidden-repo").rename(bare)
    later = commit(tip)
    git("-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "--no-write-fetch-head", src, later, cwd=node.bare())
    git("update-ref", "refs/heads/main", later, cwd=node.bare())
    assert "behind" in cli(node, "shadow", "check", ok=None).stdout.lower()


def corrupt_checkpoint_fallback():
    node = provision("fallback")
    older = commit()
    node.push(older)
    checkpoint(node, {"refs/heads/main": older})
    latest = commit(older)
    node.push(latest)
    checkpoint(node, {"refs/heads/main": latest})
    node.stop()
    bare = node.archive / "repos/project.git"
    broken = max((bare / "gitd/shadow-checkpoints").glob("[0-9]*"))
    original = broken.read_bytes()
    for damage in ("checksum", "missing", "objects"):
        if damage == "checksum":
            broken.write_bytes(b"{invalid")
        elif damage == "missing":
            broken.unlink()
        else:
            broken.write_bytes(original)
            # The older tip's objects remain readable. Small Git transfers
            # may unpack loose, or leave a pack depending on Git configuration.
            missing = object_path(bare, latest)
            if not missing.exists():
                missing = next(pack for pack in (bare / "objects/pack").glob("*.pack")
                               if latest in git("verify-pack", "-v", pack.with_suffix(".idx"), cwd=bare))
            saved = missing.with_name(missing.name + ".hidden")
            missing.rename(saved)
            git("cat-file", "-e", latest, cwd=bare, ok=False)
            git("cat-file", "-e", older, cwd=bare)
        lost = Keeper(f"fallback-{damage}")
        lost.root.rmdir()
        result = cli(lost, "shadow", "restore", "project", "--from", node.archive, ok=False)
        assert broken.name in result.stderr and "skipped" in result.stderr, result
        assert lost.ref() == older
    saved.rename(missing)
    original = broken.read_bytes()
    broken.unlink()
    cli(node, "shadow", "check", ok=False)
    update(node)
    assert broken.read_bytes() == original
    cli(node, "shadow", "check")
    broken.unlink()
    newer = commit(latest)
    detached = node.archive.with_suffix(".offline")
    node.archive.rename(detached)
    node.start()
    node.push(newer)
    captured(node, "refs/heads/main", newer)
    node.stop()
    detached.rename(node.archive)
    update(node)
    cli(node, "shadow", "check", ok=False)
    cli(node, "shadow", "acknowledge", "project", broken.name)
    cli(node, "shadow", "check")
    lost = Keeper("fallback-acknowledged")
    lost.root.rmdir()
    result = cli(lost, "shadow", "restore", "project", "--from", node.archive, "--at", broken.name, ok=False)
    assert broken.name in result.stderr and "skipped" in result.stderr, result
    assert lost.ref() == older
    broken = max((bare / "gitd/shadow-checkpoints").glob("[0-9]*"))
    broken.write_bytes(b"{invalid")
    newest = commit(newer)
    node.start()
    node.push(newest)
    wait(lambda: any(r[1] == newest for r in entries(node)), 25)
    cli(node, "shadow", "check", ok=False)


def accepts_keeper_objects():
    node = provision("odd")
    base = commit()
    node.push(base)
    checkpoint(node, {"refs/heads/main": base})
    for author in ("fixture<fixture@example.invalid> 100 +0000",
                   "fixture <fixture@example.invalid> 100 0000",
                   "fixture <fixture@example.invalid>100 +0000",
                   "fixture <fixture@example.invalid> 0100 +0000"):
        data = f"tree {tree}\nparent {base}\nauthor {author}\ncommitter fixture <fixture@example.invalid> 100 +0000\n\nodd\n"
        base = git("hash-object", "--literally", "-w", "-t", "commit", "--stdin", cwd=src, inp=data.encode())
        node.push(base)
        checkpoint(node, {"refs/heads/main": base})
    cli(node, "shadow", "check")


def symlinked_repos():
    node = provision("symlink", start=False)
    actual = tmp / "detached-repositories"
    (node.root / "repos").rename(actual)
    (node.root / "repos").symlink_to(actual, target_is_directory=True)
    node.start()
    base = commit()
    node.push(base)
    checkpoint(node, {"refs/heads/main": base})
    hidden = node.archive.with_suffix(".offline")
    node.archive.rename(hidden)
    pending = commit(base)
    newest = commit(pending)
    node.push(pending)
    node.push(newest)
    captured(node, "refs/heads/main", newest)
    node.stop()
    hidden.rename(node.archive)
    update(node)
    assert {e[1] for e in entries(node, "main")} >= {base, pending, newest}
    node.bare().rename(actual / "hidden")
    cli(node, "shadow", "restore", "project")
    assert node.ref() == newest


def unreadable_ref_no_duplicates():
    node = provision("unreadable", start=False)
    tip = commit()
    git("-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "--no-write-fetch-head", src, tip, cwd=node.bare())
    git("update-ref", "refs/heads/main", tip, cwd=node.bare())
    bad = node.bare() / "refs/heads/broken"
    bad.write_text("broken\n")
    for _ in range(3):
        update(node, ok=False)
    assert [r[1] for r in entries(node, "main")] == [tip]


def bounded_queue_scan():
    node = provision("queue")
    base = commit()
    node.push(base)
    checkpoint(node, {"refs/heads/main": base})
    node.stop()
    detached = node.archive.with_suffix(".offline")
    node.archive.rename(detached)
    node.start()
    orphan = commit(base)
    node.push(orphan, "refs/heads/work")
    node.push("", "refs/heads/work")
    node.stop()
    git("pack-refs", "--all", cwd=node.bare())
    git("gc", "--prune=now", cwd=node.bare())
    assert git("cat-file", "-t", orphan, cwd=node.bare()) == "commit"
    detached.rename(node.archive)
    update(node)
    assert any(r[1] == orphan for r in entries(node, "work"))
    assert not git("for-each-ref", "refs/gitd/shadow-pending", cwd=node.bare())


def checkpoint_fanout():
    node = provision("fanout")
    base = commit()
    updates = [f"{base}:refs/heads/b-{i}" for i in range(300)]
    git("push", "-q", node.url(), *updates, cwd=src)
    expected = {f"refs/heads/b-{i}": base for i in range(300)}
    checkpoint(node, expected)
    tip = commit(base)
    node.push(tip, "refs/heads/b-42")
    expected["refs/heads/b-42"] = tip
    checkpoint(node, expected)
    refs = git("for-each-ref", "--format=%(refname)", "refs/shadow/checkpoints",
               cwd=node.archive / "repos/project.git").splitlines()
    assert not any("/tips/" in ref for ref in refs), refs[:8]


def partial_root_restore():
    node = provision("partial")
    tip = commit()
    node.push(tip)
    checkpoint(node, {"refs/heads/main": tip})
    node.stop()
    git("init", "-q", "--bare", node.archive / "repos/unfinished.git")
    lost = Keeper("partial-recovered")
    lost.root.rmdir()
    result = cli(lost, "shadow", "restore", "--from", node.archive, ok=False)
    assert "unfinished" in result.stderr
    assert lost.ref() == tip


def clock_regression():
    node = provision("clock", start=False)
    base = commit()
    git("-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "--no-write-fetch-head", src, base, cwd=node.bare())
    git("update-ref", "refs/heads/main", base, cwd=node.bare())
    update(node, extra={"LD_PRELOAD": str(load_fault_library()), "SHADOW_FUTURE": "1"})
    tip = commit(base)
    git("-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "--no-write-fetch-head", src, tip, cwd=node.bare())
    git("update-ref", "refs/heads/main", tip, cwd=node.bare())
    update(node)
    restored = cli(node, "shadow", "restore", "project", "main").stdout.strip().split()[-1]
    assert node.ref(restored) == tip


def stalled_status_and_shutdown():
    node = provision("hung")
    base = commit()
    node.push(base)
    checkpoint(node, {"refs/heads/main": base})
    node.stop()
    marker = tmp / "hung-entered"
    node.extra.update(LD_PRELOAD=str(load_fault_library()), SHADOW_HANG=str(node.archive),
                      SHADOW_HANG_MARKER=str(marker))
    node.start()
    wait(marker.exists, 12)
    report = status(node).stdout.lower()
    start = time.monotonic()
    node.stop()
    assert time.monotonic() - start < 5
    assert "started" in report and "success" in report and "running" in report, report
    node.extra.clear()
    tip = commit(base)
    git("-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "--no-write-fetch-head", src, tip, cwd=node.bare())
    git("update-ref", "refs/heads/main", tip, cwd=node.bare())
    assert "stopped" in status(node).stdout.lower() and "behind" in status(node).stdout.lower()


def stalled_git_shutdown():
    node = provision("git-child", start=False)
    wrapper = tmp / "slow-git"
    wrapper.mkdir()
    marker = tmp / "git-child.pid"
    (wrapper / "git").write_text("""#!/bin/sh
for arg; do
    if [ "$arg" = fetch ]; then
        echo "$$" > "$SHADOW_PID_FILE"
        exec sleep 90
    fi
done
exec "$REAL_GIT" "$@"
""")
    (wrapper / "git").chmod(0o755)
    node.extra.update(PATH=f"{wrapper}:{env['PATH']}", SHADOW_PID_FILE=str(marker),
                      REAL_GIT=shutil.which("git", path=env["PATH"]))
    node.start()
    node.push(commit())
    wait(lambda: marker.exists() and marker.stat().st_size > 0, 12)
    pid = int(marker.read_text())
    proc = pathlib.Path(f"/proc/{pid}/stat")

    def stopped():
        try:
            return proc.read_text().rsplit(")", 1)[1].split()[0] == "Z"
        except FileNotFoundError:
            return True

    try:
        node.stop()
        wait(stopped, 4)
    finally:
        if not stopped():
            os.kill(pid, signal.SIGKILL)


def layout_cost():
    node = provision("layout-queue", start=False)
    base = commit()
    node.start()
    node.push(base)
    checkpoint(node, {"refs/heads/main": base})
    node.stop()
    node.archive.rename(node.archive.with_suffix(".offline"))
    node.start()
    client = tmp / "queue-client"
    git("init", "-q", "--bare", client)
    queue = node.bare() / "refs/gitd/shadow-pending"
    existing = 0
    for count in (0, 3000, 20000):
        for i in range(existing, count):
            path = queue / f"{1_700_000_000_000_000_000 + i}-1-1" / "heads" / "fixture"
            path.parent.mkdir(parents=True)
            path.write_text(base + "\n")
        existing = count
        pushes, fetches = [], []
        for _ in range(5):
            tip = commit(base)
            started = time.monotonic()
            node.push(tip)
            pushes.append(time.monotonic() - started)
            started = time.monotonic()
            git("fetch", "-q", "--no-tags", node.url(), "main", cwd=client)
            fetches.append(time.monotonic() - started)
            base = tip
        print(f"queue {count}: push {statistics.median(pushes):.3f}s fetch {statistics.median(fetches):.3f}s", flush=True)
    node.stop()

    node = provision("layout-checkpoint")
    base = commit()
    tips = {f"refs/heads/b-{i}": commit(base) for i in range(300)}
    git("push", "-q", node.url(), *(f"{oid}:{ref}" for ref, oid in tips.items()), cwd=src)
    checkpoint(node, tips)
    node.stop()
    bare = node.archive / "repos/project.git"

    def count():
        return len(git("for-each-ref", "refs/shadow", cwd=bare).splitlines())

    initial = count()
    off = node.archive.with_suffix(".offline")
    node.archive.rename(off)
    node.start()
    ref = "refs/heads/b-42"
    tip = commit(tips[ref])
    node.push(tip, ref)
    captured(node, ref, tip)
    node.stop()
    off.rename(node.archive)
    started = time.monotonic()
    update(node)
    print(f"300 branches: {time.monotonic() - started:.3f}s, {count() - initial} new archive refs", flush=True)
    for total in (0, 120_000):
        extras = bare / "refs/shadow/checkpoints/synthetic/tips"
        if total:
            extras.mkdir(parents=True)
            for i in range(total):
                (extras / f"{i:06d}").write_text(tip + "\n")
        samples = []
        for _ in range(3):
            started = time.monotonic()
            update(node)
            samples.append(time.monotonic() - started)
        print(f"idle with {total} extra archive pins: {statistics.median(samples):.3f}s", flush=True)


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


sections = ((tmpfs_child,) if wanted == ["tmpfs_child"] else (layout_cost,) if wanted == ["layout_cost"] else
            (basic_history, unavailable_shadow, damaged_shadow, full_shadow, interrupted_updates,
             interrupted_restore, storm, total_loss_and_peer_catchup, historical_interval,
              timeline_model, timeline_push_during_scan, damaged_archive_indexes, persistent_capture_warning,
              check_inventory_and_hashes, corrupt_checkpoint_fallback, accepts_keeper_objects,
              symlinked_repos, unreadable_ref_no_duplicates, bounded_queue_scan, checkpoint_fanout, partial_root_restore,
             clock_regression, stalled_status_and_shutdown, stalled_git_shutdown, destination_changed, cost))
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
