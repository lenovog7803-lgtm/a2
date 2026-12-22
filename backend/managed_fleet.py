import re
import json
import uuid
from pymongo import ReturnDocument
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from typing import Optional
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import Response
from starlette.datastructures import UploadFile as FormUpload
from urllib.parse import quote

MAX_ORDER_FILE_BYTES = 10 * 1024 * 1024
ORDER_PUBLIC_FIELDS = {"_id": 0, "source_file_bytes": 0}


def _order_file_type(content: bytes) -> Optional[str]:
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    if content.startswith(b"BM"):
        return "image/bmp"
    return None


async def _order_input(request: Request) -> tuple[dict, dict]:
    """Accept legacy JSON and an optional original attached in the same save."""
    attachment = {}
    try:
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            async with request.form(max_files=1, max_fields=1) as form:
                payload = json.loads(form.get("data") or "{}")
                uploaded = form.get("file")
                if isinstance(uploaded, FormUpload):
                    content = await uploaded.read(MAX_ORDER_FILE_BYTES + 1)
                    if len(content) > MAX_ORDER_FILE_BYTES:
                        raise HTTPException(413, "Файл заявки должен быть не больше 10 МБ")
                    content_type = _order_file_type(content)
                    if not content_type:
                        raise HTTPException(415, "Прикрепите PDF, JPEG, PNG, WebP или BMP")
                    filename = (uploaded.filename or "Заявка").replace(chr(92), "/").rsplit("/", 1)[-1]
                    filename = re.sub(r"[\x00-\x1f\x7f]", "", filename).strip()[:180] or "Заявка"
                    attachment = {
                        "source_file": {"name": filename, "type": content_type, "size": len(content)},
                        "source_file_bytes": content,
                    }
        else:
            payload = await request.json()
    except (ValueError, TypeError):
        raise HTTPException(422, "Не удалось прочитать поля заявки") from None
    if not isinstance(payload, dict):
        raise HTTPException(422, "Ожидается объект с полями заявки")
    return payload, attachment


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def _f(v) -> float:
    try:
        return float(v or 0)
    except (ValueError, TypeError):
        return 0.0

CURRENCIES = ("RUB", "BYN")
METHODS = ("cash", "bank")


def _currency(value):
    if not isinstance(value, str) or value not in CURRENCIES:
        raise HTTPException(422, "Выберите RUB или BYN")
    return value


def _minor(value):
    try:
        n = Decimal(str(value or 0))
        return int((n * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if n.is_finite() else 0
    except (InvalidOperation, ValueError):
        return 0


def _receipt_amount(value):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or not (0 < n <= 1_000_000_000) or n != n.quantize(Decimal("0.01")):
            raise ValueError
        return _minor(n)
    except (InvalidOperation, ValueError):
        raise HTTPException(422, "Введите положительную сумму, не больше двух знаков после запятой") from None


def _valid_date(value):
    if not value:
        return datetime.now(ZoneInfo("Europe/Minsk")).date().isoformat()
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value or parsed > datetime.now(ZoneInfo("Europe/Minsk")).date():
            raise ValueError
        return value
    except (TypeError, ValueError):
        raise HTTPException(422, "Укажите дату фактического получения, не позже сегодняшней") from None


def _commission_for_order(order, rate):
    if order.get("is_my_load") is False:
        return 0
    try:
        return _minor(Decimal(str(order.get("rate") or 0)) * Decimal(str(rate)) / 100)
    except InvalidOperation:
        return 0


def _currency_totals(trip, orders, rate):
    keys = ("total_freight", "my_freight", "vat_freight", "commission_amount", "cash_received", "bank_received")
    totals = {c: dict.fromkeys(keys, 0) for c in CURRENCIES}
    applied = dict.fromkeys(CURRENCIES, 0)
    for o in orders:
        currency = o.get("rate_currency", "RUB")
        if currency not in totals:
            continue
        b = totals[currency]
        freight = _minor(o.get("rate"))
        b["total_freight"] += freight
        if o.get("payment_type") == "vat":
            b["vat_freight"] += freight
        if o.get("is_my_load") is not False:
            b["my_freight"] += freight
            b["commission_amount"] += _commission_for_order(o, rate)
        for receipt in o.get("commission_receipts") or []:
            cur, method = receipt.get("currency"), receipt.get("method")
            if receipt.get("voided_at") or cur not in totals or method not in METHODS:
                continue
            amount = receipt.get("amount_minor")
            if not isinstance(amount, int) or amount <= 0:
                continue
            totals[cur][f"{method}_received"] += amount
            if cur == currency:
                applied[cur] += amount
    for cur, vals in totals.items():
        advance = max(0, _minor(trip.get("advances_amount"))) if cur == "RUB" else 0
        vals["advances_amount"] = advance
        vals["commission_paid_sum"] = vals["cash_received"] + vals["bank_received"]
        # A legacy trip-wide flag has no per-order or per-method details.
        # Keep its RUB balance closed without inventing receipts or applying it to BYN.
        legacy_settled = cur == "RUB" and bool(trip.get("commission_paid"))
        vals["commission_remaining"] = 0 if legacy_settled else max(0, vals["commission_amount"] - advance - applied[cur])
        totals[cur] = {k: v / 100 for k, v in vals.items()}
    return totals


def _sum_currency_totals(trips):
    result = {c: {} for c in CURRENCIES}
    for t in trips:
        groups = t.get("currency_totals") or {"RUB": {k: t.get(k, 0) for k in (
            "total_freight", "my_freight", "vat_freight", "commission_amount", "commission_remaining",
            "advances_amount", "commission_paid_sum", "cash_received", "bank_received")}}
        for currency, totals in groups.items():
            if currency not in result:
                continue
            for key, amount in totals.items():
                if key == "commission_remaining" and currency == "RUB" and t.get("commission_paid"):
                    amount = 0
                result[currency][key] = result[currency].get(key, 0) + _minor(amount)
    return {c: {k: v / 100 for k, v in group.items()} for c, group in result.items()}


def _recalc_trip_dict(trip: dict, orders: list) -> dict:
    """Пересчёт финансовых показателей рейса."""
    comm_rate = _f(trip.get('commission_rate') if trip.get('commission_rate') is not None else 8.0)
    totals = _currency_totals(trip, orders, comm_rate)
    rub = totals["RUB"]
    fuel_vat_plan = _f(trip.get('fuel_vat_plan', 115000.0))
    fuel_vat_remaining = max(0.0, round(fuel_vat_plan - rub["vat_freight"], 2))
    fuel_vat_completed = rub["vat_freight"] >= fuel_vat_plan

    load_dates = [o['load_date'] for o in orders if o.get('load_date')]
    unload_dates = [o['unload_date'] for o in orders if o.get('unload_date')]

    routes = ""
    if orders:
        first_from = orders[0].get('route_from') or ''
        last_to = orders[-1].get('route_to') or ''
        if first_from or last_to:
            routes = f"{first_from} → {last_to}".strip(" →")

    return {
        **rub,
        'currency_totals': totals,
        'fuel_vat_plan': fuel_vat_plan,
        'fuel_vat_remaining': fuel_vat_remaining,
        'fuel_vat_completed': fuel_vat_completed,
        'commission_rate': comm_rate,
        'commission_paid': bool(trip.get('commission_paid', False)),
        'orders_count': len(orders),
        'first_load_date': min(load_dates) if load_dates else '',
        'last_unload_date': max(unload_dates) if unload_dates else '',
        'route_summary': routes,
    }


def build_managed_fleet_router(db, require_user):
    from managed_sheet import changed
    router = APIRouter(prefix="/managed", tags=["managed_fleet"])

    async def _recalc_managed_trip(trip_id: str):
        trip = await db.managed_trips.find_one({"id": trip_id}, {"_id": 0})
        if not trip:
            return
        orders = await db.managed_orders.find({"trip_id": trip_id}, ORDER_PUBLIC_FIELDS).to_list(1000)
        calc = _recalc_trip_dict(trip, orders)
        await db.managed_trips.update_one({"id": trip_id}, {"$set": calc})
        changed.set()

    @router.get("/dashboard")
    async def get_dashboard(month: str = "", user: dict = Depends(require_user)):
        def _trip_ref_date(t: dict) -> str:
            return str(t.get("last_unload_date") or t.get("start_date") or t.get("created_at") or "")

        all_trips = await db.managed_trips.find({"deleted": {"$ne": True}}, {"_id": 0}).to_list(1000)
        all_trips.sort(key=_trip_ref_date, reverse=True)
        months = sorted({
            _trip_ref_date(t)[:7]
            for t in all_trips
            if _trip_ref_date(t)[:7]
        }, reverse=True)
        cur_month = month
        trips = [
            t for t in all_trips
            if not cur_month or _trip_ref_date(t)[:7] == cur_month
        ]

        sums = _sum_currency_totals(trips)
        rub = sums["RUB"]
        active_count = sum(1 for t in trips if t.get("status") != "closed")
        closed_count = sum(1 for t in trips if t.get("status") == "closed")
        vat_completed_count = sum(1 for t in trips if t.get("fuel_vat_completed"))

        # Помесячная статистика для графика (по всем месяцам по порядку)
        by_month_map = {}
        trips_by_month = {}
        for t in all_trips:
            m_key = _trip_ref_date(t)[:7]
            if not m_key:
                continue
            trips_by_month.setdefault(m_key, []).append(t)
            bucket = by_month_map.setdefault(m_key, {
                "month": m_key,
                "commission_amount": 0.0,
                "total_freight": 0.0,
                "my_freight": 0.0,
                "vat_freight": 0.0,
                "trips_count": 0,
            })
            bucket["commission_amount"] = round(bucket["commission_amount"] + _f(t.get("commission_amount")), 2)
            bucket["total_freight"] = round(bucket["total_freight"] + _f(t.get("total_freight")), 2)
            bucket["my_freight"] = round(bucket["my_freight"] + _f(t.get("my_freight")), 2)
            bucket["vat_freight"] = round(bucket["vat_freight"] + _f(t.get("vat_freight")), 2)
            bucket["trips_count"] += 1
        by_month = [{**by_month_map[k], "currency_totals": _sum_currency_totals(trips_by_month[k])}
                    for k in sorted(by_month_map.keys())]

        return {
            "month": cur_month,
            "months": months,
            "by_month": by_month,
            **{key: rub.get(key, 0) for key in ("total_freight", "my_freight", "vat_freight",
                                                "commission_amount", "advances_amount",
                                                "commission_remaining", "commission_paid_sum")},
            "currency_totals": sums,
            "trips_count": len(trips),
            "active_count": active_count,
            "closed_count": closed_count,
            "vat_completed_count": vat_completed_count,
            "trips": trips,
        }

    @router.get("/trips")
    async def list_trips(user: dict = Depends(require_user)):
        trips = await db.managed_trips.find({"deleted": {"$ne": True}}, {"_id": 0}).sort("created_at", -1).to_list(1000)
        # Убедимся, что все вычисленные поля свежие
        for t in trips:
            if 'fuel_vat_plan' not in t:
                t['fuel_vat_plan'] = 115000.0
            if 'commission_rate' not in t:
                t['commission_rate'] = 8.0
        return {"trips": trips}

    @router.post("/trips")
    async def create_trip(payload: dict = Body(...), user: dict = Depends(require_user)):
        start_date = payload.get("start_date") or datetime.now().strftime("%Y-%m-%d")
        try:
            d_obj = datetime.strptime(start_date, "%Y-%m-%d")
        except (TypeError, ValueError):
            raise HTTPException(422, "Дата старта должна быть в формате ГГГГ-ММ-ДД") from None
        date_fmt = d_obj.strftime("%d.%m.%Y")

        last = await db.managed_trips.find({}, {"_id": 0, "trip_number": 1}).sort("trip_number", -1).limit(1).to_list(1)
        previous = int(last[0].get("trip_number") or 0) if last else 0
        counter = {"_id": "trip_number"}
        await db.managed_counters.update_one(counter, {"$max": {"value": previous}}, upsert=True)
        sequence = await db.managed_counters.find_one_and_update(
            counter, {"$inc": {"value": 1}}, return_document=ReturnDocument.AFTER,
        )
        next_num = sequence["value"]

        default_name = f"Рейс №{next_num} от {date_fmt}"
        name = (payload.get("name") or "").strip() or default_name

        trip = {
            "id": str(uuid.uuid4()),
            "trip_number": next_num,
            "name": name,
            "truck_plate": (payload.get("truck_plate") or "").strip(),
            "start_date": start_date,
            "fuel_vat_plan": _f(payload.get("fuel_vat_plan", 115000.0)),
            "commission_rate": _f(payload.get("commission_rate") if payload.get("commission_rate") is not None else 8.0),
            "advances_amount": _f(payload.get("advances_amount") or 0.0),
            "commission_paid": False,
            "status": payload.get("status") or "active",  # active | closed
            "notes": payload.get("notes") or "",
            "created_by": user.get("id", ""),
            "created_at": now_iso(),
            "deleted": False,
        }
        calc = _recalc_trip_dict(trip, [])
        trip.update(calc)

        await db.managed_trips.insert_one(dict(trip))
        changed.set()
        trip.pop("_id", None)
        return trip

    @router.get("/trips/{trip_id}")
    async def get_trip(trip_id: str, user: dict = Depends(require_user)):
        trip = await db.managed_trips.find_one({"id": trip_id, "deleted": {"$ne": True}}, {"_id": 0})
        if not trip:
            raise HTTPException(404, "Рейс не найден")
        orders = await db.managed_orders.find({"trip_id": trip_id}, ORDER_PUBLIC_FIELDS).sort("load_date", 1).to_list(500)
        calc = _recalc_trip_dict(trip, orders)
        trip.update(calc)
        for order in orders:
            order["commission_expected_minor"] = _commission_for_order(order, calc["commission_rate"])
        return {
            "trip": trip,
            "orders": orders,
            "forward": [o for o in orders if o.get("direction") != "backward"],
            "backward": [o for o in orders if o.get("direction") == "backward"],
        }

    @router.patch("/trips/{trip_id}")
    async def update_trip(trip_id: str, payload: dict = Body(...), user: dict = Depends(require_user)):
        trip = await db.managed_trips.find_one({"id": trip_id, "deleted": {"$ne": True}}, {"_id": 0})
        if not trip:
            raise HTTPException(404, "Рейс не найден")

        upd = {}
        for k in ("name", "truck_plate", "start_date", "status", "notes"):
            if k in payload:
                upd[k] = payload[k]
        for k in ("fuel_vat_plan", "commission_rate", "advances_amount"):
            if k in payload:
                upd[k] = _f(payload[k])
        if "commission_paid" in payload:
            upd["commission_paid"] = bool(payload["commission_paid"])

        if upd:
            await db.managed_trips.update_one({"id": trip_id}, {"$set": upd})

        await _recalc_managed_trip(trip_id)
        return await db.managed_trips.find_one({"id": trip_id}, {"_id": 0})

    @router.delete("/trips/{trip_id}")
    async def delete_trip(trip_id: str, user: dict = Depends(require_user)):
        await db.managed_trips.update_one({"id": trip_id}, {"$set": {"deleted": True}})
        changed.set()
        return {"ok": True}

    @router.post("/trips/{trip_id}/orders")
    async def create_order(trip_id: str, request: Request, user: dict = Depends(require_user)):
        payload, attachment = await _order_input(request)
        rate_currency = _currency(payload.get("rate_currency", "RUB"))
        active_trip = {"id": trip_id, "deleted": {"$ne": True}}
        trip = await db.managed_trips.find_one(active_trip, {"_id": 0})
        if not trip:
            raise HTTPException(404, "Рейс не найден")

        if "order_counter" not in trip:
            previous = 0
            async for existing in db.managed_orders.find({"trip_id": trip_id}, {"order_number": 1}):
                match = re.fullmatch(r"Б\d+-(\d+)/\d{4}", existing.get("order_number") or "")
                if match:
                    previous = max(previous, int(match[1]))
            await db.managed_trips.update_one(active_trip, {"$max": {"order_counter": previous}})
        updated = await db.managed_trips.find_one_and_update(
            active_trip, {"$inc": {"order_counter": 1}},
            projection={"trip_number": 1, "order_counter": 1},
            return_document=ReturnDocument.AFTER,
        )
        if not updated:
            raise HTTPException(404, "Рейс не найден")
        order_number = f"Б{updated['trip_number']}-{updated['order_counter']:02d}/{datetime.now().year}"

        order = {
            "id": str(uuid.uuid4()),
            "trip_id": trip_id,
            "order_number": order_number,
            "client_order_number": (payload.get("client_order_number") or "").strip(),
            "direction": payload.get("direction") or "forward",
            "client_name": (payload.get("client_name") or "").strip(),
            "client_contact": str(payload.get("client_contact") or "").strip()[:180],
            "client_email": str(payload.get("client_email") or "").strip()[:254],
            "client_phone": str(payload.get("client_phone") or "").strip()[:80],
            "pickup_phone": str(payload.get("pickup_phone") or "").strip()[:80],
            "delivery_phone": str(payload.get("delivery_phone") or "").strip()[:80],
            "cargo_owner": (payload.get("cargo_owner") or "").strip(),
            "route_from": (payload.get("route_from") or "").strip(),
            "address_from": (payload.get("address_from") or "").strip(),
            "route_to": (payload.get("route_to") or "").strip(),
            "address_to": (payload.get("address_to") or "").strip(),
            "load_date": payload.get("load_date") or "",
            "unload_date": payload.get("unload_date") or "",
            "cargo": payload.get("cargo") or "",
            "weight_tons": _f(payload.get("weight_tons")),
            "volume_m3": _f(payload.get("volume_m3")),
            "rate": _f(payload.get("rate")),
            "rate_currency": rate_currency,
            "payment_type": "vat" if payload.get("payment_type") == "vat" else "cash",
            "payment_terms": (payload.get("payment_terms") or "").strip(),
            "is_my_load": bool(payload.get("is_my_load", True)),
            "status": payload.get("status") or "active",
            "notes": payload.get("notes") or "",
            "created_at": now_iso(),
        }
        await db.managed_orders.insert_one({**order, **attachment})
        if attachment:
            order["source_file"] = attachment["source_file"]
        await _recalc_managed_trip(trip_id)
        order.pop("_id", None)
        return order

    @router.get("/orders/{order_id}")
    async def get_order(order_id: str, user: dict = Depends(require_user)):
        order = await db.managed_orders.find_one({"id": order_id}, ORDER_PUBLIC_FIELDS)
        if not order:
            raise HTTPException(404, "Заявка не найдена")
        return order

    @router.patch("/orders/{order_id}")
    async def update_order(order_id: str, request: Request, user: dict = Depends(require_user)):
        payload, attachment = await _order_input(request)
        order = await db.managed_orders.find_one({"id": order_id}, ORDER_PUBLIC_FIELDS)
        if not order:
            raise HTTPException(404, "Заявка не найдена")

        upd = {}
        for key in ("client_phone", "pickup_phone", "delivery_phone"):
            if key in payload:
                upd[key] = str(payload[key] or "").strip()[:80]
        for key, limit in (("client_contact", 180), ("client_email", 254)):
            if key in payload:
                upd[key] = str(payload[key] or "").strip()[:limit]
        upd.update(attachment)
        for k in ("direction", "client_order_number", "client_name", "cargo_owner", "route_from", "address_from", "route_to", "address_to", "load_date", "unload_date", "cargo", "payment_terms", "notes", "status"):
            if k in payload:
                upd[k] = payload[k]
        for k in ("weight_tons", "volume_m3", "rate"):
            if k in payload:
                upd[k] = _f(payload[k])
        if "rate_currency" in payload:
            upd["rate_currency"] = _currency(payload["rate_currency"])
        if "payment_type" in payload:
            upd["payment_type"] = "vat" if payload["payment_type"] == "vat" else "cash"
        if "is_my_load" in payload:
            upd["is_my_load"] = bool(payload["is_my_load"])

        if upd:
            await db.managed_orders.update_one({"id": order_id}, {"$set": upd})
            await _recalc_managed_trip(order["trip_id"])

        return await db.managed_orders.find_one({"id": order_id}, ORDER_PUBLIC_FIELDS)

    async def _commission_order(order_id):
        order = await db.managed_orders.find_one({"id": order_id}, ORDER_PUBLIC_FIELDS)
        if not order:
            raise HTTPException(404, "Заявка не найдена")
        trip = await db.managed_trips.find_one(
            {"id": order["trip_id"], "deleted": {"$ne": True}}, {"_id": 0, "commission_rate": 1}
        )
        if trip is None:
            raise HTTPException(404, "Заявка не найдена")
        rate = trip.get("commission_rate")
        order["commission_expected_minor"] = _commission_for_order(order, 8 if rate is None else rate)
        return order

    @router.post("/orders/{order_id}/commission-receipts")
    async def add_commission_receipt(order_id: str, payload: dict = Body(...), user: dict = Depends(require_user)):
        order = await _commission_order(order_id)
        if order.get("is_my_load") is False:
            raise HTTPException(422, "Комиссия отмечается только для своей загрузки")
        try:
            receipt_id = str(uuid.UUID(str(payload.get("id"))))
        except (ValueError, AttributeError):
            raise HTTPException(422, "Некорректный номер поступления") from None
        method = payload.get("method")
        if method not in METHODS:
            raise HTTPException(422, "Выберите наличные или перевод на счёт")
        receipt = {
            "id": receipt_id, "method": method,
            "currency": _currency(payload.get("currency")),
            "amount_minor": _receipt_amount(payload.get("amount")),
            "received_date": _valid_date(payload.get("received_date")),
            "created_at": now_iso(), "created_by": user.get("id", ""),
        }
        await db.managed_orders.update_one(
            {"id": order_id, "is_my_load": {"$ne": False}, "commission_receipts.id": {"$ne": receipt_id}},
            {"$push": {"commission_receipts": receipt}},
        )
        result = await _commission_order(order_id)
        existing = next((p for p in result.get("commission_receipts", []) if p.get("id") == receipt_id), None)
        if not existing or any(existing.get(k) != receipt[k] for k in ("method", "currency", "amount_minor", "received_date")):
            raise HTTPException(409, "Не удалось записать поступление. Обновите заявку.")
        await _recalc_managed_trip(order["trip_id"])
        return result

    @router.delete("/orders/{order_id}/commission-receipts/{receipt_id}")
    async def void_commission_receipt(order_id: str, receipt_id: str, user: dict = Depends(require_user)):
        order = await _commission_order(order_id)
        if not any(p.get("id") == receipt_id for p in order.get("commission_receipts", [])):
            raise HTTPException(404, "Поступление не найдено")
        await db.managed_orders.update_one(
            {"id": order_id, "commission_receipts": {"$elemMatch": {"id": receipt_id, "voided_at": {"$exists": False}}}},
            {"$set": {"commission_receipts.$.voided_at": now_iso(), "commission_receipts.$.voided_by": user.get("id", "")}},
        )
        await _recalc_managed_trip(order["trip_id"])
        return await _commission_order(order_id)

    @router.get("/orders/{order_id}/file")
    async def download_order_file(order_id: str, user: dict = Depends(require_user)):
        order = await db.managed_orders.find_one({"id": order_id}, {
            "trip_id": 1, "source_file": 1, "source_file_bytes": 1,
        })
        if not order or not order.get("source_file_bytes"):
            raise HTTPException(404, "Файл заявки не найден")
        trip = await db.managed_trips.find_one({"id": order["trip_id"], "deleted": {"$ne": True}}, {"_id": 1})
        if not trip:
            raise HTTPException(404, "Файл заявки не найден")
        meta = order["source_file"]
        return Response(
            order["source_file_bytes"], media_type=meta["type"],
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(meta['name'], safe='')}",
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.delete("/orders/{order_id}")
    async def delete_order(order_id: str, user: dict = Depends(require_user)):
        order = await db.managed_orders.find_one({"id": order_id}, ORDER_PUBLIC_FIELDS)
        if not order:
            raise HTTPException(404, "Заявка не найдена")
        await db.managed_orders.delete_one({"id": order_id})
        await _recalc_managed_trip(order["trip_id"])
        return {"ok": True}

    return router
