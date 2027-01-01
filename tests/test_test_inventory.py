"""tests/README.md のテスト棚卸し台帳が実ファイルと一致していることを検証する。

台帳は `scripts/test_inventory.py` が AST だけで生成するため、ファイル追加・改名の
たびに手作業で表を直す必要はないが、更新し忘れると実態とずれる。ここで
`--check` と同じ判定を行い、差分があれば再生成コマンドを案内して落とす。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_inventory_module():
    spec = importlib.util.spec_from_file_location(
        "test_inventory", ROOT / "scripts" / "test_inventory.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_readme_inventory_table_is_up_to_date():
    module = _load_inventory_module()
    expected = module.build_markdown(module.collect())
    readme = module.README.read_text(encoding="utf-8")
    assert expected in readme, (
        "tests/README.md の棚卸し台帳が最新ではありません。"
        " `python scripts/test_inventory.py --update` を実行してください。"
    )


def test_inventory_classification_covers_every_test_file():
    module = _load_inventory_module()
    buckets = module.collect()
    classified = {name for files in buckets.values() for name, _ in files}
    on_disk = {p.name for p in (ROOT / "tests").glob("test_*.py")}
    assert classified == on_disk


@pytest.mark.parametrize(
    "readme_text",
    [
        "# no markers\n",
        "<!-- TEST-INVENTORY:END -->\nold\n<!-- TEST-INVENTORY:START -->\n",
    ],
)
def test_update_without_valid_markers_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readme_text: str
) -> None:
    module = _load_inventory_module()
    readme = tmp_path / "README.md"
    readme.write_text(readme_text, encoding="utf-8", newline="\n")
    monkeypatch.setattr(module, "README", readme)
    assert module.main(["--update"]) == 1
    assert readme.read_text(encoding="utf-8") == readme_text


def test_update_and_check_flags_are_mutually_exclusive() -> None:
    module = _load_inventory_module()
    with pytest.raises(SystemExit) as excinfo:
        module.main(["--update", "--check"])
    assert excinfo.value.code == 2
