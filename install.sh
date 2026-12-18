#!/bin/sh
# Per-user install. Never replace active instructions or configs.
set -eu
umask 077
cd "$(dirname "$0")"
dest="$HOME/.local/share/pi-tools"
bin="$HOME/.local/bin"
python3 -I -c 'import sys, fcntl; sys.exit("Python 3.11+ is required") if sys.version_info < (3, 11) else None'
names="evidence usage task"
skill=skills/pi-delegation
dirs="skills $skill $skill/agents"
files="README.md worker.md delegation.md godot-project.md pi_evidence.py pi_usage.py pi_task.py
       $skill/SKILL.md $skill/agents/openai.yaml"
launcher() {
    cat <<LAUNCH
#!/bin/sh
umask 077
exec python3 -I "\$HOME/.local/share/pi-tools/pi_${1}.py" "\$@"
LAUNCH
}
for file in $files; do test -f "$file" || exit 1; done
if [ "$#" = 1 ] && [ "$1" = --upgrade ]; then
    test -d "$dest" && test ! -L "$dest" || exit 1
    for name in $names; do
        path="$bin/pi-$name"
        if [ "$name" = task ] && [ ! -e "$path" ] && [ ! -L "$path" ]; then continue; fi
        if [ -L "$path" ] || [ ! -f "$path" ] || ! launcher "$name" | cmp -s - "$path"; then
            echo "Unrecognized launcher at $path" >&2
            exit 1
        fi
    done
    for dir in $dirs; do
        path="$dest/$dir"
        if [ -L "$path" ] || { [ -e "$path" ] && [ ! -d "$path" ]; }; then
            echo "Unexpected directory type at $path" >&2
            exit 1
        fi
    done
    backup=$(mktemp -d "$dest/backup.XXXXXXXX")
    echo "Backing up previous scripts and docs in $backup"
    mkdir -p "$backup/$skill/agents"
    for file in $files; do
        path="$dest/$file"
        if [ -L "$path" ] || { [ -e "$path" ] && [ ! -f "$path" ]; }; then
            echo "Unexpected file type at $path" >&2
            exit 1
        fi
        if [ -f "$path" ]; then cp -p "$path" "$backup/$file"; fi
    done
elif [ "$#" = 0 ]; then
    for path in "$dest" "$bin/pi-evidence" "$bin/pi-usage" "$bin/pi-task"; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            echo "Already exists, refusing to overwrite $path" >&2
            exit 1
        fi
    done
    mkdir -p "$bin" "$HOME/.local/share"
    mkdir "$dest"
else
    echo "Usage: sh install.sh [--upgrade]" >&2
    exit 2
fi
mkdir -p "$dest/$skill/agents"
for file in $files; do install -m 600 "$file" "$dest/$file"; done
for name in $names; do
    if [ ! -e "$bin/pi-$name" ]; then
        (set -C; launcher "$name" > "$bin/pi-$name")
        chmod 700 "$bin/pi-$name"
    fi
done
# Retire only the original bundled instructions. Leave local edits in place.
if [ "${1:-}" = --upgrade ]; then
    python3 -I - "$dest/AGENTS.md" "$backup" <<'PY'
import hashlib
from pathlib import Path
import sys

guide, backup = map(Path, sys.argv[1:])
original = "427be7b6abae257331e3cd0b27453129f02ce85dcc81dcb88d31e001a920498f"
if not guide.is_symlink() and guide.is_file() and hashlib.sha256(guide.read_bytes()).hexdigest() == original:
    guide.rename(backup / guide.name)
    print(f"Archived original AGENTS.md in {backup}")
PY
fi
echo "Installed pi-task, pi-evidence and pi-usage in $bin. Ensure it is on PATH."
echo "Global AGENTS.md unchanged. See $dest/README.md to enable explicit Codex delegation."
