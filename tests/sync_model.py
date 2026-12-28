"""Randomized keeper model test: python3 -I tests/sync_model.py BIN [--seed N] [--rounds N] [--ops N].

Three keepers take random pushes, force-pushes, deletes, tag moves, stock edits, restarts, gc and
link failures. The reference model is a set of required commits: an acknowledged commit stays
required until a user replaces it while looking at a ref that contains it. After every batch the
links return and every keeper must agree, stop writing, and still reach every required commit from
a branch, a conflict branch or a held ref (`refs/gitd/kept/` does not count).
"""
import argparse
import contextlib
import pathlib
import random
import subprocess
import sys

parser = argparse.ArgumentParser()
parser.add_argument("binary", type=pathlib.Path)
parser.add_argument("--seed", type=int, default=1)
parser.add_argument("--rounds", type=int, default=6)
parser.add_argument("--ops", type=int, default=14)
opts = parser.parse_args()

here = pathlib.Path(__file__).resolve().with_name("sync.py").read_text()
sys.argv = ["sync.py", str(opts.binary.resolve()), "--seed", str(opts.seed)]
exec(here[:here.index("nodes = [Keeper(name)")])
exec(here[here.index('src = tmp / "source"'):here.index("def section(name):")])
rng = random.Random(opts.seed)
nodes = [Keeper(name) for name in ("alpha", "beta", "gamma")]
links = {(x.name, y.name): Proxy(y.tail) for x in nodes for y in nodes if x != y}
for x in nodes:
    x.configure({y.name: links[x.name, y.name] for y in nodes if x != y})

BRANCHES = ["refs/heads/main", "refs/heads/b", "refs/heads/t", "refs/heads/t/u", "refs/heads/T"]
TAGS = ["refs/tags/v"]
required, parents, trace = set(), {}, []


def new_commit(*base):
    oid = commit(*base)
    parents[oid] = list(base)
    return oid


def ancestors(oid):
    seen, todo = set(), [oid]
    while todo:
        next_oid = todo.pop()
        if next_oid not in seen:
            seen.add(next_oid)
            todo.extend(parents.get(next_oid, []))
    return seen


def refs(node):
    out = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=node.bare())
    return dict(line.split(" ", 1) for line in out.splitlines())


def replaced(old, new):
    """The user saw `old` under this name and put `new` (or nothing) there."""
    if old:
        required.difference_update(ancestors(old) - (ancestors(new) if new else set()))


def change(node, ref, old, new, stock):
    if stock:
        args = ["update-ref", "-d", ref, old] if not new else ["update-ref", ref, new, old or "0" * 40]
        if new:
            git("push", "-q", "--no-verify", node.bare(), f"{new}:refs/scratch/in", cwd=src, ok=None)
        done = subprocess.run(["git", *args], cwd=node.bare(), env=env, capture_output=True, timeout=30)
        if new:
            git("update-ref", "-d", "refs/scratch/in", cwd=node.bare(), ok=None)
    else:
        done = subprocess.run(["git", "push", "-q", f"--force-with-lease={ref}:{old or ''}", node.url(),
                               f"{new or ''}:{ref}"], cwd=src, env=env, capture_output=True, timeout=30)
    trace.append(f"{node.name} {'stock' if stock else 'push'} {ref} {old and old[:7]} -> {new and new[:7]} "
                 f"rc={done.returncode}")
    return done.returncode == 0


def operate():
    node = rng.choice(nodes)
    kind = rng.choices(["advance", "rewrite", "delete", "tag", "drop_conflict", "merge", "restart", "link",
                        "gc", "now", "pause"], [30, 8, 8, 6, 6, 5, 6, 12, 3, 6, 10])[0]
    if kind == "link":
        key = rng.choice(list(links))
        links[key].enabled = not links[key].enabled
        trace.append(f"link {key} {links[key].enabled}")
        return
    if kind == "restart":
        hard = rng.random() < 0.6
        trace.append(f"restart {node.name} hard={hard}")
        node.stop(hard=hard)
        node.start()
        return
    if kind == "gc":
        trace.append(f"gc {node.name}")
        git(*rng.choice([["gc", "-q"], ["repack", "-adq"], ["pack-refs", "--all"]]), cwd=node.bare(), ok=None)
        return
    if kind == "now":
        node.now()
        return
    if kind == "pause":
        time.sleep(rng.uniform(0.2, 1.5))
        return
    have = refs(node)
    conflicts = sorted(r for r in have if r.startswith(("refs/heads/conflict/", "refs/tags/conflict/")))
    if kind == "drop_conflict":
        if conflicts:
            ref = rng.choice(conflicts)
            if change(node, ref, have[ref], None, False):
                replaced(have[ref], None)
        return
    ref = rng.choice(TAGS if kind == "tag" else BRANCHES)
    old = have.get(ref)
    stock = rng.random() < 0.15
    everything = sorted(v for k, v in have.items() if k.startswith("refs/heads/"))
    if kind == "delete":
        if not old:
            return
        new = None
    elif kind == "merge":
        sides = [have[c] for c in conflicts if c.endswith("/" + ref[11:])]
        if not old or not sides:
            return
        new = new_commit(old, rng.choice(sides))
    elif kind == "rewrite" or (kind == "tag" and old):
        new = new_commit(rng.choice(everything)) if everything else new_commit()
    else:
        new = new_commit(old) if old else new_commit(*([rng.choice(everything)] if everything else []))
    if change(node, ref, old, new, stock):
        if old:
            replaced(old, new)
        if new:
            required.add(new)


def states():
    return [git("rev-parse", "--verify", "--quiet", "refs/gitd/state", cwd=n.bare(), ok=None) for n in nodes]


def visible(node):
    have = refs(node)
    seen = set()
    for name, oid in have.items():
        if name.startswith(("refs/heads/", "refs/tags/", "refs/gitd/held/")):
            seen |= ancestors(oid)
    return seen


def branch_values(node):
    """Each name's set of values: the primary plus its conflict sides."""
    out = {}
    for name, oid in refs(node).items():
        parts = name.split("/")
        if parts[0:2] in (["refs", "heads"], ["refs", "tags"]):
            if parts[2] == "conflict":
                name = "/".join(parts[:2] + parts[4:])
            out.setdefault(name, set()).add(oid)
        elif name.startswith("refs/gitd/held/"):
            out.setdefault("held", set()).add(oid)
    return out


def quiesce(batch):
    for link in links.values():
        link.enabled = True
    for node in nodes:
        node.now()
    started = time.monotonic()

    def agreed():
        got = states()
        return got[0] and len(set(got)) == 1

    deadline = started + 75
    while not agreed() and time.monotonic() < deadline:
        time.sleep(1)
        for node in nodes:
            node.now()
    assert agreed(), f"batch {batch}: states still differ after 75s: {states()}"
    took = time.monotonic() - started
    # Views follow the state; then nothing may keep changing.
    for _ in range(2):
        for node in nodes:
            node.now()
        time.sleep(2)
    before = (states(), [refs_without_peers(n) for n in nodes])
    for node in nodes:
        node.now()
    time.sleep(3)
    after = (states(), [refs_without_peers(n) for n in nodes])
    assert before == after and len(set(after[0])) == 1, f"batch {batch}: keepers keep writing"
    for node in nodes:
        missing = required - visible(node)
        assert not missing, f"batch {batch}: {node.name} lost {sorted(m[:7] for m in missing)}"
        git("fsck", "--connectivity-only", cwd=node.bare())
    values = [branch_values(n) for n in nodes]
    held = set().union(*(v.pop("held", set()) for v in values))
    if not held:
        assert values[0] == values[1] == values[2], f"batch {batch}: views differ: {values}"
    return took, len(states()[0])


def refs_without_peers(node):
    return {k: v for k, v in refs(node).items() if not k.startswith("refs/gitd/peers/")}


try:
    print(f"sync model seed={opts.seed} rounds={opts.rounds} ops={opts.ops} scratch={tmp}", flush=True)
    for node in nodes:
        node.start()
    nodes[0].cli("init", "project")
    base = new_commit()
    nodes[0].push(base)
    required.add(base)
    converged(base)
    for batch in range(opts.rounds):
        for _ in range(opts.ops):
            operate()
            time.sleep(rng.choice([0, 0.05, 0.3]))
        took, _ = quiesce(batch)
        size = len(git("cat-file", "blob", "refs/gitd/state", cwd=nodes[0].bare()))
        done = sum(line.endswith("rc=0") for line in trace)
        print(f"ok batch {batch}: agreed in {took:.1f}s, {done} writes accepted so far, "
              f"{len(required)} commits required, state {size} bytes", flush=True)
except BaseException:
    print("\n".join(trace[-60:]))
    for node in nodes:
        with contextlib.suppress(Exception):
            print(node.name, {k: v[:7] for k, v in refs_without_peers(node).items() if "kept" not in k})
            print(node.cli("sync", "status"), node.log.read_text()[-600:])
    print(f"FAILED seed={opts.seed}, logs: {tmp}", flush=True)
    raise
finally:
    for node in nodes:
        with contextlib.suppress(Exception):
            node.stop()
    for link in links.values():
        link.server_close()
shutil.rmtree(tmp)
