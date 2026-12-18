#!/usr/bin/env bash
# Called asynchronously by tmux. Measure the checkout even after a pane changes directory.
set -uo pipefail
# POSIX df works with both BSD and GNU tools. The device name may contain spaces.
read -r free used < <(LC_ALL=C df -Pk "$CURSUS_TMUX_CONF" | awk '
    NR == 2 {
        for (i = 4; i <= NF; i++) if ($i ~ /^[0-9]+%$/) {
            kb = $(i-1)
            printf "%.1fG %s\n", kb / 1048576, $i
            exit
        }
    }')

# A status redraw can run this more often than status-interval. Keep only the
# count and expiry in this checkout's server, never host names or addresses.
host_count() {
    local listing
    command -v rhi >/dev/null || return 1
    if command -v timeout >/dev/null; then
        listing=$(timeout 10s rhi host ls 2>/dev/null) || return 1
    else
        # macOS ships Perl but no GNU timeout.
        listing=$(perl -e 'alarm 10; exec @ARGV' rhi host ls 2>/dev/null) || return 1
    fi
    if [[ $listing == 'You have no host.' ]]; then
        echo 0
    else
        awk 'NF < 6 || $NF != "left" {exit 1} END {print NR}' <<< "$listing"
    fi
}

read -r expiry count <<< "$(tmux show-options -gqv @cursus_hosts)"
if [[ ! $expiry =~ ^[0-9]+$ || $expiry -le $(date +%s) ]]; then
    count=$(host_count) || count='?'
    tmux set-option -gq @cursus_hosts "$(( $(date +%s) + 60 )) $count"
fi
disk_color='#E3ECE7'
if [[ ${used%\%} -ge 90 ]]; then
    disk_color='#E4A94A'
fi
host_color='#8FA39B'
if [[ $count =~ ^[1-9][0-9]*$ ]]; then
    host_color='#3EC3A9'
fi
printf '#[fg=%s] ▤ %s free  #[fg=%s]● RHI %s #[default]' \
    "$disk_color" "${free:-?}" "$host_color" "$count"
