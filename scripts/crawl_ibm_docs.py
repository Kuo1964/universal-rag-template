"""IBM Documentation 批次爬取：以產品首頁的目錄連結為範圍，禮貌並行抓取後寫入雙軌索引。

用法：.venv/bin/python scripts/crawl_ibm_docs.py <product> <version> [--workers 6] [--limit N]
      .venv/bin/python scripts/crawl_ibm_docs.py --sitemap <sitemap_url> [...]
例：.venv/bin/python scripts/crawl_ibm_docs.py sanvolumecontroller 9.2.0
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

import config  # noqa: E402
from parser import create_text_chunks, extract_clean_page_content  # noqa: E402
from vector_store import add_chunks_to_db, index_web_chunks_to_fts, parse_docs_version  # noqa: E402

USER_AGENT = "universal-rag-template/1.0 (personal RAG indexing; respects robots.txt)"
DOCS_ROOT = "https://www.ibm.com/docs/en/"
BLOCKED_MARK = "cannot be displayed"
STATE_FILE = config.RAW_DATA_DIR / "ibm_docs_crawl_state.json"
SKIP_PREFIXES = ("supported_languages", "accessibility", "dummy_landing_page_id")
STOP_FLAG = config.RAW_DATA_DIR / "STOP"
BATCH_PAGES = 100
MAX_PAGE_CHUNKS = 150


def load_done() -> Dict[str, dict]:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_done(done: Dict[str, dict]) -> None:
    STATE_FILE.write_text(json.dumps(done, ensure_ascii=False), encoding="utf-8")


def list_topic_paths(client: httpx.Client, product: str, version: str) -> List[str]:
    home = f"{DOCS_ROOT}{product}/{version}"
    resp = client.get(home)
    resp.raise_for_status()
    if BLOCKED_MARK in resp.text[:6000]:
        raise RuntimeError("首頁被阻擋，停止。")
    paths = sorted(set(re.findall(r'href="([A-Z0-9_.]+/[^"]*\.html)"', resp.text)))
    return [p for p in paths if not p.split("/", 1)[1].startswith(SKIP_PREFIXES)]


def list_sitemap_urls(client: httpx.Client, sitemap_url: str) -> List[str]:
    resp = client.get(sitemap_url)
    resp.raise_for_status()
    urls = re.findall(r"<loc>([^<]+)</loc>", resp.text)
    return [u for u in urls if u.startswith(DOCS_ROOT) and "?topic=" in u]


def fetch_one(client: httpx.Client, path: str) -> Tuple[str, Optional[str], Optional[str]]:
    for attempt in range(3):
        try:
            resp = client.get(path if path.startswith("http") else DOCS_ROOT + path)
        except httpx.HTTPError as exc:
            err = str(exc)
        else:
            if resp.status_code == 200 and BLOCKED_MARK not in resp.text[:6000]:
                return path, str(resp.url), resp.text
            err = f"HTTP {resp.status_code}"
        time.sleep(2 * (attempt + 1))
    return path, None, err


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("product", nargs="?")
    ap.add_argument("version", nargs="?")
    ap.add_argument("--sitemap", action="append", default=[])
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    done = load_done()
    client = httpx.Client(
        timeout=60.0,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
        limits=httpx.Limits(max_connections=args.workers),
    )
    if args.sitemap:
        paths = sorted({u for sm in args.sitemap for u in list_sitemap_urls(client, sm)})
        label = ",".join(args.sitemap)
    else:
        paths = list_topic_paths(client, args.product, args.version)
        label = f"{args.product} {args.version}"
    done_urls = {v["url"] for v in done.values() if v.get("url")}
    todo = [p for p in paths if p not in done and p not in done_urls]
    if args.limit:
        todo = todo[: args.limit]
    print(f"{label}: 目錄 {len(paths)} 頁，待抓 {len(todo)} 頁", flush=True)

    seen_hashes = {v["hash"] for v in done.values() if v.get("hash")}
    ok = skipped = failed = 0
    started = time.time()
    pending: List[dict] = []

    def flush() -> None:
        if not pending:
            return
        add_chunks_to_db([c for item in pending for c in item["chunks"]])
        for item in pending:
            index_web_chunks_to_fts(url=item["url"], source_name=item["source"], text=item["text"])
            done[item["path"]] = {"hash": item["hash"], "url": item["url"], "chunks": len(item["chunks"])}
        save_done(done)
        pending.clear()

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(fetch_one, client, p) for p in todo]
        for n, fut in enumerate(as_completed(futures), 1):
            path, final_url, html = fut.result()
            if html is None:
                failed += 1
                print(f"  [失敗] {path}: {final_url or ''}", flush=True)
                continue
            text, _ = extract_clean_page_content(html)
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if len(text) < 80 or digest in seen_hashes:
                skipped += 1
                done[path] = {"hash": None, "url": final_url}
            else:
                seen_hashes.add(digest)
                source = f"web_{hashlib.md5(final_url.encode('utf-8')).hexdigest()[:12]}"
                chunks = create_text_chunks(
                    text,
                    source_name=source,
                    page_num=1,
                    doc_type="web",
                    extra_metadata={"url": final_url, "parent_url": final_url, **parse_docs_version(final_url)},
                )
                chunks = chunks[:MAX_PAGE_CHUNKS]
                pending.append(
                    {"path": path, "url": final_url, "source": source, "text": text, "hash": digest, "chunks": chunks}
                )
                ok += 1
            if len(pending) >= BATCH_PAGES:
                flush()
                rate = n / (time.time() - started)
                print(f"  {n}/{len(todo)} 入庫 {ok} 略過 {skipped} 失敗 {failed} ({rate:.2f} 頁/秒)", flush=True)
                if STOP_FLAG.exists():
                    print("偵測到 STOP 旗標，安全結束。", flush=True)
                    for f in futures:
                        f.cancel()
                    break

    flush()
    save_done(done)
    print(f"完成：入庫 {ok}，略過 {skipped}，失敗 {failed}，耗時 {time.time() - started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
