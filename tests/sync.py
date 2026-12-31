"""Black-box keeper tests: python3 -I tests/sync.py BIN [--crashes 50] [--soak 180]."""
import argparse
import contextlib
import http.client
import http.server
import json
import os
import pathlib
import random
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit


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
if [ -n "$TEST_TAILNET" ]; then
    cat "$TEST_TAILNET"
    cp "$TEST_TAILNET" "$TEST_TAILNET.seen"
    exit
fi
printf '%s\\n' '{"Self":{"DNSName":"test.example.ts.net.","TailscaleIPs":["100.0.0.1"]},"CurrentTailnet":{"MagicDNSSuffix":"example.ts.net"},"Peer":{"proxy":{"DNSName":"proxy.example.ts.net.","TailscaleIPs":["100.0.0.2"],"Tags":[]}}}'
""")
fake.chmod(0o755)


allocated_ports = set()


def unused_port():
    # Keeper listeners are opened later. Do not hand the same port to two
    # keepers (or a proxy) while neither has started listening yet.
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in allocated_ports:
            allocated_ports.add(port)
            return port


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
        super().__init__(("127.0.0.1", unused_port()), Forward)
        self.upstream = upstream
        self.enabled = True
        self.mode = "normal"
        self.hits = 0
        self.refused_repo = ""
        self.refused_count = 0
        self.entered = threading.Event()
        self.disconnected = threading.Event()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"


class Forward(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def proxy(self):
        self.server.hits += 1
        if self.path.startswith("http://"):
            target = urlsplit(self.path)
            assert target.netloc == "newcomer.example.ts.net:9418"
            self.path = target.path + (f"?{target.query}" if target.query else "")
        if self.server.refused_repo and self.path.startswith(f"/{self.server.refused_repo}/"):
            self.server.refused_count += 1
            self.send_error(503)
            return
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
                keeper = response.getheader("X-Gitd-Keeper")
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
            if keeper:
                self.send_header("X-Gitd-Keeper", keeper)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if not self.path.startswith("/_gitd/") and data.startswith(b"000dpackfile\n"):
                if self.server.mode == "pack-stall":
                    self.server.entered.set()
                    self.connection.settimeout(0.1)
                    while self.server.mode == "pack-stall":
                        try:
                            if not self.connection.recv(1):
                                self.server.disconnected.set()
                                break
                        except TimeoutError:
                            continue
                        except ConnectionResetError:
                            self.server.disconnected.set()
                            break
                    return
                if self.server.mode == "pack-throttle" and len(data) > 100 * 1024:
                    self.server.entered.set()
                    chunk = max(1, (len(data) + 103) // 104)
                    for offset in range(0, len(data), chunk):
                        self.wfile.write(data[offset:offset + chunk])
                        time.sleep(0.5)
                    return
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
        self.extra = {}

    def configure(self, links):
        config = f"node = {self.name}\nrole = keeper\nlocal_port = {self.local}\ntailnet_port = {self.tail}\n"
        config += "".join(f"peer = {name}={proxy.url}\n" for name, proxy in links.items())
        (self.root / "config").write_text(config)

    def cli(self, *words):
        return run(binary, "--root", self.root, *words)

    def start(self):
        with self.log.open("ab") as log:
            self.proc = subprocess.Popen([binary, "--root", self.root, "serve"], cwd=tmp, env={**env, **self.extra},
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
tagged = Proxy(c.tail)
tailnet = tmp / "alpha-tailnet.json"
a.extra.update(TEST_TAILNET=str(tailnet), http_proxy=tagged.url, no_proxy="127.0.0.1")


def tag_keeper(on):
    status = {
        "Self": {"DNSName": "test.example.ts.net.", "TailscaleIPs": ["100.0.0.1"]},
        "CurrentTailnet": {"MagicDNSSuffix": "example.ts.net"},
        "Peer": {
            "proxy": {"DNSName": "proxy.example.ts.net.", "TailscaleIPs": ["100.0.0.2"]},
            "newcomer": {"DNSName": "newcomer.example.ts.net.", "TailscaleIPs": ["100.0.0.3"],
                         "Tags": ["tag:gitd-keeper"] if on else []},
        },
    }
    draft = tailnet.with_suffix(".new")
    draft.write_text(json.dumps(status))
    draft.replace(tailnet)


tag_keeper(False)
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


def sync_state(node, repo="project"):
    if not node.ref("refs/gitd/state", repo):
        return ""
    return git("cat-file", "blob", "refs/gitd/state", cwd=node.bare(repo), ok=None)


def captured(node, ref, oid, repo="project"):
    def saved():
        blob = sync_state(node, repo)
        if not blob.startswith("gitd-syncstate 2"):
            return False
        versions = [line.rsplit("\t", 1)[-1] for line in blob.splitlines() if line.startswith(ref + "\t")]
        return not versions if oid == "-" else oid in versions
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
    def hostile(blob, message=None):
        source = c.bare()
        offered = git("hash-object", "-w", "--stdin", cwd=source, inp=blob)
        git("update-ref", state_ref, offered, cwd=source)
        a.now()
        wait(lambda: a.status(c.name)["failures"] > 0, 25)
        if message:
            assert message in a.status(c.name)["error"]
        assert a.ref() == before_head
        assert not a.ref("refs/heads/hidden") and not a.ref("refs/gitd/bad")
        git("update-ref", state_ref, before_state, cwd=source)
        a.now()
        wait(lambda: a.status(c.name)["failures"] == 0, 25)
    hostile(b"incompatible state\n")
    hostile(b"gitd-syncstate 1\n", "using sync state v1")
    hostile(f"gitd-syncstate 2\n{actor}\t1\n\nrefs/heads/hidden\t0\t2\t{before_head}\n".encode())
    assert not any(tmp.rglob("escape"))
    link.mode = "stall"
    a.now()
    wait(link.entered.is_set, 8)
    wait(lambda: a.status(c.name)["failures"] > 0, 15)
    link.mode = "normal"
    turn(True)
    wait(lambda: a.status(c.name)["failures"] == 0, 25)
    section("malformed and v1 peer state, and endless response")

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
        # The last value of this ref may arrive here by sync in the middle of the push, which is then refused.
        for attempt in range(5):
            try:
                node.push(tip, ref)
                break
            except AssertionError as refusal:
                if attempt == 4 or "ref is not at the expected value" not in str(refusal):
                    raise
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

    remote = tmp / "follow-remote.git"
    git("init", "-q", "--bare", "-b", "main", remote)
    before = {n.name: (n.root / "config").read_text() for n in (a, b)}
    follow = f"remote.following = {remote.as_uri()}\nremote.following.follow = remote\nremote.following.fetch_seconds = 1\n"
    turn(False)
    for n in (a, b):
        n.cli("init", "following")
        (n.root / "config").write_text(before[n.name] + follow)
    initial = commit(joint)
    git("push", "-q", remote, f"{initial}:refs/heads/main", cwd=src)
    for n in (a, b):
        wait(lambda: n.ref(repo="following") == initial, 20)
        # The previous tip was published; following a remote rewrite can safely keep it.
        git("update-ref", f"refs/gitd/sent/origin/{initial}", initial, cwd=n.bare("following"))
    replacement = commit()
    git("push", "-q", "-f", remote, f"{replacement}:refs/heads/main", cwd=src)
    for n in (a, b):
        wait(lambda: n.ref(repo="following") == replacement, 20)
        captured(n, "refs/heads/main", replacement, "following")
    turn(True)
    converged(replacement, repo="following", seconds=60)
    wait(lambda: len({n.ref("refs/gitd/state", "following") for n in nodes}) == 1, 40)
    for n in nodes:
        assert not git("for-each-ref", "refs/heads/conflict/", cwd=n.bare("following"))
    section("two keepers following the same remote rewrite keep a single visible branch")

    def config_errors():
        return sum(line.startswith("gitd: publish:") for line in a.log.read_text().splitlines())

    config = a.root / "config"
    seen = config_errors()
    bad = before[a.name] + follow.replace("follow = remote", "follow = wrong")
    config.write_text(bad)
    wait(lambda: config_errors() == seen + 1, 10)
    time.sleep(2.5)
    assert config_errors() == seen + 1
    config.write_text(bad.replace("wrong", "still-wrong"))
    wait(lambda: config_errors() == seen + 2, 10)
    section("bad publishing config is logged once per content change")

    real_git = shutil.which("git", path=env["PATH"])
    slow = tmp / "slow.git"
    git("init", "-q", "--bare", slow)
    pids = tmp / "blocked-publish.pids"
    wrapper = tools / "git"
    wrapper.write_text(f"""#!/bin/sh
if [ -n "$TEST_SLOW_REMOTE" ]; then
    for arg in "$@"; do
        if [ "$arg" = "$TEST_SLOW_REMOTE" ]; then
            sleep 120 &
            blocker=$!
            printf '%s %s\\n' "$$" "$blocker" > "$TEST_SLOW_PIDS"
            wait "$blocker"
            exit 1
        fi
    done
fi
exec {shlex.quote(real_git)} "$@"
""")
    wrapper.chmod(0o755)
    a.stop()
    a.cli("init", "blocked")
    config.write_text(before[a.name] + f"remote.blocked = {slow.as_uri()}\nremote.blocked.fetch_seconds = 1\n")
    a.extra.update(TEST_SLOW_REMOTE=slow.as_uri(), TEST_SLOW_PIDS=str(pids))
    a.start()
    wait(lambda: pids.exists() and len(pids.read_text().split()) == 2, 12)
    child_pids = [int(pid) for pid in pids.read_text().split()]
    tip = commit(joint)
    a.push(tip, "refs/heads/during-publish")
    wait(lambda: b.ref("refs/heads/during-publish") == tip, 20)
    assert all(pathlib.Path(f"/proc/{pid}").exists() for pid in child_pids)
    start = time.monotonic()
    a.stop()
    assert time.monotonic() - start < 8

    def exited(pid):
        try:
            return pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].startswith(" Z ")
        except FileNotFoundError:
            return True

    wait(lambda: all(exited(pid) for pid in child_pids), 5)
    config.write_text(before[a.name])
    (b.root / "config").write_text(before[b.name])
    a.start()
    section("slow file remote leaves sync and pushes running; SIGTERM kills its Git group")

    # A can reach C only over the tagged peer's HTTP proxy. Disable A's inbound tailnet
    # traffic so its fake status acknowledgment comes from scheduler discovery.
    for edge in ((a, c), (c, a), (b, c), (c, b), (b, a)):
        links[edge[0].name, edge[1].name].enabled = False
    a_pid = a.proc.pid
    c.cli("init", "new-member")
    discovered = commit(joint)
    c.push(discovered, repo="new-member")
    tag_keeper(True)
    wait(lambda: a.ref(repo="new-member") == discovered, 85)
    assert a.proc.pid == a_pid
    tag_keeper(False)
    acknowledged_status = tailnet.with_suffix(".json.seen")
    wait(lambda: acknowledged_status.exists() and acknowledged_status.read_bytes() == tailnet.read_bytes(), 80)
    departing = commit(discovered)
    c.push(departing, repo="new-member")
    b.cli("init", "configured-peer")
    configured = commit(joint)
    b.push(configured, repo="configured-peer")
    a.now()
    wait(lambda: a.ref(repo="configured-peer") == configured, 35)
    assert a.ref(repo="new-member") == discovered and a.proc.pid == a_pid
    hits = tagged.hits
    a.now()
    time.sleep(3)
    assert tagged.hits == hits and a.ref(repo="new-member") == discovered
    section("tagged keeper joins and leaves live; configured peer continues to sync")
finally:
    for node in nodes:
        with contextlib.suppress(Exception):
            node.stop()
    for link in links.values():
        link.server_close()
    tagged.server_close()
    if not args.keep and not sys.exc_info()[0]:
        shutil.rmtree(tmp)
    else:
        print(f"logs: {tmp}", flush=True)
