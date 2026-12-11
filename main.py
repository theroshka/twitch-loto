import os
import random
import asyncio
import uuid
from datetime import datetime, timezone
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
import httpx

app = FastAPI()

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "12345")

game_state = {
    "status": "registration",  # registration, playing, finished
    "win_condition": "line",   # line (5 чисел), full (15 чисел), custom
    "custom_target": 10,
    "auto_interval": 0,        # 0 = вручную, >0 = секунд между бочонками
    "max_number": 90,
    "drawn_numbers": [],
    "winners": [],
    "players": {}              # player_id -> dict
}

admin_connections = []
player_connections = []

def generate_card(max_num=90):
    nums = sorted(random.sample(range(1, max_num + 1), 15))
    return [nums[0:5], nums[5:10], nums[10:15]]

def recalculate_risks():
    ip_counts = {}
    fp_map = {}

    for pid, p in game_state["players"].items():
        ip = p["ip"]
        fp = p["fingerprint"]
        ip_counts[ip] = ip_counts.get(ip, 0) + 1
        if fp:
            fp_map.setdefault(fp, []).append(p["login"])

    for pid, p in game_state["players"].items():
        reasons = []
        risk = "green"

        # 1. Проверка отпечатка ПК/браузера
        same_fp = [name for name in fp_map.get(p["fingerprint"], []) if name != p["login"]]
        if same_fp:
            risk = "red"
            reasons.append(f"Один ПК с: {', '.join(same_fp)}")

        # 2. Проверка IP
        if ip_counts[p["ip"]] >= 3:
            risk = "red"
            reasons.append(f"С этого IP зашло {ip_counts[p['ip']]} чел.")
        elif ip_counts[p["ip"]] == 2 and risk != "red":
            risk = "yellow"
            reasons.append("2 аккаунта с одного IP")

        # 3. Возраст аккаунта Twitch (полученный без ключей)
        days = p.get("days_old")
        if days is None:
            if risk != "red":
                risk = "yellow"
            reasons.append("Ник не найден на Twitch")
        elif days < 30:
            risk = "red"
            reasons.append(f"Аккаунту {days} дн.")
        elif days < 90 and risk != "red":
            risk = "yellow"
            reasons.append(f"Аккаунту {days} дн.")

        p["risk"] = risk
        p["reasons"] = reasons if reasons else ["Чистый аккаунт"]

def check_progress(card, drawn_set):
    matched_total = 0
    lines_closed = 0
    for row in card:
        row_matches = sum(1 for n in row if n in drawn_set)
        matched_total += row_matches
        if row_matches == 5:
            lines_closed += 1
    return matched_total, lines_closed

def evaluate_winners():
    drawn_set = set(game_state["drawn_numbers"])
    cond = game_state["win_condition"]
    target = game_state["custom_target"]

    new_winners = []
    for pid, p in game_state["players"].items():
        matched, lines = check_progress(p["card"], drawn_set)
        p["matched"] = matched
        p["lines"] = lines

        won = False
        if cond == "line" and lines >= 1:
            won = True
        elif cond == "full" and matched == 15:
            won = True
        elif cond == "custom" and matched >= target:
            won = True

        if won and p["login"] not in [w["login"] for w in game_state["winners"]]:
            new_winners.append({
                "login": p["login"],
                "risk": p["risk"],
                "reasons": p["reasons"]
            })

    if new_winners:
        game_state["winners"].extend(new_winners)
        game_state["status"] = "finished"

async def broadcast_state():
    recalculate_risks()
    evaluate_winners()

    admin_payload = {"type": "state", "game": game_state}
    for ws in list(admin_connections):
        try:
            await ws.send_json(admin_payload)
        except Exception:
            admin_connections.remove(ws)
          public_payload = {
        "type": "state",
        "status": game_state["status"],
        "drawn_numbers": game_state["drawn_numbers"],
        "winners": [w["login"] for w in game_state["winners"]],
    }
    for ws in list(player_connections):
        try:
            await ws.send_json(public_payload)
        except Exception:
            player_connections.remove(ws)

async def draw_one_number():
    if game_state["status"] != "playing":
        return
    available = [n for n in range(1, game_state["max_number"] + 1) if n not in game_state["drawn_numbers"]]
    if not available:
        game_state["status"] = "finished"
        await broadcast_state()
        return

    num = random.choice(available)
    game_state["drawn_numbers"].append(num)
    await broadcast_state()

async def auto_draw_loop():
    while True:
        interval = game_state["auto_interval"]
        if game_state["status"] == "playing" and interval > 0:
            await asyncio.sleep(interval)
            if game_state["status"] == "playing" and game_state["auto_interval"] > 0:
                await draw_one_number()
        else:
            await asyncio.sleep(1)

@app.on_event("startup")
async def startup_event():
    asyncio.create_task(auto_draw_loop())

@app.get("/")
async def index():
    with open("static/index.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())

@app.get("/admin")
async def admin_page():
    with open("static/admin.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())

@app.post("/api/join")
async def join_game(request: Request):
    data = await request.json()
    raw_login = data.get("login", "").strip()
    fp = data.get("fp", "").strip()

    if not raw_login or len(raw_login) > 30:
        return JSONResponse({"ok": False, "error": "Введите корректный ник Twitch"})

    if game_state["status"] != "registration":
        return JSONResponse({"ok": False, "error": "Регистрация на этот розыгрыш уже закрыта!"})

    # Проверяем, не занят ли уже этот ник в текущей игре
    for pid, p in game_state["players"].items():
        if p["login"].lower() == raw_login.lower():
            resp = JSONResponse({"ok": True, "player": p})
            resp.set_cookie(key="player_id", value=pid, max_age=86400)
            return resp

    # Получаем возраст аккаунта Twitch без ключей через публичный API
    days_old = None
    display_name = raw_login
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.get(f"https://ivr.fi{raw_login.lower()}")
            if r.status_code == 200:
                arr = r.json()
                if arr and isinstance(arr, list) and arr[0].get("createdAt"):
                    display_name = arr[0].get("displayName", raw_login)
                    created_at = datetime.fromisoformat(arr[0]["createdAt"].replace("Z", "+00:00"))
                    days_old = (datetime.now(timezone.utc) - created_at).days
    except Exception:
        pass

    forwarded = request.headers.get("x-forwarded-for")
    ip = forwarded.split(",")[0].strip() if forwarded else request.client.host

    pid = str(uuid.uuid4())
    player_obj = {
        "id": pid,
        "login": display_name,
        "days_old": days_old,
        "ip": ip,
        "fingerprint": fp,
        "card": generate_card(game_state["max_number"]),
        "matched": 0,
        "lines": 0,
        "risk": "green",
        "reasons": []
    }
    game_state["players"][pid] = player_obj
    await broadcast_state()

    resp = JSONResponse({"ok": True, "player": player_obj})
    resp.set_cookie(key="player_id", value=pid, max_age=86400)
    return resp

@app.get("/api/me")
async def get_me(request: Request):
    pid = request.cookies.get("player_id")
    if pid and pid in game_state["players"]:
        return JSONResponse({"logged_in": True, "player": game_state["players"][pid]})
    return JSONResponse({"logged_in": False})
  @app.websocket("/ws/player")
async def ws_player(ws: WebSocket):
    await ws.accept()
    player_connections.append(ws)
    await broadcast_state()
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        if ws in player_connections:
            player_connections.remove(ws)

@app.websocket("/ws/admin")
async def ws_admin(ws: WebSocket, password: str = ""):
    if password != ADMIN_PASSWORD:
        await ws.close(code=1008)
        return
    await ws.accept()
    admin_connections.append(ws)
    await broadcast_state()
    try:
        while True:
            data = await ws.receive_json()
            action = data.get("action")

            if action == "settings":
                game_state["win_condition"] = data.get("win_condition", "line")
                game_state["custom_target"] = int(data.get("custom_target", 10))
                game_state["auto_interval"] = int(data.get("auto_interval", 0))
                game_state["max_number"] = int(data.get("max_number", 90))
            elif action == "start":
                game_state["status"] = "playing"
            elif action == "draw":
                await draw_one_number()
                continue
            elif action == "kick":
                pid = data.get("id")
                if pid in game_state["players"]:
                    del game_state["players"][pid]
            elif action == "continue_after_win":
                game_state["status"] = "playing"
            elif action == "reset":
                game_state["status"] = "registration"
                game_state["drawn_numbers"] = []
                game_state["winners"] = []
                game_state["players"] = {}

            await broadcast_state()
    except WebSocketDisconnect:
        if ws in admin_connections:
            admin_connections.remove(ws)
