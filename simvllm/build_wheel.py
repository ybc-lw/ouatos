"""Dependency-free, reproducible pure Python wheel builder (also a PEP 517 backend)."""
import base64
import csv
import hashlib
import io
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
VERSION = "1.4.0"
NAME = f"simvllm-{VERSION}"
DIST = f"{NAME}.dist-info"
FILENAME = f"{NAME}-py3-none-any.whl"


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    destination = Path(wheel_directory)
    destination.mkdir(parents=True, exist_ok=True)
    files = {p.relative_to(ROOT / "src").as_posix(): p.read_bytes()
             for p in (ROOT / "src").rglob("*.py")}
    files[f"{DIST}/METADATA"] = (
        "Metadata-Version: 2.4\nName: simvllm\nVersion: " + VERSION
        + "\nSummary: Lightweight CPU-oriented inference engine following the vLLM usage pattern"
        + "\nRequires-Python: >=3.10\nLicense-Expression: MIT"
        + "\nRequires-Dist: accelerate\nRequires-Dist: bitsandbytes"
        + "\nDescription-Content-Type: text/markdown\n\n"
        + (ROOT / "README.md").read_text(encoding="utf-8")
    ).encode()
    files[f"{DIST}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: simvllm\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files[f"{DIST}/entry_points.txt"] = b"[console_scripts]\nvllm = simvllm.cli:main\nsimvllm = simvllm.cli:main\n"
    files[f"{DIST}/top_level.txt"] = b"simvllm\nvllm\n"
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for path, data in sorted(files.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        writer.writerow((path, f"sha256={digest}", len(data)))
    writer.writerow((f"{DIST}/RECORD", "", ""))
    files[f"{DIST}/RECORD"] = record.getvalue().encode()
    with NamedTemporaryFile(dir=destination, prefix=".simvllm-", suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
            for path, data in sorted(files.items()):
                info = ZipInfo(path, (2027, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
        temporary.chmod(0o644)
        temporary.replace(destination / FILENAME)
    finally:
        temporary.unlink(missing_ok=True)
    return FILENAME


if __name__ == "__main__":
    target = ROOT.parent / "assets" / "resources"
    print(target / build_wheel(target))
