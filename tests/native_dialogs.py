"""Run real GTK open/save chooser workflow inside an owned Xephyr session."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'research/accessibility'))
from nested_x import NestedXServer


def main():
    with tempfile.TemporaryDirectory(prefix='dla-native-dialogs-') as temporary:
        base = Path(temporary)
        env = dict(os.environ)
        for name in ('DBUS_SESSION_BUS_ADDRESS', 'AT_SPI_BUS_ADDRESS'):
            env.pop(name, None)
        for name in ('CONFIG', 'DATA', 'CACHE', 'RUNTIME'):
            directory = base / name.lower()
            directory.mkdir(mode=0o700)
            env['XDG_' + name + ('_DIR' if name == 'RUNTIME' else '_HOME')] = str(directory)
        env.update(GSETTINGS_BACKEND='memory', GTK_USE_PORTAL='0')
        with NestedXServer(base, base / 'xephyr.log', host_env=env) as nested:
            child = subprocess.run(['dbus-run-session', '--', sys.executable,
                                    str(ROOT / 'tests/native_ui.py'), '--native-dialogs'],
                                   cwd=ROOT, env=nested.env, capture_output=True, text=True, timeout=50)
            result_path = ROOT / 'research/desktop-poc/native-dialog-workflow-result.json'
            result = json.loads(result_path.read_text()) if child.returncode == 0 else {}
            result.update(exit_code=child.returncode, isolated_xdg=True,
                          private_session_bus=True, nested_display=True,
                          stderr_present=bool(child.stderr))
        result['nested_socket_removed'] = nested.socket_removed
    result['private_runtime_removed'] = not base.exists()
    result['passed'] = bool(result.get('passed') and child.returncode == 0
                            and result['nested_socket_removed'] and result['private_runtime_removed'])
    result_path.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
