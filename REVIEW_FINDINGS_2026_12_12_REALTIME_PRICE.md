# 包括コードレビュー 2026-12-12（realtime 価格境界）

対象 HEAD: `ac6ac23` / レビュー日: 2026-12-12 / 環境: Windows 11 + Git Bash + `.venv` (Python 3.14.7) + Node 24

## 1. スコープと方法

- 追跡ファイル 692 件（非テスト Python 127、routes 21、services 30、utils 17、bg 11、
  app_factory 7、schemas 5、static/js 33、chrome_extension 5、native_host 8、templates 7、tests 443）。
- 本レビューは前回（`REVIEW_FINDINGS_2026_12_11_COMPREHENSIVE.md`）後の差分
  `309db56..ac6ac23`（config 原子書き込み / realtime tombstone）を起点に、
  UI・バックエンド境界（`routes/stocks/*`、`schemas/*`）、データ層（`config/*`、
  `utils/storage.py`、`utils/disk_cache.py`、`bg/sync/*`）、サービス層
  （`services/realtime/*`、`services/stock/*`、`services/ai_*`）、フロント
  （`static/js/*`、`chrome_extension/*`）を再精査した。
- 機械走査: pytest 全件、ruff、mypy、pyrefly、flake8（致命的区分）、bandit（MEDIUM 以上）、
  `npm run build`（typecheck / verify_* / compile / eslint / prettier）。
- 横断検索（git grep）: `OverflowError` の捕捉点、`is_bool_like` による数値検証の抜け、
  `except TypeError` の互換シム、`_is_oversized_*` 系の同型ガード、
  `time.sleep` / ネットワーク I/O をロック内で行う箇所（AST 走査）、
  `innerHTML`、`setInterval` / `addEventListener` の解除漏れ、
  `_default_stock_names` と削除/再追加の非対称。
- 追加で、producer 入力を網羅的に与えるワンショット検証スクリプト（価格・変化率に
  bool/NaN/Inf/`10**400`/bytes/dict/list/文字列）を一時作成し、例外の有無と
  `json.dumps(..., allow_nan=False)` 可能かを確認した（作業後に削除）。

## 2. ベースライン実測（修正前）

| チェック | 結果 |
| --- | --- |
| pytest 全件（`-o addopts=''`、xdist なし） | exit 0（全件合格） |
| ruff / mypy / flake8（E9,F63,F7,F82）/ bandit MEDIUM+ | すべて exit 0 |
| `npm run build` | exit 0 |

静的解析・既存テストはすべてクリーンであり、前回の指摘（C-01〜C-03）は現行コードで
解消済みであることを確認した（テスト汚染テストの subprocess 隔離、深い JSON の
`RecursionError` 捕捉、mode-2 tombstone の per-client 配信）。

## 3. 課題リスト

### RTP-01 [High][リアルタイム境界 / 型整合性] 表現不能な価格が検証を迂回して store と SSE に流れる

- 対象: `services/realtime/engine.py`（`_handle_producer_update` / `_handle_pts_update`）。
- 症状: `price` が `10**400` のような IEEE-754 で表現できない正の int の場合、
  `float()` の `OverflowError` を避けるための専用ガード
  `_is_oversized_positive_int`（実装は「正の int なら真」）が `price is None` の
  棄却判定をスキップし、生の巨大 int が `market_store` / `pts_store` に保存されていた。
- 根本原因: 過去の修正（commit `15478ee`）が `OverflowError` を「例外を出さない」ことだけを
  目的に、無効値を**通す**方向で回避していた。保存された値は
  `TickerPayload["price"]` の「有限 float」契約に反し、mode-2 の `json.dumps` は
  401 桁の数値リテラルを出力、ブラウザの `JSON.parse` は `Infinity` にして
  フロントの `_parsePositivePrice` が棄却するため、当該銘柄の価格は以後表示されない。
  負値・0・NaN・Inf・文字列・bool・dict/list は同じ経路で正しく棄却されており、
  巨大 int だけが別扱いになっていた（対症療法の残骸）。
- 影響範囲（横断確認）: 同型の「表現不能値を通す」ガードは他に存在しない
  （`git grep -n "isinstance(.*, int).*is_bool_like\|OverflowError"` と
  `_is_oversized` の全件検索で確認）。`utils/normalization.finite_float`、
  `schemas/stocks.py` の数値バリデータ、`utils/http_utils.parse_retry_after` は
  いずれも `OverflowError` を捕捉して **無効値として棄却** しており、本件の契約と一致する。
- 本質的修正: `_is_oversized_positive_int` を削除し、ticker / PTS の両経路で
  「`price` が存在するなら有限かつ正の float であること」を単一条件で検証する。
  巨大 int は他の無効値と同じく更新ごと棄却され、既存のキャッシュ値は保持される。
  併せて、棄却後は `raw_price` が必ず float になるため冗長な `if raw_price is not None`
  を除去した（型の弱体化・抑制コメントは不使用）。
- 回帰テスト: `tests/test_review_2026_12_12_realtime_price_validation.py`（18件）。
  `10**400` / `-(10**400)` / `2**1100` の棄却、bool/文字列/dict/list/NaN/Inf/0/負値の棄却、
  棄却後の正常更新の受理、price 無しの change のみの受理、巨大 change の再計算・0 化、
  不正 change のみの payload 棄却、受理済み payload の `json.dumps(allow_nan=False)` を検証。
  既存の `tests/test_comprehensive_audit_fixes_2026_11_27.py::test_realtime_engine_*` は
  「例外を出さない」に加えて「無効値が保存されない」「同じ銘柄の正常値は保存される」を
  検証する形へ強化した（アサーションの弱体化なし）。

## 4. 誤検知・意図された仕様として除外した候補（反証付き）

| 候補 | 判定 | 根拠 |
| --- | --- | --- |
| `_pts_worker_loop` の `except TypeError`（registration 互換シム） | 変更しない | 現行ハンドラは `registration` を受け取るため通常経路では発火しない防御的互換コード。`MagicMock` を使う既存テストを壊さず、実害のある誤処理を再現できなかった |
| 既定銘柄の削除後に再追加が「既に追加済み」で 400 | 仕様 | `_default_stock_names` は常に同期対象で、削除時は `is_default_symbol` によりキャッシュを残す設計（`routes/stocks/views.py`）。UI 側も既定銘柄を別扱いしており、変更は後方互換を壊す |
| `api_stock_history` の HALF_OPEN 経路が disk cache を参照しない | 仕様 | プローブ中は同一レスポンス（`fetching: True`）を返す契約がテストで固定済み。ディスク参照の追加は応答時間と整合性の別仕様変更になる |
| `_json_safe` に循環参照ガードが無い | 誤検知 | 入力はサーバー生成の dict/list のみ。外部入力のサニタイズは `_sanitize_error_value` が循環・深さを処理する |
| `config_update_lock` の depth がプロセス共有に見える | 誤検知 | `config_store._UPDATE_LOCK_STATE` は `threading.local()`。`REVIEW_FINDINGS.md` の「Withdrawn」記載と一致 |
| `delete` 時の rollback / rev 比較 | 解消済み | `user_stocks_rev` 条件付き rollback と disk 再読込が実装済み（API-7） |
| tombstone（mode-2 削除通知） | 解消済み | `_removed_market_keys` / `_removed_pts_keys` の per-client 配信と `realtime_client.js` の除去処理が動作することを既存 10 件 + 本レビューで再確認 |
| Chrome 拡張の `EXCLUDED_WORDS` / 既知ティッカー判定 | 誤検知 | 既知ティッカーは文脈必須、未知は 3 文字以上のみと段階判定されており、重複条件は意図的な防御 |
| `DaemonThreadPoolExecutor` の `queue.Full` 伝播 | 仕様 | 呼び出し側（engine / routes）が捕捉してデグラデーションする契約。`submit` は失敗時にセマフォを解放済み |

## 5. 修正と検証

- 変更: `services/realtime/engine.py`（+12/−16）、
  `tests/test_comprehensive_audit_fixes_2026_11_27.py`（既存テスト強化）、
  新規 `tests/test_review_2026_12_12_realtime_price_validation.py`（18件）。
- 検証: 新規 + 関連 93 件合格。pytest 全件 **5144 passed / 5 skipped**（exit 0）、
  ruff `All checks passed!`、mypy `Success: no issues found in 126 source files`、
  pyrefly 0 errors、flake8 致命的区分 exit 0、bandit MEDIUM+ なし、
  `npm run build` exit 0（typecheck / verify_* / compile / eslint / prettier すべて通過）。
- ワークツリー: 変更 2 ファイル + 新規テスト 1 ファイルのみ。デバッグ用一時スクリプトは削除済み。

## 6. 未確認事項

- ブラウザでの実操作確認は未実施（SSE 契約は `verify_*` スクリプトと既存テストの範囲）。
- 実ネットワーク（yfinance / TradingView / scraper）への通信は未実施。
- POSIX 専用テストは Windows では実行されず、CI の POSIX ジョブで検証される。
