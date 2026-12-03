"""從已入庫內容萃取「縮寫 -> 全名」表，輸出 JSON。只使用知識庫內容，不編造。

來源 1：IBM Docs Glossary 頁（詞條格式「Full Name (ABBR)」後接 ':   ' 定義）。
來源 2：全庫內文中的「Full Name (ABBR)」定義句，同一縮寫至少出現 MIN_DOCS 頁、
        且全名的字首字母與縮寫相符，才採用（降低誤抓）。
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FTS_DB = ROOT / "raw_data" / "knowledge_fts.sqlite3"
OUT = ROOT / "profiles" / "flashsystem_abbreviations.json"
TERM_RE = re.compile(r"^(?P<full>[^:\n][^\n]*?)\s+\((?P<abbr>[A-Za-z][A-Za-z0-9/\-\. ]{1,14})\)\s*$")
INLINE_RE = re.compile(r"\b((?:[A-Za-z][A-Za-z\-]+\s+){1,6}[A-Za-z][A-Za-z\-]+)\s+\(([A-Z][A-Za-z0-9]{1,9})\)")
MIN_DOCS = 3
STOP = {"the", "a", "an", "of", "and", "for", "to", "in", "on", "with"}


def trim_to_abbr(full: str, abbr: str) -> str:
    """取全名最後 N 個詞（N=縮寫字母數，可含虛詞），且字首須逐一吻合；否則回傳空字串。"""
    a = re.sub(r"[^a-z]", "", abbr.lower())
    words = full.split()
    if len(a) < 2 or len(words) < 1:
        return ""
    for n in range(1, min(len(words), len(a) + 2) + 1):
        cand = words[-n:]
        if cand[0].lower() in STOP:
            continue
        parts = [p for w in cand for p in w.split("-") if p and p.lower() not in STOP]
        if len(parts) == len(a) and all(p[0].lower() == ch for p, ch in zip(parts, a)):
            return " ".join(cand)
    # 例外：縮寫首碼直接是某詞的前綴（如 NVM Express -> NVMe）
    for n in range(1, 4):
        if n > len(words):
            break
        cand = words[-n:]
        joined = "".join(w[:len(a)] for w in cand).lower()
        if joined.startswith(a[:3]) and "".join(w[0] for w in cand).lower() != a and len(cand[0]) >= 3 and a.startswith(cand[0][:3].lower()):
            return " ".join(cand)
    return ""


def initials_match(full: str, abbr: str) -> bool:
    """全名的字首字母（可略過虛詞）需能對上縮寫的大寫字母序列。"""
    words = [w for w in re.split(r"[\s\-]+", full) if w]
    letters = [w[0].lower() for w in words if w.lower() not in STOP]
    a = re.sub(r"[^a-z]", "", abbr.lower())
    if not a or len(a) < 2:
        return False
    # 縮寫字母需為全名字首的子序列，且至少涵蓋 2/3
    it = iter(letters)
    ok = all(ch in it for ch in a)
    return ok and len(a) >= max(2, int(len(letters) * 0.6))


def main() -> int:
    con = sqlite3.connect(f"file:{FTS_DB}?mode=ro", uri=True)
    rows = con.execute(
        "select url, content from fts_documents where doc_type='web' and url like '%topic=g-glossary%' "
        "order by url desc"
    ).fetchall()
    con.close()
    if not rows:
        print("找不到 Glossary 頁面", file=sys.stderr)
        return 1

    table: dict[str, dict[str, str]] = {}
    for url, content in rows:
        lines = content.splitlines()
        for i, line in enumerate(lines):
            m = TERM_RE.match(line.strip())
            if not m or i + 1 >= len(lines) or not lines[i + 1].startswith(":   "):
                continue
            abbr = m.group("abbr").strip()
            full = m.group("full").strip()
            definition = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", lines[i + 1][4:]).strip()
            key = abbr.lower()
            if key not in table:
                table[key] = {"abbr": abbr, "full": full, "definition": definition[:300], "source": url}

    # 來源 2：全庫內文（網頁 9.2.0 為主，加上 PDF）
    con = sqlite3.connect(f"file:{FTS_DB}?mode=ro", uri=True)
    counts: dict[tuple[str, str], int] = {}
    first_src: dict[tuple[str, str], str] = {}
    cur = con.execute(
        "select coalesce(url, source||' p.'||page), content from fts_documents "
        "where content like '%(%)%' and (doc_type='pdf' or url like '%/9.2.0?%')"
    )
    for src, content in cur:
        seen: set[tuple[str, str]] = set()
        for m in INLINE_RE.finditer(content):
            full, abbr = m.group(1).strip(), m.group(2)
            full = trim_to_abbr(" ".join(full.split()), abbr)
            if not full:
                continue
            key = (abbr.lower(), full.lower())
            if key in seen:
                continue
            seen.add(key)
            counts[key] = counts.get(key, 0) + 1
            first_src.setdefault(key, src)
    con.close()
    best: dict[str, tuple[int, str]] = {}
    for (abbr_l, full_l), n in counts.items():
        if n >= MIN_DOCS and n > best.get(abbr_l, (0, ""))[0]:
            best[abbr_l] = (n, full_l)
    added = 0
    for abbr_l, (n, full_l) in best.items():
        if abbr_l in table:
            continue
        key = (abbr_l, full_l)
        table[abbr_l] = {"abbr": abbr_l.upper(), "full": full_l, "definition": "", "source": first_src[key], "docs": str(n)}
        added += 1
    print(f"內文萃取新增 {added} 條（至少 {MIN_DOCS} 頁，字首相符）")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(table, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    print(f"頁面 {len(rows)}，萃取縮寫 {len(table)} 條 -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
