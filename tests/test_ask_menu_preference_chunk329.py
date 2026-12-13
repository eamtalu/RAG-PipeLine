"""Chunk 329: the Ask page's "Show the full menu" is a person's own display choice.

Edge step 141 (Ask redesign, focus mode): opening Ask folds the side menu to its icon strip unless
the person pinned the full menu. The page saves that choice as `app.is_ask_menu_full`; until this
field existed every such save would have been refused, as the theme's were before chunk 323.

    is_ask_menu_full   True or False, False until the person pins the menu
"""

import pytest

from app.services.preferences import areas


def test_the_full_menu_choice_is_true_or_false_and_starts_folded():
    assert areas.defaults("app")["is_ask_menu_full"] is False
    for value in (True, False):
        assert areas.validate("app", {"is_ask_menu_full": value}) == {"is_ask_menu_full": value}


def test_a_word_in_place_of_the_choice_is_refused():
    with pytest.raises(ValueError) as refused:
        areas.validate("app", {"is_ask_menu_full": "maybe"})
    assert str(refused.value).startswith("is_ask_menu_full:")


def test_it_is_saved_beside_the_other_app_choices_in_one_command():
    saved = areas.validate("app", {"is_ask_menu_full": True, "appearance": "dusk", "is_history_open": False})
    assert saved == {"is_ask_menu_full": True, "appearance": "dusk", "is_history_open": False}
