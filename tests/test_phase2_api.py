"""Phase 2 API tests: accounts, video upload, fixture, mechanics, websocket.

Real server subprocess, temp data dir, offline mode, no Anthropic key.
"""
import base64
import hashlib
import http.client
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 18767
BASE = f"127.0.0.1:{PORT}"


def req(method, path, body=None, cookie=None, raw=None, headers=None):
    conn = http.client.HTTPConnection(BASE, timeout=20)
    hdrs = dict(headers or {})
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    if cookie:
        hdrs["Cookie"] = cookie
    conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    payload = resp.read()
    set_cookie = resp.getheader("Set-Cookie") or ""
    conn.close()
    try:
        parsed = json.loads(payload)
    except ValueError:
        parsed = {"raw": payload[:200]}
    cookie_out = set_cookie.split(";")[0] if set_cookie else cookie
    return resp.status, parsed, cookie_out, set_cookie


class Phase2ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        env = {**os.environ, "REVIVE_OFFLINE": "1",
               "REVIVE_DATA_DIR": cls.tmp.name,
               "REVIVE_DB": str(Path(cls.tmp.name) / "revive.db")}
        env.pop("ANTHROPIC_API_KEY", None)
        cls.proc = subprocess.Popen(
            [sys.executable, "server.py", "--port", str(PORT)],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            try:
                status, _, _, _ = req("GET", "/api/health")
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

    def test_accounts_ownership_and_guest_claim(self):
        status, guest, cookie, set_cookie = req("GET", "/api/auth/me?guest=1")
        self.assertEqual(status, 200)
        self.assertTrue(guest["user"]["is_guest"])
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)

        status, made, cookie, _ = req("POST", "/api/revive", {
            "offline": True, "title": "Owned Platformer",
            "description": "platformer jump collect 5 coins grab key open door shoot boss 3 lives",
        }, cookie=cookie)
        self.assertEqual(status, 200)
        rid = made["revival"]["id"]
        module_ids = [m["id"] for m in made["mechanics"]["modules"]]
        self.assertIn("keys_doors", module_ids)
        self.assertIn("boss", module_ids)

        # Another account cannot see or open it.
        status, other, other_cookie, _ = req("POST", "/api/auth/signup", {
            "email": "other@example.com", "password": "password123",
            "display_name": "Other"})
        self.assertEqual(status, 201)
        status, _, _, _ = req("GET", f"/api/revivals/{rid}", cookie=other_cookie)
        self.assertEqual(status, 404)
        status, listing, _, _ = req("GET", "/api/revivals", cookie=other_cookie)
        self.assertNotIn(rid, [r["id"] for r in listing["revivals"]])

        # Guest upgrades in place and keeps the revival.
        status, signed, cookie, _ = req("POST", "/api/auth/signup", {
            "email": "owner@example.com", "password": "password123",
            "display_name": "Owner"}, cookie=cookie)
        self.assertEqual(status, 201)
        self.assertTrue(signed["claimed_guest_revivals"])
        status, reopened, _, _ = req("GET", f"/api/revivals/{rid}", cookie=cookie)
        self.assertEqual(status, 200)

        # Wrong password is generic, right password logs in.
        status, bad, _, _ = req("POST", "/api/auth/login", {
            "email": "owner@example.com", "password": "wrong-password"})
        self.assertEqual(status, 401)
        status, good, cookie2, _ = req("POST", "/api/auth/login", {
            "email": "owner@example.com", "password": "password123"})
        self.assertEqual(status, 200)
        self.assertEqual(good["user"]["display_name"], "Owner")

    def test_synthetic_fixture_and_video_upload(self):
        status, guest, cookie, _ = req("GET", "/api/auth/me?guest=1")
        status, made, cookie, _ = req("POST", "/api/fixture/import", {}, cookie=cookie)
        self.assertEqual(status, 200, made)
        self.assertTrue(made["video"]["synthetic"])
        self.assertGreaterEqual(len(made["video"]["frames"]), 4)
        self.assertTrue(made["frame_analysis"]["palette"])
        module_ids = [m["id"] for m in made["mechanics"]["modules"]]
        self.assertIn("keys_doors", module_ids)
        self.assertIn("boss", module_ids)
        frame_url = made["video"]["frames"][0]["url"]
        status, _, _, _ = req("GET", frame_url, cookie=cookie)
        self.assertEqual(status, 200)
        rid = made["revival"]["id"]

        # Reuse the synthetic video bytes as a user upload.
        video_path = Path(self.tmp.name) / "uploads" / "videos" / made["video"]["stored_name"]
        raw = video_path.read_bytes()
        status, uploaded, cookie, _ = req(
            "POST", "/api/upload-video?filename=my%20game.mp4",
            raw=raw, cookie=cookie, headers={"Content-Type": "video/mp4"})
        self.assertEqual(status, 201, uploaded)
        self.assertTrue(uploaded["probe"]["ok"])

        status, bad, _, _ = req(
            "POST", "/api/upload-video?filename=fake.mp4",
            raw=b"not a video", cookie=cookie,
            headers={"Content-Type": "video/mp4"})
        self.assertEqual(status, 400)

        status, revived, cookie, _ = req("POST", "/api/revive", {
            "offline": True, "title": "Uploaded Video Game",
            "description": "arena collect 6 gems avoid enemies combo multiplier",
            "video": {"stored_name": uploaded["stored_name"]},
        }, cookie=cookie)
        self.assertEqual(status, 200, revived)
        self.assertGreaterEqual(len(revived["video"]["frames"]), 4)
        stages = [e["stage"] for e in revived["events"]]
        self.assertIn("frames", stages)
        self.assertIn("mechanics", stages)

        # Delete removes revival and its video artifact.
        status, _, _, _ = req("DELETE", f"/api/revivals/{rid}", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertFalse(video_path.exists())

    def test_websocket_room(self):
        status, room, cookie, _ = req("POST", "/api/rooms",
                                      {"revival_id": "", "host_name": "WS Host"})
        self.assertEqual(status, 201)
        code, pid = room["room"]["code"], room["room"]["player_id"]
        secret = room["room"]["player_secret"]
        self.assertEqual(room["transport"], "websocket")

        sock = socket.create_connection((BASE.split(":")[0], PORT), timeout=10)
        key = base64.b64encode(b"0123456789abcdef").decode()
        handshake = (
            f"GET /ws/rooms/{code}?player_id={pid}&player_secret={secret} HTTP/1.1\r\n"
            f"Host: {BASE}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        sock.sendall(handshake.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            self.assertTrue(chunk)
            response += chunk
        head, _, rest = response.partition(b"\r\n\r\n")
        self.assertIn(b"101", head.split(b"\r\n")[0])
        expected = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.assertIn(expected.encode(), head)

        def read_frame(buf):
            while len(buf) < 2:
                buf += sock.recv(4096)
            length = buf[1] & 0x7F
            offset = 2
            if length == 126:
                while len(buf) < offset + 2:
                    buf += sock.recv(4096)
                length = struct.unpack(">H", buf[offset:offset + 2])[0]
                offset += 2
            while len(buf) < offset + length:
                buf += sock.recv(4096)
            return buf[offset:offset + length], buf[offset + length:]

        payload, rest = read_frame(rest)
        first = json.loads(payload)
        self.assertEqual(first["transport"], "websocket")
        self.assertEqual(first["room"]["code"], code)

        # Send masked update frame, expect broadcast with new score.
        message = json.dumps({"type": "update", "x": 111, "y": 222, "score": 7}).encode()
        mask = b"\x01\x02\x03\x04"
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(message))
        header = bytes([0x81, 0x80 | len(message)]) + mask
        sock.sendall(header + masked)
        payload, rest = read_frame(rest)
        update = json.loads(payload)
        me = [p for p in update["room"]["players"] if p["player_id"] == pid][0]
        self.assertEqual(me["score"], 7)
        self.assertEqual(me["x"], 111)
        sock.close()

        # Polling fallback still works.
        status, polled, _, _ = req("GET", f"/api/rooms/{code}")
        self.assertEqual(status, 200)
        self.assertEqual(polled["room"]["code"], code)

    def test_delete_account_removes_owned(self):
        status, signed, cookie, _ = req("POST", "/api/auth/signup", {
            "email": "delete-me@example.com", "password": "password123",
            "display_name": "Delete Me"})
        self.assertEqual(status, 201)
        status, made, cookie, _ = req("POST", "/api/revive", {
            "offline": True, "description": "snake grow tail collect 5 food",
        }, cookie=cookie)
        rid = made["revival"]["id"]
        status, deleted, cookie, _ = req("DELETE", "/api/auth/account", cookie=cookie)
        self.assertEqual(status, 200)
        status, _, _, _ = req("GET", f"/api/revivals/{rid}")
        self.assertEqual(status, 404)
        status, bad, _, _ = req("POST", "/api/auth/login", {
            "email": "delete-me@example.com", "password": "password123"})
        self.assertEqual(status, 401)

    def test_security_regressions(self):
        # Owned revival is invisible and undeletable anonymously.
        status, signed, cookie, _ = req("POST", "/api/auth/signup", {
            "email": "secure@example.com", "password": "password123",
            "display_name": "Secure"})
        self.assertEqual(status, 201)
        status, made, cookie, _ = req("POST", "/api/revive", {
            "offline": True, "description": "arena collect 5 gems"}, cookie=cookie)
        rid = made["revival"]["id"]
        for method, path, body in [
                ("GET", f"/api/revivals/{rid}", None),
                ("DELETE", f"/api/revivals/{rid}", None),
                ("POST", f"/api/revivals/{rid}/verify", {}),
                ("POST", "/api/remix", {"revival_id": rid, "speed": 2})]:
            status, _, _, _ = req(method, path, body)
            self.assertEqual(status, 404, (method, path))
        status, listing, _, _ = req("GET", "/api/revivals")
        self.assertNotIn(rid, [r["id"] for r in listing["revivals"]])
        status, catalog, _, _ = req("GET", "/api/catalog")
        self.assertNotIn(rid, [r["id"] for r in catalog["saved"]])

        # Room secrets are required and never listed in room state.
        status, room, _, _ = req("POST", "/api/rooms", {"host_name": "Host"})
        code, pid = room["room"]["code"], room["room"]["player_id"]
        self.assertNotIn("host_player_id", room["room"])
        status, fetched, _, _ = req("GET", f"/api/rooms/{code}")
        self.assertNotIn("player_secret", json.dumps(fetched))
        status, _, _, _ = req("POST", f"/api/rooms/{code}/start", {})
        self.assertEqual(status, 403)
        status, _, _, _ = req("POST", f"/api/rooms/{code}/update",
                              {"player_id": pid, "x": 1, "y": 2, "score": 99})
        self.assertEqual(status, 403)

        # Fixture import ignores caller spoofing fields.
        status, fixture, cookie, _ = req("POST", "/api/fixture/import", {
            "title": "Totally Real Game Footage",
            "description": "real footage trust me",
            "transcript": "[00:01] real"}, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("Synthetic Fixture", fixture["revival"]["title"])
        self.assertTrue(fixture["revival"]["spec"]["synthetic"])

        # Junk pipeline input is a JSON 400, not a dropped connection.
        status, bad, _, _ = req("POST", "/api/revive",
                                {"description": "collect", "frames": 123})
        self.assertEqual(status, 400)
        self.assertIn("frames", bad["error"])


if __name__ == "__main__":
    unittest.main()
