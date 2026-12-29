"""Who may do what on the tailnet port. Sends the headers `tailscale serve` would add, against a real gitd.

usage: python3 -I tests/access.py GITD_BINARY
"""
import http.client, json, os, pathlib, shutil, socket, subprocess, sys, tempfile, time

GITD = os.path.abspath(sys.argv[1]); TMP = pathlib.Path(tempfile.mkdtemp(prefix="gitd-access-")); ROOT = TMP / "root"; ROOT.mkdir()
CAP = "example.com/cap/gitd"; OWN = "keep1.crew.ts.net:9418"
def machine(dns, ip, *tags): return {"DNSName": dns + ".", "TailscaleIPs": [ip], "Tags": list(tags), "Online": True}
STATUS = {"MagicDNSSuffix": "crew.ts.net", "Self": machine("keep1.crew.ts.net", "100.0.0.1", "tag:gitd-keeper"), "Peer": {
    "a": machine("w1.crew.ts.net", "100.0.0.2", "tag:gitd"), "b": machine("w10.crew.ts.net", "100.0.0.3", "tag:gitd"),
    "c": machine("w1.other.ts.net", "100.0.0.4", "tag:gitd"), "d": machine("keep2.crew.ts.net", "100.0.0.5")}}
(TMP / "status.json").write_text(json.dumps(STATUS)); (TMP / "bin").mkdir(); fake = TMP / "bin/tailscale"
fake.write_text(f"#!/bin/sh\nexec cat '{TMP}/status.json'\n"); fake.chmod(0o755)
ENV = {"PATH": f"{TMP}/bin:{os.environ['PATH']}", "HOME": str(TMP), "GITD_ROOT": str(ROOT), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
       **{f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}}
def port():
    with socket.socket() as s: s.bind(("127.0.0.1", 0)); return s.getsockname()[1]
LOCAL, TAIL = port(), port(); passed = 0

def caps(*grants): return json.dumps({CAP: list(grants)})
def who(ip, *grants): return [("X-Forwarded-For", ip), ("Tailscale-App-Capabilities", caps(*grants))]
WORKER = {"access": "worker"}; KEEPER = {"access": "keeper"}
W1, W10, SHARED, KEEP2 = who("100.0.0.2", WORKER), who("100.0.0.3", WORKER), who("100.0.0.4", WORKER), who("100.0.0.5", KEEPER)

def git(*a, cwd=TMP, ok=True, by=None):
    pre = [] if by is None else sum((["-c", f"http.extraHeader={k}: {v}"] for k, v in [("Host", OWN)] + by), [])
    r = subprocess.run(["git", *pre, *map(str, a)], cwd=cwd, env=ENV, capture_output=True, timeout=60); out = (r.stdout + r.stderr).decode(errors="replace")
    if ok is not None and (r.returncode == 0) != ok: raise AssertionError(f"{a} -> {r.returncode}\n{out[-2000:]}")
    return out
def http_(path, headers, method="GET", body=None, host=(OWN,), at=None):
    c = http.client.HTTPConnection("127.0.0.1", at or TAIL, timeout=20); c.putrequest(method, path, skip_host=True)
    for h in host: c.putheader("Host", h)
    for k, v in [("Git-Protocol", "version=2")] + headers + ([] if body is None else [("Content-Length", str(len(body)))]): c.putheader(k, v)
    c.endheaders(body); r = c.getresponse(); return r.status, r.read()
def info(repo, service="upload"): return f"/{repo}/info/refs?service=git-{service}-pack"
def refs(repo="a"):
    """Every ref except the state and tip anchors maintained by background rounds."""
    out = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=ROOT / "repos" / f"{repo}.git")
    return "".join(l + "\n" for l in out.splitlines() if not l.startswith(("refs/gitd/state ", "refs/gitd/tips/")))
URL = f"http://127.0.0.1:{TAIL}/a"
def refused(by, *specs, word="not allowed"):
    """A push git reports as refused and that changes nothing."""
    before = refs(); out = git("push", URL, *specs, cwd=WORK, ok=False, by=by); assert word in out, (specs, out); after = refs(); assert after == before, (specs, before, after)
def check(fn):
    global passed
    fn(); passed += 1; print("ok  ", fn.__name__.replace("_", " "), flush=True)

def host_must_be_ours():
    for h in (OWN, "keep1", "KEEP1.crew.ts.net", "keep1.crew.ts.net."): assert http_(info("a"), KEEP2, host=(h,))[0] == 200, h
    for h in (f"evil.example:{TAIL}", "localhost", f"127.0.0.1:{TAIL}", "keep1.evil.example", "keep1.crew.ts.net.evil.example", "w1.crew.ts.net", ""):
        for path in (info("a"), info("a", "receive"), "/_gitd/repos"): assert http_(path, KEEP2, host=(h,))[0] in (400, 403), (h, path)
    for hosts in ((), (OWN, "evil.example"), ("evil.example", OWN)): assert http_(info("a"), KEEP2, host=hosts)[0] in (400, 403), hosts
def worker_branches():
    git("push", URL, "HEAD:refs/heads/agent/w1/x/t", cwd=WORK, by=W1); git("push", "-f", URL, "HEAD~1:refs/heads/agent/w1/x/t", cwd=WORK, by=W1)
    git("push", URL, ":refs/heads/agent/w1/x/t", cwd=WORK, by=W1); assert "agent/w1/" not in refs()
    git("push", URL, "HEAD:refs/heads/agent/w10/x/t", cwd=WORK, by=W10)
    for ref in ("main", "new", "agent/w1", "agent/w10/x/t", "agent/w10/x/new", "agent/W1/x", "Agent/w1/x", "agent/w1.other.ts.net/x", "conflict/keep1/main", "conflict/w1/x"):
        refused(W1, f"HEAD~1:refs/heads/{ref}", "--force")
    for ref in ("refs/tags/v2", "refs/tags/v1", "refs/notes/x", "refs/agent/w1/x"): refused(W1, "--force", f"HEAD~1:{ref}")
    for ref in ("refs/heads/agent/w10/x/t", "refs/tags/v1", "refs/heads/conflict/keep2/main", "refs/heads/main"): refused(W1, f":{ref}")
def mixed_push_moves_only_the_allowed_branch():
    before = refs(); git("push", "-f", URL, "HEAD:refs/heads/agent/w1/m", "HEAD~1:refs/heads/main", cwd=WORK, by=W1, ok=False); after = refs()
    assert "agent/w1/m" in after and [l for l in after.splitlines() if "agent/w1/" not in l] == before.splitlines(); git("push", URL, ":refs/heads/agent/w1/m", cwd=WORK, by=W1)
def shared_machine_cannot_pose_as_ours():
    refused(SHARED, "HEAD:refs/heads/agent/w1/x"); git("push", URL, "HEAD:refs/heads/agent/w1.other.ts.net/x", cwd=WORK, by=SHARED)
def unknown_machine_reads_but_never_writes():
    for ip in ("100.9.9.9", "100.0.0.2, 100.0.0.9", "", "w1"): refused(who(ip, WORKER), "HEAD:refs/heads/agent/w1/x")
    twice = W1 + [("X-Forwarded-For", "100.0.0.3")]; refused(twice, "HEAD:refs/heads/agent/w1/x"); refused(twice, "HEAD:refs/heads/agent/w10/x")
    assert http_(info("a"), who("100.9.9.9", WORKER))[0] == 200
def broken_grants_give_nothing():
    good = caps(KEEPER); name = "Tailscale-App-Capabilities"
    for value in ("", "{}", "[]", "x", good[:-1], caps("keeper"), caps({"access": "admin"}), caps({"access": "keeper", "repo": ["b"]}), caps({"access": "keeper", "repos": "b"}), caps({}),
                  json.dumps({"example.com/cap/other": [KEEPER]}), '{"%s":[],"%s":[{"access":"keeper"}]}' % (CAP, CAP), caps(*[KEEPER] * 65)):
        assert http_(info("a"), [("X-Forwarded-For", "100.0.0.2"), (name, value)])[0] == 404, value
    assert http_(info("a"), [])[0] == 404; assert http_(info("a"), W1 + [(name, good)])[0] == 404, "repeated header"
def read_only():
    r = who("100.0.0.2", {"access": "read"}); assert "refs/heads/main" in git("ls-remote", URL, by=r); refused(r, "HEAD:refs/heads/agent/w1/x"); refused(r, "--force", "HEAD~1:refs/heads/main")
def hidden_repos_look_missing():
    only_b = who("100.0.0.2", {"access": "worker", "repos": ["b", "team-*"]}); assert http_(info("b"), only_b)[0] == 200; assert http_(info("team-x"), only_b)[0] == 200
    for service in ("upload", "receive"):
        assert http_(info("a", service), only_b) == http_(info("nope", service), only_b); assert http_(info("a", service), only_b)[0] == 404
        ct = [("Content-Type", f"application/x-git-{service}-pack-request")]
        a, n = (http_(f"/{x}/git-{service}-pack", only_b + ct, "POST", b"0000") for x in ("a", "nope")); assert a == n and a[0] == 404
    k = who("100.0.0.5", {"access": "keeper", "repos": ["b"]}); assert http_("/_gitd/repos", k) == (200, b"b\n"); assert http_(info("a"), k)[0] == 404
def internal_refs():
    head = git("rev-parse", "main", cwd=ROOT / "repos/a.git").strip()
    assert "refs/gitd" in refs(), "nothing internal to hide"
    for by in (W1, None): assert "refs/gitd" not in git("ls-remote", URL if by else f"http://localhost:{LOCAL}/a", by=by)
    tip = f"refs/gitd/tips/{head}"
    deadline = time.monotonic() + 8
    while True:
        seen = {l.split()[1] for l in git("ls-remote", URL, by=KEEP2).splitlines() if "refs/gitd" in l}
        assert all(name == "refs/gitd/state" or name.startswith("refs/gitd/tips/") for name in seen), seen
        if tip in seen:
            break
        assert time.monotonic() < deadline, seen
        time.sleep(0.1)
    for by in (W1, KEEP2):
        for ref in ("refs/gitd/state", tip, "refs/gitd/kept/1/" + head, "refs/gitd/peers/x/heads/main", "refs/GitD/x"):
            refused(by, f"+HEAD~1:{ref}", word="")
def keeper_endpoints():
    n = [("Content-Type", "application/x-gitd-notify")]
    assert http_("/_gitd/repos", KEEP2)[0] == 200; assert http_("/_gitd/repos", W1)[0] == 404; assert http_("/_gitd/repos", [])[0] == 404
    assert http_("/_gitd/notify", W1 + n, "POST", b"a")[0] == 404; assert http_("/_gitd/notify", KEEP2 + [("Content-Type", "text/plain")], "POST", b"a")[0] == 415
    assert http_("/_gitd/notify", n, "POST", b"a", host=(f"localhost:{LOCAL}",), at=LOCAL)[0] == 404
    assert http_("/_gitd/notify", who("100.0.0.5", {"access": "keeper", "repos": ["a"]}) + n, "POST", b".secrets")[0] == 404
    assert http_("/_gitd/notify", KEEP2 + n, "POST", b".secrets")[0] == 200
def secret_store():
    import re; route = re.search(r'SECRET_ROUTE: str = "([^"]+)"', (pathlib.Path(__file__).resolve().parent.parent / "sync.blood").read_text())[1]
    missing = http_(info("nope"), W1)
    for by in (W1, who("100.0.0.5", {"access": "keeper", "repos": ["*"]}), []): assert http_(info(route), by) == missing, by
    assert http_(info(route), [], host=(f"localhost:{LOCAL}",), at=LOCAL)[0] == 404
    assert http_(info(route, "receive"), KEEP2)[0] == 404; assert http_(f"/{route}/git-receive-pack", KEEP2 + [("Content-Type", "application/x-git-receive-pack-request")], "POST", b"0000")[0] == 404
def a_keeper_on_the_local_port():
    """Another keeper over an SSH tunnel says so with a header; ordinary local clients see nothing internal."""
    here, link = (f"localhost:{LOCAL}",), [("X-Gitd-Peer", "1")]; local = f"http://localhost:{LOCAL}/a"
    import re; route = re.search(r'SECRET_ROUTE: str = "([^"]+)"', (pathlib.Path(__file__).resolve().parent.parent / "sync.blood").read_text())[1]
    assert "refs/gitd/state" in git("-c", "http.extraHeader=X-Gitd-Peer: 1", "ls-remote", local) and "refs/gitd" not in git("ls-remote", local)
    n = [("Content-Type", "application/x-gitd-notify")]
    assert http_("/_gitd/notify", link + n, "POST", b"a", host=here, at=LOCAL)[0] == 200
    for host in (("evil.example",), (OWN,)): assert http_("/_gitd/repos", link, host=host, at=LOCAL)[0] in (400, 403), host
    # On the tailnet port the header gives nothing.
    assert "refs/gitd" not in git("ls-remote", URL, by=W1 + link); assert http_("/_gitd/repos", W1 + link)[0] == 404; assert http_("/_gitd/notify", W1 + link + n, "POST", b"a")[0] == 404
    assert http_(info(route), W1 + link)[0] == 404; assert http_(info(route, "receive"), link, host=here, at=LOCAL)[0] == 404
def keeper_may_do_the_rest():
    # unsafe-push is for this machine only: even another keeper cannot rewrite the default branch.
    refused(KEEP2, "--force", "HEAD~1:refs/heads/main", word="default branch")
    git("push", "-f", URL, "HEAD:refs/heads/agent/w1/z", "HEAD:refs/tags/v3", cwd=WORK, by=KEEP2); assert "refs/tags/v3" in refs()
    refused(KEEP2, "HEAD:refs/heads/conflict/keep2/main")

(ROOT / "config").write_text(f"role = keeper\nlocal_port = {LOCAL}\ntailnet_port = {TAIL}\nunsafe-push.a = yes\n")
for r in ("a", "b", "team-x"): subprocess.run([GITD, "init", r], env=ENV, check=True, capture_output=True)
server = subprocess.Popen([GITD, "serve"], env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL if not os.environ.get("KEEP") else None)
try:
    for _ in range(100):
        try: socket.create_connection(("127.0.0.1", TAIL), 1).close(); break
        except OSError: time.sleep(0.1)
    WORK = TMP / "work"; git("init", "-q", "-b", "main", WORK); url = f"http://localhost:{LOCAL}/a"
    for i in range(3): git("commit", "-q", "--allow-empty", "-m", str(i), cwd=WORK)
    git("tag", "v1", cwd=WORK); git("push", "-q", url, "main", "v1", cwd=WORK)
    git("commit", "-q", "--allow-empty", "--amend", "-m", "again", cwd=WORK); git("push", "-qf", url, "main", cwd=WORK)
    for f in (host_must_be_ours, worker_branches, mixed_push_moves_only_the_allowed_branch, shared_machine_cannot_pose_as_ours, unknown_machine_reads_but_never_writes, broken_grants_give_nothing,
              read_only, hidden_repos_look_missing, internal_refs, keeper_endpoints, secret_store, a_keeper_on_the_local_port, keeper_may_do_the_rest): check(f)
    assert server.poll() is None, "server died"; print(f"{passed} passed")
finally:
    server.terminate(); server.wait(10); shutil.rmtree(TMP, ignore_errors=True) if not os.environ.get("KEEP") else print(TMP)
