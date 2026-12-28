"""What a running `gitd serve` owes its repositories and its callers, against a real binary and stock git.

usage: python3 -I tests/server.py GITD_BINARY [section ...]
"""
import hashlib, http.client, os, pathlib, random, shutil, signal, socket, subprocess, sys, tempfile, threading, time, zlib

GITD = os.path.abspath(sys.argv[1])
TMP = pathlib.Path(tempfile.mkdtemp(prefix="gitd-server-"))
ENV = {"PATH": os.environ["PATH"], "HOME": str(TMP), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
       **{f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}}
signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))


def run(*a, cwd=TMP, ok=True, inp=None, env=None, timeout=600):
    r = subprocess.run([str(x) for x in a], cwd=cwd, env=env or ENV, input=inp, capture_output=True, timeout=timeout)
    out = (r.stdout + r.stderr).decode(errors="replace")
    if ok and r.returncode != 0:
        raise AssertionError(f"{a} -> {r.returncode}\n{out[-3000:]}")
    return out


def git(*a, **k):
    return run("git", *a, **k)


def wait(cond, limit, what):
    end = time.monotonic() + limit
    while not cond():
        assert time.monotonic() < end, "timed out waiting for " + what
        time.sleep(0.2)


class Server:
    def __init__(self, name, config=""):
        self.root = TMP / name
        self.root.mkdir()
        s = socket.socket(); s.bind(("127.0.0.1", 0)); self.port = s.getsockname()[1]; s.close()
        (self.root / "config").write_text(f"local_port = {self.port}\n" + config)
        self.env = {**ENV, "GITD_ROOT": str(self.root)}
        self.log = self.root / "server.log"
        self.p = None
        self.start()

    def start(self):
        out = open(self.log, "ab")
        self.p = subprocess.Popen([GITD, "serve"], env=self.env, stdout=out, stderr=out)
        wait(self.listening, 10, "the server")

    def listening(self):
        assert self.p.poll() is None, self.log.read_text(errors="replace")[-2000:]
        try:
            socket.create_connection(("127.0.0.1", self.port), 0.2).close()
            return True
        except OSError:
            return False

    def stop(self, sig=signal.SIGTERM):
        if self.p.poll() is None:
            self.p.send_signal(sig)
            self.p.wait(30)

    def url(self, repo):
        return f"http://localhost:{self.port}/{repo}"

    def bare(self, repo):
        return self.root / "repos" / f"{repo}.git"

    def seed(self, repo, commits=3):
        """A repository with a few commits pushed through the server; returns the work tree."""
        run(GITD, "init", repo, env=self.env)
        w = TMP / f"{self.root.name}-{repo}"
        git("clone", "-q", self.url(repo), w)
        for i in range(commits):
            commit(w, f"f{i}", f"{repo} {i}\n")
        git("push", "-q", "origin", "HEAD:main", cwd=w)
        return w


def commit(w, name, data):
    (w / name).write_bytes(data if isinstance(data, bytes) else data.encode())
    git("add", "-A", cwd=w)
    git("commit", "-qm", "edit " + name, cwd=w)
    return git("rev-parse", "HEAD", cwd=w).strip()


def stale_locks():
    """A killed server's locks go when the next one starts; stock git's stay."""
    s = Server("locks")
    w = s.seed("a")
    git("push", "-q", "origin", "HEAD:side", cwd=w)
    b = s.bare("a")
    s.stop(signal.SIGKILL)
    ours = [("packed", "packed-refs.lock"), ("normal", "refs/heads/owned.lock")]
    for slot, relative in ours:  # the state a kill leaves: the lock is a hard link to its witness
        witness = b / "gitd" / f"ref-lock-{slot}"
        witness.unlink(missing_ok=True)
        witness.with_suffix(".path").write_text(relative)
        witness.write_text("incomplete")
        os.link(witness, b / relative)
    theirs = b / "refs/heads/external.lock"
    theirs.touch()
    s.start()
    for _, relative in ours:
        assert not (b / relative).exists(), f"{relative} survived the restart"
    assert theirs.exists(), "removed a lock that is not gitd's"
    git("pack-refs", "--all", cwd=b)  # stock git is not blocked
    git("push", "-q", "origin", ":side", cwd=w)
    s.stop()


def post_head(path, kind, length):
    return (f"POST /{path} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/x-git-{kind}-pack-request\r\n"
            f"Git-Protocol: version=2\r\nContent-Length: {length}\r\n\r\n").encode()


def pkt(data):
    return b"%04x" % (len(data) + 4) + data


def connection_caps():
    """One caller cannot take every acceptor, and is told to come back."""
    s = Server("caps")
    s.seed("a")
    held = []
    for _ in range(80):
        c = socket.create_connection(("127.0.0.1", s.port), 10)
        c.sendall(post_head("a/git-upload-pack", "upload", 100) + b"ff00")
        held.append(c)
    time.sleep(1)
    web = http.client.HTTPConnection("127.0.0.1", s.port, timeout=10)
    web.request("GET", "/a/info/refs?service=git-upload-pack", headers={"Host": "localhost", "Git-Protocol": "version=2"})
    reply = web.getresponse()
    assert reply.status == 503 and reply.getheader("Retry-After"), (reply.status, reply.headers)
    assert "503" in git("ls-remote", s.url("a"), ok=False)
    for c in held:
        c.close()
    wait(lambda: "refs/heads/main" in git("ls-remote", s.url("a"), ok=False), 20, "the places to be freed")
    s.stop()


def slow_clients():
    """Trickling and stalled peers are dropped; a slow one that keeps moving is not. About 5 minutes."""
    s = Server("slow")
    w = s.seed("a")
    commit(w, "blob", random.Random(1).randbytes(12 << 20))
    git("push", "-q", "origin", "HEAD:main", cwd=w)
    head = git("rev-parse", "HEAD", cwd=w).strip()
    body = pkt(b"command=fetch\n") + b"0001" + pkt(f"want {head}\n".encode()) + pkt(b"done\n") + b"0000"
    result = {}

    def ask():
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        c.settimeout(400)
        c.connect(("127.0.0.1", s.port))
        c.sendall(post_head("a/git-upload-pack", "upload", len(body)) + body)
        return c

    def rest(c, got):
        while True:
            try:
                data = c.recv(1 << 16)
            except ConnectionError:
                data = b""
            if not data:
                return got
            got += data

    def reader(name, rate, seconds):
        c = ask()
        got = bytearray()
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            if rate:
                got += c.recv(max(1, int(rate * 0.5)))
            time.sleep(0.5)
        got = rest(c, got)
        result[name] = (got.endswith(b"0\r\n\r\n"), len(got))

    def trickle():
        c = socket.create_connection(("127.0.0.1", s.port), 10)
        c.sendall(post_head("a/git-upload-pack", "upload", 1000) + b"ff00")
        start = time.monotonic()
        c.settimeout(20)
        while time.monotonic() - start < 300:
            try:
                reply = c.recv(100)
                break
            except socket.timeout:
                c.sendall(b"0")
        else:
            reply = None
        result["trickle"] = (time.monotonic() - start, reply)

    threads = [threading.Thread(target=trickle), threading.Thread(target=reader, args=("slow", 1500, 230)),
               threading.Thread(target=reader, args=("stalled", 0, 230))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    took, reply = result["trickle"]
    assert reply is not None and 110 <= took <= 200, f"trickling sender: dropped after {took:.0f}s, {reply}"
    assert result["slow"][0] and result["slow"][1] > 12 << 20, f"a 1.5 KB/s reader was cut: {result['slow']}"
    assert not result["stalled"][0], "a reader that took nothing for 230 s was still served"
    git("ls-remote", s.url("a"))
    s.stop()


def packs(bare):
    return len(list((bare / "objects/pack").glob("*.pack")))


def loose(bare, data, age_days=0):
    oid = git("hash-object", "-w", "--stdin", cwd=bare, inp=data).strip()
    if age_days:
        then = time.time() - age_days * 86400
        os.utime(bare / "objects" / oid[:2] / oid[2:], (then, then))
    return oid


def exists(bare, oid):
    return subprocess.run(["git", "cat-file", "-e", oid], cwd=bare, env=ENV, capture_output=True).returncode == 0


def maintenance():
    """A repository with too many packs is repacked, not during a push, losing nothing it must keep. About 2 minutes."""
    s = Server("upkeep", "maintenance = off\n")
    w = s.seed("a")
    b = s.bare("a")
    for i in range(52):
        commit(w, "n", f"{i}\n")
        git("push", "-q", "origin", "HEAD:main", cwd=w)
    tree = git("rev-parse", "HEAD^{tree}", cwd=b).strip()
    kept_blob = loose(b, b"only a kept tip reaches this\n", 40)
    kept = git("commit-tree", git("mktree", cwd=b, inp=f"100644 blob {kept_blob}\tk\n".encode()).strip(), "-m", "kept", cwd=b).strip()
    git("update-ref", f"refs/gitd/kept/{int(time.time())}/main", kept, cwd=b)
    young, old = loose(b, b"young and unreachable\n"), loose(b, b"old and unreachable\n", 40)
    before = packs(b)
    assert before > 50, before
    leftover = b / "objects/pack/tmp_pack_killed"
    leftover.write_bytes(b"partial")
    os.utime(leftover, (time.time() - 2 * 86400,) * 2)
    time.sleep(13)
    assert packs(b) == before, "maintenance = off was ignored"
    s.stop()
    (s.root / "config").write_text(f"local_port = {s.port}\n")
    s.start()
    # A push that has not sent its pack yet.
    head = git("rev-parse", "HEAD", cwd=w).strip()
    body = pkt(f"{'0' * 40} {head} refs/heads/held\0report-status".encode()) + b"0000PACK"
    c = socket.create_connection(("127.0.0.1", s.port), 10)
    c.sendall(post_head("a/git-receive-pack", "receive", 1 << 20) + body)
    time.sleep(15)
    assert packs(b) == before, "maintenance ran during a push"
    c.close()
    wait(lambda: packs(b) <= 2, 90, "maintenance")
    for what, oid in (("kept tip", kept), ("kept blob", kept_blob), ("young unreachable object", young), ("tree", tree)):
        assert exists(b, oid), "lost the " + what
    assert exists(b, old), "maintenance deleted an object; a tip moved during a repack would go the same way"
    assert not leftover.exists(), "a day-old temporary pack survived"
    assert not list((b / "objects/pack").glob("*.bitmap")) and not (b / "objects/pack/multi-pack-index").exists()
    git("fsck", "--full", cwd=b)
    git("clone", "-q", s.url("a"), TMP / "upkeep-clone")
    commit(w, "after", "x\n")
    git("push", "-q", "origin", "HEAD:main", cwd=w)
    s.stop()


def maintenance_interrupt():
    """The git that maintains runs at the lowest priority and goes away with the server."""
    fake = TMP / "fake-bin"
    fake.mkdir()
    seen = TMP / "repack-seen"
    real = shutil.which("git")
    (fake / "git").write_text(f"""#!/bin/sh
case " $* " in
  *" repack "*) echo "$$ $(nice) $(ionice -p $$ 2>/dev/null)" > {seen}.tmp; mv {seen}.tmp {seen}; sleep 600 & wait ;;
  *) exec {real} "$@" ;;
esac
""")
    (fake / "git").chmod(0o755)
    s = Server("interrupt", "maintenance = off\n")
    s.seed("a")
    b = s.bare("a")
    for i in range(2100):
        data = f"loose {i}\n".encode()
        raw = b"blob %d\0" % len(data) + data
        oid = hashlib.sha1(raw).hexdigest()
        (b / "objects" / oid[:2]).mkdir(exist_ok=True)
        (b / "objects" / oid[:2] / oid[2:]).write_bytes(zlib.compress(raw))
    s.stop()
    (s.root / "config").write_text(f"local_port = {s.port}\n")
    s.env = {**s.env, "PATH": f"{fake}:{s.env['PATH']}"}
    s.start()
    wait(seen.exists, 30, "maintenance to start")
    pid, niceness, *io = seen.read_text().split()
    assert niceness == "19" and (not io or io[0] == "idle"), (niceness, io)
    start = time.monotonic()
    s.stop()
    assert time.monotonic() - start < 5, "SIGTERM waited for maintenance"
    wait(lambda: subprocess.run(["pgrep", "-g", pid], capture_output=True).returncode != 0, 5, "git to be gone")


def peak_mb(pid):
    return int(next(l for l in open(f"/proc/{pid}/status") if l.startswith("VmHWM")).split()[1]) // 1024


def history(bare, commits, start):
    """Adds `commits` to main of a bare repository, four objects each."""
    rnd, out = random.Random(3), []
    for i in range(commits):
        body = "".join(f"{rnd.randrange(10**9)}\n" for _ in range(30))
        head = f"from {start}\n" if i == 0 else ""
        out.append(f"commit refs/heads/main\ncommitter t <t@e> {1700000000 + i} +0000\ndata 2\nc\n\n{head}"
                   f"M 644 inline d{i % 40}/f{i % 500}\ndata {len(body)}\n{body}\n")
    git("fast-import", "--quiet", cwd=bare, inp="".join(out).encode(), env={**ENV, "GIT_DIR": str(bare)})
    git("repack", "-adq", cwd=bare)


def memory(clients=16):
    """Many clones of an 80k-object repository at once: bounded memory, and small fetches do not queue."""
    s = Server("memory", "maintenance = off\n")
    s.seed("big")
    s.seed("tiny")
    behind, current = TMP / "behind", TMP / "current"
    git("clone", "-q", s.url("big"), behind)
    git("clone", "-q", s.url("tiny"), current)
    b = s.bare("big")
    history(b, 20000, git("rev-parse", "main", cwd=b).strip())
    s.stop()
    s.start()
    head = git("rev-parse", "main", cwd=b).strip()
    start = time.monotonic()
    clones = [subprocess.Popen(["git", "clone", "-q", "--bare", s.url("big"), TMP / f"m{i}"], env=ENV,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) for i in range(clients)]
    clones.append(subprocess.Popen(["git", "fetch", "-q", "origin"], cwd=behind, env=ENV,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
    time.sleep(2)
    w = TMP / "memory-tiny"
    commit(w, "more", "more\n")
    git("push", "-q", "origin", "HEAD:main", cwd=w)
    t = time.monotonic()
    git("fetch", "-q", "origin", cwd=current)
    small = time.monotonic() - t
    waiting = sum(c.poll() is None for c in clones)
    for c in clones:
        err = c.communicate(timeout=600)[1]
        assert c.returncode == 0, err
    took, peak = time.monotonic() - start, peak_mb(s.p.pid)
    print(f"     {clients} clones in {took:.1f}s, server peak {peak} MB; a small fetch took {small:.2f}s with {waiting} still waiting")
    assert peak < 600, f"{peak} MB"
    assert small < 5 and waiting > 0, (small, waiting)
    assert git("rev-parse", "origin/main", cwd=behind).strip() == head
    git("fsck", "--connectivity-only", cwd=behind)
    for i in (0, clients - 1):
        git("fsck", "--full", cwd=TMP / f"m{i}")
    assert not list((b / "gitd/tmp").glob("send-*")), "spool files left behind"
    s.stop()


def unread_replies():
    """Clients that never read their pack do not keep anyone else from getting one."""
    s = Server("unread", "maintenance = off\n")
    s.seed("a")
    b = s.bare("a")
    history(b, 1000, git("rev-parse", "main", cwd=b).strip())
    head = git("rev-parse", "main", cwd=b).strip()
    body = pkt(b"command=fetch\n") + b"0001" + pkt(f"want {head}\n".encode()) + pkt(b"done\n") + b"0000"
    held = []
    for _ in range(12):
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        c.connect(("127.0.0.1", s.port))
        c.sendall(post_head("a/git-upload-pack", "upload", len(body)) + body)
        held.append(c)
    time.sleep(3)
    git("clone", "-q", "--bare", s.url("a"), TMP / "unread-clone", timeout=60)
    for c in held:
        c.close()
    s.stop()


SECTIONS = [memory, unread_replies, maintenance, maintenance_interrupt, stale_locks, connection_caps, slow_clients]

if __name__ == "__main__":
    wanted = sys.argv[2:]
    try:
        passed = 0
        for f in SECTIONS:
            if wanted and f.__name__ not in wanted:
                continue
            t = time.time()
            f()
            passed += 1
            print(f"ok   {f.__name__} ({time.time() - t:.1f}s)", flush=True)
        print(f"{passed} passed")
    finally:
        subprocess.run(["pkill", "-9", "-f", str(TMP)], capture_output=True)
        shutil.rmtree(TMP, ignore_errors=True)
