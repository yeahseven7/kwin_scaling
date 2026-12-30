#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 KDE Scaling contributors
# SPDX-License-Identifier: GPL-3.0-or-later
set -u

section() { printf '\n===== %s =====\n' "$1"; }

section "Session"
printf 'XDG_SESSION_TYPE=%s\n' "${XDG_SESSION_TYPE:-unset}"
printf 'XDG_CURRENT_DESKTOP=%s\n' "${XDG_CURRENT_DESKTOP:-unset}"
printf 'WAYLAND_DISPLAY=%s\n' "${WAYLAND_DISPLAY:-unset}"
printf 'DISPLAY=%s\n' "${DISPLAY:-unset}"

section "KDE and Qt versions"
if command -v plasmashell >/dev/null 2>&1; then plasmashell --version 2>&1; else echo "plasmashell: not found"; fi
if command -v kwin_wayland >/dev/null 2>&1; then kwin_wayland --version 2>&1; elif command -v kwin_x11 >/dev/null 2>&1; then kwin_x11 --version 2>&1; else echo "KWin binary: not found"; fi
if command -v qmake6 >/dev/null 2>&1; then qmake6 --version 2>&1; elif command -v qtpaths6 >/dev/null 2>&1; then qtpaths6 --qt-version 2>&1; else echo "Qt version utility: not found"; fi

section "Installed package versions"
if command -v rpm >/dev/null 2>&1; then
    rpm -q kwin kwin-wayland qt6-qtbase qt6-qtwayland 2>&1 || true
else
    echo "rpm: not found"
fi

section "Display configuration"
if command -v kscreen-doctor >/dev/null 2>&1; then
    kscreen-doctor -o 2>&1
else
    echo "kscreen-doctor: not found"
fi

section "Wayland fractional scaling protocols"
if command -v wayland-info >/dev/null 2>&1; then
    wayland-info 2>&1 | grep -E -C 2 'wp_fractional_scale_manager_v1|wp_viewporter|wl_output' || true
else
    echo "wayland-info: not found (install the wayland-utils package)"
fi

section "Relevant Qt environment overrides"
for name in QT_SCALE_FACTOR QT_SCREEN_SCALE_FACTORS QT_AUTO_SCREEN_SCALE_FACTOR QT_ENABLE_HIGHDPI_SCALING QT_WAYLAND_FORCE_DPI; do
    if printenv "$name" >/dev/null 2>&1; then
        printf '%s=%s\n' "$name" "$(printenv "$name")"
    else
        printf '%s=unset\n' "$name"
    fi
done

section "End"
echo "No settings were changed and no screenshots or personal files were collected."
