# シグナリングサーバー 使い方

サーバー: `signaling-server-dman.onrender.com`

| 使い方 | 読む章 |
| --- | --- |
| WebSocketだけで使う(データはサーバーが転送する) | 1 |
| WebRTCで使う(データは参加者同士が直接送る) | 2 |

## 1. WebSocketだけで使う

### 1-0. 流れ

1. サーバーを起こす(`GET /health`。休止中は1分ほどかかる)
2. `POST /api/cid` で `cid`(自分のID)と `token`(本人確認)をもらう
3. WebSocketで接続する(`wss://.../ws/mesh/ルーム名`)。接続したら、最初に `auth` メッセージで `token` を送る
4. 届いたイベント(入室・退室など)に応じて画面を更新する
5. データを送る(`ws.send(JSON.stringify({...}))`)。他の人から届いたデータは `onmessage` に届く
6. 10秒ごとに `ping` を送る
7. 切れたら再接続する

### 1-1. サーバーを起こす

無料枠のサーバーは、しばらく使わないと休止します。`GET /health` が `{ "status": "ok" }` を返すまで、2秒おきに繰り返してください(休止中は失敗する、または1分ほどかかる)。

### 1-2. cidとtokenをもらう

```javascript
const res = await fetch("https://signaling-server-dman.onrender.com/api/cid", { method: "POST" });
const { cid, token } = await res.json();
```
- `cid`: 参加者ID。他の参加者にも見えます。メッセージの `id` や `from` に使います。
- `token`: 本人確認用。他人には見せません。
- `sessionStorage` に保存しておくと、再読み込みしても同じ `cid` で入れます。
- サーバーが再起動すると `token` が無効になります(`invalid_token`)。そのときは取り直します。

### 1-3. tokenを確認する

```javascript
const res = await fetch("https://signaling-server-dman.onrender.com/api/token/verify", {
  headers: { Authorization: `Bearer ${token}` }, // token は URL ではなくヘッダーで送る
});
const result = await res.json();
// 有効(HTTP 200): { valid: true,  invalid: false, reason: null,                cid: "aB3dE5fG7hJk" }
// 無効(HTTP 400): { valid: false, invalid: true,  reason: "invalid_signature", cid: null }
```

`GET /api/token/verify` の返り値です。`token` は `Authorization: Bearer {token}` ヘッダーで渡します。

| フィールド | 内容 |
| --- | --- |
| `valid` | 有効なら `true`(HTTP 200)。無効なら `false`(HTTP 400) |
| `invalid` | 無効なら `true`(`valid` の逆) |
| `reason` | 有効なら `null`。無効なら理由が入る |
| `cid` | 有効なときのcid。無効なら `null` |

`reason` の値:

| 値 | 意味 |
| --- | --- |
| `missing_token` | `token` が空(ヘッダーがない) |
| `malformed_token` | 形式が違う |
| `invalid_signature` | 署名が違う(偽物、またはサーバー再起動後) |

保存しておいた `token` を接続の前に確認し、無効なら `/api/cid` で取り直します。

### 1-4. WebSocketで接続する

```javascript
const query = new URLSearchParams({ mode: "open", max: 4 });
const ws = new WebSocket(`wss://signaling-server-dman.onrender.com/ws/mesh/1234?${query}`);

// 接続したら、最初に auth メッセージを送る(token とパスワードは URL に付けない)
ws.onopen = () => {
  ws.send(JSON.stringify({ type: "auth", token, pw: "1111" }));
};
```

URLに付けるもの:

| パラメータ | 内容 |
| --- | --- |
| `mode` | `open`=新規作成のみ(同名ルームがあるとエラー)、`join`=参加のみ(なければエラー)、省略=どちらでも可 |
| `max` | 人数の上限。ルームを作る人が決める(例: `4`)。省略すると無制限。上限に達すると `room_full` で断られる |

最初のメッセージ `auth` に入れるもの(10秒以内に送る。送らないと `auth_required` で切られる):

| 項目 | 内容 |
| --- | --- |
| `token` | `/api/cid` でもらったもの |
| `pw` | 作成時は設定するパスワード、参加時は入力するパスワード。省略可 |

`token` とパスワードをURLに付けないのは、URLがアクセスログなどに残るためです。

- ルームは `/ws/mesh/ルーム名` です。同じルーム名で接続した人が、同じルームに入ります。
- 最初に入った人がホストです。
- 1つの `cid` は同時に1つのルームにしか入れません。別のルームに入ると、古い方から自動で抜けます。

### 1-5. 届いたイベントを処理する

`JSON.parse(event.data)` して、`msg.type` で分けます。

```javascript
ws.onmessage = (event) => {
  const msg = JSON.parse(event.data);
  switch (msg.type) {
    case "join":     /* 自分が入室した → msg.list, msg.host */ break;
    case "new_peer": /* 誰かが入室した → msg.id */ break;
    case "leave":    /* 誰かが退室した → msg.id, msg.reason */ break;
    case "host":     /* ホストが交代した → msg.id */ break;
    case "left":     /* 自分が退室した（接続は閉じる） */ break;
    case "pong":     /* ping の返事 */ break;
    case "members":  /* 参加者一覧 → msg.list */ break;
    case "error":    /* 失敗（接続は閉じる） → msg.code */ break;
    default:         /* 他の人が送ったデータ（msg.kind などで判断） */
  }
};
```

```javascript
let members = [];
let hostId = null;

// join: 自分の入室。参加者一覧とホストを覚える
members = msg.list;
hostId = msg.host;

// new_peer: 参加者を追加
if (!members.includes(msg.id)) members.push(msg.id);

// leave: 参加者を削除
members = members.filter((id) => id !== msg.id);

// host: ホスト交代
hostId = msg.id;
if (hostId === cid) { /* 自分が新しいホストになった */ }
```

### 1-6. データを送る(WebSocket)

```javascript
// 退室する → left が返り、接続が閉じる
ws.send(JSON.stringify({ type: "leave" }));

// 生存確認 → pong が返る。10秒おきに送る
ws.send(JSON.stringify({ type: "ping", t: Date.now() }));

// 参加者一覧がほしい → members が返る
ws.send(JSON.stringify({ type: "members" }));

// メッセージ → 自分以外の全員に届く
ws.send(JSON.stringify({ kind: "chat", from: cid, text: "こんにちは" }));

// 特定の1人宛て → 全員に届くので、受け取り側で msg.to を確認する
ws.send(JSON.stringify({ kind: "chat", from: cid, to: "相手のcid", text: "こんにちは" }));
// 受け取り側: if (msg.to && msg.to !== cid) return;
```

**注意**: 自分で作るメッセージには `type` を使わず、`kind` にしてください。`type` が `leave` / `ping` / `members` だと、サーバーの指示として処理され、転送されません。

### 1-7. 切れたときは再接続する

`ws.onclose` が呼ばれたら、同じ `token` で入り直します。再接続のときは、ルームが消えている可能性があるので `mode` は付けません(あればそのルームに入り、なければ作ります)。

```javascript
ws.onclose = () => {
  if (!wantToStay) return; // 自分で退室したときは再接続しない
  setTimeout(() => connect(room, "", password), 3000);
};
```

### 1-8. 参加せずにルームを確認する

```javascript
const res = await fetch("https://signaling-server-dman.onrender.com/api/room/mesh/1234");
const info = await res.json();
// { exists: true, count: 3, max: null, full: false, password: true }
```

### 1-9. サンプルコード

```javascript
const SERVER = "signaling-server-dman.onrender.com";
let ws = null;
let cid = null;

// ================= 接続 =================
// mode: "open"=新規作成のみ / "join"=参加のみ / ""=どちらでも、max: 人数の上限（ルームを作るときだけ。0=無制限）
async function connect(room, mode = "", password = "", max = 0) {
  // サーバーが休止中なら、起きるまで待つ
  while (true) {
    try {
      const res = await fetch(`https://${SERVER}/health`, { signal: AbortSignal.timeout(8000) });
      if ((await res.json()).status === "ok") break;
    } catch (e) {}
    console.log("サーバーを起動しています。1分ほどお待ちください…");
    await new Promise((resolve) => setTimeout(resolve, 2000));
  }

  // cid と token をもらう
  const res = await fetch(`https://${SERVER}/api/cid`, { method: "POST" });
  const identity = await res.json();
  cid = identity.cid;

  const query = new URLSearchParams({ mode });
  if (max) query.set("max", max);
  ws = new WebSocket(`wss://${SERVER}/ws/mesh/${encodeURIComponent(room)}?${query}`);
  // 接続したら、最初に auth を送る（token とパスワードは URL に付けない）
  ws.onopen = () => ws.send(JSON.stringify({ type: "auth", token: identity.token, pw: password }));

  ws.onmessage = (event) => receive(JSON.parse(event.data));
  ws.onclose = () => console.log("切断されました");
}

// ================= 受信 =================
function receive(msg) {
  switch (msg.type) {
    case "join":
      console.log("自分が入室", msg.list, "ホスト:", msg.host, msg.count + "人");
      break;
    case "new_peer":
      console.log("誰かが入室", msg.id);
      break;
    case "leave":
      console.log("誰かが退室", msg.id, msg.reason);
      break;
    case "host":
      console.log("ホスト交代", msg.previous, "→", msg.id);
      break;
    case "left":
      console.log("自分が退室", msg.reason); // このあと接続は閉じる
      break;
    case "pong":
      console.log("pong", Date.now() - msg.t + "ms");
      break;
    case "members":
      console.log("参加者一覧", msg.list, "ホスト:", msg.host);
      break;
    case "error":
      console.log("エラー", msg.code, msg.message); // このあと接続は閉じる
      break;
    default:
      // 他の人が送ったデータ
      if (msg.to && msg.to !== cid) return; // 自分宛てではない
      console.log("受信", msg);
  }
}

// ================= 送信 =================
function send(data) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(data));
}

// 生存確認（10秒ごとに自動で送る）
setInterval(() => send({ type: "ping", t: Date.now() }), 10000);

// --- 送信の例（コメントを外して使う）---
// send({ kind: "chat", from: cid, text: "こんにちは" });                       // 自分以外の全員へ
// send({ kind: "chat", from: cid, to: "相手のcid", text: "こんにちは" });     // 特定の1人へ（受け取り側が to を見て判断する）
// send({ type: "members" });                                                   // 参加者一覧を取得 → members が返る
// send({ type: "ping", t: Date.now() });                                       // 生存確認 → pong が返る（上で自動送信している）
// send({ type: "leave" });                                                     // 退室 → left が返り、接続が閉じる

// --- 使い方 ---
// connect("1234", "open", "1111", 4);   // ルームを作る（パスワード 1111、4人まで）
// connect("1234", "join", "1111");   // ルームに参加する
```

## 2. WebRTCで使う

### 2-0. 流れ

1. サーバーを起こす(`GET /health`。休止中は1分ほどかかる)
2. `POST /api/cid` で `cid`(自分のID)と `token`(本人確認)をもらう
3. WebSocketで接続する(`wss://.../ws/mesh/ルーム名`)。接続したら、最初に `auth` メッセージで `token` を送る。つなぐための相談と、入退室のイベントの受け取りに使う
4. `join` を受け取って、入室できたことを確認する
5. 新しい人が入ると、先にいた人全員に `new_peer` が届く
6. 先にいた側: WebRTC接続を作り、`offer` をWebSocketで相手に送る
7. 新しく入った側: `offer` を受け取り、`answer` をWebSocketで返す
8. 両者が `ice` をWebSocketで送り合う
9. DataChannelが開く(`channel.onopen`)。これ以降のデータは `channel.send` で直接送り、WebSocketは使わない
10. 10秒ごとに `ping` を送る(WebSocketの接続を保つため)
11. 相手が抜けると `leave` が届くので、その相手のWebRTC接続を閉じる

### 2-1. サーバーを起こす

無料枠のサーバーは、しばらく使わないと休止します。`GET /health` が `{ "status": "ok" }` を返すまで、2秒おきに繰り返してください(休止中は失敗する、または1分ほどかかる)。

### 2-2. cidとtokenをもらう

```javascript
const res = await fetch("https://signaling-server-dman.onrender.com/api/cid", { method: "POST" });
const { cid, token } = await res.json();
```
- `cid`: 参加者ID。他の参加者にも見えます。メッセージの `id` や `from` に使います。
- `token`: 本人確認用。他人には見せません。
- `sessionStorage` に保存しておくと、再読み込みしても同じ `cid` で入れます。
- サーバーが再起動すると `token` が無効になります(`invalid_token`)。そのときは取り直します。

### 2-3. tokenを確認する

```javascript
const res = await fetch("https://signaling-server-dman.onrender.com/api/token/verify", {
  headers: { Authorization: `Bearer ${token}` }, // token は URL ではなくヘッダーで送る
});
const result = await res.json();
// 有効(HTTP 200): { valid: true,  invalid: false, reason: null,                cid: "aB3dE5fG7hJk" }
// 無効(HTTP 400): { valid: false, invalid: true,  reason: "invalid_signature", cid: null }
```

`GET /api/token/verify` の返り値です。`token` は `Authorization: Bearer {token}` ヘッダーで渡します。

| フィールド | 内容 |
| --- | --- |
| `valid` | 有効なら `true`(HTTP 200)。無効なら `false`(HTTP 400) |
| `invalid` | 無効なら `true`(`valid` の逆) |
| `reason` | 有効なら `null`。無効なら理由が入る |
| `cid` | 有効なときのcid。無効なら `null` |

`reason` の値:

| 値 | 意味 |
| --- | --- |
| `missing_token` | `token` が空(ヘッダーがない) |
| `malformed_token` | 形式が違う |
| `invalid_signature` | 署名が違う(偽物、またはサーバー再起動後) |

保存しておいた `token` を接続の前に確認し、無効なら `/api/cid` で取り直します。

### 2-4. WebSocketで接続する

```javascript
const query = new URLSearchParams({ mode: "open", max: 4 });
const ws = new WebSocket(`wss://signaling-server-dman.onrender.com/ws/mesh/1234?${query}`);

// 接続したら、最初に auth メッセージを送る(token とパスワードは URL に付けない)
ws.onopen = () => {
  ws.send(JSON.stringify({ type: "auth", token, pw: "1111" }));
};
```

URLに付けるもの:

| パラメータ | 内容 |
| --- | --- |
| `mode` | `open`=新規作成のみ(同名ルームがあるとエラー)、`join`=参加のみ(なければエラー)、省略=どちらでも可 |
| `max` | 人数の上限。ルームを作る人が決める(例: `4`)。省略すると無制限。上限に達すると `room_full` で断られる |

最初のメッセージ `auth` に入れるもの(10秒以内に送る。送らないと `auth_required` で切られる):

| 項目 | 内容 |
| --- | --- |
| `token` | `/api/cid` でもらったもの |
| `pw` | 作成時は設定するパスワード、参加時は入力するパスワード。省略可 |

`token` とパスワードをURLに付けないのは、URLがアクセスログなどに残るためです。

- ルームは `/ws/mesh/ルーム名` です。同じルーム名で接続した人が、同じルームに入ります。
- 最初に入った人がホストです。
- 1つの `cid` は同時に1つのルームにしか入れません。別のルームに入ると、古い方から自動で抜けます。

### 2-5. 届いたイベントを処理する

`JSON.parse(event.data)` して、`msg.type` で分けます。

```javascript
ws.onmessage = (event) => {
  const msg = JSON.parse(event.data);
  switch (msg.type) {
    case "join":     /* 自分が入室した → msg.list, msg.host */ break;
    case "new_peer": /* 誰かが入室した → msg.id */ break;
    case "leave":    /* 誰かが退室した → msg.id, msg.reason */ break;
    case "host":     /* ホストが交代した → msg.id */ break;
    case "left":     /* 自分が退室した（接続は閉じる） */ break;
    case "pong":     /* ping の返事 */ break;
    case "members":  /* 参加者一覧 → msg.list */ break;
    case "error":    /* 失敗（接続は閉じる） → msg.code */ break;
    default:         /* 他の人から届いたシグナル（offer / answer / ice）→ 2-8 */
  }
};
```

```javascript
let members = [];
let hostId = null;

// join: 自分の入室。参加者一覧とホストを覚える
members = msg.list;
hostId = msg.host;

// new_peer: 参加者を追加
if (!members.includes(msg.id)) members.push(msg.id);

// leave: 参加者を削除
members = members.filter((id) => id !== msg.id);

// host: ホスト交代
hostId = msg.id;
if (hostId === cid) { /* 自分が新しいホストになった */ }
```

### 2-6. WebSocketで送るもの

```javascript
// 退室する → left が返り、接続が閉じる
ws.send(JSON.stringify({ type: "leave" }));

// 生存確認 → pong が返る。10秒おきに送る
ws.send(JSON.stringify({ type: "ping", t: Date.now() }));

// 参加者一覧がほしい → members が返る
ws.send(JSON.stringify({ type: "members" }));
```

WebRTCで送るデータは、WebSocketではなく DataChannel で送ります(2-9)。

### 2-7. WebRTC接続を作る

メッセージ本体はWebRTCのDataChannelで直接送ります。WebSocketは、つなぐための相談(offer / answer / ice)を相手に届けるためだけに使います。接続は相手ごとに1本ずつ作るので、相手の `cid` をキーにして管理します。

```javascript
const peers = {}; // 相手の cid -> { pc, channel }
```

#### 届いたイベントとやること

| 届いたもの | 誰が受け取る | やること |
| --- | --- | --- |
| `type: "new_peer"` | 先にいた側 | 接続を作って `offer` を送る |
| `kind: "offer"` | 新しく入った側 | 接続を作って `answer` を返す |
| `kind: "answer"` | 先にいた側 | `setRemoteDescription` で受け取る |
| `kind: "ice"` | 両方 | `addIceCandidate` で追加する |
| `type: "leave"` | 全員 | その相手の接続を閉じて、`peers` から消す |

#### つなぐために送るメッセージの形

どれも、WebSocketで特定の相手に送ります(`to` が自分のcidのものだけ処理します)。

```javascript
// offer（先にいた側 → 新しい人）
ws.send(JSON.stringify({ kind: "offer", from: cid, to: 相手のcid, sdp: pc.localDescription }));

// answer（新しい人 → 先にいた側）
ws.send(JSON.stringify({ kind: "answer", from: cid, to: 相手のcid, sdp: pc.localDescription }));

// ice（両方。候補が見つかるたびに送る）
ws.send(JSON.stringify({ kind: "ice", from: cid, to: 相手のcid, candidate: e.candidate }));
```

#### 接続を作る関数

```javascript
const ICE = { iceServers: [{ urls: "stun:stun.l.google.com:19302" }] };

function createPeer(peerId) {
  const pc = new RTCPeerConnection(ICE);
  peers[peerId] = { pc, channel: null };
  // ice の候補が見つかったら、相手に送る
  pc.onicecandidate = (e) => {
    if (e.candidate) sendSignal(peerId, { kind: "ice", candidate: e.candidate });
  };
  // offer を受け取った側は、ここで DataChannel を受け取る
  pc.ondatachannel = (e) => setupChannel(peerId, e.channel);
  return pc;
}
```

### 2-8. offer を送る・answer を返す・ice を受け取る

#### 先にいた側: offer を送る(`new_peer` を受け取ったとき)

```javascript
const pc = createPeer(msg.id);
setupChannel(msg.id, pc.createDataChannel("chat"));
await pc.setLocalDescription(await pc.createOffer());
sendSignal(msg.id, { kind: "offer", sdp: pc.localDescription });
```

#### 新しく入った側: answer を返す(`offer` を受け取ったとき)

```javascript
const pc = createPeer(msg.from);
await pc.setRemoteDescription(msg.sdp);
await pc.setLocalDescription(await pc.createAnswer());
sendSignal(msg.from, { kind: "answer", sdp: pc.localDescription });
```

#### answer と ice を受け取る

```javascript
await peers[msg.from].pc.setRemoteDescription(msg.sdp);       // kind: "answer"
await peers[msg.from]?.pc.addIceCandidate(msg.candidate);     // kind: "ice"
```

### 2-9. WebRTCでデータを送受信する(DataChannel)

```javascript
function setupChannel(peerId, channel) {
  peers[peerId].channel = channel;
  channel.onopen = () => { /* WebRTC接続できた。ここから送れる */ };
  channel.onmessage = (e) => { /* 受信: e.data */ };
}

// 全員に送る
for (const peer of Object.values(peers)) {
  if (peer.channel && peer.channel.readyState === "open") peer.channel.send("こんにちは");
}

// 特定の1人に送る
peers["相手のcid"].channel.send("こんにちは");

// オブジェクトを送るときは JSON にする
peers["相手のcid"].channel.send(JSON.stringify({ kind: "chat", text: "こんにちは" }));
// 受信側: const data = JSON.parse(e.data);
```

### 2-10. WebRTCの注意

- 届いたシグナルは、**1つずつ順番に**処理してください。`async` の処理を並べて走らせると、ICEが `offer` / `answer` の設定前に届いて失敗することがあります。サンプルでは、Promiseの列(`queue`)で順番にしています。
- 3人以上のルームでは、参加者ごとにWebRTC接続が1本ずつできます。
- WebRTCがつながったあとも、WebSocketの接続は保ってください。入退室・ホスト交代のイベントが届かなくなり、サーバーから退室扱いにされます(10秒ごとの `ping` が必要です)。
- WebSocketが切れても、すでにできたWebRTC接続はそのまま続きます。
- 同じ `cid` で入り直すと、他の人には `leave` のあとに `new_peer` が届きます。`leave` で古い接続を閉じ、`new_peer` で新しく作り直されるので、上の手順のままで動きます。
- ネットワークによっては、STUNだけではつながらず、TURNサーバーが必要になることがあります。

### 2-11. 切れたときは再接続する

`ws.onclose` が呼ばれたら、同じ `token` で入り直します。再接続のときは、ルームが消えている可能性があるので `mode` は付けません(あればそのルームに入り、なければ作ります)。

```javascript
ws.onclose = () => {
  if (!wantToStay) return; // 自分で退室したときは再接続しない
  setTimeout(() => connect(room, "", password), 3000);
};
```

### 2-12. 参加せずにルームを確認する

```javascript
const res = await fetch("https://signaling-server-dman.onrender.com/api/room/mesh/1234");
const info = await res.json();
// { exists: true, count: 3, max: null, full: false, password: true }
```

### 2-13. サンプルコード

```javascript
const SERVER = "signaling-server-dman.onrender.com";
const ICE = { iceServers: [{ urls: "stun:stun.l.google.com:19302" }] };

let ws = null;
let cid = null;
const peers = {}; // 相手の cid -> { pc, channel }
let queue = Promise.resolve(); // 届いたシグナルを1つずつ順番に処理するための列

// ================= 接続 =================
async function connect(room, mode = "", password = "", max = 0) {
  // サーバーが休止中なら、起きるまで待つ
  while (true) {
    try {
      const res = await fetch(`https://${SERVER}/health`, { signal: AbortSignal.timeout(8000) });
      if ((await res.json()).status === "ok") break;
    } catch (e) {}
    console.log("サーバーを起動しています。1分ほどお待ちください…");
    await new Promise((resolve) => setTimeout(resolve, 2000));
  }

  const res = await fetch(`https://${SERVER}/api/cid`, { method: "POST" });
  const identity = await res.json();
  cid = identity.cid;

  const query = new URLSearchParams({ mode });
  if (max) query.set("max", max);
  ws = new WebSocket(`wss://${SERVER}/ws/mesh/${encodeURIComponent(room)}?${query}`);
  // 接続したら、最初に auth を送る（token とパスワードは URL に付けない）
  ws.onopen = () => ws.send(JSON.stringify({ type: "auth", token: identity.token, pw: password }));

  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    queue = queue.then(() => receive(msg)).catch(console.error); // 順番に処理する
  };
  ws.onclose = () => console.log("サーバーとの接続が切れました（WebRTC接続は続きます）");
}

// ================= WebSocketで送る =================
function send(data) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(data));
}

// つなぐための情報を、特定の相手に送る
function sendSignal(to, data) {
  send({ from: cid, to, ...data });
}

// 生存確認（10秒ごとに自動で送る。WebRTCがつながったあとも必要）
setInterval(() => send({ type: "ping", t: Date.now() }), 10000);

// ================= WebRTCの準備 =================
function createPeer(peerId) {
  const pc = new RTCPeerConnection(ICE);
  peers[peerId] = { pc, channel: null };
  pc.onicecandidate = (e) => {
    if (e.candidate) sendSignal(peerId, { kind: "ice", candidate: e.candidate });
  };
  pc.ondatachannel = (e) => setupChannel(peerId, e.channel); // offer を受け取った側はここで受け取る
  return pc;
}

function setupChannel(peerId, channel) {
  peers[peerId].channel = channel;
  channel.onopen = () => console.log("WebRTC接続しました", peerId);
  channel.onmessage = (e) => console.log("WebRTC受信", peerId, e.data);
}

// ================= 受信（WebSocketから届いたもの）=================
async function receive(msg) {
  switch (msg.type) {
    case "join":
      console.log("自分が入室", msg.list, "ホスト:", msg.host);
      return;
    case "new_peer": {
      // 先にいた側: 接続を作って offer を送る
      const pc = createPeer(msg.id);
      setupChannel(msg.id, pc.createDataChannel("chat"));
      await pc.setLocalDescription(await pc.createOffer());
      sendSignal(msg.id, { kind: "offer", sdp: pc.localDescription });
      return;
    }
    case "leave":
      console.log("誰かが退室", msg.id, msg.reason);
      peers[msg.id]?.pc.close();
      delete peers[msg.id];
      return;
    case "host":
      console.log("ホスト交代", msg.previous, "→", msg.id);
      return;
    case "left":
      console.log("自分が退室", msg.reason);
      return;
    case "pong":
      console.log("pong", Date.now() - msg.t + "ms");
      return;
    case "members":
      console.log("参加者一覧", msg.list, "ホスト:", msg.host);
      return;
    case "error":
      console.log("エラー", msg.code, msg.message);
      return;
  }

  // ここから下は、他の人が送ってきたシグナル
  if (msg.to !== cid) return; // 自分宛てではない

  if (msg.kind === "offer") {
    // 新しく入った側: 接続を作って answer を返す
    const pc = createPeer(msg.from);
    await pc.setRemoteDescription(msg.sdp);
    await pc.setLocalDescription(await pc.createAnswer());
    sendSignal(msg.from, { kind: "answer", sdp: pc.localDescription });
  } else if (msg.kind === "answer") {
    await peers[msg.from].pc.setRemoteDescription(msg.sdp);
  } else if (msg.kind === "ice") {
    await peers[msg.from]?.pc.addIceCandidate(msg.candidate);
  }
}

// ================= WebRTCで送る =================
function sendToAll(text) {
  for (const peer of Object.values(peers)) {
    if (peer.channel && peer.channel.readyState === "open") peer.channel.send(text);
  }
}

function sendToOne(peerId, text) {
  const channel = peers[peerId]?.channel;
  if (channel && channel.readyState === "open") channel.send(text);
}

// --- 送信の例（コメントを外して使う）---
// sendToAll("こんにちは");                                          // WebRTCでつながっている全員へ
// sendToOne("相手のcid", "こんにちは");                              // WebRTCで特定の1人へ
// sendToAll(JSON.stringify({ kind: "chat", text: "こんにちは" }));  // オブジェクトは JSON にして送る（受信側で JSON.parse）
// send({ type: "members" });                                        // 参加者一覧を取得 → members が返る
// send({ type: "ping", t: Date.now() });                            // 生存確認 → pong が返る（上で自動送信している）
// send({ type: "leave" });                                          // 退室 → left が返り、接続が閉じる
//
// --- つなぐための送信（コード内で自動的に送られる）---
// sendSignal("相手のcid", { kind: "offer", sdp: pc.localDescription });    // 先にいた側 → 新しい人
// sendSignal("相手のcid", { kind: "answer", sdp: pc.localDescription });   // 新しい人 → 先にいた側
// sendSignal("相手のcid", { kind: "ice", candidate: e.candidate });        // 両方

// --- 使い方 ---
// connect("1234", "open", "1111", 4);   // ルームを作る（パスワード 1111、4人まで）
// connect("1234", "join", "1111");   // ルームに参加する
```

## 3. 早見表

### 受け取るイベント

| type | 届くタイミング | 中身 |
| --- | --- | --- |
| `join` | 自分の入室に成功したとき | `id`(自分のcid)、`list`(全員のcid)、`host`、`room`、`password`、`count` |
| `new_peer` | 他の人が入室したとき | `id`、`count` |
| `leave` | 他の人が退室したとき | `id`、`reason`、`count` |
| `host` | ホストが交代したとき | `id`(新ホスト)、`previous`、`count` |
| `left` | 自分が退室したとき(接続は閉じる) | `reason`、`room` |
| `pong` | `ping` の返事 | `t`、`count` |
| `members` | `members` の返事 | `list`、`host`、`room`、`count` |
| `error` | 作成・参加に失敗したとき(接続は閉じる) | `message`、`code` |

### `leave` の `reason`

| 値 | 意味 |
| --- | --- |
| `leave` | 本人が退室シグナルを送った |
| `disconnect` | 通信が切れた |
| `timeout` | `ping` が45秒途絶えた |
| `moved` | 別のルームに移動した |
| `replaced` | 同じcidで入り直した |

### `error` の `code`

| 値 | 意味 | 対処 |
| --- | --- | --- |
| `exists` | `mode: "open"` なのに、同名ルームがある | 別のルーム名にする |
| `not_found` | `mode: "join"` なのに、ルームがない | ルーム名を確認する |
| `bad_password` | パスワードが違う | 入力し直す |
| `room_full` | 人数の上限(`max`)に達している | 別のルームにする |
| `auth_required` | 接続後、10秒以内に最初のメッセージ `auth` を送っていない | `onopen` で `auth` を送る |
| `invalid_token` | `auth` の `token` が無効(サーバー再起動後など) | `/api/cid` で取り直して、もう一度接続する(事前に `/api/token/verify` で確認できる) |

## 4. 注意

- 10秒ごとに `ping` を送ってください。`ping` を送るようになったあと45秒間何も送らないと、サーバーが切断扱いにして退室させます。
- スマホのスリープ復帰時にも、すぐ `ping` を送ると早く気づけます。
- `token` とパスワード(`pw`)は、URLではなく接続後の最初のメッセージ(`auth`)で送ります。URLやアクセスログには残りません。
- ルームの情報はサーバーのメモリ上にあります。サーバーが再起動すると、すべて消えます。
