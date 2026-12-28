"""Keeper fault regressions: python3 -I tests/sync_faults.py BIN [section ...].

Uses the cluster harness of tests/sync.py, one fresh pair of keepers per section.
"""
import os
import pathlib
import subprocess
import sys

binary, wanted = pathlib.Path(sys.argv[1]).resolve(), sys.argv[2:]
harness = pathlib.Path(__file__).resolve().with_name("sync.py").read_text()
head = harness[:harness.index("nodes = [Keeper(name)")]
middle = harness[harness.index('src = tmp / "source"'):harness.index("def section(name):")]
sys.argv = ["sync.py", str(binary)]
exec(head)
exec(middle)


def pair(name):
    """Two fresh keepers holding `project` at one base commit."""
    global nodes, links
    nodes = [Keeper(f"{name}-a"), Keeper(f"{name}-b")]
    a, b = nodes
    links = {(x.name, y.name): Proxy(y.tail) for x in nodes for y in nodes if x != y}
    for x in nodes:
        x.configure({y.name: links[x.name, y.name] for y in nodes if x != y})
    for node in nodes:
        node.start()
    a.cli("init", "project")
    base = commit()
    a.push(base)
    converged(base)
    return a, b, base


def contains(node, oid, repo="project"):
    """The refs a person can see that contain `oid`."""
    out = git("for-each-ref", "--contains", oid, "--format=%(refname)", "refs/heads", cwd=node.bare(repo), ok=None)
    return out.splitlines()


def conflict(a, b, base, ref="refs/heads/main"):
    turn(False)
    x, y = commit(base), commit(base)
    a.push(x, ref)
    b.push(y, ref)
    captured(a, ref, x)
    captured(b, ref, y)
    turn(True)
    side = ref.replace("refs/heads/", f"refs/heads/conflict/{b.name}/")
    wait(lambda: a.ref(side) == y)
    return x, y, side


def push_over_conflict():
    a, b, base = pair("over")
    x, y, side = conflict(a, b, base)
    ahead = commit(x)
    a.push(ahead)
    captured(a, "refs/heads/main", ahead)
    a.now()
    b.now()
    wait(lambda: b.ref(side.replace(b.name, a.name)) == ahead)
    assert a.ref() == ahead and a.ref(side) == y, "an ordinary push dropped the other side"
    assert b.ref() == y
    merged = commit(ahead, y)
    a.push(merged)
    converged(merged)
    wait(lambda: not a.ref(side) and not b.ref(side.replace(b.name, a.name)))
    # Deleting the branch and its conflict ref together removes both.
    x, y, side = conflict(a, b, base, "refs/heads/gone")
    git("push", "-q", a.url(), ":refs/heads/gone", ":" + side, cwd=src)
    a.now()
    wait(lambda: all(not n.ref("refs/heads/gone") for n in nodes))
    time.sleep(2)
    assert not contains(a, y) and not contains(b, y)


SECTIONS = [push_over_conflict]

ran = 0
for test in SECTIONS:
    if wanted and test.__name__ not in wanted:
        continue
    nodes, links = [], {}
    try:
        test()
        ran += 1
        print(f"ok {test.__name__}", flush=True)
    except BaseException:
        print(f"FAILED {test.__name__}, logs: {tmp}", flush=True)
        raise
    finally:
        for node in nodes:
            with contextlib.suppress(Exception):
                node.stop()
        for link in links.values():
            link.server_close()
print(f"{ran} sync fault sections passed")
shutil.rmtree(tmp)
