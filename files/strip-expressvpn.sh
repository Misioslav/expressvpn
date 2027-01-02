#!/bin/bash
# Removes what a headless container never uses from the ExpressVPN install: the GUI client and its
# Qt Quick, QML, X11 and Wayland libraries, the browser, support and AI helpers, and the bundled
# OpenSSL, so the remaining binaries load Debian's patched libssl3 instead. Also removes the
# per-install IDs the installer leaves behind.
#
# This is a separate file rather than inline in the Dockerfile because the installer looks for a
# running GUI by matching process command lines; naming those binaries in the build shell's own
# command line makes the installer try to kill a process that doesn't exist, and fail.
set -euo pipefail

root=/opt/expressvpn

rm -f "${root}"/bin/{expressvpn-client,browser_helper,expressvpn-support-tool,support-tool-launcher} \
    "${root}"/bin/{expressvpn-mcp,expressvpn-decode-legacy-settings,error-notice.sh,run-in-terminal.sh}
find "${root}/lib" -mindepth 1 -regextype posix-extended \
    ! -regex "${root}/lib/(expressvpn-|kapps_|libxvclient|libQt6Core\.|libQt6DBus|libQt6Network|libicu).*" -delete
find "${root}/plugins" -mindepth 1 -maxdepth 1 ! -name tls -exec rm -rf {} +
rm -rf "${root}/qml" "${root}/share/translations.rcc" "${root}/share/browser_helper_wrapper.sh" \
    "${root}"/share/*.com.expressvpn.helper.json /usr/share/applications/expressvpn.desktop \
    /root/.config/chromium /root/.config/google-chrome

# The installer leaves a fixed installationId and tracking IDs plus a queued tracking database here,
# which every container from the image would share; the daemon generates fresh ones when they're missing.
rm -f "${root}/etc/account.json" "${root}/etc/sdkcache.json"
rm -rf "${root}/etc/csdk/tracking"

missing="$(LD_LIBRARY_PATH="${root}/lib" ldd "${root}"/bin/* "${root}"/lib/* "${root}"/plugins/tls/* 2>/dev/null \
    | grep 'not found' || true)"
if [[ -n "${missing}" ]]; then
    echo "Stripped ExpressVPN has unresolved libraries:" >&2
    echo "${missing}" >&2
    exit 1
fi

echo "Stripped ${root} to $(du -sh "${root}" | cut -f1)"
