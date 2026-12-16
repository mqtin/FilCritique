"""Text comparison shared by the search (db.py) and the Wikidata matching (resolve.py)."""
from __future__ import annotations

import re
import unicodedata

_NOT_WORD = re.compile(r"[\W_]+")


def fold(text: str) -> str:
    """No case, accents, punctuation or spacing differences ("L’Été  meurtrier" → "l ete meurtrier").
    Letters outside Latin stay ("是枝裕和" is kept, so two different non-Latin titles never look alike)."""
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return " ".join(_NOT_WORD.split(text.casefold())).strip()
