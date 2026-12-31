#!/usr/bin/env python3
"""`gitd land` with several branches and with a check. Usage: land.py GITD [CASE...]"""
import json, os, shutil, signal, socket, subprocess, sys, tempfile, time
from pathlib import Path

BINARY = str(Path(sys.argv[1]).resolve())
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GITD_"))}
ENV |= {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def wait(what, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out after {seconds}s")


class Rig:
    """One repository `p` whose main has `ok`, and a check that counts its runs."""

    def __init__(self, config=""):
        self.top = Path(tempfile.mkdtemp(prefix="gitd-land-"))
        self.root, self.src, self.runs = self.top / "root", self.top / "src", self.top / "runs"
        with socket.socket() as a, socket.socket() as b:
            a.bind(("127.0.0.1", 0)), b.bind(("127.0.0.1", 0))
            ports = a.getsockname()[1], b.getsockname()[1]
        self.root.mkdir()
        (self.root / "config").write_text(f"role = keeper\nnode = t\nlocal_port = {ports[0]}\ntailnet_port = {ports[1]}\n{config}")
        self.url = f"http://127.0.0.1:{ports[0]}/p"
        self.gitd("init", "p")
        self.bare = next((self.root / "repos").glob("p*"))
        self.server = subprocess.Popen([BINARY, "--root", str(self.root), "serve"], env=ENV, stdout=subprocess.PIPE, text=True)
        assert self.server.stdout.readline().startswith("serving ")
        self.src.mkdir()
        self.git("init", "-q", "-b", "main")
        self.base = self.commit("main", None, {"ok": "yes\n", ".gitignore": "cache\n", "shared": "0\n"})
        # Bad: a file `broken`, or both `half1` and `half2`.
        self.check = f"echo run >> {self.runs}; echo noise; ! test -e broken && ! {{ test -e half1 && test -e half2; }}"

    def close(self):
        self.server.terminate()
        self.server.wait(15)
        shutil.rmtree(self.top)

    def gitd(self, *args):
        done = subprocess.run([BINARY, "--root", str(self.root), *args], env=ENV, cwd=self.top, text=True, capture_output=True, timeout=120)
        assert done.returncode == 0, (args, done.stdout, done.stderr)
        return done.stdout

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], env=ENV, cwd=cwd or self.src, text=True, check=True, stdout=subprocess.PIPE).stdout.strip()

    def commit(self, branch, on, files, push=True):
        if on:
            self.git("checkout", "-q", "-B", branch, on)
        for name, text in files.items():
            (self.src / name).write_text(text)
            self.git("add", "-f", name)
        self.git("commit", "-qm", branch)
        if push:
            self.git("push", "-q", "-f", self.url, f"HEAD:refs/heads/{branch}")
        return self.git("rev-parse", "HEAD")

    def branches(self, n, bad=()):
        for i in range(n):
            self.commit(f"b{i}", self.base, {f"f{i}": "x\n"} | ({"broken": f"{i}\n"} if i in bad else {}))
        return [f"b{i}" for i in range(n)]

    def start(self, *args):
        return subprocess.Popen([BINARY, "--root", str(self.root), "land", "p", *args], env=ENV, cwd=self.top,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def end(self, process, code):
        out, err = process.communicate(timeout=120)
        assert process.returncode == code, (process.returncode, out, err)
        return json.loads(out) if out else None

    def land(self, *args, code=0):
        return self.end(self.start(*args, "--json"), code)

    def tip(self, name="main"):
        return self.git("for-each-ref", "--format=%(objectname)", f"refs/heads/{name}", cwd=self.bare)

    def files(self, name="main"):
        return set(self.git("ls-tree", "--name-only", name, cwd=self.bare).split())

    def count(self):
        return len(self.runs.read_text().split()) if self.runs.exists() else 0

    def clean(self):
        left = [p for p in (self.root / "land").rglob("*")] if (self.root / "land").exists() else []
        assert not left, left[:5]


def landed(r):
    return [x["branch"] for x in r["landed"]]


def left(r):
    return {x["branch"]: x["reason"] for x in r["left"]}


def one_check_for_all(r):
    names = r.branches(8)
    got = r.land(*names, "--check", r.check)
    assert landed(got) == names and not got["left"] and not got["error"] and got["commit"] == r.tip(), got
    assert r.count() == 1, r.count()
    assert {f"f{i}" for i in range(8)} <= r.files()
    # One merge each, in order; the first one is a fast-forward.
    subjects = r.git("log", "--first-parent", "--reverse", "--format=%s", "main", cwd=r.bare).split("\n")
    assert subjects == ["main", "b0"] + [f"Land b{i} onto main" for i in range(1, 8)], subjects
    r.git("fsck", "--strict", "--connectivity-only", cwd=r.bare)
    # Again: all of it is in, so nothing is left to test.
    assert landed(r.land(*names, "--check", r.check)) == names and r.count() == 1
    r.clean()


def finds_the_bad_one(r):
    for bad in (0, 3, 7):
        r.runs.unlink(missing_ok=True)
        r.git("push", "-q", r.url, f"{r.base}:refs/heads/to{bad}")
        names = r.branches(8, {bad})
        got = r.land(*names, "--onto", f"to{bad}", "--check", r.check, code=1)
        assert list(left(got)) == [f"b{bad}"] and "exit status 1" in left(got)[f"b{bad}"], got
        assert landed(got) == [n for n in names if n != f"b{bad}"], got
        assert "broken" not in r.files(f"to{bad}") and r.count() <= 6, (bad, r.count())
    r.clean()


def several_bad(r):
    names = r.branches(9, {0, 1, 4, 8})
    # The same file with different contents: those that conflict meet a branch that never gets in.
    got = r.land(*names, "--check", r.check, code=1)
    assert landed(got) == ["b2", "b3", "b5", "b6", "b7"], got
    assert all("the check failed" in why for why in left(got).values()) and len(left(got)) == 4, got


def only_together(r):
    r.commit("a", r.base, {"half1": "x"})
    r.commit("b", r.base, {"half2": "x"})
    r.commit("c", r.base, {"c": "x"})
    got = r.land("a", "b", "c", "--check", r.check, code=1)
    assert landed(got) == ["a", "c"] and list(left(got)) == ["b"], got
    # The reason names the main it failed on.
    assert r.git("rev-parse", "a", cwd=r.src)[:12] in left(got)["b"], got


def broken_target(r):
    r.commit("main", "main", {"broken": "x"})
    names, was = r.branches(3), r.tip()
    for name in names:
        r.commit(name, "main", {f"new-{name}": "x"})
    got = r.land(*names, "--check", r.check, code=1)
    assert "main itself does not pass" in got["error"] and not got["landed"] and r.tip() == was, got
    assert left(got) == {n: "not decided" for n in names}, got
    # One that repairs it goes in.
    r.git("checkout", "-q", "-B", "fix", "main")
    r.git("rm", "-q", "broken")
    r.git("commit", "-qm", "fix")
    r.git("push", "-q", r.url, "fix")
    assert landed(r.land("fix", *names, "--check", r.check)) == ["fix", *names]


def conflicts(r):
    r.commit("one", r.base, {"shared": "1\n"})
    r.commit("two", r.base, {"shared": "2\n"})
    r.commit("three", r.base, {"three": "3\n"})
    got = r.land("one", "two", "three", code=1)
    assert landed(got) == ["one", "three"] and "merge conflict: shared" in left(got)["two"], got
    # What conflicts only with a branch that turns out bad is not lost with it.
    r.commit("bad", "main", {"broken": "x"})
    r.commit("good", "main", {"broken2": "y"})
    r.commit("bad", "bad", {"broken2": "x"})
    got = r.land("bad", "good", "--onto", "fresh", "--create", "--check", r.check, code=1)
    assert landed(got) == ["good"] and list(left(got)) == ["bad"], got


def named_commit(r):
    tip = r.commit("a", r.base, {"a": "1"})
    r.commit("b", r.base, {"b": "1"})
    newer = r.commit("a", "a", {"a": "2"})
    got = r.land(f"a:{tip[:10]}", "b", code=1)
    assert landed(got) == ["b"] and "is at " + newer[:12] in left(got)["a"], got
    assert landed(r.land(f"a:{newer}", "b")) == ["a", "b"]
    for wrong in ("a:123", "a:" + newer + "0", "a:zzzzzzzz", "a:", "a::" + newer, "nope", "-x"):
        assert r.start(wrong).wait(20) != 0, wrong
    # Each is in one list or the other, also when it never came to merging.
    for args in (["a", "a"], ["a:1234567", "a"], ["a", "b", "--onto", "missing"], ["a", "b", "--onto", "bad..name"]):
        got = r.land(*args, code=1)
        assert got["error"] and set(left(got)) == {a.split(":")[0] for a in args[:2]} and len(got["left"]) == len(left(got)) and not got["landed"], got


def held(r):
    """A check that waits until told, and the process running it."""
    go = r.top / "go"
    names = r.branches(2)
    process = r.start(*names, "--json", "--check", f"{r.check} && while ! test -e {go}; do sleep 0.05; done")
    wait(lambda: r.count() == 1)
    return process, go


def target_moves(r):
    process, go = held(r)
    r.commit("late", r.base, {"late": "x"})
    r.gitd("land", "p", "late")  # is not held up by the check
    assert "late" in r.files()
    go.touch()
    got = r.end(process, 0)
    # Tested again with what had come in, and nothing of that is lost.
    assert landed(got) == ["b0", "b1"] and r.count() == 2 and {"late", "f0", "f1"} <= r.files(), got


def source_moves(r):
    process, go = held(r)
    asked = r.tip("b0")
    r.commit("b0", "b0", {"untested": "x"})
    r.git("push", "-q", r.url, ":b1")
    go.touch()
    got = r.end(process, 1)
    assert got["landed"] == [{"branch": "b0", "commit": asked}] and "deleted or rewritten" in left(got)["b1"], got
    assert "untested" not in r.files() and "f1" not in r.files() and "f0" in r.files()


def told_to_stop(r):
    for sig in (signal.SIGINT, signal.SIGTERM):
        was = r.tip()
        r.runs.unlink(missing_ok=True)
        process = r.start(*r.branches(2), "--json", "--check", f"echo $$ > {r.top}/pid; {r.check}; sleep 60 & sleep 60")
        wait(lambda: r.count() == 1)
        group = int((r.top / "pid").read_text())
        process.send_signal(sig)
        got = r.end(process, 1)
        assert got["error"] == "interrupted" and not got["landed"] and len(got["left"]) == 2 and r.tip() == was, got
        try:
            os.killpg(group, 0)
            raise AssertionError("the check still runs")
        except ProcessLookupError:
            pass
        r.clean()


def killed(r):
    process, go = held(r)
    process.kill()
    process.wait()
    assert any((r.root / "land").iterdir())
    go.touch()  # the check outlives it, and has our pipes
    process.communicate(timeout=20)
    assert landed(r.land("b0", "b1", "--check", r.check)) == ["b0", "b1"]
    r.clean()


def setup(r):
    log = r.top / "setups"
    (r.root / "config").open("a").write(f"setup.p = echo x >> {log}; mkdir -p cache; echo made; ! test -e no-setup\n")
    names = r.branches(4, {2})
    got = r.land(*names, "--check", f"test -d cache && test $GITD_ROOT = {r.root} && {{ {r.check}; }}", code=1)
    assert landed(got) == ["b0", "b1", "b3"], got
    assert len(log.read_text().split()) == r.count()
    r.commit("bad", "main", {"no-setup": "x"})
    got = r.land("bad", "--check", "true", code=1)
    assert "the setup failed" in left(got)["bad"], got
    # A setup that never works says nothing about the branches.
    config = r.root / "config"
    config.write_text(config.read_text().split("setup.p")[0] + "setup.p = exit 3\n")
    r.commit("c", "main", {"c": "x"})
    got = r.land("c", "--check", "true", code=1)
    assert "main itself" in got["error"] and "exit status 3" in got["error"], got
    r.clean()


def nothing_carried_over(r):
    """The check wants `cache/lib`, which it copies from `lib` when there is one."""
    base = r.commit("main", "main", {"lib": "x"})
    r.commit("a", base, {"a": "x"})
    r.commit("bad", base, {"broken": "x"})
    r.git("checkout", "-q", "-B", "rmlib", base)
    r.git("rm", "-q", "lib")
    r.git("commit", "-qm", "rmlib")
    r.git("push", "-q", r.url, "rmlib")
    r.commit("late", base, {"late": "x"})
    check = r.check + "; bad=$?; mkdir -p cache; cp lib cache/; test $bad = 0 && test -e cache/lib && ! test -e cache/stop"
    got = r.land("a", "bad", "rmlib", "late", "--check", check, code=1)
    assert landed(got) == ["a", "late"] and set(left(got)) == {"bad", "rmlib"}, got
    # Nor does what a bad one leaves make the target look bad.
    r.commit("spoils", "main", {"spoils": "x"})
    r.commit("fine", "main", {"fine": "x"})
    got = r.land("spoils", "fine", "--check", "mkdir -p cache; test -e spoils && touch cache/stop; ! test -e cache/stop", code=1)
    assert landed(got) == ["fine"] and not got["error"], got


def told_at_any_moment(r):
    """However a signal falls, the report agrees with the repository and nothing stays behind."""
    said = 0
    for i in range(60):
        name = f"s{i}"
        tip = r.commit(name, r.base, {name: "x"})
        process = r.start(name, "--json", "--check", "true") if i % 3 else r.start(name, "other", "--json")
        time.sleep(0.05 + 0.006 * i)
        process.send_signal((signal.SIGINT, signal.SIGTERM, signal.SIGHUP)[i % 3])
        out, err = process.communicate(timeout=30)
        inside = name in r.files()
        if out:
            said += 1
            assert (name in landed(json.loads(out))) == inside, (out, err, inside)
        else:
            assert not inside and process.returncode < 0, (process.returncode, err)
        r.clean()
    assert said > 20, said
    # Just after the target has moved, with a checkout that takes a while to delete.
    r.commit("last", "main", {"last": "x"})
    ref, was = r.bare / "refs/heads/main", r.tip()
    process = r.start("last", "--json", "--check", "mkdir cache && cd cache && seq 20000 | xargs touch")
    wait(lambda: ref.exists() and ref.read_text().strip() != was)
    process.send_signal(signal.SIGINT)
    assert landed(r.end(process, 0)) == ["last"]
    r.clean()


def stops_while_sync_works(r):
    """The lane belongs to a sync round, or a round has left its journal."""
    import fcntl, hashlib
    r.commit("a", r.base, {"a": "x"})
    r.land("a", "--onto", "warm", "--create")
    was = r.tip()
    key = hashlib.sha256(b"p").hexdigest()[:32]
    lanes = [p for p in (r.root / "sync-status").iterdir() if key in p.name]
    assert lanes, list((r.root / "sync-status").iterdir())
    with lanes[0].open() as lane:
        fcntl.flock(lane, fcntl.LOCK_EX)
        for args in (["a"], ["a", "--check", "true"]):
            process = r.start(*args)
            time.sleep(0.7)
            assert process.poll() is None, "did not wait: the wrong lock?"
            process.send_signal(signal.SIGTERM)
            began = time.monotonic()
            _, err = process.communicate(timeout=20)
            assert process.returncode == 1 and "interrupted" in err and time.monotonic() - began < 2 and r.tip() == was, err
        process = r.start("a", "--json")
        time.sleep(0.5)
    assert r.end(process, 0) == "main" and r.tip() != was
    r.clean()


def gone_objects(r):
    process, go = held(r)
    was = r.tip()
    r.git("gc", "-q", "--prune=now", cwd=r.bare)
    go.touch()
    got = r.end(process, 1)
    assert "are gone" in got["error"] and r.tip() == was and set(left(got)) == {"b0", "b1"}, got
    assert landed(r.land("b0", "b1", "--check", r.check)) == ["b0", "b1"]


def check_makes_a_mess(r):
    names = r.branches(4, {3})
    refs = r.git("for-each-ref", cwd=r.bare)
    mess = ("chmod 500 . ; chmod 700 .; mkdir -p cache/ro d/e; echo x > cache/ro/f; chmod 500 cache/ro; echo junk > ok; echo n > d/e/new; git init -q sub;"
            " git config core.bare true; git config core.bare false; git add -A; git -c user.name=x -c user.email=x@y commit -qm mess;"
            " git update-ref refs/heads/main HEAD; ")
    got = r.land(*names, "--check", "test $(cat ok) = yes && test ! -e d && " + mess + r.check, code=1)
    assert landed(got) == names[:3], got
    assert r.git("show", "main:ok", cwd=r.bare) == "yes" and "d" not in r.files()
    changed = set(r.git("for-each-ref", cwd=r.bare).split("\n")) ^ set(refs.split("\n"))
    assert {line.split("\t")[1] for line in changed if "refs/heads/" in line} == {"refs/heads/main"}, changed
    r.git("fsck", "--strict", cwd=r.bare)
    r.clean()


def side_by_side(r):
    names = r.branches(30)
    done = [r.start(n, "--json") for n in names]
    for process in done:
        assert r.end(process, 0) == "main"
    assert {f"f{i}" for i in range(30)} <= r.files()
    # Checked ones take turns: nobody has to test twice.
    r.runs.unlink(missing_ok=True)
    more = [r.commit(f"m{i}", r.base, {f"m{i}": "x"}) and f"m{i}" for i in range(4)]
    done = [r.start(n, "--json", "--check", "sleep 0.3; " + r.check) for n in more]
    for process in done:
        assert len(r.end(process, 0)["landed"]) == 1
    assert r.count() == 4 and set(more) <= r.files(), r.count()
    r.clean()


def incomplete(r):
    names = r.branches(3)
    # Every branch holds the same content except this one.
    r.commit("hole", r.base, {"hole": "only here\n"})
    blob = r.git("rev-parse", "hole:hole")
    r.git("repack", "-adq", cwd=r.bare)
    pack = next((r.bare / "objects/pack").glob("*.pack"))
    moved = r.top / "whole.pack"
    shutil.move(pack, moved)
    for other in (r.bare / "objects/pack").iterdir():
        other.unlink()
    subprocess.run(["git", "unpack-objects", "-q"], stdin=moved.open("rb"), cwd=r.bare, env=ENV, check=True)
    (r.bare / "objects" / blob[:2] / blob[2:]).unlink()
    got = r.land(names[0], "hole", *names[1:], "--check", r.check, code=1)
    assert landed(got) == names and "incomplete history" in left(got)["hole"], got


def plain(r):
    r.commit("a", r.base, {"a": "x"})
    assert r.gitd("land", "p", "a", "--onto", "new/one", "--create") == "landed a onto new/one\n"
    assert r.land("a") == "main"
    process = r.start("nope")
    out, err = process.communicate()
    assert process.returncode == 1 and err == "gitd: branch nope is missing on the keeper; push it first\n" and not out, err
    process = r.start("nope", "--json")
    assert process.communicate()[0] == ""
    for args in ([], ["a", "--create"], ["a", "--check"], ["a", "--unknown"],
                 ["a", "--check", ""], ["a", "--check", " \n"], ["a", "--onto", ""], ["a", "--onto", "", "--check", "true"]):
        assert r.start(*args).wait(20) == 2, args


CASES = [one_check_for_all, finds_the_bad_one, several_bad, only_together, broken_target, conflicts, named_commit,
         target_moves, source_moves, told_to_stop, killed, setup, nothing_carried_over, told_at_any_moment, stops_while_sync_works, gone_objects, check_makes_a_mess, side_by_side, incomplete, plain]
failed = 0
for case in CASES:
    if len(sys.argv) > 2 and case.__name__ not in sys.argv[2:]:
        continue
    rig = Rig()
    try:
        case(rig)
        print("ok", case.__name__, flush=True)
    except Exception as e:
        failed += 1
        import traceback
        traceback.print_exc()
        print("FAILED", case.__name__, flush=True)
    finally:
        rig.close()
print(f"{failed} failed" if failed else "all passed")
sys.exit(failed != 0)
