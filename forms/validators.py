from wtforms.validators import ValidationError

from services.siret import is_valid_siret


def siret_format(form, field):
    if not is_valid_siret(field.data):
        raise ValidationError("Le SIRET doit comporter exactement 14 chiffres.")
