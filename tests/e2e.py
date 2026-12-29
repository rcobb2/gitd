"""End-to-end checks: a real gitd binary driven by the installed git.

usage: python3 -I tests/e2e.py GITD_BINARY [REPO_TO_MIRROR ...]
"""
import hashlib, http.client, os, pathlib, random, shutil, signal, socket, subprocess, sys, tempfile, time, zlib

GITD = os.path.abspath(sys.argv[1]); MIRRORS = [os.path.abspath(p) for p in sys.argv[2:]]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="gitd-e2e-")); ROOT = TMP / "root"; ROOT.mkdir()
PORT = random.randint(20000, 40000); URL = f"http://localhost:{PORT}"
ENV = {"PATH": os.environ["PATH"], "HOME": str(TMP), "GITD_ROOT": str(ROOT), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
       **{f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}}
passed = 0
signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))

def run(*a, cwd=TMP, ok=True, inp=None):
    r = subprocess.run([str(x) for x in a], cwd=cwd, env=ENV, input=inp, capture_output=True, timeout=600)
    out = (r.stdout + r.stderr).decode(errors="replace")
    if ok is not None and (r.returncode == 0) != ok: raise AssertionError(f"{a} -> {r.returncode}\n{out[-3000:]}")
    return out
def git(*a, **k): return run("git", *a, **k)
def bare(n): return ROOT / "repos" / f"{n}.git"
def commit(d, name, text):
    (d / name).write_text(text); git("add", "-A", cwd=d); git("commit", "-qm", f"edit {name}", cwd=d); return git("rev-parse", "HEAD", cwd=d).strip()
def check(name, fn):
    global passed
    t = time.time(); fn(); passed += 1; print(f"ok   {name} ({time.time()-t:.1f}s)", flush=True)
def http_(method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20); c.putrequest(method, path, skip_host=True)
    h = {"Host": f"localhost:{PORT}", **(headers or {})}
    if body is not None: h["Content-Length"] = str(len(body))
    for k, v in h.items(): c.putheader(k, v)
    c.endheaders(body); r = c.getresponse(); return r.status, r.read()

def basics():
    run(GITD, "init", "a"); git("clone", "-q", f"{URL}/a.git", "w1"); w = TMP / "w1"
    commit(w, "f", "1\n"); git("push", "-q", "origin", "HEAD:main", cwd=w); git("clone", "-q", f"{URL}/a", "w2")
    for i in range(30): commit(w, f"f{i%7}", f"{i}\n" * (i + 1))
    git("tag", "-am", "v1", "v1", cwd=w); git("push", "-q", "--follow-tags", "origin", "HEAD:main", cwd=w)
    git("pull", "-q", cwd=TMP / "w2"); assert git("rev-parse", "HEAD", "v1^{}", cwd=TMP / "w2") == git("rev-parse", "HEAD", "HEAD", cwd=w)
    git("fsck", "--strict", cwd=bare("a"))
def rewrite():
    w = TMP / "w1"; old = git("rev-parse", "HEAD", cwd=w).strip(); git("reset", "-q", "--hard", "HEAD~3", cwd=w); commit(w, "g", "new\n")
    assert "rejected" in git("push", "origin", "HEAD:main", cwd=w, ok=False)
    git("push", "-qf", "origin", "HEAD:main", cwd=w)
    kept = git("for-each-ref", "--format=%(objectname)", "refs/gitd/kept", cwd=bare("a")); assert old in kept, "overwritten tip was not kept"
    assert "refs/gitd" not in git("ls-remote", f"{URL}/a"), "internal refs leaked"
    git("push", "-q", "origin", "HEAD:refs/heads/tmp", cwd=w); git("push", "-q", "origin", ":tmp", cwd=w); assert "tmp" not in git("ls-remote", f"{URL}/a")
    assert "default branch" in git("push", "origin", ":main", cwd=w, ok=False)
def default_branch():
    """The first branch of a new repo becomes its default, unless it is an agent's; then it is protected."""
    def head(r): return git("symbolic-ref", "HEAD", cwd=bare(r)).strip()
    w = TMP / "w1"
    for r in ("d1", "d2", "d3"): run(GITD, "init", r)
    git("push", "-q", f"{URL}/d1", "HEAD:refs/heads/dev/ui", cwd=w); assert head("d1") == "refs/heads/dev/ui"
    git("push", "-q", f"{URL}/d1", "HEAD:refs/heads/main", cwd=w); assert head("d1") == "refs/heads/dev/ui", "a default that exists must not change"
    assert "default branch" in git("push", f"{URL}/d1", ":dev/ui", cwd=w, ok=False)
    assert "default branch" in git("push", "-f", f"{URL}/d1", "HEAD~1:dev/ui", cwd=w, ok=False)
    git("push", "-q", f"{URL}/d2", "HEAD:refs/heads/agent/a/b/c", cwd=w); assert head("d2") == "refs/heads/main"
    git("push", "-q", f"{URL}/d2", "HEAD:refs/heads/x", "HEAD:refs/heads/master", cwd=w); assert head("d2") == "refs/heads/master"
    git("push", "-q", f"{URL}/d3", "HEAD:refs/heads/x", "HEAD:refs/heads/y", cwd=w); assert head("d3") == "refs/heads/main"
    assert run(GITD, "default", "d3", "y").strip() == "y" == run(GITD, "default", "d3").strip()
    assert "no such branch" in run(GITD, "default", "d3", "nope", ok=False); run(GITD, "default", "d3", "../x", ok=False); assert head("d3") == "refs/heads/y"
    git("clone", "-q", f"{URL}/d3", "d3w"); assert git("branch", "--show-current", cwd=TMP / "d3w").strip() == "y"
def shallow():
    w = TMP / "w1"; git("checkout", "-qb", "topic", cwd=w); [commit(w, "t", f"{i}\n") for i in range(3)]; git("push", "-q", "origin", "topic", cwd=w); git("checkout", "-q", "-", cwd=w)
    git("clone", "-q", "--depth=1", f"{URL}/a", "s1"); assert git("rev-list", "--count", "HEAD", cwd=TMP / "s1").strip() == "1"
    git("clone", "-q", "--single-branch", "--branch=topic", "--shallow-exclude=main", f"{URL}/a", "s2"); assert git("rev-list", "--count", "HEAD", cwd=TMP / "s2").strip() == "3"
    s = TMP / "s1"; commit(s, "shallow", "x\n"); git("push", "-q", "origin", "HEAD:from-shallow", cwd=s); git("fsck", cwd=bare("a"))
    git("fetch", "-q", "--unshallow", cwd=s); assert not (s / ".git/shallow").exists(); git("fsck", "--strict", cwd=s)
    git("clone", "-q", "--filter=blob:none", f"{URL}/a", "s3"); git("fsck", cwd=TMP / "s3")
    git("clone", "-q", "--filter=blob:none", "--no-checkout", f"{URL}/a", "s4"); assert "?" in git("rev-list", "--objects", "--missing=print", "HEAD", cwd=TMP / "s4")
def big():
    w = TMP / "w1"; (w / "blob").write_bytes(random.Random(1).randbytes(30 << 20)); git("add", "-A", cwd=w); git("commit", "-qm", "big", cwd=w)
    git("push", "-q", "origin", "HEAD:big", cwd=w); git("clone", "-q", "--branch=big", f"{URL}/a", "w3"); assert (TMP / "w3/blob").read_bytes() == (w / "blob").read_bytes()
def many_haves():
    w = TMP / "w1"; git("checkout", "-q", "--orphan", "side", cwd=w)
    inp = "".join(f"commit refs/heads/side\ncommitter t <t@example.com> {1700000000+i} +0000\ndata 1\nx\nM 644 inline n\ndata <<E\n{i}\nE\n\n" for i in range(3000)); git("fast-import", "--quiet", "--force", cwd=w, inp=inp.encode())
    git("fetch", "-q", "origin", cwd=w); git("push", "-q", "origin", "refs/heads/side:refs/heads/side", cwd=w); git("fetch", "-q", "origin", "side", cwd=TMP / "w2"); git("fsck", "--strict", cwd=bare("a"))
def refused():
    get = "/a/info/refs?service=git-upload-pack"; v2 = {"Git-Protocol": "version=2"}
    assert http_("GET", get, v2)[0] == 200
    assert http_("GET", get, {**v2, "Host": "evil.example"})[0] == 403, "DNS rebinding"
    assert http_("GET", get, {**v2, "Host": "localhost.evil.example"})[0] == 403
    assert http_("GET", "/nope/info/refs?service=git-upload-pack", v2)[0] == 404
    for p in ("/../a", "/%2e%2e/a", "/a%2f..%2fa", "/.git", "/a.git/config", "/a/objects/info/packs", "/"): assert http_("GET", p + "/info/refs?service=git-upload-pack", v2)[0] in (400, 404), p
    assert http_("POST", "/a/git-receive-pack", {"Content-Type": "text/plain"}, b"0000")[0] == 415, "cross-site form post"
    assert b"version 2" in http_("GET", get)[1]
    before = git("show-ref", cwd=bare("a")); z = "0" * 40; ct = {"Content-Type": "application/x-git-receive-pack-request"}
    def push_raw(ref, new, pack): 
        l = f"{z} {new} {ref}\0report-status\n".encode(); return http_("POST", "/a/git-receive-pack", ct, b"%04x" % (len(l) + 4) + l + b"0000" + pack)[1]
    empty = b"PACK\0\0\0\2\0\0\0\0"; import hashlib; empty += hashlib.sha1(empty).digest(); tip = git("rev-parse", "refs/heads/main", cwd=bare("a")).strip()
    assert b"ng refs/heads/x missing" in push_raw("refs/heads/x", "1" * 40, empty), "missing objects accepted"
    for bad in ("refs/heads/../x", "HEAD", "refs/gitd/kept/1/x", "refs/heads/a.lock", "config"): assert b"\nng " in push_raw(bad, tip, empty).replace(b"00", b"\n00") or b"ng " in push_raw(bad, tip, empty), bad
    for junk in (b"", b"PACK", empty[:-1], empty + b"x", os.urandom(500)): assert b"unpack ok" not in push_raw("refs/heads/x", tip, junk)
    r = random.Random(7)
    for path, kind in (("/a/git-receive-pack", "receive"), ("/a/git-upload-pack", "upload")):
        for _ in range(150): http_("POST", path, {"Content-Type": f"application/x-git-{kind}-pack-request"}, r.randbytes(r.randint(0, 300)) if r.random() < .5 else b"0014command=ls-refs\n0001" + r.randbytes(40))
    assert git("show-ref", cwd=bare("a")) == before; assert not list((bare("a") / "gitd/tmp").glob("*")), "quarantine left behind"
def races():
    ws = [TMP / f"r{i}" for i in range(8)]; [git("clone", "-q", "--branch=main", "--single-branch", f"{URL}/a", w) for w in ws]
    for i, w in enumerate(ws): commit(w, f"race{i}", "x\n")
    ps = [subprocess.Popen(["git", "push", "-q", "origin", "HEAD:main"], cwd=w, env=ENV, stderr=subprocess.DEVNULL) for w in ws]; codes = [p.wait() for p in ps]
    assert codes.count(0) == 1, codes; git("fsck", "--strict", cwd=bare("a"))
def interrupted():
    w = TMP / "r0"; (w / "z").write_bytes(os.urandom(60 << 20)); git("add", "-A", cwd=w); git("commit", "-qm", "z", cwd=w)
    p = subprocess.Popen(["git", "push", "-q", "origin", "HEAD:cut"], cwd=w, env=ENV, stderr=subprocess.DEVNULL, start_new_session=True); time.sleep(1.2); os.killpg(p.pid, signal.SIGKILL); time.sleep(1.5)
    assert not list((bare("a") / "gitd/tmp").glob("*")); git("fsck", cwd=bare("a")); git("ls-remote", f"{URL}/a")
def loose():
    run(GITD, "init", "l"); git("clone", "-q", f"{URL}/l", "l1"); w = TMP / "l1"; commit(w, "f", "1\n"); git("push", "-q", "origin", "HEAD:main", cwd=w)
    b = bare("l"); new = git("commit-tree", "main^{tree}", "-p", "main", "-m", "by stock git", cwd=b).strip(); git("update-ref", "refs/heads/main", new, cwd=b)
    git("fetch", "-q", cwd=w); git("clone", "-q", f"{URL}/l", "l2"); assert git("rev-parse", "HEAD", cwd=TMP / "l2").strip() == new
def repack_during_push():
    w = TMP / "l1"; b = bare("l"); tip = commit(w, "k", "kept\n"); lock = b / "refs/heads/rp.lock"; lock.write_text(""); packs = lambda: set((b / "objects/pack").glob("*.pack")); before = packs()
    p = subprocess.Popen(["git", "push", "-q", "origin", "HEAD:rp"], cwd=w, env=ENV, stderr=subprocess.DEVNULL)
    while packs() == before and p.poll() is None: time.sleep(0.002)
    git("repack", "-adq", cwd=b); lock.unlink(); assert p.wait() == 0; git("cat-file", "-e", tip, cwd=b); git("fsck", "--strict", cwd=b); assert not list((b / "objects/pack").glob("*.keep"))
def delta_loop():
    """Two objects stored as deltas of each other, one of them already in the repo, must not make it unreadable."""
    b = bare("l"); victim = git("rev-parse", "main:f", cwd=b).strip(); old = b"1\n"
    def entry(kind, size, rest): return bytes([kind << 4 | size]) + rest   # sizes under 16 only
    def delta(base, src, dst): d = bytes([len(src), len(dst), len(dst)]) + dst; return entry(7, len(d), bytes.fromhex(base) + zlib.compress(d))
    def oid(kind, data): return hashlib.sha1(b"%s %d\0" % (kind, len(data)) + data).hexdigest()
    for i in range(6):
        new = b"n%d\n" % i; body = b"PACK\0\0\0\2\0\0\0\2" + delta(victim, old, new) + delta(oid(b"blob", new), new, old); body += hashlib.sha1(body).digest()
        line = f"{'0'*40} {oid(b'blob', new)} refs/tags/loop{i}\0report-status".encode()
        r = http_("POST", "/l/git-receive-pack", {"Content-Type": "application/x-git-receive-pack-request"}, b"%04x" % (len(line) + 4) + line + b"0000" + body)[1]
        assert b"unpack ok" not in r, r
    assert git("cat-file", "blob", victim, cwd=b) == "1\n"; git("fsck", "--strict", cwd=b)
def maintenance():
    # Stock git moves objects and refs between files while gitd serves them. The extra ref gets a new
    # commit every round, so that each repack writes a pack under a new name and unlinks the old one.
    run(GITD, "init", "mt"); git("clone", "-q", f"{URL}/mt", "mt1"); w = TMP / "mt1"; b = bare("mt"); commit(w, "f", "1\n")
    git("push", "-q", "origin", "HEAD:main", *[f"HEAD:refs/heads/b{i}" for i in range(40)], cwd=w)
    stable = lambda: [l for l in git("ls-remote", f"{URL}/mt").splitlines() if "churn" not in l]; want = stable(); stop = TMP / "stop"; assert len(want) == 42
    loop = subprocess.Popen(["sh", "-c", f"i=0; while [ ! -e {stop} ]; do i=$((i+1)); git update-ref refs/heads/churn $(git commit-tree 'main^{{tree}}' -m $i); git repack -adq; done"], cwd=b, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for i in range(600):
            assert stable() == want, "refs changed during maintenance"
            if i % 100 == 0: git("clone", "-q", "--mirror", f"{URL}/mt", f"mt-{i}"); git("fsck", "--full", cwd=TMP / f"mt-{i}")
    finally: stop.touch(); loop.wait(120)
def mirror(src):
    def go():
        n = "m" + str(MIRRORS.index(src)); git("clone", "-q", "--mirror", "--no-local", src, n + ".src"); s = TMP / (n + ".src"); run(GITD, "init", n)
        t = time.time(); git("push", "-q", f"{URL}/{n}", "refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*", cwd=s); t1 = time.time()
        git("clone", "-q", "--mirror", f"{URL}/{n}", n + ".out"); t2 = time.time(); o = TMP / (n + ".out")
        assert git("show-ref", "--heads", cwd=o) == git("show-ref", "--heads", cwd=s); git("fsck", cwd=o)
        size = sum(f.stat().st_size for f in (o / "objects/pack").glob("*.pack")) >> 20; b = git("for-each-ref", "--count=1", "--sort=-committerdate", "--format=%(refname:short)", "refs/heads", cwd=s).strip()
        t3 = time.time(); git("clone", "-q", "--depth=1", "--branch", b, f"{URL}/{n}", n + ".one"); print(f"     {os.path.basename(src)}: push {t1-t:.1f}s, clone {t2-t1:.1f}s ({size} MB), depth-1 {time.time()-t3:.1f}s")
    return go

server = subprocess.Popen([GITD, "serve"], env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL if not os.environ.get("KEEP") else None) if (ROOT / "config").write_text(f"local_port = {PORT}\nunsafe-push.a = yes\n") else None
try:
    for _ in range(100):
        try: socket.create_connection(("127.0.0.1", PORT), 1).close(); break
        except OSError: time.sleep(0.1)
    for f in (basics, rewrite, default_branch, shallow, big, many_haves, refused, races, interrupted, loose, repack_during_push, delta_loop, maintenance): check(f.__name__, f)
    for m in MIRRORS: check("mirror " + os.path.basename(m), mirror(m))
    assert server.poll() is None, "server died"; print("     peak memory", [l for l in open(f"/proc/{server.pid}/status") if "VmHWM" in l][0].split()[1:])
    server.send_signal(signal.SIGTERM); assert server.wait(10) == 0; passed += 1
    print(f"{passed} passed")
finally:
    server.kill(); shutil.rmtree(TMP, ignore_errors=True) if not os.environ.get("KEEP") else print(TMP)
