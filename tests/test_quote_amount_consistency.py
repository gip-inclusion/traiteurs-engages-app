"""Le montant annoncé au client et les lignes
facturées doivent venir des mêmes valeurs."""

import datetime as _dt
from decimal import Decimal


def _seed_sent_quote_with_line(tva_rate):
    from sqlalchemy import select

    from database import session_factory
    from models import (
        Caterer,
        Company,
        Quote,
        QuoteLine,
        QuoteRequest,
        QuoteRequestStatus,
        QuoteStatus,
        User,
    )

    s = session_factory()
    try:
        acme = s.scalar(select(Company).where(Company.siret == "12345678901234"))
        caterer = s.scalar(select(Caterer).where(Caterer.siret == "98765432109876"))
        alice = s.scalar(select(User).where(User.email == "alice@test.local"))
        qr = QuoteRequest(
            company_id=acme.id,
            user_id=alice.id,
            guest_count=10,
            status=QuoteRequestStatus.sent_to_caterers,
            event_address="1 rue Test",
            event_city="Paris",
            event_zip_code="75001",
            event_date=_dt.date.today() + _dt.timedelta(days=30),
        )
        s.add(qr)
        s.flush()
        quote = Quote(
            quote_request_id=qr.id,
            caterer_id=caterer.id,
            reference=f"DEVIS-TST-{qr.id.hex[:6].upper()}",
            total_amount_ht=Decimal("250.00"),
            status=QuoteStatus.sent,
            lines=[
                QuoteLine(
                    position=0,
                    section="principal",
                    description="Plateau",
                    quantity=Decimal("10"),
                    unit_price_ht=Decimal("25"),
                    tva_rate=Decimal(tva_rate),
                )
            ],
        )
        s.add(quote)
        s.commit()
        return qr.id
    finally:
        s.close()


def test_client_card_shows_the_exact_ttc(client, login):
    qr_id = _seed_sent_quote_with_line("20")
    login("alice@test.local")
    page = client.get(f"/client/requests/{qr_id}").get_data(as_text=True)
    assert "300.00 EUR" in page
    assert "275.00 EUR" not in page, "TTC must not be approximated as HT x 1.1"
