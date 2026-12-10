"""Read the latest EF migration declared by the exact TaskService release checkout."""
import re
import sys
from pathlib import Path


def latest_migration(database_dir):
    versions = []
    for path in database_dir.glob("*.cs"):
        text = path.read_text(encoding="utf-8-sig")
        versions.extend(re.findall(r'(?m)^\s*\[Migration\("([^"]+)"\)\]', text))
    if (not versions or len(set(versions)) != len(versions)
            or any(not re.fullmatch(r"[0-9]{14}_[A-Za-z0-9_]+", version) for version in versions)):
        raise ValueError("Expected a nonempty set of unique TaskService migration IDs")
    return max(versions)


if __name__ == "__main__":
    print(latest_migration(Path(sys.argv[1])))
