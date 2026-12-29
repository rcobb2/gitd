"""Black-box checks of `gitd publish` against local bare repositories standing in for a remote.

usage: python3 -I tests/publish.py GITD_BINARY [TEST_NAME ...]

Nothing here leaves this machine: remotes are file:// repositories, a loopback HTTP stub and a fake ssh.
"""
import http.client, http.server, json, os, pathlib, pty, random, select, shutil, signal, socket, stat, subprocess, sys, tempfile, threading, time

GITD = os.path.abspath(sys.argv[1]); ONLY = sys.argv[2:]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="gitd-publish-"))
ENV = {"PATH": os.environ["PATH"], "HOME": str(TMP), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
       **{f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}}
# Assembled so that this file does not itself look like it holds keys.
KEY = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH " + "PRIVATE KEY-----\n"
TOKEN = "ghp_" + "a1B2" * 9
passed = 0
signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))

def run(*a, cwd=TMP, code=0, env=None, inp=None, timeout=300):
    r = subprocess.run([str(x) for x in a], cwd=cwd, env={**ENV, **(env or {})}, input=inp, capture_output=True, timeout=timeout)
    r.out, r.err = r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")
    r.all = r.out + r.err
    if code is not None and r.returncode != code: raise AssertionError(f"{a} -> {r.returncode}, wanted {code}\n{r.all[-3000:]}")
    return r

def git(*a, **k): return run("git", *a, **k).out.strip()

class Keeper:
    """A gitd root with one repository, a work clone that pushes into it, and a bare remote."""
    count = 0
    def __init__(self, *extra, remote=None, url=None, options=(), seed=True):
        Keeper.count += 1
        self.dir = TMP / f"k{Keeper.count}"; self.root = self.dir / "root"; self.root.mkdir(parents=True)
        self.remote = remote or self.dir / "remote.git"
        if not remote: git("init", "-q", "--bare", "-b", "main", self.remote)
        self.url = url or f"file://{self.remote}"
        self.config(*options)
        self.gitd("init", "x", raw=True)
        self.bare = self.root / "repos/x.git"
        self.work = self.dir / "work"
        git("init", "-q", "-b", "main", self.work); git("remote", "add", "origin", self.bare, cwd=self.work)
        if seed:
            if remote:
                git("pull", "-q", remote, "main", cwd=self.work); git("push", "-q", "origin", "main", cwd=self.work)
            else:
                self.commit("a", "one\n"); self.push()
    def config(self, *options, url=None):
        lines = [f"remote.x = {url or self.url}", *[f"remote.x.{o}" for o in options]]
        (self.root / "config").write_text("\n".join(lines) + "\n")
    def gitd(self, *a, raw=False, **k):
        return run(GITD, *a, "--root", self.root, **k)
    def publish(self, *a, **k): return self.gitd("publish", "x", *a, **k)
    def fetch(self, **k): return self.gitd("publish", "fetch", "x", **k)
    def commit(self, name, text, msg=None, work=None):
        w = work or self.work; p = w / name; p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text) if isinstance(text, bytes) else p.write_text(text)
        git("add", "-A", "-f", cwd=w); git("commit", "-qm", msg or f"edit {name}", cwd=w); return git("rev-parse", "HEAD", cwd=w)
    def push(self, *refs): git("push", "-q", "-f", "origin", *(refs or ["HEAD:main"]), cwd=self.work)
    def ref(self, name, where=None):
        return run("git", "rev-parse", "-q", "--verify", name, cwd=where or self.bare, code=None).out.strip()
    def on_remote(self, name): return self.ref(name, self.remote)
    def remote_refs(self): return git("for-each-ref", cwd=self.remote)
    def other(self):
        """A second person's clone of the remote."""
        d = self.dir / f"other{time.monotonic_ns()}"; git("clone", "-q", self.remote, d); return d

def script(name, body):
    p = TMP / name; p.write_text("#!/bin/sh\n" + body); p.chmod(p.stat().st_mode | stat.S_IXUSR); return p

def config_is_checked():
    k = Keeper()
    bad = ["https://user:pw@example.invalid/r.git", "https://" + TOKEN + "@example.invalid/r.git", "https://user@example.invalid/r",
           "https://example.invalid/r?token=abc", "ext::sh -c id", "ext::sh", "transport::addr", "fd::3", "git://example.invalid/r",
           "http://example.invalid/r", "http://127.0.0.1.example.invalid/r", "http://127.0.0.1@example.invalid/r",
           "ssh://u:pw@example.invalid/r", "ssh://-oProxyCommand=x/r", "-oProxyCommand=x:r", "user:pw@example.invalid:r",
           "host:-r", "/plain/path", "file://otherhost/r", "https://exa%2dmple.invalid/r"]
    for url in bad:
        k.config(url=url)
        r = k.gitd("publish", "status", code=1); assert "config line 1:" in r.err, (url, r.all)
        assert TOKEN not in r.all and ":pw@" not in r.all, r.all
    for url in ["https://example.invalid/o/r.git", "ssh://git@example.invalid:22/o/r", "git@example.invalid:o/r.git",
                "http://127.0.0.1:1/r", "http://[::1]:1/r", "file:///nowhere/r.git", "host.invalid:r"]:
        k.config(url=url); k.gitd("publish", "status", "x")
    for option, line in [("follow = maybe", 2), ("name = a/b", 2), ("branches = a..b", 2), ("fetch_seconds = -1", 2), ("colour = red", None)]:
        k.config(option)
        r = k.gitd("publish", "status", code=1); assert line is None or f"config line {line}:" in r.err, r.all
    (k.root / "config").write_text("remote.x.follow = remote\n"); assert "config line 1:" in k.gitd("publish", "status", code=1).err
    (k.root / "config").write_text(f"remote.x = {k.url}\nremote.x = {k.url}\n"); assert "config line 2:" in k.gitd("publish", "status", code=1).err
    k.config(); assert "no remote for y" in k.gitd("publish", "y", "main", code=1).err
    k.gitd("publish", code=2); k.gitd("publish", "x", code=2); k.gitd("publish", "help"); k.publish("main", "--force", code=2)

def first_publish_needs_yes():
    k = Keeper()
    r = k.publish("main", code=1); assert "--yes" in r.err and "edit a" in r.out, r.all
    assert k.remote_refs() == ""
    r = k.publish("main", "--dry-run"); assert "dry run" in r.out and k.remote_refs() == "", r.all
    r = k.publish("main", "--yes", "--json"); d = json.loads(r.out)
    assert d["pushed"] and d["refs"][0]["status"] == "new" and d["commit_count"] == 1 and d["commits"][0]["subject"] == "edit a", d
    assert k.on_remote("main") == k.ref("main")
    assert "up-to-date" in k.publish("main").out
    k.commit("a", "two\n"); k.push()
    r = k.publish("refs/heads/main"); assert "published" in r.out, r.all
    assert k.on_remote("main") == k.ref("main")
    r = k.publish("main", "--json"); d = json.loads(r.out); assert not d["pushed"] and d["error"] == "", d
    r = k.publish("nope", "--json", code=1); assert "no branch or tag" in json.loads(r.out)["error"], r.all

def confirmation_at_a_terminal():
    k = Keeper()
    def at_tty(answer):
        master, slave = pty.openpty()
        p = subprocess.Popen([GITD, "publish", "x", "main", "--root", str(k.root)], env=ENV, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave); seen = b""; sent = False; end = time.time() + 60
        while time.time() < end:
            if select.select([master], [], [], .2)[0]:
                try: chunk = os.read(master, 4096)
                except OSError: break
                if not chunk: break
                seen += chunk
                if not sent and b"[y/N]" in seen: os.write(master, answer); sent = True
            elif p.poll() is not None: break
        code = p.wait(30); os.close(master); assert sent, seen; return code
    assert at_tty(b"n\n") == 1 and k.remote_refs() == ""
    assert at_tty(b"\n") == 1 and k.remote_refs() == ""
    assert at_tty(b"y\n") == 0 and k.on_remote("main") == k.ref("main")

def policy_and_names():
    k = Keeper(options=["branches = main,release/*,odd*,+x,-dash,ü*"])
    names = ["release/1.2", "release/a/b", "odd@{x", "odd;$(id)", "odd'q\"", "+x", "ü/né", "odd#1", "odd%2e"]
    made = []
    for n in names + ["agent/m/w/t", "conflict/o/main", "feature"]:
        if run("git", "update-ref", f"refs/heads/{n}", "refs/heads/main", cwd=k.bare, code=None).returncode == 0: made.append(n)
    git("update-ref", "refs/gitd/kept/1/x", "main", cwd=k.bare)
    good = [n for n in names if n in made and "@{" not in n]
    k.publish(*good, "--yes")
    for n in good: assert k.on_remote(f"refs/heads/{n}") == k.ref("main"), n
    git("update-ref", "refs/heads/-dash", "main", cwd=k.bare)
    run(GITD, "publish", "x", "--yes", "--root", k.root, "--", "-dash"); assert k.on_remote("refs/heads/-dash")
    before = k.remote_refs()
    for n, why in [("agent/m/w/t", "never published"), ("refs/heads/agent/m/w/t", "never published"), ("conflict/o/main", "never published"),
                   ("refs/gitd/kept/1/x", "only branches and tags"), ("feature", "may not be published"), ("HEAD", "no branch or tag"),
                   ("main:main", "no branch or tag"), ("refs/heads/*", "")]:
        r = k.publish(n, "--yes", code=1); assert why in r.err, (n, r.all)
    r = k.publish("main", "agent/m/w/t", "--yes", code=1)
    assert k.remote_refs() == before, "a refused publish sent something"
    k.config("branches = *")
    assert "never published" in k.publish("agent/m/w/t", "--yes", code=1).err
    git("tag", "release/1.2", "main", cwd=k.bare)
    assert "both a branch and a tag" in k.publish("release/1.2", code=1).err

def many_commits_need_yes():
    k = Keeper(); k.publish("main", "--yes")
    for i in range(50): k.commit("n", f"{i}\n")
    k.push(); k.publish("main")
    for i in range(51): k.commit("n", f"x{i}\n")
    k.push(); old = k.on_remote("main")
    r = k.publish("main", code=1); assert "51 commit(s)" in r.out and "... and 1 more" in r.out and "--yes" in r.err, r.all
    assert k.on_remote("main") == old
    k.publish("main", "--yes"); assert k.on_remote("main") == k.ref("main")

def tags():
    k = Keeper(); k.publish("main", "--yes")
    (TMP / ".gitconfig").write_text("[push]\n\tfollowTags = true\n")
    try:
        git("tag", "-am", "v1", "v1", cwd=k.work); git("tag", "-am", "keep", "private", cwd=k.work); k.commit("t", "t\n"); k.push("HEAD:main", "refs/tags/v1", "refs/tags/private")
        k.publish("main"); assert not k.on_remote("refs/tags/v1") and not k.on_remote("refs/tags/private"), "tags followed a branch"
        assert "--yes" in k.publish("v1", code=1).err
        k.publish("v1", "--yes"); assert k.on_remote("refs/tags/v1") == k.ref("refs/tags/v1") and not k.on_remote("refs/tags/private")
    finally: (TMP / ".gitconfig").unlink()
    git("tag", "-f", "v1", "main", cwd=k.bare)
    r = k.publish("v1", "--yes", code=1); assert "never moved" in r.err, r.all
    assert k.on_remote("refs/tags/v1") != k.ref("refs/tags/v1")
    o = k.other(); git("tag", "-am", "r", "remote-tag", cwd=o); git("push", "-q", "origin", "remote-tag", cwd=o)
    r = k.fetch(); assert "imported tag remote-tag" in r.out and "tag v1 differs" in r.out, r.all
    assert k.ref("refs/tags/remote-tag") == k.on_remote("refs/tags/remote-tag") and k.ref("refs/tags/v1") == k.ref("main")
    git("tag", "blobtag", git("rev-parse", "main:a", cwd=k.bare), cwd=k.bare)
    assert "does not point at a commit" in k.publish("blobtag", "--yes", code=1).err

def secrets_are_refused():
    def case(setup, path, want=("secret",)):
        k = Keeper(); k.publish("main", "--yes"); setup(k); k.push(); old = k.on_remote("main")
        r = k.publish("main", "--yes", "--json", code=1); d = json.loads(r.out)
        assert k.on_remote("main") == old, "a secret was sent"
        found = [f for f in d["problems"] if f["path"] == path]
        assert found and found[0]["kind"] in want and found[0]["commit"][:12] in d["error"] and path in d["error"], (path, d)
        assert TOKEN not in r.all
        assert k.publish("main", "--yes", "--dry-run", code=1).returncode == 1
        r = k.publish("main", "--yes", "--allow-secrets"); assert "warning" in r.out and k.on_remote("main") == k.ref("main"), r.all
    case(lambda k: k.commit("deploy/key", KEY), "deploy/key")
    case(lambda k: k.commit("cfg.py", f"T = '{TOKEN}'\n"), "cfg.py")
    case(lambda k: k.commit("bin.dat", b"\0\1\2" + KEY.encode()), "bin.dat")
    case(lambda k: k.commit(".env", "A=1\n"), ".env")
    case(lambda k: k.commit("sub dir/id_ed25519", "x\n"), "sub dir/id_ed25519")
    def removed(k):
        k.commit("oops", KEY); (k.work / "oops").unlink(); k.commit("other", "y\n")
    case(removed, "oops")
    def merged(k):
        git("checkout", "-qb", "side", cwd=k.work); k.commit("s", "s\n"); git("checkout", "-q", "main", cwd=k.work); k.commit("m", "m\n")
        git("merge", "-q", "--no-commit", "side", cwd=k.work); k.commit("evil", KEY, msg="merge side")
    case(merged, "evil")
    case(lambda k: k.commit("ok", "fine\n", msg="notes\n\n" + KEY), "(commit message)")
    def replaced(k):
        bad = k.commit("hidden", KEY); git("checkout", "-q", "--detach", "HEAD~1", cwd=k.work); good = k.commit("hidden", "clean\n")
        git("checkout", "-q", "main", cwd=k.work); k.push("HEAD:main", "HEAD:refs/heads/x")
        git("fetch", "-q", "origin", cwd=k.work); git("push", "-q", "-f", "origin", f"{good}:refs/replace/{bad}", cwd=k.work)
    case(replaced, "hidden")
    # What the remote already holds, and ordinary files about secrets, do not block.
    k = Keeper(); k.commit("key", KEY); k.commit(".env.example", "A=\n"); k.commit("cert.pem", "-----BEGIN CERTIFICATE-----\n"); k.push()
    git("push", "-q", k.remote, "main", cwd=k.work); k.commit("doc", "use a PRIVATE KEY\n"); k.push()
    k.publish("main"); assert k.on_remote("main") == k.ref("main")

def tokens_in_messages():
    k = Keeper(); k.publish("main", "--yes"); old = k.on_remote("main")
    k.commit("n", "n\n", msg=f"fix\n\ncurl -H 'token {TOKEN}'"); k.push(); git("tag", "-am", f"key {TOKEN}", "v9", "main~1", cwd=k.bare)
    for name, where in (("main", "(commit message)"), ("v9", "(tag message)")):
        r = k.publish(name, "--yes", code=1); assert where in r.err and TOKEN not in r.all, (name, r.all)
    assert k.on_remote("main") == old and not k.on_remote("refs/tags/v9")
    git("reset", "-q", "--hard", "HEAD~1", cwd=k.work); k.commit("m", "m\n", msg="rotate the ghp_ tokens and AKIA keys"); k.push(); k.publish("main", "--yes")

def large_files():
    k = Keeper(); k.publish("main", "--yes")
    k.commit("warn.bin", b"\0" * (50 * 1024 * 1024 + 1)); k.commit("edge.bin", b"\1" * (50 * 1024 * 1024)); k.push()
    r = k.publish("main"); assert "warn.bin: over 50 MB" in r.out and "edge.bin" not in r.out.split("warning", 1)[1], r.all
    k.commit("huge.bin", b"\0" * (100 * 1024 * 1024 + 1)); (k.work / "huge.bin").unlink(); k.commit("z", "z\n"); k.push(); old = k.on_remote("main")
    r = k.publish("main", "--yes", "--allow-secrets", code=1); assert "huge.bin" in r.err and "100 MB" in r.err and k.on_remote("main") == old, r.all

def fetch_and_diverge():
    k = Keeper(options=["branches = main,release/*"]); k.publish("main", "--yes")
    o = k.other(); theirs = k.commit("r", "remote\n", work=o); git("push", "-q", "origin", "HEAD:main", "HEAD:release/1", "HEAD:private", "HEAD:agent/a/b/c", "HEAD:conflict/z/main", cwd=o)
    damaged = k.bare / "refs/gitd/kept/1900000000" / ("3" * 40)
    damaged.parent.mkdir(parents=True, exist_ok=True)
    damaged.write_text("3" * 40 + "\n")
    r = k.fetch(); assert "fast-forwarded main" in r.out and "imported release/1" in r.out, r.all
    assert damaged.read_text().strip() == "3" * 40
    damaged.unlink()
    assert k.ref("main") == theirs and k.ref("release/1") == theirs and not k.ref("private") and not k.ref("agent/a/b/c") and not k.ref("conflict/z/main")
    assert "up to date" in k.fetch().out
    git("pull", "-q", "origin", "main", cwd=k.work); ours = k.commit("l", "local\n"); k.push()
    k.fetch(); assert k.ref("main") == ours and not k.ref("conflict/origin/main"), "an ahead keeper must not move"
    theirs = k.commit("r2", "remote2\n", work=o); git("push", "-q", "origin", "HEAD:main", cwd=o)
    r = k.publish("main", "--yes", code=1)
    assert "diverged" in r.err and "gitd publish fetch x" in r.err and "git merge origin/conflict/origin/main" in r.err, r.all
    assert k.on_remote("main") == theirs
    k.fetch(); assert k.ref("main") == ours and k.ref("conflict/origin/main") == theirs
    s = json.loads(k.gitd("publish", "status", "x", "--json").out)[0]
    main = [b for b in s["branches"] if b["name"] == "main"][0]
    assert main["state"] == "diverged" and main["ahead"] == 1 and main["behind"] == 1 and s["last_fetch"] > 0 and s["error"] == "", s
    theirs = k.commit("r3", "remote3\n", work=o); git("push", "-q", "origin", "HEAD:main", cwd=o)
    k.fetch(); assert k.ref("conflict/origin/main") == theirs
    git("fetch", "-q", "origin", cwd=k.work); git("merge", "-q", "-m", "m", "origin/conflict/origin/main", cwd=k.work); k.push()
    k.publish("main"); assert k.on_remote("main") == k.ref("main") and not k.ref("conflict/origin/main")
    # Behind: nothing to send. A branch deleted on the remote stays on the keeper.
    theirs = k.commit("r4", "4\n", work=k.other()); git("push", "-q", "origin", "HEAD:main", cwd=next(k.dir.glob("other*")), code=None)
    o2 = k.other(); theirs = k.commit("r5", "5\n", work=o2); git("push", "-q", "origin", "HEAD:main", cwd=o2); git("push", "-q", "origin", ":release/1", cwd=o2)
    r = k.publish("main", code=1); assert "nothing to send" in r.err, r.all
    k.fetch(); assert k.ref("main") == theirs and k.ref("release/1")
    assert "release/1: gone on remote" in k.gitd("publish", "status").out
    # A git killed mid-update leaves a lock in the tracking refs.
    (k.bare / "refs/gitd/remote/origin/heads/main.lock").write_text(""); o3 = k.other(); theirs = k.commit("r6", "6\n", work=o3); git("push", "-q", "origin", "HEAD:main", cwd=o3)
    k.fetch(); assert k.ref("main") == theirs
    git("fsck", "--strict", cwd=k.bare)

def squash(k, pr="pr/1"):
    """What a host does with "squash and merge": one new commit on main, the branch deleted."""
    o = k.other(); git("merge", "-q", "--squash", f"origin/{pr}", cwd=o); git("commit", "-qm", "squashed (#1)", cwd=o)
    git("push", "-q", "origin", "HEAD:main", f":{pr}", cwd=o); return git("rev-parse", "HEAD", cwd=o)

def squash_merge(follow, unsent=False):
    k = Keeper(options=["branches = main,pr/*", f"follow = {follow}"]); k.publish("main", "--yes")
    k.commit("f1", "1\n"); tip = k.commit("f2", "2\n"); k.push(); k.push("HEAD:pr/1"); k.publish("pr/1", "--yes")
    if unsent: tip = k.commit("f3", "3\n"); k.push()
    squashed = squash(k)
    r = k.fetch()
    return k, tip, squashed, r

def squash_follow_keeper():
    k, tip, squashed, r = squash_merge("keeper")
    assert k.ref("main") == tip and k.ref("conflict/origin/main") == squashed, r.all

def squash_follow_remote():
    k, tip, squashed, r = squash_merge("remote")
    assert k.ref("main") == squashed and not k.ref("conflict/origin/main") and "old tip" in r.out, r.all
    assert tip in git("for-each-ref", "--format=%(objectname)", "refs/gitd/kept", cwd=k.bare)
    # A second round, with the earlier sent records still there.
    git("fetch", "-q", "origin", cwd=k.work); git("reset", "-q", "--hard", "origin/main", cwd=k.work)
    k.commit("g", "g\n"); k.push(); k.push("HEAD:pr/2"); k.publish("pr/2", "--yes"); squashed = squash(k, "pr/2"); k.fetch()
    assert k.ref("main") == squashed

def squash_follow_remote_keeps_unsent_work():
    k, tip, squashed, r = squash_merge("remote", unsent=True)
    assert k.ref("main") == tip and k.ref("conflict/origin/main") == squashed, r.all

def rejected_by_the_remote():
    k = Keeper(options=["branches = main,b"]); k.publish("main", "--yes")
    hook = k.remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\necho 'policy says no; see https://bob:hunter2@example.invalid/p?key=zzz and " + TOKEN + "'\nprintf '\\033[31mred\\n'\nexit 1\n"); hook.chmod(0o755)
    k.commit("h", "h\n"); k.push("HEAD:main", "HEAD:b"); old = k.on_remote("main")
    r = k.publish("main", "b", "--yes", code=1)
    assert "rejected the push" in r.err and "hook declined" in r.err and "policy says no" in r.err, r.all
    assert "hunter2" not in r.all and TOKEN not in r.all and "key=zzz" not in r.all and "\x1b" not in r.all, repr(r.all)
    assert k.on_remote("main") == old and not k.on_remote("b")
    assert not git("for-each-ref", f"--contains={k.ref('main')}", "refs/gitd/sent", cwd=k.bare), "a rejected push was recorded as sent"
    hook.unlink(); k.publish("main", "b", "--yes"); assert k.on_remote("b") == k.ref("main")

def remote_without_atomic():
    k = Keeper(options=["branches = main,b"]); git("config", "receive.advertiseAtomic", "false", cwd=k.remote)
    k.push("HEAD:main", "HEAD:b")
    r = k.publish("main", "b", "--yes"); assert "atomically" in r.out and k.on_remote("b") == k.ref("main"), r.all
    # One ref refused, the other accepted: both are reported, and only the accepted one is recorded.
    hook = k.remote / "hooks/update"; hook.write_text("#!/bin/sh\ntest $1 != refs/heads/b\n"); hook.chmod(0o755)
    old = k.on_remote("b"); new = k.commit("p", "p\n"); k.push("HEAD:main", "HEAD:b")
    r = k.publish("main", "b", code=1); assert "refs/heads/main was published" in r.out and "refs/heads/b" in r.err, r.all
    assert k.on_remote("main") == new and k.on_remote("b") == old and k.ref("refs/gitd/remote/origin/heads/main") == new
    assert k.ref(f"refs/gitd/sent/origin/{new}") == new

def two_keepers_race():
    first = Keeper(); first.publish("main", "--yes")
    second = Keeper(remote=first.remote)
    # Both pass their checks before either update lands.
    hook = first.remote / "hooks/pre-receive"; hook.write_text("#!/bin/sh\nsleep 2\n"); hook.chmod(0o755)
    tips = []
    for i, k in enumerate((first, second)): tips.append(k.commit(f"race{i}", "x\n")); k.push()
    ps = [subprocess.Popen([GITD, "publish", "x", "main", "--root", str(k.root)], env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for k in (first, second)]
    outs = [p.communicate(timeout=120) for p in ps]; codes = [p.returncode for p in ps]
    assert sorted(codes) == [0, 1], (codes, outs)
    loser = codes.index(1); k = (first, second)[loser]
    assert b"run the same publish again" in outs[loser][1], outs[loser]
    assert first.on_remote("main") == tips[1 - loser] and k.ref("main") == tips[loser], "lost a commit"
    assert "diverged" in k.publish("main", code=1).err
    git("fsck", cwd=first.remote)
    # On one keeper, a second publish or fetch is told to come back.
    k = (first, second)[1 - loser]; k.commit("again", "y\n"); k.push()
    p = subprocess.Popen([GITD, "publish", "x", "main", "--root", str(k.root)], env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    time.sleep(1.2); r = k.fetch(code=1); assert "try again" in r.err, r.all
    assert p.wait(60) == 0

class Stub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path.startswith("/hang"): time.sleep(40); return
        self.send_response(401); self.send_header("WWW-Authenticate", 'Basic realm="x"'); self.send_header("Content-Length", "0"); self.end_headers()

def serve_stub():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub); s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start(); return s

def no_prompts():
    s = serve_stub(); asker = script("askpass", f"touch {TMP}/asked\nsleep 60\n")
    (TMP / ".gitconfig").write_text(f"[core]\n\taskPass = {asker}\n")
    try:
        k = Keeper(url=f"http://127.0.0.1:{s.server_port}/r.git")
        for args in (("publish", "fetch", "x"), ("publish", "x", "main", "--yes"), ("publish", "import", k.url, "imported")):
            t = time.time()
            r = k.gitd(*args, code=1, env={"GIT_ASKPASS": str(asker), "SSH_ASKPASS": str(asker)}, timeout=30)
            assert time.time() - t < 15 and "never prompts" in r.err, (time.time() - t, r.all)
        assert not (TMP / "asked").exists(), "an askpass program was run"
        assert not (k.root / "repos/imported.git").exists(), "a failed import left a repository"
        st = json.loads(k.gitd("publish", "status", "x", "--json").out)[0]
        assert st["failures"] == 1 and "never prompts" in st["error"], st
    finally: (TMP / ".gitconfig").unlink(); s.shutdown()

def gone(pid):
    try: return open(f"/proc/{pid}/stat").read().split()[2] == "Z"
    except FileNotFoundError: return True

def hanging_remote():
    s = serve_stub()
    ssh = script("fake-ssh", f"echo \"$@\" > {TMP}/ssh-args\necho $$ > {TMP}/ssh-pid\nexec sleep 60\n")
    for url, env in [("ssh://git@example.invalid/r.git", {"GIT_SSH_COMMAND": str(ssh)}), (f"http://127.0.0.1:{s.server_port}/hang/r.git", {})]:
        k = Keeper(url=url); t = time.time()
        r = k.fetch(code=1, env={**env, "GITD_NET_TIMEOUT": "3"}, timeout=40)
        assert time.time() - t < 15 and "did not answer in time" in r.err, (time.time() - t, r.all)
    args = (TMP / "ssh-args").read_text()
    assert "BatchMode=yes" in args and "ConnectTimeout" in args, args
    time.sleep(.3); assert gone((TMP / "ssh-pid").read_text().strip()), "ssh outlived the timeout"
    s.shutdown()

def import_from_remote():
    k = Keeper(); src = k.other()
    k.commit("a", "1\n", work=src); git("tag", "-am", "v", "v1", cwd=src); git("branch", "extra", cwd=src); git("branch", "agent/a/b/c", cwd=src)
    git("checkout", "-qb", "trunk", cwd=src); k.commit("t", "t\n", work=src)
    git("push", "-q", "origin", "main", "trunk", "extra", "agent/a/b/c", "v1", cwd=src); git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=k.remote)
    r = k.gitd("publish", "import", k.url, "copy", "--json"); d = json.loads(r.out)
    assert d == {"repo": "copy", "branches": 3, "tags": 1, "config": f"remote.copy = {k.url}"}, d
    copy = k.root / "repos/copy.git"
    assert git("symbolic-ref", "HEAD", cwd=copy) == "refs/heads/trunk"
    refs = git("for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags", cwd=copy).split()
    assert refs == ["refs/heads/extra", "refs/heads/main", "refs/heads/trunk", "refs/tags/v1"], refs
    git("fsck", "--strict", cwd=copy)
    assert "already exists" in k.gitd("publish", "import", k.url, "copy", code=1).err
    r = k.gitd("publish", "import", k.url); assert "into remote" in r.out, r.all
    k.gitd("publish", "import", "file:///nonexistent/q.git", code=1); assert not (k.root / "repos/q.git").exists()
    k.gitd("publish", "import", "ext::sh", code=1); k.gitd("publish", "import", "https://u:p@example.invalid/z", code=1)
    assert not (k.root / "repos/z.git").exists()

def follow_learns_the_default_branch():
    """`gitd init` and a `remote.` line, then the first fetch: HEAD is the remote's."""
    k = Keeper(); src = k.other(); k.commit("a", "1\n", work=src); git("checkout", "-qb", "dev/ui", cwd=src); k.commit("t", "t\n", work=src)
    git("push", "-q", "origin", "main", "dev/ui", cwd=src); git("symbolic-ref", "HEAD", "refs/heads/dev/ui", cwd=k.remote)
    k.gitd("init", "f"); (k.root / "config").write_text((k.root / "config").read_text() + f"remote.f = {k.url}\nremote.f.branches = dev/ui\n")
    k.gitd("publish", "fetch", "f"); assert git("symbolic-ref", "HEAD", cwd=k.root / "repos/f.git") == "refs/heads/dev/ui"

def states(k):
    return {b["name"]: b["state"] for b in json.loads(k.gitd("publish", "status", "x", "--json").out)[0]["branches"]}
def kept(k): return git("for-each-ref", "--format=%(objectname)", "refs/gitd/kept", cwd=k.bare)

def with_branches(follow, *names, extra="x/*"):
    """A keeper and remote that both hold these branches, each with a commit of its own, seen by a fetch."""
    k = Keeper(options=[f"branches = main,{extra}", f"follow = {follow}"]); k.publish("main", "--yes")
    tips = {}
    for i, n in enumerate(names):
        git("checkout", "-qB", "t", "main", cwd=k.work); tips[n] = k.commit(f"b{i}", "b\n"); k.push(f"HEAD:{n}"); k.publish(n, "--yes")
    git("checkout", "-q", "main", cwd=k.work); k.fetch()
    return k, tips
def delete_there(k, *names): git("push", "-q", k.url, *[f":{n}" for n in names], cwd=k.work)

def deleted_on_remote():
    k, tips = with_branches("remote", "x/a", "x/own", "x/back")
    git("checkout", "-qB", "t", tips["x/own"], cwd=k.work); own = k.commit("more", "m\n"); k.push("HEAD:x/own")
    delete_there(k, "x/a", "x/own", "x/back")
    r = k.fetch(); assert "deleted x/a" in r.out and not k.ref("x/a") and tips["x/a"] in kept(k), r.all
    assert k.ref("x/own") == own and states(k)["x/own"] == "gone on remote" and "x/a" not in states(k), states(k)
    k.fetch(); assert k.ref("x/own") == own and states(k)["x/own"] == "gone on remote", "forgotten after a second fetch"
    # Restored by hand, it stays.
    git("update-ref", "refs/heads/x/a", tips["x/a"], cwd=k.bare); k.fetch(); assert k.ref("x/a") == tips["x/a"] and states(k)["x/a"] == "not on remote"
    # A name can turn into a directory of names.
    git("push", "-q", k.url, f"{tips['x/a']}:refs/heads/x/dir", cwd=k.work); k.fetch()
    delete_there(k, "x/dir"); git("push", "-q", k.url, f"{tips['x/a']}:refs/heads/x/dir/in", cwd=k.work)
    r = k.fetch(); assert not k.ref("refs/heads/x/dir") and k.ref("x/dir/in"), r.all

def deleted_on_remote_is_careful():
    k, tips = with_branches("remote", "x/a", "other", extra="x/*,other")
    git("symbolic-ref", "HEAD", "refs/heads/x/a", cwd=k.bare); k.config("branches = main,x/*", "follow = remote")
    delete_there(k, "x/a", "other")
    k.fetch(); assert k.ref("x/a") and k.ref("other"), "the default branch or an unlisted one was deleted"
    git("symbolic-ref", "HEAD", "refs/heads/main", cwd=k.bare)
    # A remote that fails, or lists nothing, deletes nothing.
    k.config("branches = *", "follow = remote"); away = k.dir / "away"; k.remote.rename(away); k.fetch(code=1); assert k.ref("x/a") and k.ref("other"); away.rename(k.remote)
    saved = git("for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", cwd=k.remote).split("\n")
    for line in saved: git("update-ref", "-d", line.split()[1], cwd=k.remote)
    k.fetch(); assert k.ref("x/a") and k.ref("other") and k.ref("main") and states(k)["x/a"] == "gone on remote", states(k)
    for line in saved: git("update-ref", *reversed(line.split()), cwd=k.remote)
    # Now the remote is sound again; a publish does not send the deleted branch back.
    r = k.publish("x/a", "--yes", code=1); assert "was deleted on origin" in r.err and not k.on_remote("x/a"), r.all
    k.fetch(); assert not k.ref("x/a") and not k.ref("other") and k.ref("main")

def remote_moved_to_another_repo():
    """Pointing at the wrong repository must not look as if every branch had been deleted there."""
    k, tips = with_branches("remote", "x/a", "x/b"); wrong = k.dir / "wrong.git"; git("clone", "-q", "--bare", "--single-branch", "-b", "main", k.remote, wrong)
    opts = ("branches = main,x/*", "follow = remote")
    k.config(*opts, url=f"file://{wrong}"); k.fetch(); k.fetch(); assert k.ref("x/a") == tips["x/a"] and k.ref("x/b") == tips["x/b"], "deleted by a change of address"
    # Back at the right one, deletions count again from the next fetch that sees the branch.
    k.config(*opts); k.fetch(); delete_there(k, "x/a"); k.fetch(); assert not k.ref("x/a") and k.ref("x/b")

def deleted_on_remote_conflicts():
    k, tips = with_branches("remote", "x/merged", "x/open")
    theirs = {}
    for n in ("x/merged", "x/open"):
        o = k.other(); git("checkout", "-q", n, cwd=o); theirs[n] = k.commit("theirs-" + n[2:], "t\n", work=o); git("push", "-q", "origin", n, cwd=o)
        git("checkout", "-qB", "t", tips[n], cwd=k.work); k.commit("ours-" + n[2:], "o\n"); k.push(f"HEAD:{n}")
    k.fetch(); assert k.ref("conflict/origin/x/merged") == theirs["x/merged"] and k.ref("conflict/origin/x/open") == theirs["x/open"]
    git("update-ref", "refs/heads/main", theirs["x/merged"], cwd=k.bare)
    delete_there(k, "x/merged", "x/open"); k.fetch()
    assert not k.ref("conflict/origin/x/merged") and k.ref("conflict/origin/x/open") == theirs["x/open"] and k.ref("x/open") and k.ref("x/merged")

def deleted_on_remote_keeper_mode():
    k, tips = with_branches("keeper", "x/a")
    delete_there(k, "x/a"); k.fetch(); assert k.ref("x/a") == tips["x/a"] and states(k)["x/a"] == "gone on remote", states(k)
    # Deleted before anything was remembered: it stays, and is only known to be missing.
    git("update-ref", "-d", "refs/gitd/seen/origin/x/a", cwd=k.bare); k.config("branches = main,x/*", "follow = remote")
    k.fetch(); assert k.ref("x/a") == tips["x/a"] and states(k)["x/a"] == "not on remote", states(k)

class Tailnet(http.server.BaseHTTPRequestHandler):
    """What `tailscale serve` does for a peer keeper: passes the request on with who sent it."""
    def log_message(self, *a): pass
    def do_GET(self):
        headers = {n: v for n, v in self.headers.items() if n.lower() not in ("connection", "host")}
        headers.update({"Host": "test.example.ts.net:9418", "X-Forwarded-For": "100.0.0.2",
                        "Tailscale-App-Capabilities": '{"example.com/cap/gitd":[{"access":"keeper"}]}'})
        c = http.client.HTTPConnection("127.0.0.1", self.server.upstream, timeout=30)
        c.request(self.command, self.path, self.rfile.read(int(headers.get("Content-Length", "0"))), headers)
        got = c.getresponse(); data = got.read(); self.send_response(got.status)
        for n, v in got.getheaders():
            if n.lower() == "content-type" or n.lower().startswith("x-gitd-"): self.send_header(n, v)
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); c.close()
    do_POST = do_GET

def deleted_on_remote_two_keepers():
    tools = TMP / "tailnet-tools"; tools.mkdir()
    (tools / "tailscale").write_text("""#!/bin/sh
echo '{"Self":{"DNSName":"test.example.ts.net.","TailscaleIPs":["100.0.0.1"]},"CurrentTailnet":{"MagicDNSSuffix":"example.ts.net"},"Peer":{"proxy":{"DNSName":"proxy.example.ts.net.","TailscaleIPs":["100.0.0.2"],"Tags":[]}}}'
"""); (tools / "tailscale").chmod(0o755)
    env = {**ENV, "PATH": f"{tools}:{ENV['PATH']}"}
    def free():
        with socket.socket() as s: s.bind(("127.0.0.1", 0)); return s.getsockname()[1]
    options = ["branches = main,x/*", "follow = remote", "fetch_seconds = 0"]
    k, tips = with_branches("remote", "x/a")
    k.config(*options)
    j = Keeper(remote=k.remote, options=options, seed=False)
    proxies = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), Tailnet) for _ in range(2)]
    ports = [(free(), free()) for _ in range(2)]
    servers = []
    try:
        for i, (me, peer) in enumerate(((k, "j"), (j, "k"))):
            proxies[i].upstream = ports[1 - i][1]; proxies[i].handle_error = lambda *a: None  # a server stopping mid-request
            threading.Thread(target=proxies[i].serve_forever, daemon=True).start()
            with (me.root / "config").open("a") as f:
                f.write(f"role = keeper\nnode = {'kj'[i]}\nlocal_port = {ports[i][0]}\ntailnet_port = {ports[i][1]}\npeer = {peer}=http://127.0.0.1:{proxies[i].server_port}\n")
            servers.append(subprocess.Popen([GITD, "serve", "--root", str(me.root)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        def sync(): 
            for me in (k, j): run(GITD, "sync", "now", "--root", me.root, code=None, env=env)
        def until(fn, what):
            end = time.time() + 60
            while time.time() < end:
                sync()
                if fn(): return
                time.sleep(.3)
            raise AssertionError("timed out: " + what + " ".join(m.gitd("sync", "peers", "--json", code=None, env=env).all for m in (k, j)))
        until(lambda: j.ref("x/a") == tips["x/a"], "the branch to reach the second keeper")
        j.fetch()
        delete_there(k, "x/a"); k.fetch(); assert not k.ref("x/a")
        # The second keeper has not fetched since: publishing does not send the branch back.
        r = j.publish("x/a", "--yes", code=1); assert ("deleted on origin" in r.err or "no branch" in r.err) and not k.on_remote("x/a"), r.all
        until(lambda: not j.ref("x/a"), "the deletion to replicate")
        j.fetch(); k.fetch()
        for _ in range(3): sync()
        assert not j.ref("x/a") and not k.ref("x/a") and not k.on_remote("x/a"), "the branch came back"
    finally:
        for s in servers: s.terminate(); s.wait(20)
        for p in proxies: p.shutdown()

def gitd_as_remote():
    """The other end is a second gitd over loopback http: no atomic guarantees assumed, same outcomes."""
    there = TMP / "remote-gitd"; there.mkdir(); port = random.randint(20000, 40000)
    (there / "config").write_text(f"local_port = {port}\n"); run(GITD, "init", "r", "--root", there)
    server = subprocess.Popen([GITD, "serve", "--root", str(there)], env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try: socket.create_connection(("127.0.0.1", port), 1).close(); break
            except OSError: time.sleep(0.1)
        bare = there / "repos/r.git"
        k = Keeper(url=f"http://127.0.0.1:{port}/r.git", options=["branches = main,b"]); k.push("HEAD:main", "HEAD:b")
        git("tag", "-am", "v", "v1", cwd=k.work); k.push("refs/tags/v1")
        k.publish("main", "b", "v1", "--yes")
        for n in ("main", "refs/heads/b", "refs/tags/v1"): assert k.ref(n, bare) == k.ref(n), n
        k.commit("x", "x\n"); k.push(); k.publish("main"); assert k.ref("main", bare) == k.ref("main")
        o = k.dir / "clone"; git("clone", "-q", bare, o); theirs = k.commit("y", "y\n", work=o); git("push", "-q", "origin", "HEAD:main", cwd=o)
        k.fetch(); assert k.ref("main") == theirs
        assert git("symbolic-ref", "HEAD", cwd=bare) == "refs/heads/main"
        k.gitd("publish", "import", k.url, "again"); assert k.ref("main", k.root / "repos/again.git") == theirs
        git("fsck", "--strict", cwd=bare)
    finally: server.kill(); server.wait()

TESTS = [gitd_as_remote, config_is_checked, first_publish_needs_yes, confirmation_at_a_terminal, policy_and_names, many_commits_need_yes, tags,
         secrets_are_refused, tokens_in_messages, large_files, fetch_and_diverge, squash_follow_keeper, squash_follow_remote,
         squash_follow_remote_keeps_unsent_work, rejected_by_the_remote, remote_without_atomic, two_keepers_race, no_prompts,
         hanging_remote, import_from_remote, follow_learns_the_default_branch, deleted_on_remote, deleted_on_remote_is_careful,
         remote_moved_to_another_repo, deleted_on_remote_conflicts, deleted_on_remote_keeper_mode, deleted_on_remote_two_keepers]
failed = []
try:
    for f in TESTS:
        if ONLY and f.__name__ not in ONLY: continue
        t = time.time()
        try: f(); passed += 1; print(f"ok   {f.__name__} ({time.time()-t:.1f}s)", flush=True)
        except Exception as e:
            failed.append(f.__name__); print(f"FAIL {f.__name__}: {type(e).__name__}: {str(e)[:1500]}", flush=True)
            import traceback; print("".join(traceback.format_exc().splitlines(True)[-6:-1])[:800])
    print(f"{passed} passed, {len(failed)} failed")
    sys.exit(1 if failed else 0)
finally:
    shutil.rmtree(TMP, ignore_errors=True) if not os.environ.get("KEEP") else print(TMP)
