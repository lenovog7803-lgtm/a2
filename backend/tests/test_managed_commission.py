"""Tests for managed fleet commission receipts; only disposable in-memory data."""
import asyncio
import uuid

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from managed_fleet import _receipt_amount, _recalc_trip_dict, build_managed_fleet_router


def test_receipt_amount_is_minor_units():
    assert _receipt_amount("100.01") == 10001
    for invalid in ("0", "-2", "1.001", "NaN", "Infinity", None):
        with pytest.raises(HTTPException):
            _receipt_amount(invalid)


def test_rollup_does_not_infer_legacy_receipts_or_convert_currency():
    result = _recalc_trip_dict({"commission_paid": True, "commission_rate": 8, "advances_amount": 3}, [
        {"rate": 1000, "payment_type": "vat"},
        {"rate": 250, "rate_currency": "BYN", "payment_type": "vat", "commission_receipts": [
            {"currency": "RUB", "method": "bank", "amount_minor": 800},
            {"currency": "BYN", "method": "cash", "amount_minor": 200},
            {"currency": "BYN", "method": "bank", "amount_minor": 150, "voided_at": "later"},
        ]},
    ])
    rub, byn = (result["currency_totals"][c] for c in ("RUB", "BYN"))
    assert (rub["total_freight"], byn["total_freight"], result["vat_freight"]) == (1000, 250, 1000)
    assert (rub["cash_received"], rub["bank_received"], rub["commission_remaining"]) == (0, 8, 0)
    assert (byn["commission_amount"], byn["cash_received"], byn["bank_received"], byn["commission_remaining"]) == (20, 2, 0, 18)


def test_commission_api_round_trip():
    AsyncMongoMockClient = pytest.importorskip("mongomock_motor").AsyncMongoMockClient

    async def scenario():
        db = AsyncMongoMockClient().get_database("commission_demo")
        app = FastAPI()

        def user():
            return {"id": "test-director"}

        app.include_router(build_managed_fleet_router(db, user))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            trip = (await api.post("/managed/trips", json={"start_date": "2026-12-01", "commission_rate": 8})).json()
            trip_id = trip["id"]
            r = await api.post(f"/managed/trips/{trip_id}/orders", json={"rate": 500, "rate_currency": "BYN"})
            assert r.status_code == 200 and r.json()["rate_currency"] == "BYN"
            order_id = r.json()["id"]
            assert (await api.post(f"/managed/trips/{trip_id}/orders", json={"rate": 1000})).json()["rate_currency"] == "RUB"
            base = f"/managed/orders/{order_id}/commission-receipts"
            bank = {"id": str(uuid.uuid4()), "method": "bank", "currency": "BYN", "amount": "12.37", "received_date": "2026-12-01"}
            cash = {**bank, "id": str(uuid.uuid4()), "method": "cash", "amount": "5.63"}
            for payment in (bank, bank, cash):
                assert (await api.post(base, json=payment)).status_code == 200
            assert (await api.post(base, json={**bank, "amount": "70"})).status_code == 409
            data = (await api.get(f"/managed/trips/{trip_id}")).json()
            assert len(data["orders"][0]["commission_receipts"]) == 2
            byn = data["trip"]["currency_totals"]["BYN"]
            assert (byn["bank_received"], byn["cash_received"], byn["commission_remaining"]) == (12.37, 5.63, 22.00)
            r = await api.delete(f"{base}/{cash['id']}")
            assert r.status_code == 200 and any(x.get("voided_at") for x in r.json()["commission_receipts"])
            dashboard = (await api.get("/managed/dashboard")).json()
            assert dashboard["currency_totals"]["BYN"]["cash_received"] == 0
            assert dashboard["currency_totals"]["BYN"]["bank_received"] == 12.37
            assert dashboard["total_freight"] == 1000
    asyncio.run(scenario())
