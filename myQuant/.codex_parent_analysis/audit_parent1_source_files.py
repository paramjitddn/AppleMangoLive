from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook


BASE_DIR = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase")
PARENT_DIR = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\Parent1")
OUT = Path(__file__).resolve().parent / "parent1_count_drift"
OUT.mkdir(parents=True, exist_ok=True)


def key_from_name(value: str) -> str:
    prefix = re.split(r"-DataFile-", Path(value).name, flags=re.I)[0]
    return re.sub(r"\s+", "", prefix).lower()


def source_path_from_workbook(path: Path) -> str | None:
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        for (value,) in wb["Logs"].iter_rows(min_col=1, max_col=1, values_only=True):
            if isinstance(value, str) and "Loading simulation data from:" in value:
                match = re.search(r"Loading simulation data from:\s*(.*?)\s*\(format:", value)
                return match.group(1) if match else None
    finally:
        wb.close()
    return None


def digest(path_str: str | None):
    if not path_str:
        return None, None, False
    path = Path(path_str)
    if not path.exists():
        return None, None, False
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest(), path.stat().st_size, True


base_books = {key_from_name(p.name): p for p in BASE_DIR.glob("ft-*.xlsx")}
parent_books = {key_from_name(p.name): p for p in PARENT_DIR.glob("ft-*.xlsx")}
rows = []
for key in sorted(set(base_books) | set(parent_books)):
    base_source = source_path_from_workbook(base_books[key]) if key in base_books else None
    parent_source = source_path_from_workbook(parent_books[key]) if key in parent_books else None
    base_hash, base_size, base_exists = digest(base_source)
    parent_hash, parent_size, parent_exists = digest(parent_source)
    rows.append({
        "key": key,
        "base_workbook": str(base_books.get(key, "")),
        "parent_workbook": str(parent_books.get(key, "")),
        "base_source": base_source,
        "parent_source": parent_source,
        "same_source_path": bool(base_source and parent_source and Path(base_source) == Path(parent_source)),
        "base_exists": base_exists,
        "parent_exists": parent_exists,
        "base_size": base_size,
        "parent_size": parent_size,
        "base_sha256": base_hash,
        "parent_sha256": parent_hash,
        "same_content": bool(base_hash and parent_hash and base_hash == parent_hash),
    })

df = pd.DataFrame(rows)
df.to_csv(OUT / "source_file_comparison.csv", index=False)
shared = df[df.base_workbook.ne("") & df.parent_workbook.ne("")]
print({
    "shared": len(shared),
    "same_path": int(shared.same_source_path.sum()),
    "same_content": int(shared.same_content.sum()),
    "different_content": int((~shared.same_content).sum()),
    "missing_base_source": int((~shared.base_exists).sum()),
    "missing_parent_source": int((~shared.parent_exists).sum()),
})
print("\nDIFFERENT CONTENT")
print(shared[~shared.same_content][["key", "base_source", "parent_source", "base_size", "parent_size"]].to_string(index=False))
print("\nSAME CONTENT, DIFFERENT PATH")
print(shared[shared.same_content & ~shared.same_source_path][["key", "base_source", "parent_source"]].head(20).to_string(index=False))
