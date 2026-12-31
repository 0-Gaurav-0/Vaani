import pytest

from vaani.spoken_numbers import format_spoken_numbers


@pytest.mark.parametrize(("said", "written"), [
    ("the ratio is three to one", "the ratio is 3 to 1"),
    ("we need ten seats", "we need 10 seats"),
    ("buy five hundred credits", "buy 500 credits"),
    ("ticket one hundred twenty one is open", "ticket 121 is open"),
    ("one hundred and twenty", "120"),
    ("a hundred people", "100 people"),
    ("ten thousand rows, thousand columns", "10,000 rows, 1000 columns"),
    ("two thousand twenty six", "2026"),
    ("the twenty twenty six plan", "the 2026 plan"),
    ("see item twenty seven", "see item 27"),
    ("twenty-five cats", "25 cats"),
    ("version five point five", "version 5.5"),
    ("seventy two point five percent", "72.5%"),
    ("fifty per cent off", "50% off"),
    ("due on December twenty first", "due on December 21st"),
    ("two or three", "2 or 3"),
    ("one or two", "1 or 2"),
    ("step one", "step 1"),
    ("one dollar each", "1 dollar each"),
    ("between 3 and one", "between 3 and 1"),
    ("call at five thirty", "call at 5:30"),
    ("at ten fifteen", "at 10:15"),
    ("over two fifty orders", "over 250 orders"),
    ("waited one twenty minutes", "waited 120 minutes"),
    ("code six zero seven", "code 607"),
    ("it shows one nine six point six four", "it shows 196.64"),
    ("press two three", "press 2 3"),
    ("ids two, three, six", "ids 2, 3, 6"),
    ("zero errors", "0 errors"),
])
def test_spoken_numbers_become_digits(said, written):
    assert format_spoken_numbers(said) == written


@pytest.mark.parametrize("text", [
    "which one is better",
    "one of them failed",
    "close them one by one",
    "no one came",
    "one more thing",
    "the third one",
    "a new one year plan",
    "use two-factor login",
    "a one-on-one call",
    "the first and second rows",
    "kal do baje milte hain",
    "open example.com/two",
    "a lot of people",
])
def test_words_that_are_not_numbers_stay(text):
    assert format_spoken_numbers(text) == text
