"""Build with 64-bit Python 3.12 and the .NET 10 SDK on Windows. No machine-wide installs."""

import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import zipfile

DESKTOP = Path(__file__).resolve().parent
ROOT = DESKTOP.parent


def extract(url, digest, destination):
    with tempfile.TemporaryFile() as archive:
        with urlopen(url, timeout=90) as response:
            shutil.copyfileobj(response, archive)
        archive.seek(0)
        if hashlib.file_digest(archive, 'sha256').hexdigest() != digest:
            raise ValueError(f'Unexpected download digest for {url}')
        with zipfile.ZipFile(archive) as files:
            files.extractall(destination)


def build(out):
    if sys.platform != 'win32' or sys.version_info[:2] != (3, 12) or sys.maxsize <= 2**32:
        raise SystemExit('Build on Windows with 64-bit Python 3.12')
    stage = out / 'app'
    stage.mkdir(parents=True)  # never merge releases
    runtime = stage / 'runtime'
    extract('https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip',
            '4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3', runtime)
    (runtime / 'pythonw.exe').rename(runtime / 'illuminate.exe')
    (runtime / 'python.exe').unlink()
    (runtime / 'python312._pth').write_text('python312.zip\n.\n../src\npackages\n', encoding='ascii')
    shutil.copy(DESKTOP / 'desktop.py', runtime)
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--only-binary=:all:', '--no-compile',
                    '--target', runtime / 'packages', '-r', DESKTOP / 'requirements.txt'], check=True)
    shutil.copytree(ROOT / 'src/podle', stage / 'src/podle', ignore=shutil.ignore_patterns('__pycache__'))
    for script in ('lights.ps1', 'lconnect-handoff.ps1'):
        (stage / 'scripts').mkdir(exist_ok=True)
        shutil.copy(ROOT / 'scripts' / script, stage / 'scripts')
    subprocess.run(['dotnet', 'publish', DESKTOP / 'illuminate.csproj', '-c', 'Release',
                    '-o', stage, '--artifacts-path', out / 'dotnet'], check=True)
    extract('https://api.nuget.org/v3-flatcontainer/tools.innosetup/6.4.3/tools.innosetup.6.4.3.nupkg',
            '9d67a2b1155ca5bc825475ceb907aa357c5feb42e474cfd5347eddeef5ad92a5', out / 'inno')
    subprocess.run([out / 'inno/tools/ISCC.exe', '/Qp', f'/DStage={stage}', f'/O{out}', DESKTOP / 'setup.iss'],
                   check=True)


if __name__ == '__main__':
    build(Path(sys.argv[1]).resolve())
