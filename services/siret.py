"""Format du SIRET : exactement 14 chiffres ASCII.

`str.isdigit()` accepte aussi les chiffres Unicode (pleine chasse, arabes,
etc.) : un SIRET visuellement identique à celui d'une structure inscrite ne
la retrouvait pas et créait une structure jumelle.
"""

import re

_SIRET = re.compile(r"[0-9]{14}")


def is_valid_siret(value: str | None) -> bool:
    return value is not None and _SIRET.fullmatch(value) is not None
