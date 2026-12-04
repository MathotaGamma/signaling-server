"""
Signaling Server (Render)

/                          … 使い方説明ページ（templates/index.html）
/health                    … ヘルスチェック（JSON。Renderウォームアップ用）
/ws/p2p/{room_id}          … WebRTCシグナリング（1部屋2人まで）
/ws/mesh/{room_id}         … WebRTCシグナリング（同室全員にbroadcast。送信者除く）
/home                      … 管理ページ（パスワード必須。templates/home.html）

旧版からの差分:
- /home を開いたときルームが1文字ずつ表示される不具合を修正
- /home にパスワード認証（環境変数 HOME_PASSWORD）を追加
- /home でルーム一覧（種別・人数・ID）の自動更新、検索、ルームの強制クローズを追加
- / を使い方説明ページに変更（旧ヘルスチェックは /health へ移動）
- p2p と mesh の重複コードを1つの処理にまとめ、切断時の後始末を try/finally に変更
- ?cid= で同一クライアントの重複参加を防止（何度参加を押しても最新の1接続だけが参加者になる）
- 参加者IDは cid を使う（cid を付けた接続は、join / new_peer / leave / host の id がすべて cid になる）
- ホストの概念を追加（最初に入った人）。ホストが退室すると次の人に交代し、全員へ type=host を通知
"""
import asyncio
import json
import os
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------
HOME_PASSWORD = os.environ.get("HOME_PASSWORD", "")
SESSION_COOKIE = "home_session"
SESSION_TTL = 60 * 60 * 12  # 12時間
MAX_FAILS = 5               # この回数失敗すると一定時間ロック
LOCK_SECONDS = 60

# room_id -> [WebSocket, ...]
meshRooms: dict[str, list[WebSocket]] = {}
p2pRooms: dict[str, list[WebSocket]] = {}

ROOM_TABLES = {"mesh": meshRooms, "p2p": p2pRooms}
MAX_PEERS = {"mesh": None, "p2p": 2}  # None は無制限

# 接続 -> クライアント識別子（?cid=...）。重複参加の防止に使う
client_ids: dict[WebSocket, str] = {}

# 認証状態（メモリ上。サーバー再起動でログアウトされる）
sessions: dict[str, float] = {}
fails: dict[str, tuple[int, float]] = {}  # ip -> (失敗回数, 最終失敗時刻)


# ---------------------------------------------------------------------------
# シグナリング
# ---------------------------------------------------------------------------
def peer_id(ws: WebSocket) -> str:
    """参加者ID。cid があれば cid、なければ接続オブジェクト由来の番号。"""
    return client_ids.get(ws) or str(id(ws))


async def remove_member(rooms: dict, room_id: str, ws: WebSocket) -> bool:
    """部屋から ws を外し、残りの人へ leave（ホストなら host も）を通知する。
    すでに外れていれば何もせず False を返す（二重通知の防止）。"""
    members = rooms.get(room_id)
    if members is None or ws not in members:
        return False
    was_host = members[0] is ws
    members.remove(ws)
    if not members:
        rooms.pop(room_id, None)
        return True

    pid = peer_id(ws)
    messages = [{"type": "leave", "id": pid}]
    if was_host:
        # ホストが抜けたら、次に古い参加者へ交代してイベントを通知
        messages.append({"type": "host", "id": peer_id(members[0]), "previous": pid})
    for peer in list(members):
        for message in messages:
            try:
                await peer.send_text(json.dumps(message))
            except Exception:
                pass  # 既に切断されているpeerは無視
    return True


async def handle_signaling(ws: WebSocket, kind: str, room_id: str):
    rooms = ROOM_TABLES[kind]
    limit = MAX_PEERS[kind]
    await ws.accept()

    # 同じクライアント（cid が同じ）が同じ部屋に重複して入らないようにする。
    # 「参加」を何度も押しても参加者として数えられるのは最新の1接続だけ。
    cid = (ws.query_params.get("cid") or "")[:64]
    if cid:
        for old in list(rooms.get(room_id, [])):
            if client_ids.get(old) == cid:
                await remove_member(rooms, room_id, old)
                client_ids.pop(old, None)
                try:
                    await old.close()
                except Exception:
                    pass

    # 満員チェック
    if limit is not None and len(rooms.get(room_id, [])) >= limit:
        await ws.send_text(json.dumps({"type": "error", "message": "Room is full"}))
        await ws.close()
        return

    rooms.setdefault(room_id, []).append(ws)
    if cid:
        client_ids[ws] = cid
    my_id = peer_id(ws)

    # 自分宛: 現在の参加者一覧（自分を含む）、自分のID、ホストのID
    ids = [peer_id(client) for client in rooms[room_id]]
    host_id = peer_id(rooms[room_id][0])  # 最初に入った人がホスト
    await ws.send_text(json.dumps({"type": "join", "list": ids, "id": my_id, "host": host_id}))

    # 既存の参加者宛: 新規参加の通知
    for peer in list(rooms[room_id]):
        if peer is not ws:
            try:
                await peer.send_text(json.dumps({"type": "new_peer", "id": my_id}))
            except Exception:
                pass

    try:
        while True:
            data = await ws.receive_text()
            for peer in list(rooms.get(room_id, [])):
                if peer is not ws:
                    try:
                        await peer.send_text(data)
                    except Exception:
                        pass
    except WebSocketDisconnect:
        pass
    finally:
        await remove_member(rooms, room_id, ws)
        client_ids.pop(ws, None)


@app.websocket("/ws/p2p/{room_id}")
async def signaling_p2p(ws: WebSocket, room_id: str):
    await handle_signaling(ws, "p2p", room_id)


@app.websocket("/ws/mesh/{room_id}")
async def signaling_mesh(ws: WebSocket, room_id: str):
    await handle_signaling(ws, "mesh", room_id)


# ---------------------------------------------------------------------------
# 認証
# ---------------------------------------------------------------------------
def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def is_logged_in(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return False
    expires = sessions.get(token)
    if expires is None:
        return False
    if expires < time.time():
        sessions.pop(token, None)
        return False
    return True


def require_login(request: Request):
    if not is_logged_in(request):
        raise HTTPException(status_code=401, detail="Unauthorized")


def is_https(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def login_page(request: Request, error: str = "", status_code: int = 200):
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": error, "configured": bool(HOME_PASSWORD)},
        status_code=status_code,
    )


# ---------------------------------------------------------------------------
# ページ
# ---------------------------------------------------------------------------
@app.get("/")
def index(request: Request):
    """使い方説明ページ。"""
    return templates.TemplateResponse(request=request, name="index.html", context={})


@app.get("/health")
def health():
    """Renderウォームアップ・死活監視用。"""
    return {"status": "ok", "rooms": len(meshRooms) + len(p2pRooms)}


@app.get("/home")
def home(request: Request):
    """管理ページ。未ログインならパスワード入力画面。"""
    if not is_logged_in(request):
        return login_page(request)
    return templates.TemplateResponse(request=request, name="home.html", context={})


@app.post("/home/login")
async def home_login(request: Request, password: str = Form("")):
    if not HOME_PASSWORD:
        return login_page(request, "サーバーに HOME_PASSWORD が設定されていません。", 503)

    ip = client_ip(request)
    count, last = fails.get(ip, (0, 0.0))
    if count >= MAX_FAILS and time.time() - last < LOCK_SECONDS:
        return login_page(request, "失敗が続いたため、しばらく待ってから再試行してください。", 429)

    if not secrets.compare_digest(password.encode(), HOME_PASSWORD.encode()):
        fails[ip] = (count + 1 if time.time() - last < LOCK_SECONDS else 1, time.time())
        await asyncio.sleep(1)  # 総当たり対策
        return login_page(request, "パスワードが違います。", 401)

    fails.pop(ip, None)
    token = secrets.token_urlsafe(32)
    sessions[token] = time.time() + SESSION_TTL
    response = RedirectResponse(url="/home", status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL,
        httponly=True,
        samesite="lax",
        secure=is_https(request),
        path="/",
    )
    return response


@app.post("/home/logout")
def home_logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        sessions.pop(token, None)
    response = RedirectResponse(url="/home", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# ---------------------------------------------------------------------------
# 管理API（要ログイン）
# ---------------------------------------------------------------------------
@app.get("/home/api/rooms")
def api_rooms(request: Request):
    require_login(request)
    rooms = []
    for kind, table in ROOM_TABLES.items():
        for room_id, members in table.items():
            rooms.append(
                {
                    "type": kind,
                    "room_id": room_id,
                    "count": len(members),
                    "max": MAX_PEERS[kind],
                    "peers": [peer_id(m) for m in members],
                }
            )
    rooms.sort(key=lambda r: (r["type"], r["room_id"]))
    return JSONResponse({"rooms": rooms, "total": len(rooms)}, headers={"Cache-Control": "no-store"})


@app.post("/home/api/rooms/{kind}/{room_id}/close")
async def api_close_room(request: Request, kind: str, room_id: str):
    """部屋を削除し、中の全接続を切断する。"""
    require_login(request)
    table = ROOM_TABLES.get(kind)
    if table is None:
        raise HTTPException(status_code=404, detail="Unknown room type")
    members = table.pop(room_id, None)
    if members is None:
        raise HTTPException(status_code=404, detail="Room not found")
    for peer in list(members):
        try:
            await peer.send_text(json.dumps({"type": "error", "message": "Room closed by admin"}))
            await peer.close()
        except Exception:
            pass
    return {"closed": room_id, "type": kind, "disconnected": len(members)}


@app.post("/home/api/rooms/close_all")
async def api_close_all(request: Request):
    """全部屋を閉じる。"""
    require_login(request)
    closed = 0
    for table in ROOM_TABLES.values():
        for room_id in list(table.keys()):
            members = table.pop(room_id, [])
            closed += 1
            for peer in list(members):
                try:
                    await peer.send_text(json.dumps({"type": "error", "message": "Room closed by admin"}))
                    await peer.close()
                except Exception:
                    pass
    return {"closed": closed}
