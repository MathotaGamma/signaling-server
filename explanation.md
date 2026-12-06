# 使い方と実装例

## 1. サーバーの準備

```bash
pip install -r requirements.txt
export HOME_PASSWORD="好きなパスワード"
uvicorn server:app --host 0.0.0.0 --port 8000
```

デプロイ後のURLを `YOUR_HOST` とします（Render なら `xxxx.onrender.com`）。HTTPS 環境では `wss://`、ローカルでは `ws://` を使います。

Render の無料プランはしばらく使わないとスリープします。接続前に `https://YOUR_HOST/health` を fetch して起こしておくと確実です。

## 2. プロトコル

### 接続

| 種別 | URL | 人数 |
| --- | --- | --- |
| P2P | `wss://YOUR_HOST/ws/p2p/{room_id}` | 最大2人 |
| Mesh | `wss://YOUR_HOST/ws/mesh/{room_id}` | 無制限 |

### cid（参加者ID）の取得

`cid` は **サーバーが発行します**（クライアントが自分で決めることはできません）。接続の前に `POST /api/cid`（`GET` でも可）で取得してください。

```javascript
const res = await fetch("https://YOUR_HOST/api/cid", { method: "POST" });
const { cid, token } = await res.json();
// cid:   "aB3dE5fG7hJk"  … 参加者ID。他の参加者にも見える（メッセージの id になる）
// token: "aB3dE5fG7hJk.1a2b3c4d5e6f7a8b"  … 本人確認用。他人に見せない
```

- `cid` は 72bit のランダム値で、重複しません。
- `token` は `cid` にサーバーの署名を付けたものです。接続時に `?token=` として渡すと、サーバーが署名を確認して `cid` を取り出します。偽の `token` や、他人の `cid` を名乗る接続は `Invalid token`（`code: "invalid_token"`）で拒否されます。
- `token` を保存しておけば、ページを再読み込みしたり、切断から再接続したりしても同じ `cid` で入り直せます（タブごとなら `sessionStorage` が便利です）。
- `token` なしで接続すると、接続ごとに新しい `cid` が割り当てられます。ただし再接続で同じ `cid` には戻れません。
- サーバーを再起動すると、発行済みの `token` は無効になります（`invalid_token`）。その場合は `/api/cid` で取り直してください。環境変数 `CID_SECRET` に固定の文字列を設定すると、再起動後も有効なままになります。
- `token` は接続URLに付くため、サーバーのアクセスログに残る可能性があります。

```javascript
const ws = new WebSocket(`wss://YOUR_HOST/ws/mesh/my-room?token=${token}&mode=open`);
```

### ルームの管理

- メッセージの `id`（`join` / `new_peer` / `leave` / `host`）はすべて `cid` です。
- **1つの `cid` は、P2P・Mesh を通じて同時に1つのルームにしか所属できません。** 別のルームや同じルームに入り直すと、古い接続はサーバーが外して閉じます（本人には `left` が、他の人には `leave` が届きます）。
- 外れたのがホストなら、次に古い参加者がホストになり、`host` が届きます。

`mode` で作成と参加を区別できます。

| mode | 動作 |
| --- | --- |
| `open` | 新規作成のみ。同名のルームに他の人がいると `Room already exists` エラー |
| `join` | 参加のみ。ルームがないと `Room not found` エラー |
| 省略 | なければ作成、あれば参加 |

エラーになった場合、いま入っているルームからは抜けません。

### 退室

退室したいときは `{"type": "leave"}` を送ります。サーバーは部屋から外して `left` を返し、接続を閉じます。

```javascript
ws.send(JSON.stringify({ type: "leave" }));
```

接続を閉じるだけでも退室になります。

### パスワード

最初に入った人（ルームを作った人）が `?pw=` でルームのパスワードを決めます。後から入る人は同じ `pw` を付けないと `Wrong password`（`code: "bad_password"`）で拒否されます。ルームが空になるとパスワードも消えます。

```javascript
// 作成（パスワード付き）
new WebSocket(`wss://YOUR_HOST/ws/mesh/my-room?token=${token}&mode=open&pw=himitsu`);
// 参加
new WebSocket(`wss://YOUR_HOST/ws/mesh/my-room?token=${token}&mode=join&pw=himitsu`);
```

パスワードはサーバー側ではハッシュで保持しますが、URL に付くため、サーバーのアクセスログに残る可能性があります。重要な用途には使わないでください。

### 参加せずにルームの状況を確認する

ログイン不要の HTTP API です。

```javascript
const info = await (await fetch("https://YOUR_HOST/api/room/mesh/my-room")).json();
// { kind: "mesh", room_id: "my-room", exists: true, count: 3, max: null, full: false, password: true }
```

| 項目 | 内容 |
| --- | --- |
| `exists` | ルームがあるか |
| `count` | 参加人数 |
| `max` | 最大人数（Mesh は `null`、P2P は 2） |
| `full` | 満員か |
| `password` | パスワードが設定されているか |

### 生存確認（ping / pong）

`{"type": "ping", "t": 送信時刻}` を送ると、サーバーが `{"type": "pong", "t": 同じ値, "count": 現在の人数}` を返します。`t` から往復時間を計れます。

- `ping` を送るクライアントが **45秒** 無通信になると、サーバーが切断扱いにして退室させます。他の人には `leave`（`reason: "timeout"`）と、必要なら `host` が届きます。
- 10〜15秒おきに `ping` を送ってください。
- `pong` が30秒返ってこなければ、接続が死んでいるので再接続します。同じ `token`（`cid`）で入り直すと、古い接続はサーバーが片付けます（他の人には `leave`（`reason: "replaced"`）と `new_peer` が届きます）。
- `pong` の `count` が手元の参加者数と違うときは、`members` で一覧を取り直してください。

### 参加者一覧

`{"type": "members"}` を送ると、`{"type": "members", "room": "...", "list": [...], "host": "...", "count": 3}` が返ります。

### 役割の決め方

新しく入った人には `join` の `list` が届き、既存の人には `new_peer` が届きます。次のルールにすると offer の衝突が起きません。

- `new_peer` を受け取った人（既存側）が offer を作って送る
- 新しく入った人（`join` を受け取った側）は offer を待って answer を返す

転送は宛先を絞らないので、メッセージに `from` と `to` を入れ、`to` が自分のIDでないものは無視します。

## 3. P2P の完全なコード

2人で使う例です。ブラウザで同じ `room_id` を開くと DataChannel でチャットできます。

```html
<!DOCTYPE html>
<html lang="ja">
  <head>
    <meta charset="UTF-8" />
    <title>P2P サンプル</title>
  </head>
  <body>
    <input id="room" value="my-room" />
    <button id="connect">接続</button>
    <div id="log"></div>
    <input id="text" />
    <button id="send">送信</button>

    <script>
      const HOST = "YOUR_HOST";
      const ICE = { iceServers: [{ urls: "stun:stun.l.google.com:19302" }] };

      let ws = null;
      let pc = null;
      let channel = null;
      let myId = null;
      let peerId = null;

      const log = (text) => {
        const div = document.createElement("div");
        div.textContent = text;
        document.getElementById("log").appendChild(div);
      };

      const sendSignal = (data) => ws.send(JSON.stringify({ from: myId, to: peerId, ...data }));

      function createPeer() {
        pc = new RTCPeerConnection(ICE);
        pc.onicecandidate = (e) => {
          if (e.candidate) sendSignal({ kind: "ice", candidate: e.candidate });
        };
        pc.ondatachannel = (e) => setupChannel(e.channel);
      }

      function setupChannel(ch) {
        channel = ch;
        channel.onopen = () => log("DataChannel open");
        channel.onmessage = (e) => log("相手: " + e.data);
      }

      document.getElementById("connect").onclick = async () => {
        const room = document.getElementById("room").value;
        await fetch(`https://${HOST}/health`).catch(() => {});
        ws = new WebSocket(`wss://${HOST}/ws/p2p/${encodeURIComponent(room)}`);

        ws.onmessage = async (event) => {
          const msg = JSON.parse(event.data);

          if (msg.type === "join") {
            myId = msg.id;
            log("入室: " + myId);
            return;
          }
          if (msg.type === "error") {
            log("エラー: " + msg.message);
            return;
          }
          if (msg.type === "new_peer") {
            // 既存側: offer を送る
            peerId = msg.id;
            createPeer();
            setupChannel(pc.createDataChannel("chat"));
            const offer = await pc.createOffer();
            await pc.setLocalDescription(offer);
            sendSignal({ kind: "offer", sdp: pc.localDescription });
            return;
          }
          if (msg.type === "leave") {
            log("相手が退室しました");
            if (pc) pc.close();
            pc = null;
            return;
          }

          // 以下は相手から転送されたシグナル
          if (msg.to !== myId) return;
          if (msg.kind === "offer") {
            peerId = msg.from;
            createPeer();
            await pc.setRemoteDescription(msg.sdp);
            const answer = await pc.createAnswer();
            await pc.setLocalDescription(answer);
            sendSignal({ kind: "answer", sdp: pc.localDescription });
          } else if (msg.kind === "answer") {
            await pc.setRemoteDescription(msg.sdp);
          } else if (msg.kind === "ice" && pc) {
            await pc.addIceCandidate(msg.candidate);
          }
        };
      };

      document.getElementById("send").onclick = () => {
        const input = document.getElementById("text");
        if (channel && channel.readyState === "open") {
          channel.send(input.value);
          log("自分: " + input.value);
          input.value = "";
        }
      };
    </script>
  </body>
</html>
```

## 4. Mesh のコード（要点）

Mesh は参加者ごとに RTCPeerConnection を持ちます。P2P との違いは、接続を `peers[相手ID]` で管理する点です。

```javascript
const HOST = "YOUR_HOST";
const ICE = { iceServers: [{ urls: "stun:stun.l.google.com:19302" }] };

const ws = new WebSocket(`wss://${HOST}/ws/mesh/my-room`);
const peers = {}; // peerId -> { pc, channel }
let myId = null;

const sendTo = (to, data) => ws.send(JSON.stringify({ from: myId, to, ...data }));

function createPeer(peerId) {
  const pc = new RTCPeerConnection(ICE);
  const peer = { pc, channel: null };
  peers[peerId] = peer;

  pc.onicecandidate = (e) => {
    if (e.candidate) sendTo(peerId, { kind: "ice", candidate: e.candidate });
  };
  pc.ondatachannel = (e) => {
    peer.channel = e.channel;
    e.channel.onmessage = (ev) => console.log(peerId, ev.data);
  };
  return peer;
}

ws.onmessage = async (event) => {
  const msg = JSON.parse(event.data);

  if (msg.type === "join") {
    myId = msg.id; // 既存メンバーからの offer を待つ
    return;
  }
  if (msg.type === "new_peer") {
    const peer = createPeer(msg.id);
    peer.channel = peer.pc.createDataChannel("data");
    peer.channel.onmessage = (ev) => console.log(msg.id, ev.data);
    const offer = await peer.pc.createOffer();
    await peer.pc.setLocalDescription(offer);
    sendTo(msg.id, { kind: "offer", sdp: peer.pc.localDescription });
    return;
  }
  if (msg.type === "leave") {
    peers[msg.id]?.pc.close();
    delete peers[msg.id];
    return;
  }
  if (msg.to !== myId) return;

  if (msg.kind === "offer") {
    const peer = createPeer(msg.from);
    await peer.pc.setRemoteDescription(msg.sdp);
    const answer = await peer.pc.createAnswer();
    await peer.pc.setLocalDescription(answer);
    sendTo(msg.from, { kind: "answer", sdp: peer.pc.localDescription });
  } else if (msg.kind === "answer") {
    await peers[msg.from].pc.setRemoteDescription(msg.sdp);
  } else if (msg.kind === "ice") {
    await peers[msg.from]?.pc.addIceCandidate(msg.candidate);
  }
};

// 全員へ送信
const broadcast = (text) => {
  for (const { channel } of Object.values(peers)) {
    if (channel?.readyState === "open") channel.send(text);
  }
};
```

## 5. 管理ページ

1. `https://YOUR_HOST/home` を開く
2. `HOME_PASSWORD` を入力してログイン
3. アクティブなルームの種別・人数・接続IDが3秒ごとに更新される
4. 検索ボックスと種別フィルタで絞り込み、「閉じる」で部屋ごと、「全ルームを閉じる」で全部屋を強制切断できる

ログイン状態は12時間有効です。サーバーを再起動するとログアウトされます。パスワードを5回続けて間違えると、そのIPからは60秒間ログインできません。

## 6. トラブルシューティング

| 症状 | 原因と対処 |
| --- | --- |
| 接続できない | Render のスリープ。`/health` を先に開く。HTTPS 環境では `wss://` を使う |
| `Room is full` | P2P は2人まで。3人以上なら Mesh を使う |
| 切断されたのに他の人へ通知されない | `ping` を送っていないと、サーバーは切断に気づくまで時間がかかります。10〜15秒おきの `ping` を入れてください |
| `/home` にログインできない | `HOME_PASSWORD` が未設定。環境変数を設定して再デプロイ |
| 接続しても映像・データが通らない | NAT 越えに失敗。TURN サーバーを `iceServers` に追加する |
