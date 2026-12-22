"""
Signaling Server (Render)

/                          … 使い方説明ページ（templates/index.html）
/health                    … ヘルスチェック（JSON。Renderウォームアップ用）
/ws/mesh/{room_id}         … 同じルームの全員へ転送（送信者を除く）。?mode=open|join&max=人数 を指定できる
/home                      … 管理ページ（パスワード必須。templates/home.html）

旧版からの差分:
- /home を開いたときルームが1文字ずつ表示される不具合を修正
- /home にパスワード認証（環境変数 HOME_PASSWORD）を追加
- /home でルーム一覧（種別・人数・ID）の自動更新、検索、ルームの強制クローズを追加
- / を使い方説明ページに変更（旧ヘルスチェックは /health へ移動）
- /ws/p2p/ を廃止。ルームは /ws/mesh/ のみ。人数の上限は作成時に ?max= で指定できる（超えると room_full）
- token は URL の ?token= で渡す。パスワードは URL に付けず、接続後の最初のメッセージ {"type":"auth","pw":...} で渡す。/api/token/verify は ?token= （または Authorization: Bearer <token> ヘッダー）で受け取る
- cid（参加者ID）はサーバーが発行する（POST /api/cid → cid と token）。署名で本人確認する。token なしの接続には接続ごとに新しい cid を割り当てる。1つの cid は全ルームを通じて1つのルームにしか所属できない（別ルームや同じルームに入り直すと古い接続は外れ、他の人へ leave / host 交代が通知される）
- ?mode=open（新規作成のみ。既存ならエラー）/ ?mode=join（既存ルームへの参加のみ。なければエラー）を追加
- クライアントから {"type":"leave"} を送ると退室できる（サーバーは type=left を返して切断）
- 参加者の状況をイベントで通知: leave に reason（leave/disconnect/timeout/moved/replaced）と count、new_peer に count、エラーに code を追加
- 生存確認: クライアントの {"type":"ping"} に pong を返す。ping を送るクライアントが45秒無通信なら切断扱いで退室させ、他の人へ leave / host を通知
- {"type":"members"} で参加者一覧を取得
- ルームのパスワード: 作成時の ?pw= で設定、参加時の ?pw= で照合（エラー code=bad_password）
- GET /api/room/{kind}/{room_id} で、参加せずに存在・人数・満員・パスワードの有無を確認
- ホストの概念を追加（最初に入った人）。ホストが退室すると次の人に交代し、全員へ type=host を通知
"""
import asyncio
import hashlib
import hmac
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

ROOM_TABLES = {"mesh": meshRooms}

# cid（参加者ID）はサーバーが発行する。偽造・なりすましを防ぐため、署名つきトークンで本人確認する。
# CID_SECRET を環境変数で固定すると、サーバーを再起動しても発行済みトークンが有効なまま。
# 未設定なら起動ごとにランダムな鍵を使う（再起動後は古いトークンが無効になり、クライアントが再取得する）。
CID_SECRET = os.environ.get("CID_SECRET") or secrets.token_hex(32)


def new_cid() -> str:
    return secrets.token_urlsafe(9)[:12]  # 72bit のランダム値。衝突は実用上起きない


def sign_cid(cid: str) -> str:
    return hmac.new(CID_SECRET.encode(), cid.encode(), hashlib.sha256).hexdigest()[:16]


def issue_identity() -> dict:
    """新しい cid と、その本人確認用トークン（cid.署名）を発行する。"""
    cid = new_cid()
    return {"cid": cid, "token": f"{cid}.{sign_cid(cid)}"}


def inspect_token(token):
    """トークンを検証して (invalid, cid, reason) を返す。
    reason: missing_token（空）/ malformed_token（形式が違う）/ invalid_signature（署名が違う。偽物、またはサーバー再起動後）"""
    if not token:
        return True, None, "missing_token"
    cid, dot, signature = token.partition(".")
    if not dot or not cid or len(cid) > 64:
        return True, None, "malformed_token"
    if not hmac.compare_digest(signature.encode(), sign_cid(cid).encode()):
        return True, None, "invalid_signature"
    return False, cid, None


def verify_token(token: str):
    """トークンが本物なら cid を返す。偽物・改ざん・鍵が違う（再起動後）なら None。"""
    invalid, cid, _ = inspect_token(token)
    return None if invalid else cid


# 接続 -> 参加者ID（cid）。1つの cid は1つのルームにしか所属できない、という保証に使う
client_ids: dict[WebSocket, str] = {}

# 生存確認（クライアントが {"type":"ping"} を送ってくる場合のみ対象）
HEARTBEAT_TIMEOUT = 45  # 秒。pingを送るクライアントがこの時間 無通信なら切断扱いにして退室させる
SWEEP_INTERVAL = 10     # 秒。無通信の接続を確認する間隔
AUTH_TIMEOUT = 10  # 秒。接続後、この時間内に最初の auth メッセージが来なければ切る
MAX_ROOM_SIZE = 1000  # ?max= で指定できる上限
last_seen: dict[WebSocket, float] = {}
heartbeat_clients: set[WebSocket] = set()

# ルームのメタ情報: kind -> room_id -> {"pw": パスワードのハッシュ or None, "max": 人数の上限 or None}
roomMeta: dict[str, dict[str, dict]] = {"mesh": {}}

# 認証状態（メモリ上。サーバー再起動でログアウトされる）
sessions: dict[str, float] = {}
fails: dict[str, tuple[int, float]] = {}  # ip -> (失敗回数, 最終失敗時刻)


# ---------------------------------------------------------------------------
# シグナリング
# ---------------------------------------------------------------------------
def peer_id(ws: WebSocket) -> str:
    """参加者ID。cid があれば cid、なければ接続オブジェクト由来の番号。"""
    return client_ids.get(ws) or str(id(ws))


def kind_of(rooms: dict) -> str:
    return "mesh"


def hash_pw(password: str):
    return hashlib.sha256(password.encode()).hexdigest() if password else None


def forget(ws: WebSocket):
    client_ids.pop(ws, None)
    last_seen.pop(ws, None)
    heartbeat_clients.discard(ws)


async def send_json(ws: WebSocket, message: dict):
    try:
        await ws.send_text(json.dumps(message))
    except Exception:
        pass  # 既に切断されている接続は無視


async def remove_member(rooms: dict, room_id: str, ws: WebSocket, reason: str = "leave") -> bool:
    """部屋から ws を外し、残りの人へ leave（ホストなら host も）を通知する。
    すでに外れていれば何もせず False を返す（二重通知の防止）。
    reason: leave（退室シグナル）/ disconnect（切断）/ timeout（応答なし）/ moved（別ルームへ移動）/ replaced（同じcidの入れ替え）"""
    members = rooms.get(room_id)
    if members is None or ws not in members:
        return False
    was_host = members[0] is ws
    pid = peer_id(ws)
    members.remove(ws)
    if not members:
        rooms.pop(room_id, None)
        roomMeta[kind_of(rooms)].pop(room_id, None)
        return True

    messages = [{"type": "leave", "id": pid, "reason": reason, "count": len(members)}]
    if was_host:
        # ホストが抜けたら、次に古い参加者へ交代してイベントを通知
        messages.append({"type": "host", "id": peer_id(members[0]), "previous": pid, "count": len(members)})
    for peer in list(members):
        for message in messages:
            await send_json(peer, message)
    return True


async def evict_cid(cid: str, new_kind: str, new_room: str):
    """cid を持つ接続を、全ルームから外して閉じる。
    1つの cid は常に最大1つのルームにしか所属できないようにするため。"""
    for kind, table in ROOM_TABLES.items():
        for room_id, members in list(table.items()):
            for old in list(members):
                if client_ids.get(old) != cid:
                    continue
                reason = "replaced" if (kind, room_id) == (new_kind, new_room) else "moved"
                await remove_member(table, room_id, old, reason)  # leave / host 交代を他の人へ通知
                await send_json(old, {"type": "left", "reason": reason, "room": room_id})
                forget(old)
                try:
                    await old.close()
                except Exception:
                    pass


async def reject(ws: WebSocket, message: str, code: str):
    await send_json(ws, {"type": "error", "message": message, "code": code})
    try:
        await ws.close()
    except Exception:
        pass


async def handle_signaling(ws: WebSocket, kind: str, room_id: str):
    rooms = ROOM_TABLES[kind]
    await ws.accept()

    mode = ws.query_params.get("mode") or ""  # "open"=新規作成のみ / "join"=既存ルームへの参加のみ / 未指定=どちらも可
    try:
        number = int(ws.query_params.get("max") or 0)
    except ValueError:
        number = 0
    requested_max = min(number, MAX_ROOM_SIZE) if number >= 1 else None  # 作成時に決める人数の上限（なければ無制限）

    # token は URL の ?token= で受け取る。パスワードは URL（アクセスログ・履歴に残る）に付けず、接続後の最初のメッセージで受け取る:
    #   {"type": "auth", "pw": "..."}  token なしなら接続ごとに新しい cid を割り当てる（auth に "token" を入れても受け付ける）
    try:
        auth = json.loads(await asyncio.wait_for(ws.receive_text(), timeout=AUTH_TIMEOUT))
    except Exception:
        auth = None
    if not isinstance(auth, dict) or auth.get("type") != "auth":
        await reject(ws, "Send an auth message first", "auth_required")
        return
    token = ws.query_params.get("token") or (auth.get("token") if isinstance(auth.get("token"), str) else "")
    password = auth.get("pw") if isinstance(auth.get("pw"), str) else ""  # 作成時は設定するパスワード、参加時は入力するパスワード

    # cid はサーバーが決める。token があれば本人確認して cid を取り出し、なければ接続ごとに新しい cid を割り当てる
    if token:
        cid = verify_token(token)
        if cid is None:
            await reject(ws, "Invalid token", "invalid_token")
            return
    else:
        cid = new_cid()

    # 作成・参加の可否判定。入り直しや移動で自分が抜ける前に判定する（失敗しても今のルームには影響しない）
    others = [m for m in rooms.get(room_id, []) if not (cid and client_ids.get(m) == cid)]
    meta = roomMeta[kind].get(room_id)
    if mode == "open" and others:
        await reject(ws, "Room already exists", "exists")
        return
    if mode == "join" and not others:
        await reject(ws, "Room not found", "not_found")
        return
    if others and meta and meta["pw"] and not secrets.compare_digest(hash_pw(password) or "", meta["pw"]):
        await reject(ws, "Wrong password", "bad_password")
        return

    # 1つの cid は1つのルームにしか入れない。別ルーム・同じルームの古い接続は外す。
    if cid:
        await evict_cid(cid, kind, room_id)

    # 満員チェック
    current_meta = roomMeta[kind].get(room_id)
    limit = current_meta["max"] if current_meta else None
    if limit is not None and len(rooms.get(room_id, [])) >= limit:
        await reject(ws, "Room is full", "room_full")
        return

    if room_id not in rooms:
        roomMeta[kind][room_id] = {"pw": hash_pw(password), "max": requested_max}  # 最初に入った人がパスワードと人数の上限を決める
    rooms.setdefault(room_id, []).append(ws)
    if cid:
        client_ids[ws] = cid
    last_seen[ws] = time.time()
    my_id = peer_id(ws)

    # 自分宛: 現在の参加者一覧（自分を含む）、自分のID、ホストのID、ルーム名、パスワードの有無
    ids = [peer_id(client) for client in rooms[room_id]]
    await send_json(
        ws,
        {
            "type": "join",
            "list": ids,
            "id": my_id,
            "host": ids[0],  # 最初に入った人がホスト
            "room": room_id,
            "password": bool(roomMeta[kind][room_id]["pw"]),
            "count": len(ids),
        },
    )

    # 既存の参加者宛: 新規参加の通知
    for peer in list(rooms[room_id]):
        if peer is not ws:
            await send_json(peer, {"type": "new_peer", "id": my_id, "count": len(ids)})

    left_by_request = False
    try:
        while True:
            data = await ws.receive_text()
            last_seen[ws] = time.time()
            try:
                parsed = json.loads(data)
            except ValueError:
                parsed = None
            kind_msg = parsed.get("type") if isinstance(parsed, dict) else None

            if kind_msg == "leave":  # 退室シグナル
                left_by_request = True
                break
            if kind_msg == "ping":  # 生存確認。t はそのまま返す（RTT計測用）
                heartbeat_clients.add(ws)
                await send_json(ws, {"type": "pong", "t": parsed.get("t"), "count": len(rooms.get(room_id, []))})
                continue
            if kind_msg == "members":  # いまの参加者一覧
                current = [peer_id(client) for client in rooms.get(room_id, [])]
                await send_json(
                    ws,
                    {"type": "members", "room": room_id, "list": current, "host": current[0] if current else None, "count": len(current)},
                )
                continue

            for peer in list(rooms.get(room_id, [])):
                if peer is not ws:
                    try:
                        await peer.send_text(data)
                    except Exception:
                        pass
    except Exception:
        # クライアント切断（WebSocketDisconnect）や、サーバー側で閉じた接続への receive など。どれも退室として扱う
        pass
    finally:
        await remove_member(rooms, room_id, ws, "leave" if left_by_request else "disconnect")
        forget(ws)
        if left_by_request:
            await send_json(ws, {"type": "left", "reason": "leave", "room": room_id})
            try:
                await ws.close()
            except Exception:
                pass


async def sweeper():
    """pingを送るクライアントが無通信になったら、切断扱いにして退室させる（他の人へ leave / host を通知）。"""
    while True:
        await asyncio.sleep(SWEEP_INTERVAL)
        try:
            now = time.time()
            for table in ROOM_TABLES.values():
                for room_id, members in list(table.items()):
                    for ws in list(members):
                        if ws in heartbeat_clients and now - last_seen.get(ws, now) > HEARTBEAT_TIMEOUT:
                            await remove_member(table, room_id, ws, "timeout")
                            forget(ws)
                            try:
                                await ws.close()
                            except Exception:
                                pass
        except Exception:
            pass


@app.on_event("startup")
async def start_sweeper():
    app.state.sweeper_task = asyncio.create_task(sweeper())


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


@app.api_route("/api/cid", methods=["GET", "POST"])
def api_cid():
    """cid（参加者ID）と、接続用トークンをサーバーが発行する。接続時の ?token= で渡す。"""
    return JSONResponse(issue_identity(), headers={"Cache-Control": "no-store"})


@app.get("/health")
def health():
    """Renderウォームアップ・死活監視用。"""
    return {"status": "ok", "rooms": len(meshRooms)}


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
                    "max": (roomMeta[kind].get(room_id) or {}).get("max"),
                    "password": bool((roomMeta[kind].get(room_id) or {}).get("pw")),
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
    roomMeta[kind].pop(room_id, None)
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
    for kind, table in ROOM_TABLES.items():
        for room_id in list(table.keys()):
            members = table.pop(room_id, [])
            roomMeta[kind].pop(room_id, None)
            closed += 1
            for peer in list(members):
                try:
                    await peer.send_text(json.dumps({"type": "error", "message": "Room closed by admin"}))
                    await peer.close()
                except Exception:
                    pass
    return {"closed": closed}


# ---------------------------------------------------------------------------
# 公開API（参加せずにルームの状況を確認する。ログイン不要）
# ---------------------------------------------------------------------------
@app.get("/api/room/{kind}/{room_id}")
def api_room_info(kind: str, room_id: str):
    table = ROOM_TABLES.get(kind)
    if table is None:
        raise HTTPException(status_code=404, detail="Unknown room type")
    members = table.get(room_id, [])
    limit = (roomMeta[kind].get(room_id) or {}).get("max")
    return JSONResponse(
        {
            "kind": kind,
            "room_id": room_id,
            "exists": bool(members),
            "count": len(members),
            "max": limit,
            "full": limit is not None and len(members) >= limit,
            "password": bool((roomMeta[kind].get(room_id) or {}).get("pw")),
        },
        headers={"Cache-Control": "no-store"},
    )

# ---------------------------------------------------------------------------
# TOKENが使えるか確認。理由付き
# ---------------------------------------------------------------------------

@app.get("/api/token/verify")
def api_verify_token(request: Request):
    """token が有効か確認し、無効な場合は理由（reason）も返す。"""
    token = request.query_params.get("token")
    if not token:  # ヘッダー Authorization: Bearer <token> でも受け付ける
        authorization = request.headers.get("authorization", "")
        token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else None
    invalid, cid, reason = inspect_token(token)
    if invalid:
        return JSONResponse(
            {
                "valid": False,
                "invalid": True,
                "reason": reason,  # missing_token / malformed_token / invalid_signature
                "cid": None,
            },
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {
            "valid": True,
            "invalid": False,
            "reason": None,
            "cid": cid,
        },
        headers={"Cache-Control": "no-store"},
    )
