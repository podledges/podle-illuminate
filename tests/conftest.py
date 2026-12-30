from pathlib import Path
import shutil

import pytest

from podle.config import load_devices

# A profile that drives only the pump and the Strimers and sets the pump LCD. No shipped one does.
PUMP_AND_STRIMERS = str(Path(__file__).parent / "fixtures" / "profiles" / "pump-and-strimers.toml")


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    home = tmp_path_factory.mktemp("podle-home")
    for name in ("devices.toml", "apps.toml"):
        shutil.copy(root / name, home)
    shutil.copytree(root / "profiles", home / "profiles")
    shutil.copy(PUMP_AND_STRIMERS, home / "profiles")
    monkeypatch.setenv("PODLE_HOME", str(home))


@pytest.fixture
def devices():
    return load_devices()


def stub_encode(out, record=None):
    """Stand in for a WirelessOutput's compress step, which needs L-Connect's yuz.dll (Windows).

    A test about which devices were driven, or about what was rendered for them, should not need
    that DLL. `record` is filled with a copy of each device's loop - the frames it would play - as
    the upload is prepared. Returns `out`.
    """
    def encode(devices, interval_s, loops, between=None):
        if record is not None:
            record.update({d.name: loops[d.name].copy() for d in devices})
        return {d.name: None for d in devices}, {}

    out._encode_loops = encode
    return out
