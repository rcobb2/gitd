"""Black-box checks of `gitd worker`, `result` and `watch` against a real `gitd serve`.

usage: python3 -I tests/worker.py GITD_BINARY [CASE ...]
The secrets case needs age and age-keygen on PATH, and is reported as skipped without them.
"""
import json, os, pathlib, random, select, shutil, signal, socket, subprocess, sys, tempfile, threading, time

WINDOWS = os.name == "nt"
if WINDOWS:
    # Forward slashes, so that the paths can go into the `sh` scripts run as workers' commands.
    class Path(type(pathlib.Path())):
        def __str__(self): return super().__str__().replace("\\", "/")
        # Files as the scripts here expect them, without Python turning \n into \r\n.
        def write_text(self, data, encoding=None, errors=None, newline="\n"): return super().write_text(data, encoding, errors, newline)
    pathlib.Path = Path
else: import pty

GITD = os.path.abspath(sys.argv[1]).replace(os.sep, "/"); ONLY = sys.argv[2:]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="gitd-workers-")); BIN = TMP / "bin"; BIN.mkdir()
if WINDOWS:
    shutil.copy(GITD, BIN / "gitd.exe")
    # Git's own `sh` and tools, which the commands run here are written for.
    SH_DIR = os.path.join(os.path.dirname(os.path.dirname(shutil.which("git"))), "usr", "bin")
    # And for gitd itself, which this process starts `sh` through.
    os.environ["PATH"] = f"{BIN}{os.pathsep}{os.environ['PATH']}{os.pathsep}{SH_DIR}"
else: (BIN / "gitd").symlink_to(GITD)
def free_ports():
    while True:
        p = random.randint(20000, 40000)
        try:
            for q in (p, p + 1):
                with socket.socket() as s: s.bind(("127.0.0.1", q))
            return p
        except OSError: pass
PORT = free_ports()
BASE = dict(os.environ) if WINDOWS else {}
ENV = {**BASE, "PATH": os.environ["PATH"] if WINDOWS else f"{BIN}:{os.environ['PATH']}", "HOME": str(TMP), "USERPROFILE": str(TMP),
       "TEMP": str(TMP), "TMP": str(TMP), "TMPDIR": str(TMP), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
       "GITD_UNTESTED_SERVE": "1",
       **{f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}}
KEEPER, A, B = TMP / "keeper", TMP / "alpha", TMP / "beta"
REPO = KEEPER / "repos" / "proj.git"
server = None; procs = []
signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
# A job started with `&` ignores Ctrl-C, and so would everything started from here.
signal.signal(signal.SIGINT, signal.default_int_handler)

PWD = "pwd -W" if WINDOWS else "pwd"  # MSYS `pwd` alone gives a path only MSYS knows
def run(*a, cwd=TMP, code=0, inp=None, env=None):
    r = subprocess.run([str(x) for x in a], cwd=cwd, env={**ENV, **(env or {})}, input=inp, capture_output=True, timeout=180)
    if code is not None: assert r.returncode == code, f"{a} -> {r.returncode}, wanted {code}\n{r.stdout.decode(errors='replace')[-2000:]}\n{r.stderr.decode(errors='replace')[-3000:]}"
    r.out, r.err = r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")
    return r
def git(*a, **k): return run("git", *a, **k).out.strip()
def wk(root, *a, **k): return run(GITD, "--root", root, "worker", *a, **k)
def js(r): return json.loads(r.out)
def start(root, *a, **k): return js(wk(root, "start", "proj", "--json", *a, **k))
# The whole tree at once, as a crash of the machine or of its terminal would take it.
def kill_tree(p):
    if WINDOWS: subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    else: os.killpg(p.pid, signal.SIGKILL)
def spawn(*a, **k):
    p = subprocess.Popen([str(x) for x in a], env=ENV, cwd=TMP, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, **k)
    procs.append(p); return p
def until(what, fn, secs=30):
    end = time.time() + secs
    while time.time() < end:
        if (v := fn()): return v
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")
def on_keeper(ref): return run("git", "rev-parse", "-q", "--verify", ref, cwd=REPO, code=None).out.strip()
def show(ref, path): return git("show", f"{ref}:{path}", cwd=REPO)
def saved(w): return f"refs/heads/{w['branch'].rsplit('/', 1)[0]}/_saved"
def ps(root): return js(wk(root, "ps", "--json"))
def leftovers(root):
    work = root / "work" / "proj"
    dirs = [p.name for p in work.iterdir() if p.is_dir() and p.name != "store.git"] if work.exists() else []
    store = work / "store.git"
    if not store.exists(): return dirs
    trees = git("worktree", "list", "--porcelain", cwd=store).count("worktree ") - 1
    return dirs + git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=store).split() + ["worktree"] * trees

def serve():
    global server
    server = subprocess.Popen([GITD, "--root", str(KEEPER), "serve"], env=ENV, stdout=subprocess.PIPE, stderr=open(TMP / "serve.log", "ab"))
    assert b"serving" in server.stdout.readline()
def stop():
    server.terminate(); server.wait(10)

def setup():
    for root, text in ((KEEPER, f"role = keeper\nlocal_port = {PORT}\ntailnet_port = {PORT+1}\nnode = keep\n"),
                       (A, f"node = alpha\npeer = k=http://localhost:{PORT}\n"), (B, f"node = beta\npeer = k=http://localhost:{PORT}\n")):
        root.mkdir(); (root / "config").write_text(text)
    run(GITD, "--root", KEEPER, "init", "proj"); serve()
    seed = TMP / "seed"; git("clone", "-q", f"http://localhost:{PORT}/proj", seed)
    for i in range(5):
        (seed / "shared.txt").write_text(f"line {i}\n"); (seed / f"f{i}").write_text(f"{i}\n"); git("add", "-A", cwd=seed); git("commit", "-qm", f"c{i}", cwd=seed)
    (seed / ".gitignore").write_text("*.o\n"); git("add", "-A", cwd=seed); git("commit", "-qm", "ignore", cwd=seed); git("push", "-q", "origin", "HEAD:main", cwd=seed)

def lifecycle():
    r = wk(A, "start", "proj", "--task", "Fix the thing")
    co = pathlib.Path(r.out.strip()); assert co.is_dir() and r.out == f"{co}\n", r.out
    assert git("rev-list", "--count", "HEAD", cwd=co) == "1", "start is not shallow"
    (co / "new").write_text("x\n")
    assert ps(A)[0]["state"] == "saved"
    assert wk(A, "path", cwd=co).out.strip() == str(co)
    assert "6 commits" in wk(A, "history", cwd=co).out and git("rev-list", "--count", "HEAD", cwd=co) == "6"
    (co / "keep.o").write_text("o\n")
    wk(A, "close", cwd=co); assert not co.exists() and leftovers(A) == []
    assert "removed_refs" in js(wk(A, "sweep", "proj", "--json"))
    w = start(A, "--task", "two", "--base", "main")["worker"]
    c = js(wk(A, "close", w["id"], "--json")); assert c["removed"] is True
    probe = TMP / "probe"
    r = wk(A, "start", "proj", "--task", "cmd", "--", "sh", "-c",
           f'{PWD} > {probe}; echo "$GITD_WORKER $GITD_REPO $GITD_BRANCH" >> {probe}; echo c > made; git add made; git commit -qm made; echo u > untracked; echo out; exit 3', code=3)
    assert r.out == "out\n", r.out
    where, ids = probe.read_text().splitlines(); wid, repo, branch = ids.split()
    assert repo == "proj" and branch.startswith(f"agent/alpha/{wid}/") and where.endswith(wid)
    assert not pathlib.Path(where).exists() and leftovers(A) == [] and ps(A) == []
    assert show(branch, "made") == "c" and show(f"agent/alpha/{wid}/_saved", "untracked") == "u"
    r = wk(A, "start", "proj", "--json", "--", "sh", "-c", "echo noise; true", code=1 if WINDOWS else 0)
    if WINDOWS: assert "cannot be run with --secret or --json" in r.err and leftovers(A) == [], r.err
    else: assert js(r)["status"] == 0 and js(r)["close"]["removed"] and "noise" in r.err
    r = wk(A, "start", "proj", "--", "/no/such/program", code=127); assert leftovers(A) == [], r.err

def usage():
    for bad in ((), ("start",), ("start", "proj", "--nope"), ("start", "proj", "--"), ("open", "proj"), ("start", "proj", "--secret", "X"), ("close", "a", "b"), ("frob",)):
        wk(A, *bad, code=2)
    for bad in (("close", "nope"), ("start", "absent"), ("resume", "proj", "nobody")):
        r = wk(A, *bad, "--json", code=1); assert r.out == "" and r.err.startswith("gitd: "), r.err
    run(GITD, "--root", A, "result", "add", code=2); run(GITD, "--root", A, "watch", code=2); run(GITD, "--root", A, "watch", "proj", "--timeout", "x", code=2)
    assert "usage: gitd worker" in wk(A, "help").err

def crash_and_reap():
    probe = TMP / "crash"
    p = spawn(GITD, "--root", A, "worker", "start", "proj", "--task", "crash", "--", "sh", "-c",
              f"echo precious > p; git add p; git commit -qm precious; echo loose > l; {PWD} > {probe}; exec sleep 60")
    until("the command", lambda: probe.exists() and probe.read_text())
    co = pathlib.Path(probe.read_text().strip()); assert ps(A)[0]["state"] == "running"
    assert js(wk(A, "reap", "--json")) == [], "reaped a running worker"
    wk(A, "close", co.name, code=1); assert co.exists()
    kill_tree(p); p.wait(10)
    until("the orphan", lambda: ps(A)[0]["state"] == "orphan", 10)
    w = ps(A)[0]; reaped = js(wk(A, "reap", "--json"))
    assert len(reaped) == 1 and reaped[0]["removed"], reaped
    assert leftovers(A) == [] and show(w["branch"], "p") == "precious" and show(saved(w), "l") == "loose"

def resume_elsewhere():
    w = start(A, "--task", "handover")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    (co / "done").write_text("d\n"); git("add", "done", cwd=co); git("commit", "-qm", "done", cwd=co)
    (co / "staged").write_text("s\n"); git("add", "staged", cwd=co); (co / "shared.txt").write_text("edited\n"); (co / "scratch").write_text("u\n")
    status = git("status", "--porcelain", cwd=co)
    wk(A, "note", "--set", "parser is half done", cwd=co)
    assert wk(A, "note", w["id"]).out == "parser is half done\n"
    r = js(wk(B, "resume", "proj", w["id"], "--json")); there = pathlib.Path(r["dir"])
    assert str(there).startswith(str(B)) and r["resumed"]["worker"]["branch"].startswith("agent/beta/")
    assert git("status", "--porcelain", cwd=there) == status, (status, git("status", "--porcelain", cwd=there))
    assert wk(B, "note", cwd=there).out == "parser is half done\n"
    assert git("log", "-1", "--format=%s", cwd=there) == "done" and git("merge-base", "HEAD", "origin/main", cwd=there)
    wk(B, "close", r["resumed"]["worker"]["id"]); wk(A, "close", w["id"])
    r = wk(B, "resume", "proj", w["branch"], "--", "sh", "-c", "cat done scratch"); assert r.out == "d\nu\n", r.out
    assert leftovers(A) == [] and leftovers(B) == []

def parallel():
    root = TMP / "gamma"; root.mkdir(); (root / "config").write_text(f"node = gamma\npeer = k=http://localhost:{PORT}\n")
    ps_ = [spawn(GITD, "--root", root, "worker", "start", "proj", "--task", f"job {i}", "--", "sh", "-c",
                 f"echo {i} > job{i}; git add -A; git commit -qm job{i}; printf '%s' \"$GITD_BRANCH\" > {TMP}/branch{i}") for i in range(10)]
    for p in ps_:
        out, err = p.communicate(timeout=180); assert p.returncode == 0, err.decode()
    for i in range(10): assert show((TMP / f"branch{i}").read_text(), f"job{i}") == str(i)
    assert leftovers(root) == [] and ps(root) == []

def vanishing_records():
    """Listing workers must not fail because another one finishes meanwhile."""
    root = TMP / "vanish"; root.mkdir(); (root / "config").write_text(f"node = vanish\npeer = k=http://localhost:{PORT}\n")
    run(GITD, "--root", root, "worker", "start", "proj", "--task", "stays"); d = root / "work/proj"; real = next(d.glob("*.json")).read_text(); stop = threading.Event()
    def churn(n):
        while not stop.is_set(): (d / f"gone-{n}.tmp").write_text(real); os.rename(d / f"gone-{n}.tmp", d / f"gone-{n}.json"); os.unlink(d / f"gone-{n}.json")
    ts = [threading.Thread(target=churn, args=(i,)) for i in range(4)]; [t.start() for t in ts]
    try:
        for _ in range(150): run(GITD, "--root", root, "worker", "ps")
    finally: stop.set(); [t.join() for t in ts]

def sweep_after_plain_fetch():
    """A plain `git fetch` adds origin/HEAD, a symbolic ref; sweep must remove it and not its target."""
    root = TMP / "sweep"; root.mkdir(); (root / "config").write_text(f"node = sweep\npeer = k=http://localhost:{PORT}\n")
    d = run(GITD, "--root", root, "worker", "start", "proj", "--task", "t").out.strip().splitlines()[-1]
    run("git", "fetch", "-q", cwd=d); run("git", "remote", "set-head", "origin", "-a", cwd=d); run(GITD, "--root", root, "worker", "close", cwd=d); run(GITD, "--root", root, "worker", "sweep", "proj")
    store = root / "work/proj/store.git"; assert git("for-each-ref", cwd=store) == "" and not (store / "refs/remotes/origin/HEAD").exists()

def autosave():
    probe, stopf = TMP / "auto", TMP / "auto.stop"
    script = (f'printf %s "$GITD_BRANCH" > {probe}; i=0; while [ ! -e {stopf} ]; do i=$((i+1)); echo $i > counter; '
              'echo $i >> log; git add log; git commit -qm "step $i"; sleep 0.05; done')
    p = spawn(GITD, "--root", A, "worker", "start", "proj", "--task", "auto", "--autosave", "1", "--", "sh", "-c", script)
    branch = until("the command", lambda: probe.exists() and probe.read_text())
    ref = f"refs/heads/{branch.rsplit('/', 1)[0]}/_saved"
    seen = set()
    until("three automatic saves", lambda: seen.add(on_keeper(ref)) or len(seen - {""}) >= 3, 40)
    assert on_keeper(branch) == "", "an automatic save pushed the branch"
    assert p.poll() is None, p.stderr.read()
    stopf.write_text("")
    out, err = p.communicate(timeout=60); assert p.returncode == 0 and b"index.lock" not in err, err.decode()
    assert show(branch, "log").splitlines()[:3] == ["1", "2", "3"] and leftovers(A) == []
    probe.unlink(); stopf.unlink()
    p = spawn(GITD, "--root", A, "worker", "start", "proj", "--autosave", "0", "--", "sh", "-c", f'printf %s "$GITD_BRANCH" > {probe}; echo x > x; while [ ! -e {stopf} ]; do sleep 0.1; done')
    branch = until("the command", lambda: probe.exists() and probe.read_text()); time.sleep(2.5)
    ref = f"refs/heads/{branch.rsplit('/', 1)[0]}/_saved"; assert on_keeper(ref) == "", "--autosave 0 saved"
    stopf.write_text(""); p.communicate(timeout=60); assert show(ref, "x") == "x"

def keeper_down():
    w = start(A, "--task", "offline")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    (co / "c").write_text("c\n"); git("add", "c", cwd=co); git("commit", "-qm", "offline", cwd=co); (co / "d").write_text("d\n")
    probe, go = TMP / "down", TMP / "down.go"
    p = spawn(GITD, "--root", A, "worker", "start", "proj", "--task", "midrun", "--", "sh", "-c",
              f'echo m > m; printf %s "$GITD_BRANCH" > {probe}; while [ ! -e {go} ]; do sleep 0.1; done')
    branch = until("the command", lambda: probe.exists() and probe.read_text())
    stop()
    try:
        r = wk(A, "close", w["id"], code=1); assert co.exists() and (co / "d").read_text() == "d\n", r.err
        go.write_text(""); out, err = p.communicate(timeout=60); assert p.returncode == 1, err.decode()
        states = {x["task"]: x["state"] for x in ps(A)}; assert states == {"offline": "saved", "midrun": "orphan"}, states
        wk(A, "reap", code=1); assert len(ps(A)) == 2
        r = wk(A, "start", "proj", code=1); assert len(ps(A)) == 2, r.err
    finally: serve()
    wk(A, "reap"); wk(A, "close", w["id"])
    assert leftovers(A) == [] and show(w["branch"], "c") == "c" and show(saved(w), "d") == "d"
    assert show(f"{branch.rsplit('/', 1)[0]}/_saved", "m") == "m"

def subagents():
    parent = start(A, "--task", "parent")["worker"]; pco = pathlib.Path(wk(A, "path", parent["id"]).out.strip())
    (pco / "p").write_text("p\n"); git("add", "p", cwd=pco); git("commit", "-qm", "parent", cwd=pco)
    child = start(A, "--from", parent["id"], "--task", "child")["worker"]; cco = pathlib.Path(wk(A, "path", child["id"]).out.strip())
    assert (cco / "p").read_text() == "p\n" and child["parent"] == parent["id"]
    (cco / "shared.txt").write_text("child\n"); git("commit", "-qam", "child edit", cwd=cco)
    (pco / "shared.txt").write_text("parent\n"); git("commit", "-qam", "parent edit", cwd=pco)
    before = git("rev-parse", "HEAD", cwd=pco), git("rev-parse", "HEAD", cwd=cco)
    r = js(wk(A, "finish", "--into-parent", "--json", cwd=cco, code=1))
    assert not r["merged"] and r["conflicts"] == ["shared.txt"], r
    assert (git("rev-parse", "HEAD", cwd=pco), git("rev-parse", "HEAD", cwd=cco)) == before and git("status", "--porcelain", cwd=pco) == ""
    wk(A, "close", child["id"]); wk(A, "close", parent["id"])
    keeper_of = start(A, "--task", "parent")["worker"]; pco = pathlib.Path(wk(A, "path", keeper_of["id"]).out.strip())
    child = start(A, "--from", keeper_of["id"])["worker"]; cco = pathlib.Path(wk(A, "path", child["id"]).out.strip())
    (cco / "d").mkdir(); (cco / "d" / "x.o").write_text("child"); (cco / "y.o").write_text("child"); git("add", "-f", "d/x.o", "y.o", cwd=cco); git("commit", "-qm", "objects", cwd=cco)
    (pco / "d").write_text("parent"); (pco / "y.o").write_text("parent")
    r = js(wk(A, "finish", "--into-parent", "--json", cwd=cco, code=1))
    assert not r["merged"] and sorted(r["conflicts"]) == ["d", "y.o"] and (pco / "y.o").read_text() == "parent" and (pco / "d").read_text() == "parent", r
    (pco / "d").unlink(); (pco / "y.o").unlink(); wk(A, "finish", "--into-parent", cwd=cco); assert (pco / "y.o").read_text() == "child"
    wk(A, "close", keeper_of["id"])
    # The way an agent does it, from inside its own command: cwd picks the child over GITD_WORKER.
    probe = TMP / "sub"
    script = ('set -e; child=$(gitd worker start proj --from "$GITD_WORKER" --task sub); (cd "$child"; echo s > sub.txt; git add sub.txt; '
              f'git commit -qm sub-work; gitd worker finish --into-parent); test "$(cat sub.txt)" = s; printf %s "$GITD_BRANCH" > {probe}')
    wk(A, "start", "proj", "--task", "lead", "--", "sh", "-c", script)
    assert show(probe.read_text(), "sub.txt") == "s" and leftovers(A) == [] and ps(A) == []

# Windows delivers Ctrl-C to everything attached to a console, so what is to get it runs in a
# console of its own, and the key is sent from a process that joins that console.
CONSOLE = """import ctypes, subprocess, sys
k = ctypes.windll.kernel32
k.SetConsoleCtrlHandler(None, False)  # an inherited "ignore" would be passed on
stay = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)(lambda event: 1); k.SetConsoleCtrlHandler(stay, True)
child = subprocess.Popen(sys.argv[1:])
while True:
    try: sys.exit(child.wait())
    except KeyboardInterrupt: pass
"""
def spawn_terminal(*a):
    if not WINDOWS: return spawn(*a)
    (TMP / "console.py").write_text(CONSOLE)
    hidden = subprocess.STARTUPINFO(); hidden.dwFlags |= subprocess.STARTF_USESHOWWINDOW; hidden.wShowWindow = 0
    p = subprocess.Popen([sys.executable, str(TMP / "console.py"), *map(str, a)], env=ENV, cwd=TMP, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden)
    procs.append(p); return p
def press_ctrl_c(p, check=True):
    if not WINDOWS: return os.killpg(p.pid, signal.SIGINT)
    send = ("import ctypes, sys, time; k = ctypes.windll.kernel32; k.FreeConsole(); assert k.AttachConsole(int(sys.argv[1])); "
            "k.SetConsoleCtrlHandler(None, True); assert k.GenerateConsoleCtrlEvent(0, 0); time.sleep(0.5)")
    subprocess.run([sys.executable, "-c", send, str(p.pid)], check=check, capture_output=not check, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)

def ctrl_c_autosave():
    """A command that takes Ctrl-C in its stride, as agents do, goes on being saved."""
    probe, stopf = TMP / "intr", TMP / "intr.stop"
    (TMP / "agent.py").write_text(f"""import os, pathlib, signal, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
i = 0
while not os.path.exists(r"{stopf}"):
    i += 1; pathlib.Path("counter").write_text(str(i)); pathlib.Path(r"{probe}").write_text(os.environ["GITD_BRANCH"] + " " + str(i)); time.sleep(0.1)
""")
    p = spawn_terminal(GITD, "--root", A, "worker", "start", "proj", "--task", "intr", "--autosave", "1", "--", sys.executable, TMP / "agent.py")
    def step():
        words = probe.read_text().split() if probe.exists() else []
        return int(words[1]) if len(words) == 2 else 0
    until("the command", step)
    branch = probe.read_text().split()[0]; ref = f"refs/heads/{branch.rsplit('/', 1)[0]}/_saved"
    def saved_step():
        # An early save may come before the command has written anything.
        r = run("git", "show", f"{ref}:counter", cwd=REPO, code=None)
        return int(r.out) if r.returncode == 0 and r.out.strip() else 0
    until("an automatic save", saved_step, 60)
    time.sleep(1); press_ctrl_c(p); time.sleep(1); pressed = step()
    assert p.poll() is None, (p.returncode, p.stderr.read())
    until("an automatic save after Ctrl-C", lambda: saved_step() > pressed, 30)
    stopf.write_text(""); out, err = p.communicate(timeout=90)
    assert p.returncode == 0 and ps(A) == [] and leftovers(A) == [], (p.returncode, err.decode(errors="replace"))
    probe.unlink(); stopf.unlink()

def ctrl_c(extra=(), probe_name="pty"):
    probe = TMP / probe_name
    if WINDOWS:
        # A native program: Git's `sh`, without a terminal on stdin, takes no notice of Ctrl-C.
        (TMP / "sleeper.py").write_text(f"""import os, pathlib, time
pathlib.Path("half").write_bytes(b"half\\n"); pathlib.Path(r"{probe}").write_text(os.environ["GITD_BRANCH"])
time.sleep(60); pathlib.Path("late").write_text("late")
""")
        p = spawn_terminal(GITD, "--root", A, "worker", "start", "proj", "--task", "interrupt", *extra, "--", sys.executable, TMP / "sleeper.py")
        until("the command", lambda: probe.exists() and probe.read_text(), 60); time.sleep(0.5)
        # Impatiently: again and again while the work is being saved.
        end = time.time() + 45
        while p.poll() is None and time.time() < end:
            press_ctrl_c(p, check=False); time.sleep(0.1)
        out, err = p.communicate(timeout=30)
        assert p.returncode != 0, (p.returncode, err)
        return interrupted(probe, err)
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(GITD, [GITD, "--root", str(A), "worker", "start", "proj", "--task", "interrupt", *extra, "--", "sh", "-c",
                         f'echo half > half; printf %s "$GITD_BRANCH" > {probe}; sleep 60; echo not-reached > late'], ENV)
    seen = b""; done = None; sent = False; end = time.time() + 60
    while done is None and time.time() < end:
        if select.select([fd], [], [], 0.05)[0]:
            try: seen += os.read(fd, 4096)
            except OSError: time.sleep(0.05)
        if not sent and probe.exists() and probe.read_text():
            time.sleep(0.3); os.write(fd, b"\x03"); time.sleep(0.02); os.write(fd, b"\x03"); sent = True
        got, status = os.waitpid(pid, os.WNOHANG)
        if got: done = status
    if done is None: os.kill(pid, signal.SIGKILL); raise AssertionError(f"Ctrl-C did not end it: {seen!r}")
    assert os.WIFEXITED(done) and os.WEXITSTATUS(done) == 130, (done, seen)
    interrupted(probe, seen)

def interrupted(probe, seen):
    branch = probe.read_text()
    assert leftovers(A) == [] and ps(A) == [], seen
    assert show(f"{branch.rsplit('/', 1)[0]}/_saved", "half") == "half"
    assert on_keeper(f"{branch.rsplit('/', 1)[0]}/_saved:late") == ""

# Every process as (pid, command line with NULs between words, environment).
def processes():
    if sys.platform == "darwin":
        # `ps` prints both as one line, the environment only with -E: ask twice and compare.
        def listed(flags): return dict(l.strip().split(b" ", 1) for l in run("ps", flags, "-o", "pid=,command=").stdout.splitlines())
        bare, full = listed("-axww"), listed("-axEww")
        for pid, cmd in bare.items():
            if pid in full: yield pid.decode(), cmd.replace(b" ", b"\0"), full[pid][len(cmd):]
        return
    for proc in pathlib.Path("/proc").glob("[0-9]*"):
        try: cmd, env = (proc / "cmdline").read_bytes(), (proc / "environ").read_bytes()
        except OSError: continue
        yield proc.name, cmd, env

def secrets():
    value = "s3cr3t-" + os.urandom(12).hex()
    run(GITD, "--root", A, "secret", "init"); run(GITD, "--root", A, "secret", "set", "TOKEN", "--repo", "proj", inp=value.encode())
    probe, go = TMP / "sec", TMP / "sec.go"
    script = (f'echo "len=${{#TOKEN}} value=$TOKEN w=$GITD_WORKER r=$GITD_REPO"; test "$PWD" = "$(git rev-parse --show-toplevel)"; '
              f'git config --get remote.origin.url >/dev/null; echo x > x; printf %s "$GITD_BRANCH" > {probe}; while [ ! -e {go} ]; do sleep 0.1; done')
    p = spawn(GITD, "--root", A, "worker", "start", "proj", "--secret", "TOKEN", "--autosave", "1", "--", "sh", "-c", script)
    branch = until("the command", lambda: probe.exists() and probe.read_text())
    wid = branch.split("/")[2]; ref = f"refs/heads/agent/alpha/{wid}/_saved"
    assert ps(A)[0]["state"] == "running", ps(A)
    until("an automatic save", lambda: on_keeper(ref))
    helpers = []
    for pid, cmd, env in processes():
        if str(A).encode() not in cmd: continue
        assert value.encode() not in cmd, "a secret is in a command line"
        if b"autosave\0" in cmd or cmd.startswith(str(GITD).encode() + b"\0--root"):
            assert b"GITD_UNTESTED_SERVE=1" in env, f"cannot see the environment of {cmd!r}"
            helpers.append(pid); assert value.encode() not in env, f"a secret reached {cmd!r}"
    assert len(helpers) >= 2, helpers
    go.write_text(""); out, err = p.communicate(timeout=60)
    assert p.returncode == 0, err.decode()
    assert out.decode() == f"len={len(value)} value=*** w={wid} r=proj\n", out
    assert value.encode() not in out + err and leftovers(A) == []
    assert run("git", "grep", "-q", value, ref, branch, cwd=REPO, code=None).returncode == 1
    r = wk(A, "start", "proj", "--secret", "TOKEN", "--no-mask", "--", "sh", "-c", 'printf %s "$TOKEN"'); assert r.out == value, "--no-mask"
    r = wk(A, "start", "proj", "--secret", "ABSENT", "--", "true", code=127); assert leftovers(A) == [] and "ABSENT" in r.err, r.err

def secret_ctrl_c():
    value = "c7rlc-" + os.urandom(12).hex()
    if not (A / "secret").exists(): run(GITD, "--root", A, "secret", "init")
    run(GITD, "--root", A, "secret", "set", "HUSH", "--repo", "proj", inp=value.encode())
    ctrl_c(["--secret", "HUSH", "--autosave", "1"], "pty-secret")

def killed_git():
    """A git that a signal killed answered nothing: it is run again after a key press, and otherwise
    keeps the worker."""
    shim, mark = TMP / "shim", TMP / "shim.mark"; shim.mkdir()
    (shim / "git").write_text(f'#!/bin/sh\ncase "$*" in *"--end-of-options HEAD^{{commit}}"*) if [ ! -e {mark} ]; then : > {mark}; kill -$SHIM_SIG $$; fi;; esac\nexec {shutil.which("git")} "$@"\n')
    (shim / "git").chmod(0o755)
    for signame, code in (("INT", 0), ("TERM", 1)):
        w = start(A)["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
        (co / "c").write_text("c"); git("add", "c", cwd=co); git("commit", "-qm", "c", cwd=co); head = git("rev-parse", "HEAD", cwd=co)
        r = wk(A, "close", w["id"], code=code, env={"PATH": f"{shim}:{ENV['PATH']}", "SHIM_SIG": signame}); assert mark.exists(); mark.unlink()
        if code: assert co.exists() and "was killed" in r.out + r.err, (r.out, r.err); wk(A, "close", w["id"])
        assert on_keeper(w["branch"]) == head and not on_keeper(saved(w)), "the commits are not on the branch"

def results():
    w = start(A, "--task", "checks")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    (co / "r").write_text("r\n"); git("add", "r", cwd=co); git("commit", "-qm", "r", cwd=co); oid = git("rev-parse", "HEAD", cwd=co)
    run(GITD, "--root", A, "result", "add", "HEAD", "--name", "tests/linux", "--status", "fail", "--note", "2 failures\x1b[31m", cwd=co)
    run(GITD, "--root", A, "result", "add", "HEAD", "--name", "tests/linux", "--status", "pass", cwd=co)
    run(GITD, "--root", B, "result", "add", oid, "--name", "tests/linux", "--status", "fail", "--note", "beta says no\x1b[31m", "--repo", "proj")
    got = js(run(GITD, "--root", B, "result", "list", oid, "--repo", "proj", "--json"))
    assert [(x["machine"], x["worker"], x["status"]) for x in got] == [("alpha", w["id"], "pass"), ("beta", "manual", "fail")], got
    text = run(GITD, "--root", A, "result", "list", "HEAD", cwd=co).out
    assert "tests/linux" in text and "\x1b" not in text, repr(text)
    run(GITD, "--root", A, "result", "add", "HEAD", "--name", "../x", "--status", "pass", cwd=co, code=1)
    assert on_keeper("refs/heads/agent/alpha/_results") and on_keeper("refs/heads/agent/beta/_results")
    wk(A, "close", w["id"])

def watch():
    quiet = run(GITD, "--root", A, "watch", "proj", "--timeout", "3", "--json", code=3); assert quiet.out == "" and quiet.err == "", (quiet.out, quiet.err)
    typo = run(GITD, "--root", A, "watch", "porj", "--timeout", "5", "--json", code=3); assert typo.out == "" and typo.err.count("cannot read") == 1, typo.err
    p = spawn(GITD, "--root", B, "watch", "proj", "--ref", "agent/*", "--timeout", "12", "--json")
    time.sleep(1.5); w = start(A, "--task", "watched")["worker"]; wk(A, "close", w["id"])
    line = json.loads(p.stdout.readline())
    assert line["old"] == "" and line["ref"].startswith(f"refs/heads/agent/alpha/{w['id']}/") and len(line["new"]) == 40, line
    out, err = p.communicate(timeout=30); assert p.returncode == 3, err
    assert all("agent/" in json.loads(x)["ref"] for x in out.decode().splitlines())

def opened():
    git("push", "-q", "origin", "HEAD:refs/heads/topic", cwd=TMP / "seed")
    wk(A, "open", "proj", "topic", "--", "sh", "-c", "test \"$(git symbolic-ref --short HEAD)\" = topic && echo t > t && git add t && git commit -qm on-topic")
    assert show("refs/heads/topic", "t") == "t" and leftovers(A) == []
    r = wk(A, "start", "proj", "--", "sh", "-c", "echo TOKEN=1 > .env; git add .env; git commit -qm env; git checkout -q -b side; echo s > s; git add s; git commit -qm s; git checkout -q -", code=1)
    assert "looks like a secret" in r.err and "branch side" in r.err and "discard" in r.err, r.err
    w = ps(A)[0]; wk(A, "close", w["id"], code=1); wk(A, "close", w["id"], "--discard-local"); assert leftovers(A) == []

def named_branch():
    """--branch makes exactly that new branch, and the worker behaves like one on a shared branch."""
    w = start(A, "--branch", "team/fix-1", "--task", "named")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    assert w["branch"] == "team/fix-1" and git("symbolic-ref", "--short", "HEAD", cwd=co) == "team/fix-1"
    for name, why in (("team/fix-1", "already has a branch"), ("main", "already has a branch"), ("team", "could not create"), ("agent/alpha/x/y", "invalid name"), ("a..b", "invalid name"), ("team/_saved", "invalid name")):
        before = leftovers(A); r = wk(A, "start", "proj", "--branch", name, code=1); assert why in r.err, (name, r.err); assert leftovers(A) == before
    config = (KEEPER / "config").read_text(); (KEEPER / "config").write_text(config + "protect.proj = release/*\n"); stop(); serve()
    try:
        r = wk(A, "start", "proj", "--branch", "release/9", code=1); assert "could not create" in r.err and "protected" in r.err, r.err
        assert not git("for-each-ref", "refs/heads/release", cwd=REPO)
    finally: (KEEPER / "config").write_text(config); stop(); serve()
    (co / "one").write_text("1\n"); git("add", "one", cwd=co); git("commit", "-qm", "one", cwd=co); (co / "loose").write_text("l\n")
    saved = js(wk(A, "save", w["id"], "--json")); assert saved["branch_pushed"] and show("refs/heads/team/fix-1", "one") == "1"
    r = js(wk(A, "close", w["id"], "--json")); assert r["removed"] and w["id"] in r["keeper"], r
    back = js(wk(B, "resume", "proj", w["id"], "--json")); co = pathlib.Path(back["dir"])
    assert back["resumed"]["worker"]["branch"] == "team/fix-1" and (co / "loose").read_text() == "l\n"
    git("add", "loose", cwd=co); git("commit", "-qm", "two", cwd=co); wk(B, "close", co.name)
    assert show("refs/heads/team/fix-1", "loose") == "l" and leftovers(B) == []
    wk(A, "start", "proj", "--branch", "team/run", "--", "sh", "-c", "echo r > r; git add r; git commit -qm r; test \"$GITD_BRANCH\" = team/run")
    assert show("refs/heads/team/run", "r") == "r" and leftovers(A) == []
    racing = [spawn(GITD, "--root", A, "worker", "start", "proj", "--branch", "team/race", "--", "sleep", "1") for _ in range(4)]
    assert sorted(p.wait(60) for p in racing) == [0, 1, 1, 1] and leftovers(A) == []

def held(co, root=A, **expect):
    r = js(wk(root, "close", co.name, "--json", code=1))
    assert not r["removed"] and co.exists(), r
    for key, part in expect.items(): assert part in (r[key] if key == "reason" else " ".join(r[key])), (key, part, r)
    return r

def hidden_work():
    """Work that a snapshot cannot carry keeps the checkout and says where it is."""
    lib, seed = TMP / "lib", TMP / "seed"; git("init", "-q", "-b", "main", lib); (lib / "l").write_text("l\n"); git("add", "l", cwd=lib); git("commit", "-qm", "l", cwd=lib)
    allow = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow", "GIT_CONFIG_VALUE_0": "always"}
    git("checkout", "-q", "-B", "withsub", "origin/main", cwd=seed); git("submodule", "add", "-q", lib, "sub", cwd=seed, env=allow)
    git("commit", "-qm", "sub", cwd=seed); git("push", "-q", "origin", "withsub", cwd=seed); git("checkout", "-q", "-f", "main", cwd=seed)
    def fresh():
        w = start(A, "--base", "withsub")["worker"]; return pathlib.Path(wk(A, "path", w["id"]).out.strip())
    def repo(path):
        git("init", "-q", path); (path / "n").write_text("n\n"); git("add", "n", cwd=path); git("commit", "-qm", "n", cwd=path)
    co = fresh(); (co / "new").mkdir(); (co / "new" / "a").write_text("a"); (co / "new" / "run.o").write_text("o")
    (co / "kept.log").mkdir(); (co / "new" / ".gitignore").write_text("*.log\n"); (co / "new" / "x.log").write_text("precious")
    assert held(co, reason="ignored files")["ignored"] == ["new/x.log"]; (co / "new" / "x.log").unlink(); wk(A, "close", co.name)
    co = fresh(); (co / "sub" / "notes").write_text("n"); held(co, reason="not initialised"); (co / "sub" / "notes").unlink(); wk(A, "close", co.name)
    co = fresh(); git("submodule", "update", "--init", "-q", cwd=co, env=allow)
    (TMP / ".gitconfig").write_text("[status]\n\tshowUntrackedFiles = no\n")
    try: (co / "sub" / "new").write_text("n"); held(co, reason="nested git repository sub")
    finally: (TMP / ".gitconfig").unlink()
    (co / "sub" / "new").unlink()
    exclude = pathlib.Path(git("rev-parse", "--absolute-git-dir", cwd=co / "sub")) / "info" / "exclude"; exclude.parent.mkdir(exist_ok=True)
    exclude.write_text("*.data\n"); (co / "sub" / "r.data").write_text("r"); held(co, ignored="sub/r.data"); wk(A, "close", co.name, "--discard-ignored")
    # macOS file systems refuse names that are not UTF-8.
    # Windows allows neither.
    for name in () if WINDOWS else ("a\tb",) if sys.platform == "darwin" else ("a\tb", os.fsdecode(b"a\xffb")):
        co = fresh(); repo(co / name); held(co, reason="nested git repository"); shutil.rmtree(co / name); wk(A, "close", co.name)
    co = fresh(); (co / "td").mkdir(); (co / "td" / "f").write_text("f"); git("add", "td", cwd=co); git("commit", "-qm", "td", cwd=co); repo(co / "td")
    held(co, local="repository inside td"); wk(A, "close", co.name, "--discard-local")
    assert leftovers(A) == []

def removal():
    """Permissions, an interrupted removal and a vanished checkout neither strand nor lose work."""
    def fresh():
        w = start(A)["worker"]; return w, pathlib.Path(wk(A, "path", w["id"]).out.strip())
    w, co = fresh(); (co / "ro").mkdir(); (co / "ro" / "f").write_text("f"); (co / "ro").chmod(0o555)
    wk(A, "close", w["id"]); assert not co.exists() and show(saved(w), "ro/f") == "f"
    w, co = fresh(); (co / "locked").mkdir(); (co / "locked" / "f").write_text("f"); (co / "locked").chmod(0)
    try:
        for verb in ("save", "close"):
            r = wk(A, verb, w["id"], code=1); assert "cannot read part of the checkout" in r.out + r.err, (r.out, r.err)
    finally: (co / "locked").chmod(0o755)
    wk(A, "close", w["id"]); assert show(saved(w), "locked/f") == "f"
    # What a killed `worktree remove` leaves: the record says so and files are gone.
    w, co = fresh(); (co / "u").write_text("u"); wk(A, "save", w["id"])
    record = A / "work" / "proj" / f"{w['id']}.json"
    def interrupted():
        data = json.loads(record.read_text()); data["state"] = "closing"; record.write_text(json.dumps(data))
    interrupted(); (co / "u").unlink()
    r = wk(A, "save", w["id"], code=1); assert "close it to finish" in r.err and show(saved(w), "u") == "u", r.err
    (co / "later").write_text("later"); wk(A, "close", w["id"]); assert show(saved(w), "later") == "later"
    w, co = fresh(); (co / "u").write_text("u"); wk(A, "save", w["id"]); record = A / "work" / "proj" / f"{w['id']}.json"
    interrupted(); (co / "u").unlink()
    assert "interrupted" in wk(A, "close", w["id"]).out and not co.exists() and show(saved(w), "u") == "u"
    w, co = fresh(); (co / "only").write_text("only"); stop()
    try: wk(A, "close", w["id"], code=1)
    finally: serve()
    shutil.rmtree(co); wk(A, "close", w["id"]); assert show(saved(w), "only") == "only" and leftovers(A) == []

def shared_store():
    """One worker's close never deletes what another made, and waits for a git that is running."""
    def fresh():
        w = start(A)["worker"]; return w, pathlib.Path(wk(A, "path", w["id"]).out.strip())
    (a, ca), (b, cb) = fresh(), fresh()
    git("switch", "-q", "main", cwd=cb); (cb / "shared.txt").write_text("stashed by b\n"); git("stash", "push", "-q", "-m", "b-work", cwd=cb)
    (cb / "bm").write_text("b"); git("add", "bm", cwd=cb); git("commit", "-qm", "b-on-main", cwd=cb); git("switch", "-q", b["branch"], cwd=cb)
    git("switch", "-q", "main", cwd=ca); git("switch", "-q", a["branch"], cwd=ca)
    r = js(wk(A, "close", a["id"], "--discard-local", "--json"))
    assert r["removed"] and r["local"] == [] and len(r["notes"]) == 2, r
    assert "b-work" in git("stash", "list", cwd=cb) and git("log", "-1", "--format=%s", "main", cwd=cb) == "b-on-main"
    lock = pathlib.Path(git("rev-parse", "--absolute-git-dir", cwd=cb)) / "index.lock"; lock.write_text("")
    assert "git is running" in wk(A, "close", b["id"], "--discard-local", code=1).out and cb.exists()
    lock.unlink(); wk(A, "close", b["id"], "--discard-local")
    w, co = fresh(); (co / "x").write_text("1"); git("add", "x", cwd=co); git("commit", "-qm", "one", cwd=co); git("push", "-q", cwd=co)
    git("commit", "-q", "--amend", "-m", "amended", cwd=co)
    assert "git push --force-with-lease" in wk(A, "close", w["id"], code=1).out
    wk(A, "note", w["id"], "--set", "amended", code=1)
    git("push", "-q", "--force-with-lease", cwd=co); wk(A, "close", w["id"]); assert leftovers(A) == []

def detached():
    w = start(A, "--task", "detached")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    branch = git("branch", "--show-current", cwd=co)
    git("checkout", "-q", "--detach", cwd=co); (co / "d").write_text("d\n"); git("add", "d", cwd=co); git("commit", "-qm", "only-detached", cwd=co)
    oid = git("rev-parse", "HEAD", cwd=co); git("checkout", "-q", branch, cwd=co)
    r = js(wk(A, "close", w["id"], "--json"))
    assert r["removed"] and any("only-detached" in n and saved(w) in n for n in r["notes"]), r
    assert run("git", "merge-base", "--is-ancestor", oid, saved(w), cwd=REPO, code=None).returncode == 0, "the commit is not on the keeper"
    w = start(A, "--from", w["id"])["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    git("checkout", "-q", "--detach", cwd=co); git("checkout", "-q", "-", cwd=co)
    r = js(wk(A, "close", w["id"], "--json")); assert r["removed"] and not any("detached" in n for n in r["notes"]), r

def secret_in_files():
    if not shutil.which("age"): raise Skip("no age")
    value = "s3cr3t-" + os.urandom(12).hex()
    run(GITD, "--root", A, "secret", "init"); run(GITD, "--root", A, "secret", "set", "LEAK", "--repo", "proj", inp=value.encode())
    def everywhere(): return git("log", "--all", "-m", "-p", "--format=%B", cwd=REPO)
    key = "-----BEGIN OPENSSH PRIVATE" + " KEY-----"
    for name, script in (("new.txt", 'printf %s "$LEAK" > new.txt'), ("shared.txt", 'echo "t=$LEAK" >> shared.txt'),
                         ("gone.txt", 'echo "$LEAK" > gone.txt; git add gone.txt; git commit -qm add; git rm -q gone.txt; git commit -qm rm'),
                         ("b64", 'printf %s "$LEAK" | base64 > b64'), ("commit message", 'git commit -q --allow-empty -m "used $LEAK"'),
                         ("shared.txt", f'echo "{key}" >> shared.txt'), ("notes.md", "printf 'a\\nb\\nc\\nghp_%s\\n' 0123456789abcdef0123 > notes.md")):
        secret = () if "PRIVATE" in script or "ghp_" in script else ("--secret", "LEAK")
        r = wk(A, "start", "proj", "--json", *secret, "--", "sh", "-c", script, code=None)
        kept = js(r)["close"]; wid = kept["worker"]
        assert not kept["removed"] and name in kept["reason"] and value not in r.out + r.err, (name, kept)
        co = pathlib.Path(wk(A, "path", wid).out.strip())
        r = wk(A, "save", wid, code=1); assert name in r.err and value not in r.out + r.err, r.err
        assert value not in everywhere() and "PRIVATE KEY" not in everywhere(), name
        git("reset", "-q", "--hard", git("rev-list", "--max-count=1", "--author=t", "origin/main", cwd=co), cwd=co); git("clean", "-qfd", cwd=co)
        wk(A, "close", wid)
    w = start(A, "--task", "fixtures")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    (co / "shared.txt").write_text(key + "\n"); git("commit", "-qam", "a fixture", cwd=co)
    (co / "shared.txt").write_text(key + "\nmore\n"); wk(A, "close", w["id"])

def stopped_autosave():
    probe, one, two = TMP / "stop", TMP / "stop.1", TMP / "stop.2"
    script = (f'git init -q nested; echo x > nested/x; printf %s "$GITD_WORKER" > {probe}; while [ ! -e {one} ]; do sleep 0.1; done; '
              f'rm -rf nested; while [ ! -e {two} ]; do sleep 0.1; done')
    p = spawn(GITD, "--root", A, "worker", "start", "proj", "--autosave", "1", "--", "sh", "-c", script)
    wid = until("the command", lambda: probe.exists() and probe.read_text())
    why = until("ps to say so", lambda: ps(A)[0]["autosave_error"]); assert "nested" in why, why
    assert "NOT autosaving" in wk(A, "ps").out
    time.sleep(2.5); one.write_text("")
    until("saving to resume", lambda: not ps(A)[0]["autosave_error"])
    two.write_text(""); out, err = p.communicate(timeout=60)
    assert p.returncode == 0 and err.decode().count("not saving automatically") == 1, err.decode()

def build_note():
    w = start(A, "--task", "build")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    (co / ".gitignore").write_text("*.o\nbuild/\nnode_modules/\n"); (co / "build").mkdir(); (co / "build" / "big").write_bytes(os.urandom(3 << 20))
    (co / "node_modules").mkdir(); (co / "node_modules" / "m.js").write_text("x"); (co / "a.o").write_text("o")
    r = js(wk(A, "close", w["id"], "--json")); assert r["removed"], r
    line = [n for n in r["notes"] if n.startswith("discarded build output")]
    assert len(line) == 1 and (WINDOWS or "MiB" in line[0]) and all(n in line[0] for n in ("build/", "node_modules/", "a.o")), r

def discard_config():
    """discard.<repo> lets close throw away ignored paths, and only ignored ones."""
    seed = TMP / "seed"; git("checkout", "-q", "-B", "game", "origin/main", cwd=seed); (seed / "trunk").mkdir()
    (seed / ".gitignore").write_text("Build/\n*.pak\n*.key\n"); git("add", "-A", cwd=seed); git("commit", "-qm", "game", cwd=seed); git("push", "-q", "origin", "game", cwd=seed); git("checkout", "-q", "main", cwd=seed)
    def fresh():
        w = start(A, "--base", "game", "--task", "game")["worker"]; co = checkout(w)
        (co / "trunk" / "Build" / "deep").mkdir(parents=True); (co / "trunk" / "Build" / "deep" / "x.bin").write_bytes(b"x" * 2_000_000); (co / "assets.pak").write_text("p"); return w, co
    w, co = fresh(); assert "trunk/Build/" in held(co, reason="ignored files")["ignored"]
    config = (A / "config").read_text(); (A / "config").write_text(config + "discard.other = *.key\ndiscard.proj = trunk/Build/, *.pak\n")
    try:
        r = js(wk(A, "close", w["id"], "--json")); assert r["removed"] and (WINDOWS or "MiB" in r["notes"][0]) and "trunk/Build/" in r["notes"][0] and "assets.pak" in r["notes"][0], r
        w, co = fresh(); (co / "Build").mkdir(); (co / "Build" / "x").write_text("x"); (co / "a.key").write_text("k")
        assert sorted(held(co, reason="ignored files")["ignored"]) == ["Build/", "a.key"]; shutil.rmtree(co / "Build"); (co / "a.key").unlink()
        # Tracked and untracked files under a listed path are work like any other.
        (co / "trunk" / "Build" / "tracked").write_text("t"); git("add", "-f", "trunk/Build/tracked", cwd=co); git("commit", "-qm", "tracked", cwd=co)
        (co / "trunk" / "Build" / "tracked").write_text("changed"); (co / "trunk" / "new.txt").write_text("n")
        r = js(wk(A, "close", w["id"], "--json")); assert r["removed"], r
        assert show(saved(w), "trunk/Build/tracked") == "changed" and show(saved(w), "trunk/new.txt") == "n" and leftovers(A) == []
        wk(A, "start", "proj", "--base", "game", "--", "sh", "-c", "mkdir -p trunk/Build && echo x > trunk/Build/x"); assert leftovers(A) == []
    finally: (A / "config").write_text(config)

def setup_command():
    """setup.<repo> runs in every new checkout before its command, and a command never starts after a failed one."""
    config, log, gate = (A / "config").read_text(), TMP / "setup.log", TMP / "setup.gate"
    def setting(command, jobs=4): (A / "config").write_text(config + f"setup.other = false\nsetup.proj = {command}\nsetup_jobs = {jobs}\n")
    try:
        setting(f'mkdir -p node_modules && echo "$GITD_REPO $GITD_WORKER" >> {log} && cp shared.txt node_modules/dep && echo installed && cat')
        ignore = "echo node_modules/ > .gitignore; git add .gitignore; git commit -qm ignore"
        r = js(p := wk(A, "start", "proj", "--json", "--task", "deps", "--", "sh", "-c", f"cat node_modules/dep; {ignore}; echo loose > loose"))
        assert r["status"] == 0 and r["close"]["removed"] and "installed" in p.err and "\n?? node_modules/" in p.err, p.err
        assert log.read_text() == f"proj {r['worker']}\n" and leftovers(A) == []
        r = js(p := wk(A, "resume", "proj", r["worker"], "--json")); co = pathlib.Path(r["dir"]); w = r["resumed"]["worker"]["id"]
        assert (co / "node_modules" / "dep").exists() and r["setup_error"] == "" and (co / "loose").exists() and "does not ignore" not in p.err, p.err
        assert ps(A)[0]["state"] == "saved" and ps(A)[0]["pid"] == 0, ps(A)
        shutil.rmtree(co / "node_modules"); wk(A, "setup", cwd=co); assert (co / "node_modules" / "dep").exists()
        wk(A, "close", w); n = len(log.read_text().splitlines()); assert n == 3
        wk(A, "start", "proj", "--no-setup", "--", "sh", "-c", "[ ! -e node_modules ]"); assert len(log.read_text().splitlines()) == n
        # It fails: the command does not run, and what was resumed is still there to be resumed.
        setting("echo no network; exit 7"); ran = TMP / "setup.ran"
        r = js(p := wk(A, "resume", "proj", w, "--json", "--", "touch", ran, code=125))
        assert r["close"]["removed"] and not ran.exists() and p.err.splitlines()[-1].startswith("gitd: the setup failed (exit status 7): ") and "no network" in p.err, p.err
        p = wk(A, "start", "proj", "--", "touch", ran, code=125); assert p.out == "" and not ran.exists() and leftovers(A) == []
        p = wk(A, "resume", "proj", w, code=1); co = pathlib.Path(p.out.strip()); assert (co / "loose").read_text() == "loose\n" and "gitd worker setup" in p.err
        assert "exit status 7" in wk(A, "setup", cwd=co, code=1).err; wk(A, "close", cwd=co)
        # What a failed setup leaves is nobody's work, whatever its name; a prompt on the terminal fails at once.
        setting("echo '*.tmp' > .gitignore; echo x > left.tmp; exit 1"); wk(A, "start", "proj", "--", "touch", ran, code=125); assert leftovers(A) == [] and not ran.exists()
        setting("read answer < /dev/tty"); pid, fd = pty.fork()
        if pid == 0: os.execve(GITD, [GITD, "--root", str(A), "worker", "start", "proj", "--", "touch", str(ran)], ENV)
        end = time.time() + 40; done = 0
        while not done and time.time() < end:
            if select.select([fd], [], [], 0.05)[0]:
                try: os.read(fd, 4096)
                except OSError: time.sleep(0.05)
            done, status = os.waitpid(pid, os.WNOHANG)
        assert done and os.waitstatus_to_exitcode(status) == 125 and not ran.exists(), "the setup waits for the terminal"
        # A signal while what the setup left running is being ended still counts.
        ended = TMP / "setup.ended"; setting(f"(trap '' TERM; sleep 30) & sleep 0.2; touch {ended}")
        p = spawn(GITD, "--root", A, "worker", "start", "proj", "--", "touch", ran); until("the setup", ended.exists); time.sleep(0.5); p.terminate()
        assert p.wait(60) == 125 and not ran.exists() and leftovers(A) == []
        # Run by hand in a checkout nobody works in, it keeps that open too.
        setting("sleep 3"); w = start(A, "--no-setup")["worker"]; p = spawn(GITD, "--root", A, "worker", "setup", w["id"])
        until("the hold", lambda: ps(A)[0]["agent"]); wk(A, "close", w["id"], code=1); assert p.wait(30) == 0 and ps(A)[0]["state"] == "saved"; wk(A, "close", w["id"])
        # gitd is replaced while the setup runs.
        mine, go = TMP / "gitd-installed", TMP / "setup.go"; shutil.copy(GITD, mine); ran.unlink(missing_ok=True); setting(f"until [ -e {go} ]; do sleep 0.1; done")
        p = spawn(mine, "--root", A, "worker", "start", "proj", "--", "touch", ran); until("the setup", lambda: ps(A) and ps(A)[0]["agent"])
        shutil.copy(GITD, f"{mine}.next"); os.replace(f"{mine}.next", mine); go.touch(); assert p.wait(60) == 0 and ran.exists() and leftovers(A) == [], p.stderr.read(); ran.unlink()
        # Few at a time.
        setting(f"echo + >> {gate}; sleep 0.4; echo - >> {gate}", jobs=2)
        each = [spawn(GITD, "--root", A, "worker", "start", "proj", "--", "true") for _ in range(6)]
        assert [p.wait(60) for p in each] == [0] * 6
        now = most = 0
        for line in gate.read_text().split(): now += 1 if line == "+" else -1; most = max(most, now)
        assert most == 2 and now == 0, gate.read_text()
        # Told to end, it ends the whole setup and closes. Killed, the checkout waits for the setup to end.
        pid = TMP / "setup.pid"
        setting(f"(trap '' TERM; echo $$ > {pid}; while :; do sleep 0.1; done) & wait"); alive = lambda: pathlib.Path(f"/proc/{pid.read_text().strip()}").exists()
        p = spawn(GITD, "--root", A, "worker", "start", "proj", "--", "touch", ran); until("the setup", lambda: pid.exists() and pid.read_text())
        assert ps(A)[0]["state"] == "running"; wk(A, "close", ps(A)[0]["id"], code=1)
        p.terminate(); err = p.communicate(timeout=60)[1]
        assert p.returncode == 125 and b"interrupted" in err and leftovers(A) == [] and not ran.exists() and not (sys.platform == "linux" and alive()), err
        pid.unlink(); setting(f"echo $$ > {pid}; sleep 3; echo late > late")
        p = spawn(GITD, "--root", A, "worker", "start", "proj", "--", "touch", ran); until("the setup", lambda: pid.exists() and pid.read_text())
        p.kill(); p.wait(); w = ps(A)[0]; assert w["state"] == "running" and js(wk(A, "reap", "--json")) == []
        until("the setup's end", lambda: ps(A)[0]["state"] == "orphan"); assert js(wk(A, "reap", "--json"))[0]["removed"] and show(saved(w), "late") == "late" and not ran.exists()
    finally: (A / "config").write_text(config)
    assert "no `setup.proj`" in wk(A, "setup", start(A)["worker"]["id"], code=1).err; wk(A, "close", ps(A)[0]["id"])

def for_supervisors():
    """What a program that runs agents needs besides: an add-on's name and environment, the clone address, hold, --drop-lock."""
    tool = BIN / "gitd-echo"; tool.write_text('#!/bin/sh\necho "$GITD_ROOT $# $1 $2"; "$GITD_PROGRAM" repos >/dev/null && cat; exit 9\n'); tool.chmod(0o755)
    r = run(GITD, "--root", A, "echo", "a b", "--", "--root", "x", code=9, inp=b"in"); assert r.out == f"{A} 4 a b --\nin", r.out
    # A copy, as there may be a real one beside the binary under test or on PATH.
    alone = TMP / "alone"; alone.mkdir(); shutil.copy(GITD, alone / "gitd"); assert "github.com" in run(alone / "gitd", "swarm", "run", code=1, env={"PATH": "/usr/bin:/bin"}).err
    run(GITD, "nothing", code=2); run(GITD, "../echo", code=2)
    tool.write_text("#!/bin/sh\ntrap 'echo told; exit 3' TERM\necho up; while :; do sleep 0.1; done\n")
    p = spawn(GITD, "echo"); assert p.stdout.readline() == b"up\n"; p.terminate(); assert p.communicate(timeout=20)[0] == b"told\n" and p.returncode == 3
    url = run(GITD, "--root", A, "url", "proj").out.strip(); assert git("ls-remote", url, "refs/heads/main"); run(GITD, "--root", A, "url", "../x", code=1); run(GITD, "url", code=2)
    w = start(A)["worker"]; co = checkout(w); busy = subprocess.Popen(["sleep", "60"]); procs.append(busy)
    wk(A, "hold", w["id"], "--pid", busy.pid); assert ps(A)[0]["agent"] == busy.pid; wk(A, "close", w["id"], code=1)
    other = subprocess.Popen(["sleep", "60"]); procs.append(other); wk(A, "hold", w["id"], "--pid", other.pid, code=1); wk(A, "hold", w["id"], "--pid", busy.pid)
    lock = pathlib.Path(git("rev-parse", "--absolute-git-dir", cwd=co)) / "index.lock"; lock.write_text(""); wk(A, "close", w["id"], "--drop-lock", code=1); assert lock.exists(); lock.unlink()
    busy.kill(); busy.wait(); wk(A, "hold", w["id"], code=2); wk(A, "hold", w["id"], "--pid", busy.pid, code=1); wk(A, "hold", w["id"], "--pid", 99999999, code=1)
    # One worker is found even when another repository's record cannot be read.
    bad = A / "work" / "other"; (bad / "store.git").mkdir(parents=True); (bad / "x-y-1.json").write_text(""); wk(A, "ps", "--json", code=1)
    assert [r["id"] for r in js(wk(A, "ps", w["id"], "--json"))] == [w["id"]] and js(wk(A, "ps", "no-such-1", "--json")) == []; shutil.rmtree(bad)
    lock = pathlib.Path(git("rev-parse", "--absolute-git-dir", cwd=co)) / "index.lock"; lock.write_text(""); (co / "new").write_text("n"); git("status", cwd=co)
    assert "git is running" in js(wk(A, "close", w["id"], "--json", code=1))["reason"]; assert js(wk(A, "close", w["id"], "--drop-lock", "--json"))["removed"]
    # A close that was killed after it had moved the checkout aside is still finished.
    w = start(A)["worker"]; co = checkout(w); wk(A, "save", cwd=co); set_record(w, state="closing"); co.rename(co.with_name(f".{co.name}.removing"))
    assert js(wk(A, "close", w["id"], "--drop-lock", "--json"))["removed"]
    assert leftovers(A) == []

def written_while_closing():
    w = start(A, "--task", "late")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    (co / ".gitignore").write_text("*.o\n*.local\n"); git("commit", "-qam", "ignore local", cwd=co)
    fake, mark = TMP / "late-git", TMP / "late.mark"; fake.mkdir()
    (fake / "git").write_text(f'#!/bin/sh\n{shutil.which("git")} "$@"; rc=$?\ncase "$*" in *--ignored=matching*) [ -e {mark} ] || {{ : > {mark}; echo late > {co}/late.local; }};; esac\nexit $rc\n')
    (fake / "git").chmod(0o755)
    r = js(wk(A, "close", w["id"], "--json", code=1, env={"PATH": f"{fake}:{ENV['PATH']}"}))
    assert mark.exists() and not r["removed"] and r["ignored"] == ["late.local"] and (co / "late.local").read_text() == "late\n", r
    wk(A, "close", w["id"], "--discard-ignored")

def stale_shallow_lock():
    C = TMP / "lockroot"; C.mkdir(); (C / "config").write_text((A / "config").read_text().replace("alpha", "lockroot"))
    w = start(C, "--task", "lock")["worker"]; co = pathlib.Path(wk(C, "path", w["id"]).out.strip())
    store = C / "work" / "proj" / "store.git"; lock = store / "shallow.lock"
    def age(): os.utime(lock, (time.time() - 600,) * 2)
    lock.write_text(""); r = wk(C, "history", w["id"], code=1); assert lock.exists() and "shallow.lock" in r.err, r.err
    age(); busy = subprocess.Popen(["git", "cat-file", "--batch"], cwd=co, env=ENV, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL); procs.append(busy)
    time.sleep(0.2); wk(C, "history", w["id"], code=1); assert lock.exists(), "removed under a running git"
    busy.stdin.close(); busy.wait(10)
    assert "6 commits" in wk(C, "history", w["id"]).out and not lock.exists()
    wk(C, "close", w["id"])
    # One of our own, left by a gitd that was killed, is known by its second name and goes at once.
    ours = store / "gitd-shallow"; ours.write_text(""); os.link(ours, lock)
    with_lock = start(C, "--task", "again", "--history", "2")["worker"]; assert not lock.exists() and not ours.exists()
    # An agent killed inside git leaves its lock too: `run` goes on in the same checkout.
    r = js(wk(C, "run", with_lock["id"], "--json", "--", "sh", "-c", "echo 2 > again; git add again; git commit -qm again"))
    assert r["close"]["removed"] and show(with_lock["branch"], "again") == "2", r

def add_fails():
    w = start(A, "--task", "big")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    (co / "big").write_bytes(os.urandom(2 << 20))
    r = run("sh", "-c", f'ulimit -f 200; exec "$0" --root "$1" worker save {w["id"]}', GITD, A, code=1)
    assert "file size limit" in r.err and co.exists(), r.err
    (co / "big").chmod(0)
    r = wk(A, "save", w["id"], code=1); assert "permission denied:" in r.err and "big" in r.err, r.err
    (co / "big").unlink(); wk(A, "close", w["id"])

def close_together():
    root = TMP / "crowd"; root.mkdir(); (root / "config").write_text(f"node = crowd\npeer = k=http://localhost:{PORT}\n")
    for _ in range(4):
        ids = [start(root, "--task", f"c{i}")["worker"]["id"] for i in range(12)]
        ps_ = [spawn(GITD, "--root", root, "worker", "close", i) for i in ids]
        for p in ps_:
            out, err = p.communicate(timeout=180); assert p.returncode == 0, (out + err).decode()
    assert leftovers(root) == [] and ps(root) == []

def checkout(w, root=A): return pathlib.Path(wk(root, "path", w["id"]).out.strip())
def commit_in(co, name):
    (co / name).write_text(name); git("add", name, cwd=co); git("commit", "-qm", name, cwd=co); return git("rev-parse", "HEAD", cwd=co)

def saved_refs():
    """A snapshot that holds nothing the branch lacks goes at close; any other stays."""
    w = start(A, "--task", "Fix the parser: step 2")["worker"]; head = commit_in(checkout(w), "work")
    r = wk(A, "close", w["id"])
    assert on_keeper(w["branch"]) == head and not on_keeper(saved(w)), "a snapshot with nothing extra stayed"
    assert f"on the keeper: {w['branch']}; take it up with `gitd worker resume proj {w['id']}`" in r.out, r.out
    for source in (w["id"], w["branch"]):
        again = js(wk(A, "resume", "proj", source, "--json"))["resumed"]["worker"]; co = checkout(again)
        assert git("rev-parse", "HEAD", cwd=co) == head and (co / "work").read_text() == "work" and again["task"] == "fix-the-parser-step-2", again
        c = js(wk(A, "close", again["id"], "--json")); assert c["removed"] and "resume proj" in c["keeper"] and not on_keeper(saved(again)), c
    # A command that changes nothing, a finished subagent and a reaped worker leave no snapshot either.
    r = wk(A, "start", "proj", "--", "true"); assert "on the keeper: agent/" in r.out + r.err and "snapshot" not in r.out + r.err, r.out + r.err
    parent = start(A)["worker"]; child = start(A, "--from", parent["id"])["worker"]; commit_in(checkout(child), "sub")
    r = wk(A, "finish", "--into-parent", cwd=checkout(child)); assert "on the keeper: " in r.out and not on_keeper(saved(child)), r.out
    wk(A, "close", parent["id"])
    probe = TMP / "reaped"
    p = spawn(GITD, "--root", A, "worker", "start", "proj", "--autosave", "1", "--", "sh", "-c", f'printf %s "$GITD_WORKER" > {probe}; exec sleep 60')
    wid = until("the command", lambda: probe.exists() and probe.read_text()); orphan = [x for x in ps(A) if x["id"] == wid][0]
    kill_tree(p); p.wait(10); until("the orphan", lambda: any(x["state"] == "orphan" for x in ps(A)), 10)
    got = js(wk(A, "reap", "--json")); assert got[0]["removed"] and not on_keeper(saved(orphan)), got

def saved_refs_kept():
    git("push", "-q", "origin", "HEAD:refs/heads/other", cwd=TMP / "seed")
    def staged(co):
        (co / "f0").write_text("staged\n"); git("add", "f0", cwd=co); (co / "f0").write_text("0\n")
    cases = [("uncommitted changes", (), lambda co: (co / "loose").write_text("x")), ("uncommitted changes", (), staged),
             ("a handoff note", (), lambda co: wk(A, "note", "--set", "look here", cwd=co)),
             ("HEAD is not on", (), lambda co: git("switch", "-q", "-c", "side-kept", cwd=co)),
             ("its base branch other", ("--base", "other"), lambda co: None)]
    for why, args, change in cases:
        w = start(A, *args)["worker"]; co = checkout(w); change(co)
        r = wk(A, "close", w["id"])
        assert on_keeper(saved(w)) and f"and a snapshot ({why}" in r.out and f"resume proj {w['id']}" in r.out, (why, r.out)
    # Kept on purpose by the case above; the cases that follow start from an empty store.
    run("git", "branch", "-q", "-D", "side-kept", cwd=A / "work" / "proj" / "store.git", code=None)

def saved_refs_open():
    def snap(w): return f"refs/heads/agent/alpha/{w['id']}/_saved"
    git("push", "-q", "origin", "HEAD:refs/heads/team/shared", cwd=TMP / "seed")
    w = js(wk(A, "open", "proj", "team/shared", "--json"))["worker"]; head = commit_in(checkout(w), "shared-work")
    wk(A, "save", w["id"]); assert on_keeper(snap(w)), "no snapshot to delete"
    r = wk(A, "close", w["id"])
    assert on_keeper("refs/heads/team/shared") == head and not on_keeper(snap(w)) and "`gitd worker open proj team/shared`" in r.out, r.out
    r = wk(A, "resume", "proj", w["id"], code=1); assert "resumed by branch: `gitd worker open proj" in r.err, r.err
    r = js(wk(A, "resume", "proj", "team/shared", "--json"))["resumed"]; again = r["worker"]
    assert again["branch"] == "team/shared" and git("rev-parse", "HEAD", cwd=checkout(again)) == head and any("worker's id" in n for n in r["notes"]), r
    (checkout(again) / "loose").write_text("x"); r = wk(A, "close", again["id"]); assert on_keeper(snap(again)) and f"resume proj {again['id']}" in r.out, r.out

def saved_refs_interrupted():
    """gitd killed around the deletion leaves the snapshot, or a branch that needs none."""
    delete = '*"--force-with-lease=refs/heads/agent/"*"/_saved:"*'
    def shim(name, tool, pattern, body):
        d = TMP / name; d.mkdir(); (d / tool).write_text(f'#!/bin/sh\ncase "$*" in {pattern}) {body};; esac\nexec {shutil.which(tool)} "$@"\n'); (d / tool).chmod(0o755)
        return {"PATH": f"{d}:{ENV['PATH']}"}
    git_ = shutil.which("git")
    for name, tool, pattern, body, kept, again in (
            ("before-delete", "git", delete, "kill -9 $PPID; exit 1", True, False),
            ("after-delete", "git", delete, f'{git_} "$@"; kill -9 $PPID; exit 1', False, False),
            # `diff-files` looks at the checkout once it is moved aside, `worktree prune` runs once it is deleted.
            ("before-removal", "git", '*"diff-files"*', "kill -9 $PPID; exit 1", True, True),
            ("after-removal", "git", '*"worktree prune"*', "kill -9 $PPID; exit 1", True, True)):
        w = start(A)["worker"]; head = commit_in(checkout(w), name)
        wk(A, "close", w["id"], code=-9, env=shim(name, tool, pattern, body))
        assert on_keeper(w["branch"]) == head, name
        if again: assert on_keeper(saved(w)), name; wk(A, "close", w["id"])
        assert bool(on_keeper(saved(w))) == kept, name
        r = js(wk(A, "resume", "proj", w["id"], "--json"))["resumed"]["worker"]; assert git("rev-parse", "HEAD", cwd=checkout(r)) == head, name
        wk(A, "close", r["id"])
    assert leftovers(A) == [], leftovers(A)
    # A snapshot that changed after it was checked is not deleted.
    w = start(A)["worker"]; commit_in(checkout(w), "moved"); other = on_keeper("refs/heads/main")
    r = wk(A, "close", w["id"], env=shim("moved", "git", delete, f"{git_} -C {REPO} update-ref {saved(w)} {other}"))
    assert on_keeper(saved(w)) == other and "it could not be deleted" in r.out, r.out

def saved_refs_side_branch():
    w = start(A, "--task", "topic")["worker"]; co = checkout(w); base = git("rev-parse", "HEAD", cwd=co); head = commit_in(co, "mywork")
    side = f"agent/alpha/{w['id']}/zz-experiment"
    git("push", "-q", "origin", "HEAD", f"{base}:refs/heads/{side}", cwd=co)
    r = wk(A, "close", w["id"]); assert on_keeper(saved(w)) and "has other branches" in r.out, r.out
    def taken(source):
        y = js(wk(B, "resume", "proj", source, "--json"))["resumed"]["worker"]; at = git("rev-parse", "HEAD", cwd=checkout(y, B))
        wk(B, "close", y["id"]); return y["branch"].split("/")[-1], at
    for source, want in ((w["id"], ("topic", head)), (w["branch"], ("topic", head)), (side, ("zz-experiment", base))):
        assert taken(source) == want, source
    git("update-ref", "-d", saved(w), cwd=REPO)
    r = wk(B, "resume", "proj", w["id"], code=1); assert w["branch"] in r.err and side in r.err, r.err
    assert taken(w["branch"]) == ("topic", head) and taken(side) == ("zz-experiment", base)

def names_differing_in_case():
    # Made with plumbing: the machine running this may not be able to hold both files.
    seed = TMP / "seed"
    blob = run("git", "hash-object", "-w", "--stdin", cwd=seed, inp=b"one\n").out.strip()
    other = run("git", "hash-object", "-w", "--stdin", cwd=seed, inp=b"two\n").out.strip()
    tree = run("git", "mktree", cwd=seed, inp=f"100644 blob {blob}\tNotes\n100644 blob {other}\tnotes\n".encode()).out.strip()
    commit = git("commit-tree", "-m", "clash", tree, cwd=seed)
    git("push", "-q", "origin", f"{commit}:refs/heads/clash", cwd=seed)
    (TMP / "probe-case").write_text(""); folds = (TMP / "PROBE-CASE").exists()
    before = leftovers(A)
    r = wk(A, "open", "proj", "clash", code=1 if folds else 0)
    if folds: assert "ignores case" in r.err and leftovers(A) == before, r.err
    else: wk(A, "close", pathlib.Path(r.out.strip()).name)
    r = wk(A, "start", "proj", "--base", "clash", "--json", code=1 if folds else 0)
    if folds: assert "Notes" in r.err and leftovers(A) == before, r.err
    else: wk(A, "close", js(r)["worker"]["id"])

def crlf_checkout():
    seed = TMP / "seed"; git("checkout", "-q", "-B", "crlf", "origin/main", cwd=seed)
    (seed / ".gitattributes").write_bytes(b"* text=crlf\n"); (seed / "text").write_bytes(b"a\r\n")
    git("add", "-A", cwd=seed); git("commit", "-qm", "crlf", cwd=seed); git("push", "-q", "origin", "crlf", cwd=seed); git("checkout", "-q", "-f", "main", cwd=seed)
    def left(): return sorted(leftovers(A)), sorted(leftovers(B))
    before = left()
    w = start(A, "--base", "crlf")["worker"]; co = pathlib.Path(wk(A, "path", w["id"]).out.strip())
    assert (co / "text").read_bytes() == b"a\r\n" and git("status", "--porcelain", cwd=co) == ""
    (co / "text").write_bytes(b"a\r\nmore\r\n"); (co / "added").write_bytes(b"one\r\ntwo\r\n")
    wk(A, "close", w["id"])
    r = js(wk(B, "resume", "proj", w["id"], "--json")); there = pathlib.Path(r["dir"])
    assert (there / "text").read_bytes() == b"a\r\nmore\r\n" and (there / "added").read_bytes() == b"one\r\ntwo\r\n"
    wk(B, "close", r["resumed"]["worker"]["id"]); assert left() == before, (before, left())

def empty_repository():
    run(GITD, "--root", KEEPER, "init", "empty"); at = KEEPER / "repos" / "empty.git"
    w = js(wk(A, "start", "empty", "--json")); co = pathlib.Path(w["dir"]); w = w["worker"]
    assert run("git", "rev-parse", "-q", "--verify", "HEAD", cwd=co, code=None).returncode != 0
    assert git("symbolic-ref", "HEAD", cwd=co) == f"refs/heads/{w['branch']}" and git("status", "--porcelain", cwd=co) == ""
    (co / "first").write_text("1\n"); git("add", "first", cwd=co); git("commit", "-qm", "first", cwd=co)
    assert git("rev-list", "--count", "HEAD", cwd=co) == "1"
    wk(A, "close", w["id"]); assert not co.exists() and git("show", f"{w['branch']}:first", cwd=at) == "1"

def autocrlf_true():
    """With `core.autocrlf=true`, a killed and resumed worker shows only what was really edited."""
    config = TMP / ".gitconfig"; config.write_text("[core]\n\tautocrlf = true\n")
    try:
        probe = TMP / "eol-probe"
        p = spawn(GITD, "--root", A, "worker", "start", "proj", "--task", "eol", "--", "sh", "-c",
                  "printf 'x\\r\\ny\\r\\n' > crlf.txt; printf 'x\\r\\ny\\n' > mixed.txt; git add crlf.txt mixed.txt; git commit -qm eol; "
                  f"printf '0\\r\\n' > f0; printf 'line 4\\r\\nmore\\r\\n' > shared.txt; echo ok > {probe}; exec sleep 60")
        until("the command", lambda: probe.exists() and probe.read_text())
        kill_tree(p); p.wait(10)
        until("the orphan", lambda: any(x["task"] == "eol" and x["state"] == "orphan" for x in ps(A)), 10)
        w = next(x for x in ps(A) if x["task"] == "eol"); wk(A, "close", w["id"])
        r = js(wk(B, "resume", "proj", w["id"], "--json")); there = pathlib.Path(r["dir"])
        status = git("status", "--porcelain", cwd=there); changed = git("diff", "--numstat", "HEAD", cwd=there)
        assert (status, changed) == ("M shared.txt", "1\t0\tshared.txt"), (status, changed, git("config", "--get", "core.autocrlf", cwd=there))
        assert run("git", "cat-file", "blob", "HEAD:crlf.txt", cwd=there).stdout == b"x\ny\n"
        wk(B, "close", r["resumed"]["worker"]["id"])
    finally: config.unlink()

def link_dir(kind, target, link):
    link.parent.mkdir(parents=True, exist_ok=True)
    if kind == "junction": import _winapi; _winapi.CreateJunction(str(target).replace("/", "\\"), str(link).replace("/", "\\"))
    else: os.symlink(target, link, target_is_directory=True)

def link_kinds():
    if not WINDOWS: return ["symlink"]
    try: os.symlink(TMP, TMP / "may-link", target_is_directory=True); os.rmdir(TMP / "may-link")
    except OSError: print("     (no right to make directory symlinks here: junctions only)"); return ["junction"]
    return ["junction", "symlink"]

def links_out_of_the_checkout():
    """Closing, reaping and closing after a run never delete or upload what a junction or symlink points to."""
    outside = TMP / "outside"; kept = []
    def links(co, tag):
        (co / ".gitignore").write_text("node_modules/\ntarget/\n*.log\n")
        for i, place in enumerate(["node_modules/dep", "plain/dir", "deep/a/b/c", "target/debug/x", "top"]):
            for kind in link_kinds():
                t = outside / f"{tag}-{kind}-{i}"; (t / "sub").mkdir(parents=True)
                for f in (t / "keep.txt", t / "sub" / "more.log"): f.write_text("OUTSIDE-ONLY\n"); kept.append(f)
                # A repository out there is not one that this checkout holds.
                git("init", "-q", t / "repo"); (t / "repo" / "r").write_text("OUTSIDE-ONLY\n"); kept.append(t / "repo" / "r")
                link_dir(kind, t, co / f"{place}-{kind}")
        (co / "plain" / "mine.txt").write_text("mine\n"); (co / "plain" / "ro.txt").write_text("ro\n"); (co / "plain" / "ro.txt").chmod(0o444)
    def intact(what):
        gone = [str(f.relative_to(outside)) for f in kept if not (f.exists() and f.read_text() == "OUTSIDE-ONLY\n")]
        assert not gone, (what, len(gone), gone[:6])
        assert b"OUTSIDE-ONLY" not in run("git", "cat-file", "--batch-all-objects", "--batch", cwd=REPO).stdout, f"{what}: uploaded"
    w = start(A, "--task", "links"); co = pathlib.Path(w["dir"]); links(co, "close")
    wk(A, "save", w["worker"]["id"]); intact("save")
    r = js(wk(A, "close", w["worker"]["id"], "--json", code=None)); intact("close")
    assert r["removed"] and not co.exists(), r
    assert show(saved(w["worker"]), "plain/mine.txt") == "mine"
    if WINDOWS: assert any("junction" in n for n in r["notes"]), r
    # A tracked directory replaced by a link: its files stay what they were.
    w = start(A, "--task", "swap"); co = pathlib.Path(w["dir"]); (co / "tracked").mkdir(); (co / "tracked" / "t").write_text("t\n")
    git("add", "-A", cwd=co); git("commit", "-qm", "tracked", cwd=co); shutil.rmtree(co / "tracked")
    there = outside / "swapped"; there.mkdir(); (there / "t").write_text("OUTSIDE-ONLY\n"); kept.append(there / "t")
    link_dir(link_kinds()[0], there, co / "tracked")
    r = js(wk(A, "close", w["worker"]["id"], "--json", code=None)); intact("tracked directory replaced")
    assert r["removed"], r
    # Merging a child's work never writes through a link in the parent's checkout.
    parent = start(A, "--task", "parent"); pco = pathlib.Path(parent["dir"]); parent = parent["worker"]["id"]
    child = start(A, "--from", parent); cco = pathlib.Path(child["dir"]); child = child["worker"]["id"]
    (cco / "vendor").mkdir(); (cco / "vendor" / "added.txt").write_text("child\n"); git("add", "-f", "vendor/added.txt", cwd=cco); git("commit", "-qm", "vendor", cwd=cco)
    there = outside / "vendor"; there.mkdir(); (there / "lib.txt").write_text("OUTSIDE-ONLY\n"); kept.append(there / "lib.txt")
    (pco / ".gitignore").write_text("vendor\n"); link_dir(link_kinds()[0], there, pco / "vendor")
    r = js(wk(A, "finish", "--into-parent", "--json", cwd=cco, code=None)); intact("merge into parent")
    assert not (there / "added.txt").exists(), ("merged through the link", r)
    if WINDOWS: assert not r["merged"] and "junction" in r["reason"], r
    for id in (child, parent): wk(A, "close", id, "--discard-ignored", code=None)
    intact("closing the pair")

def removal_fails_part_way():
    """A removal that cannot finish never costs what was written since, whoever tries again."""
    def blocked():
        w = start(A, "--task", "stuck"); co = pathlib.Path(w["dir"]); (co / "u").write_text("u")
        if WINDOWS:
            # Python opens without sharing deletion, so neither this nor what holds it can go.
            (co / "zz").mkdir(); (co / "zz" / "open").write_text("held"); held = open(co / "zz" / "open")
            return w["worker"], co, held.close
        # A directory that cannot be written to, and nothing to make it writable again.
        (co / "ro").mkdir(); (co / "ro" / "f").write_text("f"); (co / "ro").chmod(0o555)
        (BIN / "find").write_text("#!/bin/sh\nexit 0\n"); (BIN / "find").chmod(0o755)
        def unblock():
            (BIN / "find").unlink(missing_ok=True)
            for d in co.parent.glob("*/ro"): d.chmod(0o755)
        return w["worker"], co, unblock
    def where(co, id):
        found = [p for p in (co, co.parent / f".{id}.removing") if p.exists()]
        assert len(found) == 1, found
        return found[0]
    # Nothing new: closing again finishes it.
    w, co, unblock = blocked()
    try: r = js(wk(A, "close", w["id"], "--json", code=1))
    finally: unblock()
    assert not r["removed"], r
    wk(A, "close", w["id"]); assert not co.exists() and leftovers(A) == [] and show(saved(w), "u") == "u", leftovers(A)
    # Something written since is never deleted.
    w, co, unblock = blocked()
    try:
        r = js(wk(A, "close", w["id"], "--json", code=1))
        left = where(co, w["id"])
        if WINDOWS: assert left == co and (co / ".git").exists(), "the checkout was to be kept whole"
        (left / "new.txt").write_text("written since")
    finally: unblock()
    left = where(co, w["id"])
    for verb in (["reap"], ["close", w["id"]], ["close", w["id"]]):
        wk(A, *verb, code=None)
        assert (left / "new.txt").exists() or (on_keeper(saved(w)) and show(saved(w), "new.txt") == "written since"), verb
    if left.exists():
        r = js(wk(A, "close", w["id"], "--json", code=1)); assert str(left) in r["reason"].replace("\\", "/") and "new.txt" in r["reason"], r
        shutil.rmtree(left); wk(A, "close", w["id"])
    assert not co.exists() and leftovers(A) == [], leftovers(A)
    # A removal by an older gitd that stopped after `.git` had gone.
    w = start(A, "--task", "old"); co = pathlib.Path(w["dir"]); w = w["worker"]; (co / "u").write_text("u"); wk(A, "save", w["id"])
    record = A / "work" / "proj" / f"{w['id']}.json"; data = json.loads(record.read_text()); data["state"] = "closing"; record.write_text(json.dumps(data))
    (co / ".git").unlink(); (co / "new.txt").write_text("written since"); (co / "f0").write_text("changed since\n")
    r = js(wk(A, "close", w["id"], "--json", code=1))
    assert (co / "new.txt").read_text() == "written since" and "new.txt" in r["reason"] and "f0" in r["reason"], r
    (co / "new.txt").unlink(); (co / "f0").write_text("0\n")
    assert js(wk(A, "close", w["id"], "--json"))["removed"] and not co.exists()

def names_the_file_system_merges():
    """A commit whose names this file system cannot keep apart is not checked out, however it
    takes them for one, so no file is lost and no file's content is saved under two names."""
    seed = TMP / "seed"; refused = []
    pairs = {"unicode": ("caf\u00e9", "cafe\u0301"), "sharp-s": ("stra\u00dfe", "STRASSE"), "case": ("Notes", "notes")}
    for label, (a, b) in pairs.items():
        (TMP / f"probe-{a}").write_text(""); merges = (TMP / f"probe-{b}").exists(); (TMP / f"probe-{a}").unlink()
        for how, second in (("differ", b"two\n"), ("same", b"one\n")):
            blobs = [run("git", "hash-object", "-w", "--stdin", cwd=seed, inp=x).out.strip() for x in (b"one\n", second)]
            listing = "".join(f"100644 blob {oid}\t{name}\0" for oid, name in zip(blobs, (a, b)))
            tree = run("git", "mktree", "-z", cwd=seed, inp=listing.encode()).out.strip()
            branch = f"merged-{label}-{how}"
            git("push", "-q", "origin", f"{git('commit-tree', '-m', branch, tree, cwd=seed)}:refs/heads/{branch}", cwd=seed)
            before = leftovers(A)
            for verb in (["open", "proj", branch], ["start", "proj", "--base", branch], ["resume", "proj", branch]):
                r = wk(A, *verb, code=None)
                if merges:
                    assert r.returncode == 1 and leftovers(A) == before, (branch, verb[0], r.returncode, r.out, r.err)
                    refused.append(branch)
                    assert "one name" in r.err or "ignores case" in r.err, r.err
                else:
                    assert r.returncode == 0, (branch, verb[0], r.err)
                    wk(A, "close", pathlib.Path(r.out.strip().splitlines()[0]).name)
    print(f"     ({len(set(refused))} of {2 * len(pairs)} such commits cannot be checked out here)")

def batch_agents():
    """An agent that is a .cmd file, as npm installs them, runs with its arguments as they were
    given; arguments that cmd.exe would read as commands are refused before anything is made."""
    bin = TMP / "npm bin (x)"; bin.mkdir(); got = TMP / "args.json"
    (bin / "args.py").write_text(f"import json, sys\nopen(r'{got}', 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\nsys.exit(int(sys.argv[1] == 'fail') * 3)\n")
    (bin / "agent.cmd").write_text(f'@ECHO off\n"{sys.executable}" "%~dp0args.py" %*\n', newline="\r\n")
    (bin / "agent").write_text("#!/bin/sh\necho the wrong one\n")  # npm puts this beside it
    env = {"PATH": str(bin).replace("/", "\\") + os.pathsep + ENV["PATH"]}
    words = ["plain", "two words", "", "a(b)c", "(x) y", "trail\\", "sp ace\\", "k=v;w,z", "caf\u00e9 \u00fc", "--flag=1"]
    for name in ("agent", "agent.cmd", bin / "agent.cmd"):
        got.unlink(missing_ok=True)
        wk(A, "start", "proj", "--", name, *words, env=env)
        assert json.loads(got.read_text(encoding="utf-8")) == words, (name, got.read_text(encoding="utf-8"))
    wk(A, "start", "proj", "--", "agent", "fail", env=env, code=3)
    assert leftovers(A) == [] and ps(A) == []
    for bad in ("a&whoami", "a|b", "<x", "x>y", "x^y", "%PATH%", "bang!", 'q"uote', "line\nbreak", 'x" & whoami & "'):
        got.unlink(missing_ok=True)
        for verb in (["start", "proj"], ["open", "proj", "main"]):
            r = wk(A, *verb, "--", "agent", "ok", bad, env=env, code=1)
            assert "cmd.exe" in r.err and not got.exists() and leftovers(A) == [] and ps(A) == [], (bad, verb, r.err)

def names_windows_cannot_hold():
    """A commit with a name that is no file name on Windows is refused with the name and why,
    and leaves nothing behind."""
    seed = TMP / "seed"
    blob = run("git", "hash-object", "-w", "--stdin", cwd=seed, inp=b"x\n").out.strip()
    for label, name in (("device", "aux.txt"), ("dot", "name.")):
        tree = run("git", "mktree", "-z", cwd=seed, inp=f"100644 blob {blob}\t{name}\0".encode()).out.strip()
        branch = f"unwritable-{label}"
        git("push", "-q", "origin", f"{git('commit-tree', '-m', branch, tree, cwd=seed)}:refs/heads/{branch}", cwd=seed)
        before = leftovers(A)
        for verb in (["open", "proj", branch], ["start", "proj", "--base", branch], ["resume", "proj", branch]):
            r = wk(A, *verb, code=None)
            # Some Windows versions and git settings do take such a name.
            if r.returncode == 0: wk(A, "close", pathlib.Path(r.out.strip().splitlines()[0]).name); continue
            assert name in r.err and "Windows" in r.err and leftovers(A) == before, (verb[0], r.err, leftovers(A))
    assert not list((A / "work").glob("*/case-probe")), "a probe file was left"

def set_record(w, **change):
    rec = A / "work" / "proj" / f"{w['id']}.json"
    rec.write_text(json.dumps({**json.loads(rec.read_text()), **change}))
def set_aside(w, co, *save):
    """`w` as a close that stopped after moving the checkout aside leaves it."""
    wk(A, "save", w["id"], *save); set_record(w, state="closing")
    aside = co.parent / f".{co.name}.removing"; os.rename(co, aside); return aside
def refused_close(w, *named, flags=()):
    r = js(wk(A, "close", w["id"], "--json", *flags, code=1)); assert not r["removed"], r
    for n in named: assert n in r["reason"], (n, r["reason"])
def delete_and_close(w, tree):
    """What the refusal tells a person to do."""
    shutil.rmtree(tree); wk(A, "close", w["id"]); assert leftovers(A) == [], leftovers(A)
def with_submodule(co, *config):
    sub = TMP / "submodule"
    if not sub.exists(): git("init", "-q", sub); (sub / "f").write_text("f\n"); git("add", "f", cwd=sub); git("commit", "-qm", "f", cwd=sub)
    git("-c", "protocol.file.allow=always", *config, "submodule", "add", "-q", sub, "sm", cwd=co); git("commit", "-qm", "sm", cwd=co)

def late_writes():
    """What appears while closing is saved by another round; what keeps appearing stops the close."""
    def shim(name, body):
        # `rev-parse HEAD^{tree}` is the last git run before the checkout is moved.
        d = TMP / name; d.mkdir(); (d / "git").write_text(f'#!/bin/sh\ncase "$*" in *"^{{tree}}"*) {body};; esac\nexec {shutil.which("git")} "$@"\n'); (d / "git").chmod(0o755)
        return {"PATH": f"{d}:{ENV['PATH']}"}
    w = start(A)["worker"]; co = checkout(w); (co / "u").write_text("u"); git_ = shutil.which("git")
    body = f'if [ ! -e {TMP}/once ]; then : > {TMP}/once; cd {co}; echo LATE > late; echo c > c; {git_} add c; {git_} commit -qm late; fi'
    wk(A, "close", w["id"], env=shim("late-once", body))
    assert not co.exists() and show(saved(w), "late") == "LATE" and show(w["branch"], "c") == "c" and leftovers(A) == []
    w = start(A)["worker"]; co = checkout(w)
    r = js(wk(A, "close", w["id"], "--json", code=1, env=shim("late-always", f"echo more >> {co}/shared.txt")))
    assert not r["removed"] and "shared.txt" in r["reason"] and co.is_dir() and not (co.parent / f".{co.name}.removing").exists(), r
    assert (co / "shared.txt").read_text().count("more") == 3
    wk(A, "close", w["id"]); assert leftovers(A) == []

def leftover_keeps_tracked():
    """Build output and `discard.<repo>` paths may go only if they are ignored and untracked."""
    config = (A / "config").read_text(); (A / "config").write_text(config + "discard.proj = gen/\n")
    try:
        w = start(A)["worker"]; co = checkout(w)
        for f in ("build/run.sh", "dist/r", "gen/api.txt"): (co / f).parent.mkdir(); (co / f).write_text("orig\n")
        git("add", "-A", "-f", cwd=co); git("commit", "-qm", "built", cwd=co)
        aside = set_aside(w, co)
        for f in ("build/run.sh", "dist/r", "gen/api.txt", "build/notes.txt"): (aside / f).write_text("EDITED\n")
        refused_close(w, "build/run.sh", "dist/r", "gen/api.txt", "build/notes.txt")
        set_record(w, pid=999999, pid_start=1)
        r = js(wk(A, "reap", "--json", code=1)); assert not r[0]["removed"] and (aside / "dist" / "r").read_text() == "EDITED\n", r
        set_record(w, pid=0, pid_start=0); delete_and_close(w, aside)
    finally: (A / "config").write_text(config)

def leftover_unreadable():
    w = start(A)["worker"]; co = checkout(w); aside = set_aside(w, co)
    (aside / "priv").mkdir(); (aside / "priv" / "work").write_text("w"); (aside / "priv").chmod(0)
    try:
        if os.access(aside / "priv", os.R_OK): raise Skip("permissions do not stop this user")
        refused_close(w, "cannot be checked", "priv")
    finally: (aside / "priv").chmod(0o755)
    assert (aside / "priv" / "work").read_text() == "w"
    delete_and_close(w, aside)

def submodule_hidden_edit():
    w = start(A)["worker"]; co = checkout(w); with_submodule(co)
    (co / "sm" / "f").write_text("HIDDEN\n"); git("update-index", "--assume-unchanged", "f", cwd=co / "sm")
    refused_close(w, "sm/f"); assert (co / "sm" / "f").read_text() == "HIDDEN\n"
    git("update-index", "--no-assume-unchanged", "f", cwd=co / "sm"); git("checkout", "-q", "f", cwd=co / "sm")
    wk(A, "close", w["id"]); assert leftovers(A) == []

def submodule_crlf():
    """CRLF written by a submodule's checkout is no edit, also once git has to read the file again."""
    w = start(A)["worker"]; co = checkout(w); with_submodule(co, "-c", "core.autocrlf=true")
    f = co / "sm" / "f"; assert b"\r\n" in f.read_bytes(); os.utime(f, (f.stat().st_atime, f.stat().st_mtime - 10))
    wk(A, "close", w["id"]); assert not co.exists() and leftovers(A) == []

def leftover_commit():
    w = start(A)["worker"]; co = checkout(w); aside = set_aside(w, co)
    (aside / "t").write_text("t"); git("add", "t", cwd=aside); git("commit", "-qm", "after", cwd=aside)
    tip = git("rev-parse", "HEAD", cwd=aside)
    refused_close(w, f"commit {tip[:12]}")
    delete_and_close(w, aside); assert on_keeper(tip + "^{commit}")

def staged_only():
    """A checkout a close left whole, then worked in: what is only staged counts too."""
    w = start(A)["worker"]; co = checkout(w); (co / "u").write_text("u"); wk(A, "save", w["id"]); set_record(w, state="closing")
    (co / "s").write_text("STAGED-ONLY"); git("add", "s", cwd=co); (co / "s").unlink(); (co / "u").unlink()
    refused_close(w, "(staged changes)"); assert git("show", ":s", cwd=co) == "STAGED-ONLY"
    git("reset", "-q", cwd=co); wk(A, "close", w["id"]); assert leftovers(A) == []

def mount_inside():
    """Nothing mounted below a checkout is deleted or has its permissions changed."""
    if not shutil.which("unshare") or run("unshare", "-rm", "true", code=None).returncode: raise Skip("needs unprivileged mounts")
    outside = TMP / "mounted"; (outside / "ro").mkdir(parents=True); (outside / "ro" / "k").write_text("k"); (outside / "ro").chmod(0o555)
    w = start(A)["worker"]; co = checkout(w); (co / ".gitignore").write_text("*.o\ntarget/\n"); (co / "target").mkdir()
    r = run("unshare", "-rm", "sh", "-c", f"mount --bind {outside} {co}/target && {GITD} --root {A} worker close {w['id']} --json", code=1)
    assert "mounted at" in js(r)["reason"] and co.is_dir(), r.out
    assert (outside / "ro" / "k").read_text() == "k" and (outside / "ro").stat().st_mode & 0o777 == 0o555
    (outside / "ro").chmod(0o755); wk(A, "close", w["id"]); assert leftovers(A) == []

def interrupted_submodule_close():
    for partly in (False, True):
        w = start(A)["worker"]; co = checkout(w); with_submodule(co); aside = set_aside(w, co)
        if partly: (aside / "sm" / ".git").unlink()
        wk(A, "close", w["id"]); assert not aside.exists() and leftovers(A) == [], leftovers(A)

def leftover_discard_ignored():
    w = start(A)["worker"]; co = checkout(w); (co / ".gitignore").write_text("*.o\n*.local\n"); (co / "x.local").write_text("x")
    aside = set_aside(w, co); refused_close(w, "x.local")
    wk(A, "close", w["id"], "--discard-ignored"); assert not aside.exists() and leftovers(A) == []
    # A removal that already took the `.gitignore`: the rules are the snapshot's.
    w = start(A)["worker"]; co = checkout(w); (co / ".gitignore").write_text("build/\n"); (co / "build").mkdir(); (co / "build" / "out").write_text("o")
    aside = set_aside(w, co); (aside / ".gitignore").unlink()
    wk(A, "close", w["id"]); assert not aside.exists() and leftovers(A) == []

def closing_state_after_save():
    w = start(A)["worker"]; co = checkout(w); (co / "u").write_text("u"); wk(A, "save", w["id"])
    set_record(w, state="closing"); (co / "more").write_text("MORE"); wk(A, "save", w["id"])
    assert ps(A)[0]["state"] == "saved", ps(A)
    set_record(w, state="closing"); (co / "newer").write_text("NEWER")
    r = js(wk(A, "resume", "proj", w["id"], "--json"))["resumed"]["worker"]
    assert (checkout(r) / "newer").read_text() == "NEWER"
    (co / "u").unlink(); wk(A, "save", w["id"])
    for x in (w, r): wk(A, "close", x["id"])
    assert leftovers(A) == []

def shared_branch_kept():
    """Closing a worker leaves alone a branch that another worker or checkout is on."""
    git("push", "-q", "origin", "HEAD:refs/heads/feat", cwd=TMP / "seed")
    store = A / "work" / "proj" / "store.git"
    def opened_on_feat():
        w = js(wk(A, "open", "proj", "feat", "--json"))["worker"]; return w, checkout(w)
    def usable(co, tip):
        assert git("symbolic-ref", "HEAD", cwd=co) == "refs/heads/feat" and git("rev-parse", "HEAD", cwd=co) == tip
        assert git("status", "--porcelain", cwd=co) == "" and git("config", "branch.feat.remote", cwd=co)
        assert "feat:refs/remotes/origin/feat" in git("config", "--get-all", "remote.origin.fetch", cwd=co)
    def commit(co, name): (co / name).write_text(name); git("add", name, cwd=co); git("commit", "-qm", name, cwd=co); return git("rev-parse", "HEAD", cwd=co)
    # Another worker is on it.
    a, ca = opened_on_feat(); git("switch", "-q", "-c", "elsewhere", cwd=ca)
    b, cb = opened_on_feat(); tip = commit(cb, "one")
    wk(A, "close", a["id"]); usable(cb, tip)
    # The last one to close cleans up.
    wk(A, "close", b["id"]); assert leftovers(A) == ["refs/heads/elsewhere"], leftovers(A)
    git("branch", "-q", "-D", "elsewhere", cwd=store)
    # Another worker's checkout was switched to it.
    a, ca = opened_on_feat(); git("switch", "-q", "-c", "elsewhere", cwd=ca)
    c = start(A)["worker"]; cc = checkout(c); git("switch", "-q", "feat", cwd=cc); tip = git("rev-parse", "HEAD", cwd=cc)
    wk(A, "close", a["id"]); usable(cc, tip)
    wk(A, "close", c["id"])
    git("branch", "-q", "-D", "elsewhere", "feat", cwd=store); assert leftovers(A) == [], leftovers(A)

def repo_at(d, *, pushed=False):
    """A repository of its own in `d`, whose only commit is on its remote or nowhere else."""
    d.mkdir(parents=True, exist_ok=True); git("init", "-q", cwd=d); (d / "h").write_text("history"); git("add", "h", cwd=d); git("commit", "-qm", "h", cwd=d); (d / "h").unlink()
    if pushed: git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=d)

def nested_history():
    """The commits of a repository inside the checkout are saved nowhere, whatever directory it is in."""
    for d in ("dist/lib", "plain/lib"):
        w = start(A)["worker"]; co = checkout(w); (co / d).mkdir(parents=True); (co / d / "x").write_text("x\n"); git("add", "-A", "-f", cwd=co); git("commit", "-qm", "t", cwd=co)
        repo_at(co / d); r = js(wk(A, "close", w["id"], "--json", code=1)); assert not r["removed"] and d in r["local"][0], r
        shutil.rmtree(co / d / ".git"); wk(A, "close", w["id"]); assert leftovers(A) == []
    # Tools clone into ignored directories. Such a clone may go, unless somebody committed in it.
    w = start(A)["worker"]; co = checkout(w); (co / ".gitignore").write_text(".venv/\nbuild/\n")
    repo_at(co / ".venv/src/dep", pushed=True); repo_at(co / "build/_deps/lib", pushed=True); (co / "build/fixture/.git").mkdir(parents=True)
    repo_at(co / ".venv/src/mine"); r = js(wk(A, "close", w["id"], "--json", code=1)); assert not r["removed"] and len(r["local"]) == 1 and ".venv/src/mine" in r["local"][0], r
    shutil.rmtree(co / ".venv/src/mine"); wk(A, "close", w["id"]); assert not co.exists() and leftovers(A) == []
    # Made in what an interrupted close left.
    w = start(A)["worker"]; co = checkout(w); (co / "plain").mkdir(); (co / "plain/x").write_text("x\n"); aside = set_aside(w, co)
    repo_at(aside / "plain"); refused_close(w, "plain/ (the commits in it)"); delete_and_close(w, aside)

def written_while_deleting():
    """A file that turns up during the deletion makes it fail; the second try must not take the file."""
    w = start(A)["worker"]; co = checkout(w); aside = co.parent / f".{co.name}.removing"; (co / ".gitignore").write_text("node_modules/\n")
    for i in range(300):
        d = co / "node_modules" / f"p{i}"; d.mkdir(parents=True)
        for j in range(100): (d / f"f{j}").write_bytes(b"")
    wrote = []
    def write():
        while not aside.exists(): time.sleep(0.0005)
        try:
            while len(os.listdir(aside / "node_modules")) == 300: pass
        except OSError: pass
        try: (aside / "new.txt").write_text("precious"); wrote.append(1)
        except OSError: pass
    t = threading.Thread(target=write); t.start(); r = js(wk(A, "close", w["id"], "--json", code=None)); t.join()
    assert not (r["removed"] and wrote), "the file is lost"
    if r["removed"]: raise Skip("the deletion was over before the file was written")
    assert "new.txt" in r["reason"] and (aside / "new.txt").read_text() == "precious", r
    delete_and_close(w, aside)

CASES = [lifecycle, usage, crash_and_reap, resume_elsewhere, parallel, vanishing_records, sweep_after_plain_fetch, autosave, keeper_down, subagents, ctrl_c, secrets, results, watch, opened, hidden_work, removal, shared_store, secret_ctrl_c, killed_git, detached, secret_in_files, stopped_autosave, build_note, setup_command, for_supervisors, written_while_closing, stale_shallow_lock, add_fails, close_together, saved_refs, saved_refs_kept, saved_refs_open, saved_refs_interrupted, saved_refs_side_branch, names_differing_in_case, crlf_checkout, empty_repository, autocrlf_true, named_branch, discard_config, links_out_of_the_checkout, removal_fails_part_way, ctrl_c_autosave, names_the_file_system_merges, batch_agents, names_windows_cannot_hold, late_writes, leftover_keeps_tracked, leftover_unreadable, submodule_hidden_edit, leftover_commit, staged_only, mount_inside, interrupted_submodule_close, leftover_discard_ignored, closing_state_after_save, shared_branch_kept, submodule_crlf, nested_history, written_while_deleting]
class Skip(Exception): pass
# What cannot be run on Windows, and why.
ONLY_ON_WINDOWS = {batch_agents, names_windows_cannot_hold}
NOT_ON_WINDOWS = {
    setup_command: "setup commands are not run on Windows", for_supervisors: "uses sh scripts as programs",
    secrets: "`secret` is refused on Windows", secret_ctrl_c: "`secret` is refused on Windows", secret_in_files: "`secret` is refused on Windows",
    killed_git: "shims `git` with a sh script and signals it", written_while_closing: "shims `git` with a sh script",
    saved_refs_interrupted: "shims `git` with a sh script", removal: "needs Unix permissions",
    stale_shallow_lock: "a stale lock is not removed on Windows", add_fails: "needs `ulimit -f`",
    late_writes: "shims `git` with a sh script", leftover_unreadable: "needs Unix permissions", mount_inside: "needs Linux mounts",
}
passed, failed, skipped = 0, [], []
try:
    setup()
    for fn in CASES:
        if ONLY and fn.__name__ not in ONLY: continue
        if not WINDOWS and fn in ONLY_ON_WINDOWS: continue
        if WINDOWS and fn in NOT_ON_WINDOWS: skipped.append(fn.__name__); print(f"skip {fn.__name__} ({NOT_ON_WINDOWS[fn]})"); continue
        if fn in (secrets, secret_ctrl_c) and not (shutil.which("age") and shutil.which("age-keygen")): skipped.append(fn.__name__); print("skip secrets (no age)"); continue
        t = time.time()
        try: fn(); passed += 1; print(f"ok   {fn.__name__} ({time.time()-t:.1f}s)", flush=True)
        except Skip as e: skipped.append(fn.__name__); print(f"skip {fn.__name__} ({e})", flush=True)
        except Exception as e:
            import traceback; failed.append(fn.__name__); print(f"FAIL {fn.__name__}: {traceback.format_exc()[-2500:]}", flush=True)
            for root in (A, B):
                for x in ps(root): wk(root, "close", x["id"], "--discard-local", "--discard-ignored", "--allow-secrets", code=None)
finally:
    for p in procs:
        if p.poll() is None:
            try: kill_tree(p)
            except ProcessLookupError: pass
    if server: server.kill()
    if not failed: shutil.rmtree(TMP, ignore_errors=True)
    else: print(f"left {TMP}")
print(f"{passed} passed, {len(failed)} failed, {len(skipped)} skipped: {failed}")
sys.exit(1 if failed else 0)
