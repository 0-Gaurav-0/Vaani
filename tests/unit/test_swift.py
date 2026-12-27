import json

import pytest

from vaani.swift import WORDS_FILE, load_words, unblank

WORDS = {"prompt": "Darn it, yaar.", "restore": {r"\bd(?:rn|\*+n?)(ed)?(?!\w)": r"darn\1"}}


@pytest.mark.parametrize(("heard", "said"), [
    ("Drn it", "Darn it"),
    ("that drned file", "that darned file"),
    ("oh d*** bhai", "oh darn bhai"),
    ("the drna column", "the drna column"),
])
def test_blanked_words_are_restored_from_the_local_file(tmp_path, heard, said):
    (tmp_path / WORDS_FILE).write_text(json.dumps(WORDS), encoding="utf-8")
    prompt, restore = load_words(tmp_path)
    assert prompt == "Darn it, yaar."
    assert unblank(heard, restore) == said


@pytest.mark.parametrize("content", [None, "{", "[]", '{"restore": {"(": "x"}}', '{"restore": []}'])
def test_missing_or_invalid_words_file_changes_nothing(tmp_path, content):
    if content is not None:
        (tmp_path / WORDS_FILE).write_text(content, encoding="utf-8")
    assert load_words(tmp_path) == ("", [])
