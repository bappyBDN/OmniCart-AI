"""Create a secrets-free Space upload ZIP from an explicit file allowlist."""
import argparse
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "embedding_service/hf_space/app.py": "app.py",
    "embedding_service/hf_space/requirements.txt": "requirements.txt",
    "embedding_service/hf_space/README.md": "README.md",
    "embedding_service/__init__.py": "embedding_service/__init__.py",
    "embedding_service/config.py": "embedding_service/config.py",
    "embedding_service/runtime.py": "embedding_service/runtime.py",
}


def package(destination):
    # Exclusive creation prevents accidentally overwriting another file.
    with ZipFile(destination, "x", compression=ZIP_DEFLATED) as archive:
        for source, target in FILES.items():
            archive.write(ROOT / source, target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    package(args.output)
    print(f"Created {args.output} with {len(FILES)} deployment files")
