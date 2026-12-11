# 包括コードレビュー 2026-12-11（mistral_nex_stocks）

対象 HEAD: `309db56` / レビュー日: 2026-12-11 / 環境: Windows 11 + Git Bash + `.venv` (Python 3.14.7) + Node 24

## 1. スコープと方法

- 追跡ファイル 692 件。非テスト Python 127 ファイル、routes 21、services 30、utils 17、bg 11、app_factory 7、schemas 5、static/js 33、templates 7、tests 441。
- 機械走査: pytest 全件（5104 passed / 2 failed / 6 skipped がベースライン）、ruff、mypy、pyrefly、flake8（致命的区分）、bandit（MEDIUM 以上）、`npm run typecheck` / `verify-generated` / `lint`（すべて通過）。
- 横断検索（git grep）: `nonce` の取得方法、`innerHTML`、`unload`、`sys.modules` の差し替え・復元、`_shim()` 経由のファサード解決、`except Exception` の境界、`content_scripts` / `executeScript`、サーキットプローブの解放、`shutdown_asyncgens`、資格情報クリア、pip-audit の監査対象指定。
- 既存の課題リスト（`ALL_FINDINGS_AND_FIX_PLAN.md` の ISSUE-01〜12、`REVIEW_FINDINGS_2026_11_28_COMPREHENSIVE.md` の Unit 1〜6）は現行コードで解消済みであることを上記横断検索で再確認した（誤検知として除外。詳細は §4）。

## 2. ベースライン実測

| チェック | 結果 |
| --- | --- |
| pytest 全件（`-o addopts=''`、xdist なし） | 2 failed / 5104 passed / 6 skipped |
| ruff / mypy / flake8（E9,F63,F7,F82）/ bandit MEDIUM+ | すべて exit 0 |
| pyrefly | 0 errors（99 warnings は既存の警告区分） |
| npm typecheck / verify-generated / lint | すべて exit 0 |

失敗 2 件は単独実行では合格し、同順序の再現で失敗するテスト間の汚染である（§3 の C-01）。

## 3. 課題リスト（採用分）

### C-01 [High][テスト分離 / モジュール同一性] ファサードモジュールの付け替えが復元されず、別同一性のモジュールが残る

- 対象: `tests/test_comprehensive_fixes_2026_11_28_unit3.py::test_stock_provider_imports_survive_missing_yfinance_exceptions`
- 症状: このテストの後に実行される `test_stock_errors_import_survives_missing_yf_exception_classes` が `ImportError: module services.stock.errors not in sys.modules` で失敗し、`test_get_ticker_cache_is_bounded` が上限 2 を設定してもキャッシュが 3 件残る。
- 根本原因: テストは `services.stock.errors` と `services.stock_provider` を `sys.modules` から取り除き、例外クラスを欠く偽の `yfinance.exceptions` で再 import する。復元時に古いモジュールオブジェクトを戻すが、再 import された `services.stock_provider` は `services.stock.provider` / `services.stock.errors` の新しい同一性を参照したまま残る。さらに `importlib.import_module("services.stock.errors")` は親パッケージ `services.stock` の属性を新しいモジュールに差し替える。結果として、`sys.modules["services.stock_provider"]` を見る `_shim()` と `from services.stock.errors import ...` で得られるモジュールが、テストが書き戻した属性と異なるモジュールオブジェクトを指す。`_TICKER_CACHE_MAX` の書き込み先と読み出し先が食い違うため、上限が効かず、例外クラスの同一性も壊れる。
- 影響範囲（横断確認）: 同型の `sys.modules` 操作は `tests/test_audit_track_d_services_bg.py`（一時モジュール名 `_mistral_compat_fallback_isolated` を `exec_module` し、finally で除去）と `tests/test_code_review_u14_circuit_and_scraper_fixes.py`（`sys.modules["app_state"] = None` を定数参照で復元）および `tests/test_mistral_compat_coverage.py`（`patch.dict` + `reload` で復元）にある。これらは復元経路が閉じており同一性の破壊を起こさないため、変更対象から除外する。
- 本質的修正: 汚染テストを、プロセス外の隔離実行（subprocess で偽の `yfinance.exceptions` を差し込んだ状態で import を検証）に置き換える。検証対象モジュールを現在のプロセスに一切残さないため、同一性モジュールは無傷で残る。アサーションは弱めない（欠如時にも import が成功し、例外クラスが定義され、レート制限判定のテキストヒューリスティクスが働くことを同一内容で検証する）。

## 4. 誤検知・解消済みとして除外した候補（反証付き）

| 候補 | 判定 | 根拠 |
| --- | --- | --- |
| ISSUE-01 サーキットプローブ解放漏れ | 解消済み | `services/ai_service.py` は `release_circuit_probe` を全経路で呼び、`market_state.enter_circuit_call` が HALF_OPEN の見積もりを担う。`services/search/tavily.py` も同契約を使用 |
| ISSUE-02 `fallback_warning` のサニタイズ破棄 | 解消済み | `services/ai_portfolio_service.py:107` の許可キーに含まれ、`schemas/ai_portfolio.py:397` にフィールドがある |
| ISSUE-03 `_pid_is_alive` の split-brain | 仕様として確定済み | `bg/leader_election.py` は `os.kill(pid, 0)` の TerminateProcess リスクを明記し、psutil 不在時は保守的に False とする契約。既存テストが固定しているため変更しない |
| ISSUE-04 空文字によるキー削除 | 別経路で提供済み | `credential_manager.clear_api_credentials` と `_restore_cleared_credentials` が削除・復元を担う。`save` 側で空文字を無視する契約はコメントで明示済み |
| ISSUE-05 `getAttribute("nonce")` | 解消済み | `static/js/tradingview_manager.js` は `.nonce` プロパティで取得し `script.nonce` に設定する。横断検索で `getAttribute("nonce")` は 0 件 |
| ISSUE-09 `_run_coro_sync` の非同期資源未解放 | 解消済み | `services/ai_service.py:509` で `shutdown_asyncgens()` を実行する |
| ISSUE-10 `content_scripts` 欠落 | 誤検知 | `content.js` は `chrome_extension/popup.js` の `chrome.scripting.executeScript({files: ["content.js"]})` で注入される設計。manifest への宣言は不要 |
| ISSUE-11 非推奨 `unload` | 解消済み | `chrome_extension/popup.js` は `pagehide` / `beforeunload` を使用し、`unload` はコメントのみ |
| ISSUE-12 銘柄削除時の tombstone 未送信 | **実不具合（採用・修正済み）** | mode-1 経路は `bg/common.py::_build_sse_diff` が `_removed` 行を送り `static/js/api.js` がカードを除去するが、mode-2 経路（`routes/stocks/stream.py` の `get_market_deltas`/`get_pts_deltas`）には削除通知がなく、定期スナップショットもフロントでは更新専用として適用されるため、他クライアントや自動削除で消えた銘柄のカードが永久に残った（下記 C-03） |
| `innerHTML` 直接使用 | なし | `static/` / `chrome_extension/` で直接代入は 0 件（コメント言及のみ） |

### C-02 [Medium][データ層 / 設定] 深くネストした JSON の `RecursionError` が fail-closed 経路から漏れる

- 対象: `utils/storage.py`（5箇所）、`config/atomic_write.py`（1箇所）、`config/io.py`（locked read 両分岐・unlocked fallback・legacy 検証）、`config/merge.py`（2箇所）。`config/corruption.py` は `except Exception` で捕捉済みのため変更不要。`utils/storage.py` の legacy 移行部は `RecursionError` が `RuntimeError` のサブクラスとして既存の except で捕捉されることを確認済み（明示指定は冗長なためコメントのみ）。
- 根本原因: `json.load` は深くネストした入力で `ValueError` ではなく `RecursionError` を送出する。`config/io.py` の主経路は `RecursionError` を明示捕捉して破損契約（M26）に帰着させていたが、兄弟の読み取りサイト（`user_stocks` のロック読み・移行・完全性判定、設定の atomic 完全性判定、legacy 検証、merge の legacy/runtime 読み）の except 節に `RecursionError` がなく、例外が呼び出し側へ漏れていた。深いネストのファイルは「破損」ではなくプロセス例外として伝播し、load/migration/merge が未捕捉で落ちる経路があった。
- 本質的修正: 各 JSON 読み取りサイトの except 節へ `RecursionError` を追加し、そのサイトの「読み取れない入力」に対する既存の fail-closed 帰結（False / sentinel / RuntimeError / 破損バックアップ）へ帰着させた。`config/io.py` の locked read 両分岐は `RecursionError` を意図的に通し、outer の破損ハンドラ（M26）が所有させる（unlocked fallback では再読み込みしても同結果になるため再試行せず即座に再 raise）。
- 回帰テスト: `tests/test_review_2026_12_11_deep_json.py`（8件）。深さ 100,000 のネスト JSON（CPython の JSON C スキャナは `sys.setrecursionlimit` をほぼ無視するため、小さい制限でも 400 深さでは再現せず、C スタックガードが作動する深さが必要）で、各対象関数が例外を漏らさず fail-closed な戻り値になることを検証する。

### C-03 [High][UI・バックエンド境界 / リアルタイム] mode-2 配信で銘柄削除の tombstone を送らず、カードが永久に残る

- 対象: `services/realtime/engine.py`、`static/js/realtime_client.js`。回帰テスト `tests/test_review_2026_12_11_realtime_tombstone.py`（10件）。
- 根本原因: `unregister_symbol` は `market_store` / `previous_store` / `pts_store` / `previous_pts_store` / dirty セット / 各クライアントカーソルからキーを purge していたため、どのカーソルにも削除を示す情報が残らなかった。mode-1 は `_build_sse_diff` が `_removed` 行を送るため顕在化しなかったが、mode-2 は差分のみであり定期スナップショットも `realtime_update` として「更新専用」に適用されるため、削除された銘柄のカードが永久に残った。
- 本質的修正: mode-1 の既存契約（`{"symbol": key, "_removed": True}` tombstone）に合わせ、エンジンが per-client tombstone をキューして1回だけ配信する（再登録済みキーは抑制、後登録クライアントへは配信しない、default カーソルは従来どおり）。フロントは tombstone（`_removed === true` かつ価格なし）でカードを除去し、`window.state.stocks` / domCache / wrapper キャッシュを掃除する。価格付き payload は quote として扱い削除と誤認しない。
- 検証: 新規テスト10件（エンジン側配信 once / 全クライアント独立 / seeded cursor / 後登録無配信 / default 従来動作 / 再登録抑制 / 未知銘柄 / PTS / クライアント破棄でキュー消失、Node によるフロント動作検証）および関連218件が合格。

## 5. 修正と検証

- C-01: `tests/test_comprehensive_fixes_2026_11_28_unit3.py` の汚染テストを subprocess 隔離実行に置き換え、回帰テスト `tests/test_review_2026_12_11_pollution.py` を追加（汚染テストの後に同一性・上限・例外クラスの同一性を検証する順序を固定）。
- C-02: `utils/storage.py` / `config/io.py` / `config/merge.py` / `config/atomic_write.py` の各 JSON 読み取りサイトへ `RecursionError` を追加し、回帰テスト `tests/test_review_2026_12_11_deep_json.py`（8件）を追加。`RecursionError` は `RuntimeError` のサブクラスであり、legacy 移行部の既存 except が既に捕捉することを確認したため、その箇所はコメントのみとした。
- C-03（ISSUE-12）: `services/realtime/engine.py` に per-client tombstone キューと `_drain_removed_tombstones_locked` を追加し、`static/js/realtime_client.js` に tombstone 処理（`_isRemovalTombstone` / `_applyRemovalTombstone`）を追加。回帰テスト `tests/test_review_2026_12_11_realtime_tombstone.py`（10件）を追加。
- schemas/ 5ファイル（1,771行）は今回精読を完了し、所見はなかった（`Any` は Pydantic の `mode="before"` バリデータの入力型として正当。エラー抑制コメントや型弱体化はない）。
- 検証（tombstone・C-02 修正後）: pytest 全件 5123 passed / 6 skipped（baseline 5104 passed / 2 failed → 0 failed）、新規テスト18件（deep_json 8件 + tombstone 10件）合格、ruff `All checks passed!`、mypy `Success: no issues found`、pyrefly `0 errors`、flake8 致命的区分 exit 0、`npm run build` 通過（typecheck / verify_* / compile / eslint / prettier すべて通過）。bandit は tombstone 修正前の時点で MEDIUM 以上なしを確認済みで、今回の変更は except 節と tombstone キューであり新規の危険面はない。

## 6. 未確認事項

- ブラウザでの実操作確認は未実施（フロントエンド契約は `verify_*` スクリプトと既存テストで検証済みの範囲のみ）。
- 実ネットワーク（yfinance 等）への通信は未実施。
- POSIX 専用テストは Windows では実行されず、CI の POSIX ジョブで検証される。
