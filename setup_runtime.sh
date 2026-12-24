#!/bin/bash
# Sourced by the installer. No sudo, no disabling security, no silent OS upgrades.
SL_PYBASE=/Library/Frameworks/Python.framework/Versions/3.11/bin/python3.11
SL_RUNTIME="$HOME/Library/Application Support/SteamLegacy/Runtime"
SL_PYTHON="$SL_RUNTIME/python/bin/python"
sl_dialog() { /usr/bin/osascript -e 'on run argv' -e 'display dialog (item 1 of argv) with title "SteamLegacy — установка" buttons {"Отмена", "Продолжить"} default button "Продолжить" cancel button "Отмена"' -e 'end run' "$1" >/dev/null; }
sl_wait_for() { local i; for ((i=0;i<360;i++)); do if "$@" >/dev/null 2>&1; then return 0; fi; sleep 5; done; return 1; }
sl_python_ok() { [[ -x "$1" ]] && "$1" -c 'import sys,platform,ssl,venv; assert sys.version_info[:2]==(3,11) and platform.machine()=="x86_64"' >/dev/null 2>&1; }
sl_fetch() { /usr/bin/curl --fail --location --show-error --retry 2 --connect-timeout 20 --max-time 900 --proto '=https' --proto-redir '=https' --output "$2" "$1"; }
sl_prepare_python() {
  mkdir -p "$SL_RUNTIME"
  if [[ -x "$SL_PYTHON" ]] && "$SL_PYTHON" runtime_check.pyc; then PYTHON="$SL_PYTHON"; return; fi
  # Reuse the known 0.5.3.1 environment without modifying it, if present and fully compatible.
  if [[ -x "$HOME/SteamDownloader311/bin/python" ]] && "$HOME/SteamDownloader311/bin/python" runtime_check.pyc; then PYTHON="$HOME/SteamDownloader311/bin/python"; return; fi
  if ! sl_python_ok "$SL_PYBASE"; then
    echo '[2/4] Загрузка Python 3.11.9 с python.org'
    sl_dialog 'Сейчас будет загружен подписанный Python 3.11.9. Подтверди установку в стандартном окне macOS.'
    local pkg="$SL_RUNTIME/python-3.11.9-macos11.pkg" sig
    sl_fetch 'https://www.python.org/ftp/python/3.11.9/python-3.11.9-macos11.pkg' "$pkg.part"
    mv "$pkg.part" "$pkg"
    sig=$(LC_ALL=C /usr/sbin/pkgutil --check-signature "$pkg")
    printf '%s\n' "$sig"
    printf '%s\n' "$sig" | /usr/bin/grep -F 'Developer ID Installer: Python Software Foundation (BMM5U3QVKW)' >/dev/null
    printf '%s\n' "$sig" | /usr/bin/grep -Ei 'Status: signed by a certificate trusted|Status: signed by a trusted' >/dev/null
    /usr/bin/open "$pkg"
    sl_wait_for sl_python_ok "$SL_PYBASE" || { echo 'Python не установлен; повтори запуск после завершения установщика.'; return 1; }
  fi
  echo '[3/4] Подготовка локального Python-окружения SteamLegacy'
  if [[ ! -x "$SL_PYTHON" ]]; then "$SL_PYBASE" -m venv "$SL_RUNTIME/python"; fi
  sl_python_ok "$SL_PYTHON"
  local wheel="$SL_RUNTIME/pydepotdownloader-0.0.3-py3-none-any.whl"
  sl_fetch 'https://files.pythonhosted.org/packages/2a/b4/1b22efbc5ca0e20b692d8d8f3b7971fcf20892b92398c7f34f099564cd6c/pydepotdownloader-0.0.3-py3-none-any.whl' "$wheel.part"
  printf '%s  %s\n' 'cfa0b867b2fd7e117a7585dfd23592a2f13cfb21dc5634cf46b9b743365f6953' "$wheel.part" | /usr/bin/shasum -a 256 -c -
  mv "$wheel.part" "$wheel"
  "$SL_PYTHON" -m pip --isolated install --disable-pip-version-check --index-url https://pypi.org/simple --prefer-binary --only-binary=gevent,greenlet,cffi,zstandard,PyYAML \
    "steam==1.4.4" "gevent==23.9.0" "greenlet==3.1.0" "cffi==1.17.1" "zstandard==0.26.0" "PyYAML==6.0.2" "$wheel"
  "$SL_PYTHON" -m pip check
  "$SL_PYTHON" runtime_check.pyc
  PYTHON="$SL_PYTHON"
}
sl_prepare_steam() {
  local route source
  route=$("$PYTHON" onboarding.pyc --setup-state | "$PYTHON" -c 'import sys,json; print(json.load(sys.stdin)["route"])')
  if [[ "$route" == EXISTING_REFERENCE_BUILD ]]; then
    "$PYTHON" onboarding.pyc --setup-state | "$PYTHON" -c 'import json,sys; assert json.load(sys.stdin)["ready"], "steam.cfg not verified"'
    "$PYTHON" archive_bootstrap.pyc --finish-existing
    return
  fi
  if [[ "$route" != CLEAN_CANDIDATE ]] && ! { [[ "$route" == EXISTING_DATA_REVIEW ]] && "$PYTHON" bootstrap_steam.pyc --can-resume; }; then echo "Steam: $route. Существующую установку не меняем."; return 1; fi
  echo '[4/4] Установка проверенного Steam 1726604483'
  if [[ "$route" == CLEAN_CANDIDATE ]]; then
    echo 'Автоматическое получение архивной сборки Steam из сети (без старого диска)'
    "$PYTHON" archive_bootstrap.pyc
  elif [[ -d "$PWD/SteamRuntime" ]]; then
    # Existing verified interrupted local import only; never overwrite existing data.
    "$PYTHON" bootstrap_steam.pyc --seed "$PWD/SteamRuntime"
  else
    echo 'Незавершённый импорт локального runtime: требуется исходный SteamRuntime.'; return 1
  fi
  "$PYTHON" onboarding.pyc --setup-state | "$PYTHON" -c 'import json,sys; assert json.load(sys.stdin)["ready"], "Steam reference preflight failed"'
}
