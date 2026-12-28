#!/bin/sh
# Sets up msgb on Linux, WSL and macOS. Run it again to update.
#   ./install.sh
# Creates ~/.msgb/venv, the command ~/.local/bin/msgb, and the skill for your agents. No sudo, no downloads.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
home_dir="$HOME/.msgb"
bin="$HOME/.local/bin"

python=
for p in python3 python3.14 python3.13 python3.12 python3.11 python3.10 \
         /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    if "$p" -c 'import sys, sqlite3, venv; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
        python=$p
        break
    fi
done
if [ -z "$python" ]; then
    echo "msgb needs Python 3.10 or later. Install it from https://www.python.org/downloads/" >&2
    echo "(macOS: brew install python3, Debian or Ubuntu: sudo apt install python3)" >&2
    exit 1
fi

# Its own Python environment, so a project's active one can't get in the way. It needs no packages, so no pip.
mkdir -p "$home_dir" "$bin"
"$python" -m venv --clear --without-pip "$home_dir/venv"
cp "$here/msgb.py" "$home_dir/venv/msgb.py"
chmod 444 "$home_dir/venv/msgb.py"  # agents are not meant to change it
rm -f "$bin/msgb"
cat > "$bin/msgb" <<'LAUNCHER'
#!/bin/sh
exec "$HOME/.msgb/venv/bin/python" -I "$HOME/.msgb/venv/msgb.py" "$@"
LAUNCHER
chmod 755 "$bin/msgb"
"$bin/msgb" --help >/dev/null
echo "Installed the command  $bin/msgb"

# Claude Code reads the first folder; Codex and Gemini CLI read the second.
for skills in "$HOME/.claude/skills" "$HOME/.agents/skills"; do
    mkdir -p "$skills/msgb"
    rm -f "$skills/msgb/SKILL.md"
    cp "$here/skills/msgb/SKILL.md" "$skills/msgb/SKILL.md"
    chmod 444 "$skills/msgb/SKILL.md"
    echo "Installed the skill    $skills/msgb"
done

case ":$PATH:" in
    *":$bin:"*) ;;
    *) echo
       echo "$bin is not on your PATH yet. Add this line to ~/.zshrc or ~/.bashrc, then open a new terminal:"
       echo '  export PATH="$HOME/.local/bin:$PATH"' ;;
esac
echo
echo "Start with:  msgb create myproject  and then  msgb chat myproject"
