# 残余コードレビュー 2026-12-17（全件レビュー後の横断監査・回帰修正）

対象 HEAD: `66df1b9` / レビュー日: 2026-12-17 / 環境: Windows 11 + Git Bash + `.venv` (Python 3.14.7) + Node (npm build)

## 1. スコープと方法

- 2026-12-16 の全追跡ファイル精査（`REVIEW_FINDINGS_2026_12_16_COMPREHENSIVE.md`）に続き、
  修正後のコードを残余監査した。今回特に再精査した主要領域:
  - バックエンド: `routes/api_analysis.py` 全体（chat/news/analyze-v2/technical-lines/chart-image）、
    `routes/stocks/ai_portfolio.py` 全体、`routes/stocks/views.py`（screener/heatmap）、
    `route_helpers.py` の入力・応答処理、`utils/storage.py` / `utils/caching.py` /
    `utils/chat_history.py` / `utils/disk_cache.py` の主要部、`utils/formatting.py`、
    `services/stock/provider.py`、`services/ai_service.py`、`services/embeddings_service.py` 全体、
    `services/news_service.py` 全体、`services/search_service.py` 全体、
    `services/ai_portfolio_service.py`、`services/realtime/utils.py`、`schemas/*`、
    ルート認可・CSRF 免除の横断確認。
  - フロントエンド/拡張: `static/js/config_init.js` / `state.js` / `api.js` / `chart.js`、
    `chrome_extension/popup.js` / `background.js`。
- 横断検索: `OverflowError` を含まない捕捉タプルと `float()` / `int()` 変換境界の全走査、
  保護キー（`mns_master_key` / `flask_secret_key` / `extension_api_token`）の保存・復号経路、
  検証専用クライアントのライフサイクル、スパークライン描画と署名の契約一致。
- 各修正は実コードの再現と回帰テストで裏付け、誤検知・意図された仕様は §4 に除外理由付きで分離した。

## 2. ベースライン（今回の修正前）

| チェック | 結果 |
| --- | --- |
| pytest 全件（2026-12-16 完了時点） | 5316 passed / 5 skipped（exit 0） |
| ruff / mypy / pyrefly / flake8 | errors 0（pyrefly は既存 112 warnings） |
| `npm run build` | exit 0 |

## 3. 課題リスト（採用分）

### R-01 [High][設定・セキュリティ] P-01 補完修正の回帰: 保護キーの暗号化 dict を unusable と誤判定し、ローテーション/再生成が旧値で上書きされる

- 対象: `config/io.py` `save_config()` 内 `_protected_value_usable`（594-640行）。
- 症状:
  - `mns_master_key` / `flask_secret_key` / `extension_api_token` の実運用値は
    `protect_data` / `_encode_secret` が返す dict（`{"scheme": "fernet"|"keyring"|"dpapi"|"ephemeral", "value": ...}`、
    keyring は `dpapi_fallback` 付きもあり）。P-01 で導入した判定は秘密キーに
    `isinstance(value, str)` だけを要求したため、保存される新しい暗号化 dict を unusable と誤判定し、
    既存ファイルの旧 dict で上書きしていた。
  - 実害: `get_or_create_extension_api_token()` の 90 日ローテーションが新トークンを返すのに
    設定ファイルは旧トークン dict のまま（旧トークンが有効なまま復活）。`get_or_create_flask_secret_key()`
    の再生成も旧キーで上書きされ、次回呼び出しで再生成が繰り返される。
  - 併せて P-01 の `extension_api_token_created` 判定は、巨大 int（`10**400`）で `float()` が
    `OverflowError` を送出し、非有限・0 以下・bool を usable 扱いしていた。
- 根本原因: 判定が「設定ファイルに保存される実際の表現（暗号化 dict と旧形式の平文文字列）」と
  一致していなかった。P-01 の回帰テストは文字列フィクスチャのみで dict 形状を覆っていなかった。
- 本質的修正:
  - 秘密キーは「非空の文字列」または「`scheme` が非空で、`plaintext` でなく、
    `keyring`/`ephemeral` は状態を外部/メモリに持つため usable、それ以外は非空の文字列 `value` を持つ dict」を usable とする。
    `protect_data` / `_encode_secret` / `unprotect_data` の契約と一致させた。
  - timestamp は bool を除外し、有限かつ正の数値または非空文字列のみ usable とした
    （`OverflowError` は捕捉して unusable）。
  - 旧インストール・既存テストの平文文字列は後方互換のため usable のまま維持する（復号側
    `_decode_secret` が平文を拒否する契約は変えない）。
- 横断確認: `config/master_key.py`、`credential_manager.py` の protected キー読み書き、
  `.bak` 作成時のキー削除対象（master key 保持・flask/extension 削除）を確認。
  新規テスト: `save_config` の dict 保持・不正 dict の既存値補完・keyring/ephemeral 受理、
  実 Fernet 暗号文を用いた flask secret 再生成と extension token ローテーションの永続化。

### R-02 [High→Medium][データ層・数値境界] P-05 の水平展開漏れ: OverflowError が捕捉タプルから漏れ、1 銘柄の異常値でバッチ全体が落ちる／エラー処理自体が 500 化する

- 対象:
  - `bg/sync/fetch.py`: `fetch_stocks_batch` の `download_batch` 捕捉タプル（300行付近）、
    銘柄別 `extract_batch_history`/`build_stock_payload` 呼び出し（362-374行）、
    並列フォールバックの `fut.result()`（438-454行）、`extract_batch_history` の
    `xs`/`columns` 抽出と外側捕捉（212-232行）。
  - `market_state.py` `update_previous_close_cache()`（637-645行）。
  - `services/ai_service.py` `_error_body_status_code()`（851-857行）、
    `_extract_mistral_error_status()`（1283-1308行）、
    `generate_ai_technical_lines()` の履歴 timestamp 変換（2492-2500行）。
  - `services/ai_tools.py` `_tool_get_market_news()` の `limit` 変換（583-586行）、
    `_tool_calculate_technical_levels()` の `_safe_float`（710-715行）。
  - `routes/api_analysis.py` `_chat_error_response()` の `retry_after` 変換（1480-1484行）、
    `api_news()` のキャッシュ timestamp 変換（1638-1644行）。
  - `routes/stocks/ai_portfolio.py` copy-to-my の USDJPY レート/timestamp 変換（988-1003行）。
  - `routes/stocks/portfolio.py` 保存結果 `avg_fx_rate` の変換（264-273行、`import math` 追加）。
- 症状:
  - バッチ取得では、1 銘柄の `build_stock_payload` が `OverflowError` を送出すると
    銘柄別の捕捉から漏れて `fetch_stocks_batch` 全体が例外終了し、その周期の全銘柄結果が失われる。
    P-05 の回帰テストは `build_stock_payload` 単体のみで、バッチ経路を覆っていなかった。
  - `_error_body_status_code` / `_extract_mistral_error_status` は、信頼できないプロバイダ応答や
    例外の `status_code` が `inf`（JSON の `1e400` 等）だと `int()` の `OverflowError` が
    エラー処理中に漏れて 500 に置き換わる。docstring が明示する防御契約と矛盾。
  - その他は内部状態・キャッシュ・LLM ツール引数由来の `inf`/巨大 int で
    変換例外が漏れ、対象機能の応答が 500 または全機能停止になりうる。
- 根本原因: 数値変換境界の捕捉タプルが層間で統一されておらず、`ValueError`/`TypeError` のみを
  捕捉する箇所が残っていた（`int(float("inf"))` や `float(10**400)` は `OverflowError`）。
- 本質的修正: 該当する全変換境界に `OverflowError` を追加し、銘柄単位・機能単位のフォールバック
  （`None`/デフォルト値/0）へ畳んだ。`routes/stocks/portfolio.py` は追加で有限かつ正の値のみ採用する。
  `generate_ai_technical_lines` は `ts_sec` 計算自体を既存の捕捉内へ移動した。
- 横断確認: 非テスト `.py` の `except (...ValueError...TypeError...)` と `float()`/`int()` を全走査し、
  残る未捕捉変換は §4 の根拠で除外した。

### R-03 [Medium][非同期競合・リソース] P-13 の残存竞合: 検証専用 Mistral クライアントの即時 close が同時リクエストの利用中クライアントを壊す

- 対象: `routes/system/credentials.py` `api_credentials_verify()` の `finally`（844-872行）、
  `ai_state.py` 新設 `AIState.retire_mistral_client_if_managed()`（493-530行）。
- 症状: 検証専用キー（保存キーと異なる）で借りたプール共有クライアントを、`finally` で
  プールから `pop` した直後に直接 `close` していた。同時に同じキーを検証/チャット中の
  別リクエストが同じオブジェクトを借用していると、相手の呼び出しが閉じたクライアントで失敗する。
- 根本原因: プール LRU が持つ「退避後しばらく猶予を持って閉じる」退役キュー
  （`_retired_mistral_clients` + `_prune_retired_clients_locked`）を経由せず、
  プール外で即時 close していた。
- 本質的修正:
  - `retire_mistral_client_if_managed(api_key, client)` を追加。プールに同じオブジェクトが
    残っていればロック下で `pop` → 退役キューへ追加（猶予は `MISTRAL_API_TIMEOUT_SEC*2` 以上、
    上限超過分は prune）し `True` を返す。既に退役済み/閉鎖済みなら `True`、
    プール管理外（テストダブル等）は `False` を返す。
  - 検証ルートの `finally` は retire API が使える場合はそれに委譲し、`False` の場合のみ
    従来どおり `_close_client_safely` で直接閉じる。保存キーのプールクライアントには触れない。
  - 例外時も二重 close しない（退役キュー側の close は `close_all`/prune の 1 回だけ）。
- 横断確認: `ai_state.py` の Mistral/OpenAI 両プールの退役・prune・close_all 経路を確認。
  OpenAI 側は `_lookup_or_evict_locked` の退役キュー経由で既に猶予付き。

### R-04 [Medium][UI・性能] U-06 補完修正: スパークライン署名が先頭+末尾5点のみで、描画される中間点の変化を検知しない

- 対象: `static/js/state.js` `getSparklineSignature()`（876-914行）、
  契約元: `static/js/ui.js` `drawSparkline()`（3012-3040行）、`hasValidSparklineData()`（2999-3010行）。
- 症状: 署名が「配列長 + 先頭1点 + 末尾5点」しか含まず、`drawSparkline()` が全点の価格列を
  描画するにもかかわらず、中間点だけが変化した SSE 更新で署名が一致し再描画がスキップされる
  （表示が古いまま固定される）。
- 根本原因: 性能最適化として末尾だけの署名にしたが、描画関数が参照する値域（全点の
  `price`/`c`/数値要素）と一致していなかった。また数値文字列や `price`/`c` の優先順位も
  描画側と揃っていなかった。
- 本質的修正: 各要素を描画側と同じ規則
  （数値ならそのまま、オブジェクトなら `price ?? c`、それ以外は NaN）で取り出し、
  IEEE-754 の 64bit を `Float64Array`/`Uint32Array` ビュー経由で 2 系統の FNV 風 32bit ハッシュに
  全点分混ぜる O(n) 署名（配列長・有効価格数・2 ハッシュ）へ変更した。文字列生成は最終 1 回のみ。
  NaN は正規化ビットパターンとして安定してハッシュされる。
- 横断確認: `shouldUpdateSparkline` / `drawSparkline` / `hasValidSparklineData` の 3 箇所で
  点の解釈が一致することを確認し、Node VM テストで先頭・中間・末尾の変化、`price`/`c`/数値/NaN、
  優先順位、`shouldUpdateSparkline` の抑制・再描画を検証した。

## 4. 誤検知・意図された仕様として除外した候補（根拠付き）

| 候補 | 判定 | 根拠 |
| --- | --- | --- |
| `bg/sse_interpolator.py` の `except (ValueError, TypeError)` | 問題なし | 変換は `normalize_optional_number` 経由で、同関数が `OverflowError` を含めて捕捉し `None` を返す。 |
| `utils/http_utils._check_http_content_length` / `services/fallback_provider._check_response_size_header` の `int(str(raw_cl))` | 問題なし | 入力はヘッダ文字列。非数値・巨大桁（Python の桁数上限超過）は `ValueError` で捕捉済み。`int(str)` は `OverflowError` を出さない。 |
| `schemas/stocks.py` の screener 数値バリデータ | 問題なし | int/float は `OverflowError` を捕捉して `ValidationError` 化、文字列は `float()` の結果を `isfinite` で拒否済み。 |
| `routes/system/observe.py` のキャッシュ統計 `int()`/`float(cleanup_val)` | 問題なし | `disk_cache.stats()` が返す内部値（`time.time()` 由来の `_last_cleanup_ts` 等）のみ。外部 JSON の任意値ではない。 |
| `services/ai_service.py` `_extract_mistral_wait_seconds` の `float(str)` | 問題なし | ヘッダ文字列の `float()` は巨大値でも `inf` になり `isfinite` で除外。数値 epoch 分岐は `OverflowError` 捕捉済み。 |
| `config/io.py` が秘密キーの平文文字列を usable とする点 | 意図された後方互換 | `save_config` の補完判定は既存データを壊さないためのマージ判定。復号時は `crypto_utils._decode_secret` が平文を拒否する。既存テスト・旧設定の移行前提を維持。 |
| スパークライン署名が `x`/`date`/`o/h/l/v` を見ない点 | 意図された仕様 | `drawSparkline()` は `price`/`c`/数値要素の価格列のみを描画し、他フィールドの変化は描画結果に影響しない。 |
| `routes/api_analysis.py` の SSE `event["status_code"]` の `int()` | 追加修正不要 | 不正値の `ValueError` はストリーム生成を包む既存の例外処理が構造化 SSE エラーへ変換する（500 で漏れない）。今回の `int(inf)` 系境界とは異なる。 |
| テストフィクスチャの保護キー平文 | 既存契約 | 既存回帰テストは平文文字列をフィクスチャとして使うため、`_protected_value_usable` は文字列も受理する必要がある。 |

## 5. 変更ファイルと追加テスト

変更（11 ファイル）:
- `config/io.py`（R-01）
- `bg/sync/fetch.py`、`market_state.py`、`services/ai_service.py`、`services/ai_tools.py`、
  `routes/api_analysis.py`、`routes/stocks/ai_portfolio.py`、`routes/stocks/portfolio.py`（R-02）
- `ai_state.py`、`routes/system/credentials.py`（R-03）
- `static/js/state.js`（R-04）

新規:
- `tests/test_review_2026_12_17_residual.py`（35 テスト）
  - 設定: timestamp 異常値 14 ケース + 正常値 4 ケース、暗号化 dict の保持 1、不正 dict の補完 5、
    keyring/ephemeral 受理 1、flask secret 再生成の永続化 1、extension token ローテーションの永続化 1。
  - OverflowError 水平展開: previous-close キャッシュ 1、プロバイダ status 1、バッチ取得の銘柄隔離 1、
    market-news ツール limit 1。
  - クライアント退役: retire の猶予・冪等性 1、期限切れ prune 1、検証エンドポイント同時 2 リクエスト 1。
  - UI: スパークライン署名・`shouldUpdateSparkline` の Node VM テスト 1。
- 本台帳 `REVIEW_FINDINGS_2026_12_17_RESIDUAL.md`。

禁止パターン確認（`git diff` の追加行）:
- エラー抑制コメント（`eslint-disable` / `@ts-ignore` / `@ts-expect-error` / `type: ignore` / `noqa`）、
  テストスキップ、テスト関数削除: 追加・削除とも 0 件。
- TypeScript の型弱体化（`any` / 不当な `as` / 非 null `!`）: 0 件（JS 変更は `state.js` のハッシュ実装のみ）。
- `git diff --check`: exit 0。デバッグコード・一時ファイルの追加なし。

## 6. 最終検証結果

| チェック | 結果 |
| --- | --- |
| `.venv/Scripts/python.exe -m pytest -q -o addopts='' --color=no` | **5358 passed, 5 skipped, 47 subtests passed** in 245.33s（exit 0） |
| `.venv/Scripts/python.exe -m ruff check .` | `All checks passed!`（exit 0） |
| `.venv/Scripts/python.exe -m mypy` | `Success: no issues found in 126 source files`（exit 0） |
| `.venv/Scripts/python.exe -m flake8 --select=E9,F63,F7,F82 .` | exit 0（出力なし） |
| `.venv/Scripts/python.exe -m pyrefly check` | 0 errors / 112 warnings / 22 suppressed（exit 0） |
| `npm run build` | exit 0（typecheck / verify_generated 6 件 / compile / eslint / prettier すべて通過） |
| ワークツリー | 変更 11 ファイル + 新規 2 ファイル（本台帳・回帰テスト）のみ。不要な未追跡ファイルなし |

テスト実行補足: 既定の `pytest -q`（`-n auto --dist=loadfile`）でも exit 0 を確認したが、
並列実行時の端末制御でサマリが取得しづらいため、件数確定は `-o addopts=''` の単一同実行で計測した。

## 7. 未確認事項・残存リスク

- ブラウザでの実操作確認は未実施（JS 変更は Node VM テスト、既存の `verify_*` と ESLint/Prettier で検証）。
- 実ネットワーク（yfinance / TradingView / 各プロバイダ）への通信は未実施。
- POSIX 専用テストは Windows では実行されず（5 skipped に相当）、CI の POSIX ジョブでの検証が必要。
- `pytest` の 5 skipped は既存の環境依存スキップであり、今回の変更によるスキップ追加はない。
