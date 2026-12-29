# gitd

A decentralized Git server for a small crew of machines and coding agents, written in
[Blood](https://github.com/anomalyco/blood). It speaks ordinary Git over HTTP, so stock `git` works against it.

- **Workers** do the work. Each gets a small checkout of one branch instead of a clone with twenty worktrees.
- **Keepers** hold every repo and sync with each other. There is no main server; any keeper can be offline.
- **Your remote** (GitHub, for example) only receives the finished branches you choose to publish.

```
 workers  ──push──▶  keepers  ──publish──▶  GitHub
 (agents,            (sync with
  machines)           each other)
```

> **Status: young.** It has a large test suite but little real use: so far two machines and a few repos. Blood
> itself is pre-alpha.
> Keep another copy of anything you care about.

## Try it

You need Linux (for Mac and Windows see below), a recent `git` (developed against 2.56.1) and Blood 0.0.25.
Secrets also need `age` and `ssh-keygen`.

```sh
blood build -o gitd
./demo.sh ./gitd          # a short tour in a temporary directory
```

On your own repo, on one machine:

```sh
mkdir -p ~/.gitd && echo 'role = keeper' > ~/.gitd/config
gitd serve &
gitd publish import file://$HOME/src/project project     # copies branches and tags; the original is untouched

cd "$(gitd worker start project --task 'fix the parser')"
# edit, commit and push as usual
gitd worker close         # saves uncommitted work too, then removes the checkout
gitd worker resume project <worker>                       # pick it up again, here or on another machine
```

## For agents

```sh
gitd worker start project --task 'fix the parser' -- your-agent --its-args
```

The agent runs in its own checkout. Its work is saved at most every two minutes while files change, and again when
it exits. If gitd itself is killed, `gitd worker reap` saves what is left in the checkout. An agent can branch
off subagents, leave handoff notes, record test results on commits and watch for changes. `skills/gitd/SKILL.md`
teaches an agent all of this.

## Across a tailnet

Machines find each other and prove who they are through [Tailscale](https://tailscale.com); gitd has no accounts
or passwords. Tag keepers `tag:gitd-keeper` and workers `tag:gitd`. `gitd setup` prints the policy to add and the
one command each keeper runs. gitd never changes your Tailscale settings itself.

A worker can read the repos you grant it, but push only to `agent/<its machine>/...`. Keepers can do everything.

When two keepers change the same branch while apart, neither wins silently. Each keeps its own version and shows
the other as `conflict/<keeper>/<branch>` until you merge it. Overwritten and deleted tips are kept for 30 days.

### Without changing your tailnet policy

Two keepers can also meet over SSH. Forward each one's local port to the other from either side:

```sh
ssh -N -L 19417:127.0.0.1:9417 -R 19417:127.0.0.1:9417 other-machine
```

Then add `peer = <the other's name>=http://127.0.0.1:19417` to `~/.gitd/config` on both, and `node = <name>` if
Tailscale does not name them. `gitd sync status` shows whether each side hears the other.

gitd trusts every account on its own machine, and with this link **every account on either machine gets full
access to the repos on both**. Do not use it on machines you share with people you would not give that to.

## Publishing

```
# ~/.gitd/config on a keeper
remote.project = git@github.com:you/project.git
```

`gitd publish project main` sends exactly that branch, never forces, and refuses files that look like secrets.
New branches and large pushes ask first. If you merge pull requests on GitHub, add `remote.project.follow = remote`.

## Secrets

`gitd secret set NAME` stores a value encrypted to the machines you approve, and `gitd secret run -s NAME -- cmd`
gives it to one command. Values replicate between keepers encrypted, and are masked in the command's output.
Approve a machine with `gitd secret approve`, comparing the fingerprint shown on its own screen.

## Limits

- The keeper runs on Linux only. SHA-1 repos only, no Git LFS, no web interface, no `push --atomic`.
- Objects up to 128 MiB. Workers support submodules only partly and refuse sparse checkouts.
- Checkouts, sync transport and publishing use your installed `git`. Serving clones, fetches and pushes is all Blood.
- Do not run `git gc` or `git repack -d` by hand in a keeper's repo while gitd is running; it maintains them itself.
- Maintenance never deletes unreachable objects, so disk space from deleted branches is not reclaimed.
- The secret scanner matches patterns. It catches accidents, not someone trying to get past it.
- Every approved machine is fully trusted with secrets.
- Back up a keeper with `gitd serve` stopped, or from a filesystem snapshot. A plain copy of a running one can
  catch a branch before its commits. A second keeper protects against a lost disk, not a mistaken deletion.

## Mac and Windows

A Mac or a Windows PC can contribute as a worker machine; the keeper stays on Linux. Build natively with
`blood build -o gitd` (on Windows this needs Clang 16 or newer besides the Visual Studio build tools). Set
`node = NAME` in `<root>/config` unless `tailscale` is on `PATH`; `<root>` is `~/.gitd`, or `%USERPROFILE%\.gitd`.
Tested with git 2.39.5 on a Mac and 2.49 on Windows.

- **Work:** `worker`, `result` and `watch` against a keeper over HTTP. On a Mac, `secret` too.
- **Refused:** `serve`, `sync`, `publish` and `setup`. On Windows also `secret`, and running a command with
  `--secret` or `--json`.
- **Names differing only in case:** `start`, `open` and `resume` make no checkout of a commit that has both.
- **Line endings:** gitd saves files byte for byte, whatever `core.autocrlf` says. Work saved on a machine with
  `autocrlf=true` (the Windows default) and resumed on one without it, Linux say, shows the files that had CRLF as
  modified. Between machines that both have it, only real edits show.
- **Windows:** a directory that a program is working in cannot be deleted, so leave a checkout before closing it;
  if your shell is still inside, gitd says to delete what is left and close again. A `shallow.lock` left by a crashed git has to be removed by hand. A symbolic link or the
  executable bit of a file not yet committed does not survive a `resume` there. Closing the console window
  gives gitd only a few seconds, so what was done since the last automatic save stays in the checkout for `reap`.

## Working on gitd

`DESIGN.md` describes each module and the rules between them. `./test.sh` runs everything;
`./test.sh quick` runs the unit tests and the main end-to-end checks.

MIT licensed.
