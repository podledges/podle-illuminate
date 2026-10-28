import pytest

from podle.config import load_devices


@pytest.fixture
def devices():
    return load_devices()
