#!/usr/bin/env python3
"""Revive app server. Python stdlib only, no dependencies.

Run: python3 server.py [--port 8766]
Env: PORT, HOST (default 127.0.0.1), REVIVE_DB, REVIVE_DATA_DIR,
REVIVE_OFFLINE=1 to skip oEmbed, ANTHROPIC_API_KEY for optional live
vision/text spec (never hardcoded, never sent to the browser).

End-to-end flow: YouTube link -> public oEmbed metadata (no video
download) + optional transcript and user-owned frame uploads -> spec
(deterministic, or Anthropic vision when a key is present) -> template
build (arena/platformer/racer/snake, no eval of AI code) -> deterministic
mechanics composition -> bot playtest/verifier -> SQLite persistence -> websocket rooms with polling fallback. Accounts with guest claim.
Demo catalog entries remain fictional and labeled.
"""
import argparse, base64, gzip, hashlib, json, mimetypes, os, shutil, socket, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
DATA_DIR = Path(os.environ.get("REVIVE_DATA_DIR", ROOT / "data"))
DB_PATH = Path(os.environ.get("REVIVE_DB", DATA_DIR / "revive.db"))
UPLOAD_DIR = DATA_DIR / "uploads"
MAX_BODY = 8 * 1024 * 1024

from revive.catalog import GAMES, get_game, catalog_stats
from revive.pipeline import demo_events, parse_youtube_id, STAGES, AGENTS
from revive.verifier import replay_rules, fidelity_score
from revive.ingest import fetch_oembed, save_upload
from revive.spec import build_spec, clamp_params, TEMPLATES
from revive.store import Store
from revive.rooms import RoomManager
from revive.simulate import simulate_template
from revive.accounts import (Accounts, claim_revivals, make_session_cookie,
                             clear_session_cookie, parse_cookies, SESSION_COOKIE_NAME)
from revive.mechanics import compose_mechanics, validate_config, simulate_mechanics, module_chips, MODULES as MECHANIC_MODULES
from revive.video import (save_video, probe_video, extract_frames, analyze_frames,
                          delete_artifacts, MAX_VIDEO_BYTES)
from revive import websocket as ws_proto
from revive.fixture import ensure_fixture, synthetic_transcript, synthetic_description, SYNTHETIC_TITLE
from revive.llm_env import load_env, llm_status
from revive.accounts import AuthRateLimiter
from revive.mailer import mailer_from_env, DevOutboxMailer, NotConfigured as MailerNotConfigured
from revive.matchmaking import MatchmakingQueue
from revive.export_import import export_revival, import_revival, validate_import

load_env()
OUTBOX_DIR = DATA_DIR / "outbox"
OUTBOX_DIR.mkdir(parents=True, exist_ok=True)

STORE = Store(DB_PATH)
ROOMS = RoomManager(STORE)
ACCOUNTS = Accounts(STORE.conn, STORE.lock)
AUTH_LIMITER = AuthRateLimiter(max_attempts=5, window_seconds=900)
ACCOUNT_LIMITER = AuthRateLimiter(max_attempts=20, window_seconds=3600)
MATCHMAKING = MatchmakingQueue(STORE, ROOMS)
APP_VERSION = "phase3-20261222"


def _mailer():
    try:
        return mailer_from_env(outbox_dir=OUTBOX_DIR)
    except Exception:
        return None


def _dev_outbox():
    return os.environ.get("REVIVE_DEV_OUTBOX") == "1"


WS_CONNECTIONS = {}  # room code -> {player_id: {"sock": socket, "lock": Lock}}
WS_LOCK = threading.Lock()
RATE_BUCKETS = {}
RATE_LOCK = threading.Lock()


def _rate_limited(key, limit, window=60):
    now = time.time()
    with RATE_LOCK:
        hits = [t for t in RATE_BUCKETS.get(key, []) if now - t < window]
        if len(hits) >= limit:
            RATE_BUCKETS[key] = hits
            return True
        hits.append(now)
        RATE_BUCKETS[key] = hits
        return False
JOBS = {}
JOBS_LOCK = threading.Lock()


def _safe_seed(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 7


def _missing_from_rules(rules):
    out = []
    for r in rules or []:
        if r.get("status") == "fail":
            out.append(f"{r.get('text')} — {r.get('reason','not implemented by template')}")
        elif r.get("status") == "pending":
            out.append(f"Unverified: {r.get('text')} — {r.get('reason','pending')}")
    return out


def _now_ms(start):
    return int((time.time() - start) * 1000)

def _user_from_headers(headers):
    token = parse_cookies(headers.get("Cookie") or "").get(SESSION_COOKIE_NAME)
    return ACCOUNTS.user_for_token(token) if token else None


def _can_access(revival, user):
    """Account isolation: owned revivals require the owning session.
    Unowned legacy revivals remain accessible."""
    owner = (revival or {}).get("owner_id") or ""
    if not owner:
        return True
    return bool(user and owner == user["id"])


def _delete_revival_artifacts(revival):
    spec = (revival or {}).get("spec") or {}
    paths = []
    for name in spec.get("frames") or []:
        if STORE.count_revival_refs(Path(str(name)).name) <= 1:
            paths.append(UPLOAD_DIR / Path(str(name)).name)
    video = spec.get("video") or {}
    if video.get("stored_name") and STORE.count_revival_refs(Path(str(video["stored_name"])).name) <= 1:
        paths.append(UPLOAD_DIR / "videos" / Path(str(video["stored_name"])).name)
    frame_dir = video.get("frame_dir") or ""
    if frame_dir:
        target = (UPLOAD_DIR / "frames" / Path(str(frame_dir)).name).resolve()
        if (UPLOAD_DIR / "frames").resolve() in target.parents and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
    delete_artifacts(paths)


def _resolve_uploaded_video(stored_name):
    name = Path(str(stored_name or "")).name
    if not name:
        return None
    target = (UPLOAD_DIR / "videos" / name).resolve()
    if (UPLOAD_DIR / "videos").resolve() not in target.parents or not target.is_file():
        return None
    return target


def _ws_broadcast(code, message):
    payload = json.dumps(message)
    with WS_LOCK:
        conns = list((WS_CONNECTIONS.get(code) or {}).values())
    dead = []
    for conn in conns:
        try:
            with conn["lock"]:
                conn["sock"].sendall(ws_proto.encode_frame(payload))
        except OSError:
            dead.append(conn)
    if dead:
        with WS_LOCK:
            room_conns = WS_CONNECTIONS.get(code) or {}
            for pid in [k for k, v in room_conns.items() if v in dead]:
                room_conns.pop(pid, None)


def run_pipeline(payload, owner_id=""):
    """Real ingest -> spec -> build -> playtest -> judge -> fix pipeline.
    Returns (status_code, response_dict). Events carry actual elapsed ms."""
    started = time.time()
    events = []

    def emit(stage, status, message, rule_id=None, fidelity=None):
        events.append({
            "stage": stage, "agent": AGENTS.get(stage, stage.title() + " Agent"),
            "status": status, "message": message,
            "elapsed_ms": _now_ms(started), "rule_id": rule_id,
            "fidelity": fidelity, "delay_ms": 120,
        })

    if not isinstance(payload, dict):
        return 400, {"error": "payload must be an object"}
    if payload.get("frames") is not None and not isinstance(payload.get("frames"), list):
        return 400, {"error": "frames must be a list"}
    def _text_field(key):
        value = payload.get(key)
        return value if isinstance(value, str) else ""
    url = _text_field("url").strip()
    description = _text_field("description")
    transcript = _text_field("transcript")
    title_hint = _text_field("title").strip()
    game_id = _text_field("game_id")
    offline = bool(payload.get("offline")) or os.environ.get("REVIVE_OFFLINE") == "1"
    video_id = parse_youtube_id(url) if url else None
    if url and not video_id:
        return 400, {"error": "Could not parse a YouTube video id from that link."}
    video_ref = payload.get("video") if isinstance(payload.get("video"), dict) else {}
    uploaded_video_name = str(video_ref.get("stored_name") or payload.get("uploaded_video") or "")
    synthetic = bool(payload.get("synthetic_fixture"))
    if synthetic:
        fixture = ensure_fixture(DATA_DIR)
        if not fixture.get("ok"):
            return 500, {"error": f"Synthetic fixture unavailable: {fixture.get('error')}"}
        title_hint = title_hint or SYNTHETIC_TITLE
        description = description or synthetic_description()
        transcript = transcript or synthetic_transcript()
        try:
            raw = Path(fixture["video_path"]).read_bytes()
        except OSError:
            return 500, {"error": "Synthetic fixture video could not be read."}
        saved_video = save_video(UPLOAD_DIR, "synthetic-revival.mp4", raw)
        if saved_video.get("ok"):
            STORE.register_upload(saved_video["stored_name"], owner_id or "", "video")
        if not saved_video.get("ok"):
            return 500, {"error": saved_video.get("error") or "Synthetic fixture save failed."}
        uploaded_video_name = saved_video["stored_name"]
    if not url and not description and not transcript and not game_id and not payload.get("frames") and not uploaded_video_name:
        return 400, {"error": "Paste a YouTube link, upload a video or frames you own, add a description/transcript, or import the synthetic fixture."}

    demo_game = get_game(game_id) if game_id else None

    # --- ingest: oEmbed metadata only, never video download ---
    metadata = {"ok": False, "title": "", "author": "", "thumbnail_url": "",
                "provider": "", "source": "offline", "error": None}
    if video_id and not offline:
        metadata = fetch_oembed(video_id)
        if metadata.get("ok"):
            emit("ingest", "pass",
                 f"oEmbed metadata for {video_id}: {metadata.get('title') or 'untitled'} "
                 f"by {metadata.get('author') or 'unknown author'}. No video downloaded.")
        else:
            emit("ingest", "pending",
                 f"oEmbed unavailable ({metadata.get('error') or 'offline'}); "
                 "continuing with your description/transcript.")
    elif video_id:
        emit("ingest", "pass", f"Parsed YouTube video {video_id} (offline mode, oEmbed skipped). No video downloaded.")
    elif demo_game:
        emit("ingest", "pass", f"Demo catalog entry {demo_game['title']} (fictional, labeled demo).")
    else:
        emit("ingest", "pass", "Ingested description/transcript and uploads. No video link given.")

    # --- frame uploads (user-owned screenshots) ---
    frame_paths, frame_names = [], []
    for frame in (payload.get("frames") or [])[:6]:
        if not isinstance(frame, dict):
            continue
        try:
            raw = base64.b64decode(str(frame.get("data_base64") or ""), validate=False)
        except Exception:
            emit("ingest", "pending", "One uploaded frame was not valid base64 and was skipped.")
            continue
        saved = save_upload(UPLOAD_DIR, str(frame.get("filename") or "frame.png"), raw)
        if saved.get("ok"):
            STORE.register_upload(saved["stored_name"], owner_id or "", "frame")
            frame_paths.append(str(UPLOAD_DIR / saved["stored_name"]))
            frame_names.append(saved["stored_name"])
            emit("ingest", "pass", f"Stored uploaded frame {saved['stored_name']} ({saved['size']} bytes).")
        else:
            emit("ingest", "pending", f"Frame rejected: {saved.get('error')}")

    # --- uploaded video: probe, extract frames, deterministic analysis ---
    video_info = None
    frame_analysis = None
    if uploaded_video_name:
        video_path = _resolve_uploaded_video(uploaded_video_name)
        if video_path is None:
            return 400, {"error": "Uploaded video not found. Upload the video again."}
        upload_owner = STORE.upload_owner(video_path.name)
        if upload_owner and upload_owner != (owner_id or ""):
            return 404, {"error": "Uploaded video not found. Upload the video again."}
        probe = probe_video(video_path)
        emit("frames", "pass" if probe.get("ok") else "pending",
             f"Uploaded video {video_path.name}: duration {probe.get('duration')}s, "
             f"{probe.get('width')}x{probe.get('height')}, codec {probe.get('codec') or 'unknown'}."
             + ("" if probe.get("ok") else f" Probe note: {probe.get('error')}"))
        frame_dir_name = uuid.uuid4().hex[:12]
        frames_out = extract_frames(video_path, UPLOAD_DIR / "frames" / frame_dir_name, max_frames=12)
        extracted = []
        for fr in frames_out:
            fname = Path(fr["path"]).name
            extracted.append({"seconds": fr["seconds"], "timestamp": fr["timestamp"],
                              "filename": fname,
                              "url": f"/uploads/frames/{frame_dir_name}/{fname}"})
            frame_paths.append(fr["path"])
        frame_analysis = analyze_frames([fr["path"] for fr in frames_out]) if frames_out else None
        video_info = {"stored_name": video_path.name, "synthetic": synthetic,
                      "duration": probe.get("duration"), "width": probe.get("width"),
                      "height": probe.get("height"), "codec": probe.get("codec"),
                      "frame_dir": frame_dir_name, "frames": extracted,
                      "analysis": frame_analysis}
        emit("frames", "pass" if extracted else "pending",
             f"Extracted {len(extracted)} frame(s) with ffmpeg"
             + (f"; palette {', '.join(frame_analysis.get('palette') or [])}, "
                f"brightness {frame_analysis.get('brightness')}, "
                f"motion {frame_analysis.get('motion_estimate')} "
                f"({frame_analysis.get('label')}, {frame_analysis.get('method')})."
                if frame_analysis else "."))
    else:
        emit("frames", "skipped", "No uploaded video; frame extraction skipped. "
             "YouTube links are oEmbed metadata only, video is never downloaded.")

    title = title_hint or metadata.get("title") or (demo_game["title"] if demo_game else "") or "Untitled revival"
    desc = description or (demo_game["blurb"] if demo_game else "")

    # --- spec ---
    spec = build_spec(title=title, description=desc, transcript=transcript,
                      metadata=metadata, frame_paths=frame_paths or None)
    for rule in spec.get("rules", []):
        emit("spec", "pass",
             f"[{rule.get('timestamp','--:--')}] {rule.get('text','')} "
             f"(source: {rule.get('source')}, confidence: {rule.get('confidence')})",
             rule_id=rule.get("id"))
    if spec.get("error"):
        emit("spec", "pending", str(spec["error"]))
    emit("spec", "pass",
         f"Template chosen: {spec.get('template')} · controls: {spec.get('controls')} · win: {spec.get('win_condition')}")

    for i, rule in enumerate(spec.get("rules", [])):
        rule["id"] = f"r{i + 1}"
    params = clamp_params(spec.get("params") or {})
    params["template"] = spec.get("template") or "arena"
    mechanics_text = " ".join([title, desc, transcript])
    mechanics = compose_mechanics(mechanics_text, params["template"], params,
                                  rules=spec.get("rules", []))
    if frame_analysis and frame_analysis.get("palette"):
        mechanics["palette"] = frame_analysis["palette"]
        params["palette_colors"] = frame_analysis["palette"]
    params["mechanics"] = mechanics
    emit("mechanics", "pass",
         "Composed mechanics modules: "
         + ", ".join(m["id"] for m in mechanics.get("modules", []))
         + (f". Unsupported, named honestly: {', '.join(mechanics['unsupported'])}."
            if mechanics.get("unsupported") else ". No unsupported mechanics detected."))

    # --- build (template config, no AI code eval) ---
    emit("build", "pass",
         f"Built playable {params['template']} revival from composed mechanics modules "
         f"({', '.join(m['id'] for m in mechanics.get('modules', []))}), parameterized by spec "
         f"(target {params.get('collect_target')}, lives {params.get('lives')}, "
         f"enemies {params.get('enemy_count')}). Safe module engine only, no generated code is executed.")

    # --- playtest / verifier (deterministic bot simulation) ---
    seed = _safe_seed(payload.get("seed"))
    mech_sim = simulate_mechanics(mechanics, spec.get("rules", []), seed=seed)
    template_sim = simulate_template(params["template"], params, spec.get("rules", []), seed=seed)
    sim = {**template_sim, **mech_sim,
           "log": [{"tick": i, "rule_id": "mechanics", "result": "info", "detail": str(line)}
                   for i, line in enumerate(mech_sim.get("log", []))] + [
               {"tick": 0, "rule_id": "template", "result": template_sim.get("outcome"),
                "detail": f"template bot score {template_sim.get('bot_score')} seed {seed}"}],
           "bot_score": mech_sim.get("bot_score", template_sim.get("bot_score")),
           "outcome": mech_sim.get("outcome", template_sim.get("outcome"))}
    result_by_id = {r["rule_id"]: r for r in sim.get("results", [])}
    rules = []
    for rule in spec.get("rules", []):
        merged = dict(rule)
        res = result_by_id.get(rule.get("id"))
        if res:
            merged["status"] = res["status"]
            merged["reason"] = res.get("reason", "")
        rules.append(merged)
        emit("playtest", merged.get("status", "pending"),
             f"Rule {merged.get('id')} {merged.get('status')}: {merged.get('text','')} — {merged.get('reason','')}",
             rule_id=merged.get("id"))
    fidelity = sim.get("fidelity", fidelity_score(rules))
    emit("judge", "pass" if fidelity >= 80 else "pending",
         f"Fidelity {fidelity:g}% across {len(rules)} rule(s); bot outcome: {sim.get('outcome')} "
         f"(bot score {sim.get('bot_score')}, seed {seed}).",
         fidelity=fidelity)

    failed = [r for r in rules if r.get("status") == "fail"]
    pending = [r for r in rules if r.get("status") == "pending"]
    missing = [f"{r.get('text')} — {r.get('reason','not implemented by template')}" for r in failed]
    missing += [f"Unverified: {r.get('text')} — {r.get('reason','pending')}" for r in pending]
    if failed or pending:
        emit("fix", "pending",
             f"{len(failed)} failing and {len(pending)} pending rule(s) named in the missing list; "
             "template limits are reported, not hidden. Remix or a different template may cover more.",
             fidelity=fidelity)
    else:
        emit("fix", "skipped", "No failing or pending rules; fix stage skipped.", fidelity=fidelity)

    # --- persistence ---
    revival = STORE.create_revival({
        "title": title,
        "youtube_url": url or (f"https://www.youtube.com/watch?v={video_id}" if video_id else ""),
        "video_id": video_id or "",
        "author": metadata.get("author", ""),
        "thumbnail_url": metadata.get("thumbnail_url", ""),
        "description": desc,
        "transcript": transcript,
        "template": params["template"],
        "genre": spec.get("genre") or params["template"],
        "owner_id": owner_id or "",
        "spec": {**spec, "frames": frame_names, "missing": missing,
                 "mechanics": mechanics, "module_chips": module_chips(mechanics, mech_sim),
                 "video": video_info, "frame_analysis": frame_analysis,
                 "synthetic": synthetic},
        "params": params,
        "rules": rules,
        "fidelity": fidelity,
        "source": spec.get("source", "deterministic"),
    })
    run = STORE.add_run(revival["id"], {
        "seed": seed, "fidelity": fidelity,
        "passed": sim.get("passed", 0), "total": sim.get("total", len(rules)),
        "log": sim.get("log", []),
    })
    revival = STORE.get_revival(revival["id"]) or revival
    revival["missing"] = missing
    mode = "live" if spec.get("source", "").startswith("vision") else "deterministic"
    return 200, {
        "ok": True, "video_id": video_id, "mode": mode,
        "metadata": metadata, "spec": spec, "events": events,
        "revival": revival, "game": revival,
        "fidelity": fidelity, "replay_log": sim.get("log", []),
        "run": run, "simulation": {k: sim.get(k) for k in ("template", "seed", "passed", "total", "bot_score", "outcome", "ticks")},
        "mechanics": mechanics, "module_chips": module_chips(mechanics, mech_sim),
        "video": video_info, "frame_analysis": frame_analysis,
        "note": ("Real pipeline: YouTube is oEmbed metadata only, no video downloaded; "
                 "uploaded video frames are extracted locally with ffmpeg. "
                 "Spec is deterministic unless vision ran with a server key. "
                 "Playable revival is a composed safe mechanics-module game, not arbitrary generated code."),
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        try:
            line = fmt % args
        except Exception:
            line = str(fmt)
        # Never log credentials: room player secrets ride in ws handshakes.
        line = re.sub(r"(player_secret=)[^&\s]+", r"\1<redacted>", line)
        line = re.sub(r"(token=)[^&\s]+", r"\1<redacted>", line)
        print(f"{self.address_string()} {line}")

    def send_json(self, obj, status=200, headers=None):
        if self.path.startswith(("/api/auth", "/api/revivals")):
            headers = {**(headers or {}), "Cache-Control": "no-store"}
        body = json.dumps(obj).encode()
        if len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body)
            headers = {**(headers or {}), "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def current_user(self):
        return _user_from_headers(self.headers)

    def secure_cookie(self):
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length < 0:
            raise ValueError("invalid Content-Length")
        if length > MAX_BODY:
            raise ValueError("request body too large (max 8 MB)")
        payload = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        return payload


    def handle_websocket(self, code, qs):
        """RFC6455 room socket. Client must create/join via HTTP first and
        pass player_id; messages are JSON update/start, server broadcasts
        room state. Polling endpoints remain as fallback."""
        room = ROOMS.get_room(code)
        if not room:
            return self.send_json({"error": "room not found"}, 404)
        player_id = (qs.get("player_id") or [""])[0]
        player_secret = (qs.get("player_secret") or [""])[0]
        chosen_protocol = None
        offered = [t.strip() for t in (self.headers.get("Sec-WebSocket-Protocol") or "").split(",")]
        for proto in offered:
            if proto.startswith("secret."):
                player_secret = proto[len("secret."):]
            elif proto:
                chosen_protocol = chosen_protocol or proto
        if not ROOMS.verify_player(code, player_id, player_secret):
            return self.send_json({"error": "player not in room; create or join first"}, 403)
        key = ws_proto.parse_handshake(dict(self.headers.items()))
        if not key:
            return self.send_json({"error": "websocket upgrade required"}, 426)
        self.wfile.write(ws_proto.handshake_response(key, protocol=chosen_protocol))
        self.wfile.flush()
        conn = {"sock": self.connection, "lock": threading.Lock()}
        with WS_LOCK:
            WS_CONNECTIONS.setdefault(room["code"], {})[player_id] = conn
        self.close_connection = True
        try:
            self.connection.settimeout(120)
            with conn["lock"]:
                self.connection.sendall(ws_proto.encode_frame(json.dumps(
                    {"type": "room", "transport": "websocket", "room": ROOMS.get_room(code)})))
            buffer = b""
            fragments = b""
            fragment_opcode = None
            while True:
                chunk = self.connection.recv(65536)
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > 65536 or len(fragments) > 65536:
                    with conn["lock"]:
                        self.connection.sendall(ws_proto.encode_close(1009, "message too big"))
                    return
                while True:
                    frame = ws_proto.decode_frame(buffer)
                    if frame is None:
                        break
                    buffer = buffer[frame["consumed"]:]
                    if not frame["masked"]:
                        raise ValueError("client frames must be masked")
                    opcode, payload = frame["opcode"], frame["payload"]
                    if opcode == ws_proto.OP_PING:
                        with conn["lock"]:
                            self.connection.sendall(ws_proto.encode_pong(payload))
                        continue
                    if opcode == ws_proto.OP_CLOSE:
                        with conn["lock"]:
                            self.connection.sendall(ws_proto.encode_close(1000))
                        return
                    if opcode in (ws_proto.OP_TEXT, ws_proto.OP_BINARY):
                        if fragment_opcode is not None:
                            raise ValueError("new message during fragmented message")
                        fragments, fragment_opcode = payload, opcode
                    elif opcode == ws_proto.OP_CONTINUATION:
                        if fragment_opcode is None:
                            raise ValueError("continuation without start")
                        fragments += payload
                    else:
                        continue
                    if not frame["fin"]:
                        continue
                    message_raw, fragments, fragment_opcode = fragments, b"", None
                    try:
                        message = json.loads(message_raw.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(message, dict):
                        continue
                    if message.get("type") == "update":
                        ROOMS.update_player(code, player_id, message.get("x", 0),
                                            message.get("y", 0), message.get("score", 0))
                    elif message.get("type") == "start":
                        if not ROOMS.is_host(code, player_id, player_secret):
                            continue
                        ROOMS.start_room(code)
                    else:
                        continue
                    _ws_broadcast(room["code"], {"type": "room", "transport": "websocket",
                                                 "room": ROOMS.get_room(code)})
        except (OSError, ValueError):
            pass
        finally:
            with WS_LOCK:
                conns = WS_CONNECTIONS.get(room["code"]) or {}
                if conns.get(player_id) is conn:
                    conns.pop(player_id, None)

    # ---------------- GET ----------------
    def do_GET(self):
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        if path.startswith("/ws/rooms/"):
            return self.handle_websocket(unquote(path.rsplit("/", 1)[-1]), qs)
        if path == "/api/auth/me":
            user = self.current_user()
            if not user and (qs.get("guest") or [""])[0] == "1":
                created = ACCOUNTS.create_guest()
                return self.send_json({"ok": True, "user": created["user"]}, 200,
                                      {"Set-Cookie": make_session_cookie(created["token"], secure=self.secure_cookie())})
            if user and not user.get("is_guest"):
                user = {**user, "email_verified": ACCOUNTS.is_email_verified(user["id"])}
            return self.send_json({"ok": True, "user": user})
        if path == "/api/auth/sessions":
            user = self.current_user()
            if not user:
                return self.send_json({"error": "not signed in"}, 401)
            token = parse_cookies(self.headers.get("Cookie") or "").get(SESSION_COOKIE_NAME, "")
            return self.send_json({"ok": True, "sessions": ACCOUNTS.list_sessions(user["id"], token)})
        if path == "/api/health":
            return self.send_json({
                "ok": True, "app": "revive",
                "live_key_present": bool(os.environ.get("ANTHROPIC_API_KEY")),
                "stages": STAGES, "templates": list(TEMPLATES),
                "saved_revivals": len(STORE.list_revivals()),
                "mechanics_modules": sorted(MECHANIC_MODULES),
                "websocket_rooms": True, "accounts": True,
                "video_upload": True, "ffmpeg": bool(shutil.which("ffmpeg")),
                "mode": "phase 3 production hardening (demo catalog labeled separately)",
                "version": APP_VERSION,
                "llm": llm_status(),
                "dev_outbox": _dev_outbox(),
                "perf": STORE.store_perf(),
                "matchmaking": True, "anticheat": True,
                "export_import": True,
            })
        if path == "/api/admin/perf":
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self.send_json({"error": "local only"}, 403)
            return self.send_json({"ok": True, "perf": STORE.store_perf(),
                                   "jobs": len(JOBS), "saved_revivals": STORE.count_revivals()})
        if path == "/api/catalog":
            user = self.current_user()
            return self.send_json({"games": GAMES, "stats": catalog_stats(),
                                   "demo_data": True, "user": user,
                                   "saved": STORE.list_revivals(user["id"] if user else None)})
        if path == "/api/revivals":
            user = self.current_user()
            try:
                limit = min(500, max(1, int((qs.get("limit") or ["50"])[0])))
                offset = max(0, int((qs.get("offset") or ["0"])[0]))
            except ValueError:
                return self.send_json({"error": "invalid pagination"}, 400)
            owner = user["id"] if user else None
            return self.send_json({"revivals": STORE.list_revivals(owner, limit=limit, offset=offset),
                                   "total": STORE.count_revivals(owner),
                                   "limit": limit, "offset": offset, "user": user})
        if path.startswith("/api/revivals/") and path.endswith("/export"):
            rid = unquote(path.split("/")[3])
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rid):
                return self.send_json({"error": "revival not found"}, 404)
            user = self.current_user()
            exported = export_revival(STORE, rid, user["id"] if user else None)
            if not exported:
                return self.send_json({"error": "revival not found"}, 404)
            body = json.dumps(exported, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Disposition", f'attachment; filename="revive-{rid}.json"')
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/queue/"):
            entry_id = unquote(path.rsplit("/", 1)[-1])
            qtoken = self.headers.get("X-Queue-Token") or (qs.get("token") or [""])[0]
            if not qtoken:
                return self.send_json({"error": "queue entry token required"}, 403)
            ROOMS.cleanup_idle_rooms()
            entry = MATCHMAKING.queue_status(entry_id, token=qtoken)
            if not entry:
                return self.send_json({"error": "queue entry not found"}, 404)
            return self.send_json({"ok": True, "entry": entry})
        if path.startswith("/api/revivals/"):
            rid = unquote(path.rsplit("/", 1)[-1])
            revival = STORE.get_revival(rid)
            if not revival or not _can_access(revival, self.current_user()):
                return self.send_json({"error": "revival not found"}, 404)
            revival["missing"] = _missing_from_rules(revival.get("rules", []))
            return self.send_json({"revival": revival, "game": revival,
                                   "runs": STORE.list_runs(rid, limit=20), "runs_total": STORE.count_runs(rid)})
        if path.startswith("/api/jobs/"):
            job_id = unquote(path.rsplit("/", 1)[-1])
            with JOBS_LOCK:
                cutoff = time.time() - 3600
                for old in [k for k, v in JOBS.items() if v.get("created_at", 0) < cutoff]:
                    JOBS.pop(old, None)
                job = JOBS.get(job_id)
            user = self.current_user()
            if not job or (job.get("owner_id") and (not user or user["id"] != job["owner_id"])):
                return self.send_json({"error": "job not found"}, 404)
            return self.send_json({k: v for k, v in job.items() if k not in ("owner_id", "created_at")})
        if path.startswith("/api/rooms/"):
            code = unquote(path.rsplit("/", 1)[-1])
            room = ROOMS.get_room(code)
            return self.send_json({"room": room} if room else {"error": "room not found"},
                                  200 if room else 404)
        if path.startswith("/api/games/"):
            game = get_game(path.rsplit("/", 1)[-1])
            return self.send_json({"game": game} if game else {"error": "game not found"},
                                  200 if game else 404)
        if path == "/api/demo-events":
            wanted = (qs.get("game") or [""])[0]
            game = get_game(wanted) if wanted else (GAMES[0] if GAMES else None)
            if wanted and not game:
                return self.send_json({"error": "game not found"}, 404)
            if not game:
                return self.send_json({"error": "no games"}, 404)
            return self.send_json({"game_id": game["id"], "mode": "demo-cached",
                                   "events": demo_events(game),
                                   "replay_log": replay_rules(game.get("rules", [])),
                                   "fidelity": fidelity_score(game.get("rules", []))})
        if path.startswith("/uploads/"):
            rel = unquote(path[len("/uploads/"):])
            parts = [part for part in rel.split("/") if part not in ("", ".", "..")]
            target = (UPLOAD_DIR.joinpath(*parts)).resolve() if parts else UPLOAD_DIR.resolve()
            if UPLOAD_DIR.resolve() not in target.parents or not target.is_file():
                return self.send_json({"error": "not found"}, 404)
            upload_owner = STORE.upload_owner(target.name)
            if upload_owner:
                caller = self.current_user()
                if not caller or caller["id"] != upload_owner:
                    return self.send_json({"error": "not found"}, 404)
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(str(target))[0] or "application/octet-stream")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        # static
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (WEB / rel).resolve()
        if WEB.resolve() not in target.parents and target != WEB.resolve():
            return self.send_json({"error": "forbidden"}, 403)
        if not target.is_file():
            return self.send_json({"error": "not found", "path": path}, 404)
        data = target.read_bytes()
        etag = '"' + hashlib.sha256(data).hexdigest()[:16] + '"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        gzipped = False
        if len(data) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "") and (
                ctype.startswith("text/") or "javascript" in ctype or ctype == "application/json"):
            data = gzip.compress(data)
            gzipped = True
        self.send_response(200)
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Type", ctype)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; "
                         "connect-src 'self' ws: wss:; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ---------------- DELETE ----------------
    def do_DELETE(self):
        u = urlparse(self.path)
        if u.path == "/api/auth/sessions/others":
            user = self.current_user()
            if not user:
                return self.send_json({"error": "not signed in"}, 401)
            token = parse_cookies(self.headers.get("Cookie") or "").get(SESSION_COOKIE_NAME, "")
            return self.send_json({"ok": True, "revoked": ACCOUNTS.revoke_other_sessions(user["id"], token)})
        if u.path.startswith("/api/auth/sessions/"):
            user = self.current_user()
            if not user:
                return self.send_json({"error": "not signed in"}, 401)
            ref = unquote(u.path.rsplit("/", 1)[-1])
            ok = ACCOUNTS.revoke_session(user["id"], ref)
            return self.send_json({"ok": ok}, 200 if ok else 404)
        if u.path == "/api/auth/account":
            user = self.current_user()
            if not user:
                return self.send_json({"error": "not signed in"}, 401)
            for revival in STORE.list_owned_revivals(user["id"]):
                _delete_revival_artifacts(revival)
                STORE.delete_revival(revival["id"])
            ACCOUNTS.delete_account(user["id"])
            return self.send_json({"ok": True}, 200,
                                  {"Set-Cookie": clear_session_cookie(secure=self.secure_cookie())})
        if u.path.startswith("/api/revivals/"):
            rid = unquote(u.path.rsplit("/", 1)[-1])
            revival = STORE.get_revival(rid)
            if not revival or not _can_access(revival, self.current_user()):
                return self.send_json({"error": "revival not found"}, 404)
            _delete_revival_artifacts(revival)
            ok = STORE.delete_revival(rid)
            return self.send_json({"ok": ok} if ok else {"error": "revival not found"},
                                  200 if ok else 404)
        return self.send_json({"error": "not found"}, 404)

    # ---------------- POST ----------------
    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/upload-video":
            qs = parse_qs(u.query)
            filename = (qs.get("filename") or ["video.mp4"])[0]
            if _rate_limited(f"upload:{self.client_address[0]}", 20):
                return self.send_json({"error": "too many uploads, slow down"}, 429)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self.send_json({"error": "invalid Content-Length"}, 400)
            if length <= 0 or length > MAX_VIDEO_BYTES:
                return self.send_json({"error": "video must be 1 byte to 50 MB"}, 400)
            raw = self.rfile.read(length)
            saved = save_video(UPLOAD_DIR, filename, raw)
            if not saved.get("ok"):
                return self.send_json({"error": saved.get("error") or "video rejected"}, 400)
            probe = probe_video(saved["path"])
            if not probe.get("ok"):
                delete_artifacts([saved["path"]])
                return self.send_json({"error": "video could not be probed; file may be corrupt"}, 400)
            user = self.current_user()
            STORE.register_upload(saved["stored_name"], user["id"] if user else "", "video")
            return self.send_json({"ok": True, "stored_name": saved["stored_name"],
                                   "size": saved["size"], "ext": saved["ext"],
                                   "url": f"/uploads/videos/{saved['stored_name']}",
                                   "probe": probe}, 201)
        try:
            payload = self.read_json()
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)
        except Exception:
            return self.send_json({"error": "invalid json"}, 400)


        if u.path in ("/api/auth/guest", "/api/auth/signup", "/api/auth/login") and \
                _rate_limited(f"auth:{self.client_address[0]}", 60):
            return self.send_json({"error": "too many auth attempts, slow down"}, 429)
        if u.path == "/api/auth/guest":
            created = ACCOUNTS.create_guest(str(payload.get("display_name") or "Guest"))
            return self.send_json({"ok": True, "user": created["user"]}, 201,
                                  {"Set-Cookie": make_session_cookie(created["token"], secure=self.secure_cookie())})
        if u.path == "/api/auth/signup":
            current = self.current_user()
            result = ACCOUNTS.signup(str(payload.get("email") or ""),
                                     str(payload.get("password") or ""),
                                     payload.get("display_name"),
                                     guest_user_id=current["id"] if current and current.get("is_guest") else None)
            if result.get("error"):
                return self.send_json({"error": result["error"]}, 400)
            if current and not current.get("is_guest"):
                claim_revivals(STORE.conn, STORE.lock, current["id"], result["user"]["id"])
            return self.send_json({"ok": True, "user": result["user"],
                                   "claimed_guest_revivals": bool(current and current.get("is_guest"))}, 201,
                                  {"Set-Cookie": make_session_cookie(result["token"], secure=self.secure_cookie())})
        if u.path == "/api/auth/login":
            lkey = f"{self.client_address[0]}:{str(payload.get('email') or '').lower()}"
            akey = f"account:{str(payload.get('email') or '').lower()}"
            if ACCOUNT_LIMITER.is_limited(akey):
                return self.send_json({"error": "account temporarily locked after too many failed attempts",
                                       "lockout_seconds": ACCOUNT_LIMITER.lockout_remaining(akey)}, 429)
            if AUTH_LIMITER.is_limited(lkey):
                return self.send_json({"error": "account temporarily locked after too many failed attempts",
                                       "lockout_seconds": AUTH_LIMITER.lockout_remaining(lkey)}, 429)
            result = ACCOUNTS.login(str(payload.get("email") or ""), str(payload.get("password") or ""))
            if result.get("error"):
                AUTH_LIMITER.record_failure(lkey)
                ACCOUNT_LIMITER.record_failure(akey)
                return self.send_json({"error": result["error"]}, 401)
            AUTH_LIMITER.record_success(lkey)
            ACCOUNT_LIMITER.record_success(akey)
            current = self.current_user()
            claimed = 0
            if current and current.get("is_guest"):
                claimed = claim_revivals(STORE.conn, STORE.lock, current["id"], result["user"]["id"])
            return self.send_json({"ok": True, "user": result["user"], "claimed_guest_revivals": claimed}, 200,
                                  {"Set-Cookie": make_session_cookie(result["token"], secure=self.secure_cookie())})
        if u.path == "/api/auth/logout":
            token = parse_cookies(self.headers.get("Cookie") or "").get(SESSION_COOKIE_NAME)
            if token:
                ACCOUNTS.logout(token)
            return self.send_json({"ok": True}, 200,
                                  {"Set-Cookie": clear_session_cookie(secure=self.secure_cookie())})
        if u.path == "/api/auth/forgot":
            key = f"{self.client_address[0]}:{str(payload.get('email') or '').lower()}"
            if AUTH_LIMITER.is_limited(key):
                return self.send_json({"error": "too many attempts, try again later",
                                       "lockout_seconds": AUTH_LIMITER.lockout_remaining(key)}, 429)
            AUTH_LIMITER.record_failure(key)
            ACCOUNTS.request_password_reset(str(payload.get("email") or ""), mailer=_mailer())
            return self.send_json({"ok": True, "dev_outbox": _dev_outbox(),
                                   "note": "If that account exists, a reset message was created. Tokens are only visible in the local dev outbox when REVIVE_DEV_OUTBOX=1."})
        if u.path == "/api/auth/reset":
            key = f"reset:{self.client_address[0]}"
            if AUTH_LIMITER.is_limited(key):
                return self.send_json({"error": "too many attempts, try again later",
                                       "lockout_seconds": AUTH_LIMITER.lockout_remaining(key)}, 429)
            result = ACCOUNTS.reset_password(str(payload.get("token") or ""), str(payload.get("password") or ""))
            if result.get("error"):
                AUTH_LIMITER.record_failure(key)
                return self.send_json({"error": result["error"]}, 400)
            AUTH_LIMITER.record_success(key)
            return self.send_json({"ok": True})
        if u.path == "/api/auth/verify-email":
            if AUTH_LIMITER.is_limited(f"verify:{self.client_address[0]}"):
                return self.send_json({"error": "too many attempts, try again later"}, 429)
            AUTH_LIMITER.record_failure(f"verify:{self.client_address[0]}")
            ok = ACCOUNTS.verify_email(str(payload.get("token") or ""))
            return self.send_json({"ok": ok}, 200 if ok else 400)
        if u.path == "/api/auth/resend-verify":
            if _rate_limited(f"resend-verify:{self.client_address[0]}", 5, window=900):
                return self.send_json({"error": "too many attempts, slow down"}, 429)
            user = self.current_user()
            if not user or user.get("is_guest"):
                return self.send_json({"error": "sign in with an email account first"}, 401)
            ACCOUNTS.create_verify_token(user["id"], mailer=_mailer())
            return self.send_json({"ok": True, "dev_outbox": _dev_outbox()})
        if u.path == "/api/revivals/import":
            user = self.current_user()
            if not user:
                return self.send_json({"error": "not signed in"}, 401)
            ok, errors = validate_import(payload)
            if not ok:
                return self.send_json({"error": "invalid import", "errors": errors}, 400)
            try:
                revival = import_revival(STORE, payload, user["id"])
            except ValueError as exc:
                return self.send_json({"error": str(exc)}, 400)
            return self.send_json({"ok": True, "revival": revival}, 201)
        if u.path == "/api/queue/join":
            if _rate_limited(f"queue:{self.client_address[0]}", 30):
                return self.send_json({"error": "too many queue joins, slow down"}, 429)
            user = self.current_user()
            ROOMS.cleanup_idle_rooms()
            entry = MATCHMAKING.join_queue(user_ref=user["id"] if user else "",
                                           player_name=str(payload.get("name") or (user or {}).get("display_name") or "Player"),
                                           template=str(payload.get("template") or "arena"),
                                           mode=str(payload.get("mode") or "versus"))
            matches = MATCHMAKING.tick()
            mine = None
            for match in matches:
                for player in match.get("players", []):
                    if player.get("entry_id") == entry.get("entry_id") or player.get("entry_id") == entry.get("id"):
                        mine = {"room_code": match["room_code"], "player": player, "solo": match.get("solo")}
            refreshed = MATCHMAKING.queue_status(entry.get("entry_id") or entry.get("id"))
            if refreshed:
                refreshed["entry_token"] = entry.get("entry_token")
                entry = refreshed
            return self.send_json({"ok": True, "entry": entry, "match": mine,
                                   "note": "If still waiting, poll GET /api/queue/<entry_id>; when matched, join the room code via the room join button to claim your seat."}, 201)
        if u.path.startswith("/api/queue/") and u.path.endswith("/cancel"):
            entry_id = unquote(u.path.split("/")[3])
            qtoken = self.headers.get("X-Queue-Token") or str(payload.get("token") or "")
            if not qtoken:
                return self.send_json({"error": "queue entry token required"}, 403)
            ok = MATCHMAKING.cancel_queue(entry_id, token=qtoken)
            return self.send_json({"ok": ok}, 200 if ok else 404)
        if u.path == "/api/fixture/import":
            if _rate_limited(f"fixture:{self.client_address[0]}", 20):
                return self.send_json({"error": "too many fixture imports, slow down"}, 429)
            payload = {"synthetic_fixture": True, "offline": True,
                       "seed": payload.get("seed")}
            user = self.current_user()
            try:
                status, result = run_pipeline(payload, owner_id=user["id"] if user else "")
            except Exception as exc:
                return self.send_json({"error": f"pipeline failed ({type(exc).__name__})"}, 500)
            return self.send_json(result, status)

        if u.path == "/api/revive":
            if _rate_limited(f"revive:{self.client_address[0]}", 20):
                return self.send_json({"error": "too many revive runs, slow down"}, 429)
            if payload.get("async"):
                job_id = uuid.uuid4().hex[:12]
                job_owner = (self.current_user() or {}).get("id", "")
                with JOBS_LOCK:
                    JOBS[job_id] = {"job_id": job_id, "status": "running", "events": [],
                                    "result": None, "error": None,
                                    "owner_id": job_owner, "created_at": time.time()}

                owner_id = (self.current_user() or {}).get("id", "")
                def work():
                    try:
                        status, result = run_pipeline(payload, owner_id=owner_id)
                        with JOBS_LOCK:
                            JOBS[job_id] = {"job_id": job_id,
                                            "status": "done" if status == 200 else "error",
                                            "events": result.get("events", []),
                                            "result": result,
                                            "error": result.get("error"),
                                            "owner_id": job_owner, "created_at": time.time()}
                    except Exception as exc:  # never leak internals/keys
                        with JOBS_LOCK:
                            JOBS[job_id] = {"job_id": job_id, "status": "error", "events": [],
                                            "result": None, "error": f"pipeline failed ({type(exc).__name__})",
                                            "owner_id": job_owner, "created_at": time.time()}

                threading.Thread(target=work, daemon=True).start()
                return self.send_json({"ok": True, "job_id": job_id, "status": "running",
                                       "poll": f"/api/jobs/{job_id}"}, 202)
            user = self.current_user()
            try:
                status, result = run_pipeline(payload, owner_id=user["id"] if user else "")
            except Exception as exc:
                return self.send_json({"error": f"pipeline failed ({type(exc).__name__})"}, 500)
            return self.send_json(result, status)

        if u.path == "/api/upload":
            if _rate_limited(f"upload:{self.client_address[0]}", 20):
                return self.send_json({"error": "too many uploads, slow down"}, 429)
            try:
                raw = base64.b64decode(str(payload.get("data_base64") or ""), validate=False)
            except Exception:
                return self.send_json({"error": "data_base64 is not valid base64"}, 400)
            saved = save_upload(UPLOAD_DIR, str(payload.get("filename") or "frame.png"), raw)
            if not saved.get("ok"):
                return self.send_json({"error": saved.get("error") or "upload rejected"}, 400)
            user = self.current_user()
            STORE.register_upload(saved["stored_name"], user["id"] if user else "", "frame")
            return self.send_json({"ok": True, **saved, "url": f"/uploads/{saved['stored_name']}"})

        if u.path == "/api/remix":
            existing = {}
            if payload.get("revival_id"):
                found = STORE.get_revival(str(payload["revival_id"]))
                if not found or not _can_access(found, self.current_user()):
                    return self.send_json({"error": "revival not found"}, 404)
                existing = found.get("params") or {}
            merged = {**existing, **{k: v for k, v in payload.items() if v is not None}}
            try:
                params = clamp_params(merged)
            except Exception:
                return self.send_json({"error": "invalid remix parameters"}, 400)
            params["template"] = merged.get("template") if merged.get("template") in TEMPLATES else "arena"
            if isinstance(merged.get("mechanics"), dict):
                mech = validate_config({**merged["mechanics"], "template": params["template"],
                                        "params": {**params, **(merged["mechanics"].get("params") or {})}})
                params["mechanics"] = mech
            if isinstance(merged.get("palette_colors"), list):
                import re as _re
                params["palette_colors"] = [c.lower() for c in merged["palette_colors"][:5]
                                            if isinstance(c, str) and _re.fullmatch(r"#[0-9a-fA-F]{6}", c)]
            revival = None
            if payload.get("revival_id"):
                revival = STORE.update_params(str(payload["revival_id"]), params)
            return self.send_json({"ok": True, "params": params, "revival": revival})

        if u.path.startswith("/api/revivals/") and u.path.endswith("/verify"):
            rid = unquote(u.path.split("/")[3])
            revival = STORE.get_revival(rid)
            if not revival or not _can_access(revival, self.current_user()):
                return self.send_json({"error": "revival not found"}, 404)
            raw_params = revival.get("params") or {}
            params = clamp_params(raw_params)
            template = revival.get("template") or "arena"
            seed = _safe_seed(payload.get("seed"))
            if isinstance(raw_params.get("mechanics"), dict):
                mech = validate_config(raw_params["mechanics"])
                mech_sim = simulate_mechanics(mech, revival.get("rules", []), seed=seed)
                sim = {**mech_sim, "log": [{"tick": i, "rule_id": "mechanics",
                                             "result": "info", "detail": str(line)}
                                            for i, line in enumerate(mech_sim.get("log", []))]}
            else:
                sim = simulate_template(template, params, revival.get("rules", []), seed=seed)
            by_id = {r["rule_id"]: r for r in sim.get("results", [])}
            rules = []
            for rule in revival.get("rules", []):
                merged = dict(rule)
                if merged.get("id") in by_id:
                    merged["status"] = by_id[merged["id"]]["status"]
                    merged["reason"] = by_id[merged["id"]].get("reason", "")
                rules.append(merged)
            STORE.update_rules(rid, rules)
            run = STORE.add_run(rid, {"seed": seed, "fidelity": sim.get("fidelity", 0),
                                      "passed": sim.get("passed", 0),
                                      "total": sim.get("total", len(rules)),
                                      "log": sim.get("log", [])})
            return self.send_json({"ok": True, "revival": STORE.get_revival(rid),
                                   "run": run, "replay_log": sim.get("log", []),
                                   "fidelity": sim.get("fidelity")})

        if u.path == "/api/rooms":
            if _rate_limited(f"rooms:{self.client_address[0]}", 30):
                return self.send_json({"error": "too many rooms, slow down"}, 429)
            rid = str(payload.get("revival_id") or "")
            found = STORE.get_revival(rid) if rid else None
            if rid and not found and not get_game(rid):
                return self.send_json({"error": "revival not found"}, 404)
            if found and not _can_access(found, self.current_user()):
                return self.send_json({"error": "revival not found"}, 404)
            user = self.current_user()
            room = ROOMS.create_room(rid, str(payload.get("host_name") or payload.get("name")
                                              or (user or {}).get("display_name") or "Host"))
            return self.send_json({"ok": True, "room": room, "transport": "websocket",
                                   "ws_url": f"/ws/rooms/{room['code']}",
                                   "note": "WebSocket rooms with polling fallback. Bots fill to 4."}, 201)
        if u.path.startswith("/api/rooms/"):
            parts = u.path.strip("/").split("/")
            if len(parts) == 4:
                code, action = unquote(parts[2]), parts[3]
                if action == "join":
                    if _rate_limited(f"room-join:{self.client_address[0]}", 30):
                        return self.send_json({"error": "too many room joins, slow down"}, 429)
                    user = self.current_user()
                    room = ROOMS.join_room(code, str(payload.get("name")
                                                     or (user or {}).get("display_name") or "Player"))
                    if room:
                        _ws_broadcast(room["code"], {"type": "room", "transport": "websocket", "room": room})
                    return self.send_json({"ok": True, "room": room} if room else {"error": "room not found or full"},
                                          200 if room else 404)
                if action == "heartbeat":
                    if not ROOMS.verify_player(code, str(payload.get("player_id") or ""),
                                               str(payload.get("player_secret") or "")):
                        return self.send_json({"error": "player credentials required"}, 403)
                    room = ROOMS.heartbeat(code, str(payload.get("player_id") or ""))
                    return self.send_json({"ok": True, "room": room} if room else {"error": "room or player not found"},
                                          200 if room else 404)
                if action == "start":
                    if not ROOMS.is_host(code, str(payload.get("player_id") or ""),
                                         str(payload.get("player_secret") or "")):
                        return self.send_json({"error": "host credentials required"}, 403)
                    room = ROOMS.start_room(code)
                    if room:
                        _ws_broadcast(room["code"], {"type": "room", "transport": "websocket", "room": room})
                    return self.send_json({"ok": True, "room": room} if room else {"error": "room not found"},
                                          200 if room else 404)
                if action == "update":
                    if not ROOMS.verify_player(code, str(payload.get("player_id") or ""),
                                               str(payload.get("player_secret") or "")):
                        return self.send_json({"error": "player credentials required"}, 403)
                    room = ROOMS.update_player(code, str(payload.get("player_id") or ""),
                                               payload.get("x", 0), payload.get("y", 0),
                                               payload.get("score", 0))
                    return self.send_json({"ok": True, "room": room} if room else {"error": "room or player not found"},
                                          200 if room else 404)
        return self.send_json({"error": "not found"}, 404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8766")))
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    args = ap.parse_args()
    (UPLOAD_DIR / "videos").mkdir(parents=True, exist_ok=True)
    (UPLOAD_DIR / "frames").mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Revive app at http://{args.host}:{args.port}  "
          f"(phase 3, llm={llm_status()}, db={DB_PATH})")
    server.serve_forever()


if __name__ == "__main__":
    main()
