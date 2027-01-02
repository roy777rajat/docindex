"""Build build/dispatcher.zip and build/review.zip: each handler plus the shared modules it needs (boto3 comes with the Lambda runtime).

Usage: python scripts/package_dispatcher.py [dispatcher|review]   -> prints the zip path and its SHA-256 prefix (used in the S3 key).
"""
import hashlib
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "handler.py": ROOT / "workers" / "sqs-dispatcher" / "handler.py",
    "cleandocs_shared/__init__.py": ROOT / "shared" / "cleandocs_shared" / "__init__.py",
    "cleandocs_shared/gate.py": ROOT / "shared" / "cleandocs_shared" / "gate.py",
    "cleandocs_shared/utils.py": ROOT / "shared" / "cleandocs_shared" / "utils.py",
}
REVIEW_FILES = {
    "handler.py": ROOT / "workers" / "review" / "handler.py",
    "mail.py": ROOT / "workers" / "review" / "mail.py",
    **{f"cleandocs_shared/{m}.py": ROOT / "shared" / "cleandocs_shared" / f"{m}.py" for m in ("__init__", "gate", "review", "utils")},
}


def build(out_dir: Path | None = None, name: str = "dispatcher") -> Path:
    out = (out_dir or ROOT / "build")
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{name}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for arc, src in (REVIEW_FILES if name == "review" else FILES).items():
            info = zipfile.ZipInfo(arc, date_time=(2020, 1, 1, 0, 0, 0))  # fixed timestamp: same code -> same hash
            info.external_attr = 0o644 << 16
            z.writestr(info, src.read_bytes())
    return path


if __name__ == "__main__":
    p = build(name=sys.argv[1] if len(sys.argv) > 1 else "dispatcher")
    print(p)
    print(hashlib.sha256(p.read_bytes()).hexdigest()[:12])
    sys.exit(0)
