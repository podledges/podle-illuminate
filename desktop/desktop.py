"""Entry for the bundled pythonw.exe (renamed illuminate.exe, not a console shim)."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys


def join_job(channel: Path) -> None:
    """Fail closed before importing any hardware code, even if the window already died."""
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenJobObjectW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    job = kernel.OpenJobObjectW(1, False, 'Local\\PodleIlluminate.' + channel.name)  # JOB_OBJECT_ASSIGN_PROCESS
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not kernel.AssignProcessToJobObject(job, -1):  # GetCurrentProcess pseudo-handle
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        # Only the UI may retain a handle. Windows kills us on last close, even in a USB call.
        kernel.CloseHandle(job)


if __name__ == '__main__':
    channel = Path(sys.argv.pop(1))
    sys.stdout = sys.stderr = open(os.environ['PODLE_DESKTOP_LOG'], 'a', encoding='utf-8', buffering=1)
    join_job(channel)
    from podle.cli import main

    sys.exit(main())
