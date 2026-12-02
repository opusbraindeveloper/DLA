"""Installed paths for the private Debian candidate."""

PACKAGE = 'downloadanything'
LEGACY_PACKAGE = 'dla-native-poc'
FROZEN_NAME = 'dla-native-poc'
RUNTIME = f'opt/{PACKAGE}'
EXECUTABLE = f'{RUNTIME}/{FROZEN_NAME}'
DOCUMENTATION = f'usr/share/doc/{PACKAGE}'
DESKTOP_ENTRY = f'usr/share/applications/{PACKAGE}.desktop'
ICON = f'{RUNTIME}/_internal/drive_downloader/static/brand.svg'
COMMAND = f'usr/bin/{PACKAGE}'
