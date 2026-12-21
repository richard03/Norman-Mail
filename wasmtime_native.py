"""Install and verify the patched C library for the pinned wasmtime-py bindings."""

import hashlib
import importlib.metadata
import io
import os
import platform
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

BINDINGS = "51.0.0"
VERSION = "51.0.2"
RELEASE_URL = f"https://github.com/bytecodealliance/wasmtime/releases/download/v{VERSION}/"

# Archive hashes from the upstream release. Library hashes pin the corresponding
# full C API binaries and let subsequent builds verify offline.
TARGETS = {
    ("darwin", "aarch64"): (
        "aarch64-macos", "74f4af5c75168c6ddd10003459519e2bbb5dcb783fc51c25faa400d0a83e899c",
        "9f9aec98b3ed710ee8bbecf8e1d67b33af2e9a490f45cf88d511d52200bf1de2",
    ),
    ("darwin", "x86_64"): (
        "x86_64-macos", "ba02b2f71a1ab8029f1ab9b1004afb8c09474390a293812f73f832a020790049",
        "255834753f17ffcee89d349055dce2cfc61453d1898c1d7f9711a7ad4fd6edff",
    ),
    ("win32", "x86_64"): (
        "x86_64-windows", "347b94aa34323358debd03a4cdba15e04a8daeb6db0073d1d11d8e3545e21962",
        "f0d4c631faa5cd74820e2f4874cec3cae34b62a5f4db172953f94482a722b2a7",
    ),
}


def _target():
    machine = platform.machine().lower()
    machine = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    target = TARGETS.get((sys.platform, machine))
    if target is None:
        raise ValueError(f"No verified Wasmtime library for {sys.platform}/{machine}")
    package = importlib.metadata.distribution("wasmtime")
    if package.version != BINDINGS:
        raise ValueError(f"Expected wasmtime-py {BINDINGS}, found {package.version}")
    native_name = "wasmtime.dll" if sys.platform == "win32" else "libwasmtime.dylib"
    path = package.locate_file(f"wasmtime/{sys.platform}-{machine}/_{native_name}")
    return path, native_name, target


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def verify():
    path, _, (_, _, native_hash) = _target()
    if not path.is_file() or _sha(path.read_bytes()) != native_hash:
        raise ValueError(f"Wasmtime {VERSION} is required. Run python wasmtime_native.py.")
    return path


def install():
    path, native_name, (platform_name, archive_hash, native_hash) = _target()
    if path.is_file() and _sha(path.read_bytes()) == native_hash:
        return
    stem = f"wasmtime-v{VERSION}-{platform_name}-c-api"
    windows = sys.platform == "win32"
    filename = stem + (".zip" if windows else ".tar.xz")
    with urllib.request.urlopen(RELEASE_URL + filename, timeout=30) as response:
        payload = response.read(64 * 1024 * 1024 + 1)
    if _sha(payload) != archive_hash:
        raise ValueError(f"Wasmtime download checksum mismatch: {filename}")
    member = f"{stem}/lib/{native_name}"
    if windows:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            native = archive.read(member)
    else:
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:xz") as archive:
            with archive.extractfile(member) as stream:
                native = stream.read()
    if _sha(native) != native_hash:
        raise ValueError(f"Wasmtime library checksum mismatch: {native_name}")

    fd, name = tempfile.mkstemp(prefix="wasmtime-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(native)
        os.chmod(name, 0o755)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


if __name__ == "__main__":
    install()
    verify()
    print(f"Verified Wasmtime {VERSION}")
