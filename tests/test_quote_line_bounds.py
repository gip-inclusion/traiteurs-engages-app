from decimal import Decimal

import pytest


LEGAL_TVA = {Decimal("0"), Decimal("2.1"), Decimal("5.5"), Decimal("10"), Decimal("20")}


def test_negative_unit_price_is_rejected():
    from services.quotes import lines_from_dicts

    with pytest.raises(ValueError):
        lines_from_dicts(
            [
                {
                    "section": "principal",
                    "description": "x",
                    "quantity": 1,
                    "unit_price_ht": -10,
                    "tva_rate": 10,
                }
            ]
        )


def test_negative_quantity_is_rejected():
    from services.quotes import lines_from_dicts

    with pytest.raises(ValueError):
        lines_from_dicts(
            [
                {
                    "section": "principal",
                    "description": "x",
                    "quantity": -1,
                    "unit_price_ht": 10,
                    "tva_rate": 10,
                }
            ]
        )


def test_illegal_tva_rate_is_rejected():
    from services.quotes import lines_from_dicts

    with pytest.raises(ValueError):
        lines_from_dicts(
            [
                {
                    "section": "principal",
                    "description": "x",
                    "quantity": 1,
                    "unit_price_ht": 10,
                    "tva_rate": 42,
                }
            ]
        )


def test_non_numeric_value_is_rejected():
    from services.quotes import lines_from_dicts

    with pytest.raises(ValueError):
        lines_from_dicts(
            [
                {
                    "section": "principal",
                    "description": "x",
                    "quantity": "NaN",
                    "unit_price_ht": 10,
                    "tva_rate": 10,
                }
            ]
        )


def test_valid_line_still_parses():
    from services.quotes import lines_from_dicts

    lines = lines_from_dicts(
        [
            {
                "section": "principal",
                "description": "plateau",
                "quantity": 20,
                "unit_price_ht": "12.50",
                "tva_rate": "10",
            }
        ]
    )
    assert len(lines) == 1
    assert lines[0].quantity == Decimal("20")
    assert lines[0].unit_price_ht == Decimal("12.50")
    assert lines[0].tva_rate == Decimal("10")


def test_overlong_description_is_rejected():
    from services.quotes import MAX_DESCRIPTION_LEN, lines_from_dicts

    with pytest.raises(ValueError):
        lines_from_dicts(
            [
                {
                    "section": "principal",
                    "description": "x" * (MAX_DESCRIPTION_LEN + 1),
                    "quantity": 1,
                    "unit_price_ht": 10,
                    "tva_rate": 10,
                }
            ]
        )


def _line(**overrides):
    line = {
        "section": "principal",
        "description": "x",
        "quantity": 1,
        "unit_price_ht": 10,
        "tva_rate": 10,
    }
    line.update(overrides)
    return line


@pytest.mark.parametrize(
    "overrides",
    [
        {"quantity": 10000, "unit_price_ht": 0.005},
        {"quantity": 0.0005, "unit_price_ht": 100000},
    ],
    ids=["price-3-decimals", "quantity-4-decimals"],
)
def test_values_finer_than_stored_precision_are_rejected(overrides):
    """L'arrondi à l'enregistrement faisait grossir
    les lignes facturées au-delà du total accepté."""
    from services.quotes import lines_from_dicts

    with pytest.raises(ValueError):
        lines_from_dicts([_line(**overrides)])


def test_values_at_stored_precision_are_kept_exactly():
    from services.quotes import lines_from_dicts

    (line,) = lines_from_dicts([_line(quantity=12.125, unit_price_ht=3.35)])
    assert line.quantity == Decimal("12.125")
    assert line.unit_price_ht == Decimal("3.35")


def test_unknown_section_is_rejected():
    """Une ligne en section « zz » était comptée dans
    les totaux sans figurer dans les tableaux présentés au client."""
    from services.quotes import lines_from_dicts

    with pytest.raises(ValueError):
        lines_from_dicts([_line(section="zz")])


@pytest.mark.parametrize("section", ["principal", "boissons", "extras"])
def test_displayed_sections_are_accepted(section):
    from services.quotes import lines_from_dicts

    (line,) = lines_from_dicts([_line(section=section)])
    assert line.section == section


def test_missing_section_defaults_to_principal():
    from services.quotes import lines_from_dicts

    line_dict = _line()
    del line_dict["section"]
    (line,) = lines_from_dicts([line_dict])
    assert line.section == "principal"
