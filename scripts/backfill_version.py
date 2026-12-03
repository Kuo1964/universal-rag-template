"""為已入庫的網頁 chunk 回填 product / version metadata（冪等）。

用法：.venv/bin/python scripts/backfill_version.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vector_store import get_chroma_collection, parse_docs_version  # noqa: E402

PAGE = 5000


def main() -> None:
    collection = get_chroma_collection()
    offset = updated = scanned = 0
    while True:
        batch = collection.get(where={"type": "web"}, limit=PAGE, offset=offset, include=["metadatas"])
        ids, metas = batch["ids"], batch["metadatas"]
        if not ids:
            break
        scanned += len(ids)
        upd_ids, upd_metas = [], []
        for cid, meta in zip(ids, metas):
            info = parse_docs_version(meta.get("url", ""))
            if info and (meta.get("version") != info["version"] or meta.get("product") != info["product"]):
                upd_ids.append(cid)
                upd_metas.append({**meta, **info})
        for i in range(0, len(upd_ids), 500):
            collection.update(ids=upd_ids[i : i + 500], metadatas=upd_metas[i : i + 500])
        updated += len(upd_ids)
        offset += len(ids)
    print(f"掃描 {scanned} 個網頁 chunk，回填 {updated} 個。")


if __name__ == "__main__":
    main()
