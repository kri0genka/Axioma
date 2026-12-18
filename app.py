import asyncio
import base64
import ctypes
import gzip
import json
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor

import webview

APP_NAME = "Axioma"
API_URL = "https://discord.com/api/v9/applications/detectable"
DISCORD_API = "https://discord.com/api/v10"
BASE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()), APP_NAME)
CACHE_FILE = os.path.join(BASE_DIR, "games_cache.json")
ICON_DIR = os.path.join(BASE_DIR, "icons")
# Discord отдаёт список заданий обычному браузеру (Chrome), а прогресс — только «клиенту»
# с Electron в User-Agent. Поэтому для чтения и для heartbeat используем разные отпечатки.
DISCORD_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DISCORD_CLIENT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) discord/1.0.9180 Chrome/138.0.7204.251 Electron/37.4.0 Safari/537.36"
)

# Приоритет типов заданий — как у самого клиента Discord (сначала видео, потом игра).
TASK_PRIORITY = (
    "WATCH_VIDEO",
    "PLAY_ON_DESKTOP",
    "STREAM_ON_DESKTOP",
    "PLAY_ACTIVITY",
    "WATCH_VIDEO_ON_MOBILE",
    "PLAY_ON_DESKTOP_V2",
)

FALLBACK = [
    {"id": "fb1", "name": "Minecraft", "exe": "javaw.exe", "exes": ["javaw.exe"], "icon": None},
    {"id": "fb2", "name": "Counter-Strike 2", "exe": "cs2.exe", "exes": ["cs2.exe"], "icon": None},
    {"id": "fb3", "name": "Dota 2", "exe": "dota2.exe", "exes": ["dota2.exe"], "icon": None},
    {"id": "fb4", "name": "Roblox", "exe": "robloxplayerbeta.exe", "exes": ["robloxplayerbeta.exe"], "icon": None},
]


def resource(rel):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


def _bad_part(p):
    return p in (".", "..") or ":" in p or any(c in p for c in '<>"|?*')


def _clean_token(token):
    """Убирает кавычки, переводы строк и префикс Bearer из скопированного токена."""
    t = (token or "").strip().strip("\"'").strip()
    if t.lower().startswith("bearer"):
        t = t[len("bearer"):]
    t = re.sub(r"\s+", "", t)
    return t.strip("\"'")


def _as_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _decode_json(raw, content_encoding=""):
    """Декодирует ответ Discord (в т.ч. gzip/deflate) в dict/list."""
    if not raw:
        return {}
    enc = (content_encoding or "").lower()
    try:
        if "gzip" in enc:
            raw = gzip.decompress(raw)
        elif "deflate" in enc:
            raw = zlib.decompress(raw)
    except Exception:
        pass
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text) if text.strip() else {}
    except Exception:
        return {"error": text.strip()[:500] or "пустой ответ Discord"}


def _super_properties(web=True):
    if web:
        # Такой набор заголовков Discord принимает от веб-клиента для /quests/@me.
        props = {
            "os": "Windows",
            "browser": "Chrome",
            "device": "",
            "system_locale": "ru",
            "has_client_mods": False,
            "browser_user_agent": DISCORD_WEB_UA,
            "browser_version": "131.0.0.0",
            "os_version": "10",
            "referrer": "",
            "referring_domain": "",
            "referrer_current": "",
            "referring_domain_current": "",
            "release_channel": "stable",
            "client_build_number": random.randint(400000, 500000),
            "client_event_source": None,
            "client_launch_id": str(uuid.uuid4()),
            "client_app_state": "focused",
        }
    else:
        build = random.randint(480000, 500000)
        props = {
            "os": "Windows",
            "browser": "Discord Client",
            "release_channel": "stable",
            "client_version": "1.0.9180",
            "os_version": "10.0.22631",
            "os_arch": "x64",
            "app_arch": "x64",
            "system_locale": "ru",
            "client_build_number": build,
            "native_build_number": build,
            "client_event_source": None,
            "client_launch_id": str(uuid.uuid4()),
            "client_app_state": "focused",
        }
    return base64.b64encode(json.dumps(props, separators=(",", ":")).encode("utf-8")).decode("ascii")


class Api:
    """Методы без «_» доступны из интерфейса (window.pywebview.api.*)."""

    def __init__(self):
        self._procs = {}
        self._by_id = {}
        self._rpc = None
        self._rpcs = {}  # gid -> (Presence, loop)
        self._hashes = {}
        self._quest_stop = threading.Event()
        self._quest_thread = None
        self._quest_status = {"active": False, "text": "", "progress": 0, "target": 0, "done": False, "error": ""}

    # ---------- список игр ----------
    def get_games(self):
        os.makedirs(BASE_DIR, exist_ok=True)
        games = None
        try:
            req = urllib.request.Request(API_URL, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                data = json.loads(r.read().decode("utf-8"))
            games = self._reduce(data)
            with open(CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(games, f)
        except Exception:
            if os.path.exists(CACHE_FILE):
                try:
                    with open(CACHE_FILE, "r", encoding="utf-8") as f:
                        games = json.load(f)
                except Exception:
                    games = None
        if not games:
            games = FALLBACK
        self._by_id = {g["id"]: g for g in games}
        return games

    @staticmethod
    def _reduce(data):
        best = {}
        for app in data:
            name = (app.get("name") or "").strip()
            if not name:
                continue
            exes = []
            for ex in app.get("executables") or []:
                if ex.get("os") != "win32" or ex.get("is_launcher"):
                    continue
                raw = ex.get("name", "").lstrip(">").replace("\\", "/")
                parts = [x for x in raw.split("/") if x]
                if not parts or any(_bad_part(x) for x in parts):
                    continue
                clean = "/".join(parts)
                if clean not in exes:
                    exes.append(clean)
            if not exes:
                continue
            # Предпочитаем exe с путём (например, bin/win64/game.exe), так как Discord проверяет хвост пути
            exes.sort(key=lambda s: (0 if "/" in s else 1, len(s)))
            item = {
                "id": str(app["id"]),
                "name": name,
                "exe": exes[0],
                "exes": exes,
                "icon": app.get("icon"),
            }
            cur = best.get(name.lower())
            if cur is None or (not cur["icon"] and item["icon"]):
                best[name.lower()] = item
        return sorted(best.values(), key=lambda g: g["name"].lower())

    # ---------- иконки ----------
    def _fetch_json(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))

    def _resolve_hashes(self, ids):
        need = [i for i in ids if i not in self._hashes]
        for k in range(0, len(need), 20):
            chunk = need[k:k + 20]
            try:
                q = "&".join("application_ids=" + i for i in chunk)
                for app in self._fetch_json("https://discord.com/api/v9/applications/public?" + q):
                    if app.get("icon"):
                        self._hashes[str(app["id"])] = app["icon"]
            except Exception:
                pass
        left = [i for i in need if i not in self._hashes]
        if left:
            def one(i):
                try:
                    d = self._fetch_json("https://discord.com/api/v9/applications/%s/rpc" % i)
                    if d.get("icon"):
                        self._hashes[i] = d["icon"]
                except Exception:
                    pass
            with ThreadPoolExecutor(8) as ex:
                list(ex.map(one, left))

    def _icon_file(self, gid, known=None):
        path = os.path.join(ICON_DIR, gid + ".png")
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path
        h = known or self._hashes.get(gid)
        if not h:
            return None
        try:
            req = urllib.request.Request(
                "https://cdn.discordapp.com/app-icons/%s/%s.png?size=128" % (gid, h),
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read()
            os.makedirs(ICON_DIR, exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
            return path
        except Exception:
            return None

    def get_icons(self, ids):
        ids = [str(i) for i in ids]
        os.makedirs(ICON_DIR, exist_ok=True)
        missing = [i for i in ids if not os.path.exists(os.path.join(ICON_DIR, i + ".png"))]
        for i in missing:
            h = (self._by_id.get(i) or {}).get("icon")
            if h:
                self._hashes[i] = h
        self._resolve_hashes(missing)
        out = {}
        with ThreadPoolExecutor(8) as ex:
            for i, path in zip(ids, ex.map(self._icon_file, ids)):
                if path:
                    with open(path, "rb") as f:
                        out[i] = "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")
        return out

    # ---------- запуск игры ----------
    @staticmethod
    def _start_ts(hours):
        try:
            h = max(0.0, min(float(hours or 0), 9999.0))
        except (TypeError, ValueError):
            h = 0.0
        return int(time.time() - h * 3600)

    def _start_rpc(self, gid, hours=0):
        from pypresence import Presence
        loop = asyncio.new_event_loop()
        rpc = Presence(gid, loop=loop)
        rpc.connect()
        rpc.update(start=self._start_ts(hours))
        self._rpcs[gid] = (rpc, loop)

    # Подменяемые строки метаданных (см. stub.rc): (заполнитель, вид значения)
    _META_FIELDS = (
        ("A" * 64, "name"),   # FileDescription
        ("B" * 64, "name"),   # ProductName
        ("C" * 60, "exe"),    # OriginalFilename (перед .exe)
        ("D" * 48, "name"),   # CompanyName
        ("E" * 48, "stem"),   # InternalName
    )

    @staticmethod
    def _fit_u16(text, chars):
        """Кодирует строку в UTF-16LE ровно на chars символов (с дополнением пробелами)."""
        out = []
        used = 0
        for ch in text:
            need = 2 if ord(ch) < 0x10000 else 4
            if used + need > chars * 2:
                break
            out.append(ch)
            used += need
        pad = chars - used // 2
        return ("".join(out) + " " * pad).encode("utf-16-le")

    def _patch_metadata(self, path, g):
        """Подменяет VersionInfo скопированного exe на название игры и имя exe."""
        try:
            with open(path, "rb") as f:
                data = f.read()
            exe_name = g["exe"].split("/")[-1]
            stem = exe_name[:-4] if exe_name.lower().endswith(".exe") else exe_name
            vals = {"name": g["name"], "exe": stem, "stem": stem}
            changed = False
            for marker, kind in self._META_FIELDS:
                old = marker.encode("utf-16-le")
                if old not in data:
                    continue
                new = self._fit_u16(vals[kind], len(marker))
                data = data.replace(old, new)
                changed = True
            if changed:
                with open(path, "wb") as f:
                    f.write(data)
        except Exception:
            pass

    def _ensure_ico(self, gid, hint=None):
        """Делает .ico из скачанной PNG-иконки игры (ICO-контейнер с PNG внутри)."""
        png = os.path.join(ICON_DIR, gid + ".png")
        ico = os.path.join(ICON_DIR, gid + ".ico")
        if not os.path.exists(png):
            h = hint or self._hashes.get(gid)
            if h:
                self._hashes.setdefault(gid, h)
                self._icon_file(gid, h)
            if not os.path.exists(png):
                return None
        try:
            if os.path.exists(ico) and os.path.getmtime(ico) >= os.path.getmtime(png):
                return ico
            with open(png, "rb") as f:
                data = f.read()
            if data[:8] != b"\x89PNG\r\n\x1a\n" or len(data) < 33:
                return None
            w = int.from_bytes(data[16:20], "big")
            hgt = int.from_bytes(data[20:24], "big")
            bw = 0 if w >= 256 else w
            bh = 0 if hgt >= 256 else hgt
            header = struct.pack("<HHH", 0, 1, 1) + struct.pack(
                "<BBBBHHII", bw, bh, 0, 0, 1, 32, len(data), 22)
            with open(ico, "wb") as f:
                f.write(header + data)
            return ico
        except Exception:
            return None

    def _start_process(self, g):
        stub = resource("stub.exe")
        if not os.path.exists(stub):
            raise RuntimeError("Не найден stub.exe (собери проект через GitHub Actions)")
        # Создаём структуру папок точно так, как ожидает детектор процессов Discord
        dst = os.path.join(BASE_DIR, "games", g["id"], *g["exe"].split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # Всегда обновляем копию из актуального stub.exe и подменяем метаданные
        shutil.copyfile(stub, dst)
        self._patch_metadata(dst, g)
        args = [dst, "--title", g["name"], "--parent", str(os.getpid())]
        ico = self._ensure_ico(g["id"], g.get("icon"))
        if ico:
            args += ["--icon", ico]
        # Настоящий процесс с окном игры, иконкой, памятью и фоновыми потоками
        proc = subprocess.Popen(args, cwd=os.path.dirname(dst), close_fds=True)
        time.sleep(0.8)
        if proc.poll() is not None:
            raise RuntimeError("Процесс сразу закрылся — вероятно, его блокирует антивирус")
        self._procs[g["id"]] = proc

    def start_game(self, gid, mode="proc", hours=0):
        """Всегда запускает настоящий процесс игры; дополнительно включает статус Discord."""
        g = self._by_id.get(gid)
        if not g:
            return {"ok": False, "error": "Игра не найдена"}
        if gid in self.running():
            return {"ok": True, "already": True}
        proc_ok, proc_err = False, ""
        rpc_ok, rpc_err = False, ""
        # 1. Реальный процесс-эмулятор (окно, иконка, память, exe с именем игры)
        try:
            self._start_process(g)
            proc_ok = True
        except Exception as e:
            proc_err = str(e)
        # 2. Rich Presence — чтобы Discord показывал игру и таймер «наиграно»
        try:
            self._start_rpc(gid, hours)
            rpc_ok = True
        except Exception as e:
            rpc_err = str(e)
        if proc_ok or rpc_ok:
            note = ""
            if proc_ok and not rpc_ok:
                note = "Статус Discord не включён: " + rpc_err
            elif rpc_ok and not proc_ok:
                note = "Процесс не запущен: " + proc_err
            return {"ok": True, "proc": proc_ok, "rpc": rpc_ok, "note": note}
        if mode == "rpc":
            msg = "Не удалось связаться с Discord. Он запущен на ПК (не в браузере)? " + rpc_err
            if proc_err:
                msg += " / Процесс: " + proc_err
        else:
            msg = proc_err or rpc_err or "Не удалось запустить игру"
        return {"ok": False, "error": msg}

    def stop_game(self, gid):
        p = self._procs.pop(gid, None)
        if p:
            try:
                p.kill()
            except Exception:
                pass
        r = self._rpcs.pop(gid, None)
        if r:
            try:
                r[0].clear()
                r[0].close()
            except Exception:
                pass
        return True

    def stop_all(self):
        for gid in list(self._procs) + list(self._rpcs):
            self.stop_game(gid)
        return True

    def running(self):
        for gid in list(self._procs):
            if self._procs[gid].poll() is not None:
                del self._procs[gid]
        return list(self._procs) + [g for g in self._rpcs if g not in self._procs]

    def open_folder(self):
        os.makedirs(BASE_DIR, exist_ok=True)
        os.startfile(BASE_DIR)
        return True

    # ---------- Discord Quests (Авто-прогресс заданий) ----------
    def _discord_req(self, method, path, token, payload=None, client=False):
        """Запрос к Discord API. client=True — отпечаток десктоп-клиента (нужен для heartbeat)."""
        token = _clean_token(token)
        url = DISCORD_API + path
        headers = {
            "Authorization": token,
            "User-Agent": DISCORD_CLIENT_UA if client else DISCORD_WEB_UA,
            "Accept": "*/*",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            "X-Super-Properties": _super_properties(web=not client),
            "X-Discord-Locale": "ru",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Origin"] = "https://discord.com"
            headers["Referer"] = "https://discord.com/channels/@me"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, _decode_json(r.read(), r.headers.get("Content-Encoding"))
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
                enc = e.headers.get("Content-Encoding") if e.headers else ""
            except Exception:
                raw, enc = b"", ""
            parsed = _decode_json(raw, enc)
            if isinstance(parsed, dict) and parsed.get("message"):
                parsed["error"] = parsed.get("message")
            elif not parsed or not isinstance(parsed, dict):
                parsed = {"error": str(e)}
            parsed.setdefault("error", str(e))
            return e.code, parsed
        except Exception as e:  # сеть, TLS, таймаут
            return 0, {"error": str(e) or "нет связи с Discord"}

    @staticmethod
    def _quests_list(data):
        """Достаёт массив квестов из ответа, не падая на неожиданном формате."""
        if isinstance(data, list):
            return [q for q in data if isinstance(q, dict)]
        if not isinstance(data, dict):
            return []
        for key in ("quests", "data", "items"):
            value = data.get(key)
            if isinstance(value, list):
                return [q for q in value if isinstance(q, dict)]
            if isinstance(value, dict):
                return [q for q in value.values() if isinstance(q, dict)]
        return []

    @staticmethod
    def _parse_quest(q):
        """Приводит квест из API к плоскому виду для интерфейса."""
        if not isinstance(q, dict):
            return None
        cfg = q.get("config") or q.get("config_v2") or {}
        if not isinstance(cfg, dict):
            cfg = {}
        user_st = q.get("user_status") or q.get("userStatus") or {}
        if not isinstance(user_st, dict):
            user_st = {}
        msgs = cfg.get("messages") or {}
        app_info = cfg.get("application") or {}
        if not isinstance(msgs, dict):
            msgs = {}
        if not isinstance(app_info, dict):
            app_info = {}

        qid = str(q.get("id") or cfg.get("id") or "")
        if not qid:
            return None
        title = (msgs.get("quest_name") or msgs.get("questName")
                 or app_info.get("name") or qid)
        game_title = (app_info.get("name") or msgs.get("game_title")
                      or msgs.get("gameTitle") or title)
        app_id = str(app_info.get("id") or "")

        task_cfg = (cfg.get("task_config_v2") or cfg.get("task_config")
                    or cfg.get("taskConfigV2") or cfg.get("taskConfig") or {})
        tasks = task_cfg.get("tasks") if isinstance(task_cfg, dict) else None
        items = []
        if isinstance(tasks, dict):
            items = [(str(k), v) for k, v in tasks.items() if isinstance(v, dict)]
        elif isinstance(tasks, list):
            items = [(str(v.get("type") or "PLAY_ON_DESKTOP"), v)
                     for v in tasks if isinstance(v, dict)]

        chosen = None
        for wanted in TASK_PRIORITY:
            for name, obj in items:
                if name == wanted:
                    chosen = (name, obj)
                    break
            if chosen:
                break
        if chosen is None and items:
            chosen = items[0]

        q_type, target_sec = "PLAY_ON_DESKTOP", 900
        if chosen:
            q_type = chosen[0]
            target_sec = _as_int(chosen[1].get("target"), 900) or 900
            apps = chosen[1].get("applications")
            if not app_id and isinstance(apps, list) and apps and isinstance(apps[0], dict):
                app_id = str(apps[0].get("id") or "")

        progress_map = user_st.get("progress") or {}
        cur_sec = 0
        if isinstance(progress_map, dict):
            entry = progress_map.get(q_type) or {}
            if isinstance(entry, dict):
                cur_sec = _as_int(entry.get("value"), 0)

        completed_at = user_st.get("completed_at") or user_st.get("completedAt")
        claimed_at = user_st.get("claimed_at") or user_st.get("claimedAt")
        return {
            "id": qid,
            "title": str(title),
            "game": str(game_title),
            "app_id": app_id,
            "enrolled": bool(user_st.get("enrolled_at") or user_st.get("enrolledAt")),
            "task_type": q_type,
            "target": max(1, target_sec),
            "progress": max(0, cur_sec),
            "completed": bool(completed_at),
            "claimed": bool(claimed_at),
        }

    def _whoami(self, token):
        code, data = self._discord_req("GET", "/users/@me", token)
        if code == 200 and isinstance(data, dict) and data.get("id"):
            return {
                "ok": True,
                "id": str(data.get("id")),
                "name": data.get("global_name") or data.get("username") or "",
                "bot": bool(data.get("bot")),
            }
        return {"ok": False, "code": code, "error": (data or {}).get("error", "") if isinstance(data, dict) else ""}

    def _quests_from_decisions(self, token):
        """Запасной способ: витрина заданий (get-decisions / decision).

        Discord показывает часть заданий через рекламные решения, и они не всегда
        попадают в /quests/@me. Берём их оттуда, чтобы список не был пустым.
        """
        found = {}
        hb_id, ad_id = str(uuid.uuid4()), str(uuid.uuid4())

        def remember(quest):
            parsed = self._parse_quest(quest)
            if parsed and parsed["id"]:
                found[parsed["id"]] = parsed

        for placement in (1, 3):
            path = ("/quests/get-decisions?placement=%d&num_decisions_requested=15"
                    "&client_heartbeat_session_id=%s&client_ad_session_id=%s"
                    % (placement, hb_id, ad_id))
            code, data = self._discord_req("GET", path, token)
            if code in (0, 401, 403, 429):
                break
            if code != 200 or not isinstance(data, dict):
                continue
            for decision in data.get("decisions") or []:
                if not isinstance(decision, dict):
                    continue
                creative = decision.get("creative") or {}
                content = (creative.get("creative_content")
                           or creative.get("creativeContent")) or {}
                if not isinstance(content, dict) or not content.get("id"):
                    ids = decision.get("ad_identifiers") or {}
                    content = dict(content) if isinstance(content, dict) else {}
                    if isinstance(ids, dict):
                        content.setdefault("id", ids.get("ad_content_id") or ids.get("ad_id"))
                if isinstance(content, dict) and content.get("id"):
                    remember({"id": content.get("id"), "config": content})

        for placement in (1, 3):
            path = ("/quests/decision?placement=%d&client_heartbeat_session_id=%s"
                    "&client_ad_session_id=%s" % (placement, hb_id, ad_id))
            code, data = self._discord_req("GET", path, token)
            if code in (0, 401, 403, 429):
                break
            if code != 200 or not isinstance(data, dict):
                continue
            if isinstance(data.get("quest"), dict):
                remember(data["quest"])
            creative = data.get("creative") or {}
            content = (creative.get("creative_content")
                       or creative.get("creativeContent")) or {}
            if isinstance(content, dict) and content.get("id"):
                remember({"id": content.get("id"), "config": content})
        return list(found.values())

    def get_quests(self, token):
        """Загружает список активных заданий аккаунта по токену."""
        token = _clean_token(token)
        if not token:
            return {"ok": False, "error": "Введи токен Discord"}

        me = self._whoami(token)
        account = me.get("name") if me.get("ok") else ""

        code, data = self._discord_req("GET", "/quests/@me", token)
        if code == 0:
            err = (data or {}).get("error") or "нет связи с Discord"
            return {"ok": False, "error": "Не удалось связаться с Discord: " + err}

        if code != 200:
            detail = (data or {}).get("error") or (data or {}).get("message") or ""
            if code == 401:
                if me.get("ok") and me.get("bot"):
                    return {"ok": False, "error": "Это токен бота. Задания Discord доступны только токену пользователя."}
                if me.get("ok"):
                    return {"ok": False, "error": (
                        "Токен рабочий (%s), но Discord ответил 401 на /quests/@me. "
                        "Обычно помогает: обновить/перезапустить Discord и войти в аккаунт заново." % account)}
                return {"ok": False, "error": "Токен недействителен или просрочен (401). Скопируй свежий токен."}
            if code == 403:
                return {"ok": False, "error": "Discord заблокировал запрос (403). Попробуй позже или с другой сети."}
            if code == 429:
                return {"ok": False, "error": "Слишком много запросов к Discord (429). Подожди минуту и повтори."}
            return {"ok": False, "error": "Ошибка API Discord (%s): %s" % (code, detail or "без описания")}

        raw = self._quests_list(data)
        active, completed = [], []
        for item in raw:
            parsed = self._parse_quest(item)
            if not parsed:
                continue
            if parsed["completed"] or parsed["claimed"]:
                completed.append(parsed)
            else:
                active.append(parsed)

        source = "/quests/@me"
        if not active:
            extras = self._quests_from_decisions(token)
            seen = {q["id"] for q in active} | {q["id"] for q in completed}
            for parsed in extras:
                if parsed["id"] in seen:
                    continue
                seen.add(parsed["id"])
                active.append(parsed)
            if extras:
                source = "/quests/@me + витрина заданий"

        diagnostics = {
            "http": code,
            "user": account,
            "bot": bool(me.get("bot")),
            "raw": len(raw),
            "active": len(active),
            "completed": len(completed),
            "source": source,
        }
        excluded = data.get("excluded_quests") if isinstance(data, dict) else None
        if isinstance(excluded, list):
            diagnostics["excluded"] = len(excluded)

        note = ""
        if not active and not completed:
            if excluded:
                note = ("Discord вернул %d заданий в списке недоступных — аккаунт в них не участвует." % len(excluded))
            elif me.get("ok"):
                note = ("Проверь вкладку «Задания» в самом Discord — возможно, для аккаунта сейчас нет активных кампаний.")

        return {
            "ok": True,
            "quests": active,
            "completed_quests": completed,
            "completed": len(completed),
            "diagnostics": diagnostics,
            "note": note,
        }

    def start_quest(self, token, quest_id, task_type, target_sec, app_id=""):
        """Запускает фоновую отправку heartbeat / video-progress для квеста."""
        token = _clean_token(token)
        if not token:
            return {"ok": False, "error": "Нет токена"}
        self.stop_quest()
        self._quest_stop.clear()
        target_sec = max(1, _as_int(target_sec, 900) or 900)
        self._quest_status = {
            "active": True,
            "text": "Подключаюсь к квесту…",
            "progress": 0,
            "target": target_sec,
            "done": False,
            "error": "",
        }

        def worker():
            try:
                # 1. Если квест ещё не принят — пробуем принять (enroll)
                self._discord_req(
                    "POST",
                    f"/quests/{quest_id}/enroll",
                    token,
                    {"location": 11},  # 11 = QUEST_HOME_DESKTOP
                    client=True,
                )

                is_video = "VIDEO" in (task_type or "").upper()
                is_stream = "STREAM" in (task_type or "").upper()
                cur_val = 0

                def heartbeat_payload(terminal):
                    payload = {"terminal": bool(terminal)}
                    # stream_key нужен только стрим-заданиям, остальным — application_id
                    if is_stream:
                        payload["stream_key"] = "call:0:1:%s" % (app_id or "0")
                    if app_id:
                        payload["application_id"] = app_id
                    return payload

                # Если это игровой квест и игра есть в базе — дополнительно запускаем stub-процесс локально
                if not is_video and app_id and app_id in self._by_id:
                    try:
                        if app_id not in self.running():
                            self._start_process(self._by_id[app_id])
                    except Exception:
                        pass

                while not self._quest_stop.is_set():
                    if is_video:
                        # Для видео-квестов Discord принимает timestamp в секундах (шаг ~8 сек)
                        cur_val = min(target_sec, cur_val + 8)
                        code, resp = self._discord_req(
                            "POST",
                            f"/quests/{quest_id}/video-progress",
                            token,
                            {"timestamp": int(cur_val)},
                            client=True,
                        )
                        step_wait = 8.0
                    else:
                        # Для игровых квестов отправляем heartbeat раз в 20 секунд
                        code, resp = self._discord_req(
                            "POST",
                            f"/quests/{quest_id}/heartbeat",
                            token,
                            heartbeat_payload(False),
                            client=True,
                        )
                        step_wait = 20.0

                    if code != 200:
                        self._quest_status["error"] = f"Ошибка ({code}): {resp.get('error', 'сбой запроса')}"
                        self._quest_status["active"] = False
                        break

                    # Разбираем актуальный прогресс из ответа сервера
                    prog_dict = resp.get("progress") or {}
                    if isinstance(prog_dict, dict) and prog_dict:
                        entry = prog_dict.get(task_type) or {}
                        if not isinstance(entry, dict):
                            entry = next((v for v in prog_dict.values() if isinstance(v, dict)), {})
                        if isinstance(entry, dict) and entry.get("value") is not None:
                            cur_val = _as_int(entry.get("value"), cur_val)
                        elif not is_video:
                            cur_val = min(target_sec, cur_val + 20)
                    elif not is_video:
                        cur_val = min(target_sec, cur_val + 20)

                    done = bool(resp.get("completed_at")) or cur_val >= target_sec
                    self._quest_status["progress"] = min(target_sec, cur_val)
                    self._quest_status["text"] = (
                        "Задание выполнено! Забери награду в Discord."
                        if done
                        else f"Прогресс: {min(target_sec, cur_val)} / {target_sec} сек."
                    )

                    if done:
                        if not is_video:
                            self._discord_req(
                                "POST",
                                f"/quests/{quest_id}/heartbeat",
                                token,
                                heartbeat_payload(True),
                                client=True,
                            )
                        self._quest_status["done"] = True
                        self._quest_status["active"] = False
                        break

                    # Ждём до следующего тика с проверкой флага остановки
                    end_t = time.time() + step_wait
                    while time.time() < end_t and not self._quest_stop.is_set():
                        time.sleep(0.4)
            except Exception as ex:
                self._quest_status["error"] = str(ex)
                self._quest_status["active"] = False

        self._quest_thread = threading.Thread(target=worker, daemon=True)
        self._quest_thread.start()
        return {"ok": True}

    def quest_state(self):
        return dict(self._quest_status)

    def stop_quest(self):
        self._quest_stop.set()
        self._quest_status["active"] = False
        return True

    # ---------- Rich Presence ----------
    def rpc_start(self, app_id, details, state, large_image, large_text, timer, hours=0):
        try:
            from pypresence import Presence
            self.rpc_stop()
            rpc = Presence(str(app_id).strip(), loop=asyncio.new_event_loop())
            rpc.connect()
            kw = {}
            for k, v in (("details", details), ("state", state),
                         ("large_image", large_image), ("large_text", large_text)):
                if v and v.strip():
                    kw[k] = v.strip()
            if timer:
                kw["start"] = self._start_ts(hours)
            rpc.update(**kw)
            self._rpc = rpc
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": "Не удалось подключиться к Discord. Он запущен на ПК? (%s)" % e}

    def rpc_stop(self):
        if self._rpc:
            try:
                self._rpc.clear()
                self._rpc.close()
            except Exception:
                pass
            self._rpc = None
        return True

    def shutdown(self):
        self.stop_quest()
        self.stop_all()
        self.rpc_stop()


def main():
    api = Api()
    window = webview.create_window(
        APP_NAME, resource(os.path.join("ui", "index.html")), js_api=api,
        width=1100, height=780, min_size=(860, 620), background_color="#0c0d10",
    )
    window.events.closed += api.shutdown
    try:
        webview.start(gui="edgechromium")
    except Exception as e:
        ctypes.windll.user32.MessageBoxW(
            0,
            "Для работы Axioma нужен Microsoft Edge WebView2 Runtime.\n"
            "Скачай: https://developer.microsoft.com/microsoft-edge/webview2/\n\n%s" % e,
            APP_NAME, 0x10)


if __name__ == "__main__":
    main()