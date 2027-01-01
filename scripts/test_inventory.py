"""テスト棚卸し（tests/README.md のカテゴリ別台帳）を機械生成するスクリプト。

`tests/test_*.py` を走査して、決定論的なルールで 9 カテゴリへ分類し、
ファイル数・テスト関数数の集計表を Markdown で出力する。

使い方:
    python scripts/test_inventory.py            # 集計表を標準出力に表示
    python scripts/test_inventory.py --update   # tests/README.md の台帳ブロックを更新
    python scripts/test_inventory.py --check    # 台帳が最新かを検証（古ければ exit 1）

pytest を実行せずに AST だけで数えるため、数百ファイルでも 1 秒未満で終わる。
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
README = TESTS_DIR / "README.md"
START_MARKER = "<!-- TEST-INVENTORY:START -->"
END_MARKER = "<!-- TEST-INVENTORY:END -->"

# 分類ルール（上から順に評価し、最初に一致したカテゴリを採用する）。
# ファイル名に現れる歴史的な監査・レビュー命名は、内容より先に 8 番へ寄せる。
CATEGORIES: list[tuple[str, str, str]] = [
    (
        "7. テスト基盤 & ユーティリティ",
        r"test_(test_utils|test_suite_isolation|test_inventory|startup_smoke)|test_support",
        "",
    ),
    (
        "8. 過去のレビュー/監査リグレッション防止",
        # 監査・レビュー由来の命名（test_audit_*/test_review_*/_fixes/_goal/_unitN）は
        # 内容のキーワードより先にここへ寄せる。
        (r"(^test_(audit|review|code_review|head_review|comprehensive_review|full_review)|"
        r"_review_|_audit_|_goal_|_fixes_|_fix_cycle|_fix$|_rev\d|_unit\d|regression)"),
        "",
    ),
    (
        "4. セキュリティ & 認可",
        r"(security|csrf|cors|csp|ssrf|auth|sanitiz|credential|token_gate)",
        "",
    ),
    (
        "1. AI & LLM サービス・検索",
        r"(ai_|_ai|llm|mistral|openai|ddgs|tavily|langsearch|embedding|reasoning|search|prompt|chat|agent|trend)",
        "",
    ),
    (
        "2. マーケットデータ & 銘柄エンジン",
        r"(market|stock|yfinance|yf_|scraper|realtime|pts|tradingview|screener|sector|index|quote|price|symbol)",
        "",
    ),
    (
        "5. ストレージ & キャッシュ & セッション",
        r"(storage|disk_cache|cache|session|chat_history|persistence|sqlite)",
        "",
    ),
    (
        "3. ルーティング & API & ネットワーク",
        r"(route|api|sse|stream|native_host|networking|http|endpoint|envelope|payload)",
        "",
    ),
    (
        "6. コアロジック & ユーティリティ",
        r"(validator|schema|format|config|error|util|helper|constant|compat|state|lifecycle|shutdown)",
        "",
    ),
    (
        "9. カバレッジ補完 & 運用ライフサイクル",
        r".*",
        "",
    ),
]

# 台帳に載せる代表ファイル（存在するものだけ採用する）。
REPRESENTATIVES: dict[str, list[str]] = {
    "1. AI & LLM サービス・検索": [
        "test_ai_service.py",
        "test_mistral_api_improvements.py",
        "test_search_service.py",
        "test_openai_compat_service.py",
    ],
    "2. マーケットデータ & 銘柄エンジン": [
        "test_realtime_engine.py",
        "test_stock_provider.py",
        "test_tradingview_mapper.py",
        "test_screener.py",
    ],
    "3. ルーティング & API & ネットワーク": [
        "test_api_system.py",
        "test_api_integration.py",
        "test_sse_replay.py",
        "test_native_host.py",
    ],
    "4. セキュリティ & 認可": [
        "test_security_hardening.py",
        "test_cors_security.py",
        "test_csrf_protection.py",
        "test_csp_header.py",
    ],
    "5. ストレージ & キャッシュ & セッション": [
        "test_storage_coverage.py",
        "test_disk_cache.py",
        "test_session_manager.py",
        "test_chat_history.py",
    ],
    "6. コアロジック & ユーティリティ": [
        "test_validators.py",
        "test_schemas.py",
        "test_config_utils.py",
        "test_route_helpers.py",
    ],
    "7. テスト基盤 & ユーティリティ": [
        "test_test_utils.py",
        "test_test_suite_isolation.py",
        "test_startup_smoke.py",
    ],
    "8. 過去のレビュー/監査リグレッション防止": [
        "test_review_goal_fixes.py",
        "test_audit_review_goal_final_2026.py",
        "test_code_review_audit_2026.py",
    ],
    "9. カバレッジ補完 & 運用ライフサイクル": [
        "test_coverage_core.py",
        "test_leader_election.py",
        "test_doc_consistency.py",
        "test_app_state_lifecycle.py",
    ],
}


def classify(filename: str) -> str:
    """決定論的にカテゴリ名を返す。"""
    for name, pattern, _ in CATEGORIES:
        if re.search(pattern, filename):
            return name
    return CATEGORIES[-1][0]


def count_test_functions(path: Path) -> int:
    """モジュール直下とクラス内の ``def test_*`` の数を数える。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return 0
    count = 0
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                count += 1
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith(
                    "test_"
                ):
                    count += 1
    return count


def collect() -> dict[str, list[tuple[str, int]]]:
    """カテゴリ -> [(ファイル名, テスト関数数)] の集計。"""
    buckets: dict[str, list[tuple[str, int]]] = {name: [] for name, _, _ in CATEGORIES}
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        buckets[classify(path.name)].append((path.name, count_test_functions(path)))
    return buckets


def build_markdown(buckets: dict[str, list[tuple[str, int]]]) -> str:
    """README に埋め込む台帳ブロック（Markdown）を生成する。"""
    total_files = sum(len(files) for files in buckets.values())
    total_tests = sum(count for files in buckets.values() for _, count in files)
    lines = [
        (f"対象: `tests/test_*.py` **{total_files} ファイル** / "
        f"テスト関数 **{total_tests} 件**（機械集計）"),
        "",
        "| カテゴリ | ファイル数 | テスト関数数 | 代表的なテストファイル |",
        "| :--- | ---: | ---: | :--- |",
    ]
    for name, _, _ in CATEGORIES:
        files = buckets[name]
        if not files:
            continue
        names = {f for f, _ in files}
        reps = [r for r in REPRESENTATIVES.get(name, []) if r in names]
        if not reps:
            reps = [f for f, _ in files[:3]]
        rep_text = ", ".join(f"`{r}`" for r in reps)
        lines.append(
            f"| **{name}** | {len(files)} | {sum(c for _, c in files)} | {rep_text} |"
        )
    return "\n".join(lines)


def replace_block(readme_text: str, block: str) -> str:
    """README のマーカー間を *block* で置き換える。

    マーカーが無い・END が START より前にある場合は、壊れた位置でスライスして
    重複や欠落を生む前に明示的な ValueError を返す。
    """
    start_index = readme_text.find(START_MARKER)
    if start_index == -1:
        raise ValueError(f"START マーカーが見つかりません: {START_MARKER}")
    end_index = readme_text.find(END_MARKER, start_index + len(START_MARKER))
    if end_index == -1:
        raise ValueError(f"END マーカーが見つかりません（START より後）: {END_MARKER}")
    start = start_index + len(START_MARKER)
    return f"{readme_text[:start]}\n{block}\n{readme_text[end_index:]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--update", action="store_true", help="tests/README.md を更新する")
    mode.add_argument("--check", action="store_true", help="台帳が最新か検証する")
    args = parser.parse_args(argv)

    block = build_markdown(collect())

    if args.check:
        current = README.read_text(encoding="utf-8")
        try:
            expected = replace_block(current, block)
        except ValueError as exc:
            print(f"tests/README.md のマーカー構造が不正です: {exc}", file=sys.stderr)
            return 1
        if expected != current:
            print(
                "tests/README.md のテスト棚卸し台帳が最新ではありません。"
                " `python scripts/test_inventory.py --update` で再生成してください。",
                file=sys.stderr,
            )
            return 1
        print("tests/README.md のテスト棚卸し台帳は最新です。")
        return 0

    if args.update:
        current = README.read_text(encoding="utf-8")
        try:
            updated = replace_block(current, block)
        except ValueError as exc:
            print(f"tests/README.md を更新できません: {exc}", file=sys.stderr)
            return 1
        # newline="\n" keeps the file LF on Windows too: Path.write_text defaults
        # to os.linesep and would rewrite every line of tests/README.md as CRLF,
        # violating .gitattributes (*.md text eol=lf) on every --update run.
        README.write_text(updated, encoding="utf-8", newline="\n")
        print("tests/README.md のテスト棚卸し台帳を更新しました。")

    print(block)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
