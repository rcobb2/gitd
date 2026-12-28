"""Black-box keeper tests: python3 -I tests/sync.py BIN [--crashes 50] [--soak 180]."""
import argparse
import contextlib
import http.client
import http.server
import json
import os
import pathlib
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time


parser = argparse.ArgumentParser()
parser.add_argument("binary", type=pathlib.Path)
parser.add_argument("--seed", type=int, default=817)
parser.add_argument("--crashes", type=int, default=50)
parser.add_argument("--soak", type=int, default=180)
parser.add_argument("--keep", action="store_true")
args = parser.parse_args()
binary = args.binary.resolve()
rng = random.Random(args.seed)
scratch = pathlib.Path(os.environ.get("GITD_SYNC_SCRATCH", "/tmp/opencode/gitd-work/scratch/syncstate"))
scratch.mkdir(parents=True, exist_ok=True)
tmp = pathlib.Path(tempfile.mkdtemp(prefix="cluster-", dir=scratch))
env = dict(os.environ, HOME=str(tmp), LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
env.update({f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", "sync test"), ("EMAIL", "sync@example.test"))})
tools = tmp / "tools"
tools.mkdir()
env["PATH"] = f'{tools}:{scratch.parent.parent / "tools"}:{env["PATH"]}'
fake = tools / "tailscale"
fake.write_text("""#!/bin/sh
test "$*" = 'status --json' || exit 42
printf '%s\\n' '{"Self":{"DNSName":"test.example.ts.net.","TailscaleIPs":["100.0.0.1"]},"CurrentTailnet":{"MagicDNSSuffix":"example.ts.net"},"Peer":{"proxy":{"DNSName":"proxy.example.ts.net.","TailscaleIPs":["100.0.0.2"],"Tags":[]}}}'
""")
fake.chmod(0o755)


def unused_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run(*argv, cwd=tmp, inp=None, ok=True):
    result = subprocess.run([str(a) for a in argv], cwd=cwd, env=env, input=inp,
                            capture_output=True, timeout=30)
    if ok is not None and (result.returncode == 0) != ok:
        raise AssertionError((argv, result.returncode, result.stderr.decode(errors="replace")))
    return result.stdout.decode(errors="replace").strip()


def git(*argv, **opts):
    return run("git", *argv, **opts)


def wait(check, seconds=40):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.1)
    assert check(), f"timed out after {seconds}s"


def request(port, method, path, body=None, headers=None):
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as conn:
        conn.request(method, path, body, headers or {})
        response = conn.getresponse()
        return response.status, response.read()


class Proxy(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, upstream):
        super().__init__(("127.0.0.1", 0), Forward)
        self.upstream = upstream
        self.enabled = True
        self.mode = "normal"
        self.entered = threading.Event()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"


class Forward(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def proxy(self):
        if not self.server.enabled:
            self.send_error(503)
            return
        if self.server.mode == "stall":
            self.server.entered.set()
            self.send_response(200)
            self.end_headers()
            try:
                while self.server.mode == "stall":
                    self.wfile.write(b"x" * 1024)
                    self.wfile.flush()
                    time.sleep(0.03)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if self.server.mode == "git-stall" and not self.path.startswith("/_gitd/"):
            self.server.entered.set()
            while self.server.mode == "git-stall":
                time.sleep(0.1)
            self.close_connection = True
            return
        if self.server.mode == "repo-list" and self.path == "/_gitd/repos":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"../../escape\n")
            return
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("connection", "host", "x-forwarded-for", "tailscale-app-capabilities")}
        headers.update({
            "Host": "test.example.ts.net:9418",
            "X-Forwarded-For": "100.0.0.2",
            "Tailscale-App-Capabilities": '{"example.com/cap/gitd":[{"access":"keeper"}]}',
        })
        body = self.rfile.read(int(headers.get("Content-Length", "0")))
        try:
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.server.upstream, timeout=4)) as conn:
                conn.request(self.command, self.path, body, headers)
                response = conn.getresponse()
                status, data = response.status, response.read()
                unborn = response.getheader("X-Gitd-Default-Branch")
            self.send_response(status)
            # Git requires the protocol MIME type. Get it from the request path (other
            # responses are plain text); HTTPConnection has already decoded chunk framing.
            if "service=git-" in self.path:
                service = self.path.split("service=git-", 1)[1]
                self.send_header("Content-Type", f"application/x-git-{service}-advertisement")
            elif self.path.endswith("git-upload-pack"):
                self.send_header("Content-Type", "application/x-git-upload-pack-result")
            if unborn:
                self.send_header("X-Gitd-Default-Branch", unborn)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (OSError, http.client.HTTPException):
            self.close_connection = True

    do_GET = do_POST = proxy


class Keeper:
    def __init__(self, name):
        self.name = name
        self.root = tmp / name
        self.root.mkdir()
        self.local = unused_port()
        self.tail = unused_port()
        self.proc = None
        self.log = self.root.parent / f"{self.name}.log"

    def configure(self, links):
        config = f"node = {self.name}\nrole = keeper\nlocal_port = {self.local}\ntailnet_port = {self.tail}\n"
        config += "".join(f"peer = {name}={proxy.url}\n" for name, proxy in links.items())
        (self.root / "config").write_text(config)

    def cli(self, *words):
        return run(binary, "--root", self.root, *words)

    def start(self):
        with self.log.open("ab") as log:
            self.proc = subprocess.Popen([binary, "--root", self.root, "serve"], cwd=tmp, env=env,
                                         stdout=log, stderr=log, start_new_session=True)
        def ready():
            assert self.proc.poll() is None, self.log.read_text()
            try:
                return request(self.local, "GET", "/_gitd/repos")[0] == 200
            except OSError:
                return False
        wait(ready, 8)

    def stop(self, hard=False):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL if hard else signal.SIGTERM)
            assert self.proc.wait(10) == (-signal.SIGKILL if hard else 0), self.log.read_text()

    def bare(self, repo="project"):
        return self.root / "repos" / f"{repo}.git"

    def url(self, repo="project"):
        return f"http://127.0.0.1:{self.local}/{repo}"

    def ref(self, name="refs/heads/main", repo="project"):
        if not self.bare(repo).exists():
            return ""
        return git("rev-parse", "--verify", "--quiet", name, cwd=self.bare(repo), ok=None)

    def push(self, oid, ref="refs/heads/main", repo="project"):
        git("push", "-q", self.url(repo), f"+{oid}:{ref}", cwd=src)

    def now(self):
        assert json.loads(self.cli("sync", "now", "--json"))["ok"]

    def status(self, peer):
        return next(p for p in json.loads(self.cli("sync", "peers", "--json")) if p["name"] == peer)


nodes = [Keeper(name) for name in ("alpha", "beta", "gamma")]
a, b, c = nodes
links = {(x.name, y.name): Proxy(y.tail) for x in nodes for y in nodes if x != y}
for x in nodes:
    x.configure({y.name: links[x.name, y.name] for y in nodes if x != y})
src = tmp / "source"
git("init", "-q", "--initial-branch=main", src)
tree = git("mktree", cwd=src, inp=b"")
serial = 0


def commit(*parents):
    global serial
    serial += 1
    return git("commit-tree", tree, *(arg for parent in parents for arg in ("-p", parent)),
               "-m", f"commit {serial}", cwd=src)


def turn(on):
    for link in links.values():
        link.enabled = on
    if on:
        for node in nodes:
            node.now()


def converged(oid, ref="refs/heads/main", repo="project", seconds=40):
    wait(lambda: all(node.ref(ref, repo) == oid for node in nodes), seconds)


def captured(node, ref, oid, repo="project"):
    def saved():
        if not node.ref("refs/gitd/state", repo):
            return False
        blob = git("cat-file", "blob", "refs/gitd/state", cwd=node.bare(repo), ok=None)
        return any(line.startswith(ref + "\t") and f"\t{oid}\t" in line for line in blob.splitlines())
    wait(saved, 12)


def section(name):
    print(f"ok {name}", flush=True)


try:
    print(f"sync seed={args.seed} scratch={tmp}", flush=True)
    for node in nodes:
        node.start()
    a.cli("init", "project")
    base = commit()
    a.push(base)
    converged(base)
    assert request(a.local, "GET", "/_gitd/repos") == (200, b"project\n")
    assert request(a.local, "POST", "/_gitd/notify", b"project")[0] == 404
    assert "refs/gitd/state" in git("ls-remote", links[b.name, a.name].url + "/project")
    assert "refs/gitd/" not in git("ls-remote", a.url())
    section("push and repo discovery")

    turn(False)
    aa, bb = commit(base), commit(base)
    a.push(aa)
    b.push(bb)
    captured(a, "refs/heads/main", aa)
    captured(b, "refs/heads/main", bb)
    turn(True)
    wait(lambda: a.ref("refs/heads/conflict/beta/main") == bb and b.ref("refs/heads/conflict/alpha/main") == aa)
    assert a.ref() == aa and b.ref() == bb
    wait(lambda: c.ref("refs/heads/conflict/beta/main") == bb)
    joint = commit(aa, bb)
    a.push(joint)
    converged(joint)
    wait(lambda: not any(n.ref(f"refs/heads/conflict/{side}/main") for n in nodes for side in ("alpha", "beta")))
    section("partition, conflict branches and merge push")

    turn(False)
    branch = "refs/heads/accept"
    left, right = commit(joint), commit(joint)
    a.push(left, branch)
    b.push(right, branch)
    captured(a, branch, left)
    captured(b, branch, right)
    turn(True)
    conflict = "refs/heads/conflict/beta/accept"
    wait(lambda: a.ref(conflict) == right)
    a.push("", conflict)
    converged(left, branch)
    assert not a.ref(conflict)
    section("deleting a derived branch accepts the displayed primary")

    turn(False)
    first = commit(joint)
    later = commit(first)
    a.push(first)
    b.push(later)
    captured(a, "refs/heads/main", first)
    captured(b, "refs/heads/main", later)
    turn(True)
    converged(later)
    assert not any(n.ref(f"refs/heads/conflict/{side}/main") for n in nodes for side in ("alpha", "beta"))
    section("fast-forward divergence")

    head = "refs/heads/rewrite"
    b.push(later, head)
    converged(later, head)
    c.stop()
    b.push(base, head)
    wait(lambda: a.ref(head) == base)
    b.push("", head)
    wait(lambda: a.ref(head) == "")
    captured(a, head, "-")
    c.start()
    converged("", head)
    section("force-push, deletion and stale keeper return")

    a.cli("init", "stock")
    git("symbolic-ref", "HEAD", "refs/heads/topic", cwd=a.bare("stock"))
    git("push", "-q", a.bare("stock"), f"{later}:refs/heads/topic", cwd=src)
    a.now()
    converged(later, "refs/heads/topic", "stock")
    for node in nodes:
        assert git("symbolic-ref", "HEAD", cwd=node.bare("stock")) == "refs/heads/topic"
    section("stock Git capture and default branch adoption")
    turn(False)
    a.cli("init", "empty")
    git("symbolic-ref", "HEAD", "refs/heads/future", cwd=a.bare("empty"))
    turn(True)
    wait(lambda: all(n.bare("empty").exists() for n in nodes))
    for node in nodes:
        assert git("symbolic-ref", "HEAD", cwd=node.bare("empty")) == "refs/heads/future"
    section("unborn default branch is set atomically at repo creation")

    git("config", "fetch.pruneTags", "true", cwd=b.bare())
    tag = "refs/tags/local-only"
    b.push(later, tag)
    captured(b, tag, later)
    converged(later, tag)
    section("Git's configured tag pruning cannot modify normal refs")
    turn(False)
    git("tag", "-am", "annotation from A", "annotation-a", later, cwd=src)
    git("tag", "-am", "annotation from B", "annotation-b", later, cwd=src)
    tag_left = git("rev-parse", "refs/tags/annotation-a", cwd=src)
    tag_right = git("rev-parse", "refs/tags/annotation-b", cwd=src)
    tag = "refs/tags/concurrent"
    a.push(tag_left, tag)
    b.push(tag_right, tag)
    captured(a, tag, tag_left)
    captured(b, tag, tag_right)
    turn(True)
    wait(lambda: a.ref("refs/tags/conflict/beta/concurrent") == tag_right and
         b.ref("refs/tags/conflict/alpha/concurrent") == tag_left)
    assert a.ref(tag) == tag_left and b.ref(tag) == tag_right
    section("concurrent annotations on the same commit are retained")

    backup = tmp / "backup"
    b.stop()
    shutil.copytree(b.root, backup)
    b.start()
    branch = "refs/heads/restore"
    saved = commit(later)
    b.push(saved, branch)
    converged(saved, branch)
    old_id = (b.root / "node").read_text()
    b.stop()
    shutil.rmtree(b.root)
    shutil.copytree(backup, b.root)
    b.start()
    assert (b.root / "node").read_text() != old_id
    fresh = commit(saved)
    b.push(fresh, branch)
    converged(fresh, branch)
    section("offline restore and new incarnation")

    turn(False)
    link = links[a.name, c.name]
    link.enabled = True
    state_ref = "refs/gitd/state"
    before_state = c.ref(state_ref)
    before_head = a.ref()
    actor = "gamma@" + "1" * 32
    def hostile(blob):
        source = c.bare()
        offered = git("hash-object", "-w", "--stdin", cwd=source, inp=blob)
        git("update-ref", state_ref, offered, cwd=source)
        a.now()
        wait(lambda: a.status(c.name)["failures"] > 0, 25)
        assert a.ref() == before_head
        assert not a.ref("refs/heads/hidden") and not a.ref("refs/gitd/bad")
        git("update-ref", state_ref, before_state, cwd=source)
        a.now()
        wait(lambda: a.status(c.name)["failures"] == 0, 25)
    hostile(b"incompatible state\n")
    hostile(f"gitd-syncstate 1\nrefs/heads/hidden\t{actor}\t{'a' * 40}\t{actor}=1\n".encode())
    hostile(f"gitd-syncstate 1\nrefs/gitd/bad\t{actor}\t{before_head}\t{actor}=1\n".encode())
    hostile(f"gitd-syncstate 1\nrefs/heads/../../escape\t{actor}\t{before_head}\t{actor}=1\n".encode())
    assert not any(tmp.rglob("escape"))
    link.mode = "stall"
    a.now()
    wait(link.entered.is_set, 8)
    wait(lambda: a.status(c.name)["failures"] > 0, 15)
    link.mode = "normal"
    turn(True)
    wait(lambda: a.status(c.name)["failures"] == 0, 25)
    section("malformed state, missing objects, hostile refs and endless response")

    # Finish the previous partition's independent backoff before stalling a different lane.
    wait(lambda: a.status(b.name)["failures"] == 0 and b.status(a.name)["failures"] == 0, 55)
    link.entered.clear()
    link.mode = "git-stall"
    a.now()
    wait(link.entered.is_set, 8)
    parallel = commit(joint)
    a.push(parallel, "refs/heads/parallel")
    wait(lambda: b.ref("refs/heads/parallel") == parallel, 12)
    t = time.monotonic()
    a.stop()
    assert time.monotonic() - t < 8, "SIGTERM waited for a stalled Git child"
    link.mode = "normal"
    a.start()
    converged(parallel, "refs/heads/parallel")
    section("a stalled Git peer does not block pushes or other peers; SIGTERM")

    if shutil.which("age-keygen", path=env["PATH"]) and shutil.which("ssh-keygen", path=env["PATH"]):
        key = tmp / "test_signer"
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key)
        statement = tmp / "test_statement"
        statement.write_text("gitd-machines 1\nwriter alpha\nversion 1\nparent -\n\n")
        run("ssh-keygen", "-Y", "sign", "-n", "gitd-secret-v1", "-f", key, statement)
        pending = statement.read_bytes() + statement.with_suffix(".sig").read_bytes()
        data = a.root / "secret" / "data"
        (data / "machines").mkdir(parents=True)
        (data / "machines" / "alpha").write_bytes(pending)
        (data / "secrets" / "_all").mkdir(parents=True)
        (data / "secrets" / "_all" / "TOKEN").write_bytes(b"unsigned secret fixture")
        a.now()
        for node in (b, c):
            node.now()
        wait(lambda: all((n.root / "secret/data/machines/alpha").exists() for n in nodes), 50)
        for n in (b, c):
            assert (n.root / "secret/data/machines/alpha").read_bytes() == pending
            assert not (n.root / "secret/data/secrets/_all/TOKEN").exists()
        assert request(a.local, "GET", "/_gitd/repos") == (200, b"empty\nproject\nstock\n")
        assert request(a.local, "GET", "/_gitd/.secrets/info/refs?service=git-upload-pack")[0] == 404
        section("secret tree is keeper-only and received files pass through secret.import")

    # Reproduce the precise post-link/pre-rename disk state without depending on SIGKILL timing.
    a.stop()
    stale = a.bare() / "refs/heads/owned.lock"
    external = a.bare() / "refs/heads/external.lock"
    witness = a.bare() / "gitd/ref-lock-normal"
    witness.with_suffix(".path").write_text("refs/heads/owned.lock")
    witness.write_text("incomplete ref")
    os.link(witness, stale)
    external.touch()
    a.start()
    wait(lambda: not stale.exists(), 10)
    assert external.exists()
    external.unlink()
    section("orphaned gitd lock recovered without touching an external Git lock")

    acknowledged = {}
    for i in range(args.crashes):
        victim = rng.choice(nodes)
        victim.now()
        tip = commit(joint)
        ref = f"refs/heads/crash/{i}"
        push = subprocess.Popen(["git", "push", "-q", victim.url(), f"{tip}:{ref}"], cwd=src, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(rng.uniform(0.008, 0.2))
        victim.stop(hard=True)
        if push.wait(10) == 0:
            acknowledged[ref] = tip
        victim.start()
    for node in nodes:
        node.now()
    wait(lambda: all(n.ref(ref) == tip for n in nodes for ref, tip in acknowledged.items()), 90)
    for node in nodes:
        git("fsck", "--strict", cwd=node.bare())
    section(f"{args.crashes} crash iterations ({len(acknowledged)} acknowledged)")

    end = time.monotonic() + args.soak
    count = 0
    expected = {}
    while time.monotonic() < end:
        node = rng.choice(nodes)
        ref = f"refs/heads/soak/{count % 12}"
        tip = commit(expected.get(ref, joint))
        node.push(tip, ref)
        expected[ref] = tip
        count += 1
        if count % 15 == 0:
            victim = rng.choice(nodes)
            victim.stop(hard=True)
            victim.start()
        time.sleep(0.25 + rng.random() * 0.5)
    wait(lambda: all(n.ref(ref) == tip for n in nodes for ref, tip in expected.items()), 90)
    for node in nodes:
        git("fsck", "--strict", cwd=node.bare())
    section(f"soak: {count} iterations, seed={args.seed}, {args.soak}s")
finally:
    for node in nodes:
        with contextlib.suppress(Exception):
            node.stop()
    for link in links.values():
        link.server_close()
    if not args.keep and not sys.exc_info()[0]:
        shutil.rmtree(tmp)
    else:
        print(f"logs: {tmp}", flush=True)
