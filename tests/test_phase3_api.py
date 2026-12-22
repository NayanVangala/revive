"""Phase 3 API tests: LLM health status, dev-outbox reset flow, sessions,
matchmaking queue, heartbeat, export/import, pagination, admin perf,
gzip/ETag static caching. Real server subprocess, temp data dir."""
import gzip
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 18767
BASE = f"http://127.0.0.1:{PORT}"


def req(method, path, body=None, cookie=None, raw_headers=None):
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    if raw_headers:
        headers.update(raw_headers)
    request = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def jreq(method, path, body=None, cookie=None):
    status, headers, raw = req(method, path, body, cookie)
    return status, headers, json.loads(raw or b"{}")


class Phase3ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        env = {**os.environ, "REVIVE_OFFLINE": "1", "REVIVE_DEV_OUTBOX": "1",
               "REVIVE_DATA_DIR": cls.tmp.name,
               "REVIVE_DB": str(Path(cls.tmp.name) / "revive.db")}
        env.pop("ANTHROPIC_API_KEY", None)
        cls.proc = subprocess.Popen(
            [sys.executable, "server.py", "--port", str(PORT)],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            try:
                status, _, _ = jreq("GET", "/api/health")
                if status == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=5)
        cls.tmp.cleanup()

    def signup(self, email="phase3@example.com", password="password123"):
        status, headers, data = jreq("POST", "/api/auth/signup",
                                     {"email": email, "password": password,
                                      "display_name": "Phase Three"})
        self.assertEqual(status, 201, data)
        cookie = headers.get("Set-Cookie", "").split(";")[0]
        return cookie, data["user"]

    def test_health_llm_status_no_key(self):
        status, _, health = jreq("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["llm"]["provider"], "anthropic")
        self.assertFalse(health["llm"]["configured"])
        self.assertEqual(health["llm"]["model"], "claude-haiku-5-5")
        self.assertEqual(set(health["llm"]), {"provider", "configured", "model"})
        self.assertTrue(health["dev_outbox"])
        self.assertIn("perf", health)
        self.assertTrue(health["matchmaking"])

    def test_admin_perf_local(self):
        status, _, data = jreq("GET", "/api/admin/perf")
        self.assertEqual(status, 200)
        self.assertIn("queries", data["perf"])

    def test_reset_flow_via_dev_outbox(self):
        cookie, user = self.signup()
        status, _, data = jreq("POST", "/api/auth/forgot",
                               {"email": "phase3@example.com"})
        self.assertEqual(status, 200)
        self.assertTrue(data["dev_outbox"])
        outbox = Path(self.tmp.name) / "outbox"
        files = sorted(outbox.glob("*.json"))
        self.assertTrue(files, "dev outbox file expected")
        body = json.loads(files[-1].read_text())["body"]
        token = re.search(r"\n\n(\S+)\n", body).group(1)
        # token must not appear in any API response so far
        self.assertNotIn(token, json.dumps(data))
        status, _, data = jreq("POST", "/api/auth/reset",
                               {"token": token, "password": "newpassword456"})
        self.assertEqual(status, 200, data)
        # single use
        status, _, _ = jreq("POST", "/api/auth/reset",
                            {"token": token, "password": "anotherpass789"})
        self.assertEqual(status, 400)
        # old sessions revoked by reset: old cookie no longer resolves
        status, _, me = jreq("GET", "/api/auth/me", cookie=cookie)
        self.assertIsNone(me["user"])
        # new password logs in
        status, _, data = jreq("POST", "/api/auth/login",
                               {"email": "phase3@example.com",
                                "password": "newpassword456"})
        self.assertEqual(status, 200, data)

    def test_forgot_unknown_email_same_shape_no_outbox(self):
        outbox = Path(self.tmp.name) / "outbox"
        before = len(list(outbox.glob("*.json"))) if outbox.exists() else 0
        status, _, data = jreq("POST", "/api/auth/forgot",
                               {"email": "nobody@example.com"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        after = len(list(outbox.glob("*.json"))) if outbox.exists() else 0
        self.assertEqual(before, after)

    def test_sessions_list_and_revoke_others(self):
        cookie, user = self.signup("sessions@example.com")
        status, headers, data = jreq("POST", "/api/auth/login",
                                     {"email": "sessions@example.com",
                                      "password": "password123"})
        cookie2 = headers.get("Set-Cookie", "").split(";")[0]
        status, _, data = jreq("GET", "/api/auth/sessions", cookie=cookie2)
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(data["sessions"]), 2)
        self.assertTrue(any(s["current"] for s in data["sessions"]))
        self.assertTrue(all(len(s["session_ref"]) == 12 for s in data["sessions"]))
        status, _, data = jreq("DELETE", "/api/auth/sessions/others", cookie=cookie2)
        self.assertEqual(status, 200)
        self.assertGreaterEqual(data["revoked"], 1)
        status, _, me = jreq("GET", "/api/auth/me", cookie=cookie)
        self.assertIsNone(me["user"])

    def test_verify_email_flow(self):
        cookie, user = self.signup("verify@example.com")
        status, _, me = jreq("GET", "/api/auth/me", cookie=cookie)
        self.assertFalse(me["user"]["email_verified"])
        status, _, _ = jreq("POST", "/api/auth/resend-verify", cookie=cookie)
        self.assertEqual(status, 200)
        outbox = Path(self.tmp.name) / "outbox"
        bodies = [json.loads(f.read_text()) for f in sorted(outbox.glob("*.json"))]
        verify = [b for b in bodies if b["to"] == "verify@example.com"]
        self.assertTrue(verify)
        token = re.search(r"\n\n(\S+)\n", verify[-1]["body"]).group(1)
        status, _, data = jreq("POST", "/api/auth/verify-email", {"token": token})
        self.assertEqual(status, 200)
        status, _, me = jreq("GET", "/api/auth/me", cookie=cookie)
        self.assertTrue(me["user"]["email_verified"])

    def test_pagination_and_export_import(self):
        cookie, user = self.signup("data@example.com")
        status, _, data = jreq("POST", "/api/revive", {
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "title": "Exportable", "offline": True,
            "description": "arena collect 5 orbs avoid enemies score to win",
        }, cookie=cookie)
        self.assertEqual(status, 200, data)
        rid = data["revival"]["id"]
        status, _, page = jreq("GET", "/api/revivals?limit=1&offset=0", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(len(page["revivals"]), 1)
        self.assertGreaterEqual(page["total"], 1)
        status, _, page2 = jreq("GET", "/api/revivals?limit=1&offset=1", cookie=cookie)
        self.assertNotEqual([r["id"] for r in page["revivals"]],
                            [r["id"] for r in page2["revivals"]] or ["__none__"]
                            if page2["revivals"] else [])
        # export requires ownership: anonymous gets 404
        status, _, _ = req("GET", f"/api/revivals/{rid}/export")
        self.assertEqual(status, 404)
        status, headers, raw = req("GET", f"/api/revivals/{rid}/export", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        exported = json.loads(raw)
        self.assertEqual(exported["format"], "revive-export-v1")
        self.assertNotIn("owner_id", exported["revival"])
        status, _, imported = jreq("POST", "/api/revivals/import", exported, cookie=cookie)
        self.assertEqual(status, 201, imported)
        self.assertNotEqual(imported["revival"]["id"], rid)
        # bad import rejected
        status, _, _ = jreq("POST", "/api/revivals/import",
                            {"format": "nope"}, cookie=cookie)
        self.assertEqual(status, 400)

    def test_matchmaking_pair_and_cancel(self):
        status, _, a = jreq("POST", "/api/queue/join",
                            {"name": "QueueA", "template": "racer", "mode": "coop"})
        self.assertEqual(status, 201, a)
        self.assertEqual(a["entry"]["status"], "waiting")
        entry_a = a["entry"]["entry_id"]
        status, _, b = jreq("POST", "/api/queue/join",
                            {"name": "QueueB", "template": "racer", "mode": "coop"})
        self.assertEqual(status, 201, b)
        self.assertIsNotNone(b["match"])
        self.assertTrue(b["match"]["player"]["player_secret"])
        token_a = a["entry"]["entry_token"]
        # token required: anonymous read without it is refused
        status, _, _ = jreq("GET", f"/api/queue/{entry_a}")
        self.assertEqual(status, 403)
        status, _, st = jreq("GET", f"/api/queue/{entry_a}",
                             cookie=None) if False else (None, None, None)
        status, headers, raw = req("GET", f"/api/queue/{entry_a}",
                                   raw_headers={"X-Queue-Token": token_a})
        st = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(st["entry"]["status"], "matched")
        self.assertTrue(st["entry"]["room_code"])
        # cancel a waiting entry
        status, _, c = jreq("POST", "/api/queue/join",
                            {"name": "QueueC", "template": "snake", "mode": "versus"})
        entry_c = c["entry"]["entry_id"]
        token_c = c["entry"]["entry_token"]
        status, _, _ = jreq("POST", f"/api/queue/{entry_c}/cancel", {})
        self.assertEqual(status, 403)
        status, _, cancelled = jreq("POST", f"/api/queue/{entry_c}/cancel",
                                    {"token": token_c})
        self.assertEqual(status, 200)
        status, headers, raw = req("GET", f"/api/queue/{entry_c}",
                                   raw_headers={"X-Queue-Token": token_c})
        st = json.loads(raw)
        self.assertEqual(st["entry"]["status"], "cancelled")

    def test_heartbeat_and_anticheat_flag(self):
        status, _, created = jreq("POST", "/api/rooms", {"host_name": "HB"})
        room = created["room"]
        code, pid, secret = room["code"], room["player_id"], room["player_secret"]
        status, _, hb = jreq("POST", f"/api/rooms/{code}/heartbeat",
                             {"player_id": pid, "player_secret": secret})
        self.assertEqual(status, 200, hb)
        status, _, _ = jreq("POST", f"/api/rooms/{code}/heartbeat",
                            {"player_id": pid, "player_secret": "wrong"})
        self.assertEqual(status, 403)
        flagged = False
        for _ in range(5):
            status, _, res = jreq("POST", f"/api/rooms/{code}/update",
                                  {"player_id": pid, "player_secret": secret,
                                   "x": 700, "y": 400, "score": 999})
            me = [p for p in res["room"]["players"] if p["player_id"] == pid][0]
            flagged = flagged or me["anticheat_flagged"]
        self.assertTrue(flagged, "teleport/score spoof should flag the player")

    def test_static_gzip_and_etag(self):
        status, headers, raw = req("GET", "/styles.css",
                                   raw_headers={"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Encoding"), "gzip")
        self.assertTrue(gzip.decompress(raw))
        etag = headers.get("ETag")
        self.assertTrue(etag)
        status, _, raw2 = req("GET", "/styles.css",
                              raw_headers={"If-None-Match": etag})
        self.assertEqual(status, 304)


if __name__ == "__main__":
    unittest.main()
