"""列出这个项目相对原项目改了哪些文件，对比和合入时用。

    python scripts/compare_with_original.py <原项目的目录>            # 列出修改、新增、删除的文件
    python scripts/compare_with_original.py <原项目的目录> --merge     # 只列合入时要拷回去的文件

比较的是文件内容。不比较 .git、.venv、data、缓存和 egg-info；--merge 另外不列本机的
.env 和 integrations/mcp.json，这两个文件每个机器各有一份。
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "data", "__pycache__", ".pytest_cache"}
# 每台机器各有一份，不随代码合入。
LOCAL_ONLY = {".env", "integrations/mcp.json"}


def tree(root: Path) -> dict[str, Path]:
    found = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in relative.parts):
            continue
        found[relative.as_posix()] = path
    return found


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("original", help="原项目的目录")
    parser.add_argument("--merge", action="store_true", help="只列合入时要拷回去的文件")
    args = parser.parse_args()
    original = Path(args.original).expanduser().resolve()
    if not (original / "pyproject.toml").is_file():
        print(f"{original} 里没有 pyproject.toml，不像 LinKeeMem 的项目目录", file=sys.stderr)
        return 2
    before, after = tree(original), tree(HERE)
    added = sorted(set(after) - set(before))
    changed = sorted(name for name in set(before) & set(after) if digest(before[name]) != digest(after[name]))
    removed = sorted(set(before) - set(after))
    if args.merge:
        carry = sorted(name for name in [*changed, *added] if name not in LOCAL_ONLY)
        print(f"合入时拷回原项目的文件，共 {len(carry)} 个：")
        for name in carry:
            print("  ", name)
        return 0
    print(f"修改（{len(changed)}）：")
    for name in changed:
        print("  ", name)
    print(f"新增（{len(added)}）：")
    for name in added:
        print("  ", name)
    print(f"删除（{len(removed)}）：")
    for name in removed:
        print("  ", name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
