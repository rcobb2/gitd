"""Concurrent workers and branch protection, driven by stock Git.

Usage: python3 -I tests/swarm.py GITD_BINARY [--agents 100] [--commits 4]
"""
import argparse
import shutil
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socket
import statistics
import subprocess
import tempfile
import threading
import time


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Trial:
    def __init__(self, directory, binary, protection=True):
        self.directory = directory
        self.binary = binary
        self.root = directory / "keeper"
        self.root.mkdir()
        self.bare = self.root / "repos" / "project.git"
        self.port, tail = free_port(), free_port()
        while tail == self.port:
            tail = free_port()
        self.url = f"http://localhost:{self.port}/project"
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(directory), "TMPDIR": str(directory),
            "GITD_ROOT": str(self.root), "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C",
            **{f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
               for key, value in (("NAME", "Fixture"), ("EMAIL", "fixture@example.com"))},
        }
        self.config = self.root / "config"
        self.config.write_text(f"role = keeper\nnode = swarm\nlocal_port = {self.port}\n"
                               f"tailnet_port = {tail}\nmaintenance = off\n")
        if protection:
            with self.config.open("a") as config:
                config.write("protect.project = release/*,agent/*\nprotect.guarded = main\nprotect.* = locked\n")
        self.gitd("init", "project")
        self.seed = directory / "seed"
        self.git("init", "-q", "-b", "main", self.seed)
        (self.seed / "common").write_text("base\n")
        self.git("add", "common", cwd=self.seed)
        self.git("commit", "-qm", "seed", cwd=self.seed)

    def run(self, *args, cwd=None, env=None, error=None):
        proc = subprocess.run(list(map(str, args)), cwd=cwd or self.directory,
                              env={**self.env, **(env or {})}, capture_output=True,
                              text=True, timeout=240)
        if error is None:
            assert proc.returncode == 0, (args, cwd, proc.stdout, proc.stderr)
        else:
            assert proc.returncode != 0 and error in proc.stderr, (args, proc.stdout, proc.stderr)
        return proc.stdout.strip()

    def git(self, *args, **kwargs):
        return self.run("git", *args, **kwargs)

    def gitd(self, *args, **kwargs):
        return self.run(self.binary, *args, **kwargs)

    def serve(self):
        self.server = subprocess.Popen([self.binary, "serve"], cwd=self.directory,
                                       env=self.env, stdout=subprocess.PIPE, text=True)
        assert self.server.stdout.readline().startswith("serving ")

    def stop(self):
        self.server.terminate()
        self.server.wait(timeout=15)
        self.server.stdout.close()

    def seed_keeper(self):
        self.git("push", "-q", self.url, "main", cwd=self.seed)

    def workers(self, count, commits):
        barrier = threading.Barrier(count)

        def start(index):
            barrier.wait()
            start_at = time.monotonic()
            checkout = Path(self.gitd("worker", "start", "project", "--task", f"job {index}"))
            return checkout, time.monotonic() - start_at

        def work(checkout):
            ids = []
            trace = self.directory / "maintenance-trace.json"
            for step in range(commits):
                env = {"GIT_TRACE2_EVENT": str(trace)} if step == 0 and checkout == checkouts[0] else {}
                (checkout / checkout.name).write_text(f"{step}\n")
                self.git("add", checkout.name, cwd=checkout)
                self.git("commit", "-qm", f"step {step}", cwd=checkout, env=env)
                ids.append(self.git("rev-parse", "HEAD", cwd=checkout))
                self.git("push", "-q", cwd=checkout)
            return ids

        def close(checkout):
            barrier.wait()
            start_at = time.monotonic()
            self.gitd("worker", "close", cwd=checkout)
            assert not checkout.exists(), checkout
            return time.monotonic() - start_at

        with ThreadPoolExecutor(max_workers=count) as pool:
            started = list(pool.map(start, range(count)))
            checkouts = [checkout for checkout, _ in started]
            history = list(pool.map(work, checkouts))
            closed = list(pool.map(close, checkouts))
        expected = {oid for ids in history for oid in ids}
        assert len(expected) == count * commits
        heads = self.git("rev-list", "--branches=agent/*", cwd=self.bare).splitlines()
        assert expected <= set(heads), expected - set(heads)
        print(f"{count} workers, {len(expected)} commits: median start "
              f"{statistics.median(t for _, t in started):.3f}s, close {statistics.median(closed):.3f}s",
              flush=True)
        return self.directory / "maintenance-trace.json"

    def check_commit_during_save(self):
        """A commit between a snapshot's files and its HEAD must not come back as undone."""
        here = Path(self.gitd("worker", "start", "project").splitlines()[-1])
        real, shims, count = shutil.which("git"), self.directory / "shims", self.directory / "count"
        shims.mkdir()
        (shims / "git").write_text(f"""#!/bin/sh
{real} "$@"; rc=$?
case "$*" in *write-tree*) echo x >> {count}
  if [ $(wc -l < {count}) = 2 ]; then
    env -u GIT_INDEX_FILE sh -c 'cd {here} && echo new > new && {real} add new && {real} commit -qm new' >&2
  fi;; esac
exit $rc
""")
        (shims / "git").chmod(0o755)
        self.run("env", f"PATH={shims}:{os.environ['PATH']}", self.binary, "worker", "save", here.name)
        assert self.git("log", "-1", "--format=%s", cwd=here) == "new", "the shim never committed"
        saved = self.git("for-each-ref", "--format=%(refname)", f"refs/heads/agent/*/{here.name}/_saved", cwd=self.bare)
        assert self.git("show", f"{saved}:new", cwd=self.bare) == "new", "the snapshot has the commit but not its files"
        self.gitd("worker", "close", here.name)

    def check_protection(self, case):
        seed = self.seed
        base = self.git("rev-parse", "HEAD", cwd=seed)
        if case == "default":
            unrelated = self.git("commit-tree", f"{base}^{{tree}}", "-m", "unrelated", cwd=seed)
            self.git("push", "-qf", self.url, f"{unrelated}:main", cwd=seed, error="default branch")
            self.git("push", "-q", self.url, ":main", cwd=seed, error="default branch")
            assert self.git("rev-parse", "main", cwd=self.bare) == base
            return
        self.git("push", self.url, "HEAD:release/new", cwd=seed, error="gitd land")
        # The first push makes a protected default branch. The next one is refused.
        guarded = self.url.removesuffix("project") + "guarded"
        self.gitd("init", "guarded")
        self.git("push", "-q", guarded, f"{base}:refs/heads/main", cwd=seed)
        ahead = self.git("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "ahead", cwd=seed)
        self.git("push", guarded, f"{ahead}:main", cwd=seed, error="protected branch")
        self.git("push", self.url, "HEAD:locked", cwd=seed, error="gitd land")
        # A repository may have the name of something gitd keeps in another one's directory.
        self.gitd("init", "guarded/store.tmp")
        self.git("push", "-q", f"{guarded}/store.tmp", f"{base}:refs/heads/main", cwd=seed)
        here = Path(self.gitd("worker", "start", "guarded/store.tmp").splitlines()[-1])
        (here / "precious").write_text("not saved yet")
        self.gitd("worker", "start", "guarded")
        assert (here / "precious").read_text() == "not saved yet"
        self.git("push", "-q", self.url, "HEAD:topic", cwd=seed)
        self.gitd("land", "project", "topic", "--onto", "release/new", error="there is no branch")
        self.gitd("land", "project", "topic", "--onto", "release/new", "--create")
        self.git("push", self.url, "HEAD:refs/heads/agent/a/b/c", cwd=seed)
        self.git("push", self.url, ":release/new", cwd=seed, error="gitd land")
        (seed / "common").write_text("first\n")
        self.git("commit", "-qam", "first", cwd=seed)
        first = self.git("rev-parse", "HEAD", cwd=seed)
        self.git("push", "-q", self.url, "HEAD:topic", cwd=seed)
        self.gitd("land", "project", "topic")
        assert self.git("rev-parse", "main", cwd=self.bare) == first
        self.git("checkout", "-qB", "other", base, cwd=seed)
        (seed / "common").write_text("second\n")
        self.git("commit", "-qam", "conflicting", cwd=seed)
        self.git("push", "-q", self.url, "HEAD:other", cwd=seed)
        self.gitd("land", "project", "other", error="conflict")
        assert self.git("rev-parse", "main", cwd=self.bare) == first
        self.git("checkout", "-qB", "clean", base, cwd=seed)
        (seed / "clean").write_text("independent\n")
        self.git("add", "clean", cwd=seed)
        self.git("commit", "-qm", "clean", cwd=seed)
        clean = self.git("rev-parse", "HEAD", cwd=seed)
        self.git("push", "-q", self.url, "HEAD:clean", cwd=seed)
        self.gitd("land", "project", "clean")
        assert self.git("show", "-s", "--format=%P", "main", cwd=self.bare) == f"{first} {clean}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=lambda path: Path(path).resolve())
    parser.add_argument("--agents", type=int, default=30)
    parser.add_argument("--commits", type=int, default=4)
    parser.add_argument("--only", choices=("workers", "default", "configured", "maintenance"))
    args = parser.parse_args()
    assert 1 <= args.agents <= 100 and args.commits > 0
    configure = args.only in (None, "configured")
    with tempfile.TemporaryDirectory(prefix="gitd-swarm-") as path:
        trial = Trial(Path(path), args.binary, configure)
        trial.serve()
        try:
            trial.seed_keeper()
            if args.only in (None, "workers", "maintenance"):
                trace = trial.workers(args.agents, args.commits)
                if args.only != "workers":
                    assert '["git","maintenance","run"' not in trace.read_text(), "commit started automatic maintenance"
                    print("ok automatic maintenance disabled")
            if args.only in (None, "configured"):
                trial.check_commit_during_save()
                print("ok commit during a save")
            for case in ("default", "configured"):
                if args.only in (None, case):
                    trial.check_protection(case)
                    print(f"ok {case} protection")
        finally:
            trial.stop()


if __name__ == "__main__":
    main()
