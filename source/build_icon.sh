#!/bin/bash
# Called only from install.command, inside its disposable build directory.
# A canonical ICNS is generated with native Mojave tools before the installed
# application can be replaced. No system cache is read or deleted.
sl_build_icon() {
    local original="$1" build="$2" dest="$3"
    local expected=b49296ac1212eef32b5b5f92ebfb34d872f17545d9116f02e87ee290d393f404
    local iconset="$build/SteamLegacy.iconset" output="$build/SteamLegacy.icns"
    local spec size name
    [[ -f "$original" && ! -L "$original" && -x /usr/bin/iconutil && -x /usr/bin/sips ]] || return 1
    [[ "$(/usr/bin/shasum -a 256 "$original" | /usr/bin/awk '{print $1}')" == "$expected" ]] || return 1
    /bin/mkdir "$iconset" || return 1
    for spec in '16 icon_16x16' '32 icon_16x16@2x' '32 icon_32x32' '64 icon_32x32@2x' '128 icon_128x128' '256 icon_128x128@2x' '256 icon_256x256' '512 icon_256x256@2x' '512 icon_512x512' '1024 icon_512x512@2x'; do
        size="${spec%% *}"; name="${spec#* }"
        /usr/bin/sips -s format png -z "$size" "$size" "$original" --out "$iconset/$name.png" >/dev/null 2>&1 || return 1
    done
    /usr/bin/iconutil -c icns -o "$output" "$iconset" >/dev/null 2>&1 || return 1
    [[ -s "$output" && "$(/usr/bin/head -c 4 "$output")" == icns ]] || return 1
    /usr/bin/sips -g format -g pixelWidth -g pixelHeight "$output" >/dev/null 2>&1 || return 1
    /bin/chmod 644 "$output" || return 1
    /bin/mv -f "$output" "$dest" || return 1
    [[ -s "$dest" ]] || return 1
}
