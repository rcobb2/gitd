"""Black-box checks of `gitd secret` with a real built binary.

usage: python3 -I tests/secret.py GITD_BINARY      (age, age-keygen and ssh-keygen on PATH)

Every value used here is invented. There is no replicator yet, so files are copied between the two
roots by hand; gitd verifies them when it reads them.
"""
import base64, fcntl, json, os, pathlib, pty, select, shlex, shutil, signal, subprocess, sys, tempfile, termios, time

GITD = os.path.abspath(sys.argv[1])
TMP = pathlib.Path(tempfile.mkdtemp(prefix="gitd-secret-")); A = TMP / "alpha"; B = TMP / "beta"
TOOLS = {k: shutil.which(n) for k, n in (("age", "age"), ("age_keygen", "age-keygen"), ("ssh_keygen", "ssh-keygen"))}
assert all(TOOLS.values()), f"needed on PATH: age, age-keygen, ssh-keygen ({TOOLS})"
ENV = {"PATH": os.environ["PATH"], "HOME": str(TMP), "TMPDIR": str(TMP), "LC_ALL": "C"}

PIPED = "tok-FAKE-piped-7d1c9a"; TYPED = "tok-FAKE-typed-55e0b2"; REPO = "tok-FAKE-repo-91aa04"
ARGUED = "tok-FAKE-on-the-command-line-3c3c"; MULTI = "line-one-FAKE-8811\nline-two-FAKE-2299"
SECRETS = [PIPED, TYPED, REPO, ARGUED, *MULTI.split("\n")]
LOG = []        # everything gitd printed, apart from the one deliberately unmasked run
passed = 0

def root(path):
    path.mkdir(); (path / "secret").mkdir(mode=0o700)
    (path / "config").write_text(f"node = {path.name}\n")
    # Each tool is wrapped to record the arguments gitd gives it.
    lines = []
    for key, real in TOOLS.items():
        w = TMP / f"wrap-{key}"
        w.write_text(f'#!/bin/sh\nprintf "%s\\n" "{key} $*" >> {shlex.quote(str(TMP / "argv.log"))}\nexec {shlex.quote(real)} "$@"\n')
        w.chmod(0o755); lines.append(f"{key} = {w}\n")
    (path / "secret" / "tools").write_text("".join(lines))

def g(r, *a, inp=b"", code=0, log=True):
    p = subprocess.run([GITD, "secret", *a, "--root", str(r)] if "--" not in a else [GITD, "secret", "--root", str(r), *a],
                       input=inp, capture_output=True, env=ENV, cwd=TMP, timeout=60)
    out, err = p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace")
    if log: LOG.extend([out, err])
    assert p.returncode == code, f"{a[:2]} -> {p.returncode}, wanted {code}\n{out}\n{err}"
    return out, err

def sh(r, script, *names, opts=(), **k):
    flags = [x for n in names for x in ("-s", n)]
    return g(r, "run", *opts, *flags, "--", "sh", "-c", script, **k)

class Term:
    """gitd on a pseudo-terminal that is its controlling terminal."""
    def __init__(self, r, *a, piped=False):
        self.m, self.s = pty.openpty(); self.seen = b""; self.at = 0
        args = [GITD, "secret", "--root", str(r), *a]
        self.p = subprocess.Popen(args, stdin=subprocess.PIPE if piped else self.s, stdout=self.s, stderr=self.s,
                                  env=ENV, cwd=TMP, start_new_session=True,
                                  preexec_fn=lambda: fcntl.ioctl(1, termios.TIOCSCTTY, 0))
    def read(self, wait=0.05):
        if select.select([self.m], [], [], wait)[0]: self.seen += os.read(self.m, 65536)
    def expect(self, text):
        end = time.time() + 30
        while text.encode() not in self.seen[self.at:]:
            assert time.time() < end, f"no {text!r} in {self.seen!r}"
            self.read()
        self.at = self.seen.index(text.encode(), self.at) + len(text)
    def send(self, text): os.write(self.m, text.encode())
    def close(self, code=0):
        end = time.time() + 30
        while self.p.poll() is None:
            assert time.time() < end, f"still running: {self.seen!r}"
            self.read()
        for _ in range(5): self.read(0.02)
        try: lflag = termios.tcgetattr(self.s)[3]
        except termios.error: lflag = termios.tcgetattr(self.m)[3]  # macOS revokes the slave when its session ends
        assert lflag & termios.ECHO and lflag & termios.ICANON, "the terminal was left raw"
        os.close(self.m); os.close(self.s)
        text = self.seen.decode(errors="replace"); LOG.append(text)
        assert self.p.returncode == code, f"-> {self.p.returncode}, wanted {code}\n{text}"
        return text

def check(name, fn):
    global passed
    t = time.time(); fn(); passed += 1; print(f"ok   {name} ({time.time()-t:.1f}s)", flush=True)

def data(r): return r / "secret" / "data"
def replicate(src, dst): shutil.copytree(data(src), data(dst), dirs_exist_ok=True)
def line(r): return g(r, "id")[0].split()
def fp(r): return json.loads(g(r, "id", "--json")[0])["fingerprint"]

def usage():
    out, _ = g(A, "help"); assert "usage: gitd secret" in out and "--fingerprint" in out
    for a in ([], ["bogus"], ["list", "--nope"], ["list", "extra"], ["rm"], ["revoke"], ["approve", "beta"], ["run", "-s", "X"],
              ["run", "--", "true"], ["run", "-s", "X", "true"], ["run", "--json", "-s", "X", "--", "true"],
              ["set"], ["list", "--repo"], ["list", "--repo", "../x"], ["id", "--only", "x"]):
        g(A, *a, code=2)

def values_are_never_arguments():
    for a in (["set", "TOKEN", ARGUED], ["set", f"TOKEN={ARGUED}"], ["set", "TOKEN", "--value", ARGUED],
              ["set", "TOKEN", f"--value={ARGUED}"], ["set", "TOKEN", "--", ARGUED]):
        out, err = g(A, *a, code=2)
        assert "never taken from the command line" in err and ARGUED not in out + err, err
    # Mistakes that are not recognisable as a value are not quoted back either.
    for a, code in ((["set", ARGUED], 2), ([ARGUED], 2), (["rm", ARGUED], 1), (["revoke", ARGUED + "!"], 2),
                    (["set", "TOKEN", "--only", ARGUED + "!"], 2), (["list", "--repo", ARGUED + "/../x"], 2)):
        out, err = g(A, *a, code=code); assert ARGUED not in out + err, err
    assert json.loads(g(A, "list", "--json")[0]) == []

def two_machines():
    out, _ = g(A, "init"); assert "alpha is an approved machine" in out
    out, err = g(B, "id"); words = out.split()
    assert out.count("\n") == 1 and words[0] == "beta" and words[1].startswith("age1") and len(words) == 3
    assert "fingerprint: " in err
    assert "no terminal" in g(A, "approve", *words, code=1)[1]
    want = fp(B)
    for flags in ([], ["--fingerprint", fp(A)]):
        out, err = g(A, "approve", *words, *flags, code=1)
        assert want not in out + err, err
    assert [m["name"] for m in json.loads(g(A, "machines", "--json")[0])] == ["alpha"]
    g(A, "approve", "beta", "age1nonsense", words[2], code=2)
    out, err = g(A, "approve", *words, "--fingerprint", fp(B).upper())
    assert "approved beta" in out and f"gitd secret approve alpha " in out
    # The newcomer confirms by typing: first wrongly, then as shown.
    mine = line(A)
    want = fp(A)
    t = Term(B, "approve", *mine); t.expect("type the fingerprint it shows:"); t.send("0000-0000\n")
    text = t.close(1); assert "nothing was approved" in text and want not in text, text
    t = Term(B, "approve", *mine); t.expect("type the fingerprint it shows:"); t.send(want.upper() + "\n")
    assert "approved alpha" in t.close()
    status = {m["name"]: m["status"] for m in json.loads(g(B, "machines", "--json")[0])}
    assert status["beta"] == "self" and status["alpha"] == "trusted", status

def piped_values():
    out, _ = g(A, "set", "TOKEN", inp=(PIPED + "\n").encode()); assert out == "stored _all:TOKEN\n"
    j = json.loads(g(A, "set", "TOKEN", "--repo", "team/app.git", "--json", inp=REPO.encode())[0])
    assert j == {"scope": "team/app", "name": "TOKEN", "pending": []}
    g(A, "set", "MULTI", inp=(MULTI + "\n").encode())
    assert "empty" in g(A, "set", "TOKEN", inp=b"", code=1)[1] and "empty" in g(A, "set", "TOKEN", inp=b"\n", code=1)[1]
    assert "64 KiB" in g(A, "set", "BIG", inp=b"x" * 70000, code=1)[1]
    assert "NUL" in g(A, "set", "BIG", inp=b"a\0b", code=1)[1]
    assert "cannot be a secret" in g(A, "set", "LD_PRELOAD", inp=b"x", code=1)[1]

def typed_values():
    t = Term(A, "set", "TYPED"); t.expect("Value for TYPED"); t.send(TYPED + "\r"); t.expect("Again: "); t.send(TYPED + "\r")
    text = t.close(); assert "stored _all:TYPED" in text and TYPED not in text, text
    for first, second, say in ((PIPED, TYPED, "differ"), ("ab\x1b[A", "ab\x1b[A", "control characters"), ("", "", "empty")):
        t = Term(A, "set", "TYPED"); t.expect("Value for"); t.send(first + "\r"); t.expect("Again: "); t.send(second + "\r")
        text = t.close(1); assert say in text and PIPED not in text and TYPED not in text, text
    for key in ("\x03", "\x04"):
        t = Term(A, "set", "TYPED"); t.expect("Value for"); t.send("half-" + key)
        assert "cancelled" in t.close(1)
    # Several pasted lines are refused whole, and none of them is echoed or kept.
    for paste in (MULTI.replace("\n", "\r") + "\r", MULTI + "\n", MULTI):
        t = Term(A, "set", "TYPED"); t.expect("Value for"); t.send(paste + ("" if paste.endswith(("\r", "\n")) else "\r" + "x"))
        text = t.close(1); assert "more than one line" in text and "FAKE" not in text, text
    # A trailing CR LF is one line end; backspace removes a whole character.
    t = Term(A, "set", "TYPED"); t.expect("Value for"); t.send(TYPED + "é\x7f\r\n"); t.expect("Again: "); t.send(TYPED + "\r")
    t.close()
    # Told to stop while waiting, gitd restores the terminal (checked by `close`).
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        t = Term(A, "set", "TYPED"); t.expect("Value for"); t.send("half")
        t.p.send_signal(sig); text = t.close(1); assert "cancelled" in text and "half" not in text, text
    assert sh(A, 'test "$TYPED" = "$(printf tok-FAKE-%s typed-55e0b2)"', "TYPED") == ("", "")

def running():
    # The command compares by hash or by halves, so no value is ever on a command line.
    same = 'test "$TOKEN" = "$(printf %s-FAKE-%s tok {})"'
    sh(A, same.format("piped-7d1c9a"), "TOKEN")
    sh(A, same.format("repo-91aa04"), "TOKEN", opts=("--repo", "team/app"))
    sh(A, same.format("piped-7d1c9a"), "TOKEN", opts=("--repo", "other"))
    out, err = sh(A, 'echo "a $TOKEN b"; echo "$MULTI" >&2; printf %s "$TOKEN" | base64; exit 7', "TOKEN", "MULTI", code=7)
    assert out == "a *** b\n***\n" and "FAKE" not in err and "***" in err, (out, err)
    out, _ = sh(A, 'read x; echo "got $x"; printf "%s\\n" "$@"', "TOKEN", inp=b"hello\n")
    assert out.startswith("got hello\n")
    out, _ = g(A, "run", "-s", "TOKEN", "--", "printf", "%s|", "--json", "--root", "-s", "--repo")
    assert out == "--json|--root|-s|--repo|", out
    sh(A, "kill -TERM $$", "TOKEN", code=143)
    sh(A, "exit 255", "TOKEN", code=255)
    out, _ = sh(A, 'echo "$TOKEN"', "TOKEN", opts=("--no-mask",), log=False); assert out == PIPED + "\n"
    assert "no secret called ABSENT" in g(A, "run", "-s", "ABSENT", "--", "echo", "ran", code=1)[1]
    g(A, "run", "-s", "TOKEN", "--", "/nonexistent/program", code=1)
    # Neither gitd's arguments nor the command's carry a value while it runs.
    words = "ps -ww -o command= -p $PPID; ps -ww -o command= -p $$" if sys.platform == "darwin" else "cat /proc/$PPID/cmdline /proc/$$/cmdline | tr '\\0' ' '"
    out, _ = sh(A, words, "TOKEN", "TYPED")
    assert "run" in out and "***" not in out and not any(s in out for s in SECRETS), out

def signals():
    for sig, name in ((signal.SIGTERM, "TERM"), (signal.SIGINT, "INT"), (signal.SIGHUP, "HUP"), (signal.SIGUSR1, "USR1")):
        for opts in ([], ["--no-mask"]):
            p = subprocess.Popen([GITD, "secret", "--root", str(A), "run", *opts, "-s", "TOKEN", "--", "sh", "-c",
                                  f'trap "echo caught; exit 9" {name}; echo ready; while :; do sleep 0.05; done'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=ENV)
            try:
                assert p.stdout.readline() == b"ready\n"
                p.send_signal(sig)
                out, _ = p.communicate(timeout=20)
                assert out == b"caught\n" and p.returncode == 9, (name, opts, out, p.returncode)
            finally:
                p.kill()
    # Ctrl-C at a terminal reaches the command exactly once, masked or not.
    for opts in ([], ["--no-mask"]):
        t = Term(A, "run", *opts, "-s", "TOKEN", "--", "sh", "-c",
                 'n=0; trap "n=\\$((n+1))" INT; echo ready; i=0; while [ $i -lt 20 ]; do sleep 0.05; i=$((i+1)); done; echo "count=$n"; exit 5')
        t.expect("ready"); t.send("\x03")
        assert "count=1" in t.close(5)
    # The same with stdin piped, where the terminal is still the controlling one.
    for opts in ([], ["--no-mask"]):
        t = Term(A, "run", *opts, "-s", "TOKEN", "--", "sh", "-c",
                 'n=0; trap "n=\\$((n+1))" INT; echo ready; i=0; while [ $i -lt 20 ]; do sleep 0.05; i=$((i+1)); done; echo "count=$n"; exit 5',
                 piped=True)
        t.expect("ready"); t.send("\x03")
        assert "count=1" in t.close(5)
    # A signal sent to gitd alone is passed on when the command has left the foreground group.
    # macOS has no `setsid`; a process group of its own is what matters.
    leave = ["setsid"] if shutil.which("setsid") else [sys.executable, "-c", "import os, sys; os.setpgid(0, 0); os.execvp(sys.argv[1], sys.argv[1:])"]
    t = Term(A, "run", "-s", "TOKEN", "--", *leave, "sh", "-c", 'trap "echo caught; exit 9" INT; echo ready; while :; do sleep 0.05; done')
    t.expect("ready"); t.p.send_signal(signal.SIGINT)
    assert "caught" in t.close(9)
    t = Term(A, "run", "--no-mask", "-s", "TOKEN", "--", "sh", "-c", "test -t 0 && test -t 1 && echo tty")
    assert "tty" in t.close()

def listing_and_removal():
    out, _ = g(A, "list")
    assert "_all:TOKEN" in out and "team/app:TOKEN" in out and "readers: alpha, beta" in out and "!!" not in out, out
    only = g(A, "list", "--repo", "other", "--json")[0]
    assert sorted(x["scope"] + ":" + x["name"] for x in json.loads(only)) == ["_all:MULTI", "_all:TOKEN", "_all:TYPED"]
    replicate(A, B)
    sh(B, 'test "$MULTI" = "$(printf "line-one-FAKE-%s\\nline-two-FAKE-%s" 8811 2299)"', "MULTI")
    out, _ = g(A, "set", "PRIVATE", "--only", "alpha", inp=REPO.encode())
    assert "only: alpha" in g(A, "list")[0]
    replicate(A, B)
    assert "not readable here" in g(B, "list")[0]
    g(A, "rm", "PRIVATE")
    assert json.loads(g(A, "rm", "TYPED", "--json")[0])["name"] == "TYPED"
    assert "no such secret" in g(A, "rm", "TYPED", code=1)[1]
    assert "PRIVATE" not in g(A, "list")[0]

def unverifiable_entries_stand_out():
    token = data(A) / "secrets" / "_all" / "TOKEN"; multi = data(A) / "secrets" / "_all" / "MULTI"
    app = data(A) / "secrets" / "team%app" / "TOKEN"
    good = {p: p.read_bytes() for p in (token, multi, app)}
    g(A, "set", "TOKEN", inp=PIPED.encode()); newer = token.read_bytes()
    token.write_bytes(good[token])                                          # replayed
    multi.write_bytes(good[multi].replace(b"\nupdated ", b"\nupdated 1", 1))   # edited
    app.unlink()                                                             # gone
    (data(A) / "secrets" / "_all" / "JUNK").write_bytes(b"junk")
    out, err = g(A, "list", code=1)
    lines = out.splitlines()
    for word, name in (("ROLLBACK", "_all:TOKEN"), ("UNTRUSTED", "_all:MULTI"), ("MISSING", "team/app:TOKEN"), ("BROKEN", "_all:JUNK")):
        assert any(x.startswith(f"!! {word}  {name}") for x in lines[:4]), (word, out)
    assert "4 secret(s) failed verification" in err
    out, _ = g(A, "list", "--repo", "elsewhere", code=1)
    assert "!! MISSING  team/app:TOKEN" in out, out
    out, err = g(A, "list", "--json", code=1)
    assert {x["status"] for x in json.loads(out)} == {"rollback", "untrusted", "missing", "broken"} and "!!" in err
    assert "rollback" in g(A, "run", "-s", "TOKEN", "--", "echo", "ran", code=1)[1]
    token.write_bytes(newer); multi.write_bytes(good[multi]); app.write_bytes(good[app])
    (data(A) / "secrets" / "_all" / "JUNK").unlink()
    g(A, "list")

def revocation():
    out, _ = g(A, "revoke", "beta")
    assert "*** ROTATE THESE SECRETS NOW: beta has had their values ***" in out, out
    for want in ("_all:TOKEN    gitd secret set TOKEN", "_all:MULTI", "team/app:TOKEN    gitd secret set TOKEN --repo team/app"):
        assert want in out, (want, out)
    assert "PRIVATE" not in out
    assert "ROTATE" in g(A, "list")[0]
    out, err = g(A, "revoke", "beta", "--json")
    assert "_all:TOKEN" in json.loads(out)["rotate"] and "*** ROTATE" in err
    replicate(A, B)
    g(B, "run", "-s", "TOKEN", "--", "true", code=1)
    g(A, "revoke", "nobody", code=1)
    g(A, "approve", *line(B), "--fingerprint", fp(B), code=1)

def nothing_leaked():
    hidden = []
    for s in SECRETS:
        b = s.encode(); hidden += [b, base64.b64encode(b).rstrip(b"="), b.hex().encode()]
    for text in LOG:
        for h in hidden: assert h not in text.encode(), f"printed: {h}\n{text}"
    argv = (TMP / "argv.log").read_bytes()
    assert b"age " in argv and b"ssh_keygen " in argv
    for h in hidden: assert h not in argv, f"in a tool's arguments: {h}"
    scanned = 0
    for path in TMP.rglob("*"):
        if path.is_file() and not path.is_symlink():
            content = path.read_bytes(); scanned += 1
            for h in hidden: assert h not in content, f"{h} in {path}"
    assert scanned > 20
    assert len(SECRETS) and not any(p.name.startswith(".tmp") for p in TMP.rglob("*"))

try:
    root(A); root(B)
    for name, fn in (("help and usage errors", usage), ("a value is never an argument", values_are_never_arguments),
                     ("two machines approve each other", two_machines), ("set from a pipe", piped_values),
                     ("set at a terminal", typed_values), ("run", running), ("run forwards signals", signals),
                     ("list and rm", listing_and_removal), ("unverifiable entries stand out", unverifiable_entries_stand_out),
                     ("revoke", revocation), ("no value in output, arguments or files", nothing_leaked)):
        check(name, fn)
    print(f"{passed} passed")
finally:
    shutil.rmtree(TMP, ignore_errors=True)
