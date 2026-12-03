"""認證、授權、縮寫理解與 Web Portal 權限的單元測試（使用暫存資料庫，不碰正式資料）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import auth_store
import vector_store

GOOD_PW = "Str0ng-Passw0rd!"


class AuthStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(auth_store, "DB_PATH", Path(self.tmp.name) / "auth.sqlite3")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        auth_store.init_db()

    def test_register_requires_approval(self) -> None:
        self.assertIsNone(auth_store.register_user("alice", GOOD_PW))
        res = auth_store.authenticate("alice", GOOD_PW)
        self.assertFalse(res["ok"])
        alice = [u for u in auth_store.list_users() if u["username"] == "alice"][0]
        self.assertEqual(alice["status"], "pending")
        auth_store.create_admin("John", GOOD_PW, must_change_pw=False)
        self.assertIsNone(auth_store.set_status("John", alice["id"], "active"))
        self.assertTrue(auth_store.authenticate("alice", GOOD_PW)["ok"])

    def test_weak_password_and_bad_username_rejected(self) -> None:
        self.assertIsNotNone(auth_store.register_user("bob", "short"))
        self.assertIsNotNone(auth_store.register_user("bob", "alllowercaseletters"))
        self.assertIsNotNone(auth_store.register_user("b", GOOD_PW))
        self.assertIsNotNone(auth_store.register_user("bad name!", GOOD_PW))

    def test_duplicate_username_case_insensitive(self) -> None:
        self.assertIsNone(auth_store.register_user("carol", GOOD_PW))
        self.assertIsNotNone(auth_store.register_user("CAROL", GOOD_PW))

    def test_password_not_stored_in_plaintext(self) -> None:
        auth_store.register_user("dave", GOOD_PW)
        raw = Path(auth_store.DB_PATH).read_bytes()
        self.assertNotIn(GOOD_PW.encode(), raw)

    def test_lockout_after_repeated_failures(self) -> None:
        auth_store.create_admin("John", GOOD_PW, must_change_pw=False)
        for _ in range(auth_store.MAX_FAILED_LOGINS):
            auth_store.authenticate("John", "wrong-password-X1!")
        res = auth_store.authenticate("John", GOOD_PW)
        self.assertFalse(res["ok"])

    def test_generic_error_for_unknown_user(self) -> None:
        a = auth_store.authenticate("nobody", GOOD_PW)["error"]
        auth_store.register_user("erin", GOOD_PW)
        b = auth_store.authenticate("erin", "wrong-password-X1!")["error"]
        self.assertEqual(a, b)

    def test_session_csrf_and_disable_revokes(self) -> None:
        auth_store.create_admin("John", GOOD_PW, must_change_pw=False)
        auth_store.register_user("frank", GOOD_PW)
        fid = [u for u in auth_store.list_users() if u["username"] == "frank"][0]["id"]
        auth_store.set_status("John", fid, "active")
        res = auth_store.authenticate("frank", GOOD_PW)
        user = auth_store.get_session(res["token"])
        self.assertIsNotNone(user)
        self.assertTrue(auth_store.check_csrf(user, res["csrf"]))
        self.assertFalse(auth_store.check_csrf(user, "forged"))
        auth_store.set_status("John", fid, "disabled")
        self.assertIsNone(auth_store.get_session(res["token"]))

    def test_admin_cannot_be_disabled(self) -> None:
        auth_store.create_admin("John", GOOD_PW, must_change_pw=False)
        jid = [u for u in auth_store.list_users() if u["username"] == "John"][0]["id"]
        self.assertIsNotNone(auth_store.set_status("John", jid, "disabled"))

    def test_must_change_password_flow(self) -> None:
        auth_store.create_admin("John", GOOD_PW, must_change_pw=True)
        res = auth_store.authenticate("John", GOOD_PW)
        self.assertTrue(res["user"]["must_change_pw"])
        self.assertIsNotNone(auth_store.change_password(res["user"]["id"], GOOD_PW, GOOD_PW))
        self.assertIsNone(auth_store.change_password(res["user"]["id"], GOOD_PW, "An0ther-Str0ng-Pw!"))
        self.assertTrue(auth_store.authenticate("John", "An0ther-Str0ng-Pw!")["ok"])
        self.assertFalse(auth_store.authenticate("John", GOOD_PW)["ok"])

    def test_daily_quota(self) -> None:
        auth_store.register_user("gina", GOOD_PW)
        gid = [u for u in auth_store.list_users() if u["username"] == "gina"][0]["id"]
        auth_store.set_quota("John", gid, 2)
        self.assertTrue(auth_store.consume_quota(gid))
        self.assertTrue(auth_store.consume_quota(gid))
        self.assertFalse(auth_store.consume_quota(gid))


class AbbreviationTests(unittest.TestCase):
    def test_detects_whole_word_abbreviations(self) -> None:
        found = {a["abbr"]: a["full"] for a in vector_store.detect_abbreviations("PBHA 與 DRAID 的 FCM 設定")}
        self.assertEqual(found.get("PBHA"), "policy-based high availability")
        self.assertIn("DRAID", found)
        self.assertIn("FCM", found)

    def test_no_false_positive_inside_words(self) -> None:
        self.assertEqual(vector_store.detect_abbreviations("have a look at this"), [])


class PortalHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        from fastapi.testclient import TestClient

        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(auth_store, "DB_PATH", Path(self.tmp.name) / "auth.sqlite3")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        auth_store.init_db()
        auth_store.create_admin("John", GOOD_PW, must_change_pw=False)
        import web_app

        self.web = web_app
        self.client = TestClient(web_app.app, base_url="http://127.0.0.1")

    def _login(self, client, user: str, pw: str = GOOD_PW) -> str:
        r = client.post("/login", data={"username": user, "password": pw}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        return client.cookies.get("kb_csrf")

    def test_unauthenticated_access_denied(self) -> None:
        self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 303)
        self.assertEqual(self.client.get("/admin").status_code, 401)
        self.assertEqual(self.client.post("/api/ask", json={"query": "x"}).status_code, 401)
        self.assertEqual(self.client.get("/api/stats").status_code, 401)
        self.assertEqual(self.client.get("/docs").status_code, 404)

    def test_pending_user_cannot_login(self) -> None:
        self.client.post("/register", data={"username": "hank", "password": GOOD_PW})
        r = self.client.post("/login", data={"username": "hank", "password": GOOD_PW}, follow_redirects=False)
        self.assertEqual(r.status_code, 200)
        self.assertIn("尚未獲得管理者授權", r.text)

    def test_ask_requires_csrf_and_admin_pages_require_admin(self) -> None:
        from fastapi.testclient import TestClient

        self.client.post("/register", data={"username": "ivy", "password": GOOD_PW})
        csrf_j = self._login(self.client, "John")
        ivy_id = [u for u in auth_store.list_users() if u["username"] == "ivy"][0]["id"]
        r = self.client.post("/admin/status", data={"user_id": ivy_id, "status": "active", "csrf": csrf_j}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        r = self.client.post("/admin/status", data={"user_id": ivy_id, "status": "disabled", "csrf": "forged"})
        self.assertEqual(r.status_code, 403)

        ivy = TestClient(self.web.app, base_url="http://127.0.0.1")
        csrf_i = self._login(ivy, "ivy")
        self.assertEqual(ivy.get("/admin").status_code, 403)
        self.assertEqual(ivy.post("/admin/status", data={"user_id": ivy_id, "status": "active", "csrf": csrf_i}).status_code, 403)
        self.assertEqual(ivy.post("/api/ask", json={"query": "PBHA"}).status_code, 403)
        fake = {"answer": "ok", "sources": [], "audit": {}, "abbreviations": []}
        with mock.patch.object(self.web.rag_core, "process_query", return_value=fake) as pq:
            r = ivy.post("/api/ask", json={"query": "PBHA", "version": "9.2.0"}, headers={"X-CSRF-Token": csrf_i})
            self.assertEqual(r.status_code, 200)
            pq.assert_called_once()
            self.assertEqual(pq.call_args.kwargs["version"], "9.2.0")
            bad = ivy.post("/api/ask", json={"query": "PBHA", "version": "1.2.3"}, headers={"X-CSRF-Token": csrf_i})
            self.assertEqual(bad.status_code, 400)
            long = ivy.post("/api/ask", json={"query": "x" * 5000}, headers={"X-CSRF-Token": csrf_i})
            self.assertEqual(long.status_code, 400)

    def test_cookie_flags_and_headers(self) -> None:
        r = self.client.post("/login", data={"username": "John", "password": GOOD_PW}, follow_redirects=False)
        sc = r.headers.get_list("set-cookie")
        session = [c for c in sc if c.startswith("kb_session=")][0].lower()
        self.assertIn("httponly", session)
        self.assertIn("samesite=strict", session)
        self.assertEqual(r.headers["x-frame-options"], "DENY")

    def test_xss_is_escaped_in_admin_table(self) -> None:
        self.client.post("/register", data={"username": "x.y", "password": GOOD_PW, "email": "a@b.co"})
        self._login(self.client, "John")
        self.assertNotIn("<script>alert", self.client.get("/admin").text)


if __name__ == "__main__":
    unittest.main()
