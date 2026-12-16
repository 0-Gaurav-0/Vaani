import pytest

from vaani.spoken_corrections import apply_spoken_corrections


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        (
            "Keep the draft. Send it to Nisha, oh no no no, I don't mean that, "
            "instead I meant send it to Gaurav. Then archive the draft.",
            "Keep the draft. Send it to Gaurav. Then archive the draft.",
        ),
        (
            "Send it to Nisha. Oh, no, no, no. I don’t mean that. Instead, I meant "
            "send it to Gaurav.",
            "Send it to Gaurav.",
        ),
        (
            "send it to Nisha oh no no no i don't mean that instead i meant send it to Gaurav",
            "send it to Gaurav",
        ),
        ("The meeting is Tuesday, no, Wednesday.", "The meeting is Wednesday."),
        ("The meeting is Tuesday—no—Wednesday.", "The meeting is Wednesday."),
        ("The meeting is Tuesday. No, I meant Wednesday.", "The meeting is Wednesday."),
        ("The meeting is Tuesday, no, Wednesday, no, Thursday.", "The meeting is Thursday."),
        ("Keep the note. Call Omar, no, call Sofia.", "Keep the note. Call Sofia."),
        ("It was Tuesday, no, it was Wednesday.", "It was Wednesday."),
        ("This is what Jane said. No, I meant this is what Omar said.", "This is what Omar said."),
        (
            "Write a summary. Call Dr. Patel. Scratch that. Email the full report.",
            "Write a summary. Email the full report.",
        ),
        ("Call at 3.5, no, 4.5.", "Call at 4.5."),
        ("Meeting Tuesday hai, nahi, mera matlab tha Wednesday ko meeting hai.",
         "Wednesday ko meeting hai."),
    ],
)
def test_apply_explicit_spoken_repairs(spoken, expected):
    assert apply_spoken_corrections(spoken) == expected


@pytest.mark.parametrize(
    "spoken",
    [
        "",
        "I do not want the original deadline.",
        "I don't mean that I want to leave.",
        "When I said Tuesday, I meant the date on the calendar.",
        "Remember, no changes until Thursday.",
        "I ask for help sometimes, no, thanks.",
        "I said no, no, no. I meant it seriously.",
        "I used scratch that yesterday twice.",
        "Leave it as Tuesday, no, I mean maybe Wednesday.",
        "Tell Nisha, no,",
        "Tell Nisha, no, I meant.",
        "No, I meant tomorrow.",
        "Tell Nisha. No, I don't mean that, instead I meant this.",
        'He said, "The meeting is Tuesday, no, Wednesday."',
        'He said, "Scratch that. Take this home."',
        'He said, "Wait.\nTuesday, no, Wednesday."',
        "He said, ‘The meeting is Tuesday, no, Wednesday.’",
        "He said, 'Tuesday, no, Wednesday.'",
        "Do not remove the literal cue `Tuesday, no, Wednesday`.",
        "Kal meeting nahi hai.",
    ],
)
def test_preserve_negation_quotes_and_incomplete_repairs(spoken):
    assert apply_spoken_corrections(spoken) == spoken
