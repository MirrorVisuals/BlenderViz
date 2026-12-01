# SPDX-License-Identifier: GPL-3.0-or-later
"""Bridge to the ODA File Converter.

The ODA File Converter is a free (proprietary) utility from the Open Design
Alliance that converts DWG to DXF.  It is a GUI application with a documented
command line interface:

    ODAFileConverter <in_dir> <out_dir> <version> <type> <recurse> <audit> [filter]

This module locates the executable and drives it headlessly.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

__all__ = [
    "ODAError",
    "ODANotFound",
    "ODAConversionFailed",
    "find_converter",
    "convert_to_dxf",
    "OUTPUT_VERSIONS",
]


class ODAError(RuntimeError):
    """Base class for converter problems."""


class ODANotFound(ODAError):
    """The ODA File Converter executable could not be located."""


class ODAConversionFailed(ODAError):
    """The converter ran but produced no usable DXF."""


#: Output versions accepted by the converter, newest first.
OUTPUT_VERSIONS = (
    "ACAD2018",
    "ACAD2013",
    "ACAD2010",
    "ACAD2007",
    "ACAD2004",
    "ACAD2000",
    "ACAD14",
    "ACAD13",
    "ACAD12",
)

_EXE_NAME = "ODAFileConverter.exe" if os.name == "nt" else "ODAFileConverter"

DOWNLOAD_URL = "https://www.opendesign.com/guestfiles/oda_file_converter"
_DOWNLOAD_URL = DOWNLOAD_URL


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------


def _windows_candidates():
    roots = [
        os.environ.get("ProgramW6432"),
        os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"),
        r"C:\Program Files",
        r"C:\Program Files (x86)",
    ]
    seen = set()
    for root in roots:
        if not root:
            continue
        root = os.path.normpath(root)
        if root in seen:
            continue
        seen.add(root)
        # Installer default is  <ProgramFiles>\ODA\ODAFileConverter <version>\
        yield from glob.glob(os.path.join(root, "ODA", "*", _EXE_NAME))
        yield from glob.glob(os.path.join(root, "ODA", _EXE_NAME))
        yield from glob.glob(os.path.join(root, "ODAFileConverter*", _EXE_NAME))


def _windows_registry_candidates():
    """Read InstallLocation from the uninstall registry keys."""
    try:
        import winreg  # noqa: WPS433  (Windows only)
    except ImportError:
        return

    subkeys = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for hive, path in subkeys:
        try:
            root = winreg.OpenKey(hive, path)
        except OSError:
            continue
        with root:
            try:
                count = winreg.QueryInfoKey(root)[0]
            except OSError:
                continue
            for index in range(count):
                try:
                    name = winreg.EnumKey(root, index)
                    with winreg.OpenKey(root, name) as key:
                        display = str(winreg.QueryValueEx(key, "DisplayName")[0])
                        if "oda file converter" not in display.lower():
                            continue
                        location = str(winreg.QueryValueEx(key, "InstallLocation")[0])
                except OSError:
                    continue
                if location:
                    candidate = os.path.join(location, _EXE_NAME)
                    if os.path.isfile(candidate):
                        yield candidate


def _unix_candidates():
    patterns = (
        "/usr/bin/ODAFileConverter",
        "/usr/local/bin/ODAFileConverter",
        "/opt/ODA/*/ODAFileConverter",
        "/opt/odafileconverter/ODAFileConverter",
        os.path.expanduser("~/Applications/ODAFileConverter*"),
        "/Applications/ODAFileConverter.app/Contents/MacOS/ODAFileConverter",
        "/Applications/ODAFileConverter*.app/Contents/MacOS/ODAFileConverter",
    )
    for pattern in patterns:
        if any(ch in pattern for ch in "*?"):
            yield from glob.glob(pattern)
        elif os.path.isfile(pattern):
            yield pattern


def _sort_key(path: str):
    """Sort newest-looking install last so `max()` picks it."""
    digits = []
    for chunk in os.path.basename(os.path.dirname(path)).replace("_", ".").split("."):
        digits.append(int(chunk) if chunk.isdigit() else 0)
    return digits


def find_converter(explicit: str = "") -> str:
    """Return a path to the ODA File Converter executable.

    `explicit` (from add-on preferences) wins when it points at a real file.

    Raises:
        ODANotFound: nothing usable found.
    """
    if explicit:
        candidate = os.path.expandvars(os.path.expanduser(explicit.strip().strip('"')))
        if os.path.isfile(candidate):
            return candidate
        raise ODANotFound(
            f"The path set in the add-on preferences does not exist:\n{candidate}"
        )

    on_path = shutil.which("ODAFileConverter")
    if on_path:
        return on_path

    if os.name == "nt":
        found = list(_windows_registry_candidates()) + list(_windows_candidates())
    else:
        found = list(_unix_candidates())

    found = [p for p in found if os.path.isfile(p)]
    if found:
        return max(found, key=_sort_key)

    raise ODANotFound(
        "ODA File Converter was not found.\n"
        f"Install it (free) from {_DOWNLOAD_URL}\n"
        "or set the path manually in the add-on preferences."
    )


def converter_is_available(explicit: str = "") -> bool:
    try:
        find_converter(explicit)
    except ODANotFound:
        return False
    return True


# --------------------------------------------------------------------------
# conversion
# --------------------------------------------------------------------------


def _popen_kwargs() -> dict:
    """Keep the converter's window off the user's screen."""
    kwargs: dict = {}
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = startupinfo
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        creationflags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        kwargs["creationflags"] = creationflags
    else:
        env = os.environ.copy()
        # The converter is a Qt app; this runs it without a display server.
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        kwargs["env"] = env
    return kwargs


def convert_to_dxf(
    source: str | os.PathLike,
    out_dir: str | os.PathLike,
    *,
    version: str = "ACAD2018",
    audit: bool = False,
    timeout: float = 300.0,
    executable: str = "",
) -> Path:
    """Convert one DWG file to DXF and return the path of the result.

    Args:
        source: the .dwg file to convert.
        out_dir: an existing directory to write the .dxf into.
        version: DXF flavour to emit, see :data:`OUTPUT_VERSIONS`.
        audit: let the converter audit and repair the source first.
        timeout: seconds to wait before giving up.
        executable: explicit converter path, empty to auto-detect.

    Raises:
        ODANotFound, ODAConversionFailed, FileNotFoundError
    """
    source = Path(source).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"No such file: {source}")
    if version not in OUTPUT_VERSIONS:
        version = "ACAD2018"

    exe = find_converter(executable)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # The converter only takes directories, so isolate the single input file in
    # a scratch directory.  This also keeps us from touching the user's folder
    # and from converting its other drawings.
    with tempfile.TemporaryDirectory(prefix="dwgimp_in_") as staging:
        staged = Path(staging) / source.name
        shutil.copy2(source, staged)

        args = [
            exe,
            str(staging),
            str(out_dir),
            version,
            "DXF",
            "0",           # do not recurse
            "1" if audit else "0",
            source.name,   # filter: this file only
        ]
        try:
            proc = subprocess.run(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                **_popen_kwargs(),
            )
        except subprocess.TimeoutExpired:
            raise ODAConversionFailed(
                f"ODA File Converter timed out after {timeout:.0f}s on {source.name}. "
                "Raise the timeout in the add-on preferences for very large drawings."
            ) from None
        except OSError as exc:
            raise ODAConversionFailed(f"Could not run {exe}: {exc}") from exc

        output = (proc.stdout or b"").decode("utf-8", "replace").strip()

    result = out_dir / (source.stem + ".dxf")
    if result.is_file() and result.stat().st_size > 0:
        return result

    # Some builds lowercase or otherwise mangle the stem; take any new .dxf.
    loose = sorted(out_dir.glob("*.dxf"), key=lambda p: p.stat().st_mtime)
    if loose:
        return loose[-1]

    detail = f"\nConverter said:\n{output}" if output else ""
    raise ODAConversionFailed(
        f"ODA File Converter produced no DXF for {source.name} "
        f"(exit code {proc.returncode}).{detail}\n"
        "If the drawing is newer than the converter supports, try a different "
        "output version in the import options, or enable Audit."
    )
