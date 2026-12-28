"""Randomized keeper model test: python3 -I tests/sync_model.py BIN [--seed N] [--rounds N] [--ops N].

Three keepers take random pushes, force-pushes, deletes, tag moves, stock edits, restarts, restores,
gc and link failures. The reference model is a set of required commits: an acknowledged commit stays
required until a user replaces it while looking at a ref that contains it. After every batch the
links return and every keeper must agree, stop writing, and still reach every required commit from
a live branch or its visible conflict sides (or a public tag for a tag write). Internal refs never count.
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
parser.add_argument("--no-wait", action="store_true", help="act again before a keeper has captured a write")
parser.add_argument("--connected", action="store_true", help="skip simulated outages and restores")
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

BRANCHES = ["refs/heads/main", "refs/heads/b", "refs/heads/t/u", "refs/heads/topic", "refs/heads/feature"]
TAGS = ["refs/tags/v"]
required, parents, trace, absent = {}, {}, [], set()
backups, origins, pending_deletes = {}, {}, {}
replicated = set()
restores = 0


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


def replaced(ref, old, new):
    """The user saw `old` under this name and put `new` (or nothing) there."""
    if old:
        required.setdefault(ref, set()).difference_update(ancestors(old) - (ancestors(new) if new else set()))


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


def backup(node, batch):
    path = tmp / f"backup-{batch}-{node.name}"
    def transient(directory, names):
        relative = pathlib.Path(directory).relative_to(node.bare())
        excluded = {"peers"} if relative == pathlib.Path("refs/gitd") else set()
        excluded.update(name for name in names if name.endswith(".lock"))
        if relative == pathlib.Path("gitd"):
            excluded.update(("tmp", "sync-journal"))
        return excluded
    shutil.copytree(node.bare(), path, ignore=transient)
    backups[node.name] = (path, branch_values(node))


def observe_replication():
    for node in nodes:
        blob = sync_state(node)
        if "\n\n" not in blob:
            continue
        values = branch_values(node)
        for row in blob.split("\n\n", 1)[1].splitlines():
            ref, _, _, oid = row.split("\t")
            values.setdefault(ref, set()).add(oid)
        for ref, tips in required.items():
            seen = set().union(*(ancestors(oid) for oid in values.get(ref, ())))
            for oid in tips & seen:
                if origins[ref, oid] == node.name or (ref, oid) in replicated:
                    continue
                exists = subprocess.run(["git", "cat-file", "-e", oid], cwd=node.bare(), env=env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                if exists.returncode == 0:
                    replicated.add((ref, oid))
        for ref, writer in list(pending_deletes.items()):
            if writer != node.name and ref not in values:
                absent.add(ref)
                del pending_deletes[ref]


def restore(node):
    global restores
    for key, link in links.items():
        if node.name in key:
            link.enabled = False
    observe_replication()
    backup_dir, backed_up = backups[node.name]
    for ref, tips in required.items():
        prior = set().union(*(ancestors(oid) for oid in backed_up.get(ref, ())))
        lost = {oid for oid in tips - prior if origins[ref, oid] == node.name and (ref, oid) not in replicated}
        tips.difference_update(lost)
        if lost:
            trace.append(f"{node.name} discarded unreplicated {ref}: {sorted(o[:7] for o in lost)}")
    for ref, writer in list(pending_deletes.items()):
        if writer == node.name:
            del pending_deletes[ref]
    staged = tmp / f"restore-stage-{restores}"
    shutil.copytree(backup_dir, staged)
    node.bare().rename(tmp / f"restore-displaced-{restores}")
    staged.rename(node.bare())
    assert node.proc.poll() is None
    trace.append(f"live restore {node.name}")
    restores += 1


def operate():
    node = rng.choice(nodes)
    kind = rng.choices(["advance", "rewrite", "delete", "tag", "drop_conflict", "merge", "restart", "link",
                         "gc", "now", "pause"],
                       [30, 8, 8, 6, 6, 5, 0 if opts.connected else 6, 0 if opts.connected else 12,
                        3, 6, 10])[0]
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
                _, kind, _, _, original = ref.split("/", 4)
                replaced(f"refs/{kind}/{original}", have[ref], None)
        return
    ref = rng.choice(TAGS if kind == "tag" else BRANCHES)
    old = have.get(ref)
    stock = rng.random() < 0.15
    everything = sorted(v for k, v in have.items() if k.startswith("refs/heads/"))
    if kind == "delete":
        if not old:
            return
        new = None
        stable = len(set(states())) == 1 and all(n.ref(ref) == old for n in nodes)
        stable = stable and all(branch_values(n).get(ref) == {old} for n in nodes)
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
        replaced(ref, old, new)
        if new:
            required.setdefault(ref, set()).add(new)
            origins[ref, new] = node.name
            absent.discard(ref)
            pending_deletes.pop(ref, None)
            if stock:
                node.now()
            if not opts.no_wait:
                captured(node, ref, new)
        elif kind == "delete" and stable:
            pending_deletes[ref] = node.name


def states():
    return [git("rev-parse", "--verify", "--quiet", "refs/gitd/state", cwd=n.bare(), ok=None) for n in nodes]


def visible(node, ref):
    """Commits reachable from this name or from one of its conflict branches, not from any other."""
    kind, short = ref.split("/", 2)[1:]
    seen = set()
    for name, oid in refs(node).items():
        parts = name.split("/", 4)
        if name == ref or (parts[1:3] == [kind, "conflict"] and parts[4] == short):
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
    return out


def quiesce(batch):
    for link in links.values():
        link.enabled = True
    for node in nodes:
        node.now()
    started = time.monotonic()

    deadline = started + 75
    stable = None
    while time.monotonic() < deadline:
        got = states()
        agreed = got[0] and len(set(got)) == 1
        if agreed:
            snapshot = (got, [refs_without_peers(n) for n in nodes])
            if snapshot != stable:
                stable, since = snapshot, time.monotonic()
            elif time.monotonic() - since >= 4:
                break
        else:
            stable = None
        for node in nodes:
            node.now()
        time.sleep(1)
    else:
        raise AssertionError(f"batch {batch}: state and refs did not settle within 75s: {states()}")
    took = since - started
    for node in nodes:
        for ref, tips in required.items():
            missing = tips - visible(node, ref)
            assert not missing, f"batch {batch}: {node.name} lost {ref}: {sorted(m[:7] for m in missing)}"
        assert not (absent & refs(node).keys()), f"batch {batch}: deleted names returned on {node.name}"
        git("fsck", "--connectivity-only", cwd=node.bare())
    values = [branch_values(n) for n in nodes]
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
    required["refs/heads/main"] = {base}
    origins["refs/heads/main", base] = nodes[0].name
    converged(base)
    for node in nodes:
        captured(node, "refs/heads/main", base)
        wait(lambda: not (node.bare() / "gitd/sync-journal").exists())
    for batch in range(opts.rounds):
        restore_at = None
        if not opts.connected:
            for node in nodes:
                backup(node, batch)
            restore_at = rng.randrange(opts.ops)
        for step in range(opts.ops):
            if step == restore_at:
                restore(rng.choice(nodes))
            operate()
            observe_replication()
            time.sleep(rng.choice([0, 0.05, 0.3]))
        absent.update(pending_deletes)
        pending_deletes.clear()
        took, _ = quiesce(batch)
        size = len(git("cat-file", "blob", "refs/gitd/state", cwd=nodes[0].bare()))
        done = sum(line.endswith("rc=0") for line in trace)
        print(f"ok batch {batch}: agreed in {took:.1f}s, {done} writes accepted so far, "
              f"{sum(map(len, required.values()))} tips required, state {size} bytes", flush=True)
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
