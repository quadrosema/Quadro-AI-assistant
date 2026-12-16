import os
import pytest
from tools.obsidian_tools import resolve_write_path

@pytest.mark.parametrize("title, content, category_hint, expected_folder", [
    ("test_ai", "some content", "research_ai", r"Research\AI"),
    ("test_tech", "Looking into the new nvidia gpu benchmarks", None, r"Research\Technology"),
    ("test_pref", "some content", "preference", "Preferences"),
    ("test_dir", "some content", "directive", "Directives"),
    ("test_invalid", "Nothing special", "invalid", "Sessions"),
])
def test_resolve_write_path(title, content, category_hint, expected_folder):
    path = resolve_write_path(title, content, category_hint)
    expected_suffix = os.path.join(expected_folder, f"{title}.md")
    assert path.endswith(expected_suffix)
