"""Fetch the pinned Linux FFmpeg fixture tool into a private staging directory."""
import hashlib
from io import BytesIO
from pathlib import Path
import platform
import shutil
import sys
from urllib.request import urlopen
from zipfile import ZipFile

WHEELS = {
    "x86_64": ("a0/2d/43c8522a2038e9d0e7dbdf3a61195ecc31ca576fb1527a528c877e87d973",
               "c7e46fcec401dd990405049d2e2f475e2b397779df2519b544b8aab515195282"),
    "aarch64": ("33/e7/1925bfbc563c39c1d2e82501d8372734a5c725e53ac3b31b4c2d081e895b",
                "1d47bebd83d2c5fc770720d211855f208af8a596c82d17730aa51e815cdee6dc"),
}


def main():
    arch = platform.machine()
    path, expected = WHEELS[arch]
    url = f"https://files.pythonhosted.org/packages/{path}/imageio_ffmpeg-0.6.0-py3-none-manylinux2014_{arch}.whl"
    with urlopen(url, timeout=30) as stream:
        data = stream.read(32 * 1024**2 + 1)
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("unexpected fixture wheel checksum")
    target = Path(sys.argv[1])
    with ZipFile(BytesIO(data)) as archive:
        name, = [n for n in archive.namelist() if n.startswith("imageio_ffmpeg/binaries/ffmpeg-linux")]
        with archive.open(name) as src, target.open("xb") as out:
            shutil.copyfileobj(src, out)
    target.chmod(0o700)


if __name__ == "__main__":
    main()
