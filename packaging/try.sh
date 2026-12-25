#!/usr/bin/env bash
# What a user of the release does, with the installed `carryon` and nothing built: save, lose the
# folder, restore it, encrypted too, and on Linux mount it. Needs a service at CARRYON_SERVER.
set -euo pipefail
python=$(dirname "$(readlink -f "$(command -v carryon)")")/python
"$python" -c 'import carryon_native'

export CARRYON_KEY=release-key
work=$(mktemp -d)
cd "$work"
mkdir -p project/src
echo "print('hello')" > project/src/main.py
head -c 300000 /dev/urandom > project/data.bin
ln -s src/main.py project/link

for workspace in plain sealed; do
  if [ "$workspace" = sealed ]; then
    CARRYON_SECRET=$(carryon keygen)
    export CARRYON_SECRET XDG_STATE_HOME="$work/state"
  fi
  export CARRYON_WORKSPACE=$workspace
  snapshot=$(carryon save project)
  carryon restore "$snapshot" "back-$workspace"
  diff -r --no-dereference -x .carryon project "back-$workspace"
  if [ "$(uname)" = Linux ]; then
    carryon mount "$snapshot" "mounted-$workspace" > "mount-$workspace.log" 2>&1 &
    for _ in $(seq 100); do mountpoint -q "mounted-$workspace" && break; sleep 0.1; done
    diff -r --no-dereference -x .carryon -x .carryon-order project "mounted-$workspace"
    fusermount3 -u "mounted-$workspace"
    wait
  fi
  echo "$workspace: saved, restored and compared"
done
