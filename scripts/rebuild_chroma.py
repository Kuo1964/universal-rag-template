"""從舊 Chroma 庫匯出已算好的向量，寫入乾淨的新庫（不重算向量）。

用法：.venv/bin/python scripts/rebuild_chroma.py <old_vector_db_dir> <bad_ids.pkl> [--batch 500]
新庫位置為 config.VECTOR_DB_DIR，進度存於 <vector_db>/.rebuild_offset，可續跑。
"""

from __future__ import annotations

import argparse
import pickle
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import chromadb  # noqa: E402

import config  # noqa: E402
from vector_store import get_chroma_collection  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("old_dir")
    ap.add_argument("bad_ids")
    ap.add_argument("--batch", type=int, default=500)
    args = ap.parse_args()

    bad = set(pickle.load(open(args.bad_ids, "rb")))

    old_sqlite = Path(args.old_dir) / "chroma.sqlite3"
    queue_db = sqlite3.connect(f"file:{old_sqlite}?mode=ro", uri=True)
    bad |= {r[0] for r in queue_db.execute("select id from embeddings_queue")}
    all_ids = [r[0] for r in queue_db.execute("select embedding_id from embeddings order by id") if r[0] not in bad]
    queue_db.close()

    config.VECTOR_DB_DIR.mkdir(parents=True, exist_ok=True)
    offset_file = config.VECTOR_DB_DIR / ".rebuild_offset"
    start = int(offset_file.read_text()) if offset_file.exists() else 0

    old_col = chromadb.PersistentClient(path=args.old_dir).get_collection(config.get_collection_name())
    new_col = get_chroma_collection()

    started = time.time()
    for pos in range(start, len(all_ids), args.batch):
        ids = all_ids[pos : pos + args.batch]
        got = old_col.get(ids=ids, include=["embeddings", "documents", "metadatas"])
        new_col.upsert(
            ids=got["ids"],
            embeddings=got["embeddings"],
            documents=got["documents"],
            metadatas=[m or None for m in got["metadatas"]],
        )
        offset_file.write_text(str(pos + len(ids)))
        if (pos // args.batch) % 10 == 0:
            print(f"  {pos + len(ids)}/{len(all_ids)}", flush=True)

    print(f"完成：{len(all_ids)} 筆，new count={new_col.count()}，耗時 {time.time() - started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
