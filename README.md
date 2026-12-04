# signaling-server

WebRTC のシグナリングを中継する FastAPI 製 WebSocket サーバーです。Render などへのデプロイを想定しています。

> 現在の最新版は `server_v1.py` です。`server.py` は旧版として残しています。

## 機能

- `/ws/p2p/{room_id}` : 1対1用ルーム（最大2人）
- `/ws/mesh/{room_id}` : 複数人用ルーム（人数制限なし。送信者以外へ転送）
- `/` : 使い方の説明ページ
- `/health` : 死活監視用 JSON
- `/home` : 管理ページ（パスワード必須。ルーム一覧、検索、強制クローズ）

## ファイル構成

| ファイル | 内容 |
| --- | --- |
| `server_v1.py` | 最新版サーバー |
| `server.py` | 旧版（変更なし） |
| `templates/index_v1.html` | `/` の使い方ページ |
| `templates/login_v1.html` | `/home` のログイン画面 |
| `templates/home_v1.html` | `/home` の管理画面 |
| `templates/home.html` | 旧版の管理画面（変更なし） |
| `explanation.md` | 使い方とクライアントのコード例 |

## セットアップ

```bash
pip install -r requirements.txt
export HOME_PASSWORD="好きなパスワード"
uvicorn server_v1:app --host 0.0.0.0 --port 8000
```

起動後、`http://localhost:8000/` に使い方が表示されます。

## 環境変数

| 名前 | 説明 |
| --- | --- |
| `HOME_PASSWORD` | `/home` のパスワード。未設定の場合、`/home` にはログインできません |

## Render へのデプロイ

- Build Command: `pip install -r requirements.txt`
- Start Command: `uvicorn server_v1:app --host 0.0.0.0 --port $PORT`
- Environment に `HOME_PASSWORD` を追加
- Health Check Path: `/health`（`/` でも 200 を返します）

## 使い方

接続方法やクライアントのコードは [explanation.md](explanation.md) を参照してください。

## 注意

- ルームとログイン状態はメモリ上にのみ保持されます。再起動や Render のスリープで消えます。
- 認証は `/home` と管理 API のみです。WebSocket 側（`/ws/...`）に認証はありません。
- 複数インスタンスでの運用（スケールアウト）には対応していません。
