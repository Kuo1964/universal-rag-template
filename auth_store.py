"""使用者註冊、管理者授權與 session 管理（SQLite）。

安全設計：
- 密碼以 PBKDF2-HMAC-SHA256 雜湊（隨機 salt、迭代次數 600,000），以 hmac.compare_digest 比對。
- session 與 CSRF token 由 secrets.token_urlsafe 產生，資料庫只存 SHA-256 雜湊。
- 登入失敗限速：同帳號於視窗內失敗過多即暫時鎖定。
- 註冊後狀態為 pending，須由管理者核准才能提問。
- 每位使用者每日提問上限。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "raw_data" / "auth.sqlite3"

PBKDF2_ITERATIONS = 600_000
SESSION_TTL_SECONDS = 8 * 3600
MAX_FAILED_LOGINS = 5
LOCKOUT_SECONDS = 15 * 60
DEFAULT_DAILY_QUOTA = 50
MIN_PASSWORD_LEN = 12

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{3,32}$")
STATUS_PENDING, STATUS_ACTIVE, STATUS_DISABLED = "pending", "active", "disabled"
ROLE_USER, ROLE_ADMIN = "user", "admin"


def _db_path() -> Path:
    return DB_PATH


@contextmanager
def _conn() -> Iterator[sqlite3.Connection]:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()
    try:
        path.chmod(0o600)
    except OSError:
        pass


def init_db() -> None:
    with _conn() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                email TEXT NOT NULL DEFAULT '',
                pw_salt BLOB NOT NULL,
                pw_hash BLOB NOT NULL,
                pw_iter INTEGER NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                status TEXT NOT NULL DEFAULT 'pending',
                must_change_pw INTEGER NOT NULL DEFAULT 0,
                daily_quota INTEGER NOT NULL DEFAULT 50,
                failed_logins INTEGER NOT NULL DEFAULT 0,
                locked_until REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                approved_by TEXT,
                approved_at REAL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                csrf_hash TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                expires_at REAL NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS usage (
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(user_id, day)
            );
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT ''
            );
            """
        )


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _hash_password(password: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def validate_password(password: str) -> Optional[str]:
    """回傳錯誤訊息；合格回傳 None。"""
    if len(password) < MIN_PASSWORD_LEN:
        return f"密碼至少 {MIN_PASSWORD_LEN} 個字元"
    if len(password) > 128:
        return "密碼過長"
    classes = sum(bool(re.search(p, password)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    if classes < 3:
        return "密碼需包含大寫、小寫、數字、符號中至少三種"
    return None


def _audit(con: sqlite3.Connection, actor: str, action: str, target: str = "") -> None:
    con.execute("INSERT INTO audit_log(ts, actor, action, target) VALUES (?,?,?,?)", (time.time(), actor, action, target))


def register_user(username: str, password: str, email: str = "") -> Optional[str]:
    """註冊新使用者（狀態 pending）。成功回傳 None，失敗回傳錯誤訊息。"""
    if not USERNAME_RE.match(username or ""):
        return "帳號需為 3-32 字元，僅限英數與 _ . -"
    err = validate_password(password or "")
    if err:
        return err
    email = (email or "").strip()[:254]
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return "Email 格式不正確"
    salt = secrets.token_bytes(16)
    try:
        with _conn() as con:
            con.execute(
                "INSERT INTO users(username,email,pw_salt,pw_hash,pw_iter,role,status,daily_quota,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (username, email, salt, _hash_password(password, salt), PBKDF2_ITERATIONS,
                 ROLE_USER, STATUS_PENDING, DEFAULT_DAILY_QUOTA, time.time()),
            )
            _audit(con, username, "register")
    except sqlite3.IntegrityError:
        return "此帳號已被使用"
    return None


def create_admin(username: str, password: str, must_change_pw: bool = True) -> None:
    """建立（或重設）管理者。僅供命令列腳本呼叫。"""
    err = validate_password(password)
    if err:
        raise ValueError(err)
    salt = secrets.token_bytes(16)
    with _conn() as con:
        row = con.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        h = _hash_password(password, salt)
        if row:
            con.execute(
                "UPDATE users SET pw_salt=?, pw_hash=?, pw_iter=?, role=?, status=?, must_change_pw=?, "
                "failed_logins=0, locked_until=0 WHERE id=?",
                (salt, h, PBKDF2_ITERATIONS, ROLE_ADMIN, STATUS_ACTIVE, int(must_change_pw), row["id"]),
            )
            con.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
        else:
            con.execute(
                "INSERT INTO users(username,pw_salt,pw_hash,pw_iter,role,status,must_change_pw,daily_quota,"
                "created_at,approved_by,approved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (username, salt, h, PBKDF2_ITERATIONS, ROLE_ADMIN, STATUS_ACTIVE, int(must_change_pw),
                 100000, time.time(), "bootstrap", time.time()),
            )
        _audit(con, "bootstrap", "create_admin", username)


def authenticate(username: str, password: str) -> Dict[str, Any]:
    """驗證帳密。回傳 {ok, error, token, csrf, user}。錯誤訊息一律通用，避免帳號列舉。"""
    generic = {"ok": False, "error": "帳號或密碼錯誤，或帳號尚未啟用"}
    with _conn() as con:
        row = con.execute("SELECT * FROM users WHERE username=?", (username or "",)).fetchone()
        if row is None:
            # 仍做一次雜湊，降低以時間差列舉帳號的可能
            _hash_password(password or "", b"\x00" * 16)
            return generic
        now = time.time()
        if row["locked_until"] > now:
            return {"ok": False, "error": "嘗試次數過多，請稍後再試"}
        good = hmac.compare_digest(_hash_password(password or "", row["pw_salt"], row["pw_iter"]), row["pw_hash"])
        if not good:
            failed = row["failed_logins"] + 1
            locked = now + LOCKOUT_SECONDS if failed >= MAX_FAILED_LOGINS else 0
            con.execute("UPDATE users SET failed_logins=?, locked_until=? WHERE id=?",
                        (0 if locked else failed, locked, row["id"]))
            _audit(con, row["username"], "login_failed")
            return generic
        if row["status"] != STATUS_ACTIVE:
            return {"ok": False, "error": "帳號尚未獲得管理者授權，或已被停用"}
        con.execute("UPDATE users SET failed_logins=0, locked_until=0 WHERE id=?", (row["id"],))
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        con.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        con.execute("INSERT INTO sessions(token_hash,csrf_hash,user_id,expires_at) VALUES (?,?,?,?)",
                    (_sha(token), _sha(csrf), row["id"], now + SESSION_TTL_SECONDS))
        _audit(con, row["username"], "login")
        return {"ok": True, "token": token, "csrf": csrf, "user": _public(row)}


def _public(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": row["id"], "username": row["username"], "email": row["email"], "role": row["role"],
        "status": row["status"], "must_change_pw": bool(row["must_change_pw"]), "daily_quota": row["daily_quota"],
    }


def get_session(token: str) -> Optional[Dict[str, Any]]:
    """依 cookie token 取得使用者；過期或帳號非 active 則回傳 None。"""
    if not token:
        return None
    with _conn() as con:
        row = con.execute(
            "SELECT u.*, s.csrf_hash AS csrf_hash, s.expires_at AS exp FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash=?", (_sha(token),)
        ).fetchone()
        if row is None or row["exp"] < time.time() or row["status"] != STATUS_ACTIVE:
            return None
        user = _public(row)
        user["csrf_hash"] = row["csrf_hash"]
        return user


def check_csrf(user: Dict[str, Any], csrf_token: str) -> bool:
    return bool(csrf_token) and hmac.compare_digest(_sha(csrf_token), user.get("csrf_hash", ""))


def logout(token: str) -> None:
    with _conn() as con:
        con.execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))


def change_password(user_id: int, old_password: str, new_password: str) -> Optional[str]:
    err = validate_password(new_password)
    if err:
        return err
    with _conn() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None or not hmac.compare_digest(
            _hash_password(old_password or "", row["pw_salt"], row["pw_iter"]), row["pw_hash"]
        ):
            return "目前密碼不正確"
        if hmac.compare_digest(_hash_password(new_password, row["pw_salt"], row["pw_iter"]), row["pw_hash"]):
            return "新密碼不可與舊密碼相同"
        salt = secrets.token_bytes(16)
        con.execute("UPDATE users SET pw_salt=?, pw_hash=?, pw_iter=?, must_change_pw=0 WHERE id=?",
                    (salt, _hash_password(new_password, salt), PBKDF2_ITERATIONS, user_id))
        _audit(con, row["username"], "change_password")
    return None


def list_users() -> List[Dict[str, Any]]:
    with _conn() as con:
        rows = con.execute("SELECT * FROM users ORDER BY status='pending' DESC, created_at DESC").fetchall()
        today = time.strftime("%Y-%m-%d")
        used = {r["user_id"]: r["count"] for r in con.execute("SELECT user_id,count FROM usage WHERE day=?", (today,))}
        out = []
        for r in rows:
            d = _public(r)
            d["created_at"] = r["created_at"]
            d["approved_by"] = r["approved_by"] or ""
            d["used_today"] = used.get(r["id"], 0)
            out.append(d)
        return out


def set_status(admin_name: str, user_id: int, status: str) -> Optional[str]:
    if status not in (STATUS_ACTIVE, STATUS_DISABLED, STATUS_PENDING):
        return "狀態不正確"
    with _conn() as con:
        row = con.execute("SELECT username, role FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            return "找不到使用者"
        if row["role"] == ROLE_ADMIN and status != STATUS_ACTIVE:
            return "不可停用管理者"
        con.execute("UPDATE users SET status=?, approved_by=?, approved_at=? WHERE id=?",
                    (status, admin_name, time.time(), user_id))
        if status != STATUS_ACTIVE:
            con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        _audit(con, admin_name, f"set_status:{status}", row["username"])
    return None


def set_quota(admin_name: str, user_id: int, quota: int) -> Optional[str]:
    if not 0 <= quota <= 10000:
        return "額度需介於 0 到 10000"
    with _conn() as con:
        row = con.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            return "找不到使用者"
        con.execute("UPDATE users SET daily_quota=? WHERE id=?", (quota, user_id))
        _audit(con, admin_name, f"set_quota:{quota}", row["username"])
    return None


def consume_quota(user_id: int) -> bool:
    """扣一次當日額度；超過上限回傳 False。"""
    today = time.strftime("%Y-%m-%d")
    with _conn() as con:
        quota = con.execute("SELECT daily_quota FROM users WHERE id=?", (user_id,)).fetchone()
        if quota is None:
            return False
        row = con.execute("SELECT count FROM usage WHERE user_id=? AND day=?", (user_id, today)).fetchone()
        used = row["count"] if row else 0
        if used >= quota["daily_quota"]:
            return False
        con.execute(
            "INSERT INTO usage(user_id,day,count) VALUES (?,?,1) "
            "ON CONFLICT(user_id,day) DO UPDATE SET count=count+1", (user_id, today)
        )
    return True
