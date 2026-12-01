import hashlib
from pathlib import Path


def content_hash(skill_dir: Path) -> str:
    """sha256 over every file under the skill directory, framed by relative path and length.

    Paths with a dot-prefixed component (.DS_Store, .git) are ignored so the hash does not move
    with editor or OS litter.
    """
    root = Path(skill_dir)
    h = hashlib.sha256()
    files = sorted(p for p in root.rglob("*")
                   if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts))
    for p in files:
        data = p.read_bytes()
        h.update(f"{p.relative_to(root).as_posix()}\0{len(data)}\0".encode() + data)
    return "sha256:" + h.hexdigest()
