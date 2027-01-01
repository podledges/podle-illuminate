"""Drive the Windows job, packaged interpreter and real handoff scripts with isolated fakes."""

import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_packaged_launch_checks_code_data_and_port(tmp_path):
    import socket
    from podle.cli import main
    from podle.config import home

    args = ['check-launch', 'sakura', '--root', str(ROOT), '--data-root', str(home())]
    assert main(args) == 0
    assert main([*args[:-1], str(tmp_path / 'wrong-home')]) == 1
    assert main(['check-launch', 'sakura', '--root', str(home())]) == 1
    with socket.socket() as other:
        other.bind(('127.0.0.1', 0))
        other.listen(1)
        assert main([*args, '--host', '127.0.0.1', '--port', str(other.getsockname()[1])]) == 2


def test_ready_only_after_successful_launch(tmp_path):
    from podle.cli import main

    ready = tmp_path / 'ready'
    args = ['serve', '--preview-only', '--port', '0', '--ready-file', str(ready), '--duration', '0.01']
    assert main([*args, 'missing']) == 1
    assert not ready.exists()
    assert main([*args, 'sakura']) == 0
    assert ready.exists()


HELPER = r'''
# The test polls this log while it grows, and Add-Content locks readers out. AppendAllText lets them in.
function Write-FakeEvent($entry) { [IO.File]::AppendAllText((Join-Path $env:PODLE_HOME 'events'), "$entry`n") }
function Get-Service { [CmdletBinding()]param($Name) @{ Status='Running' } }
function Stop-Service { param($Name) Write-FakeEvent "stop $Name" }
function Start-Service {
    [CmdletBinding()]param($Name)
    $server = Join-Path $env:PODLE_HOME 'server'
    if ((Test-Path $server) -and ([Diagnostics.Process]::GetProcesses().Id -contains [int](Get-Content $server))) {
        Write-FakeEvent 'unsafe overlap'
    }
    Write-FakeEvent "start $Name"
    if ($env:FAKE_CASE -eq 'unconfirmed') { Write-Error 'fake service failed' }
    if ($env:FAKE_CASE -eq 'slow-shutdown') { [Threading.Thread]::Sleep(6000) }
}
function Get-Process { [CmdletBinding()]param([Parameter(Position=0)]$Name,$Id)
    if ($Id) { Microsoft.PowerShell.Management\Get-Process -Id $Id -ErrorAction SilentlyContinue }
}
function Stop-Process { throw 'Unexpected process stop' }
function Start-Process { throw 'Unexpected process start' }
'''

SERVER = '''
import time
case = os.environ['FAKE_CASE']
if sys.argv[1] == 'check-dongle':
    sys.exit(int(case == 'dongle'))
if sys.argv[1] == 'check-launch':
    sys.exit(2 if case == 'port' else 0)
assert sys.argv[1] == 'serve' and '--open' not in sys.argv
assert sys.argv[sys.argv.index('--host') + 1] == '127.0.0.1'
assert '--dry-run' not in sys.argv
home = Path(os.environ['PODLE_HOME'])
(home / 'server').write_text(str(os.getpid()))
Path(sys.argv[sys.argv.index('--ready-file') + 1]).touch()
while not (channel / 'stop').exists() or case == 'hung':
    time.sleep(.05)
(home / 'stopped').touch()
'''


def unelevated(source):
    # Hosted Windows runners have an admin token. Only the scratch harness may stand in for this check.
    guard = ('([Security.Principal.WindowsPrincipal]$identity).IsInRole(\n'
             '        [Security.Principal.WindowsBuiltInRole]::Administrator)')
    assert source.count(guard) == 1
    return source.replace(guard, '$false')


def hosted_runner():
    return (os.environ.get('GITHUB_ACTIONS') == 'true' and
            os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted')


def wait_for(file, timeout=15):
    deadline = time.monotonic() + timeout
    while not file.exists() or (file.name == 'server' and not file.stat().st_size):
        assert time.monotonic() < deadline, f'timed out waiting for {file}'
        time.sleep(.05)


@pytest.fixture(scope='module')
def package(tmp_path_factory):
    if sys.platform != 'win32' or not os.environ.get('PODLE_TEST_BUILD'):
        pytest.skip('run against desktop/build.py output in the Windows packaging job')
    build = Path(os.environ['PODLE_TEST_BUILD'])
    sandbox = tmp_path_factory.mktemp('app with spaces')
    subprocess.run(['dotnet', 'publish', ROOT / 'tests/desktop/harness.csproj', '-c', 'Release',
                    '--artifacts-path', sandbox / 'obj', '-o', sandbox], check=True)
    # No production Python code or USB libraries exist in this copy. Only the stdlib, job
    # bootstrap and stub are present. Deliberately never copy the live helper unmodified.
    shutil.copytree(build / 'app/runtime', sandbox / 'runtime', ignore=shutil.ignore_patterns('packages'))
    entry = sandbox / 'runtime/desktop.py'
    source, separator, _ = entry.read_text().partition('    from podle.cli import main')
    assert separator
    entry.write_text(source + SERVER)
    scripts = sandbox / 'scripts'
    scripts.mkdir()
    for name, fakes in [('lights.ps1', (ROOT / 'tests/desktop/fakes.ps1').read_text()),
                        ('lconnect-handoff.ps1', HELPER)]:
        source = (build / 'app/scripts' / name).read_text()
        anchor = '$ErrorActionPreference = "Stop"'
        assert source.count(anchor) == 1
        if name == 'lights.ps1':
            source = source.replace('Local\\PodleIlluminate.Live', 'Local\\' + sandbox.name + uuid.uuid4().hex)
            source = unelevated(source)
            assert 'Local\\PodleIlluminate.Live' not in source
            fakes += '\n$DryRun = $false\n'
        (scripts / name).write_text(source.replace(anchor, anchor + '\n' + fakes))
    return sandbox


@pytest.mark.parametrize('window', [False, True], ids=['headless', 'first-paint'])
def test_packaged_dry_run(package, tmp_path, window):
    """Real interpreter and site. Only the disposable hosted desktop may open a window."""
    import json
    import socket
    from urllib.request import urlopen
    from podle.config import home
    from podle.launch import LaunchStore

    if window and not hosted_runner():
        pytest.skip('first paint requires a disposable interactive Windows runner')
    app = Path(os.environ['PODLE_TEST_BUILD']) / 'app'
    sandbox = tmp_path / 'preview'
    sandbox.mkdir()
    shutil.copy(package / 'harness.exe', sandbox)
    shutil.copytree(app / 'runtime', sandbox / 'runtime')
    shutil.copytree(app / 'src', sandbox / 'src')
    (sandbox / 'scripts').mkdir()
    # Never copy the helper. Choose a free test port instead of the user's desktop port.
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    source = unelevated((app / 'scripts/lights.ps1').read_text())
    assert source.count('18877') == 1
    (sandbox / 'scripts/lights.ps1').write_text(source.replace('18877', str(port)))
    (sandbox / 'src/podle/wireless/yuz.py').write_text('def encode(raw): return b"fake"\n')
    data = home()
    shutil.copytree(ROOT / 'tests/fixtures/lconnect-2026-12-15', data / 'fixture')
    LaunchStore().save('neon-runner')
    saved = (data / 'state/launch.json').read_bytes()
    command = [sandbox / 'harness.exe', data]
    if window:
        # Hosted Windows has an admin token. Rebuild just the shell against the scratch
        # dry-run package, with no live helper present and a test-specific port.
        project = tmp_path / 'shell'
        shutil.copytree(ROOT / 'desktop', project, ignore=shutil.ignore_patterns('bin', 'obj'))
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            debug = probe.getsockname()[1]
        # WebView2 ignores WEBVIEW2_* environment variables in an elevated process, so the
        # DevTools port has to go through its API.
        profile = 'Path.Combine(session.Local, "webview")'
        for name, old, new in [
                ('program.cs', 'if (user.IsInRole(WindowsBuiltInRole.Administrator))', 'if (args.Length != 2)'),
                ('session.cs', '18877', str(port)),
                ('window.xaml.cs', profile,
                 f'{profile}, new CoreWebView2EnvironmentOptions("--remote-debugging-port={debug}")')]:
            entry = project / name
            source = entry.read_text(encoding='utf-8')
            assert source.count(old) == 1
            entry.write_text(source.replace(old, new), encoding='utf-8')
        subprocess.run(['dotnet', 'publish', project / 'illuminate.csproj', '-c', 'Release',
                        '--artifacts-path', tmp_path / 'obj', '-o', sandbox], check=True)
        command = [sandbox / 'PodleIlluminate.exe', '--dry-run', data]
    app_process = subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        deadline = time.monotonic() + 25
        while not list((data / 'desktop/runs').glob('*/running')):
            if app_process.poll() is not None or time.monotonic() > deadline:
                pytest.fail((data / 'desktop/desktop.log').read_text(encoding='utf-8'))
            time.sleep(.1)
        with urlopen(f'http://127.0.0.1:{port}/api/state', timeout=5) as response:
            assert json.load(response)['profile'] == 'neon-runner'
        with urlopen(f'http://127.0.0.1:{port}/', timeout=5) as response:
            assert b'profile-status' in response.read()
        if window:
            assert_first_paint(app_process)
            [channel] = (data / 'desktop/runs').iterdir()
            devtools(debug, ('Page.reload', {}), ('Page.reload', {}))
            assert_still_running(app_process, channel)
            assert_first_paint(app_process)
            kill_renderers(app_process)
            assert_still_running(app_process, channel)
            assert_first_paint(app_process)
            # The window refuses the off-site page, and the site has no such path: both navigations fail.
            devtools(debug, ('Runtime.evaluate', {'expression': "location.href = 'https://example.invalid/'"}))
            assert_still_running(app_process, channel)
            devtools(debug, ('Page.navigate', {'url': f'http://127.0.0.1:{port}/missing'}))
            assert_still_running(app_process, channel)
            (channel / 'stop').touch()
        else:
            (data / 'quit').touch()
            assert app_process.wait(timeout=10) == 0
        assert (data / 'state/launch.json').read_bytes() == saved
    finally:
        if app_process.poll() is None:
            app_process.kill()
            app_process.wait(timeout=5)


def devtools(port, *commands):
    """Send DevTools Protocol commands to the window's page together, so that navigations overlap."""
    import json
    from urllib.request import urlopen
    from websockets.sync.client import connect

    with urlopen(f'http://127.0.0.1:{port}/json/list', timeout=5) as response:
        [page] = [target for target in json.load(response) if target['type'] == 'page']
    with connect(page['webSocketDebuggerUrl'], max_size=None) as session:
        for number, (method, params) in enumerate(commands):
            session.send(json.dumps({'id': number, 'method': method, 'params': params}))
        waiting = set(range(len(commands)))
        while waiting:
            waiting.discard(json.loads(session.recv(timeout=10)).get('id'))


def assert_still_running(process, channel):
    time.sleep(4)
    assert process.poll() is None and not (channel / 'stop').exists()


def kill_renderers(process):
    import psutil

    killed = 0
    for child in psutil.Process(process.pid).children(recursive=True):
        with contextlib.suppress(psutil.NoSuchProcess):
            if '--type=renderer' in child.cmdline():
                child.kill()
                killed += 1
    assert killed


def test_installer_replaces_code_and_leaves_data_alone(tmp_path):
    """Installs for real, so only on a disposable hosted runner."""
    if not (os.environ.get('PODLE_TEST_BUILD') and hosted_runner()):
        pytest.skip('installing requires a disposable Windows runner')
    import winreg

    setup = Path(os.environ['PODLE_TEST_BUILD']) / 'podle-illuminate-setup.exe'
    app, data = tmp_path / 'app', tmp_path / 'data'
    quiet = ['/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART']
    install = [setup, *quiet, f'/DIR={app}']
    key = r'Software\PodleIlluminate'

    assert subprocess.run(install, timeout=120).returncode != 0
    assert not app.exists()
    with pytest.raises(FileNotFoundError):
        winreg.OpenKey(winreg.HKEY_CURRENT_USER, key)

    data.mkdir()
    (data / 'devices.toml').write_text('mine')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as handle:
        winreg.SetValueEx(handle, 'DataHome', 0, winreg.REG_SZ, str(data))
    try:
        subprocess.run(install, check=True, timeout=120)
        stale = [app / 'src/podle/themes/retired.py', app / 'runtime/packages/retired.py', app / 'scripts/retired.ps1']
        for file in stale:
            file.write_text('')
        subprocess.run(install, check=True, timeout=120)
        assert not any(file.exists() for file in stale)
        assert (app / 'src/podle/themes').is_dir()

        cache = app / 'src/podle/__pycache__'
        cache.mkdir()
        (cache / 'runtime.pyc').write_bytes(b'')
        subprocess.run([app / 'unins000.exe', *quiet], check=True, timeout=120)
        deadline = time.monotonic() + 30
        while app.exists():
            assert time.monotonic() < deadline
            time.sleep(.2)
        assert [file.name for file in data.iterdir()] == ['devices.toml']
        assert (data / 'devices.toml').read_text() == 'mine'
    finally:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


def assert_first_paint(process):
    """NavigationCompleted alone can leave the starting pane covering the native WebView."""
    import ctypes
    from ctypes import wintypes
    from PIL import ImageGrab

    user = ctypes.WinDLL('user32')
    user.FindWindowW.restype = wintypes.HWND
    deadline = time.monotonic() + 20
    while process.poll() is None and time.monotonic() < deadline:
        hwnd = wintypes.HWND(user.FindWindowW(None, 'PodleIlluminate - Dry run'))
        bounds = wintypes.RECT()
        if hwnd and user.GetWindowRect(hwnd, ctypes.byref(bounds)):
            screen = ImageGrab.grab((bounds.left, bounds.top, bounds.right, bounds.bottom))
            # The shipped profile strips fill much of the window. The status pane has
            # just a tiny coloured fan. Inspect actual screen pixels, not the browser DOM.
            grid = screen.convert('RGB').resize((160, 100))
            pixels = (grid.getpixel((x, y)) for y in range(100) for x in range(160))
            if sum(max(p) - min(p) > 55 and max(p) > 135 for p in pixels) > 600:
                return
        time.sleep(.25)
    pytest.fail('The control site did not paint on first launch')


@pytest.mark.parametrize('case', ['quit', 'kill-app', 'kill-server', 'declined', 'second', 'owned',
                                  'unconfirmed', 'shutdown', 'slow-shutdown', 'hung', 'dongle', 'port'])
def test_desktop_lifecycle(package, tmp_path, case):
    import psutil

    home = tmp_path / uuid.uuid4().hex
    home.mkdir()
    env = dict(os.environ, FAKE_CASE=case, TEMP=str(home), TMP=str(home))
    command = [package / 'harness.exe', home]
    owner = None
    if case == 'owned':
        # Another manual run holds exactly the launcher's mutex. Never touch the real session's.
        source = (package / 'scripts/lights.ps1').read_text()
        mutex = source.split("Mutex($false, '")[1].split("'")[0]
        owner = subprocess.Popen(['powershell.exe', '-NoProfile', '-Command',
            f"$m=[Threading.Mutex]::new($true,'{mutex}'); New-Item '{home / 'held'}'; Start-Sleep 30"],
            env=env, creationflags=subprocess.CREATE_NO_WINDOW)
        wait_for(home / 'held')
    app = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        if case in {'owned', 'declined', 'dongle', 'port'}:
            assert app.communicate(timeout=15)[0].strip() == case
            assert app.returncode == 1 and not (home / 'events').exists()
            assert (home / 'consent').exists() == (case == 'declined')
            return
        wait_for(home / 'server')
        server = psutil.Process(int((home / 'server').read_text()))
        if case == 'second':
            assert subprocess.run(command, env=env, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW).returncode == 2
            wait_for(home / 'opened')
        if case == 'kill-app':
            app.kill()
        elif case == 'kill-server':
            server.kill()
        else:
            (home / ('shutdown' if case in {'shutdown', 'slow-shutdown', 'hung'} else 'quit')).touch()
        output = app.communicate(timeout=30)[0]
        server.wait(timeout=8)
        if case != 'kill-app':
            assert ('unconfirmed' if case == 'unconfirmed' else 'restored') in output
            # Windows job teardown can report zero even for a forced shutdown. The
            # stop acknowledgement below distinguishes it from a graceful stop.
            if case != 'hung':
                assert app.returncode == int(case in {'kill-server', 'unconfirmed'})
        events = home / 'events'
        deadline = time.monotonic() + 10
        while 'start LConnectServiceWatcher' not in events.read_text():
            assert time.monotonic() < deadline
            time.sleep(.05)
        assert events.read_text().splitlines() == ['stop LConnectServiceWatcher', 'stop LConnectService',
                                                  'start LConnectService', 'start LConnectServiceWatcher']
        assert (home / 'stopped').exists() == (case not in {'kill-app', 'kill-server', 'hung'})
    finally:
        for proc in (owner, app):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
