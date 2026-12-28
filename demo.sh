#!/usr/bin/env bash
# A tour of gitd on one machine, in a temporary directory that is removed at the end: ./demo.sh ./gitd
set -euo pipefail
bin=$(realpath "${1:?usage: ./demo.sh GITD_BINARY}")
tmp=$(mktemp -d); export HOME=$tmp GITD_ROOT=$tmp/gitd PATH="$tmp/bin:$PATH"
export GIT_CONFIG_NOSYSTEM=1 GIT_AUTHOR_NAME=demo GIT_AUTHOR_EMAIL=demo@example.com GIT_COMMITTER_NAME=demo GIT_COMMITTER_EMAIL=demo@example.com
mkdir -p "$GITD_ROOT" "$tmp/bin"; ln -s "$bin" "$tmp/bin/gitd"
port=$((20000 + RANDOM % 20000)); url=http://localhost:$port
printf 'node = laptop\nrole = keeper\nlocal_port = %s\ntailnet_port = %s\nremote.app = file://%s/github.git\n' "$port" "$((port + 1))" "$tmp" >"$GITD_ROOT/config"
say() { printf '\n\033[1m# %s\033[0m\n' "$*"; }
run() { printf '\033[2m$ %s\033[0m\n' "$*"; "$@"; }
gitd serve >/dev/null 2>"$tmp/serve.log" & server=$!
trap 'kill $server 2>/dev/null; wait $server 2>/dev/null || true; rm -rf "$tmp"' EXIT
for _ in $(seq 50); do gitd repos >/dev/null 2>&1 && (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null && break; sleep 0.1; done
cd "$tmp"; git init -q --bare -b main github.git; git config --global init.defaultBranch main

say "A keeper is running. Stock git talks to it."
run gitd init app
git init -q src; cd src; echo 'hello' >hello.txt; git add .; git commit -qm 'first commit'
run git push -q "$url/app" main

say "Start a worker: one small checkout, one branch."
cd "$(gitd worker start app --task greeting 2>/dev/null)"; run git branch -a
id=$(basename "$PWD")

say "Commit something, leave something unfinished, and close. The checkout is gone; the work is not."
echo 'hello, crew' >hello.txt; git commit -qam 'greet the crew'; echo 'half an idea' >idea.txt
gitd worker note --set 'greeting done, idea.txt is a draft' >/dev/null
cd "$tmp"; run gitd worker close "$id"; run gitd worker ps

say "Pick it up again. This could be another machine or another agent."
cd "$(run gitd worker resume app "$id" | tail -1)" ; run cat idea.txt; rm idea.txt

say "Merge it on the keeper, then publish the finished branch."
branch=$(git branch --show-current); run git push -q "$url/app" "$branch:main"
cd "$tmp"; gitd worker close "$(gitd worker ps | cut -f1)" >/dev/null
run gitd publish app main --yes
run git -C github.git log --oneline main
say "Only main left this machine:"; run git -C github.git branch
