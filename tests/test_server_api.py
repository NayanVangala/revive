"""End-to-end API tests: real server subprocess, temp DB, offline mode."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 18766
BASE = f"http://127.0.0.1:{PORT}"
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6360000000020001e221bc330000000049454e44ae426082"
)


def req(method, path, body=None):
    request = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


class ServerApiTest(unittest.TestCase):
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
        for _ in range(50):
            try:
                status, _ = req("GET", "/api/health")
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

    def test_full_flow(self):
        status, health = req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertIn("platformer", health["templates"])

        status, data = req("POST", "/api/revive", {
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "title": "Smoke Platformer", "offline": True,
            "description": "platformer jump collect 5 coins avoid enemies 3 lives score to win",
            "transcript": "[00:05] player jumps\n[00:12] collects a coin, score up",
        })
        self.assertEqual(status, 200)
        revival = data["revival"]
        self.assertEqual(revival["template"], "platformer")
        self.assertEqual(revival["params"]["collect_target"], 5)
        self.assertTrue(any(r["source"] == "transcript" for r in revival["rules"]))
        rid = revival["id"]

        status, reopened = req("GET", f"/api/revivals/{rid}")
        self.assertEqual(status, 200)
        self.assertEqual(reopened["revival"]["id"], rid)

        status, remix = req("POST", "/api/remix", {
            "revival_id": rid, "speed": 1.5, "mode": "coop", "template": "platformer"})
        self.assertEqual(status, 200)
        self.assertEqual(remix["params"]["collect_target"], 5)  # preserved, not reset
        self.assertEqual(remix["params"]["speed"], 1.5)

        status, verify = req("POST", f"/api/revivals/{rid}/verify", {})
        self.assertEqual(status, 200)
        self.assertIn("regression", verify["run"])

        status, room = req("POST", "/api/rooms", {"revival_id": rid, "host_name": "Host"})
        self.assertEqual(status, 201)
        code, pid = room["room"]["code"], room["room"]["player_id"]
        secret = room["room"]["player_secret"]
        self.assertEqual(len(room["room"]["players"]), 4)
        status, joined = req("POST", f"/api/rooms/{code}/join", {"name": "Guest"})
        self.assertEqual(status, 200)
        status, started = req("POST", f"/api/rooms/{code}/start", {"player_id": pid, "player_secret": secret})
        self.assertEqual(started["room"]["status"], "playing")
        status, updated = req("POST", f"/api/rooms/{code}/update",
                              {"player_id": pid, "player_secret": secret, "x": 100, "y": 50, "score": 3})
        self.assertGreaterEqual(updated["room"]["shared_score"], 3)

        status, upload = req("POST", "/api/upload", {
            "filename": "../../evil.png",
            "data_base64": base64.b64encode(PNG_1PX).decode()})
        self.assertEqual(status, 200)
        self.assertNotIn("evil", upload["stored_name"])
        status, _ = req("POST", "/api/upload", {
            "filename": "x.png",
            "data_base64": base64.b64encode(b"not a png").decode()})
        self.assertEqual(status, 400)

        status, job = req("POST", "/api/revive", {
            "description": "snake grow tail collect 5 food avoid enemies",
            "async": True, "offline": True})
        self.assertEqual(status, 202)
        for _ in range(50):
            status, polled = req("GET", job["poll"])
            if polled["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual(polled["status"], "done")
        self.assertEqual(polled["result"]["revival"]["template"], "snake")

        status, _ = req("POST", "/api/revive", {"url": "https://example.com/nope"})
        self.assertEqual(status, 400)

        status, _ = req("DELETE", f"/api/revivals/{rid}")
        self.assertEqual(status, 200)
        status, _ = req("GET", f"/api/revivals/{rid}")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
