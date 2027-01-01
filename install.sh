#!/bin/bash
# Link the CLI into ~/.local/bin. Options:
#   --service  also install the user units and start the collector (the research and librarian
#              timers are installed but never enabled)
#   --omarchy  also link the Omarchy panel as the plugin dnames.sessions
set -euo pipefail
root="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
readonly root
readonly bin="${HOME}/.local/bin"
service=0
omarchy=0
for arg in "$@"; do
    case "$arg" in
        --service) service=1 ;;
        --omarchy) omarchy=1 ;;
        *) printf 'usage: %s [--service] [--omarchy]\n' "$0" >&2; exit 2 ;;
    esac
done

mkdir -p "$bin"
ln -sfn "$root/bin/session-tower" "$bin/session-tower"
printf 'linked %s/session-tower -> %s/bin/session-tower\n' "$bin" "$root"

if [[ "$omarchy" == 1 ]]; then
    plugins="${XDG_CONFIG_HOME:-$HOME/.config}/omarchy/plugins"
    live="$plugins/dnames.sessions"
    mkdir -p "$plugins"
    # ln -sfn would nest the link inside a real directory; never replace one silently.
    if [[ -e "$live" && ! -L "$live" ]]; then
        printf '%s is a real directory; move it away first\n' "$live" >&2
        exit 1
    fi
    ln -sfn "$root" "$live"
    printf 'linked %s -> %s (run: omarchy restart shell)\n' "$live" "$root"
fi

if [[ "$service" == 1 ]]; then
    unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    mkdir -p "$unit_dir"
    cp "$root"/systemd/session-tower*.{service,timer} "$unit_dir/"
    systemctl --user daemon-reload
    systemctl --user enable --now session-tower.service
    printf 'service session-tower.service enabled\n'
fi
