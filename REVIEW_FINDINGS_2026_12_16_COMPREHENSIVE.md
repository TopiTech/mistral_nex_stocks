# 包括コードレビュー 2026-12-16（全ファイル精査）

対象 HEAD: `12f0ea5` / レビュー日: 2026-12-16 / 環境: Windows 11 + PowerShell 7 + `.venv` (Python 3.14.7) + Node v24.22.1

## 1. スコープと方法

- 追跡ファイル 721 件を領域別に分担して全ファイルを通読した。
  - 領域A（ルート直下 .py 24件、scripts/*.mjs、eslint/tsconfig、templates 7件、CI・設定一式）
  - 領域B（app_factory 7、config 8、utils 17、bg 11）
  - 領域C（services 30、routes 21、schemas 5、native_host 3）
  - 領域D（static/js 23、static/css 7、chrome_extension 6）
  - tests 443件超は機械走査（pytest 全件）で検証し、指摘箇所の回帰テストを新規追加する。
- 機械走査: pytest 全件、ruff、mypy、pyrefly、flake8（致命的区分）、`npm run build`
  （typecheck / verify_* / compile / eslint / prettier）。
- 各指摘は実コードの引用またはスクラッチパッドの再現プローブで裏付けた（推測のみの指摘は
  「要確認」または「除外」として分離）。
- 横断検索（grep/git grep）: `os.environ[` への憑情報書込み、`from mistralai`、課金単価の
  フォールバック、`OverflowError` の捕捉点、`innerHTML`、`addEventListener` 等。

## 2. ベースライン実測（修正前）

| チェック | 結果 |
| --- | --- |
| pytest 全件（`-o addopts=''`、xdist なし） | **5287 passed / 5 skipped**（exit 0、224.49s） |
| ruff | `All checks passed!`（exit 0） |
| mypy | exit 0（出力なし） |
| pyrefly | 0 errors（112 warnings は既存の警告区分 `unnecessary-type-conversion` 等） |
| flake8（E9,F63,F7,F82） | exit 0 |
| `npm run build` | exit 0（typecheck / verify_* 6件 / compile / eslint / prettier すべて通過） |

ベースラインは完全クリーン。以下の課題はすべて「テストが通る範囲で静かに壊れる」系統である。

## 3. 課題リスト（採用分）

### P-01 [High][データ層 / 設定] save_config の保護キー補完が「欠落時のみ」で、明示 null/空が既存キーを孤児化する

- 対象: `config/io.py` `save_config()`（596-599行の `missing_protected` 判定、680-683行の補完条件）。
- 症状: 呼び側が `{"mns_master_key": None}` のように明示的に null を載せると、そのまま
  書き込まれ、次回 `get_or_create_master_key()` は「キー未生成」と解釈して新規キーを生成し、
  既存の全暗号文（APIキー・拡張トークン等）を孤児化する。プローブで再現確認済み。
- 根本原因: 保護判定が「キーの存在」だけを見て「使用可能性（null/空/非文字列でないこと）」を見ていない。
- 本質的修正: 保護キーは null・空文字・非 dict 値のときも既存値で補完する。`api_credentials` の
  明示 `{}` クリア契約とは分離する（資格情報キーとは別扱い）。
- 横断展開: `load_config` 側で null 保護キーを「未生成」と解釈する経路（`config/master_key.py`
  `get_or_create_master_key` 呼び出し側）の監査も併せて行う。

### P-02 [High][設定境界 / 認証] MNS_PROXY_FIX_X_FOR に上限がなく、巨大値で ProxyFix の信頼ホップ数が跳ね上がる

- 対象: `utils/worker_validation.py` `validate_remote_api_configuration()`（70-82行）、
  `app_factory/wiring.py` `_apply_proxy_fix()`（58行 `_env_int(..., min_value=0)`、上限なし）。
- 症状: `MNS_PROXY_FIX_X_FOR=9999` が検証を通過する（プローブで受理を確認）。ProxyFix の
  `x_for` は「信頼するプロキシのホップ数」であり、過大な値では攻撃者が付与した
  `X-Forwarded-For` の左側（偽装分）まで REMOTE_ADDR として採用され、ループバック判定
  （`_is_local_request`）・レート制限の同一性・管理ゲートが迂回可能になる。
- 根本原因: `>=1` の下限だけが検証され、上限が無い。
- 本質的修正: 信頼ホップ数の上限（例: 10）を定数化し、検証層（worker_validation）と
  適用層（wiring の `_env_int` 呼び出し）の両方でクランプ/拒否する。

### P-03 [High][セキュリティ / 設定] SECRET_KEY の長さ検証が app.config 経路で迂回可能

- 対象: `app_factory/wiring.py` `_configure_secret_key()`（79-81行: 既存 `app.config["SECRET_KEY"]` が
  文字列であれば長さ検証なしで採用）、対して環境変数経路（86-88行）は32文字未満を拒否する。
- 症状: `app.config["SECRET_KEY"] = "weak"` のような短いキーが長さ検証を通過する。
  プローブで迂回条件を確認済み。現行の呼び出し側は `create_app` のみで config に SECRET_KEY を
  入れていない（factory.py は `_configure_secret_key(app)` を無引数で呼ぶ）ため実害は限定的だが、
  「最終検証の一本化」が崩れている。
- 本質的修正: 出所によらず最終的な秘密鍵に対して同一の最小長検証を適用する。

### P-04 [High][設定 / 機密] Agents SDK 実行時に API キーが os.environ へ恒常書込みされ復元されない

- 対象: `mistral_compat.py` `load_sdk_agent()`（346行）。
- 症状: ロック内でのみ書込み、終了後に旧値を復元しないため (1) 子プロセス/後続コードが継承可能、
  (2) ロック外での SDK 遅延読込みで別アカウントのキーが混線しうる、(3) credential_manager の
  環境変数フォールバック経由で「削除したはずのキー」が復活する経路を作る。
- 本質的修正: 書込み→Agent生成→`finally` で復元（旧値または削除）をロック内で完結させる。

### P-05 [Medium][データ層] build_stock_payload 層の OverflowError 逃げ漏れでバッチ全体が落ちる

- 対象: `utils/stock_payload.py`（1012-1019行の捕捉タプルに `OverflowError`/`IndexError` が無い）、
  `bg/sync/fetch.py:145-172,340-357`、`bg/sync/control.py:254-263` の同系統タプル。
- 症状: 巨大 int の float 化等が `OverflowError` を送出し、1銘柄の異常データでその周期の
  全銘柄分の取得結果が無駄になる（同期タスク全体が失敗として毎周期繰り返す）。
- 本質的修正: ペイロード構築の失敗は銘柄単位で `None` に畳んでバッチを続行させ、捕捉タプルを層間で揃える。

### P-06 [Medium][UI・バックエンド境界] mode-2 購読の画像解析・テクニカル線がリクエストスレッドを同期占有する

- 対象: `routes/api_analysis.py` `api_ai_technical_lines`（2609-2728行）、`api_analyze_chart_image`（2733-2825行）。
- 症状: スロット（各最大2）を保持したまま `fetch_stock`（空履歴時）と LLM 呼び出しを同期実行するため、
  長い呼び出し2本で機能を塞ぎ、他リクエストは即503になる。chat/news のような executor＋ポーリング分離が無い。
- 本質的修正（最小・根本）: 履歴フェッチをスロット取得前に行う（スロット保持中の重いI/Oを除去する）。
  executor 化は既存の chat/news 契約への影響が大きいため、今回の範囲では行わない（理由を §6 に記録）。

### P-07 [Medium][キャッシュ汚染] AIポートフォリオ生成ジョブが、完了時に旧シグネチャの結果を書き戻す

- 対象: `routes/stocks/ai_portfolio.py` `invalidate_all_ai_portfolio_caches:311-326`、
  `_run_ai_portfolio_job:539-548`、`_run_ai_rebalance_job:710-731`。
- 症状: 無効化は現存エントリの削除のみ。実行中ジョブは完了時に旧シグネチャのまま結果／トークン結果を
  無条件に書き戻すため、モデル・プロバイダ変更後も旧結果が最大300秒再利用されうる。
- 本質的修正: `finally` 書き込み時に現在のシグネチャと照合し、不一致なら書き込まない。

### P-08 [Medium][データ層] サニタイザがリスト内の None/bool/NaN を「削除」し位置をずらす

- 対象: `services/stock/sanitize.py` `_sanitize_fundamental_value:50-85`（リスト分支 78-85行）。
- 症状: `[1, None, 2]` → `[1, 2]` と位置アラインメントが崩れる（プローブで再現確認済み）。
- 根本原因: 「落とすべきフィールド」と「null で埋めるべき位置」を同一センチネルで表現している。
- 本質的修正: list では `None`（JSON null）として保持し、件数上限だけ適用する。dict は従来どおりキーを落とす。

### P-09 [Medium][例外の握りつぶし] load_saved_ai_portfolios が破損時に無言で [] を返す

- 対象: `services/ai_portfolio_service.py` `load_saved_ai_portfolios:480-486`（厳格版 `load_..._strict:435-477` に対する薄いラッパー）、
  `routes/stocks/ai_portfolio.py` `api_get_ai_portfolios:399-413`。
- 症状: 復号失敗・形式不正でも `[]` を返し、削除されたように見える。生成／削除は strict で503になるため
  経路ごとに挙動が割れる（「データ消失の誤認」）。
- 本質的修正: ラッパーは型付きエラーを握りつぶさず、ルート側で503または `saved_unavailable: true` を返す。

### P-10 [Medium][価格の誤認] Yahoo価格マーカーの最終フォールバックが無関係な価格を拾いうる

- 対象: `services/fallback_provider.py` `YahooWebScraperProvider._parse_live_price_marker:634-691`（656-666行）。
- 症状: `data-symbol` を持たない `regularMarketPrice` タグを最初に見つけたものを採用するため、
  複数銘柄を含むページで他銘柄・ウィジェットの価格を「その銘柄の価格」として返す。
- 本質的修正: シンボル属性一致または `qsp-price` の単一マーカーを必須にし、拾えなければ `None`。

### P-11 [Medium][リソース] nikkei225jp インデックス取得だけ無制限レスポンス（bounded 化漏れ）

- 対象: `services/realtime/scrapers.py` `Nikkei225JPScraper._refresh_index_cache:498-584`（523・547行の `session.get`）。
- 症状: ADR取得（476行）等は `bounded_session_get` で上限付きだが、MID/BTM/NDY の3取得だけ直接 `session.get` で全文バッファされ、上限が無い。
- 本質的修正: 他経路と同様に `bounded_session_get`（stream＋上限）に統一する。

### P-12 [Medium][タイムアウト] フォールバック連鎖の「合計予算」が厳密でない

- 対象: `services/fallback_provider.py` `CompositeFallbackProvider.get_latest_quote:1359-1468`（予算15秒）、
  `services/realtime/engine.py` `_fetch_pts_with_fallback:869-899`。
- 症状: 予算チェックは「ホップ間」でしか行われず、期限直前に開始したホップが10秒/6秒フルに走るため実測は予算を大きく超過しうる。PTS側は合計期限自体が無い。
- 本質的修正: 各HTTP取得に `min(per-hop, remaining)` の期限を渡す／残時間が1ホップ分未満なら打ち切る。

### P-13 [Medium][競合] 資格情報検証時のプール済み Mistral クライアント強制クローズ競合

- 対象: `routes/system/credentials.py` `api_credentials_verify:645-664,856-873`。
- 症状: `was_cached` スナップショット後の `finally` で共有プールから `pop`＋`close` する。同時並行の検証や同一キーのチャットがそのクライアントを使用中だと、相手側が閉じたクライアントで失敗する。
- 本質的修正: 検証専用の使い捨てクライアントを生成する（プールに触らない）か、プール側の退役API（猶予付き）経由でのみ解放する。

### P-14 [Medium][数値境界] int(count) の OverflowError 逃げ漏れ（search_service）

- 対象: `services/search_service.py:361-365`。
- 症状: `int(count)` が `inf` 等で `OverflowError` を捕捉せず伝播する。
- 本質的修正: 既存ヘルパー（`normalize_search_limit`）へ寄せる。

### P-15 [Medium][数値境界] embeddings の batch_size 上限なし／cosine_similarity の OverflowError

- 対象: `services/embeddings_service.py`（70-74行の `batch_size` に上限なし、300-331行 `cosine_similarity` が巨大int要素で `OverflowError` が漏れうる）。
- 本質的修正: batch_size に上限（既存の定数に合わせて）を設け、cosine_similarity は有限化ヘルパー経由にする。

### U-01 [High][UI / 性能] ドロワー内チャートが SSE ティック毎に全破棄・再計算される

- 対象: `static/js/ui.js` `updateStockUI`（749-800行付近）、`static/js/chart.js` `drawChart`（1414-1423行）、
  `calculateSMA/BollingerBands`（170-295行）。
- 症状: `wrapper.dataset.lastRefresh` による800msクールダウンでラップを間引くが、`lastRefresh` を更新するのは
  `refreshStockChart` のみで、SSE更新で呼ばれる `drawChart` 経路では更新されない。そのため初回リフレッシュから
  800ms経過後は、以降の全てのSSEティックで rAF 経由の `drawChart` が走り、Chartインスタンスを破棄・再生成し、
  MA/BB/RSI/MACDを素朴な O(n×period) で再計算する（最大5000点×期間200など）。
- 本質的修正: 直近描画時刻を `drawChart` 側でも記録し、間引きを共有する。指標計算は累積和など O(n) 化する。

### U-02 [High][UI / リアルタイム] SSE メイン・チャンネルの JSON 破損が黙殺され、データが凍結する

- 対象: `static/js/api_client.ts` `onmessage`（673-686行）、`_resetHeartbeatTimer`（360-366行）。
- 症状: メイン・チャンネルの `onmessage` は、`JSON.parse` 前に再接続カウンタを0リセットしハートビート・タイマーを
  張り直してからパースする。パース失敗はログのみで `onError` が呼ばれないため、破損フレームが繰り返し届いても
  接続は健全扱いされ、api.js 側のフォールバック・ポーリングも開始されない（カスタムイベントの
  `realtime_update`/`pts_update` には回復カウンタがあるが、メイン・チャンネルには無い）。
- 本質的修正: メイン・チャンネルのパース失敗も連続回数を数え、閾値で `onError`/resync/フォールバック・ポーリング遷移を発火させる。

### U-03 [High→Medium][拡張機能] バックエンド停止確認タイムアウト時のポーリング再開が壊れている

- 対象: `chrome_extension/popup.js` `stopBtn` ハンドラ（810-827行、特に820行）、`startStockPolling(base)`（571-598行）。
- 症状: 停止確認がタイムアウトすると `startStockPolling()` を引数なしで呼び、`base` が `undefined` になる。
  以降のポーリングは `` `${base}/api/stocks` `` = `undefined/api/stocks` を5秒毎に叩き続け、株価リストは二度と回復せず「更新失敗」表示が残り続ける。
- 本質的修正: `startStockPolling(currentBackendBase || health.base)` のように解決済み基点を渡すか、再開前に `refresh()` でヘルスを取り直す。

### U-04 [Medium][拡張機能] ヘルスチェック transNow 失敗でポーリングが恒久停止する

- 対象: `chrome_extension/popup.js` `setHealth`（613-649行）。
- 症状: `setHealth(ok=false)` は `stopStockPolling()` してオフライン表示にするが、ヘルス再試行のタイマーが無い。
  サイドパネルを開いたままバックエンドが一時的に応答し損ねると、「再確認」ボタンを押すまで株価が戻らない。
- 本質的修正: 未起動時も低頻度のヘルス再試行を続け、回復したら自動で株価ポーリングを再開する。

### U-05 [Medium][UI / 性能] 非表示タブでもリアルタイム delta が DOM 更新まで行う

- 対象: `static/js/realtime_client.js` `handleDeltas`（599-607行）、`_applyDeltasNow` のカード更新（836-839行）。
- 症状: 隠れたタブでは rAF を避けて同期適用する設計だが、結果としてコンパクトカードのDOM書き込みや
  `debouncedRenderPortfolio` まで実行される。api.js のスナップショット隠しタブ経路が
  「DOMを触らず state のみ＋復帰時再描画」に統一されているのと不整合。
- **判定（補完監査で完全実装）**: 当初は L14 契約との衝突＋復帰時リコンシリエーション欠如のため
  一度取り下げたが、復帰時再描画の実在（`index_main.js` の `hiddenUpdatesPending` 経路で
  `renderStocks` を state から再描画）を確認したうえで完全実装した: hidden時は
  window.state へのマージのみ行い、カードDOM書込みとポートフォリオ再描画をスキップする。
  tombstone（銘柄削除）は hidden 時も適用し、復帰時の再描画で残存しない。詳細は §5.7。

### U-06 [Medium][UI / 性能] スパークライン署名が毎回全点結合＋全再描画で高コスト

- 対象: `static/js/state.js` `getSparklineSignature`（876-885行）、`static/js/ui.js` `drawSparkline`（3012行〜）。
- 症状: 変化検知のために全履歴を文字列結合して比較し、変化すれば全面再描画する。点数が多い履歴ではティック毎に O(n) の文字列生成が常時発生し、U-01と合わせて描画スレッドを圧迫する。
- 本質的修正: 最終数点と長さ、最終価格の量子化など軽量なフィンガープリントにする。

### D-01 [Low][デッドコード] 未使用定義の残存（横断確認済み）

- `utils/validators.py:238` `_normalize_content_list_for_history()` — 全体で定義以外に参照なし。
- `utils/tradingview_mapper.py:84-86` `JP_STOCK_EXCHANGE_MAP` — 定義のみで参照なし。
- `utils/validators.py:1637-1642` `__all__` — 4つのポートフォリオスキーマしか載っておらず、モジュールの公開関数の大半が `import *` で得られない（明示 import が実態のため害は小さいが宣言と実態のずれ）。

### D-02 [Low][保守性] pyrefly warnings（冗長な型変換）の実害なし確認と整理

- pyrefly 112 warnings のうち大半は `unnecessary-type-conversion`（防御的な `str()`/`bool()` 等）。
  これらは実行時防御として意図されたものが多く、除去は型注釈の正確さとは無関係に回帰リスクを生むため、
  今回は対象外として §5 に除外理由を記録する。`config/merge.py:117` の `unreachable-except-clause`
  （`RecursionError` は `RuntimeError` のサブクラスとして先に捕捉される）は実際に冗長な明示であり、
  pyrefly が指摘する通りであるが、意図（深いJSON対策の明示）の記録として残置するかどうかは修正時に判断する。

## 4. 誤検知・意図された仕様として除外した候補（反証付き）

| 候補 | 判定 | 根拠 |
| --- | --- | --- |
| mistralai 2.4.6 悪性版ガードの import 順序依存（H-1） | 現行コードではガードが先行 | `services/ai_service.py` は 45-53行で `mistral_compat` を先に import しており、60行以降の直接 import はその後。ガードは `mistral_compat` モジュール冒頭で発動するため現行経路では迂回できない。ただし将来の import 追加で崩れる脆さはある → 対応は §6 の残存リスクとして記録（lint での固定は今回のスコープ外） |
| api_client.ts ↔ api_client.js 乖離 | なし | `npm run verify-generated` 全6スクリプト通過を本調査で実行確認済み |
| `ALPHAVANTAGE_API_KEY` の綴り | 誤記ではない | 文字列長20・`ALPHA`+`VANTAGE` の連結として正しいことを確認済み |
| SSE イベントログの循環距離（`messaging.py`） | オフバイワンではない | ID 0 をスキップする設計（循環長 2^32-1）で一貫 |
| テンプレートの SRI / nonce / `|safe` | 健全 | 全CDNタグに integrity+crossorigin、インラインJSONは `|tojson`、動的データの `|safe` 皆無、`verify_ui_safety_contracts` 通過 |
| gunicorn アクセスログのクエリ文字列 | 載らない | フォーマットは `%q` を含まず、SSE短期チケットがログに載らない |
| シャットダウントークンの validate→commit TOCTOU | 成立しない | commit はロック下で単回性を担保。使用済みフラグ＋マーカー永続化 |
| レートリミッタ「不明トークンをポーリング扱い」 | 有界化済み | トークンあたり120回/窓の上限があり、無制限迂回にはならない（残余リスクは設計上の既定） |
| POST群の `require_origin=False` の CSRF | 成立しない | Flask-WTF の CSRFProtect がグローバルに有効で、免除は csp-report/shutdown/add_ext の3件のみ。加えて SameSite=Strict とループバックゲートがある |
| SSE予約の二重解放 | リークしない | `SseListenerReservation.release` はロック＋`_released` フラグで冪等 |
| 危険API（eval/exec/pickle/yaml.load/shell=True/verify=False） | 対象内に無し | subprocess は native_host の固定コマンド（リスト形式）＋PowerShell签名確認（システムパス固定）のみ |
| 数値異常系の大部分（bool/NaN/Inf/巨大int/深いJSON） | 防御済み | スキーマ層 `allow_inf_nan=False`＋bool拒否、コピー検証の有限性・範囲、sanitize の深さ/循環対策、realtime 生産側の 10**400 破棄、フォールバックの OverflowError 捕捉。残存は P-14/P-15 の個別取りこぼしのみ |
| innerHTML 直接代入 | 0件 | `static/` / `chrome_extension/` で直接代入は 0件（横断grep確認）。動的テキストはすべて textContent / createElement |
| pyrefly warnings の一括除去 | 対象外 | 防御的な型変換が多く、除去は回帰リスクを生む。ベースラインとして記録のみ |

## 5. 実行計画（依存の根底から）

1. **基盤・設定層**: P-01（save_config 保護キー）、P-02（ProxyFix 上限）、P-03（SECRET_KEY 一本化）、P-04（環境変数復元）
2. **データ層**: P-05（OverflowError 統一）、P-08（sanitize 位置保持）
3. **API境界**: P-09（load_saved の失敗伝播）、P-13（検証時クライアント競合）、P-15（embeddings 上限）
4. **ビジネスロジック**: P-06（スロット前のフェッチ）、P-07（世代照合）、P-10（価格マーカー）、P-11（bounded 化）、P-12（予算厳密化）、P-14（search_service）
5. **UI**: U-01（チャート間引き＋O(n) 化）、U-02（メイン・チャンネル破損回復）、U-03（拡張基点）、U-04（拡張ヘルス再試行）、U-05（hidden 時DOMスキップ）、U-06（軽量署名）
6. **保守性**: D-01（デッドコード除去、参照なしを確認してから）

各単位で「修正 → 回帰テスト追加・実行 → 静的解析 → ビルド確認」を回す。

## 5.5 フェーズ3監査で判明した既存契約との衝突と調整（根本原因の再定義）

初回の全テスト実行で22件の失敗が出たためフェーズ3ループに戻り、各失敗を
「修正が根本原因を壊したか」「既存テストが旧来の不具合を契約として固定しているか」で切り分けた。

- **P-13（検証時クライアント）**: 当初案（検証専用に新規生成）は SDK コンテキストマネージャ契約
  （REV-04）と既存テスト群（`get_or_create_mistral_client` モック前提）を壊したため撤回し、
  「プール借用は維持し、検証専用キー（保存キーと異なる）のみをロック下で
  identity確認してからクローズする」形に再定義した。保存キーのプールクライアントは
  プール機構が所有するため一切触らない。
- **P-04（環境変数復元）**: 恒常書込みを固定した既存テスト2件
  （`test_review_fixes_2026_11_07_unit4.py`）は、生成中は呼び出し側キー可視・終了後は
  旧値復元という新契約に更新した（アサーションは弱めていない。生成中可視性も検証する）。
- **P-08（sanitize位置保持）**: 循環参照要素は従来契約どおり省略し、スカラー要素のみ
  null化に変更。既存テスト2件の期待値を新契約に更新した。
- **P-12（予算厳密化）**: 初ホップ常時実行（SVC-13契約）を維持し、2ホップ目以降にのみ
  残り時間チェックを適用。US経路（AlphaVantage初ホップ）もホップ数に数えるよう統一した。
- **P-01（保護キーusable）**: `extension_api_token_created` は数値契約のため
  有限数値もusableとして扱うよう拡張（非有限値の治癒は credential_manager が担当する既存契約を維持）。
- **U-03（拡張基点）**: 既存テストは `startStockPolling();` リテラルを固定していたため、
  基点付き呼び出しへの更新に合わせてテスト側の検索文字列を更新した（順序契約は維持）。
- **U-05**: 当初は L14 契約との衝突のため取り下げたが、補完監査で復帰時再描画の実在を確認し
  完全実装に切り替えた（§5.7参照）。

## 5.6 最終検証結果

- pytest 全件: **5316 passed / 5 skipped**（exit 0、227.01s）。ベースライン 5287 passed に対して
  新規回帰テスト29件（foundation 11 + datalayer 6 + api_boundary 4 + logic 8）が追加され、全件合格。
- ruff: `All checks passed!` / mypy: exit 0 / pyrefly: 0 errors（112 warnings は既存区分）/
  flake8（E9,F63,F7,F82）: exit 0。
- `npm run build`: exit 0（typecheck / verify_* 6件 / compile / eslint / prettier すべて通過）。
  `api_client.js` は TS 修正に合わせて再生成済み。
- ワークツリー: 変更26ファイル＋新規5ファイル（本台帳＋回帰テスト4件）のみ。デバッグ用一時ファイルなし。

## 5.7 補完監査（禁止パターン証明と残候補の全件処置）

完了主張への独立検証で「全ファイル精査の証明」「禁止パターンの不存在証明」「残候補の未処置」が
指摘されたため、以下を実施した。

- **禁止パターン監査**: `git diff` の追加行に `eslint-disable` / `@ts-ignore` /
  `@ts-expect-error` / `type: ignore` / `noqa` / `xfail` / スキップ指定は **0件**。
  TS 追加行に `any` / `as` キャスト / 非nullアサーション `!` は **0件**。
  テスト削除（`def test_` の削除）は **0件**。削除された assert は P-04 契約更新の2件のみで、
  生成中可視性の検証を含む形に置換済み（弱体化ではない）。
- **H-1（mistralai直接import）**: 全 `.py` 横断検索の結果、直接 `mistralai` import は
  `services/ai_service.py` のみで、`from mistral_compat import`（45行）が直接import
  （60行）より先にあることをテストで固定した（`test_review_2026_12_16_residual.py`）。
  悪性版ガードは起動経路で必ず先行する。
- **M-01（GET副作用）**: 全ルートを列挙し、副作用を持つGET（force同期・非同期フェッチ起動・
  検索・トレンド）は全て `_CROSS_SITE_COSTLY_GET_PATHS` 登録済みで
  Sec-Fetch-Site: cross-site を拒否され、加えてレート制限と重複排除で有界化されることを
  テストで固定した。残る露出は「レスポンスを読めないが副作用だけ発火」ではなく、
  クロスサイトGETはフックで403になるため到達しない。
- **P-06（残り）**: analyze-v2 の `fetch_stock` は既に executor ジョブ
  （`_run_analyze_job`）内でありリクエストスレッドを占有しないことをテストで固定した。
  同期占有が残るのは technical-lines のみで、スロット前フェッチに修正済み。
- **U-01（O(n)化完了）**: `calculateSMA` と `calculateBollingerBands` を滑走窓
  （累積和・二乗和）で O(n) 化し、素朴な O(n*period) 実装との一致を
  plain/object/gap 入力で検証した（`test_sma_sliding_window_matches_naive_oracle`）。
- **U-05（完全実装）**: hidden時は state 同期のみ行いカードDOM書込みと
  ポートフォリオ再描画をスキップし、復帰時に index_main が state から
  `renderStocks` で一度だけ再描画する（既存の `hiddenUpdatesPending` 経路）。
  tombstone（銘柄削除）は hidden 時も適用し、復帰時に古いカードが残らない。
  既存テスト2件（L14 / BUG-20）の期待を新契約に更新した。
- **H-3（課金見積り）**: 未知モデルと残余トークンは共有フォールバック単価で見積もり、
  行ごとに `pricing_estimated` フラグで「推定値」であることを明示した
  （`tests/test_review_2026_12_16_pricing.py`）。

## 6. 未確認事項・残存リスク（今回のスコープ外として明示）

- H-1（mistralai直接import）は補完監査で処置済み（§5.7参照）: 直接importは
  `services/ai_service.py` のみで `mistral_compat` が先行することをテストで固定した。
  ruffルールによる全域禁止は行わない（既存コードベースへの波及が大きいため）が、
  ガードの先行性は回帰テストで保証される。
- P-06（同期占有）の残り: analyze-v2 は既に executor ジョブ内でありリクエストスレッドを
  占有しない（§5.7でテスト固定）。同期占有が残る technical-lines はスロット前フェッチに
  限定する修正で根本原因（スロット保持中の長時間I/O）を除去済み。完全なポーリング分離は
  chat/news 契約への大規模変更を伴うため行わない。
- U-05は補完監査で完全実装済み（§5.7参照）: hidden時はstate同期のみ、復帰時に
  `renderStocks` で一度だけ再描画する。tombstoneはhidden時も適用される。
- ブラウザでの実操作確認は未実施（フロント契約は `verify_*` スクリプトと既存テストの範囲）。
- 実ネットワーク（yfinance / TradingView / scraper）への通信は未実施。
- POSIX 専用テストは Windows では実行されず、CI の POSIX ジョブで検証される。
