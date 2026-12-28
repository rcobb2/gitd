"""What a running `gitd serve` owes its repositories and its callers, against a real binary and stock git.

usage: python3 -I tests/server.py GITD_BINARY [section ...]
"""
import http.client, os, pathlib, random, shutil, signal, socket, subprocess, sys, tempfile, threading, time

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


SECTIONS = [stale_locks, connection_caps, slow_clients]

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
