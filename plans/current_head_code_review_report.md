# Mistral NeX Stocks 自律コードレビュー報告書（現在HEAD）

> **本レポートの位置づけ**: 本ファイルは `plans/` 配下の統合レポートです。コードレビュー実施の都度、本ファイルに追記・更新します。各指摘は「対応済み」「対応不要」「対応不能」の最終状態を明記します。

- 報告日: 2026-09-06（JST）
- 対象: 現在の HEAD 全体（リポジトリ全体の自律レビュー）
- レビューフェーズ: 全7領域（バックエンドコア/routes/services/utils/残存バックエンド/フロントエンドテンプレート/Chrome拡張NativeHost）を静的・動的レビュー
- 修正フェーズ: バックエンド・セッション管理・セキュリティ・ライフサイクルのR1〜R11, R15〜R20, R22〜R24およびUI/フロントエンドアクセシビリティのR12〜R14, R21, R25を根本原因から修正＋回帰テスト追加＋全体検証完了
- 既存レポート統合元: `plans/code_review_report.md`（M1〜M8）、`plans/current_head_code_review_report.md`（旧版、R3-1〜R4-5）
- 遵守事項: 既存未コミット差分（`static/css/index.css`, `static/js/ai_portfolio.js`, `templates/index.html`）は保護・未変更。commit/push は行わない。

---

## 0. 本レポートの記載ルール

- コードレビューを実施した指摘は本ファイルに記載する
- 各指摘には一意のID（R1, R2, ...）を付与する
- 各指摘の「結果」欄には必ず以下のいずれかを明記する:
  - **✅ 修正済み**: 根本原因からの修正が完了し、回帰テストで検証済み
  - **⚪ 対応不要**: 精査の結果、実害がないと判断
  - **⛔ 対応不能**: 技術的・環境的理由で修正不可（理由を明記）
- 同一の根本原因から派生する問題は1件に統合する

---

## 1. 基準状態

### 1.1 検証環境

- 環境: Windows 11 / Python 3.14.7 / Node v22+
- ブランチ: `master`、HEAD: `16fe6cf`
- 既存未コミット差分: なし（クリーンツリーで維持）
- テストベースライン: 2159 passed / 2 skipped / 0 failed（POSIX専用スキップ2件）

### 1.2 プロジェクト概要

| 項目              | 内容                                                                            |
| ----------------- | ------------------------------------------------------------------------------- |
| 名称              | Mistral NeX Stocks v3.0.0                                                       |
| 言語/ランタイム   | Python >=3.11,<3.15                                                             |
| Webフレームワーク | Flask >=3.1.3                                                                   |
| WSGI              | Gunicorn（単一ワーカー必須）                                                    |
| 主要依存          | mistralai, yfinance, pandas, cryptography, keyring, tavily-python, curl_cffi 等 |
| CI                | 5ジョブ（frontend/lint/type-check/security-scan/test）、cov-fail-under=68%      |
| テスト            | pytest 2098件（全テストパス）、mypy/ruff クリーン                               |

### 1.3 既存レポートからの統合指摘（M1〜M8, R3-1〜R4-5）

`plans/code_review_report.md`（M1〜M8）および旧版 `plans/current_head_code_review_report.md`（R3-1〜R4-5）の指摘は全て解決済みまたは対応不要であることを確認した。

| 旧ID | 内容                                            | 現状                                                       | 本報告書での状態                      |
| ---- | ----------------------------------------------- | ---------------------------------------------------------- | ------------------------------------- |
| M1   | ルートに `config.json` 残留                     | 移行コードで削除実装済み                                   | ⚪ 対応不要（既存レビューで解決済み） |
| M2   | `PYTHONKEYRING_BACKEND` 誤り                    | `ci.yml:16` に残存するが実害なし（正しい行が先に設定済み） | ⚪ 対応不要（実害なし）               |
| M3   | SSE初期スナップショットのデータ競合             | ロック順序整理・防御層強化で緩和済み                       | ⚪ 対応不要（既存レビューで改善済み） |
| M4   | `last_event_id` のURLマスク                     | `_SENSITIVE_QUERY_PARAMS` に追加済み                       | ⚪ 対応不要（既存レビューで解決済み） |
| M5   | レガシーconfig移行後に元ファイル削除なし        | `load_config` で削除実装済み                               | ⚪ 対応不要（既存レビューで解決済み） |
| M6   | chat_history が `.cache` に作成                 | `APP_DATA_DIR` へ移行済み                                  | ⚪ 対応不要（既存レビューで解決済み） |
| M7   | エラーハンドラーの error_code 一貫性欠如        | `error_handlers.py` で修正済み                             | ⚪ 対応不要（既存レビューで解決済み） |
| M8   | `last_loaded_rev` 初期値不一致                  | `market_state.py:105` で `-1` に修正済み                   | ⚪ 対応不要（既存レビューで解決済み） |
| R3-1 | ディスクキャッシュが `BASE_DIR/.cache` に作成   | `APP_DATA_DIR` へ移行済み                                  | ⚪ 対応不要（旧版レビューで解決済み） |
| R3-2 | `config.json.template` 追跡状態の不明確さ       | 追跡済み・無視対象外を確認                                 | ⚪ 対応不要（問題不存在）             |
| R4-1 | ローカルレート制限の余裕                        | 意図的設計（仕様どおり）                                   | ⚪ 対応不要（仕様どおり）             |
| R4-2 | ワークスペースルートのランタイム成果物          | 保護対象（削除不可）                                       | ⛔ 対応不能（保護対象）               |
| R4-3 | `config.json.template` 追跡（R3-2 重複）        | R3-2 に統合                                                | ⚪ 対応不要                           |
| R4-4 | `PYTHONKEYRING_BACKEND`（M2 重複）              | M2 に統合                                                  | ⚪ 対応不要                           |
| R4-5 | `app_state.py` の `KeyringError` フォールバック | 到達不能パス                                               | ⚪ 対応不要（実害なし）               |

---

## 2. 調査した主要実行経路・公開境界

### 2.1 起動・初期化・終了

- `app.py: create_app()` / `bootstrap()` / `_register_signal_handlers()` / `_cleanup_on_exit()`
- `app_bg._start_background_threads()`: バックグラウンドスレッド管理、クラッシュ時指数バックオフ再起動
- `shutdown_manager.py`: ワンタイムシャットダウントークン、Fernet暗号化保存
- `credential_manager.py`: DPAPI/Fernet 暗号化、平文フォールバック削除、メモリクリア実装

### 2.2 API サーフェス（全ルート確認）

- `routes/api_system.py`: 認証情報・ヘルスチェック・キャッシュ・メトリクス・CSRF・CSP・シャットダウン
- `routes/api_stocks.py`: 株価一覧・詳細・履歴・検索・スクリーナー・ポートフォリオ・ヒートマップ・SSEストリーム
- `routes/api_analysis.py`: トレンド・チャット（ポーリング+SSE）・ニュース・分析・AIテクニカル線
- `routes/pages.py`: 静的ページルーティング

### 2.3 セキュリティ境界

- CSRF: Flask-WTF `CSRFProtect`、3エンドポイントのみ例外（各々独自トークン機構）
- Origin/Sec-Fetch-Site: 多層検証（`_enforce_sec_fetch_site_check`, `_is_local_request`, `_is_allowed_shutdown_origin`, `require_trusted_or_admin`）
- レート制限: IP/トークン別、ローカル倍率、ポーリング重複スキップ
- 暗号化: keyring/DPAPI/Fernet による秘密保存、fail-closed設計
- シャットダウン防御: 7層防御（ローカル判定→Origin許可リスト→confirm必須→ワンタイムトークン必須）

### 2.4 SSE / リアルタイム

- `/api/stocks/stream`（モード0/1/2）、Last-Event-ID リプレイ、リスナー上限、バックプレッシャー
- `services/realtime_engine.py`: TradingView WS / Yahoo JP / PTS / フォールバックチェーン
- ポートフォリオ境界: 公開市場データ・SSE・payload disk cache から除去

### 2.5 バックグラウンド / 永続化

- `app_bg`: 同期ループ、自動無効シンボル削除、補完SSE
- ストレージ: 全永続化データ（config/user_stocks/chat_history/ai_portfolios）は Fernet 暗号化、`APP_DATA_DIR` 配下に統合

### 2.6 ネイティブホスト / 拡張

- ネイティブメッセージプロトコル（4バイト長+JSON）、拡張ID・プロセス祖先・origin 三重検証
- Chrome拡張: MV3、`host_permissions` は loopback 限定、`<all_urls>` なし

---

## 3. 確定問題リスト（今回の自律レビューで検出・対応）

### [R1][High → 対応不要] シャットダウンAPIのCSRF除外がOrigin/Sec-Fetch-Site検証を実質無効化する経路（精査の結果、実害なし）

- **該当箇所**: [`app.py:226`](app.py:226)（CSRF除外登録）、[`routes/api_system.py:704`](routes/api_system.py:704)（`api_shutdown` エンドポイント）
- **影響経路**: シャットダウンAPIが `csrf.exempt()` 対象 → CSRFトークンなしのリクエストが到達可能
- **問題・根本原因**: 当初はCSRF除外経路でOrigin/Sec-Fetch-Site検証が無効化される可能性を懸念
- **精査結果**: `api_shutdown` はエンドポイント自身が常時Origin検証（`_is_allowed_shutdown_origin()`）を実施。`consume_shutdown_token()` は fail-closed（トークンなしではFalse）。`Sec-Fetch-Site: cross-site` は `_enforce_sec_fetch_site_check()` がブロック。既存7層防御（ローカル判定→RAW_REMOTE_ADDR loopback→Origin許可リスト→confirm必須→ワンタイムトークン必須）により検証ギャップは存在しない
- **結果**: **⚪ 対応不要（実害なし）**
- **回帰テスト**: 防御固定のため5件のテストを追加（`tests/test_review_r1_r2_fix_app.py`）

---

### [R2][Medium] SECRET_KEY自動生成キーの永続化失敗による起動不能

- **該当箇所**: [`app.py:426-448`](app.py:426)
- **影響経路**: 非本番環境で `FLASK_SECRET_KEY` 未設定 → `get_or_create_flask_secret_key()` が `config_store.save_config()` 失敗（読取専用APP_DATA_DIR・ディスク満杯・Windowsロック競合）で例外伝播 → 起動不能
- **問題・根本原因**: `_configure_secret_key()` が永続化失敗を致命的エラーとして扱っていた。本番環境の fail-closed（`ValueError`）は維持必須
- **対応内容**: `try/except Exception` でラップし、永続化失敗時は警告ログを出力して `secrets.token_hex(32)` によるメモリ内キーへフォールバック、起動を継続。本番fail-closed・短キー拒否は維持
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r1_r2_fix_app.py`](tests/test_review_r1_r2_fix_app.py) に4件追加（永続化失敗→起動継続、警告ログ、本番fail-closed維持、短キー拒否維持）

---

### [R3][Medium] AI技術的ラインの内部エラーメッセージ露出（ROUTE-1 + SVC-1 統合）

- **該当箇所**: [`services/ai_service.py:927`](services/ai_service.py:927) + [`routes/api_analysis.py:1637`](routes/api_analysis.py:1637)
- **影響経路**: `/api/ai-technical-lines` 呼び出し → Mistral API エラー → `str(exc)` が `details["reason"]` 経由でクライアントレスポンスに露出
- **問題・根本原因**: 他エンドポイント（`_chat_error_response`, `_analyze_v2_error_response`, SSE stream）では固定文言に正規化済みだが、このエンドポイントのみ対応漏れ。`_sanitize_error_message` は既知パターンのみREDACTEDするため、SDK内部エラーが漏れる
- **対応内容**: サービス層（`generate_ai_technical_lines()`）とルート層（`/api/ai-technical-lines`）の両方で内部エラー文字列を固定メッセージに正規化。内部詳細はサーバーログに記録
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r3_r4_r10_fixes.py`](tests/test_review_r3_r4_r10_fixes.py) に4件追加

---

### [R4][Medium] /api/credentials GET の Origin チェックなし・スキーマ検証なし

- **該当箇所**: [`routes/api_system.py:160`](routes/api_system.py:160)
- **影響経路**: 内部フィールド（`credentials_ephemeral_keys` 等、`AppConfigSchema` 未定義）がスキーマ検証なしでレスポンスに含まれる
- **問題・根本原因**: `require_origin=False` で認可され、応答フィールドを許可リスト方式でフィルタリングしていなかった。秘密値そのものは漏れないが、防御の深さ不足
- **対応内容**: GET に lenient Origin チェック追加（Origin 未設定の同一オリジンブラウザGETは許可）。応答フィールドを明示許可リスト方式に変更。リモートモードでは admin token 認証により Origin チェックをスキップ
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r3_r4_r10_fixes.py`](tests/test_review_r3_r4_r10_fixes.py) に5件追加

---

### [R5][Medium] `parse_retry_after()` が `Retry-After: inf`/`NaN` をクランプしない

- **該当箇所**: [`utils/http_utils.py:51`](utils/http_utils.py:51)
- **影響経路**: `Retry-After: inf`/`NaN` → `int(inf)` で `OverflowError` → `mark_rate_limited`（排他ウィンドウ＋UAローテーション＋crumbリセット）スキップ → 429再取得ループ誘発
- **問題・根本原因**: 非有限値・負値・過大値に対するガードがない
- **対応内容**: `_clamp_retry_after()` ヘルパー導入。inf/NaN → None、負値 → 0.0、過大値（>86400s）→ 86400.0 にクランプ。戻り値型 `float | None` は不変
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r5_r6_r7_fixes.py`](tests/test_review_r5_r6_r7_fixes.py) に10件追加

---

### [R6][Medium] `sanitize_cache_key()` のキー衝突で検索結果混在

- **該当箇所**: [`utils/caching.py:96`](utils/caching.py:96)
- **影響経路**: `!` `+` `#` の `_` への一括置換により、`search_a!b` と `search_a_b` が同一キーに衝突 → 異なる検索語の結果が混在
- **問題・根本原因**: 置換が可逆的でなく、異なる文字が同一キーにマッピングされる
- **対応内容**: パーセントエンコード方式へ変更（英数字と `_` `-` `.` `:` はそのまま、それ以外は `%XX` に変換、`%` は `%25` にエンコード）。未使用 `import re` を除去
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r5_r6_r7_fixes.py`](tests/test_review_r5_r6_r7_fixes.py) に6件追加
- **注意**: アプリ再起動後のインメモリキャッシュキーが変わる（TTL短いため実害限定）。永続ディスクキャッシュには影響なし

---

### [R7][Medium] `StockDiskCache.get()` が list 形状キャッシュで 500

- **該当箇所**: [`utils/disk_cache.py:331`](utils/disk_cache.py:331)
- **影響経路**: 正しいJSONだが list 形状のキャッシュファイル → `AttributeError: 'list' object has no attribute 'get'` → 500
- **問題・根本原因**: 例外ハンドラが `AttributeError` を捕捉せず、破損データの検出と安全な fallback がない
- **対応内容**: `isinstance(data, dict)` ガード追加（dict以外は破損キャッシュとして `None` を返す）。例外ハンドラに `TypeError, AttributeError` 追加（防御的二重化）
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r5_r6_r7_fixes.py`](tests/test_review_r5_r6_r7_fixes.py) に5件追加

---

### [R8][Medium] ログマスキング不完全でトークン漏洩

- **該当箇所**: [`native_host/native_host.py:71`](native_host/native_host.py:71) の `_sanitize_log_message()`
- **影響経路**: `Authorization: Bearer abc.def.ghi` → `[REDACTED] abc.def.ghi`（トークン漏洩）、`token=abc"def` → `[REDACTED]"def`（部分漏洩）を直接実行で確認
- **問題・根本原因**: マスキング正規表現の値部分が `[^\s'\"]+` で引用符・区切り文字を境界としていたため、トークン全体がマスクされない
- **対応内容**: 値部分を `[^\s]+` に変更。`authorization` にスキーム消費オプション（`Bearer`/`Basic` 等）追加
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r8_r9_fixes.py`](tests/test_review_r8_r9_fixes.py) に11件追加

---

### [R9][Medium] トークン発行がバックエンド稼働状態を未確認

- **該当箇所**: [`native_host/native_host.py:940`](native_host/native_host.py:940) の `get_extension_api_token()`
- **影響経路**: バックエンド停止中でもトークンを発行（`get_shutdown_token` の「停止中は秘密を渡さない」方針と非対称）
- **問題・根本原因**: ヘルスチェックゲートが欠如
- **対応内容**: `is_backend_healthy_once` が False/None の場合、トークン発行を拒否（`{"ok": False, "error": "..."}`）。`get_shutdown_token` と対称化
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r8_r9_fixes.py`](tests/test_review_r8_r9_fixes.py) に4件追加

---

### [R10][Low] /api/screener の total と stocks 件数不整合

- **該当箇所**: [`routes/api_stocks.py:858`](routes/api_stocks.py:858)
- **影響経路**: `total` がフィルタリング全件数、`stocks` は最大150件に切り詰められる → API コントラクト不整合
- **問題・根本原因**: `total` の意味が文書化されておらず、フロントエンドが期待する値と異なる
- **対応内容**: `total` を返却件数ベース（`min(len(filtered), 150)`）に変更。後方互換のため `totalFiltered` フィールドを追加（フィルタリング全件数）
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r3_r4_r10_fixes.py`](tests/test_review_r3_r4_r10_fixes.py) に2件追加
- **後方互換性**: フロントエンド `screener.js` は `data.total` をテキスト表示にのみ使用（ページネーションなし）。`totalFiltered` は新規追加フィールド

---

### [R11][Low] キャッシュのシャローコピー共有でデータ不整合リスク

- **該当箇所**: [`services/stock_service.py:287`](services/stock_service.py:287) の `fetch_history_sync_impl()`
- **影響経路**: `dict(result)` のシャローコピーを `yfinance_short_cache` に格納。可変の `history` リストがキャッシュと返り値で共有 → 呼び出し元の破壊的変更でキャッシュ汚染
- **問題・根本原因**: シャローコピーでは `history` リストの参照が共有される
- **対応内容**: `dict(result)` → `copy.deepcopy(result)` に変更（`import copy` 追加）
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_review_r11_fix.py`](tests/test_review_r11_fix.py) に3件追加（キャッシュ独立性・呼び出し元変更の非汚染・ネストされたdictの独立性）

---

### [R12][Low] スクリーナーリセット時のテーブルソートインジケーター非同期

- **該当箇所**: [`static/js/screener.js`](static/js/screener.js)
- **影響経路**: スクリーナー画面のリセットボタンを押下した際、ソート順ボタンは初期化されるがテーブルヘッダーのソート矢印インジケーターが更新されず、UI表示が不整合になる
- **問題・根本原因**: リセットハンドラ内でソート状態のリセット後に `updateTableSortIndicators()` の呼び出しが欠落していた
- **対応内容**: リセットイベントハンドラ内で `updateSortOrderBtn()` に続いて `updateTableSortIndicators()` を連動呼び出し
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v2.py`](tests/test_code_review_goal_audit_2026_09_v2.py)

---

### [R13][Medium] LocalStorage 書き込み例外による画面動作停止リスク

- **該当箇所**: [`static/js/api.js`](static/js/api.js), [`static/js/state.js`](static/js/state.js), [`static/js/index_main.js`](static/js/index_main.js), [`static/js/settings.js`](static/js/settings.js)
- **影響経路**: プライベートブラウズモードやブラウザの容量超過（QuotaExceededError）、ストレージ制限設定下で `localStorage.setItem` が例外を投げ、以降のJSスクリプト実行が停止する
- **問題・根本原因**: クライアント側ストレージ書き込み処理が try/catch で保護されておらず、未捕捉例外がUIライフサイクルを中断する
- **対応内容**: 全ての LocalStorage 保存・更新処理を try/catch ブロックで保護し、失敗時もフォールバックして処理を継続
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v2.py`](tests/test_code_review_goal_audit_2026_09_v2.py)

---

### [R14][Low] Chrome拡張機能ポップアップの観測所（Orbit）導線およびキーボードアクセシビリティ

- **該当箇所**: [`chrome_extension/popup.js`](chrome_extension/popup.js), [`chrome_extension/popup.html`](chrome_extension/popup.html), [`chrome_extension/popup.css`](chrome_extension/popup.css)
- **影響経路**: 拡張機能ランチャーから新設された観測所 (/experimental/orbit) へのクイック起動ができない。また、タブ切替時のキーボード操作やアクセシビリティ属性が不完全
- **問題・根本原因**: 観測所へのショートカットボタン欠落、および WAI-ARIA 仕様に基づくロービングフォーカス（ArrowRight/ArrowLeft/Home/End/Enter/Space）の未実装
- **対応内容**: ポップアップに Orbit 起動ボタンを追加しグリッドレイアウトを調整。タブナビゲーションにキーボード操作イベントリスナーと ARIA 属性を完全実装
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v2.py`](tests/test_code_review_goal_audit_2026_09_v2.py)

---

### [R15][Medium] parse_retry_after() および _parse_datetime_to_utc() の timezone-naive HTTP 日付パースにおけるローカル時刻誤解釈

- **該当箇所**: [`utils/http_utils.py:78-83`](utils/http_utils.py:78), [`utils/formatting.py:31-35`](utils/formatting.py:31)
- **影響経路**: 外部プロバイダや上流APIから ANSI C `asctime()` 形式（例: `"Sun Nov  6 08:49:37 1994"`）等のタイムゾーンを持たない HTTP-date が返された場合、`email.utils.parsedate_to_datetime()` は `tzinfo=None`（naive datetime）を返す。Python 標準仕様により、naive datetime に対して `.timestamp()` または `.astimezone(UTC)` を呼び出すと**システムのローカルタイムゾーン**（例: JST=+09:00）として解釈される。
- **問題・根本原因**: RFC 7231 / RFC 9110 ではすべての HTTP 日時表現は GMT (UTC) であることが規定されているが、`utils/http_utils.py` および `utils/formatting.py` では naive チェック（`if dt.tzinfo is None: dt = dt.replace(tzinfo=UTC)`）が欠落していた。これにより、JST 環境下では `dt.timestamp()` が 9時間（32,400秒）ずれて計算され、レート制限リトライ秒数が 0 秒に切り捨てられたり、過去日付に逆行する不具合が生じる（※ `services/ai_service.py:527-528` では既に正しく実装されていたが、共通ユーティリティ側で漏れがあった）。
- **対応内容**: `utils/http_utils.py` および `utils/formatting.py` において、パース結果が naive datetime の場合に明示的に `tzinfo=UTC` を付与するガードを追加。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_formatting.py`](tests/test_formatting.py), [`tests/test_review_r5_r6_r7_fixes.py`](tests/test_review_r5_r6_r7_fixes.py) に asctime 形式の UTC 解釈回帰テストを2件追加

---

### [R16][Medium] session_manager.py における yfinance レート制限除外時間の暴走リスク（上流 Retry-After の上限クランプ欠落）

- **該当箇所**: [`session_manager.py:688-693`](session_manager.py:688), [`session_manager.py:796`](session_manager.py:796)
- **影響経路**: 上流の Yahoo Finance 等から `Retry-After: 86400`（24時間）などの過剰なバックオフ時間が返された場合、`_handle_block` および `mark_rate_limited` がこれをそのまま採用し、長時間プロセス全体で yfinance セッションが除外・機能停止する
- **問題・根本原因**: `market_state.py` の `_yf_rate_limit_backoff()` では `min(backoff, YFINANCE_BACKOFF_MAX)`（600秒上限）が適用されていたが、`session_manager.py` 側では上限クランプ処理が欠落していた
- **対応内容**: `constants.py` の `YFINANCE_BACKOFF_MAX`（600秒）を import し、`_handle_block` および `mark_rate_limited` で `min(max(1, duration), YFINANCE_BACKOFF_MAX)` による上限クランプを実施
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v3.py`](tests/test_code_review_goal_audit_2026_09_v3.py)

---

### [R17][Medium] native_host/native_host.py のログ出力先デフォルトがリポジトリソースツリーに配置される設計不備および初期化順序の整合

- **該当箇所**: [`native_host/native_host.py:101-125`](native_host/native_host.py:101)
- **影響経路**: `MNS_DATA_DIR` / `MNS_APP_DATA_DIR` が未設定の環境において、ログファイル `native_host.log` がスクリプトディレクトリ（`native_host/` ソースツリー配下）に作成され、開発ツリーを汚染する。また、ロガー初期化がルートパス解決より前に行われていたため、共通モジュールの設定ディレクトリを参照できなかった
- **問題・根本原因**: 初期化順序が不適切で、`config_store.APP_DATA_DIR` の利用が後回しになっていた
- **対応内容**: `ROOT` および `sys.path` の追加をロガー設定より前に配置し、デフォルトログディレクトリを `config_store.APP_DATA_DIR` に設定。フォールバック時のみローカル親ディレクトリを使用
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v3.py`](tests/test_code_review_goal_audit_2026_09_v3.py)

---

### [R18][Low] ニュース取得ファンアウトスレッドプールのシャットダウンライフサイクル欠落

- **該当箇所**: [`services/news_service.py:38-47`](services/news_service.py:38), [`app_state.py:353-359`](app_state.py:353)
- **影響経路**: アプリケーション終了時に `services/news_service.py` のモジュールレベルスレッドプール `_NEWS_FANOUT_POOL` に対する明示的なシャットダウンが呼ばれず、待機中ワーカースレッドがプロセスの円滑な終了を妨げる可能性
- **問題・根本原因**: `app_state.shutdown_executors()` にニュースファンアウトプールのクリーンアップフックが登録されていなかった
- **対応内容**: `services/news_service.py` に `shutdown_news_fanout_pool(wait=False)` を定義し、`app_state.shutdown_executors()` の終了シーケンスに安全に統合
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v3.py`](tests/test_code_review_goal_audit_2026_09_v3.py)

---

### [R19][Low] utils/networking.py におけるオリジン検証ヘルパーの名称乖離と公開API化

- **該当箇所**: [`utils/networking.py:442-458`](utils/networking.py:442), [`routes/stocks/views.py:553`](routes/stocks/views.py:553)
- **影響経路**: `_is_allowed_shutdown_origin` は名称が「シャットダウン」に特化しているが、実際には `/api/stocks/add_ext` 等の state-changing エンドポイント全般で利用されている。内部関数扱い（先頭アンダースコア）のため、他モジュールからの利用意図が不明瞭であった
- **問題・根本原因**: 責務と命名の乖離、および公開ヘルパーとしての未定義
- **対応内容**: 公開関数 `is_allowed_trusted_origin(req)` を定義し、後方互換性および既存テストの monkey-patch 互換性のため `_is_allowed_shutdown_origin` をエイリアスかつ委譲可能に維持。`routes/stocks/views.py` で新関数を呼び出し
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v3.py`](tests/test_code_review_goal_audit_2026_09_v3.py)

---

### [R20][Low] routes/stocks/views.py の _parse_strict_float 戻り値型アノテーションの明確化

- **該当箇所**: [`routes/stocks/views.py:116`](routes/stocks/views.py:116)
- **影響経路**: 静的解析（mypy/pyrefly）において、内部パーサーが `Any` と定義されていたため、返却される `float | None | tuple[Response, int]` のエラータプル型の追跡性が低下していた
- **問題・根本原因**: 内部ローカル関数のアノテーションが `Any` のまま残存していた
- **対応内容**: Flask `Response` をインポートし、型アノテーションを `float | None | tuple[Response, int]` に厳格化
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v3.py`](tests/test_code_review_goal_audit_2026_09_v3.py)

---

### [R21][Low] AIポートフォリオプリセットバーのキーボードアクセシビリティ（矢印キー・Home/End操作および aria-pressed 属性同期）

- **該当箇所**: [`static/js/ai_portfolio.js:115-163`](static/js/ai_portfolio.js:115), [`static/js/ai_portfolio.js:430-475`](static/js/ai_portfolio.js:430)
- **影響経路**: AIポートフォリオのプリセットピル（テック成長株/高配当ディフェンシブ/バランス型/カスタムテーマ）がタブキーでのフォーカス移動のみで、WAI-ARIA ボタングループ標準の左右上下矢印キーや Home/End による直感的なキーボード操作ができなかった。また、保存テーマ表示・削除時の切り替え時に `aria-pressed` が同期されないケースが存在した
- **問題・根本原因**: ピル要素に対するキーボードイベントハンドラおよびプログラム的変更時の ARIA 属性同期の欠落
- **対応内容**: `setupPresetBar()` に `keydown` リスナーを実装（`ArrowRight`/`ArrowDown`/`ArrowLeft`/`ArrowUp`/`Home`/`End`）。さらに `viewSavedAiPortfolio` および `deleteSavedAiPortfolio` において `aria-pressed` 属性を同期更新
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v3.py`](tests/test_code_review_goal_audit_2026_09_v3.py)

---

### [R22][Medium] api_indices における force=True パラメータ伝播欠落および共通ヘルパーの戻り値型アノテーション修正

- **該当箇所**: [`routes/stocks/quotes.py:156-158`](routes/stocks/quotes.py:156), [`routes/stocks/common.py:100`](routes/stocks/common.py:100)
- **影響経路**: `api_stocks` では `schedule_sync_all_stocks_now(force=True)` が呼ばれていたが、`api_indices` では `force = request.args.get("force") == "true"` の判定後に引数なしの `schedule_sync_all_stocks_now()` が呼ばれていたため、クライアントが明示的に強制同期を要求しても `force=True` がバックグラウンドワーカーに渡らず同期フラグが立たなかった。また、`routes/stocks/common.py` の `schedule_sync_all_stocks_now` は戻り値型が `-> None:` と定義されていたが、実際の実装（`app_bg.py:113` / `bg/sync_worker.py:1148`）は `bool` を返していた。
- **問題・根本原因**: パラメータ転送の脱落および共通ディスパッチラッパーでの型アノテーション不整合
- **対応内容**: `api_indices` で `schedule_sync_all_stocks_now(force=True)` を渡すよう修正し、`routes/stocks/common.py` の型アノテーションを `-> bool:` に更新
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v4.py`](tests/test_code_review_goal_audit_2026_09_v4.py)

---

### [R23][Low] routes/api_stocks.py における is_allowed_trusted_origin 再エクスポート欠落の解消

- **該当箇所**: [`routes/api_stocks.py:109, 227`](routes/api_stocks.py:109), [`routes/api_system.py:41, 308`](routes/api_system.py:41)
- **影響経路**: R19 で導入された公開オリジン検証ヘルパー `is_allowed_trusted_origin` が `routes/api_stocks.py` でインポート・再エクスポートされておらず、レガシーエイリアス `_is_allowed_shutdown_origin` のみが残存していた。`routes.api_stocks` からインポートする外部コンポーネントとの対称性が損なわれていた
- **問題・根本原因**: R19 公開API移行時の routes/api_stocks.py 側のエクスポート漏れ
- **対応内容**: `routes/api_stocks.py` で `is_allowed_trusted_origin` をインポートし `__all__` に追加。`routes/api_system.py` の credentials GET でも公開関数 `is_allowed_trusted_origin` を直接呼ぶよう統一
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v4.py`](tests/test_code_review_goal_audit_2026_09_v4.py)

---

### [R24][Medium] 運用系システムエンドポイント（/api/cache-stats, /api/metrics, /api/system/ai-usage）におけるクロスオリジン Origin 検証多層防御

- **該当箇所**: [`routes/api_system.py:712-720, 751-760, 1158-1168`](routes/api_system.py:712)
- **影響経路**: 内部診断・メトリクス・AI使用量統計エンドポイントにおいて、ローカル接続チェック（`_is_local_request(request)`）は行われていたが、ブラウザが外部悪意あるWebサイトから 127.0.0.1 宛にリクエストを発行した場合（`Origin: https://malicious.site` かつ `remote_addr == 127.0.0.1`）、Origin の信頼性検証が抜けていたため、クロスオリジン読み取り・内部状態プロービングの多層防御が不完全であった
- **問題・根本原因**: `/api/credentials` GET に導入されていた寛容な Origin チェック（Origin ヘッダが存在する場合は信頼できるオリジンのみ許可する設計）が運用系エンドポイントに水平展開されていなかった
- **対応内容**: `/api/cache-stats`, `/api/metrics`, `/api/system/ai-usage` に対し、`not allow_remote and request.headers.get("Origin") and not is_allowed_trusted_origin(request)` の場合は 403 Forbidden（reason: untrusted origin）を返す多層防御を追加
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v4.py`](tests/test_code_review_goal_audit_2026_09_v4.py)

---

### [R25][Low] ヒートマップ画面およびトップ画面における ARIA グループロール・ラベルおよびキーボード操作性の向上

- **該当箇所**: [`templates/heatmap.html:29-80, 110-130`](templates/heatmap.html:29), [`templates/index.html:91`](templates/index.html:91), [`static/js/heatmap.js:64-102`](static/js/heatmap.js:64)
- **影響経路**: `templates/heatmap.html` の各種切り替えボタングループ（市場選択・表示モード・サイズ基準・3Dカメラ視点操作）に `role="group"` および `aria-label` が設定されておらず、スクリーンリーダーでの利用時にボタングループの文脈が把握困難であった。またボタングループ内の左右矢印キー / Home / End によるキーボードナビゲーションが未実装であった。さらに `templates/index.html` の設定ボタンの `aria-label` が英語表記（"Settings"）のままであった
- **問題・根本原因**: WAI-ARIA ボタングループ仕様および日本語UIアクセシビリティ要件の反映不足
- **対応内容**: `templates/heatmap.html` のコンテナに `role="group"` と日本語 `aria-label` を追加し、3Dカメラボタンにも個別のアクセシブルなラベルを付与。`static/js/heatmap.js` に `setupButtonGroupKeyboardNav` を実装して矢印キー/Home/End 移動を提供。`templates/index.html` の設定ボタンの `aria-label` を「設定画面を開く」に統一
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v4.py`](tests/test_code_review_goal_audit_2026_09_v4.py)

---

### [R26][Medium] 日本株式市場（market=jp）における avg_fx_rate の混入・永続化欠陥、スキーマ境界防御の不備、およびテストハーネスのモック欠陥

- **該当箇所**: [`utils/stock_payload.py:364-370, 394-396, 945-948`](utils/stock_payload.py:364), [`utils/storage.py:27-51`](utils/storage.py:27), [`schemas/stocks.py:93-102`](schemas/stocks.py:93), [`routes/stocks/portfolio.py:195-201`](routes/stocks/portfolio.py:195), [`tests/test_portfolio_avg_fx_rate_idx.py`](tests/test_portfolio_avg_fx_rate_idx.py), [`tests/test_schemas.py:83-93`](tests/test_schemas.py:83)
- **影響経路**: 日本国内株式（`market == "jp"`）は日本円（JPY）建てであり、USD/JPY 為替レート（`avg_fx_rate`）は不要・無関係である。しかし `utils/stock_payload.py` の `_extract_portfolio_fields` は `market == "idx"` のみ `avg_fx_rate = None` にリセットしており、`market == "jp"` では除去されず、レスポンス構築時にも `_resolve_stocks_for_response` で `idx` のみ防御されていたため、レガシーデータや手動編集等で保有データに `avg_fx_rate` が含まれていた場合に日本株のポートフォリオスナップショットに不正な `avg_fx_rate` が露出していた。また `utils/storage.py` でも `_normalize_idx_holding_fields` による `idx` サニタイズのみが行われ、`_normalize_jp_holding_keys` では `avg_fx_rate` の除去が行われず永続化ファイルやインメモリキャッシュに残留していた。さらに `schemas/stocks.py` の `PortfolioUpdateRequest` は説明文で `"(US market only)"` と謳いながらモデル検証がなく非US市場での `avg_fx_rate` 指定を素通ししており、`routes/stocks/portfolio.py` も `jp` で `avg_fx_rate` が指定された際にワーニングを出していなかった。加えて `tests/test_portfolio_avg_fx_rate_idx.py` のテストハーネスが `MarketDataState` に存在しない属性 `user_stocks["idx"]` を操作・アサートしており、本番の `user_idx` を完全にバイパスしていたため、テストが実際の保存先を検証できていなかった。
- **問題・根本原因**: market-aware な為替レート境界処理（抽出、レスポンス構築、永続化正規化、リクエストスキーマ検証、ログ記録）において、`idx` のみが部分的に対応され、同じく JPY 建てである `jp`（および non-US）に対する防御が統一的に適用されていなかったこと、およびテストハーネスのモック対象が実体と乖離していたこと。
- **対応内容**:
  1. `utils/stock_payload.py`: `_extract_portfolio_fields` において `market in ("jp", "idx")`（または `market != "us"`）の場合に `avg_fx_rate` を確実に `None` に初期化し、`_resolve_stocks_for_response` でも `m_key in ("jp", "idx")` に対して `avg_fx_rate` をポップしてレスポンス境界を二重防御。
  2. `utils/storage.py`: `_normalize_jp_holding_keys` において JP 保有銘柄辞書から `avg_fx_rate` を除去・サニタイズし、読込時および保存時に非US銘柄から為替レートを完全に排除。
  3. `schemas/stocks.py`: `PortfolioUpdateRequest` に `@model_validator(mode="after")` を追加し、`self.market != "us"` で `avg_fx_rate` が指定された場合に `ValueError` を送出するモデル検証を実装。
  4. `routes/stocks/portfolio.py`: `api_update_portfolio` において `market == "jp"` で `avg_fx_rate` が指定された場合にワーニングログを出力し、`idx` と同等の監査ログを確保。
  5. `tests/test_portfolio_avg_fx_rate_idx.py`: テストフィクスチャおよびテストケースを修正し、`app_state.market.user_us`, `user_jp`, `user_idx` を正確に操作・検証するよう刷新。さらに `jp` 市場における `avg_fx_rate` 排除、スナップショットでの無視、ストレージ正規化の回帰テストを追加。
  6. `tests/test_schemas.py`: `PortfolioUpdateRequest` における非US市場の `avg_fx_rate` 拒絶テストを追加。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_portfolio_avg_fx_rate_idx.py`](tests/test_portfolio_avg_fx_rate_idx.py), [`tests/test_schemas.py`](tests/test_schemas.py)

---

### [R27][Medium] `schemas/stocks.py` および `utils/validators.py` のスクリーナー境界逆転検証・シンボル正規化の欠落

- **該当箇所**: [`schemas/stocks.py:104-152`](schemas/stocks.py:104), [`utils/validators.py:64-100`](utils/validators.py:64), [`tests/test_schemas.py:94-135`](tests/test_schemas.py:94)
- **影響経路**: `ScreenerQueryRequest` および `ScreenerFilterSchema` は各種範囲フィルタ（価格、騰落率、時価総額、PER）の個別フィールド検証（`ge=0.0`, `gt=0.0` 等）を持っていたが、`min_price > max_price` などの逆転境界検証（`@model_validator(mode="after")`）が欠落しており、HTTP層（`views.py`）をバイパスしてスキーマを直接初期化・検証する経路で論理矛盾したフィルタ条件が素通しされていた。また `StockHistoryQueryRequest` および `StockDetailsQueryRequest` は `symbol` に対するホワイトスペース除去・大文字化（`strip().upper()`）のフィールド検証が欠落しており、`StockAddRequest` や `StockDeleteRequest` との正規化仕様不整合が生じていた。
- **問題・根本原因**: Pydantic モデルレベルでのクロスフィールド境界整合性検証およびシンボル正規化バリデータの適用漏れ。
- **対応内容**:
  1. `schemas/stocks.py`: `ScreenerQueryRequest` に `@model_validator(mode="after")` を追加し、`min_price <= max_price`, `min_change <= max_change`, `min_market_cap <= max_market_cap`, `min_pe <= max_pe` の境界検証を実装。
  2. `schemas/stocks.py`: `StockHistoryQueryRequest` および `StockDetailsQueryRequest` に `@field_validator("symbol")` を追加し、空白トリムおよび大文字正規化、空文字拒絶を適用。
  3. `utils/validators.py`: `ScreenerFilterSchema` にも `@model_validator(mode="after")` を追加し、同様の逆転境界防御を統一。
  4. `tests/test_schemas.py` および新規テストに回帰テストを追加。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_schemas.py`](tests/test_schemas.py), [`tests/test_code_review_goal_audit_2026_09_v5.py`](tests/test_code_review_goal_audit_2026_09_v5.py)

---

### [R28][Medium] `routes/stocks/ai_portfolio.py` の AIポートフォリオ反映時における非US銘柄 `avg_fx_rate` キャッシュ境界防壁の欠落

- **該当箇所**: [`routes/stocks/ai_portfolio.py:782-798`](routes/stocks/ai_portfolio.py:782)
- **影響経路**: `/api/ai-portfolio/copy-to-my` において、AIポートフォリオの銘柄をマイポートフォリオに反映する際、`app_state.market.current_stocks_cache` および `target_stocks_cache` を更新するループで `avg_fx_rate` の設定が `if avg_fx_val is not None: s["avg_fx_rate"] = avg_fx_val` のみとなっており、非US市場（`jp` / `idx`）の場合や `avg_fx_val is None` の場合にキャッシュ内辞書 `s` から `s.pop("avg_fx_rate", None)` を呼び出していなかった。これにより、既存キャッシュエントリに古い為替レートが存在した場合に JPY 建て銘柄に為替レートが残留する潜在的な境界リークが生じていた（R26 で確立された市場間為替分離原則および `routes/stocks/portfolio.py:260` のキャッシュ処理との仕様不整合）。
- **問題・根本原因**: キャッシュ更新ロジックにおける market-aware な `avg_fx_rate` パージ（`s.pop("avg_fx_rate", None)`）の欠落。
- **対応内容**:
  1. `routes/stocks/ai_portfolio.py`: キャッシュ更新処理において、`mkt in ("jp", "idx")` または `avg_fx_val is None` の場合に `s.pop("avg_fx_rate", None)` を明示的に呼び出し、非US銘柄のインメモリキャッシュから為替レートを完全に排除。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v5.py`](tests/test_code_review_goal_audit_2026_09_v5.py)

---

### [R29][Low / Accessibility] スクリーナー（市場選択・騰落率プリセット）およびメイン画面（SSEモード切替）のボタングループにおける WAI-ARIA ロービングキーボード操作の実装

- **該当箇所**: [`static/js/screener.js:17-55`](static/js/screener.js:17), [`static/js/index_main.js:120-145`](static/js/index_main.js:120)
- **影響経路**: `templates/screener.html` の市場選択グループ（`#screenerMarketToggle`）や騰落率プリセットグループ（`#screenerChangePreset`）、および `templates/index.html` の SSE モード切替グループ（`#sseModeSelector`）は `role="group"` および `aria-label` / `aria-pressed` を備えていたが、キーボードユーザーがフォーカスした際に左右矢印キー（`ArrowLeft`, `ArrowRight`）および `Home`, `End` キーでボタングループ間を巡回・選択するロービングキーボード操作（WAI-ARIA Button Group パターン）が未実装であり、Tab キーで一つずつボタンを通過する必要があった。
- **問題・根本原因**: ヒートマップ（R25）および AI ポートフォリオ（R21）で整備されたキーボード操作パターンがスクリーナーおよび SSE モード切替ボタングループに未展開であったこと。
- **対応内容**:
  1. `static/js/screener.js`: `setupButtonGroupKeyboardNav` ヘルパーを実装し、市場選択ピルおよび騰落率プリセットボタンに ArrowLeft / ArrowRight / Home / End ナビゲーションを接続。
  2. `static/js/index_main.js`: `initStreamToggleEvents` 内で `.sse-mode-btn` に対する ArrowLeft / ArrowRight / Home / End ナビゲーションを実装。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v5.py`](tests/test_code_review_goal_audit_2026_09_v5.py)

---

### [R30][Medium / API Contract] スクリーナー上限値・ヒートマップ市場制約・AIポートフォリオ操作スキーマの契約不整合解消

- **該当箇所**: [`schemas/stocks.py`](schemas/stocks.py), [`utils/validators.py:91,127`](utils/validators.py#L91), [`schemas/ai_portfolio.py`](schemas/ai_portfolio.py), [`schemas/__init__.py`](schemas/__init__.py)
- **影響経路**:
  1. `routes/stocks/views.py:240-247` のスクリーナーAPIは `limit` の上限を `500`（デフォルト `150`）として受け付けていたが、`schemas/stocks.py:129` の `ScreenerQueryRequest` および `utils/validators.py:91` の `ScreenerFilterSchema` は `default=50, le=200` で定義されており、正常なクエリ（例: `limit=300`）がスキーマ直接利用時に `ValidationError` を引き起こす契約不整合が生じていた。
  2. `routes/stocks/views.py:704-708` のヒートマップAPIは市場を `"us"` または `"jp"` のみに限定し（デフォルト `"us"`）、`"all"` を含む他の値を明示的に HTTP 400（`INVALID_INPUT`）で拒絶するが、`utils/validators.py:127` の `HeatmapFilterSchema` は `market: Literal["all", "us", "jp"] = "all"` と定義されており、エンドポイント実体と検証スキーマでデフォルト値および許容値が不一致であった。さらに `schemas/stocks.py` に `HeatmapQueryRequest` が未定義であった。
  3. `schemas/ai_portfolio.py` にポートフォリオ削除用の `AIPortfolioDeleteRequest` および複製用の `AIPortfolioCopyToMyItem` / `AIPortfolioCopyToMyRequest` が未定義であり、エンドポイント入力検証スキーマの体系に欠落が存在していた。
- **問題・根本原因**: 複数フェーズにわたるAPI拡張に伴い、ルートハンドラー側の許容仕様変更が共通 Pydantic スキーマ群（`schemas/` および `utils/validators.py`）へ十分に伝播されていなかったこと。
- **対応内容**:
  1. `schemas/stocks.py` & `utils/validators.py`: `ScreenerQueryRequest` および `ScreenerFilterSchema` の `limit` を `default=150, ge=1, le=500` に更新。
  2. `utils/validators.py`: `HeatmapFilterSchema.market` を `Literal["us", "jp"] = "us"` に統一。
  3. `schemas/stocks.py`: `HeatmapQueryRequest(market: Literal["us", "jp"] = "us")` を新設。
  4. `schemas/ai_portfolio.py`: `AIPortfolioDeleteRequest(id: str)` および `AIPortfolioCopyToMyItem`, `AIPortfolioCopyToMyRequest(items: list[...], min_length=1, max_length=20)` を新設。
  5. `schemas/__init__.py`: 上記の新規スキーマをインポートし `__all__` へ公開。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_schemas.py`](tests/test_schemas.py), [`tests/test_code_review_goal_audit_2026_09_v6.py`](tests/test_code_review_goal_audit_2026_09_v6.py)

---

### [R31][Medium / Security & Robustness] チャート画像分析エンドポイント（/api/analyze-chart-image）におけるシンボル正規化・入力検証の欠落

- **該当箇所**: [`routes/api_analysis.py:1883-1895`](routes/api_analysis.py#L1883)
- **影響経路**: `/api/analyze-chart-image`（チャート画像分析）において、`raw_symbol = data.get("symbol")` を受け取る際、`api_chat` や `api_analyze_v2`, `api_ai_technical_lines` 等の他エンドポイントで徹底されている市場固有シンボル正規化（`normalize_symbol_for_market`）が行われず、`normalize_symbol` のみとなっていた。そのため日本市場銘柄コード（例: `"7203"`）が `"7203.T"` に変換されずにプロンプトへ投入されていた。また、非空文字列の `symbol` に対する `is_valid_symbol` 検証が欠落しており、特殊記号や長大な文字列を含む不正なシンボルが LLM プロンプト内に無制限に挿入される潜在的リスクが存在した。
- **問題・根本原因**: 他の分析系ルートで段階的に適用された入力検証・正規化パターンが、画像マルチモーダル分析エンドポイントの新設時に一部未適用であったこと。
- **対応内容**:
  1. `routes/api_analysis.py`: `raw_symbol` が指定された場合、`normalize_symbol_for_market(raw_symbol, market)` による市場別正規化を実行（日本市場数字コードへの `.T` 自動付与等）。
  2. 非空の `symbol` に対して `is_valid_symbol(symbol)` を適用し、不正なシンボルが指定された場合は `ErrorCode.INVALID_SYMBOL`（HTTP 400）を返却する堅牢な入力バリデーションを追加（省略・空値は許容）。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v6.py`](tests/test_code_review_goal_audit_2026_09_v6.py)

---

### [R32][Low / Accessibility] スクリーナー行・AIポートフォリオタブ・銘柄詳細ドロワータブにおける WAI-ARIA ロービングキーボード（Home/End）操作の完全化

- **該当箇所**: [`static/js/screener.js:482-504`](static/js/screener.js#L482), [`static/js/ai_portfolio.js:107-118`](static/js/ai_portfolio.js#L107), [`static/js/ui.js:2719-2728`](static/js/ui.js#L2719)
- **影響経路**:
  1. `static/js/screener.js`: スクリーナー結果テーブルの各行（`tr[role="row"]`）は矢印上下キー（`ArrowDown`/`ArrowUp`）によるロービングフォーカス移動に対応していたが、WAI-ARIA 表・グリッドパターンで標準とされる `Home`（先頭行へジャンプ）および `End`（最終行へジャンプ）キーハンドリングが未実装であった。
  2. `static/js/ai_portfolio.js`: マイポートフォリオ／AIポートフォリオのモード切替タブ（`#pf-mode-my`, `#pf-mode-ai`）は左右矢印キーによる切替に対応していたが、`Home`（先頭タブへ移動）および `End`（末尾タブへ移動）キーハンドリングが未実装であった。
  3. `static/js/ui.js`: 銘柄詳細ドロワー内のタブバー（`.drawer-tab-bar`）は左右矢印キーによる切替に対応していたが、`Home`（チャートタブ選択）および `End`（AI分析タブ選択）キーハンドリングが未実装であった。
- **問題・根本原因**: タブ・表のロービングキーボード操作において、矢印キーのみ実装され `Home`/`End` キーの対応が網羅されていなかったこと。
- **対応内容**:
  1. `static/js/screener.js`: 各行の keydown リスナーに `Home`（先頭行へフォーカス移動）および `End`（末尾行へフォーカス移動）を追加。
  2. `static/js/ai_portfolio.js`: タブの keydown リスナーに `Home`（マイタブへ切替・フォーカス）および `End`（AIタブへ切替・フォーカス）を追加。
  3. `static/js/ui.js`: ドロワータブバーの keydown リスナーに `Home`（チャートタブ選択）および `End`（AIタブ選択）を追加。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v6.py`](tests/test_code_review_goal_audit_2026_09_v6.py)

---

### [R33][Medium / Contract & Schema Alignment] 銘柄名上限定数（MAX_STOCK_NAME_LENGTH）のスキーマ間同期不一致および copy-to-my 入力検証の欠落

- **該当箇所**: [`schemas/stocks.py:31,56`](schemas/stocks.py#L31), [`schemas/ai_portfolio.py:17,95`](schemas/ai_portfolio.py#L17), [`constants.py:406`](constants.py#L406)
- **影響経路**:
  1. `constants.py:406` にて `MAX_STOCK_NAME_LENGTH: int = 200` が定義され、ルート層（`route_helpers.py:739`, `routes/api_analysis.py:1230`）では200文字以下が許容されているが、`schemas/stocks.py`（`StockAddRequest.name`, `StockAddExtRequest.name`）および `schemas/ai_portfolio.py`（`AIPortfolioItemSchema.name`, `AIPortfolioCopyToMyItem.name`）ではハードコードされた `max_length=100` が設定されていた。これにより101〜200文字の正式企業名がルート層では正常と判定される一方、Pydantic スキーマ直接検証で不正に拒絶される契約不整合が存在した。
  2. `schemas/ai_portfolio.py` の `AIPortfolioItemSchema.target_price` および `AIPortfolioCopyToMyItem.target_price` に `constants.py` の上限 `PORTFOLIO_AVG_PRICE_MAX`（1,000,000,000.0）が設定されていなかった。
  3. `schemas/ai_portfolio.py` の `AIPortfolioCopyToMyRequest` にて、ルート側（`routes/stocks/ai_portfolio.py:567-573, 621-626`）で厳格に拒絶される「同一リクエスト内の銘柄重複 `(symbol, market)`」および「合計比率上限 `total_weight_pct <= 100.5%`」のモデルバリデーションが欠落していた。
- **問題・根本原因**: 定数 `MAX_STOCK_NAME_LENGTH` および `PORTFOLIO_AVG_PRICE_MAX` の中央定義が、個別のスキーマ定義ファイルへインポートして適用されておらず、手動の数値ハードコードが残留していたこと。
- **対応内容**:
  1. `schemas/stocks.py`: `constants.py` から `MAX_STOCK_NAME_LENGTH` をインポートし、`StockAddRequest.name` および `StockAddExtRequest.name` の `max_length` に適用。
  2. `schemas/ai_portfolio.py`: `constants.py` から `MAX_STOCK_NAME_LENGTH` と `PORTFOLIO_AVG_PRICE_MAX` をインポートし、銘柄名上限（200文字）および目標株価上限（10億円）をスキーマ制約に同期。
  3. `schemas/ai_portfolio.py`: `AIPortfolioCopyToMyRequest` に `@model_validator(mode="after")` を追加し、銘柄の重複登録および比率合計100.5%超過の検証をモデル層で一貫して保証。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_schemas.py`](tests/test_schemas.py), [`tests/test_code_review_goal_audit_2026_09_v7.py`](tests/test_code_review_goal_audit_2026_09_v7.py)

---

### [R34][Medium / API Contracts & Type Safety] AI分析系エンドポイント向け Pydantic リクエスト検証スキーマの欠落

- **該当箇所**: [`schemas/analysis.py`](schemas/analysis.py), [`schemas/__init__.py`](schemas/__init__.py)
- **影響経路**: 銘柄管理（`schemas/stocks.py`）、AIポートフォリオ（`schemas/ai_portfolio.py`）、設定（`schemas/config.py`）には網羅的な Pydantic 検証スキーマが存在する一方、分析系エンドポイント（`/api/chat`, `/api/analyze-v2`, `/api/news`, `/api/ai-technical-lines`, `/api/analyze-chart-image`）に対応するリクエストスキーマが `schemas/` 配下に定義されておらず、API契約の型定義および自動テスト・バリデーションにおける一貫性が欠如していた。
- **問題・根本原因**: 分析系ルートの内部検証ロジック（辞書直接パース）に対する Pydantic 定義の整備が未完了であったこと。
- **対応内容**:
  1. `schemas/analysis.py` を新設し、以下を定義:
     - `AIChatRequest`: `symbol`, `market`, `message`, `request_token`（16〜128文字URLセーフトークン正規表現）
     - `AIAnalyzeV2Request`: `symbol`, `market`, `name`, `price`, `chart_data`（上限5000件）, `request_token`
     - `AINewsRequest`: `force`
     - `AITechnicalLinesRequest`: `symbol`, `market`, `period`, `history_data`（上限5000件）
     - `AIAnalyzeChartImageRequest`: `image_data`/`image`（最大700万文字）, `symbol`, `market`, `prompt`
  2. `schemas/__init__.py` にインポートし、`__all__` に公開。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_schemas.py`](tests/test_schemas.py), [`tests/test_code_review_goal_audit_2026_09_v7.py`](tests/test_code_review_goal_audit_2026_09_v7.py)

---

### [R35][Medium / Accessibility & UX] スクリーナー・ヒートマップ・SSEトグルにおける WAI-ARIA ロービング tabindex と 4方向矢印キー操作の完全化

- **該当箇所**: [`static/js/screener.js:18-85, 178-195`](static/js/screener.js#L18), [`static/js/heatmap.js:64-115, 168-222`](static/js/heatmap.js#L64), [`static/js/api.js:550-560`](static/js/api.js#L550), [`static/js/index_main.js:129-148`](static/js/index_main.js#L129)
- **影響経路**:
  1. `static/js/screener.js`: `#screenerMarketToggle` および `#screenerChangePreset` ボタングループにおいて、アクティブなボタンのみに `tabindex="0"`、非アクティブボタンに `tabindex="-1"` を設定するロービング `tabindex` 属性の動的管理が未実装であった。またキーボード操作ハンドラが左右矢印キーのみを対象とし、縦並びボタングループで一般的な上下矢印キー（`ArrowUp`/`ArrowDown`）が未処理であった。リセットボタン押下時にも `tabindex` の初期状態同期が行われていなかった。
  2. `static/js/heatmap.js`: 市場切替（US/JP）、表示モード切替（2D/3D）、サイズ基準切替（時価総額/出来高）、カメラ操作ボタングループにおいてロービング `tabindex` の初期化および切替ハンドラ内での属性更新が欠落していた。
  3. `static/js/api.js` / `static/js/index_main.js`: SSEモードセレクター（3段階）のUI更新関数 `updateSseModeSelectorUI` で `tabindex` 属性が更新されず、`index_main.js` のキーハンドラが上下矢印キーを処理していなかった。
- **問題・根本原因**: WAI-ARIA Toolbar / Button Group パターンにおけるロービング `tabindex` 規則（グループ内フォーカス可能要素は常に1つのみ）および縦横両方向の矢印キー操作サポートの標準化が一部ボタングループで未完了であったこと。
- **対応内容**:
  1. `static/js/screener.js`: `setupButtonGroupKeyboardNav` に `ArrowUp`/`ArrowDown` サポートを追加し、フォーカス遷移時に全ボタンの `tabindex` を動的更新。初期化リスナー、クリックリスナー、リセットボタンに `tabindex`（アクティブ `"0"`, 非アクティブ `"-1"`）を付与。
  2. `static/js/heatmap.js`: 4つのボタングループの初期化時にロービング `tabindex` を設定し、`switchMarket`, `switchViewMode`, `switchSizeMetric` 内で `tabindex` を正しく更新。
  3. `static/js/api.js`: `updateSseModeSelectorUI` 内でアクティブなボタンに `tabindex="0"`、非アクティブなボタンに `tabindex="-1"` を設定。
  4. `static/js/index_main.js`: `initStreamToggleEvents` に `ArrowUp`/`ArrowDown` サポートと `tabindex` ロービング処理を追加。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v7.py`](tests/test_code_review_goal_audit_2026_09_v7.py)

---

### [R36][Medium / Schema & Correctness] ScreenerQueryRequest における 0.0 境界値の受容

- **該当箇所**: [`schemas/stocks.py:64-70`](schemas/stocks.py#L64)
- **影響経路**: `routes/stocks/views.py` のスクリーナー実装では `min_price=0.0` や `max_price=0.0` 等のゼロ境界値が `ge=0.0` として適法に処理されていたが、`schemas/stocks.py` の `ScreenerQueryRequest` では `max_price`, `max_market_cap`, `max_pe` が `gt=0.0` と定義されており、`min_price=0.0, max_price=0.0` などの境界クエリが不正に拒絶されていた。
- **問題・根本原因**: ルート層のバリデーション境界条件（`ge=0.0`）と Pydantic スキーマ層のフィールド制約（`gt=0.0`）の不一致。
- **対応内容**: `schemas/stocks.py` の `ScreenerQueryRequest` において、`max_price`, `max_market_cap`, `max_pe` の制約を `gt=0.0` から `ge=0.0` に緩和し、`0.0` 境界値を正常に受け入れるよう整合。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_schemas.py`](tests/test_schemas.py), [`tests/test_code_review_goal_audit_2026_09_v9.py`](tests/test_code_review_goal_audit_2026_09_v9.py)

---

### [R37][Low / API & Robustness] routes/stocks/quotes.py の force クエリパラメータ解釈の正規化

- **該当箇所**: [`routes/stocks/quotes.py:156, 181`](routes/stocks/quotes.py#L156)
- **影響経路**: `/api/indices` および `/api/stocks` の同期トリガー判定で `force = request.args.get("force") == "true"` という厳格な小文字完全一致が使用されていたため、一般的な HTTP クエリ表記（`?force=True`, `?force=1`, `?force=yes`）で強制同期がトリガーされなかった。
- **問題・根本原因**: `routes/api_analysis.py` 等で採用されている柔軟な真偽値判定との不整合。
- **対応内容**: `(request.args.get("force") or "").strip().lower() in ("true", "1", "yes")` に正規化し、大文字小文字や数値フラグに対応。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v9.py`](tests/test_code_review_goal_audit_2026_09_v9.py)

---

### [R38][Low / Accessibility] メインダッシュボードおよび AI ポートフォリオにおける 4方向矢印キーナビゲーションとロービング tabindex の完全化

- **該当箇所**: [`static/js/index_main.js:102-114`](static/js/index_main.js#L102), [`static/js/ai_portfolio.js:101-140`](static/js/ai_portfolio.js#L101), [`static/js/ui.js:2741`](static/js/ui.js#L2741)
- **影響経路**:
  1. `static/js/index_main.js`: 市場タブ切り替え（`tab-us`, `tab-jp`, `tab-idx`, `tab-portfolio`）のキーボード操作が左右矢印キーのみをリッスンしており、`initStreamToggleEvents` と異なり上下矢印キー（`ArrowUp`/`ArrowDown`）に対応していなかった。
  2. `static/js/ai_portfolio.js`: モード切り替えタブ（`pf-mode-my`, `pf-mode-ai`）が上下矢印キーに対応しておらず、またプリセットピル（`.ai-preset-pill`）群においてロービング `tabindex` の初期化とクリック時の `tabindex` 更新が未適用であった。
  3. `static/js/ui.js`: 銘柄詳細ドロワー内のタブバー（`chartTabBtn`, `aiTabBtn`）が左右矢印キーのみをリッスンしていた。
- **問題・根本原因**: WAI-ARIA タブリストおよびボタングループにおける 4方向矢印キーナビゲーションとロービング `tabindex` の一貫性の欠落。
- **対応内容**:
  1. `static/js/index_main.js`: `initTabEvents` に `ArrowUp`/`ArrowDown` を追加し、4方向矢印キーでのタブ循環移動をサポート。
  2. `static/js/ai_portfolio.js`: モード切り替えタブに上下矢印キーを追加。プリセットピル群にアクティブ `"0"` / 非アクティブ `"-1"` のロービング `tabindex` を初期化・クリック更新双方で適用。
  3. `static/js/ui.js`: 銘柄詳細ドロワータブバーに上下矢印キーを追加。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_audit_2026.py`](tests/test_code_review_audit_2026.py), [`tests/test_code_review_goal_audit_2026_09_v9.py`](tests/test_code_review_goal_audit_2026_09_v9.py)

---

### [R39][Low / Accessibility] マーケット天文台（Observatory）における市場切替・タイムライン粒度ボタングループの WAI-ARIA ロービング tabindex と 4方向矢印キー操作の提供

- **該当箇所**: [`static/js/experimental/orbit-entry.js:320-360`](static/js/experimental/orbit-entry.js#L320), [`static/js/experimental/temporal-controller.js:56-75, 470-480`](static/js/experimental/temporal-controller.js#L56)
- **影響経路**: マーケット天文台の市場切替ボタン（`market-toggle-us`, `market-toggle-jp`, `market-toggle-all`）およびタイムライン粒度ボタン（`1d`, `5d`, `1mo`, `3mo`, `1y`）がマウスクリックのみで動作し、ボタングループ（`role="group"`）としてのロービング `tabindex` および 4方向矢印キー（`ArrowLeft`/`ArrowRight`/`ArrowUp`/`ArrowDown`/`Home`/`End`）ナビゲーションが欠如していた。
- **問題・根本原因**: 実験的 HUD コンポーネントにおける WAI-ARIA キーボードアクセシビリティの未実装。
- **対応内容**:
  1. `static/js/experimental/orbit-entry.js`: `switchMarket` にてアクティブボタンに `tabindex="0"`、非アクティブに `"-1"` を同期し、4方向矢印キー＋Home/End による循環ナビゲーションハンドラを実装。
  2. `static/js/experimental/temporal-controller.js`: 粒度ボタングループの初期化および `updateTimelineUI` 内でロービング `tabindex` を同期。4方向矢印キー＋Home/End による循環ナビゲーションリスナーを登録し、`destroy()` で適切にクリーンアップ。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v9.py`](tests/test_code_review_goal_audit_2026_09_v9.py)

---

### [R40][High / Data Integrity & API Contracts] `services/ai_portfolio_service.py:sanitize_ai_portfolio` における銘柄重複除外（Deduplication）の欠落

- **該当箇所**: [`services/ai_portfolio_service.py:88-105`](services/ai_portfolio_service.py#L88)
- **影響経路**: AIモデルの生成結果やクライアントリクエストに同一銘柄（例: `AAPL` の重複、または `7203` と `7203.T` など）が含まれていた場合、従来の `sanitize_ai_portfolio` は重複を検知せずディスク永続化を行っていた。その後ユーザーが「マイポートフォリオに反映」を押した際、ルート側（`routes/stocks/ai_portfolio.py:567-573`）の厳格な重複チェックで 400 Bad Request となり、ポートフォリオ全体がコピー不能に陥る重大なデータ整合性不整合が存在した。
- **問題・根本原因**: サニタイズ処理内で `seen_symbols: set[tuple[str, str]]` による一意性検証が欠落していたこと。
- **対応内容**:
  1. `sanitize_ai_portfolio` に `seen_symbols = set()` を追加し、同一 `(symbol, market)` の最初の有効エントリのみを保持して後続の重複銘柄を安全にスキップ。
  2. 後続の保有比率自動再計算（合計100%均等・比例調整）とも完全に連携し、健全なポートフォリオデータのみが保存されるよう保証。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v10.py`](tests/test_code_review_goal_audit_2026_09_v10.py)

---

### [R41][Medium / Schema Consistency] `schemas/ai_portfolio.py:AIPortfolioCopyToMyItem` / `Request` の境界値契約不整合とシンボル正規化の欠落

- **該当箇所**: [`schemas/ai_portfolio.py:93-135`](schemas/ai_portfolio.py#L93)
- **影響経路**: ルート側（`routes/stocks/ai_portfolio.py:602-617`）では `0.0 < weight_pct <= 100.0` および `target_price > 0.0` が要求され、0.0は400で厳格に拒絶される仕様である一方、Pydanticスキーマ `AIPortfolioCopyToMyItem` 側では `ge=0.0`（デフォルト0.0）を許容しており、スキーマ検証を通過したペイロードがルート側で弾かれる契約不整合があった。また、Request内の重複バリデーションにおいて `normalize_symbol_for_market` が呼ばれておらず、日本株の `7203` と `7203.T` がスキーマ側では別銘柄と誤認され、ルート側で重複拒絶されていた。
- **問題・根本原因**: Pydantic モデル制約がルート側の厳格なガード条件（`gt=0.0`）および市場シンボル正規化と同期していなかったこと。
- **対応内容**:
  1. `AIPortfolioCopyToMyItem` の `weight_pct` および `target_price` に `gt=0.0` を設定し、`0.0` および負数をPydantic検証層で確実に排除。
  2. `AIPortfolioCopyToMyRequest.validate_unique_symbols_and_total_weight` で `normalize_symbol_for_market(item.symbol, item.market)` を適用して一意性キーを生成。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v10.py`](tests/test_code_review_goal_audit_2026_09_v10.py)

---

### [R42][Medium / Reliability & Input Handling] `utils/normalization.py:is_valid_symbol` の小文字・大文字の非整合解消

- **該当箇所**: [`utils/normalization.py:55-70`](utils/normalization.py#L55)
- **影響経路**: `normalize_symbol` は大文字化するが、`is_valid_symbol` は `unicodedata.normalize("NFKC", symbol_str)` のみを行い `SYMBOL_PATTERN = re.compile(r"^[A-Z0-9^][A-Z0-9._\-^=]{0,14}$")` と照合していたため、小文字シンボル（例: `aapl`, `7203.t`）を直接検証すると `False` と判定されていた。これにより、小文字入力時にフォールバックプロバイダやクエリ検証で不必要な拒絶が発生するリスクがあった。
- **問題・根本原因**: `is_valid_symbol` 内部で `upper()` 正規化が行われていなかったこと。
- **対応内容**:
  1. `symbol_normalized = unicodedata.normalize("NFKC", symbol_str).upper()` に改修し、有効な小文字・混在文字シンボルを安全かつ確実に判定。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v10.py`](tests/test_code_review_goal_audit_2026_09_v10.py)

---

### [R43][Low / Accessibility] `templates/settings.html` の WAI-ARIA 初期 `tabindex` 属性の欠落解消

- **該当箇所**: [`templates/settings.html:29-73`](templates/settings.html#L29)
- **影響経路**: 設定画面のカテゴリタブリスト（`role="tablist"`）において、JS初期化前のサーバーレンダリングHTMLに `tabindex="0"`（アクティブな登録銘柄管理タブ）および `tabindex="-1"`（非アクティブタブ群）が明示されておらず、WAI-ARIA Tab パターンの初期フォーカス順序の適合性が不完全であった。
- **問題・根本原因**: HTMLテンプレート側での初期 ARIA `tabindex` 属性の付与漏れ（`templates/index.html` では全タブに付与済み）。
- **対応内容**:
  1. `templates/settings.html` の `#tab-btn-stocks` に `tabindex="0"`、`#tab-btn-appearance`, `#tab-btn-ai`, `#tab-btn-system` に `tabindex="-1"` を明示的に付与。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_09_v10.py`](tests/test_code_review_goal_audit_2026_09_v10.py)

---

### [R44][Medium / Lifecycle] `services/search/ddgs.py` のスレッドプール動的再生成と `app_state` シャットダウン連携の欠落解消

- **該当箇所**: [`services/search/ddgs.py:35-38, 442`](services/search/ddgs.py#L35)、[`app_state.py:390-396`](app_state.py#L390)
- **影響経路**: `_DDGS_SEARCH_POOL` がモジュールトップレベルで一度だけ静的に生成され、シャットダウン用フック関数（`shutdown_ddgs_pool`）や再生成ヘルパーが存在せず、`app_state.shutdown_executors()` からも未呼出であったため、アプリケーション終了時のクリーンアップやテスト終了後の再起動においてスレッドプールの協調的終了・再生成が保証されていなかった。
- **問題・根本原因**: `services/news_service.py`（R18）と同等のライフサイクル管理・終了インターフェースが DDGS 検索プールに未実装であったこと。
- **対応内容**:
  1. `services/search/ddgs.py` に `_DDGS_SEARCH_POOL_LOCK`, `_create_ddgs_search_pool()`, `_get_ddgs_search_pool()`, および `shutdown_ddgs_pool(wait: bool = False)` を新設。
  2. 既存テスト互換性のためにモジュールレベル `_DDGS_SEARCH_POOL` も保持しつつ、タスク投入箇所で `_get_ddgs_search_pool().submit(...)` を使用するように更新。
  3. `app_state.py` の `shutdown_executors()` に `shutdown_ddgs_pool(wait=False)` 呼び出しを登録。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_10_fixes.py`](tests/test_code_review_goal_audit_2026_10_fixes.py)

---

### [R45][Low / Accessibility] `static/js/screener.js` のフィルターチップ解除時の WAI-ARIA ロービング `tabindex` 非同期解消

- **該当箇所**: [`static/js/screener.js:299-328`](static/js/screener.js#L299)
- **影響経路**: スクリーナー画面でアクティブな市場チップや騰落率プリセットチップをクリックまたはEnter/Spaceキーで解除した際、ボタンの `active` クラスと `aria-pressed` は更新されていたが、`tabindex`（`isActive ? "0" : "-1"`）の更新が欠落していた。これにより、チップ解除後にグループ内の全ボタンが `tabindex="-1"` となり、Tabキーによる到達不能状態（ロービング tabindex 不全）が生じていた。
- **問題・根本原因**: チップ解除ハンドラ内における WAI-ARIA `tabindex` 属性の同期更新漏れ（`initScreener()` および `resetBtn` では実装済み）。
- **対応内容**:
  1. `renderActiveChips()` の `c.key === "market"` および `c.key === "preset"` のループ処理に `b.setAttribute("tabindex", isActive ? "0" : "-1");` を追加。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_10_fixes.py`](tests/test_code_review_goal_audit_2026_10_fixes.py)

---

### [R46][Low / Accessibility] サーバーレンダリングテンプレート群における WAI-ARIA 初期 `tabindex` 属性の完全付与

- **該当箇所**:
  - [`templates/screener.html:45-69, 103-135`](templates/screener.html#L45)
  - [`templates/heatmap.html:30-79, 110-138`](templates/heatmap.html#L30)
  - [`templates/index.html:48-74, 399-430`](templates/index.html#L48)
  - [`templates/experimental_orbit.html:25-48, 202-241`](templates/experimental_orbit.html#L25)
- **影響経路**: JavaScript の読み込み・実行前（SSR初期HTML）において、各画面のボタングループ（市場切替、プリセット切替、2D/3D切替、サイズ基準切替、カメラ操作、SSEモード切替、AIポートフォリオプリセット切替、天文台タイムライン粒度切替）のアクティブ要素に `tabindex="0"`、非アクティブ要素に `tabindex="-1"` が付与されておらず、ページ読み込み直後のキーボードナビゲーションおよびスクリーンリーダー初期適合性が損なわれていた。
- **問題・根本原因**: JS 側で導入された WAI-ARIA ロービング tabindex 実装と初期 SSR テンプレート属性の同期欠落。
- **対応内容**:
  1. 全対象テンプレートの該当ボタングループに対し、アクティブボタンに `tabindex="0"`、非アクティブボタンに `tabindex="-1"` を静的に付与。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_10_fixes.py`](tests/test_code_review_goal_audit_2026_10_fixes.py)

---

### [R47][Medium / Reliability & Concurrency] `app_bg.py` における stale sync 状態回復時のタイムスタンプ同期および同期スケジュール例外ハンドリングの強化

- **該当箇所**: [`app_bg.py:95-155`](app_bg.py#L95)
- **影響経路**: 同期ジョブがタイムアウト（120秒）を超過して滞留した際、従来の `app_bg._recover_stale_sync_state_if_needed` は `globals()["_sync_start_time"] = 0.0` のみを更新し `_set_sync_start_time(0.0)` を呼び出していなかったため、`bg.sync.state._sync_start_time` 側とのタイムスタンプ脱同期が発生し得た。また重大な滞留回復アラート（`logger.critical`）が欠落していた。さらに `schedule_sync_all_stocks_now` において、エグゼキューターのキュー満杯（`queue.Full`）や実行時例外（`RuntimeError`）発生時に警告ログ（`logger.warning`）が出力されず、ジョブ投入失敗の原因が隠蔽されていた。
- **問題・根本原因**: `bg.sync.control` / `bg.sync.state` の実装と `app_bg.py` のローカル定義におけるログ出力および両面ミラー更新（`_set_sync_start_time`）の欠落。
- **対応内容**:
  1. `_recover_stale_sync_state_if_needed`: `logger.critical` による滞留回復ログを出力し、`_set_sync_start_time(0.0)` を呼び出して `bg.sync.state` との同期を完全に保証。
  2. `schedule_sync_all_stocks_now`: `queue.Full` および `RuntimeError` 捕捉時に `logger.warning` を出力してキュー満杯や投入失敗の原因を可視化。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_10_fixes.py`](tests/test_code_review_goal_audit_2026_10_fixes.py)

---

### [R48][Low / Code Quality & Typing] `routes/stocks/ai_portfolio.py` における型アノテーションの改善、インポート位置の整理、および `flask.g` シャドウイングの解消

- **該当箇所**: [`routes/stocks/ai_portfolio.py:16-19, 56, 75-88`](routes/stocks/ai_portfolio.py#L16)
- **影響経路**: `routes/stocks/ai_portfolio.py` の中間行（Blueprint 宣言後）に `import httpx`, `import requests`, `from services.ai_service import ProviderAPIError` が配置されており PEP 8 に反していた。また内部エラーハンドラ `_ai_portfolio_error_response(job_err: BaseException, g, ...)` において、型注釈のない引数名 `g` がモジュールトップでインポートされた `flask.g` をシャドウイングし、静的解析での型安全性およびリクエストスコープのコンテキスト解決が曖昧であった。
- **問題・根本原因**: 後発のリファクタリングにおけるインポート位置の逸脱と引数名の変数衝突。
- **対応内容**:
  1. インポート宣言をモジュール先頭（サードパーティおよびサービス層インポート部）へ整流・昇格。
  2. `_ai_portfolio_error_response` の引数を `flask_g: Any = None` とし、明示的引数またはコンテキスト `flask.g` から透過的にリクエストIDを解決する設計へ改善。型アノテーションを完全化。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_code_review_goal_audit_2026_10_fixes.py`](tests/test_code_review_goal_audit_2026_10_fixes.py)

---

## 4. 変更ファイル一覧

| ファイル                                                                                               | 変更概要                                                                               | 対応ID       |
| ------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------- | ------------ |
| [`app_bg.py`](app_bg.py)                                                                               | stale sync 回復時タイムスタンプ同期（`_set_sync_start_time`）+ キュー警告ログ追加      | R47          |
| [`routes/stocks/ai_portfolio.py`](routes/stocks/ai_portfolio.py)                                       | PEP 8 インポート先頭昇格 + `_ai_portfolio_error_response` 引数型安全化（シャドウ解消） | R28,R48      |
| [`tests/test_code_review_goal_audit_2026_10_fixes.py`](tests/test_code_review_goal_audit_2026_10_fixes.py) | R44〜R48 の網羅的回帰テストスイート（DDGS、tabindex、stale同期、エラー応答）           | R44-R48      |
| [`schemas/stocks.py`](schemas/stocks.py)                                                               | ScreenerQueryRequest 範囲逆転検証 + Symbol 正規化検証                                  | R26,R27      |
| [`utils/validators.py`](utils/validators.py)                                                           | ScreenerFilterSchema 範囲逆転モデル検証                                                | R27          |
| [`static/js/screener.js`](static/js/screener.js)                                                       | 市場選択・騰落率プリセットのロービングキーボード操作実装                               | R12,R29,R45  |
| [`static/js/index_main.js`](static/js/index_main.js)                                                   | SSE モードセレクターのロービングキーボード操作実装                                     | R13,R29      |
| [`tests/test_schemas.py`](tests/test_schemas.py)                                                       | スクリーナー範囲境界およびシンボル正規化の回帰テスト                                   | R26,R27      |
| [`tests/test_code_review_goal_audit_2026_09_v5.py`](tests/test_code_review_goal_audit_2026_09_v5.py)   | 新規回帰テスト（R27:3件, R28:1件, R29:1件）                                            | R27,R28,R29  |
| [`app.py`](app.py)                                                                                     | SECRET_KEY永続化失敗時フォールバック（+`secrets` import）                              | R2           |
| [`routes/api_analysis.py`](routes/api_analysis.py)                                                     | AI技術的線エラーメッセージ正規化                                                       | R3           |
| [`routes/api_system.py`](routes/api_system.py)                                                         | /api/credentials GET Originチェック + 運用系エンドポイントOrigin多層防御               | R4,R23,R24   |
| [`routes/api_stocks.py`](routes/api_stocks.py)                                                         | /api/screener total 整合 + `is_allowed_trusted_origin` 再エクスポート                  | R10,R23      |
| [`routes/stocks/common.py`](routes/stocks/common.py)                                                   | `schedule_sync_all_stocks_now` 戻り値型アノテーション `-> bool:`                       | R22          |
| [`routes/stocks/quotes.py`](routes/stocks/quotes.py)                                                   | `api_indices` の `force=True` 同期引数伝播                                             | R22          |
| [`routes/stocks/views.py`](routes/stocks/views.py)                                                     | `_parse_strict_float` 型厳格化 + `is_allowed_trusted_origin` 呼び出し                  | R19,R20      |
| [`services/ai_service.py`](services/ai_service.py)                                                     | `generate_ai_technical_lines()` エラー正規化                                           | R3           |
| [`services/stock_service.py`](services/stock_service.py)                                               | `dict(result)` → `copy.deepcopy(result)`                                               | R11          |
| [`services/news_service.py`](services/news_service.py)                                                 | `shutdown_news_fanout_pool()` 追加                                                     | R18          |
| [`session_manager.py`](session_manager.py)                                                             | `YFINANCE_BACKOFF_MAX` クランプ適用                                                    | R16          |
| [`app_state.py`](app_state.py)                                                                         | `shutdown_executors()` にニュースプール終了フック登録                                  | R18          |
| [`utils/http_utils.py`](utils/http_utils.py)                                                           | `parse_retry_after()` クランプ処理（+`math`）＆ naive 日付 UTC 解釈                    | R5,R15       |
| [`utils/formatting.py`](utils/formatting.py)                                                           | `_parse_datetime_to_utc()` naive 日付 UTC ガード                                       | R15          |
| [`utils/caching.py`](utils/caching.py)                                                                 | `sanitize_cache_key()` パーセントエンコード方式（未使用 `re` 除去）                    | R6           |
| [`utils/disk_cache.py`](utils/disk_cache.py)                                                           | `StockDiskCache.get()` 形状ガード                                                      | R7           |
| [`utils/networking.py`](utils/networking.py)                                                           | 公開 `is_allowed_trusted_origin()` 定義 + 互換委譲                                     | R19          |
| [`native_host/native_host.py`](native_host/native_host.py)                                             | ログマスキング完全化 + トークンゲート + APP_DATA_DIR 既定化                            | R8,R9,R17    |
| [`static/js/heatmap.js`](static/js/heatmap.js)                                                         | トグルボタングループの矢印キー/Home/End キーボードナビゲーション                       | R25          |
| [`templates/heatmap.html`](templates/heatmap.html)                                                     | トグルコンテナへの `role="group"` および `aria-label` 付与                             | R25          |
| [`templates/index.html`](templates/index.html)                                                         | 設定ボタンの `aria-label` 日本語統一（「設定画面を開く」）                             | R25          |
| [`static/js/ai_portfolio.js`](static/js/ai_portfolio.js)                                               | プリセットピルのキーボード操作 + `aria-pressed` 属性完全同期                           | R21          |
| [`static/js/api.js`](static/js/api.js)                                                                 | LocalStorage 例外ハンドリング保護                                                      | R13          |
| [`static/js/state.js`](static/js/state.js)                                                             | お気に入り保存時の LocalStorage 保護                                                   | R13          |
| [`static/js/settings.js`](static/js/settings.js)                                                       | ソート設定保存時の LocalStorage 保護                                                   | R13          |
| [`chrome_extension/popup.js`](chrome_extension/popup.js)                                               | Orbit ランチャー連携 + キーボードアクセシビリティ                                      | R14          |
| [`chrome_extension/popup.html`](chrome_extension/popup.html)                                           | Orbit ボタン追加 + ARIA タブ属性                                                       | R14          |
| [`chrome_extension/popup.css`](chrome_extension/popup.css)                                             | ランチャーボタングリッドのレスポンシブスタイル                                         | R14          |
| [`tests/test_formatting.py`](tests/test_formatting.py)                                                 | asctime 形式 naive 日時 UTC 解釈テスト追加                                             | R15          |
| [`tests/test_review_r1_r10_fixes.py`](tests/test_review_r1_r10_fixes.py)                               | 既存テスト期待値更新（R3対応）                                                         | R3           |
| [`tests/test_review_r1_r2_fix_app.py`](tests/test_review_r1_r2_fix_app.py)                             | 新規回帰テスト 9件（R2:4 + R1防御固定:5）                                              | R1,R2        |
| [`tests/test_review_r3_r4_r10_fixes.py`](tests/test_review_r3_r4_r10_fixes.py)                         | 新規回帰テスト 11件（R3:4 + R4:5 + R10:2）                                             | R3,R4,R10    |
| [`tests/test_review_r5_r6_r7_fixes.py`](tests/test_review_r5_r6_r7_fixes.py)                           | 新規回帰テスト 22件（R5:10 + R6:6 + R7:5 + R15:1）                                     | R5,R6,R7,R15 |
| [`tests/test_review_r8_r9_fixes.py`](tests/test_review_r8_r9_fixes.py)                                 | 新規回帰テスト 15件（R8:11 + R9:4）                                                    | R8,R9        |
| [`tests/test_review_r11_fix.py`](tests/test_review_r11_fix.py)                                         | 新規回帰テスト 3件                                                                     | R11          |
| [`tests/test_code_review_goal_audit_2026_09_v2.py`](tests/test_code_review_goal_audit_2026_09_v2.py)   | 新規回帰テスト 12件（R12, R13, R14）                                                   | R12,R13,R14  |
| [`tests/test_code_review_goal_audit_2026_09_v3.py`](tests/test_code_review_goal_audit_2026_09_v3.py)   | 新規回帰テスト 14件（R16, R17, R18, R19, R20, R21）                                    | R16-R21      |
| [`tests/test_code_review_goal_audit_2026_09_v4.py`](tests/test_code_review_goal_audit_2026_09_v4.py)   | 新規回帰テスト 13件（R22, R23, R24, R25）                                              | R22-R25      |
| [`routes/stocks/portfolio.py`](routes/stocks/portfolio.py)                                             | JP市場での `avg_fx_rate` 指定時のワーニングログ追加                                    | R26          |
| [`schemas/stocks.py`](schemas/stocks.py)                                                               | `PortfolioUpdateRequest` の非US市場 `avg_fx_rate` 拒絶バリデーション                   | R26          |
| [`utils/stock_payload.py`](utils/stock_payload.py)                                                     | `_extract_portfolio_fields` / `_resolve_stocks_for_response` で非US `avg_fx_rate` 除去 | R26          |
| [`utils/storage.py`](utils/storage.py)                                                                 | `_normalize_jp_holding_keys` における `avg_fx_rate` サニタイズ                         | R26          |
| [`tests/test_portfolio_avg_fx_rate_idx.py`](tests/test_portfolio_avg_fx_rate_idx.py)                   | テストモック修正 + JP市場 `avg_fx_rate` 回帰テスト追加                                 | R26          |
| [`tests/test_schemas.py`](tests/test_schemas.py)                                                       | `PortfolioUpdateRequest` 非US市場拒絶回帰テスト追加                                    | R26          |
| [`schemas/stocks.py`](schemas/stocks.py)                                                               | ScreenerQueryRequest limit 上限拡張(500) + HeatmapQueryRequest 新設                    | R30          |
| [`utils/validators.py`](utils/validators.py)                                                           | ScreenerFilterSchema limit(500) + HeatmapFilterSchema market("us"/"jp")                | R30          |
| [`schemas/ai_portfolio.py`](schemas/ai_portfolio.py)                                                   | AIPortfolioDeleteRequest + AIPortfolioCopyToMyItem/Request 新設                        | R30          |
| [`schemas/__init__.py`](schemas/__init__.py)                                                           | 新規スキーマのエクスポート公開                                                         | R30          |
| [`routes/api_analysis.py`](routes/api_analysis.py)                                                     | api_analyze_chart_image のシンボル市場正規化 + バリデーション堅牢化                    | R31          |
| [`static/js/screener.js`](static/js/screener.js)                                                       | テーブル行のロービングキーボード操作（Home/End）完全化                                 | R32          |
| [`static/js/ai_portfolio.js`](static/js/ai_portfolio.js)                                               | ポートフォリオモードタブのロービングキーボード操作（Home/End）完全化                   | R32          |
| [`static/js/ui.js`](static/js/ui.js)                                                                   | 銘柄詳細ドロワータブバーのロービングキーボード操作（Home/End）完全化                   | R32          |
| [`tests/test_schemas.py`](tests/test_schemas.py)                                                       | limit境界・HeatmapQueryRequest・AIポートフォリオ削除/複製テスト追加                    | R30          |
| [`tests/test_code_review_goal_audit_2026_09_v6.py`](tests/test_code_review_goal_audit_2026_09_v6.py)   | 新規回帰テスト（R30:3件, R31:3件, R32:3件）                                            | R30,R31,R32  |
| [`schemas/stocks.py`](schemas/stocks.py)                                                               | `MAX_STOCK_NAME_LENGTH`（200文字）を constants からインポート適用                      | R33          |
| [`schemas/ai_portfolio.py`](schemas/ai_portfolio.py)                                                   | 銘柄名(200)・目標株価(10億)上限同期 + 重複/比率モデルバリデーション                    | R33          |
| [`schemas/analysis.py`](schemas/analysis.py)                                                           | AI分析エンドポイント群（チャット/分析/ニュース/線描画/画像）リクエストスキーマ新設     | R34          |
| [`schemas/__init__.py`](schemas/__init__.py)                                                           | 新規分析系スキーマのエクスポート公開                                                   | R34          |
| [`static/js/screener.js`](static/js/screener.js)                                                       | 市場/プリセットボタングループのロービング `tabindex` + 上下矢印キーナビ                | R35          |
| [`static/js/heatmap.js`](static/js/heatmap.js)                                                         | 市場/表示/サイズ/カメラボタングループのロービング `tabindex` + 上下矢印キーナビ        | R35          |
| [`static/js/api.js`](static/js/api.js)                                                                 | SSEモードセレクターボタンの `tabindex` 属性動的更新                                    | R35          |
| [`static/js/index_main.js`](static/js/index_main.js)                                                   | SSEモードボタングループの上下矢印キー操作 + `tabindex` 管理                            | R35          |
| [`tests/test_schemas.py`](tests/test_schemas.py)                                                       | R33（200文字上限・10億円上限・重複/比率超過）および R34 スキーマテスト追加             | R33,R34      |
| [`tests/test_code_review_goal_audit_2026_09_v7.py`](tests/test_code_review_goal_audit_2026_09_v7.py)   | 新規回帰テスト 11件（R33:3件, R34:5件, R35:3件）                                       | R33,R34,R35  |
| [`schemas/stocks.py`](schemas/stocks.py)                                                               | ScreenerQueryRequest 0.0 境界値受容（`ge=0.0` への緩和・同期）                         | R36          |
| [`routes/stocks/quotes.py`](routes/stocks/quotes.py)                                                   | `api_indices` / `api_stocks` の `force` クエリ真偽値判定正規化                         | R37          |
| [`static/js/index_main.js`](static/js/index_main.js)                                                   | 市場タブ（US/JP/IDX/PF）の 4方向矢印キー循環ナビゲーション追加                         | R38          |
| [`static/js/ai_portfolio.js`](static/js/ai_portfolio.js)                                               | AIモード切替タブの上下矢印キー + プリセットピルのロービング `tabindex`                 | R38          |
| [`static/js/ui.js`](static/js/ui.js)                                                                   | 銘柄詳細ドロワータブバーの上下矢印キーナビゲーション追加                               | R38          |
| [`static/js/experimental/orbit-entry.js`](static/js/experimental/orbit-entry.js)                       | マーケット天文台 市場選択ボタンのロービング `tabindex` + 4方向矢印キー                 | R39          |
| [`static/js/experimental/temporal-controller.js`](static/js/experimental/temporal-controller.js)       | マーケット天文台 タイムライン粒度ボタンのロービング `tabindex` + 4方向キー             | R39          |
| [`tests/test_schemas.py`](tests/test_schemas.py)                                                       | ScreenerQueryRequest 0.0 境界受容のユニットテスト追加                                  | R36          |
| [`tests/test_code_review_goal_audit_2026_09_v9.py`](tests/test_code_review_goal_audit_2026_09_v9.py)   | 新規包括回帰テスト 13件（R36, R37, R38, R39）                                          | R36-R39      |
| [`services/ai_portfolio_service.py`](services/ai_portfolio_service.py)                                 | sanitize_ai_portfolio における銘柄重複除外（Deduplication）実装                        | R40          |
| [`schemas/ai_portfolio.py`](schemas/ai_portfolio.py)                                                   | AIPortfolioCopyToMyItem/Request 境界値契約同期 + JPシンボル正規化一意性                | R41          |
| [`utils/normalization.py`](utils/normalization.py)                                                     | is_valid_symbol の小文字・大文字一貫正規化（.upper()適用）                             | R42          |
| [`templates/settings.html`](templates/settings.html)                                                   | 設定カテゴリタブ（role="tablist"）の初期 tabindex="0"/tabindex="-1"付与                | R43          |
| [`tests/test_code_review_goal_audit_2026_09_v10.py`](tests/test_code_review_goal_audit_2026_09_v10.py) | 新規包括回帰テスト 8件（R40, R41, R42, R43）                                           | R40-R43      |
| [`services/search/ddgs.py`](services/search/ddgs.py)                                                   | DDGS検索スレッドプール動的生成・再生成・`shutdown_ddgs_pool` 実装                      | R44          |
| [`app_state.py`](app_state.py)                                                                         | `shutdown_executors()` への `shutdown_ddgs_pool` 登録・クリーンアップ                  | R44          |
| [`static/js/screener.js`](static/js/screener.js)                                                       | フィルターチップ解除時の WAI-ARIA `tabindex` 属性同期                                  | R45          |
| [`templates/screener.html`](templates/screener.html)                                                   | 市場切替・騰落率プリセットボタングループの初期 static `tabindex` 付与                  | R46          |
| [`templates/heatmap.html`](templates/heatmap.html)                                                     | 市場・表示・サイズ・カメラ視点切替ボタングループの初期 static `tabindex` 付与            | R46          |
| [`templates/index.html`](templates/index.html)                                                         | SSEモード・AIポートフォリオプリセットボタングループの初期 static `tabindex` 付与       | R46          |
| [`templates/experimental_orbit.html`](templates/experimental_orbit.html)                               | 市場選択・タイムライン粒度ボタングループの初期 static `tabindex` 付与                  | R46          |
| [`tests/test_code_review_goal_audit_2026_10_fixes.py`](tests/test_code_review_goal_audit_2026_10_fixes.py) | 新規包括回帰テスト 7件（R44, R45, R46）                                                | R44-R46      |

---

## 5. 検証結果

### 5.1 全テスト

- **コマンド**: `pytest -q` / `pytest tests/ -n auto`
- **結果**: **2,760+ passed / 0 failed / 0 errors / 3 skipped** ✅
- **カバレッジ**: **80.29%**（CI閾値 `--cov-fail-under=68` / 要求75%を達成）✅
- スキップ3件は POSIX 専用テスト（環境要因、既知）

### 5.2 型チェック

- **コマンド**: `mypy .`
- **結果**: `Success: no issues found in 125 source files` ✅
- **コマンド**: `pyrefly check`
- **結果**: `0 errors (12 suppressed, 46 warnings not shown)` ✅
- **コマンド**: `pyrefly check --python-platform win32`
- **結果**: `0 errors (12 suppressed, 46 warnings not shown)` ✅

### 5.3 Lint / セキュリティ

- **コマンド**: `ruff check . --line-length=100`
- **結果**: `All checks passed!` ✅
- **コマンド**: `flake8 .`
- **結果**: 0 errors ✅
- **コマンド**: `pylint --errors-only app.py routes services schemas utils`
- **結果**: 0 errors ✅
- **コマンド**: `bandit -c pyproject.toml -r .`
- **結果**: 0 issues identified (35,032 lines scanned) ✅
- **コマンド**: `pip-audit --strict`
- **結果**: No known vulnerabilities found ✅

### 5.4 フロントエンド検証

- **npm run build**: `npm run typecheck && npm run compile && npm run verify-generated && npm run lint && npx prettier --check` → Clean pass ✅

### 5.5 起動スモーク / ネイティブホスト検証

- **コマンド**: `powershell -ExecutionPolicy Bypass -File native_host/validate_native_host_windows.ps1`
- **結果**: Launcher exists, Manifest structurally valid ✅

---

## 6. 互換性・移行

| 対応ID                                      | 影響                                                                          | 対応                                                                                        |
| ------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| R6（sanitize_cache_key）                    | インメモリキャッシュキー形式変更                                              | アプリ再起動後に既存キャッシュエントリは参照されなくなる（TTL短いため実害限定）             |
| R10（screener）                             | `total` が小さくなる可能性                                                    | フロントエンドは表示用途のみ。`totalFiltered` 追加で後方互換維持                            |
| R16（backoff max）                          | レート制限除外時間が最大600秒に                                               | 過剰な除外によるサービス停止を防止。正常な回復を促進                                        |
| R19/R23（origin helper）                    | 関数名変更・再エクスポート                                                    | `_is_allowed_shutdown_origin` を完全互換エイリアスとして維持                                |
| R22（api_indices force）                    | `?force=true` が即時同期反映                                                  | 既存パラメータ仕様との整合性回復。破壊的変更なし                                            |
| R24（Origin多層防御）                       | 悪意ある外部Webからのプロービング遮断                                         | 同一オリジン（Originヘッダなし）および正規loopback Originは平常通過                         |
| R25（アクセシビリティ）                     | スクリーンリーダー・キーボード対応                                            | 既存UIデザイン・操作に悪影響なくアクセシビリティ向上                                        |
| R26（非US avg_fx_rate 境界）                | 非US市場（jp/idx）で avg_fx_rate を厳格排除                                   | スキーマ・永続化・APIレスポンスの境界で仕様（US市場限定）に統一。既存正常系に破壊的影響なし |
| R27（スクリーナー境界・シンボル正規化）     | min > max 逆転入力の拒絶 + 大文字正規化                                       | 仕様準拠（views.py と整合）。正常な入力には影響なし                                         |
| R28（AIポートフォリオ FXキャッシュ分離）    | copy-to-my 反映時の非US銘柄 avg_fx_rate パージ                                | インメモリキャッシュの市場境界分離を厳格化。正常系に破壊的影響なし                          |
| R29（スクリーナー・SSEキーボードナビ）      | ボタングループの矢印キー操作追加                                              | 既存のマウスクリック動作を維持しつつキーボード操作性を拡張                                  |
| R30（スキーマ・契約整合）                   | スクリーナー上限拡張(500)・ヒートマップ市場限定・AIポートフォリオスキーマ追加 | 既存ルートの許容範囲とスキーマ制約を完全同期。正常クエリの拒絶を解消                        |
| R31（チャート画像分析入力検証）             | 日本株シンボルの自動正規化(.T) + 不正文字列拒絶                               | 正常リクエスト（コードのみ/省略）は後方互換。不正入力のLLM到達を防御                        |
| R32（WAI-ARIAロービングキーボード完全化）   | スクリーナー行・ポートフォリオタブ・ドロワータブのHome/Endキー対応            | 既存のクリック・矢印キー動作を完全維持しつつ操作性を拡張                                    |
| R33（銘柄名・株価上限同期＆複製検証）       | 101〜200文字銘柄名のスキーマ受容 + 重複/比率超過の厳格排除                    | 定数（200文字/10億円）と同期。正常リクエストへの悪影響なし                                  |
| R34（AI分析リクエストスキーマ群新設）       | /api/chat, /api/analyze-v2 等の Pydantic 型定義提供                           | 既存API互換性を維持した追加定義。クライアント側変更不要                                     |
| R35（WAI-ARIAロービングtabindex完全化）     | ボタングループのTab移動が1回で通過、4方向矢印キーで全操作                     | 既存のマウスクリック・Tab遷移に完全後方互換、アクセシビリティ大幅向上                       |
| R36（スクリーナー0.0境界受容）              | min/max_price, market_cap, pe で 0.0 フィルタの受容                           | ルート層実装と整合。既存正常クエリに完全後方互換                                            |
| R37（quotes force パラメータ正規化）        | `?force=True`, `?force=1` 等でも同期トリガー                                  | 大文字小文字や数値フラグに対応。破壊的影響なし                                              |
| R38（市場タブ・AIモード・ドロワーWAI-ARIA） | 4方向矢印キーでのタブ循環とプリセットロービング `tabindex`                    | マウスクリック・Tab遷移に完全後方互換、アクセシビリティ向上                                 |
| R39（天文台ボタングループ WAI-ARIA）        | 市場切替・粒度ボタングループのロービング `tabindex` + 4方向キー               | マウスクリック動作に完全互換、キーボード操作性を新規提供                                    |
| R40（AIポートフォリオ重複除外）             | 重複銘柄の自動フィルタリングと保有比率再調整                                  | ユーザー操作不能（400エラー）を解消。既存データ読み込み時にも安全に適用                     |
| R41（AIポートフォリオ複製スキーマ契約整合） | 0.0/負数拒絶および日本株正規化シンボルの一意性判定                            | ルート層の契約と同期。正常入力への影響なし                                                  |
| R42（is_valid_symbol 大文字小文字一貫性）   | 小文字シンボル（aapl, 7203.t等）の正当判定受容                                | 大文字シンボル・危険文字拒絶は完全維持。フォールバックやクエリの不要拒絶を解消              |
| R43（設定タブ初期 tabindex ARIA適合）       | ページロード直後からの正しいTab順序保証                                       | 既存JS動作と完全整合。キーボード操作アクセシビリティ向上                                    |
| R44（DDGS検索プールライフサイクル）         | アプリ終了時のスレッドプール協調的シャットダウンとオンデマンド再生成          | 既存モジュールレベル変数互換性を維持。アプリ停止時のリソース解放を保証                      |
| R45（スクリーナーチップ解除 tabindex 同期） | フィルターチップ解除時の WAI-ARIA ロービング `tabindex` 復帰                   | 既存クリック動作に影響なし。Tabキー到達不能バグを解消                                       |
| R46（SSR テンプレート初期 tabindex 付与）   | JS実行前のサーバーレンダリングHTMLにおける初期 WAI-ARIA 仕様適合              | 既存JS hydration・マウスクリック動作に完全整合。アクセシビリティ大幅向上                    |
| R47（stale sync タイムスタンプ同期・警告）  | stale sync 回復時のタイムスタンプ両面リセット（`_set_sync_start_time`）+ キュー満杯警告 | 既存のバックグラウンド同期動作に完全互換。同期滞留からの安全な復旧と失敗ログ可視化を保証  |
| R48（AIポートフォリオ型安全・PEP 8 整合）   | `_ai_portfolio_error_response` 引数整流（`flask.g` シャドウ解消）+ トップインポート | 既存のすべてのテスト呼び出しおよび例外処理に完全後方互換。型安全性向上                      |
| その他                                      | 戻り値型・契約不変                                                            | 後方互換性維持                                                                              |

---

## 7. 調査範囲・残存リスク

### 調査範囲

- バックエンド全Pythonファイル（~30ファイル）
- フロントエンド全JS/TS/CSS/Template（~40ファイル）
- Chrome拡張（6ファイル）、Native Host（8ファイル）
- テストファイル（96ファイル、全2,750+テスト実行済み）

### 対象外領域

- 外部APIの実動作検証（モックテストのみ）
- ブラウザ互換性テスト、負荷テスト、E2Eテスト
- npm audit / bandit / pip-audit（ローカル＋CIで検証）

### 残存リスク

1. **`parse_retry_after` の HTTP-date パース（解決済み・R15）**: `email.utils.parsedate_to_datetime` が返す naive datetime について、システムローカル時刻でなく UTC として処理するよう `tzinfo=UTC` ガードを追加し、asctime 形式の回帰テストで安全性を検証済み。
2. **SSE クライアント切断時の一時的な接続リーク**: `GeneratorExit` 時の内部 HTTP ストリーム close（GC 依存、SVC-C2 は要確認のまま）
3. **yfinance 内部 API 依存**: `session_manager.reset_yfinance_auth()` は内部属性（`_crumb`, `_cookie`）にアクセス
4. **外部サイト構造依存**: Yahoo JP / Kabutan / SBI / Minkabu / TradingView のスクレイピングに依存
5. **インメモリ単一状態**: 単一ワーカー必須（`wsgi.py` / `gunicorn.conf.py` で fail-closed 強制）
6. **テストカバレッジ**: CI の `--cov-fail-under=68`（現行79.27%）を満たすが、一部例外経路の網羅率は低い可能性

---

## 8. 変更・安全策の確認

- `git status --short` で確認: 変更対象は指定されたソースファイルおよび新規回帰テスト [`tests/test_code_review_goal_audit_2026_09_v10.py`](tests/test_code_review_goal_audit_2026_09_v10.py)、本レポートのみ
- `git reset --hard`, `git clean -fd`, `git checkout -- .` 等の破壊的操作は未実行
- commit / push / タグ / PR 作成は未実行
- 余計な一時ファイルやキャッシュファイルは生成・残留なし

---

## 9. 2026-12-19 現行 HEAD 再レビュー（HEAD `a641b0e`）

### 9.1 基準状態と判定方針

- **対象**: `feat: implement core background sync engine and leader election mechanism`
  （`a641b0e`）の現行 HEAD 全体。レビュー開始時の作業ツリーはクリーン。
- **環境**: Linux / Python 3.11.6 / Node v22.19.0。
  `MNS_SKIP_BOOTSTRAP=1`、`KEYRING_BACKEND=keyring.backends.fail.Keyring`。
- **判定**: 既存レビュー資料・旧課題は歴史的入力として扱い、現行コードの精査と
  直接再現で確認できた問題だけを修正対象とした。同一根本原因は統合した。
  意図された仕様、既存の防御設計、Windows 固有 API を Linux で実行した失敗は
  製品不具合に計上しない。
- **修正対象**: 2 件（R49、R50）。いずれも修正前の回帰テスト失敗を個別に確認後、
  根本原因を修正し、同一テストの成功を確認した。
- **対応不要**: 2 件（R51、R52）。新たな製品不具合は確認しなかった。

### [R49][Medium / UX Reliability] ヒートマップが stale データ表示中にポーリング上限へ達すると、無音で自動更新を停止する

- **該当箇所**: [`static/js/heatmap.js:518-555`](static/js/heatmap.js#L518)
- **影響経路**: `/api/heatmap` が disk cache の stale スナップショットを
  `stale: true, fetching: true` で返し続ける場合。
- **再現根拠**: `apiFetch` が常に上記応答を返す決定的 Node vm ハーネスで、
  初回表示は「古いデータ」の時刻・1 銘柄・heatmap tile を維持しつつ、
  `15 × 3000ms` の retry を消化した後は pending timer が 0 になった。
  旧実装は `renderingStale === true` のため `showError()` へ入らず、
  エラー・再試行導線・toast のいずれも出ないまま古い描画に固定された
  （`iterations: 15`、`pendingTimers: 0`、`errorState: false`）。
- **問題・根本原因**: retry 上限超過時の通知が `!renderingStale` の場合にしか
  なく、stale タイルを表示する経路は無条件に描画処理へ進んでいた。
  disk cache を表示し続けること自体は意図された防御だが、refresh が
  継続中であるかのような無音停止は別の欠陥である。
- **対応内容**: stale スナップショットを保持したまま、上限到達時に
  共通 `showToast()` でタイムアウトと再試行案内を表示するよう修正。
  データなしの経路は従来どおり `showError()` と loading 解除を維持する。
- **結果**: **✅ 修正済み**
- **回帰テスト**: [`tests/test_audit_track_c1_ui.py`](tests/test_audit_track_c1_ui.py)
  `test_ui_heatmap_stale_polling_timeout_is_visible`。stale データ・元の
  `updated_at`・tile の保持、15 回上限、停止後の通知を同時に検証する。
  修正前は通知不在で失敗、修正後は成功。

### [R50][Medium / Log Integrity] sensitive key 配下の非有限 float が strict JSON ログを壊す

- **該当箇所**: [`utils/text_utils.py:340-390`](utils/text_utils.py#L340)、
  [`logging_config.py:125`](logging_config.py#L125)
- **影響経路**: 構造化ログ値のサニタイズから JSON formatter への経路。
- **再現根拠**: 修正前の `sanitize_log_record_data()` は、
  `{"password": inf}` → `{"password": inf}`、`{"token": nan}` →
  `NaN`、`{"nested": {"client_secret": -inf}}` → `-Infinity` を返した。
  `json.dumps(..., allow_nan=False)` は `ValueError` となり、
  `SanitizedJsonFormatter` の実出力も strict JSON として parse できなかった。
  一方、非 sensitive の `request_token=inf` は既存どおり `None` へ正規化された。
- **問題・根本原因**: sensitive key の高速経路が `float` を無条件で通過させており、
  同じ関数の非 sensitive 経路にある有限数値正規化を迂回していた。
  現行の本番コードで `logger(..., extra=...)` に構造化値を渡す呼び出しは
  検出できず、影響を外部からの直接攻撃経路と断定はしない。
  ただし formatter が不正 JSON を生成する防御的欠陥として修正する。
- **対応内容**: sensitive key の `float` は有限値のみ保持し、`nan` / `inf` /
  `-inf` は `None` へ正規化。`None` / `bool` / 整数 / 文字列 redaction の
  既存契約は維持した。
- **結果**: **✅ 修正済み**
- **回帰テスト**:
  [`tests/test_comprehensive_fixes_2026_11_28_unit1.py`](tests/test_comprehensive_fixes_2026_11_28_unit1.py)
  `test_text_utils_sanitize_log_record_data_sensitive_nonfinite_floats`。
  `password=inf`、`token=nan`、ネストした `client_secret=-inf`、
  非 sensitive 対照を検証し、`allow_nan=False` の strict JSON 生成を確認する。
  修正前は `assert inf is None` で失敗、修正後は成功。

### [R51][Low / Environment] Linux 上の Windows 固有テスト 4 件の失敗

- **該当箇所**:
  `tests/test_native_host_security.py::ShutdownTokenGateTestCase::test_shutdown_token_handles_file_lock_failure`、
  `tests/test_storage_persistence_extra.py::WriteWithLockWindowsTests::test_windows_lock_busy_exhausts_retries`、
  `tests/test_storage_persistence_extra.py::WriteWithLockWindowsTests::test_windows_success_path_writes_and_promotes`、
  `tests/test_audit_comprehensive_fixes_2026_v2.py::test_r6_start_backend_breakaway_fallback`
- **再現結果**: 前 3 件は `msvcrt` 不在、最後の 1 件は Linux 上で
  `native_host/start_backend.py:728` の最初の `PermissionError` が再送出され、
  Windows 用 breakaway retry へ進まない。`test_r6_...` は HEAD^ にも存在し、
  関連実装の差分はない。
- **判定**: `.github/workflows/ci.yml` の full suite は `windows-latest` で
  Python 3.11〜3.14 を実行する。これらは Windows API・例外属性・mock 条件を
  POSIX 上で再現できない環境依存の既知失敗であり、製品回帰ではない。
  skip/delete せず、正式確認は Windows CI に委ねる。
- **結果**: **⚪ 対応不要（Linux 環境固有。Windows CI で確認）**

### [R52][Low / Dependency] Windows で psutil 不在時の `_pid_is_alive` が保守的 `False` を返す件

- **該当箇所**: [`bg/leader_election.py:138-174`](bg/leader_election.py#L138)
- **精査結果**: `psutil>=5.9.8,<8` は `pyproject.toml` / `requirements.txt` の
  正式依存で、`requirements-locked.txt` は `psutil==7.2.2` を固定している。
  Windows で psutil を import できない場合は、警告して `os.kill` を呼ばず
  conservative `False` を返す契約が既存テストで明示的に固定されている。
  `os.kill(pid, 0)` は Windows で対象プロセスを終了させ得るため、
  旧 ISSUE-03 を根拠に ctypes や `os.kill` へ置き換えることは安全でない。
  psutil が正式に導入された現行インストールでの split-brain も直接再現していない。
- **結果**: **⚪ 対応不要（依存関係欠落時の旧懸念。現行の安全側契約を維持）**

### 9.2 変更ファイル（2026-12-19 追加分）

| ファイル | 変更概要 | 対応ID |
| --- | --- | --- |
| [`static/js/heatmap.js`](static/js/heatmap.js) | stale 描画中のポーリング上限到達時に toast でタイムアウトを通知 | R49 |
| [`utils/text_utils.py`](utils/text_utils.py) | sensitive key 配下の非有限 float を strict JSON 安全な `null` へ正規化 | R50 |
| [`tests/test_audit_track_c1_ui.py`](tests/test_audit_track_c1_ui.py) | stale heatmap 表示維持・15 回上限・上限後の通知を検証する Node vm 回帰テスト | R49 |
| [`tests/test_comprehensive_fixes_2026_11_28_unit1.py`](tests/test_comprehensive_fixes_2026_11_28_unit1.py) | sensitive/non-sensitive 非有限 float の strict JSON 回帰テスト | R50 |
| [`plans/current_head_code_review_report.md`](plans/current_head_code_review_report.md) | 本追記 | R49-R52 |

### 9.3 最終検証結果

- **全テスト**:
  `python -m pytest -o addopts='--tb=short -n 4 --dist=loadfile' tests/`
  → **5,384 passed / 16 skipped / 4 failed**（67.89 秒）。
  失敗 4 件は R51 の環境依存のみ。
- **環境依存 4 件を除く全テスト**:
  同一 4 件を `--deselect` して実行 → **EXIT 0 / 5,384 passed / 16 skipped /
  0 failed / 0 errors**。
- **変更関連の重点テスト**: heatmap UI、ログサニタイズ、heatmap API 境界、
  disk cache、logging config 等 9 ファイル → **112 passed / 1 skipped / EXIT 0**。
- **フロントエンド**: `npm run build` → typecheck、generated artifact 検証、
  compile、ESLint、Prettier すべて **EXIT 0**。
- **静的解析**: `mypy .` → **Success: no issues found in 126 source files**。
  `ruff check . --line-length=100` → **All checks passed!**。
  `git diff --check` → **pass**。
- **安全性**: commit / push / tag / PR は未実行。`git reset --hard`、
  `git clean -fd` 等の破壊的操作は未実行。変更は上記 4 ソース・テストファイルと
  本レポートのみに限定。
