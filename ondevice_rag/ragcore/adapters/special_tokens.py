'''Utilities for neutralizing ChatML control-token spellings in user content.'''
from __future__ import annotations

import re

# Insert a zero-width space so content cannot be parsed as a ChatML control token.
_SPECIAL_MARK = re.compile(r"<\|(?=[^<>|\s]{1,64}\|>)")
_SPECIAL_MARK_BREAK = "<\u200b|"


def neutralize_special_marks(text: str) -> str:
    '''Make ChatML token-looking strings ordinary text without changing other text.'''
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    return _SPECIAL_MARK.sub(_SPECIAL_MARK_BREAK, text)
