# gitd

**Agents die. Their work doesn't.**

A Git server for many coding agents at work on one machine, written in
[Blood](https://github.com/anomalyco/blood). It speaks ordinary Git over HTTP, so stock `git` works against it.

- **A keeper** is the server: one process and a folder of plain bare repos.
- **Workers** are agents, or you. Each gets a small checkout of one branch, and what it does is saved as it goes. When
  one is killed, the next goes on from there.
- **`gitd land`** merges what you like, and can test many finished branches in one go. `main` cannot be rewritten or
  deleted by a push.
- **[gitd-swarm](https://github.com/rcobb2/gitd-swarm)**, a separate program, keeps N agents busy with a list of tasks.
- **[git-remote-gitd](https://github.com/rcobb2/git-remote-gitd)**, another one, gives a repo on several keepers one address,
  `gitd://project`, that works while any of them is up.
- **[gitd-web](https://github.com/rcobb2/gitd-web)**, a third, shows it all in a browser: agents, branches, checks and changes.

```
 agent ─┐
 agent ─┼──push──▶  keeper  ──land──▶  main  ──publish──▶  GitHub
 agent ─┘             │                                    (if you want)
                      └──▶ shadow copy on another disk
```

One machine is all it needs. You can add more: workers on other machines, or a second keeper that syncs with the first,
where either can be offline.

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
mkdir -p ~/.gitd && printf 'role = keeper\nnode = home\n' > ~/.gitd/config   # any name for this machine
gitd serve &
gitd publish import file://$HOME/src/project project     # copies branches and tags; the original is untouched

cd "$(gitd worker start project --task 'fix the parser')"
# edit, commit and push as usual
gitd worker close         # saves uncommitted work too, then removes the checkout
gitd worker resume project <worker>                       # pick it up again, here or on another machine
```

## Installing dependencies

A new checkout has none of what git ignores, `node_modules/` say. Name the command that installs it:

```
# ~/.gitd/config
setup.project = npm ci          # or: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
setup_jobs = 4                  # how many of these run at the same time (4 is the default)
```

It runs in every new, opened or resumed checkout before the agent starts. If it fails, the agent is not started and the
exit status is 125, so a broken registry never looks like a broken agent. gitd stores no packages: the package
manager's own cache is what makes the second install fast. Use commands that leave tracked files alone (`npm ci`, not
`npm install`), and if they install into an ignored directory that gitd does not take for build output, `vendor/` say,
add `discard.project = vendor/`, or closing refuses to delete it. `gitd worker setup` runs it again, `--no-setup` skips
it. Not on Windows yet.

## Many agents at once

[gitd-swarm](https://github.com/rcobb2/gitd-swarm) is a separate program that keeps N agents busy with a list of tasks,
retries what failed and checks what is done:

```sh
gitd swarm run project tasks.txt --agents 20 --check './test.sh quick' -- your-agent -p '{task}'
```

It uses only gitd's public commands and their JSON, so you can write your own or use another runner. Any program named
`gitd-NAME` on your `PATH` runs as `gitd NAME`.

## Finished work and `main`

A push can never delete a repo's default branch or rewrite its history, whoever sends it. The default is `main`,
or the first branch you push; `gitd default project` shows it. To take no direct pushes at all:

```
# ~/.gitd/config
protect.project = main,release/*      # or protect.* for every repo
```

Finished branches then go in on purpose, as a fast-forward or a clean merge, never by force:

```sh
gitd land project agent/laptop/tidy-dingo-ce822b/fix-the-parser      # --onto BRANCH for another
```

With many agents, testing every branch on its own before it goes in becomes the slow part. So name several, and a check:

```sh
gitd land project topic-a topic-b topic-c --check './test.sh quick'
```

They are merged one after the other in a checkout of its own and tested once, together. If the check passes, `main`
moves to exactly what was tested. If it fails, gitd halves the list to find the first branch that breaks it, lands the
ones before it, leaves that one out and tests the rest again. A branch that conflicts is left out as well, and `main`
failing by itself is reported as such, not blamed on a branch.

This pays when most branches are good. Twelve of them took 1 check instead of 12, with one bad 5 instead of 13, but with
three bad 14 instead of 15. With more bad ones than that it takes more checks than one by one.

- Every branch is either landed or left out with a reason; `--json` lists both. The exit status is 0 when all landed.
- `BRANCH:COMMIT` lands a branch only if it is still at the commit you reviewed. Commits pushed to a branch during the
  check do not go in.
- If `main` moves during the check, the result is merged and tested again. One checked land per repo runs at a time.
- Each test starts from a fresh checkout, so nothing one leaves behind decides the next. `setup.project` runs first. The check runs as you, on the keeper: it is the branches' code, so land what you would
  run yourself.
- A check may take an hour. One that takes longer counts as failed.
- A check that fails at random gets an innocent branch left out. It stays where it is; land it again.

Protected branches prevent accidents, not malice: agents running as your own user can edit the config or the files.
A real boundary needs a separate user or container for them. `unsafe-push.project = yes` lets this machine rewrite the
default branch anyway (never delete it). A second keeper follows such a rewrite, so set it on neither or know why.

## For agents

```sh
gitd worker start project --task 'fix the parser' -- your-agent --its-args
```

The agent runs in its own checkout. Its work is saved at most every two minutes while files change, and again when
it exits. If gitd itself is killed, `gitd worker reap` saves what is left in the checkout. An agent can branch
off subagents, leave handoff notes, record test results on commits and watch for changes. `gitd skill` prints a
guide that teaches an agent all of this (the same text as `skills/gitd/SKILL.md`).

- `--branch team/fix-parser` makes exactly that new branch, for teams with naming rules.
- Closing deletes the checkout, so it refuses when ignored files other than common build output would go with it.
  List what may go in `~/.gitd/config`: `discard.project = trunk/Build/,*.pak`.
- Build output and tool directories (`target/`, `node_modules/`, `.venv/`, ...) go without asking when git ignores them.
  A clone inside one stops the close if it has commits its remote does not, but edits there that were never committed go too.
- The checkout is first moved aside, then everything in it is compared with what the keeper has, and only then is it
  deleted. If something differs, `close` puts it back and saves again; after three tries it keeps the checkout and
  names what differs. The one limit: what a program still running there writes in the last moment, while files are
  compared and deleted, can be lost. That is well under a second for a small checkout and two or three for 200,000
  files. End what runs there before closing. Mounts inside a checkout are noticed on Linux only.

## More machines

All of this is optional. Machines find each other and prove who they are through [Tailscale](https://tailscale.com); gitd has no accounts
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
- Pushes and fetches past 96 at once wait their turn. Clients that hang can hold those places for two minutes.
- `gitd worker sweep` removes closed workers' leftovers; until you run it, shared stores only grow.
- Maintenance never deletes unreachable objects, so disk space from deleted branches is not reclaimed.
  As with stock Git, whoever may read a repo can fetch anything in it by commit ID, deleted branches included.
- The secret scanner matches patterns. It catches accidents, not someone trying to get past it.
- Every approved machine is fully trusted with secrets.
- Back up a keeper with `gitd serve` stopped, or from a filesystem snapshot. A plain copy of a running one can
  catch a branch before its commits. A second keeper protects against a lost disk, not a mistaken deletion.

## Mac and Windows

A Mac or a Windows PC can contribute as a worker machine; the keeper stays on Linux. Build natively with
`blood build -o gitd` (on Windows this needs Clang 16 or newer besides the Visual Studio build tools). Set
`node = NAME` in `<root>/config` unless `tailscale` is on `PATH`; `<root>` is `~/.gitd`, or `%USERPROFILE%\.gitd`.
Tested with git 2.39.5 and 2.50.1 on Macs and 2.49 on Windows.

- **Work:** `worker`, `result` and `watch` against a keeper over HTTP. On a Mac, `secret` too.
- **Refused:** `gitd serve`, `sync`, `publish`, `shadow` and `gitd setup`. On Windows also `secret`, and running a
  command with `--secret` or `--json`.
- **Names:** `start`, `open` and `resume` make no checkout that would not come out as committed: two names that the
  file system takes for one (case, two Unicode forms of a letter, `ß` and `SS`), a name Windows cannot hold such as
  `aux.txt`, or a repository whose `.gitattributes` rewrites files on checkout.
- **Line endings:** gitd saves files byte for byte, whatever `core.autocrlf` says. Work saved on a machine with
  `autocrlf=true` (the Windows default) and resumed on one without it, Linux say, shows the files that had CRLF as
  modified. Between machines that both have it, only real edits show.
- **Windows junctions** are never followed: closing removes the junction and leaves what it points to, and files
  behind one are not in any snapshot (`save` and `close` say so).
- **Windows agents** installed by npm are `.cmd` files, which `cmd.exe` runs: an argument containing `& | < > ^ % !
  "` or a line break is refused, so give such text to the agent in a file.
- **Windows:** a checkout that a program is working in cannot be moved, so `close` keeps it whole; leave it and close
  again. A lock file left by a crashed git has to be removed by hand. A symbolic link or the executable bit of a
  file not yet committed does not survive a `resume` there. Closing the console window gives gitd only a few seconds,
  so what was done since the last automatic save stays in the checkout for `reap`.

## Working on gitd

`DESIGN.md` describes each module and the rules between them. `./test.sh` runs everything;
`./test.sh quick` runs the unit tests and the main end-to-end checks.

MIT licensed.
## Shadow backup

Set `shadow = /path/to/backup` in a keeper's `config`. Use a dedicated empty directory on another
disk or mounted share. Run `gitd --root <keeper-root> shadow init` while it is mounted, then
restart `gitd serve`. `gitd shadow status` reports failures without stopping the keeper.
`gitd shadow acknowledge` clears a reported capture loss after you've reviewed it.
`gitd shadow check [repo]` checks the archives and reports when they are behind; `gitd shadow log
<repo> [branch]` lists saved tips and time tokens. The bare repositories under `repos/` are readable with
stock Git (`git show-ref` lists the `refs/shadow/` history). History grows without a retention limit.

Stop the keeper before restoring. `gitd shadow restore <repo> <branch> [--at TIME]` creates a
`restored/<time>/<branch>` branch or tag. `gitd shadow restore <repo>` recreates a missing repo; for a
lost root use `gitd --root <missing-root> shadow restore --from <shadow-path>`. The destination
root must not exist; name an unused path on the mounted disk. Exit 1 with `skipped` means the
restore was partial. Edit `shadow =` in the restored config if the backup moved, then start `serve`.
Changes not yet copied can be lost if the keeper's disk fails. The backup includes encrypted
secret files but not `secret/identity` or `secret/signing`; keep encrypted offline copies of both
private files. Restore them to the same paths with permissions `0600`. Without them the restored
keeper cannot read its secrets or sign as that identity.
