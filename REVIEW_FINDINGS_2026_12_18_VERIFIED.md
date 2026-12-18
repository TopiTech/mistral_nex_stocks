# レビュー確認課題・修正記録（2026-12-18）

現行HEAD（master）で**直接再現した問題だけ**を課題として記録する。過去のレビュー
文書の指摘は歴史的入力として扱い、現行コードで再現しないものは未修正課題に採用して
いない。意図された仕様・既存の防御設計・Linux 上の Windows 固有テスト失敗は製品
不具合として扱わない。

## 1. 共通基盤・設定

### N-01 disk cache の lock open が既存の patch 境界を失っていた
- 対象: `utils/disk_cache.py` `StockDiskCache._process_lock`
- 再現: lock open 失敗時の degrade を
  `patch("utils.disk_cache.os.open", side_effect=PermissionError(...))` で固定する
  既存テストが、実装が `Path.open` へ変わったため失敗。
- 根本原因: POSIX 側の lock open が `Path.open` に置換され、既存の `os.open`
  patch 対象が迂回されていた。
- 修正: `os.open(..., O_CREAT | O_RDWR, 0o600)` +
  `os.fdopen(fd, "a+", encoding="utf-8")` へ戻した。ディレクトリ再作成と
  `OSError` → `DiskCacheLockTimeout` 変換は維持。
- 回帰: `tests/test_disk_cache.py`、
  `tests/test_review_fixes_2026_11_07_unit3.py::test_disk_cache_degrades_on_lock_open_failure`。

## 2. DB/データ層・AI provider 境界

### N-02 非有限値の数値変換で例外処理自身が落ちる
共通の根本原因は、境界値の正規化で `TypeError` / `ValueError` だけを捕捉していた
こと。`float("inf")` / `float("-inf")` は `int()` で `OverflowError` になり、
provider 由来の不正 status や呼び出しパラメータがフォールバックではなく例外漏れへ
変わっていた。

| 対象 | 修正前 | 修正後 | 回帰テスト |
|---|---|---|---|
| `ai_state.AIState.mark_mistral_429` Retry-After | 巨大整数で `OverflowError` | `OverflowError` も捕捉し、300 秒上限／指数 backoff へ縮退 | `tests/test_rate_limiting.py::test_retry_after_too_large_for_float_does_not_escape` |
| `services/embeddings_service.get_mistral_embeddings_batch` status | 非有限 status で例外漏れ | 直接 status・response status とも `OverflowError` を捕捉 | `tests/test_mistral_embeddings.py::test_batch_embedding_nonfinite_status_does_not_escape` / `test_batch_embedding_nonfinite_response_status_does_not_escape` |
| `services/search/tavily._extract_tavily_status_code` | `inf` / `-inf` で `OverflowError` | status 不明へ縮退 | `tests/test_review_2026_12_16_unit4.py::test_d5_tavily_nonfinite_status_does_not_escape_classifiers` |
| `services/search/tavily._tavily_request_retryable` | 文字列 `"503"` が retryable でない | status を安全に整数化し、非有限値は非 retryable | 同上 |
| `services/ai_service.call_mistral_chat_with_tools` 反復数 | `inf` で例外漏れ | 既定 5 へ正規化後、既存の `MAX_TOOL_ITERATIONS` clamp を維持 | `tests/test_review_2026_10_31_services.py::test_svc08_mistral_nonfinite_max_tool_iterations_normalized` |
| `services/openai_service.call_openai_chat_with_tools` 反復数 | `inf` で例外漏れ | 既定 5 へ正規化後、既存 clamp を維持 | `tests/test_review_2026_10_31_services.py::test_svc08_nonfinite_max_tool_iterations_normalized` |
| `services/openai_service.get_openai_embeddings_batch` batch size | `inf` で例外漏れ | 既定 32 へ縮退 | `tests/test_openai_compat_service.py::test_get_openai_embeddings_batch_nonfinite_batch_size_falls_back` |
| `services/search/langsearch._request_json_post` application code | `{"code": 1e400}` の変換で例外漏れ | 不正な application code は `code_int = None` とし transport 例外にしない | `tests/test_langsearch_http_extra.py::RequestJsonPostTestCase::test_nonfinite_application_code_does_not_escape` |

補足:
- `10**400` は整数なので `int()` の overflow 対象ではない。非有限 float とは分け、
  非 HTTP status 値として既存の分類へ渡す。
- LangSearch は HTTP 200 の不正 application code を transport 失敗にせず、公開
  `langsearch_search()` は有効な検索結果がないため `[]` へ縮退する契約を固定した。

## 3. 型/API 境界

### N-03 エラー応答の共通 envelope が不正 error_code で二次障害を起こす
- 対象: `utils/stock_payload.py::error_response`
- 再現: `error_response(error_code=float("inf"))` が
  `OverflowError: cannot convert float infinity to integer` を送出。
- 影響: 389 箇所の呼び出しがある共通 envelope であり、
  `error_handlers._build_error_response()` の AppError 経路もこの実装を使う。
  エラー処理中の二次例外になり得た。
- 修正: `int(error_code)` の捕捉に `OverflowError` を追加。
- 契約: `error_code` は `ErrorCode.UNKNOWN` の `9999`、診断用の生 `code` は
  `"inf"` / `"-inf"` を保持する。
- 回帰: `tests/test_stock_payload_extra.py::TestErrorResponse::test_error_response_nonfinite_error_code_degrades_to_unknown`。

## 4. 確認したが変更しなかった領域

- `routes/stocks/portfolio.py`: 永続化失敗は `FILE_ERROR` + HTTP 503 で、rollback
  とエラーコード `1302` を確認。過去の直接 probe は引数重複を伴う誤った呼び出しで
  あり、現行ルートの不具合ではなかった。
- `bg/sync/process.py:483-485`: `price` / `change` の文字列から float への変換は
  欠損時のみ実行され、非有限値は後段の `update_previous_close_cache` が拒否するため
  変更しない。
- `native_host/native_host.py:276-306`: `_safe_float_env` は `math.isfinite` で
  非有限値を拒否し、`_safe_int_env` の入力は環境変数文字列。到達可能な overflow
  例外経路ではないため変更しない。
- AIState の client retire/close、bg leader election、SSE interpolator、lock 順序、
  stale generation 排除、レガシー移行、portfolio rollback は既存設計・テスト契約と
  整合することを確認した。
- `except (TypeError, ValueError)` の候補を機械的に一括修正していない。文字列変換
  と数値変換を区別し、有効な入力経路で `OverflowError` が漏れる箇所だけを修正した。

## 5. 検証結果

### 変更関連テスト
- `tests/test_review_2026_10_31_services.py`
- `tests/test_openai_compat_service.py`
- `tests/test_stock_payload_extra.py`
- `tests/test_langsearch_http_extra.py`
- `tests/test_review_2026_12_16_unit4.py`
- `tests/test_mistral_embeddings.py`
- `tests/test_rate_limiting.py`
- `tests/test_disk_cache.py`
- `tests/test_review_fixes_2026_11_07_unit3.py`
- その他、shutdown/order-sensitive/portfolio 回帰群

いずれも focused 実行で exit 0。

### 静的解析・フロントエンド
- `ruff check . --line-length=100`: pass
- `flake8 . --select=E9,F63,F7,F82`: pass
- `mypy`: 126 source files、pass
- `pyrefly check`: 0 errors、pass
- `pyrefly check --python-platform win32`: 0 errors、pass
- `pylint --errors-only`: pass
- `bandit --severity-level medium`: Medium/High 0、pass
- `npm run build`: typecheck、generated artifact 検証、compile、ESLint、Prettier
  すべて pass
- `git diff --check`: pass

### 全件テスト
- `pytest -q -n 4 --dist=loadfile` を実行。Linux 上で既知の Windows 固有 4 件のみ
  失敗し、それ以外は pass。
- 上記 4 件を `--deselect` した全件並列は `EXIT:0`
  （`/tmp/full_parallel_verified2.log` / `/tmp/full_parallel_verified2.exit`）。
- 直列実行は 64〜67% 付近で pytest/shell が exit ファイルを残さず終了する環境側の
  挙動が複数回発生したため、同じ完了条件を並列全件実行で確認した。周辺テストの
  focused 実行（67% 地点付近、旧実行順依存疑い 6 件、新規回帰群）はすべて pass。
- `/tmp/full_serial_after.log` の 2 個の `F` は候補テスト単独・該当ファイル単位
  では再現せず、全件並列でも同様の確定的不具合は再現しなかった。共有状態/実行順
  依存の疑いを残し、製品コードの変更対象にはしていない。

## 6. Linux 上で製品不具合と断定しない既知の失敗

以下は Windows 固有 API/挙動を Linux で実行した失敗であり、skip/delete はしない。
正式確認は `windows-latest` CI を必要とする。

- `tests/test_audit_comprehensive_fixes_2026_v2.py::test_r6_start_backend_breakaway_fallback`
  — `PermissionError: [WinError 5] Access denied`
- `tests/test_native_host_security.py::ShutdownTokenGateTestCase::test_shutdown_token_handles_file_lock_failure`
  — `ModuleNotFoundError: No module named 'msvcrt'`
- `tests/test_storage_persistence_extra.py::WriteWithLockWindowsTests::test_windows_lock_busy_exhausts_retries`
  — `ModuleNotFoundError: No module named 'msvcrt'`
- `tests/test_storage_persistence_extra.py::WriteWithLockWindowsTests::test_windows_success_path_writes_and_promotes`
  — `ModuleNotFoundError: No module named 'msvcrt'`