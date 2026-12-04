"""Contrôle de forme des prénoms et noms saisis librement.

Ces valeurs sont reprises dans des messages officiels de la plateforme
(courriels, notifications) : on n'accepte que ce qui ressemble à un nom de
personne, sans chiffres ni ponctuation, pour qu'elles ne puissent pas porter
une consigne ou un numéro de téléphone.
"""

import re

PERSON_NAME_MAX_LENGTH = 50

# Mots composés uniquement de lettres (accentuées comprises, ni chiffres ni
# soulignés), séparés par une seule espace, un tiret ou une apostrophe :
# « Jean-Pierre », « D'Arc », « Le Gall », « N’Diaye ». Les points sont refusés
# pour qu'un lien ou une adresse e-mail ne puisse pas être saisi comme nom.
# Même expression que dans le dépôt le-marche (lemarche/users/validators.py).
_PERSON_NAME = re.compile(r"[^\W\d_]+(?:[ '’-][^\W\d_]+)*")


def normalize_person_name(value: str | None) -> str:
    return " ".join((value or "").split())


def person_name_error(value: str) -> str | None:
    if len(value) > PERSON_NAME_MAX_LENGTH:
        return (
            f"Le prénom et le nom ne peuvent pas dépasser "
            f"{PERSON_NAME_MAX_LENGTH} caractères."
        )
    if not _PERSON_NAME.fullmatch(value):
        return (
            "Le prénom et le nom ne peuvent contenir que des lettres, des "
            "espaces, des tirets et des apostrophes."
        )
    return None
