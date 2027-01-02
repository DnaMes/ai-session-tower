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

# Everything is checked before anything is written: nothing that is not ours is replaced.
readonly cli="$bin/session-tower"
readonly unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
foreign() { printf '%s exists and does not belong to session-tower; move it away first\n' "$1" >&2; exit 1; }
if [[ -e "$cli" || -L "$cli" ]]; then
    [[ -L "$cli" && "$(readlink "$cli")" == */bin/session-tower ]] || foreign "$cli"
fi
if [[ "$service" == 1 ]]; then
    for unit in "$root"/systemd/session-tower*.{service,timer}; do
        old="$unit_dir/${unit##*/}"
        [[ -e "$old" || -L "$old" ]] || continue
        # Every version of our units names the program or, in a timer, its service.
        if [[ -L "$old" ]] || ! grep -qs 'session-tower' "$old"; then foreign "$old"; fi
    done
fi

mkdir -p "$bin"
ln -sfn "$root/bin/session-tower" "$cli"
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
    mkdir -p "$unit_dir"
    for unit in "$root"/systemd/session-tower*.{service,timer}; do
        cmp -s "$unit" "$unit_dir/${unit##*/}" && continue
        # An older version or the user's own edits stay beside the new file as <unit>.~1~, .~2~ ...
        cp --backup=numbered "$unit" "$unit_dir/"
    done
    systemctl --user daemon-reload
    systemctl --user enable --now session-tower.service
    printf 'service session-tower.service enabled\n'
fi
