"""
通用型多產品雙軌 RAG 引擎 - 雙軌向量與全文檢索模組 (ChromaDB + SQLite FTS5)
支援全量 PDF 目錄與網站擷取頁面雙軌索引，無任何特定產品或檔名硬編碼。
"""

from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import chromadb
from chromadb.config import Settings
import fitz  # PyMuPDF

import config
from embedding_adapter import UniversalEmbeddingFunction
from profile_loader import load_active_profile

_CHROMA_LOCK = threading.RLock()
_FTS_LOCK = threading.RLock()
_CHROMA_CLIENT: Optional[Any] = None
_CHROMA_COLLECTION: Optional[Any] = None
_ACTIVE_DB_KEY: Optional[str] = None


def reset_vector_store_cache() -> None:
    """重設 ChromaDB 單例連線快取（主要用於切換設定檔或隔離單元測試）"""
    global _CHROMA_CLIENT, _CHROMA_COLLECTION, _ACTIVE_DB_KEY
    with _CHROMA_LOCK:
        _CHROMA_CLIENT = None
        _CHROMA_COLLECTION = None
        _ACTIVE_DB_KEY = None


def get_chroma_collection(collection_name: Optional[str] = None) -> Any:
    """取得或建立 ChromaDB 集合（線程安全單例模式）"""
    global _CHROMA_CLIENT, _CHROMA_COLLECTION, _ACTIVE_DB_KEY
    target_collection = collection_name or config.get_collection_name()
    target_key = f"{config.VECTOR_DB_DIR}::{target_collection}"

    with _CHROMA_LOCK:
        if _CHROMA_COLLECTION is not None and _ACTIVE_DB_KEY == target_key:
            return _CHROMA_COLLECTION

        config.VECTOR_DB_DIR.mkdir(parents=True, exist_ok=True)
        _CHROMA_CLIENT = chromadb.PersistentClient(
            path=str(config.VECTOR_DB_DIR),
            settings=Settings(anonymized_telemetry=False, allow_reset=False),
        )
        embedding_fn = UniversalEmbeddingFunction()
        _CHROMA_COLLECTION = _CHROMA_CLIENT.get_or_create_collection(
            name=target_collection,
            embedding_function=embedding_fn,
            metadata={"hnsw:space": "cosine"},
        )
        _ACTIVE_DB_KEY = target_key
        return _CHROMA_COLLECTION


def add_chunks_to_db(chunks: List[Dict[str, Any]], collection_name: Optional[str] = None) -> int:
    """將切分後的文字 Chunk 批次寫入 ChromaDB 向量知識庫"""
    if not chunks:
        return 0

    collection = get_chroma_collection(collection_name=collection_name)
    ids: List[str] = []
    documents: List[str] = []
    metadatas: List[Dict[str, Any]] = []

    for chunk in chunks:
        cid = str(chunk.get("id") or chunk.get("chunk_id") or uuid.uuid4())
        text = str(chunk.get("content") or chunk.get("text") or "").strip()
        meta = dict(chunk.get("metadata") or {})
        if not text:
            continue
        ids.append(cid)
        documents.append(text)
        metadatas.append(meta)

    if not ids:
        return 0

    # 分批寫入以避免單次超過 ChromaDB batch 上限
    batch_size = 200
    for start in range(0, len(ids), batch_size):
        end = start + batch_size
        collection.upsert(
            ids=ids[start:end],
            documents=documents[start:end],
            metadatas=metadatas[start:end],
        )
    return len(ids)


def delete_source_from_db(source_name: str, collection_name: Optional[str] = None) -> None:
    """依來源名稱安全移除 ChromaDB 與 FTS5 中的舊資料"""
    collection = get_chroma_collection(collection_name=collection_name)
    collection.delete(where={"source": source_name})

    db_path = get_fts_db_path()
    if db_path.exists():
        with _FTS_LOCK:
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("DELETE FROM fts_documents WHERE source = ?", (source_name,))
                conn.execute("DELETE FROM indexed_sources WHERE source_key = ?", (source_name,))
                conn.commit()
            finally:
                conn.close()


def is_pure_toc_chunk(text: str) -> bool:
    """過濾純目錄點線導覽或無實質技術內容之連結清單"""
    if not text:
        return False
    text_lower = text.lower()
    if "abbreviations and acronyms" in text_lower or ("glossary" in text_lower and "filter on titles" in text_lower):
        return True

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 3:
        return False
    link_lines = [line for line in lines if line.startswith("- [") or line.startswith("* [")]
    dot_lines = [line for line in lines if "...." in line or "····" in line or "   . " in line]
    return (len(link_lines) / len(lines)) >= 0.45 or (len(dot_lines) / len(lines)) >= 0.35


_DOCS_URL_RE = re.compile(r"/docs/en/([^/?]+)/([^/?]+)")


def parse_docs_version(url: str) -> Dict[str, str]:
    """從 IBM Documentation 網址解析產品與版本，例如 .../sanvolumecontroller/9.2.0?topic=... """
    m = _DOCS_URL_RE.search(url or "")
    return {"product": m.group(1), "version": m.group(2)} if m else {}


def normalize_docs_url(url: str) -> str:
    """
    將 IBM Documentation 網址規範化（移除版本號），
    例如 https://www.ibm.com/docs/en/flashsystem-5x00/9.2.0?topic=summary-node-canister-indicators
    轉換為 https://www.ibm.com/docs/en/flashsystem-5x00?topic=summary-node-canister-indicators
    """
    if not url:
        return ""
    return re.sub(r"(/docs/en/[^/?]+)/[^/?]+", r"\1", url)


def parse_version_tuple(v: str) -> tuple[int, ...]:
    """將版本字串轉換為可比較的數字元組，例如 '9.2.0' -> (9, 2, 0), '9.1.3' -> (9, 1, 3)"""
    if not v:
        return (0,)
    parts = []
    for p in re.findall(r"\d+", str(v)):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def _norm_for_compare(text: str) -> str:
    """比對跨版本內容是否實質不同：忽略標題列、連結網址、產品代碼與版本號、空白與大小寫"""
    body = text.split("\n", 1)[-1]  # 第一行是含版本名的頁面標題，不算內容差異
    body = re.sub(r"\]\([^)]*\)", "]", body)
    body = re.sub(r"\b[A-Z]{2,}[A-Z0-9]*_\d+\.\d+\.\d+\w*\b", "", body)
    body = re.sub(r"\b\d+\.\d+\.\d+(\.\w+)?\b", "", body)
    return re.sub(r"\s+", " ", body).strip().lower()


def deduplicate_web_by_normalized_url(
    items: List[Dict[str, Any]],
    target_version: str = "",
) -> List[Dict[str, Any]]:
    """
    針對網頁文件依規範化 URL (去掉版本號) 進行跨版本折疊去重。
    若未指定版本，預設保留最新版本 (如 9.2.0 > 9.1.3 > 8.7.0)，
    並在 metadata['other_versions'] 記錄該主題涵蓋的其他版本。
    若指定版本，則保留符合該版本之項目。
    """
    non_web_items: List[Dict[str, Any]] = []
    web_groups: Dict[str, List[Dict[str, Any]]] = {}

    for item in items:
        meta = item.get("metadata", {})
        if meta.get("type") != "web" or not meta.get("url"):
            non_web_items.append(item)
            continue

        norm_url = normalize_docs_url(meta.get("url", ""))
        if norm_url not in web_groups:
            web_groups[norm_url] = []
        web_groups[norm_url].append(item)

    folded_web_items: List[Dict[str, Any]] = []
    for norm_url, group in web_groups.items():
        if not group:
            continue

        all_versions = set()
        for g in group:
            v = g.get("metadata", {}).get("version")
            if v:
                all_versions.add(str(v))

        if target_version:
            matching = [g for g in group if str(g.get("metadata", {}).get("version")) == target_version]
            candidates = matching if matching else group
        else:
            candidates = group

        def _rep_sort_key(x: Dict[str, Any]) -> tuple:
            m = x.get("metadata", {})
            v_tuple = parse_version_tuple(str(m.get("version", "")))
            score = float(x.get("similarity_score", 0.0))
            content_len = len(str(x.get("content", "")))
            return (v_tuple, score, content_len)

        sorted_candidates = sorted(candidates, key=_rep_sort_key, reverse=True)
        rep = dict(sorted_candidates[0])
        rep_meta = dict(rep.get("metadata", {}))

        max_score = max(float(g.get("similarity_score", 0.0)) for g in group)
        rep["similarity_score"] = round(max_score, 4)

        # 只在「內容與代表版本相同」的版本之間，換用較長的全文（避免短 chunk 截斷）。
        # 不可跨到內容不同的版本，否則會把舊版內容當成最新版回答。
        rep_key = _norm_for_compare(str(rep.get("content", "")))
        same_body = [g.get("content", "") for g in group if rep_key and rep_key in _norm_for_compare(str(g.get("content", "")))]
        longest_content = max(same_body, key=len) if same_body else ""
        if len(longest_content) > len(rep.get("content", "")):
            rep["content"] = longest_content

        rep_version = str(rep_meta.get("version", ""))
        rep_norm = _norm_for_compare(str(rep.get("content", "")))
        differing = sorted(
            {
                str(g.get("metadata", {}).get("version"))
                for g in group
                if g.get("metadata", {}).get("version")
                and str(g.get("metadata", {}).get("version")) != rep_version
                and _norm_for_compare(str(g.get("content", ""))) != rep_norm
            },
            key=parse_version_tuple,
            reverse=True,
        )
        if differing and not target_version:
            rep_meta["differing_versions"] = differing
        other_versions = sorted(
            [v for v in all_versions if v != rep_version],
            key=parse_version_tuple,
            reverse=True,
        )
        if other_versions:
            rep_meta["other_versions"] = other_versions
        rep["metadata"] = rep_meta
        folded_web_items.append(rep)

    return non_web_items + folded_web_items


def get_fts_db_path() -> Path:
    """取得目前 SQLite FTS5 資料庫路徑"""
    config.RAW_DATA_DIR.mkdir(parents=True, exist_ok=True)
    return config.RAW_DATA_DIR / "knowledge_fts.sqlite3"


def _ensure_fts_schema(conn: sqlite3.Connection) -> None:
    """確保 FTS5 虛擬表與來源追蹤表存在"""
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS fts_documents
        USING fts5(doc_type UNINDEXED, source, page UNINDEXED, url UNINDEXED, content, tokenize='unicode61')
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS indexed_sources (
            source_key TEXT PRIMARY KEY,
            doc_type TEXT,
            signature TEXT
        )
        """
    )


def build_fts_index(force: bool = False) -> str:
    """自動掃描 raw_data/pdfs/*.pdf 下所有 PDF 並建立/增量更新 SQLite FTS5 索引"""
    db_path = get_fts_db_path()
    config.RAW_PDF_DIR.mkdir(parents=True, exist_ok=True)
    pdf_files = sorted(config.RAW_PDF_DIR.glob("*.pdf"))

    with _FTS_LOCK:
        conn = sqlite3.connect(str(db_path))
        try:
            _ensure_fts_schema(conn)
            cursor = conn.cursor()
            cursor.execute("SELECT source_key, signature FROM indexed_sources WHERE doc_type = 'pdf'")
            existing = dict(cursor.fetchall())

            for pdf_path in pdf_files:
                src_name = pdf_path.name
                try:
                    stat = pdf_path.stat()
                    signature = f"{stat.st_size}:{int(stat.st_mtime)}"
                except OSError:
                    continue

                if not force and existing.get(src_name) == signature:
                    continue

                cursor.execute("DELETE FROM fts_documents WHERE doc_type = 'pdf' AND source = ?", (src_name,))
                rows_to_insert: List[tuple[str, str, int, str, str]] = []
                try:
                    with fitz.open(pdf_path) as doc:
                        for page_idx in range(len(doc)):
                            try:
                                text = doc[page_idx].get_text("text") or ""
                                clean = text.strip()
                                if len(clean) >= 40 and not is_pure_toc_chunk(clean):
                                    rows_to_insert.append(("pdf", src_name, page_idx + 1, "", clean))
                            except Exception:
                                continue
                except Exception as doc_err:
                    print(f"[警告] 解析 PDF 納入 FTS5 失敗 ({src_name}): {doc_err}")
                    continue

                if rows_to_insert:
                    cursor.executemany(
                        "INSERT INTO fts_documents (doc_type, source, page, url, content) VALUES (?, ?, ?, ?, ?)",
                        rows_to_insert,
                    )
                cursor.execute(
                    "INSERT OR REPLACE INTO indexed_sources (source_key, doc_type, signature) VALUES (?, 'pdf', ?)",
                    (src_name, signature),
                )
                conn.commit()
        finally:
            conn.close()
    return str(db_path)


def index_web_chunks_to_fts(url: str, source_name: str, text: str) -> None:
    """將網站擷取下來的頁面全文寫入 SQLite FTS5，實現網頁精確關鍵字檢索"""
    clean_text = (text or "").strip()
    if not clean_text:
        return

    db_path = get_fts_db_path()
    with _FTS_LOCK:
        conn = sqlite3.connect(str(db_path))
        try:
            _ensure_fts_schema(conn)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM fts_documents WHERE doc_type = 'web' AND url = ?", (url,))
            cursor.execute(
                "INSERT INTO fts_documents (doc_type, source, page, url, content) VALUES (?, ?, ?, ?, ?)",
                ("web", source_name, 1, url, clean_text),
            )
            cursor.execute(
                "INSERT OR REPLACE INTO indexed_sources (source_key, doc_type, signature) VALUES (?, 'web', ?)",
                (url, str(len(clean_text))),
            )
            conn.commit()
        finally:
            conn.close()


def _extract_fts_tokens(query_text: str, expanded_terms: Optional[List[str]] = None) -> List[str]:
    """萃取安全的 FTS5 檢索關鍵詞（支援中英文詞彙與連字號拆解）"""
    raw_terms = [query_text] + (expanded_terms or [])
    tokens: List[str] = []
    seen = set()

    for term in raw_terms:
        # 擷取英數複合詞與連續中文字詞
        for match in re.findall(r"[A-Za-z0-9][A-Za-z0-9\.\-_]*|[\u4e00-\u9fff]{2,}", str(term)):
            cleaned = match.lower().strip(".-_")
            if len(cleaned) < 2:
                continue
            if cleaned not in seen:
                seen.add(cleaned)
                tokens.append(cleaned)
            if "-" in cleaned:
                for sub in cleaned.split("-"):
                    if len(sub) >= 2 and sub not in seen:
                        seen.add(sub)
                        tokens.append(sub)
    return tokens


def _format_fts_or_query(tokens: List[str], limit: int = 14) -> str:
    """安全組裝 FTS5 MATCH OR 查詢語法"""
    safe_terms: List[str] = []
    for tok in tokens[:limit]:
        cleaned = tok.replace('"', "").strip()
        if cleaned:
            safe_terms.append(f'"{cleaned}"')
    return " OR ".join(safe_terms)


_ABBR_CACHE: Dict[str, Any] = {}


def _load_abbreviations(profile: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """載入 profiles/<product_id>_abbreviations.json（由 scripts/build_abbreviations.py 產生）"""
    import json
    from pathlib import Path

    product_id = str(profile.get("product_id", ""))
    if product_id in _ABBR_CACHE:
        return _ABBR_CACHE[product_id]
    path = Path(__file__).resolve().parent / "profiles" / f"{product_id}_abbreviations.json"
    table: Dict[str, Dict[str, str]] = {}
    if path.is_file():
        try:
            table = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            table = {}
    _ABBR_CACHE[product_id] = table
    return table


def detect_abbreviations(query_text: str, profile: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """找出提問中出現的縮寫（整詞、不分大小寫），回傳 [{abbr, full, source}]"""
    import re

    active_profile = profile or load_active_profile()
    table = _load_abbreviations(active_profile)
    found: List[Dict[str, str]] = []
    seen: set = set()
    for tok in re.findall(r"[A-Za-z][A-Za-z0-9/\-]{1,14}", query_text):
        key = tok.lower()
        entry = table.get(key)
        if entry and key not in seen:
            seen.add(key)
            found.append({"abbr": entry.get("abbr", tok), "full": entry.get("full", ""), "source": entry.get("source", "")})
    return found


def expand_query_with_profile(query_text: str, profile: Optional[Dict[str, Any]] = None) -> List[str]:
    """依據目前啟用的 Product Profile 同義詞表與縮寫表進行查詢擴展"""
    active_profile = profile or load_active_profile()
    synonyms: Dict[str, List[str]] = active_profile.get("synonyms") or {}
    q_lower = query_text.lower()
    expanded: List[str] = []

    for key, values in synonyms.items():
        key_lower = str(key).lower()
        val_list = [str(v) for v in (values or [])]
        matched = key_lower in q_lower or any(v.lower() in q_lower for v in val_list)
        if matched:
            if key_lower not in expanded:
                expanded.append(key_lower)
            for v in val_list:
                if v not in expanded:
                    expanded.append(v)
    for item in detect_abbreviations(query_text, active_profile):
        if item["full"] and item["full"] not in expanded:
            expanded.append(item["full"])
    # 中文提問時，嵌入模型與 FTS 對中文語意都偏弱；把問題中的英文技術詞（產品、指令、元件名）
    # 抽出補進擴展詞，讓兩軌都能以英文文件的字彙命中。
    if re.search(r"[\u4e00-\u9fff]", query_text):
        english = " ".join(re.findall(r"[A-Za-z][A-Za-z0-9\-_]*(?:\s+[A-Za-z][A-Za-z0-9\-_]*)*", query_text))
        if english and english.lower() not in (e.lower() for e in expanded):
            expanded.append(english)
    return expanded


def search_fts_bm25(
    query_text: str,
    expanded_terms: Optional[List[str]] = None,
    top_k: int = 15,
    version: str = "",
    doc_type: str = "",
) -> List[Dict[str, Any]]:
    """執行 SQLite FTS5 BM25 精確檢索（涵蓋所有已索引 PDF 與網頁）"""
    db_path = build_fts_index()
    tokens = _extract_fts_tokens(query_text, expanded_terms)
    fts_expr = _format_fts_or_query(tokens)
    if not fts_expr:
        return []

    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT doc_type, source, page, url, content, bm25(fts_documents) AS rank_score
            FROM fts_documents
            WHERE fts_documents MATCH ?
              AND (? = '' OR doc_type != 'web' OR url LIKE ?)
              AND (? = '' OR doc_type = ?)
            ORDER BY rank_score
            LIMIT ?
            """,
            (fts_expr, version, f"%/{version}?%", doc_type, doc_type, top_k * 2),
        )
        rows = cursor.fetchall()
        conn.close()
    except Exception as exc:
        print(f"[警告] FTS5 檢索發生異常: {exc}")
        return []

    results: List[Dict[str, Any]] = []
    for doc_type, source, page, url, content, rank_score in rows:
        # bm25() 分數越負代表越相關，轉換為 0~1 之間的正向分數
        norm_score = 1.0 / (1.0 + max(0.0, 10.0 + float(rank_score or 0.0)) * 0.1)
        snippet = content[:1800] if len(content) > 1800 else content
        meta: Dict[str, Any] = {
            "source": source,
            "page": int(page or 1),
            "type": doc_type,
        }
        if url:
            meta["url"] = url
            meta.update(parse_docs_version(url))
        results.append(
            {
                "content": snippet,
                "metadata": meta,
                "similarity_score": round(min(0.99, max(0.35, norm_score)), 4),
                "channel": "fts5",
            }
        )
    return results[:top_k]


def query_kb(
    query_text: str,
    top_k: int = 10,
    collection_name: Optional[str] = None,
    version: str = "",
) -> List[Dict[str, Any]]:
    """
    執行雙軌混合檢索（ChromaDB 語意向量 + SQLite FTS5 BM25 精確匹配），
    自動融合當前 Profile 的同義詞擴展並回傳去重排序後的技術內容。
    """
    if not query_text or not query_text.strip():
        return []

    profile = load_active_profile()
    expanded_terms = expand_query_with_profile(query_text, profile=profile)
    enhanced_query = f"{query_text} {' '.join(expanded_terms)}".strip()

    # 軌道 1：ChromaDB 語意檢索。多取候選，讓網頁來源不被大量 PDF 擠出；
    # 指定版本時只用 version 過濾（type=web 過濾在本庫實測要 13 秒）。
    # 擴大候選池以確保足夠多的不同主題與 PDF 頁面能進入去重融合階段
    n_chroma = max(top_k * 8, 80)
    n_fts = max(top_k * 4, 40)

    vector_results: List[Dict[str, Any]] = []
    try:
        collection = get_chroma_collection(collection_name=collection_name)
        total_count = collection.count()
        if total_count > 0:
            query_args: Dict[str, Any] = {
                "query_texts": [enhanced_query],
                "n_results": min(n_chroma, total_count),
                "include": ["documents", "metadatas", "distances"],
            }
            if version:
                query_args["where"] = {"version": version}
            raw_res = collection.query(**query_args)
            docs = (raw_res.get("documents") or [[]])[0]
            metas = (raw_res.get("metadatas") or [[]])[0]
            dists = (raw_res.get("distances") or [[]])[0]

            for doc, meta, dist in zip(docs, metas, dists):
                if is_pure_toc_chunk(doc):
                    continue
                score = max(0.0, min(1.0, 1.0 - float(dist)))
                vector_results.append(
                    {
                        "content": doc,
                        "metadata": meta or {},
                        "similarity_score": round(score, 4),
                        "channel": "vector",
                    }
                )
            if version:
                # 版本過濾排除了 PDF，另外不過濾取一組 PDF 候選補回
                pdf_res = collection.query(
                    query_texts=[enhanced_query],
                    n_results=min(n_chroma, total_count),
                    include=["documents", "metadatas", "distances"],
                )
                for doc, meta, dist in zip(
                    (pdf_res.get("documents") or [[]])[0],
                    (pdf_res.get("metadatas") or [[]])[0],
                    (pdf_res.get("distances") or [[]])[0],
                ):
                    if (meta or {}).get("type") != "pdf" or is_pure_toc_chunk(doc):
                        continue
                    vector_results.append(
                        {
                            "content": doc,
                            "metadata": meta or {},
                            "similarity_score": round(max(0.0, min(1.0, 1.0 - float(dist))), 4),
                            "channel": "vector",
                        }
                    )
    except Exception as exc:
        print(f"[警告] ChromaDB 向量檢索失敗: {exc}")

    # 軌道 2：SQLite FTS5 BM25 精確關鍵字檢索（一般 + 網頁專屬）
    fts_results = search_fts_bm25(query_text, expanded_terms=expanded_terms, top_k=n_fts, version=version)
    fts_results += search_fts_bm25(
        query_text, expanded_terms=expanded_terms, top_k=n_fts, version=version, doc_type="web"
    )

    # 雙軌結果融合與精確去重（保留完整度更高的內文）
    merged: Dict[str, Dict[str, Any]] = {}
    for item in vector_results + fts_results:
        meta = item.get("metadata", {})
        src = str(meta.get("source", ""))
        page = str(meta.get("page", 1))
        url = str(meta.get("url", ""))
        prefix = item.get("content", "")[:120].strip()
        dedup_key = f"{src}::{page}::{url}::{prefix}"

        if dedup_key not in merged:
            merged[dedup_key] = dict(item)
        else:
            # 雙軌同時命中時提升綜合信心分數
            existing = merged[dedup_key]
            existing["similarity_score"] = round(
                min(1.0, max(existing["similarity_score"], item["similarity_score"]) + 0.12),
                4,
            )
            existing["channel"] = "hybrid"
            # 若後進項目內容更完整（如 FTS5 完整段落），更新為較長內文
            if len(item.get("content", "")) > len(existing.get("content", "")):
                existing["content"] = item["content"]

    # 機型優先：提問中的機型（如 5600）若與 PDF 檔名吻合加較多分；
    # 網頁只有系列層級（flashsystem-5x00），同系列加較少分。
    models = {m.lower() for m in re.findall(r"(?<![0-9])([579][0-9]00)(?![0-9])", query_text)}
    if models:
        series = {f"flashsystem-{m[0]}x00" for m in models}
        for item in merged.values():
            meta = item.get("metadata", {})
            src = str(meta.get("source", "")).lower()
            if meta.get("type") == "pdf" and any(f"fs{m}" in src for m in models):
                item["similarity_score"] = round(item["similarity_score"] + 0.3, 4)
            elif meta.get("type") == "web" and str(meta.get("product", "")).lower() in series:
                item["similarity_score"] = round(item["similarity_score"] + 0.1, 4)

    # 規範化 URL 跨版本折疊去重（同主題只留最新版本，並標記其他適用版本）
    deduped = deduplicate_web_by_normalized_url(list(merged.values()), target_version=version)

    ranked = sorted(deduped, key=lambda x: x.get("similarity_score", 0.0), reverse=True)

    # 保留名額：網頁來源至少佔 top_k 的一半（若有足夠網頁候選），其餘依分數
    web_quota = min(top_k // 2, len([r for r in ranked if r.get("metadata", {}).get("type") == "web"]))
    web_items = [r for r in ranked if r.get("metadata", {}).get("type") == "web"][:web_quota]
    chosen_ids = {id(r) for r in web_items}
    rest = [r for r in ranked if id(r) not in chosen_ids][: top_k - len(web_items)]
    return sorted(web_items + rest, key=lambda x: x.get("similarity_score", 0.0), reverse=True)


def get_fts_stats() -> Dict[str, int]:
    """回傳目前 FTS5 資料庫已索引之 PDF 與網頁統計數量"""
    db_path = get_fts_db_path()
    if not db_path.exists():
        return {"pdf_files": 0, "web_pages": 0, "total_fts_rows": 0}

    conn = sqlite3.connect(str(db_path))
    try:
        _ensure_fts_schema(conn)
        pdf_cnt = conn.execute("SELECT COUNT(*) FROM indexed_sources WHERE doc_type = 'pdf'").fetchone()[0]
        web_cnt = conn.execute("SELECT COUNT(*) FROM indexed_sources WHERE doc_type = 'web'").fetchone()[0]
        row_cnt = conn.execute("SELECT COUNT(*) FROM fts_documents").fetchone()[0]
        return {
            "pdf_files": int(pdf_cnt),
            "web_pages": int(web_cnt),
            "total_fts_rows": int(row_cnt),
        }
    finally:
        conn.close()
