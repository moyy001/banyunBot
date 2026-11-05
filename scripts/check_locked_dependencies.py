"""Ensure CI exercises the production dependency versions used by Docker."""

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    checked = 0
    mismatches = []
    for line in (root / "requirements.lock").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, expected = line.strip().split("==", 1)
        try:
            installed = version(name)
        except PackageNotFoundError:
            installed = "missing"
        checked += 1
        if installed != expected:
            mismatches.append(f"{name}: expected={expected}, installed={installed}")
    if mismatches:
        raise SystemExit("\n".join(mismatches))
    print(f"PRODUCTION_DEPENDENCIES_LOCKED={checked}")


if __name__ == "__main__":
    main()
