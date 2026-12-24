#!/bin/bash
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
umask 077
cd "$(dirname "$0")"
HERE="$PWD"
APP_TEMPLATE="$HERE/SteamLegacy.app"
PYTHON=""
TARGET="$HOME/Applications/SteamLegacy.app"
fail(){ printf '%s\n' "$*" >&2; exit 1; }
[[ "$(uname -s)" == Darwin && "$(uname -m)" == x86_64 && "$(/usr/bin/sw_vers -productVersion)" == 10.14.6 && "$(id -u)" != 0 ]] || fail 'Требуется Intel Mac с macOS Mojave 10.14.6, обычный пользователь.'
[[ -r "$APP_TEMPLATE/Contents/Resources/onboarding.pyc" && -r "$HERE/source/main.m" && -r "$HERE/source/backdrop_art.h" && -r "$HERE/source/backdrop_filter.h" && -r "$HERE/source/manual_cloud_paths.py" && -r "$HERE/source/manual_cloud_sync.py" && -r "$HERE/source/parallel_actions.py" && -r "$HERE/source/persistent_worker.py" && -r "$HERE/source/backend.py" && -r "$HERE/setup_runtime.sh" ]] || fail 'Распакуй весь архив целиком.'
! /usr/bin/pgrep -x SteamLegacy >/dev/null 2>&1 || fail 'Закрой SteamLegacy (⌘Q) и запусти установщик снова. Steam закрывать не нужно.'
[[ ! -L "$TARGET" ]] || fail 'Путь установки является ссылкой, ничего не заменено.'
update=0
if [[ -e "$TARGET" ]]; then
    oldplist="$TARGET/Contents/Info.plist"
    ident="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$oldplist" 2>/dev/null || true)"
    ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$oldplist" 2>/dev/null || true)"
    [[ "$ident" == local.steamlegacy.client && ( "$ver" == 6075 || "$ver" == 6076 || "$ver" == 6077 || "$ver" == 6078 || "$ver" == 6079 || "$ver" == 6080 || "$ver" == 6081 || "$ver" == 6082 || "$ver" == 6083 || "$ver" == 6084 || "$ver" == 6085 || "$ver" == 6086 ) ]] || fail 'Существующая установка не 6075/6076/6077/6078/6079/6080/6081/6082/6083/6084/6085/6086. Ничего не заменено.'
    update=1
fi
/usr/bin/xcrun --find clang >/dev/null || fail 'Для этого установщика нужны Apple Command Line Tools. Ничего не заменено.'
BUILD="$(mktemp -d "${TMPDIR:-/tmp}/steamlegacy6086.XXXXXX")"
trap '/bin/rm -rf "$BUILD"' EXIT
APP="$BUILD/SteamLegacy.app"
/usr/bin/ditto "$APP_TEMPLATE" "$APP"
mkdir -p "$APP/Contents/MacOS"
R="$APP/Contents/Resources"
echo 'Собираю SteamLegacy 6086 для Intel Mac…'
/usr/bin/xcrun clang -arch x86_64 -mmacosx-version-min=10.14 -fobjc-arc -framework Cocoa -framework CoreImage -framework CoreGraphics -framework ImageIO -framework QuartzCore "$HERE/source/main.m" "$HERE/source/resource_panel.m" -o "$APP/Contents/MacOS/SteamLegacy"
/usr/bin/xcrun clang -arch x86_64 -mmacosx-version-min=10.14 -fobjc-arc -framework Foundation -framework Security "$HERE/source/keychain.m" -o "$R/sl-keychain"
/usr/bin/xcrun clang -arch x86_64 -mmacosx-version-min=10.14 -fobjc-arc -framework Foundation -framework CFNetwork "$HERE/source/cloud_proxy.m" -o "$R/sl-cloud-proxy"
source "$HERE/setup_runtime.sh"
cd "$R"
if [[ "$update" == 1 ]]; then
    rec="$TARGET/Contents/Resources/runtime-python.txt"
    if [[ -r "$rec" ]]; then PYTHON="$(/bin/cat "$rec")"; fi
    if [[ -z "$PYTHON" ]]; then PYTHON="$HOME/SteamDownloader311/bin/python"; fi
    [[ "$PYTHON" = /* && -x "$PYTHON" ]] || fail 'Не найден Python текущего SteamLegacy. Установка сохранена.'
    "$PYTHON" -E -s -B runtime_check.pyc || fail 'Python текущего SteamLegacy не прошёл проверку. Установка сохранена.'
else
    sl_prepare_python
fi
"$PYTHON" -E -s -B - "$HERE/source/manual_cloud_paths.py" "$R/manual_cloud_paths.pyc" <<'PYCOMPILE'
import py_compile, sys
assert sys.version_info[:2] == (3, 11)
py_compile.compile(sys.argv[1], cfile=sys.argv[2], dfile="manual_cloud_paths.py",
                   doraise=True, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
PYCOMPILE
"$PYTHON" -E -s -B - "$HERE/source/manual_cloud_sync.py" "$R/manual_cloud_sync.pyc" <<'PYCOMPILE'
import py_compile, sys
assert sys.version_info[:2] == (3, 11)
py_compile.compile(sys.argv[1], cfile=sys.argv[2], dfile="manual_cloud_sync.py",
                   doraise=True, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
PYCOMPILE
"$PYTHON" -E -s -B - "$HERE/source" "$R" <<'PYCOMPILE'
import py_compile, sys
from pathlib import Path
assert sys.version_info[:2] == (3, 11)
source, target = map(Path, sys.argv[1:])
for name in ("backend", "persistent_worker", "parallel_actions", "cloud_netdiag", "cloud_proxy", "cloud_slot", "cloud_restore", "unified_cloud"):
    py_compile.compile(str(source / (name + ".py")), cfile=str(target / (name + ".pyc")), dfile=name + ".py",
                       doraise=True, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
PYCOMPILE
SELF="$("$PYTHON" -E -s -B onboarding.pyc --self-test)"
[[ "$SELF" == *'PASS 25 internal cases'* ]] || fail 'Самопроверка диагностики не прошла.'
printf '%s\n' "$SELF"
"$PYTHON" -E -s -B -c 'from pydepotdownloader import steam3_session
import backend, credentials, managed_runtime, persistent_worker, session_cache, parallel_actions
import cloud_session, process_session, unified_cloud, cloud_netdiag, cloud_proxy, manual_cloud_sync, manual_cloud_paths, universal_save, compat'
if [[ "$update" == 0 ]]; then
    sl_prepare_steam
else
    echo 'Обновляю только SteamLegacy. Официальный Steam и данные игр не меняю.'
fi
mkdir -p "$HOME/Applications"
STAGE=$(mktemp -d "$HOME/Applications/.SteamLegacy-release.XXXXXX")
OLD="$STAGE/previous.app"
cleanup() {
  local s=$?
  trap - EXIT
  /bin/rm -rf "$BUILD"
  if [[ -e "$OLD" && ! -e "$TARGET" && ! -L "$TARGET" ]]; then
    /bin/mv "$OLD" "$TARGET" || { echo "Старая версия сохранена: $OLD" >&2; exit 1; }
  fi
  if [[ -e "$OLD" && "$s" != 0 ]]; then
    echo "Старая версия сохранена: $OLD" >&2
    exit "$s"
  fi
  /bin/rm -rf "$STAGE"
  exit "$s"
}
trap cleanup EXIT
/usr/bin/ditto "$APP" "$STAGE/SteamLegacy.app"
printf '%s\n' "$PYTHON" > "$STAGE/SteamLegacy.app/Contents/Resources/runtime-python.txt"
! /usr/bin/pgrep -x SteamLegacy >/dev/null 2>&1 || fail 'Приложение запущено, установка отменена.'
[[ ! -L "$TARGET" ]] || fail 'Путь установки является ссылкой, ничего не заменено.'
if [[ -e "$TARGET" ]]; then /bin/mv "$TARGET" "$OLD"; fi
/bin/mv "$STAGE/SteamLegacy.app" "$TARGET"
printf 'Установлено: %s\n' "$TARGET"
/usr/bin/open "$TARGET"
