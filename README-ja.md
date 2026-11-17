# zen-free-proxy — OpenCode ハイブリッドブリッジ

[brianmsm/opencode-zen-server](https://github.com/brianmsm/opencode-zen-server) は通常チャットと Jev の型付き判断を OMP に提供します。コンパイル済み **OpenCode SDK サーバーはカタログ・価格情報と Jev**（`/api/experimental/generate/decisions`）に使用し、通常チャットは別の **Bun ワーカーから公式エンドポイントへ匿名送信**します。固定された native 2.2.5 framing を使うクライアントエミュレーションであり、ネイティブチャットセッションや不透明なエージェント委譲ではありません。**Jev はチャットモデルではありません。**

PyPI の元パッケージにはこの変更はありません。この checkout をインストールしてください。詳細な API 制約と全設定は [English README](README.md) が共通リファレンスです。

## インストールと起動

Python 3.12 以上、[uv](https://docs.astral.sh/uv/)、インストール済みの OpenCode と Bun が必要です。`--opencode-binary` と `--bun-binary` に **実際の ELF / Mach-O / PE バイナリの絶対パス**を指定できます。shell / npm ランチャーや mise shim は使わず、別途インストールしてください。自動ダウンロードはしません。

```sh
uv sync --frozen
```

### 既存 Console OAuth の再利用（明示的な選択）

**ネイティブのカタログ/Jev に限る安全性とのトレードオフ:** 既存データストアを共有し、OpenCode 自身が OAuth を読込・更新し、ネイティブ処理のログなどを書き込む場合があります。ストアはファイル権限（0600）で保護され、GNOME Keyring ではありません。`store:false` は履歴削除の保証ではありません。一方、通常チャットは Bun による全履歴 HTTP で、SDK の chat/session API には送信せず、アカウントキーや OAuth ストアも渡しません。同一 UID / root に対するサンドボックスではありません。

すでに有効な Console OAuth 接続が必要です。`secret-tool` とロック解除済みの Secret Service で、ローカルキー**だけ**を対話保存し、データホームを明示します。

```sh
secret-tool store --label='Zen proxy client' application zen-free-proxy credential client
uv run --frozen zen-free-proxy --keyring \
  --opencode-binary /absolute/path/to/real/opencode \
  --opencode-data-home "$HOME/.local/share"
```

パスは既存の絶対パスで、`opencode/` を含む **XDG データ親ディレクトリ**です。`opencode` 自体のディレクトリではありません。インストール先に合わせて変更してください。共有するのは `XDG_DATA_HOME` だけで、HOME / config / cache / state / cwd は専用のままです。プロキシはトークンの読込・export、DB コピー、新規ログイン、共有ストア削除を行いません。常駐デーモンの導入や OMP 設定の変更も行いません。

起動時は公開 API `GET /api/integration` の一覧メタデータでネイティブの有効化を待ち、最初の OpenCode 接続が有効な OAuth であることを要求します。欠落・非 OAuth・`needs_auth` は 503 で失敗し、API キーや匿名アクセスへフォールバックしません。このモードの `--keyring` は `client` **だけ**を読み、`upstream` 項目は不要です。古いアカウントキーの環境変数 / `.env` は検証前に無視し、明示的な CLI `--api-key` 併用は拒否します。ローカル認証は引き続き必須です。

### 専用 API キーモード: GNOME Keyring

`secret-tool`（通常 `libsecret` / `libsecret-tools`）と、ロック解除済みの Secret Service セッションが必要です。次の対話プロンプトに、本物の OpenCode アカウント API キーと、**それとは別に**安全に生成したランダムなローカルクライアントキーを入力します。秘密をコマンドに付け足さないでください。

```sh
secret-tool store --label='Zen proxy upstream' application zen-free-proxy credential upstream
secret-tool store --label='Zen proxy client' application zen-free-proxy credential client
uv run --frozen zen-free-proxy --keyring --opencode-binary /absolute/path/to/real/opencode
```

`--opencode-data-home` を指定しない場合、ラベルと属性は公開情報、秘密は対話入力だけに渡します。`--keyring` または `ZEN_PROXY_USE_KEYRING=1` では、**両方の項目が必須で唯一の資格情報ソース**となり、環境変数や `.env` へフォールバックしません。欠落・空値・不正・同一キー・アクセス失敗では起動を拒否します。キーは空白のない単一行の印字可能 ASCII が必要です。

専用モードの `upstream` は子プロセスの `OPENCODE_API_KEY`、`client` は OMP のローカル認証用です。クライアントキーはプロバイダーへ転送しません。Keyring と `--api-key` / `--allowed-client-keys` の併用は、環境変数で有効化した場合も拒否します。開発用 `--reload` はモードと秘密以外の CLI 設定だけを渡し、各ワーカーが必要な項目を再取得します。

OMP では実キーや export ではなく、コマンドから取得する文字列を使います。

```yaml
apiKey: "!secret-tool lookup application zen-free-proxy credential client"
```

OMP が出力を取り込みます（タイムアウト 10 秒、失敗時の文字列へのフォールバックなし）。lookup 結果を手動で表示したり、ログインシェルに export したり、実キーを YAML・ログ・プロンプト・Git に保存しないでください。Keyring が保護するのは保存時の秘密であり、同一 UID、root、侵害されたデスクトップからの隔離ではありません。

### 開発時のみ: `.env`

```sh
cp .env.example .env
chmod 600 .env
# 起動前に、非公開で資格情報の 2 項目を編集する。
uv run --frozen zen-free-proxy --opencode-binary /absolute/path/to/real/opencode
```

専用 API キーモードでは、未追跡の `.env` に `ZEN_API_KEY` と、それとは別のランダムな `ZEN_PROXY_ALLOWED_CLIENT_KEYS` を設定します。Keyring 運用にはリポジトリの `.env` や本番用秘密ファイルは不要です。既定の手順として作ったり、Keyring の秘密を複製しないでください。データホーム未指定の環境変数モードではアカウントキーを省略できますが、ネイティブの公開アクセスは保証しません。OAuth 再利用時はアカウントキーの代わりにデータホームを指定します。ローカルクライアントキーは常に必須です。

待受先の既定は `http://127.0.0.1:8787`。全エンドポイントに `Authorization: Bearer <ローカルキー>` が必要で、CORS 許可はありません。loopback を維持してください。共有には TLS・認証・ネットワーク制限・利用者別資源ポリシーが必要で、マルチテナントゲートウェイではありません。

## ハイブリッド処理と呼び出し元ツール

管理するネイティブ OpenCode は、認証を検証した loopback Basic Auth と専用の一時 HOME/config/cache/state/cwd を使います。XDG data も通常は専用で、明示した場合だけ既存ストアを共有します。個人プロファイルや OAuth トークンはコピーしません。プロジェクト設定は無効ですが、管理者の `/etc/opencode` 設定は適用されるため信頼が必要です。終了時には管理プロセスと一時状態だけを削除し、共有ストアは削除しません。

Bun は実際の `fetch` で `https://opencode.ai/inference/openai/v1/chat/completions` に送信します。redirect、代替 transport、推論再試行、有料 fallback、エラー後の ID・キー・モデル切替はありません。ネイティブ設定、アカウントキー、OAuth ストア、ローカルクライアントキー、ワーカートークンは上流へ渡しません。専用 seed とハッシュ化された client scope から安定した ID を生成します。Python/Bun 間は認証付き Unix socket、専用設定は 0700 ディレクトリ内の 0600 ファイルです。OS サンドボックスではありません。

全履歴と実際の呼び出し元関数 schema/説明を送信します。固定 **2.2.5** の preamble と 6 個の native ツール定義は framing であり、ワーカーは実行しません。`read` などの予約名、terminal 系の名前、`omp_caller_` 名前空間は決定的に alias 化し、応答では元の名前に戻します。履歴（現在は未宣言の関数も含む）と名前指定 choice にも同じ変換を使います。未提供 native/gate の呼び出しは明示エラーであり、黙って削除したり架空の結果を返しません。実行するのは OMP など呼び出し元だけです。

native chat 子セッション、MCP callback、保留会話ストア、`AGENTS.md` は使いません。空でない reasoning、引数、call ID を保持し、履歴の空 `reasoning_content` だけを省略します。取消は実際の送信を中止し、専用リソースを片付けます。framing と User-Agent は一緒に更新すべき固定版で、将来の SDK 互換性保証ではありません。`THIRD_PARTY_NOTICES` とプロバイダーの保存・学習方針を確認してください。

## API と許可ポリシー

| パス | 用途 |
| --- | --- |
| `GET /` | サービス情報・許可モデル |
| `GET /healthz` | ネイティブの可用性とバージョン（停止時 503） |
| `GET /v1/models`、`GET /v1/models/{id}` | 許可されたネイティブモデル |
| `POST /v1/chat/completions` | 通常チャット・ツール・ストリーム |
| `POST /v1/responses` | 対応する Chat Completions 系モデルへの**ローカル変換** |
| `POST /v1/systemone` | Jev 型付き判断（assistant テキストではない） |

Responses は対応する Chat Completions モデルへのローカル変換であり、**ネイティブ Responses バックエンドではありません**。ネイティブ Responses API への転送や、Responses 専用モデルの有効化はしません。全履歴を送ってください。保存済み response ID / conversation、background、`store:true`、自動切り詰め、暗号化 reasoning、未対応フィールドなどは 400 です。チャットは `n:1` のみ。画像は画像入力対応モデルに対する inline base64 PNG/JPEG/WEBP/GIF（detail は auto）のみで、リモート URL は取得しません。他のメディアや画像ツール結果は非対応です。

`store:false`、関数 choice（auto/none/required/宣言済み名前）、sampling/token 制御、JSON Schema を境界で検証し、未対応制御は黙って破棄せず 400 にします。required/名前指定の実際の充足も検証します。`strict` を含む引数・JSON 出力検証はローカルで、外部 schema 参照は禁止です。プロバイダー側の制約生成・保存方針は保証しません。

価格の唯一の許可ソースは**ネイティブカタログ**です。enabled な `providerID: opencode` の chat/decision で、**全 tier** の input/output/cache.read/cache.write が明示的に 0 の場合のみ許可します。不明価格、新しい課金次元、重複 ID、正の価格は拒否します。必要な更新前に古い権限を撤回し、失敗時も閉じたままです。名前の `-free` や外部価格例外には依存しません。

カタログへの表示と送信プロトコルへの対応は別です。通常チャットの両エンドポイントは、ネイティブ package が厳密に `@opencode/ai/providers/openai-compatible` の場合だけ対応します。Responses 専用・不明・未特定の API 系統は、無料・有効として表示されていても、**Bun 起動や chat 送信の前に 400** で拒否します。カタログとメタデータは隠さず、価格例外や黙ったプロトコル置換もしません。Jev のネイティブ型付きルートは独立のままです。

ゼロ価格メタデータは**課金・アクセスの保証ではありません**。ネイティブ API キー/OAuth はカタログ/Jev だけに使い、匿名 Bun chat はアカウントの利用資格を継承しません。支出上限はプロバイダー側で管理してください。401/429 だけで無料枠全体の消尽や有料プランでの解決とは判断しません。

OpenCode の[モデルドキュメント](https://opencode.ai/v2/docs/console/models/)では無料チャットを OpenCode 内に限定しています。**このエミュレーションは非公式・未対応であり、上流ポリシーに反する可能性や予告なく動かなくなるリスクがあります。** SDK 起動は利用許可を意味しません。Jev は別の typed SystemOne API として確認してください。[公式トラッカー](https://github.com/anomalyco/opencode/issues/59387)も参照してください。

### 範囲を限定した hosted 検証 — 2026-11-06

事前に独立ケースとして指定した 8 モデルで、**実 chat HTTP 200 が 2 回、実 OMP Eval 実行が 1 回、対応する caller tool result と最終 marker**を確認しました。Jev 呼び出し、自動再試行、fallback はなく、管理プロセスと一時状態の cleanup も成功しました。合成プロバイダー出力ではなく、統合版の hosted 結果です。

| モデル | 保管する検証 artifact |
| --- | --- |
| `big-pickle` | `free-model-matrix-20261106/case-1.json` |
| `nemotron-3.5-super-vl-free` | `free-model-matrix-20261106/case-7.json` |
| `beam-free` | `free-model-subset-v2-20261106/case-0.json` |
| `deepseek-v4.1-flash-free` | `free-model-subset-v2-20261106/case-1.json` |
| `glm-5.3-flash-free` | `free-model-sse-fixed-20261106/case-1.json` |
| `nemotron-3.5-lightning-free` | `free-model-sse-fixed-20261106/case-3.json` |
| `flint-40b-free` | `free-model-sse-final-20261106/case-0.json` |
| `mimo-v2.6-flash-free` | `free-model-sse-final-20261106/case-1.json` |

これらはメンテナー専用の `~/.local/state/zen-native-probe/` に保管し、パッケージには同梱しません。ローカルテストと制御された実 entity の replay も修正後の SSE 差異を確認しますが、hosted 結果の代用ではありません。以前の GLM 拒否や prototype は履歴上の別結果であり、ID 形式の修正が上流制限を解消したという因果関係は主張しません。将来の利用可否や全表示モデル・制御の保証ではありません。

- **caller `read` alias:** 別の統合 GLM 検証で実際の alias と chat 継続に成功した後、native Jev が 429 になりました（`integrated-format14-20261106/live-evidence.json`）。caller-read/Eval/Jev 一巡の成功ではありません。
- **最新の限定 hosted Jev 検証は引き続き利用不可です。** 同じ 7 個の公開 ID フィールドを使った最後の native typed Console キー検証は **429**、実 `Retry-After: 65821` 秒でした（`jev-console-identity-20261106/live-evidence.json`）。既定 ID や他の限定した資格情報・transport 条件でも 429 でした。利用資格・quota の原因は不明で、キーの誤り、全無料枠の消尽、有料化による解決を示すものではありません。型付き protocol/configuration の検証は現在の hosted アクセス保証ではありません。
- **Crouton:** native API 系統は Responses で、この製品は未実装です。別の source-derived な 1 fetch 検証で[公式 Responses endpoint](https://opencode.ai/v2/docs/console/api/inference/) が **403 `RegionError`: “This model is not available in your country”** を返しました（`crouton-responses-20261106/live-evidence.json`）。native 推論・ツール実行はなく cleanup も成功しました。これは現在の正しいルートでの拒否理由であり、以前の誤ったルートの 403 の原因を説明しません。製品では無料カタログ表示を保ちつつ、未対応系統として送信前に 400 で拒否します。
- **Pulse:** chat ルートで観測した 403 の原因は不明です。Crouton の地域制限と同一視したり、別プロトコルに置換したりしません。

**現在の hosted chat/Eval/Jev 結合一巡の成功はありません。** 地域/IP/アカウント/session を変える回避策、有料 fallback、不透明な native agent/task への切替は実装していません。通常の OMP profile と keyring の内容は変更していません。

不完全なストリームは成功 `[DONE]` で終わりません。最初の有意な出力前は実 HTTP 状態と有効な `Retry-After`、出力後は SSE エラー（成功終端なし）です。Bun は推論 POST を再試行しません。OMP の session retry/fallback は無効化してください。ただし **stock OMP 18.16 の HTTP transport retry は別物**で、`retry.enabled:false` / `maxRetries:0` では停止せず、独自 transport は `x-should-retry` も無視します。内部 `maxHttpAttempts` の公開 profile 設定はありません。制限付き検証では、最初の proxy 拒否応答完了後に専用 OMP プロセスを外部 controller で止める必要があります。

native Jev の `ProviderRequestError` は provider 429 を外側 HTTP 502 で包む場合があり、有効な宣言状態と `retryAfterMs` を変換します。Bun chat は実 upstream HTTP 状態/ヘッダーを保持します。公開エラーは message/type/code へ制限し、生 payload をログや応答に出さないでください。

プロキシ/Bun は推論の再試行を追加しませんが、native SDK 内部の wire retry は独立した方針であり、このプロキシでは計測していません。ローカル typed API 呼び出し 1 回を、wire の証拠なしに上流 HTTP 1 回と報告しないでください。

## OMP 設定

通常のプロファイルを上書きせず、別 HOME / `PI_CODING_AGENT_DIR` で試してください。`models.yml`:

> **設定例であり利用保証ではありません:** chat と judge の利用資格は独立です。現在の hosted Jev は 429 で、以下の judge 設定だけでは利用可能になりません。chat が動いていても judge 依存の処理は失敗し得ます。protocol/configuration の検証と現在のアクセスを区別し、有料 fallback で失敗を隠さないでください。

```yaml
providers:
  zen-chat:
    baseUrl: http://127.0.0.1:8787/v1
    api: openai-completions
    apiKey: "!secret-tool lookup application zen-free-proxy credential client"
    models:
      - id: glm-5.3-flash-free
        name: OpenCode generic chat
        reasoning: true
        compat:
          reasoningContentField: reasoning_content
          requiresReasoningContentForToolCalls: true
          allowsSyntheticReasoningContentForToolCalls: false
  zen-decisions:
    baseUrl: http://127.0.0.1:8787
    api: typesafe
    apiKey: "!secret-tool lookup application zen-free-proxy credential client"
    models:
      - id: jev-1.13-free
        name: Native Jev decisions
        kind: judge
```

`config.yml`:

```yaml
modelRoles:
  default: zen-chat/glm-5.3-flash-free
  judge: zen-decisions/jev-1.13-free
retry:
  enabled: false
  maxRetries: 0
  modelFallback: false
  fallbackChains:
    default: []
    judge: []
```

チャットの base は `/v1` 付き、typesafe は `/v1/systemone` を付けるためサーバールートを指定します。Jev を default チャットにせず、有料への fallback chain を追加しないでください。モデルは実カタログで許可されている必要があります。

OMP の judge ロールは、明示的な Eval 呼び出しだけでなく、semantic `find` や有効な自動判断にも使われます。1 回の検索で複数のプロバイダー要求が発生する場合があります。無料枠を調査するときはこの通信も考慮し、リセット待ちの間はリテラル `grep` / `glob` や LSP を使ってください。有料への fallback が不要な場合、judge の fallback chain を明示的に空にしてください。

OMP **18.14 / 18.16 は native typed protocol/configuration で検証済み**ですが、任意の Pi / OMP 設定形式や現在の hosted Jev 利用資格は保証しません。GLM 設定は元の assistant reasoning を保持し、合成プレースホルダーを禁止します。全先行履歴と元の call ID/result を再送してください。通常チャットは stateless であり native session の再開ではありません。

空の履歴 `reasoning_content` は省略し、空でない内容は保持して合成しません。

Jev の `bool` / `noul` は 0 から 1 の確率であり、JavaScript の真偽値ではありません。`score` は小数になることがあります。0 / 1 との完全一致ではなく、用途に合った閾値で判定してください。[TypeSafe の primitives](https://docs.typesafe.ai/primitives) も参照してください。

OMP 18.14 / 18.16 Eval の `judge(state, questions)` は、**フラットな `{質問ID: 型付き回答}`**を返します（assistant テキストや `answers` ラッパーではありません）。

```js
const answers = await judge(
  { operation: "read", modifiesFiles: false },
  { read_only: { type: "bool", instructions: "Is this operation read-only?" } },
);
print(answers.read_only.bool); // 型付き回答の数値フィールド
```

OMP の `bool` は System One wire の `noul` に変換されます。`choice` / `score` も対応し、ブリッジはネイティブの `predicate` / `choice` / `score` 判断へ変換します。

## 制限と検証

既定は期限 600 秒、要求 8 MiB、応答 32 MiB、同時 4 件です。アクティブ要求上限は 503。native 保留チャット枠や idle 会話期限はありません。`ZEN_PROXY_CATALOG_TTL=0` は初回カタログをキャッシュし、live 価格保証ではありません。Bun は `ZEN_PROXY_BUN_BINARY` / `--bun-binary` で指定します。全設定は [Settings](README.md#settings) を参照してください。

```sh
uv run --frozen pytest -q
uv run --frozen ruff check src tests scripts
uv run --frozen ruff format --check src tests scripts
```

実コンパイル済み OMP＋Bun generic chat＋OpenCode native Jev を、上流**だけ**制御 fixture にして検証します。Linux user/network namespace と `PATH` 上の `unshare` / `sh` / `ip`、`.venv/bin/python` が必要です。3 個とも実インストール済みバイナリを指定します。

```sh
OMP_BIN=/absolute/path/to/real/omp \
OPENCODE_BIN=/absolute/path/to/real/opencode \
BUN_BIN=/absolute/path/to/real/bun \
unshare --user --map-root-user --net \
  sh -c 'ip link set lo up && exec .venv/bin/python scripts/smoke_omp.py'
```

インターフェースは `lo` のみ。一時 HOME/XDG/agent/cwd を使い、個人資格情報・拡張・skills・context は読みません。実際の OMP `read` と `eval` だけを有効にし、synthetic provider が caller-read alias と Eval を要求します。実 OMP が synthetic ファイルを読み、native Jev の小数 bool/noul・choice・score を検証します。chat POST 2 回＋System One POST 1 回、実 tool result 2 個、元の reasoning、完全な最終 marker 行 `OMP_PROXY_SMOKE_OK`（余分な説明の完全一致ではない）を要求します。別の隔離 run では upstream が実 HTTP 429 を返し、ASGI send wrapper で **proxy の公開 HTTP 429 応答完了**を観測してから、専用 controller が所有する OMP process group だけを backoff 再試行前に終了します。厳密に provider POST/429 が 1 回、完了した proxy 429 が 1 回、controller 取消、追加要求・judge・ツール・成功 marker がないことと cleanup を検証します。これは**外部 controller による最初の拒否での停止**であり、stock OMP 自身が HTTP 再試行しないという証明ではありません。意図的な取消後の CLI 最終 error/terminal は要求せず、架空の header/Retry-After も使いません。**fake provider の選択は実モデル推論の証拠ではなく、live 資格・無料枠の検証でもありません。** namespace が使えない場合は同等の loopback-only コンテナを使い、隔離確認を無効にしないでください。

## フォークの変更

通常チャットを最小の匿名 Bun transport と固定 native framing、決定的な caller-tool alias へ完全移行し、旧 native MCP chat を削除しました。native ゼロ価格カタログと typed Jev、ローカル認証、期限/サイズ/同時実行制限、厳密な error/terminal と cancellation を維持します。public proxy UI/admin/autoprobe や通常の profile/keyring 変更はありません。

このフォークは PyPI 未公開です。明示的なリリース判断なしに upstream のパッケージ名で公開したり、その Trusted Publishing 設定を再利用しないでください。
