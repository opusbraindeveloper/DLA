#!/bin/sh
set -eu
runtime=$DLA_GALLERY_RUNTIME
exec /usr/bin/bwrap --unshare-user --unshare-net --unshare-pid --unshare-ipc --unshare-uts \
    --cap-drop ALL --new-session --die-with-parent --clearenv \
    --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
    --proc /proc --dev /dev --tmpfs /tmp --dir /run --chdir /tmp \
    --ro-bind "$runtime/chromium" /opt/chromium --ro-bind "$runtime/nss" /opt/nss \
    --setenv HOME /tmp --setenv LANG C.UTF-8 --setenv LD_LIBRARY_PATH /opt/nss \
    -- /opt/chromium/chrome-headless-shell "$@"
