import pytest

from vaani.spoken_urls import format_spoken_urls

HOSTS = {"saleshandy.com", "my.saleshandy.com", "github.com", "basecamp.com"}


@pytest.mark.parametrize(("spoken", "written"), [
    ("open sales handy dot com slash pricing", "open saleshandy.com/pricing"),
    ("open sales handi dot com", "open saleshandy.com"),
    ("open sales handy.com today", "open saleshandy.com today"),
    ("go to github dot com slash openai slash codex", "go to github.com/openai/codex"),
    ("skills at github.com slash leonxlnx slash taste dash skill", "skills at github.com/leonxlnx/taste-skill"),
    ("send it to support at sales handy dot com please", "send it to support@saleshandy.com please"),
    ("mail info at the rate gmail dot com", "mail info@gmail.com"),
    ("check www dot example dot com", "check www.example.com"),
    ("the price for dot com and dot co is different", "the price for .com and .co is different"),
    ("we only include dot com and dot co", "we only include .com and .co"),
    ("But dot co is cheaper", "But .co is cheaper"),
])
def test_spoken_addresses_are_written(spoken, written):
    assert format_spoken_urls(spoken, HOSTS) == written


@pytest.mark.parametrize("text", [
    "put a dot in the corner",
    "add a red dot in app header",
    "a blue dot me and you",
    "use slash and then write company",
    "We finished it. In the morning we start.",
    "Send it to me. So we can go.",
    "already written github.com/openai stays",
])
def test_ordinary_text_is_unchanged(text):
    assert format_spoken_urls(text, HOSTS) == text


def test_without_a_dictionary_unknown_names_need_a_lead_word(monkeypatch):
    monkeypatch.setattr("vaani.spoken_urls._dictionary", frozenset)
    assert format_spoken_urls("acme dot com is down", HOSTS) == "acme .com is down"
    assert format_spoken_urls("open acme dot com", HOSTS) == "open acme.com"


def test_missing_catalog_is_harmless(monkeypatch, tmp_path):
    monkeypatch.setattr("vaani.history_catalog.default_catalog_path", lambda: tmp_path / "none.sqlite")
    assert format_spoken_urls("open example dot com") == "open example.com"
