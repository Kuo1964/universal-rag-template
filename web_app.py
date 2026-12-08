"""FlashSystem 專家系統 Web Portal（FastAPI）。

- 使用者先註冊，狀態為 pending，須由管理者核准後才能登入與提問。
- 登入後以 HttpOnly + SameSite=Strict cookie 維持 session，所有 POST 皆驗 CSRF token。
- /ask 走 rag_core.process_query（雙軌檢索 + 縮寫理解 + 版本過濾 + 防幻覺稽核）。
- 管理者可於 /admin 核准、停用使用者並調整每日額度。
- 預設只綁定 127.0.0.1。對外發布請放在帶 TLS 的反向代理後面。
"""

from __future__ import annotations

import html
import re
import time
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

import auth_store
import config
from profile_loader import load_active_profile
import rag_core
import vector_store

app = FastAPI(title="FlashSystem Expert Portal", version="2.0.0", docs_url=None, redoc_url=None, openapi_url=None)

COOKIE = "kb_session"
MAX_QUERY_LEN = 1000
VERSIONS = ["", "9.2.0", "9.1.3", "9.1.2", "9.1.1", "9.1.0", "8.7.0", "8.6.0", "8.5.0", "8.4.0"]
_ASK_WINDOW: Dict[int, list] = {}
ASK_PER_MINUTE = 6


@app.on_event("startup")
def _startup() -> None:
    auth_store.init_db()


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )
    return resp


# ---------- 共用 ----------
def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def current_user(request: Request) -> Optional[Dict[str, Any]]:
    return auth_store.get_session(request.cookies.get(COOKIE, ""))


def require_user(request: Request) -> Dict[str, Any]:
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="請先登入")
    return user


def require_admin(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    if user["role"] != auth_store.ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="需要管理者權限")
    return user


async def verify_csrf(request: Request, user: Dict[str, Any]) -> None:
    token = request.headers.get("x-csrf-token", "")
    if not token:
        form = await request.form()
        token = str(form.get("csrf", ""))
    if not auth_store.check_csrf(user, token):
        raise HTTPException(status_code=403, detail="CSRF 驗證失敗")


def page(title: str, body: str, user: Optional[Dict[str, Any]] = None) -> HTMLResponse:
    nav = ""
    if user:
        links = '<a href="/">提問</a>'
        if user["role"] == auth_store.ROLE_ADMIN:
            links += ' <a href="/admin">管理</a>'
        nav = (
            f'<nav>{links} <span class="sp"></span>{esc(user["username"])} '
            f'<form method="post" action="/logout" class="inline"><input type="hidden" name="csrf" value="__CSRF__">'
            f'<button class="link">登出</button></form></nav>'
        )
    doc = f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{esc(title)}</title>
<style>
:root{{--bg:#f7f8fa;--card:#fff;--text:#1f2328;--muted:#57606a;--line:#e5e7eb;--acc:#3b82d4}}
*{{box-sizing:border-box}}body{{font:15px/1.6 -apple-system,"Segoe UI",system-ui,sans-serif;background:var(--bg);color:var(--text);margin:0}}
main{{max-width:880px;margin:0 auto;padding:24px 16px}}nav{{display:flex;gap:16px;align-items:center;padding:10px 16px;background:var(--card);border-bottom:1px solid var(--line)}}
.sp{{flex:1}}a{{color:var(--acc)}}.card{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px;margin:12px 0}}
input,select,textarea,button{{font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:6px}}
input,textarea,select{{width:100%;margin:4px 0 12px}}button{{background:var(--acc);color:#fff;border:0;cursor:pointer}}
button.link{{background:none;color:var(--acc);padding:0}}form.inline{{display:inline}}table{{width:100%;border-collapse:collapse}}
td,th{{border-bottom:1px solid var(--line);padding:6px 4px;text-align:left;font-size:14px}}.err{{color:#b42318}}.ok{{color:#1a7f37}}.muted{{color:var(--muted);font-size:13px}}
pre{{white-space:pre-wrap;word-break:break-word}}.tag{{display:inline-block;background:#eef2f7;border-radius:4px;padding:1px 6px;margin:0 4px 4px 0;font-size:13px}}
</style></head><body>{nav}<main>{body}</main></body></html>"""
    return HTMLResponse(doc)


def with_csrf(resp: HTMLResponse, csrf: str) -> HTMLResponse:
    resp.body = resp.body.replace(b"__CSRF__", esc(csrf).encode())
    resp.headers["content-length"] = str(len(resp.body))
    return resp


def current_csrf(request: Request) -> str:
    """CSRF token 只在登入當下回傳一次；頁面以 cookie 內的 csrf 值比對（雙重提交）。"""
    return request.cookies.get("kb_csrf", "")


# ---------- 註冊 / 登入 ----------
@app.get("/register", response_class=HTMLResponse)
def register_form() -> HTMLResponse:
    return page("註冊", """<h1>註冊</h1><div class="card"><form method="post" action="/register">
<label>帳號（3-32 字元，英數與 _ . -）<input name="username" required maxlength="32" autocomplete="username"></label>
<label>Email（選填）<input name="email" type="email" maxlength="254" autocomplete="email"></label>
<label>密碼（至少 12 字元，含三種字元類型）<input name="password" type="password" required maxlength="128" autocomplete="new-password"></label>
<button>送出註冊</button></form><p class="muted">註冊後需等待管理者授權才能登入。已有帳號？<a href="/login">登入</a></p></div>""")


@app.post("/register", response_class=HTMLResponse)
def register_submit(username: str = Form(""), password: str = Form(""), email: str = Form("")) -> HTMLResponse:
    err = auth_store.register_user(username.strip(), password, email)
    if err:
        return page("註冊", f'<h1>註冊</h1><p class="err">{esc(err)}</p><p><a href="/register">返回</a></p>')
    return page("註冊完成", '<h1>已送出註冊</h1><p class="ok">請等待管理者授權，核准後即可登入。</p><p><a href="/login">前往登入</a></p>')


@app.get("/login", response_class=HTMLResponse)
def login_form() -> HTMLResponse:
    return page("登入", """<h1>FlashSystem 專家系統</h1><div class="card"><form method="post" action="/login">
<label>帳號<input name="username" required maxlength="32" autocomplete="username"></label>
<label>密碼<input name="password" type="password" required maxlength="128" autocomplete="current-password"></label>
<button>登入</button></form><p class="muted">還沒有帳號？<a href="/register">註冊</a>（需管理者授權）</p></div>""")


@app.post("/login")
def login_submit(username: str = Form(""), password: str = Form("")) -> Response:
    res = auth_store.authenticate(username.strip(), password)
    if not res["ok"]:
        return page("登入", f'<h1>登入</h1><p class="err">{esc(res["error"])}</p><p><a href="/login">返回</a></p>')
    target = "/password" if res["user"]["must_change_pw"] else "/"
    resp = RedirectResponse(target, status_code=303)
    common = dict(max_age=auth_store.SESSION_TTL_SECONDS, secure=_cookie_secure(), samesite="strict", path="/")
    resp.set_cookie(COOKIE, res["token"], httponly=True, **common)
    resp.set_cookie("kb_csrf", res["csrf"], httponly=False, **common)
    return resp


def _cookie_secure() -> bool:
    """本機 http 開發時不加 Secure；經 TLS 反向代理對外時，請設 COOKIE_SECURE=1。"""
    import os

    return os.getenv("COOKIE_SECURE", "0").strip() == "1"


@app.post("/logout")
async def logout(request: Request) -> Response:
    user = current_user(request)
    if user:
        await verify_csrf(request, user)
        auth_store.logout(request.cookies.get(COOKIE, ""))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE, path="/")
    resp.delete_cookie("kb_csrf", path="/")
    return resp


@app.get("/password", response_class=HTMLResponse)
def password_form(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    note = '<p class="err">首次登入請先修改密碼。</p>' if user["must_change_pw"] else ""
    return with_csrf(page("修改密碼", f"""<h1>修改密碼</h1>{note}<div class="card"><form method="post" action="/password">
<input type="hidden" name="csrf" value="__CSRF__">
<label>目前密碼<input name="old" type="password" required autocomplete="current-password"></label>
<label>新密碼<input name="new" type="password" required maxlength="128" autocomplete="new-password"></label>
<button>修改</button></form></div>""", user), current_csrf(request))


@app.post("/password")
async def password_submit(request: Request, old: str = Form(""), new: str = Form("")) -> Response:
    user = require_user(request)
    await verify_csrf(request, user)
    err = auth_store.change_password(user["id"], old, new)
    if err:
        return with_csrf(page("修改密碼", f'<h1>修改密碼</h1><p class="err">{esc(err)}</p><p><a href="/password">返回</a></p>', user), current_csrf(request))
    resp = RedirectResponse("/login", status_code=303)
    auth_store.logout(request.cookies.get(COOKIE, ""))
    resp.delete_cookie(COOKIE, path="/")
    resp.delete_cookie("kb_csrf", path="/")
    return resp


# ---------- 提問 ----------
@app.get("/", response_class=HTMLResponse)
def home(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if user["must_change_pw"]:
        return RedirectResponse("/password", status_code=303)
    profile = load_active_profile()
    options = "".join(f'<option value="{esc(v)}">{esc(v) if v else "不限版本"}</option>' for v in VERSIONS)
    body = f"""<h1>{esc(profile.get("product_name", "FlashSystem"))} 專家問答</h1>
<div class="card"><label>問題（可直接使用縮寫，例如 PBHA、DRAID、FCM）
<textarea id="q" rows="4" maxlength="{MAX_QUERY_LEN}" placeholder="例如：FlashSystem 5600 做 PBHA 時，如何確認 quorum 狀態？"></textarea></label>
<label>軟體版本（只過濾網頁文件；PDF 手冊不受影響）<select id="ver">{options}</select></label>
<button id="go">提問</button> <span id="st" class="muted"></span></div>
<div id="out"></div>
<p class="muted">答案只依據知識庫文件產生，並附來源。重要變更前請再對照 IBM 官方文件。</p>
<script>
const csrf=(document.cookie.split('; ').find(c=>c.startsWith('kb_csrf='))||'').split('=')[1]||'';
const esc=s=>String(s).replace(/[&<>"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
document.getElementById('go').onclick=async()=>{{
  const st=document.getElementById('st'),out=document.getElementById('out');
  st.textContent='查詢中…';out.innerHTML='';
  const r=await fetch('/api/ask',{{method:'POST',headers:{{'Content-Type':'application/json','X-CSRF-Token':csrf}},
    body:JSON.stringify({{query:document.getElementById('q').value,version:document.getElementById('ver').value}})}});
  const d=await r.json().catch(()=>({{}}));st.textContent='';
  if(!r.ok){{out.innerHTML='<p class="err">'+esc(d.detail||'發生錯誤')+'</p>';return;}}
  let h='';
  if(d.version_differs&&d.version_differs.length){{h+='<div class="card"><b>版本提醒</b><br>你沒有指定版本，以上依最新版本回答。版本 '+d.version_differs.map(esc).join('、')+' 的相關內容不同，若你的環境不是最新版，請在上方選擇版本後重新提問。</div>';}}
  if(d.abbreviations&&d.abbreviations.length){{h+='<div class="card"><b>縮寫理解</b><br>'+d.abbreviations.map(a=>'<span class="tag">'+esc(a.abbr)+' = '+esc(a.full)+'</span>').join('')+'</div>';}}
  h+='<div class="card"><pre>'+esc(d.answer)+'</pre></div>';
  if(d.audit&&d.audit.violations&&d.audit.violations.length){{h+='<div class="card"><b class="err">稽核提示</b><ul>'+d.audit.violations.map(v=>'<li>'+esc(v)+'</li>').join('')+'</ul></div>';}}
  if(d.sources&&d.sources.length){{h+='<div class="card"><b>參考來源</b><ul>'+d.sources.map(s=>'<li>'+esc(s.url||((s.source||'')+(s.page?' 第 '+s.page+' 頁':'')))+'</li>').join('')+'</ul></div>';}}
  out.innerHTML=h;
}};
</script>"""
    return with_csrf(page("專家問答", body, user), current_csrf(request))


def _rate_ok(user_id: int) -> bool:
    now = time.time()
    window = [t for t in _ASK_WINDOW.get(user_id, []) if now - t < 60]
    if len(window) >= ASK_PER_MINUTE:
        _ASK_WINDOW[user_id] = window
        return False
    window.append(now)
    _ASK_WINDOW[user_id] = window
    return True


@app.post("/api/ask")
async def api_ask(request: Request) -> JSONResponse:
    user = require_user(request)
    if user["must_change_pw"]:
        raise HTTPException(status_code=403, detail="請先修改密碼")
    await verify_csrf(request, user)
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="請求格式不正確")
    query = str(data.get("query", "")).strip()
    version = str(data.get("version", "")).strip()
    if not query or len(query) > MAX_QUERY_LEN:
        raise HTTPException(status_code=400, detail=f"問題長度需介於 1 到 {MAX_QUERY_LEN} 字元")
    if version not in VERSIONS or (version and not re.match(r"^\d+\.\d+\.\d+$", version)):
        raise HTTPException(status_code=400, detail="版本不正確")
    if not _rate_ok(user["id"]):
        raise HTTPException(status_code=429, detail="提問過於頻繁，請稍候再試")
    if not auth_store.consume_quota(user["id"]):
        raise HTTPException(status_code=429, detail="今日提問額度已用完，請聯絡管理者")
    try:
        result = rag_core.process_query(query_text=query, top_k=12, version=version)
    except Exception:
        config_logger().exception("ask failed")
        raise HTTPException(status_code=500, detail="服務暫時無法處理，請稍後再試")
    return JSONResponse(result)


def config_logger():
    import logging

    return logging.getLogger("portal")


# ---------- 管理 ----------
@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, admin: Dict[str, Any] = Depends(require_admin)) -> Response:
    rows = ""
    for u in auth_store.list_users():
        acts = ""
        for label, st in (("核准", "active"), ("停用", "disabled")):
            if u["role"] == auth_store.ROLE_ADMIN or u["status"] == st:
                continue
            acts += (f'<form method="post" action="/admin/status" class="inline"><input type="hidden" name="csrf" value="__CSRF__">'
                     f'<input type="hidden" name="user_id" value="{u["id"]}"><input type="hidden" name="status" value="{st}">'
                     f'<button class="link">{label}</button></form> ')
        quota = (f'<form method="post" action="/admin/quota" class="inline"><input type="hidden" name="csrf" value="__CSRF__">'
                 f'<input type="hidden" name="user_id" value="{u["id"]}">'
                 f'<input name="quota" value="{u["daily_quota"]}" style="width:70px;margin:0" inputmode="numeric"> <button class="link">設定</button></form>')
        rows += (f'<tr><td>{esc(u["username"])}</td><td>{esc(u["email"])}</td><td>{esc(u["role"])}</td><td>{esc(u["status"])}</td>'
                 f'<td>{u["used_today"]}/{quota}</td><td>{acts}</td></tr>')
    body = f"""<h1>使用者管理</h1><div class="card"><table><tr><th>帳號</th><th>Email</th><th>角色</th><th>狀態</th><th>今日用量 / 每日額度</th><th>操作</th></tr>{rows}</table></div>
<p class="muted">新註冊的使用者狀態為 pending，按「核准」後才能登入。</p>"""
    return with_csrf(page("使用者管理", body, admin), current_csrf(request))


@app.post("/admin/status")
async def admin_status(request: Request, user_id: int = Form(...), status: str = Form(...),
                       admin: Dict[str, Any] = Depends(require_admin)) -> Response:
    await verify_csrf(request, admin)
    err = auth_store.set_status(admin["username"], user_id, status)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/quota")
async def admin_quota(request: Request, user_id: int = Form(...), quota: int = Form(...),
                      admin: Dict[str, Any] = Depends(require_admin)) -> Response:
    await verify_csrf(request, admin)
    err = auth_store.set_quota(admin["username"], user_id, quota)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return RedirectResponse("/admin", status_code=303)


@app.get("/api/health")
def health_check() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/api/stats")
def kb_stats(admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    profile = load_active_profile()
    return {
        "product_id": profile.get("product_id"),
        "fts_stats": vector_store.get_fts_stats(),
        "vector_count": vector_store.get_chroma_collection().count(),
    }


if __name__ == "__main__":
    import uvicorn

    host = config.SERVER_HOST if config.SERVER_HOST in ("127.0.0.1", "localhost") else "127.0.0.1"
    uvicorn.run(app, host=host, port=config.PORTAL_PORT)
