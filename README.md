# signaling-server

WebRTC のシグナリングを中継する FastAPI 製 WebSocket サーバーです。Render などへのデプロイを想定しています。

## 機能

- `/ws/mesh/{room_id}` : 複数人用ルーム（人数制限なし。送信者以外へ転送）
- 参加者ID（cid）: サーバーが発行する。`POST /api/cid` で `cid` と `token` を取得し、接続後の最初のメッセージ `{"type":"auth","token":"...","pw":"..."}` で渡す（URLには付けない。署名で本人確認。偽造・なりすまし不可）。1つの `cid` は全ルームを通じて1つのルームにしか所属できない
- `?mode=open`（新規作成のみ）/ `?mode=join`（参加のみ）で作成と参加を区別できる
- 退室: `{"type":"leave"}` を送る
- 参加者の状況をイベントで通知（参加 `new_peer` / 退室 `leave`（理由つき）/ ホスト交代 `host` / 自分の入室 `join`）
- 生存確認: `{"type":"ping"}` に `pong` を返す。`ping` を送るクライアントが45秒無通信だと切断扱いで退室
- 参加者一覧: `{"type":"members"}`
- ルームのパスワード: 作成時の `auth` メッセージの `pw` で設定、参加時に同じ `pw` が必要
- 人数の上限: 作成時に `?max=4` のように指定（超えると `room_full`）
- `GET /api/room/{kind}/{room_id}` で、参加せずに存在・人数・パスワードの有無を確認
- ホスト: 各ルームで最初に入った人。ホストが抜けると次の人に自動で交代し、`host` イベントを通知
- `/` : 使い方の説明ページ
- `/health` : 死活監視用 JSON
- `/home` : 管理ページ（パスワード必須。ルーム一覧、検索、強制クローズ）
- `GET /api/token/verify` : `Authorization: Bearer {token}` ヘッダーで確認する。`{ valid: boolean, invalid: boolean, reason: str|null, cid: str|null }`（無効は HTTP 400。reason は `missing_token` / `malformed_token` / `invalid_signature`）

## ファイル構成

| ファイル | 内容 |
| --- | --- |
| `server.py` | サーバー本体 |
| `templates/index.html` | `/` の使い方ページ |
| `templates/login.html` | `/home` のログイン画面 |
| `templates/home.html` | `/home` の管理画面 |
| `explanation.md` | 使い方とクライアントのコード例 |

## セットアップ

```bash
pip install -r requirements.txt
export HOME_PASSWORD="好きなパスワード"
uvicorn server:app --host 0.0.0.0 --port 8000
```

起動後、`http://localhost:8000/` に使い方が表示されます。

## 環境変数

| 名前 | 説明 |
| --- | --- |
| `HOME_PASSWORD` | `/home` のパスワード。未設定の場合、`/home` にはログインできません |
| `CID_SECRET` | `token` の署名鍵（任意）。固定すると、サーバー再起動後も発行済みの `token` が有効なまま。未設定なら起動ごとにランダム |

## Render へのデプロイ

- Build Command: `pip install -r requirements.txt`
- Start Command: `uvicorn server:app --host 0.0.0.0 --port $PORT`
- Environment に `HOME_PASSWORD` を追加
- Health Check Path: `/health`（`/` でも 200 を返します）

## 使い方

接続方法やクライアントのコードは [explanation.md](explanation.md) を参照してください。

## 注意

- ルームとログイン状態はメモリ上にのみ保持されます。再起動や Render のスリープで消えます。
- 認証は `/home` と管理 API のみです。WebSocket 側（`/ws/...`）に認証はありません。
- 複数インスタンスでの運用（スケールアウト）には対応していません。
