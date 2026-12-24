#!/bin/bash
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
R="$HOME/Applications/SteamLegacy.app/Contents/Resources"
PYTHON="$(/bin/cat "$R/runtime-python.txt" 2>/dev/null)"
[ -n "$PYTHON" ] || PYTHON="$HOME/SteamDownloader311/bin/python"
if [[ "$PYTHON" = /* && -x "$PYTHON" && -r "$R/cloud_proxy.pyc" && -x "$R/sl-cloud-proxy" ]]; then
    cd "$R" && "$PYTHON" -E -s -B cloud_proxy.pyc
else
    echo 'Сначала установи SteamLegacy 6086.'
fi
printf '\nНажми Enter для закрытия... '; read -r unused
