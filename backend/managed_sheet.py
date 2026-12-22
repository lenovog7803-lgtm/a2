"""One-way managed trip register. Never import sheet cells into the CRM."""
import asyncio
import logging
import re
from datetime import date

SHEET = '1qtuq4IZfyWlcT4G_o__xfLLbd7Yd4x8zaej6otoP5rc'
HEADERS = ["Рейс","№ заявки","Загрузка","Выгрузка","Откуда","Куда","Ставка","Валюта","Заказчик","Контактное лицо","Телефон","Электронная почта","Адрес загрузки","Адрес выгрузки","Направление","Машина","№ у клиента","Форма оплаты","Условия оплаты","Тел. загрузки","Тел. выгрузки","Груз","Статус","ID CRM"]
changed = asyncio.Event()
state = 'starting'
log = logging.getLogger(__name__)


def serial(value):
    try:
        return (date.fromisoformat(str(value)[:10]) - date(1899, 12, 30)).days
    except ValueError:
        return str(value or '')


def payment_form(order):
    if not order:
        return ''
    if order.get('payment_type') == 'vat':
        return 'Безнал с НДС'
    terms = str(order.get('payment_terms') or '').lower()
    bank = re.search(r'безнал|на (?:расч[её]тный сч[её]т|р/с)|банковским переводом', terms)
    cash = re.search(r'\bнал(?:ичн[а-яё]*)?\b', terms)
    if bank and not cash:
        return 'Безнал без НДС' if order.get('payment_type') == 'cash' else 'Безнал'
    if cash and not bank:
        return 'Наличные'
    return 'Нал / без НДС' if order.get('payment_type') == 'cash' else 'Уточнить'


def records(trips, orders):
    grouped = {}
    for o in orders:
        grouped.setdefault(o['trip_id'], []).append(o)
    for t in trips:
        tid = t['id']
        for o in grouped.get(tid) or [{}]:
            status = 'Закрыт' if t.get('status') == 'closed' else 'В работе'
            if o.get('status') == 'cancelled':
                status = 'Отменена'
            row = [t.get('name') or f"Рейс №{t.get('trip_number')}", o.get('order_number'),
                   serial(o.get('load_date') if o else t.get('start_date')), serial(o.get('unload_date')),
                   o.get('route_from'), o.get('route_to'), o.get('rate'),
                   (o.get('rate_currency') or 'RUB') if o else '', o.get('client_name'),
                   o.get('client_contact'), o.get('client_phone'), o.get('client_email'),
                   o.get('address_from'), o.get('address_to'),
                   ('Обратка' if o.get('direction') == 'backward' else 'Прямой') if o else '',
                   t.get('truck_plate'), o.get('client_order_number'), payment_form(o), o.get('payment_terms'),
                   o.get('pickup_phone'), o.get('delivery_phone'), o.get('cargo'), status,
                   'crm:' + tid + ':' + o.get('id', '')]
            yield ['' if v is None else v for v in row]


def changes(rows, current):
    if not current or current[0] != HEADERS:
        raise ValueError('Unexpected register headers')
    by_id = {r[23]: i for i, r in enumerate(current, 1)
             if len(r) >= 24 and str(r[23]).startswith('crm:')}
    last = len(current)
    result = []
    for row in rows:
        key = row[-1]
        index = by_id.pop(key, None)
        if not index:
            index = by_id.pop(key.rsplit(':', 1)[0] + ':', None)
        if not index:
            last += 1
            index = last
        elif current[index-1][:24] == row:
            continue
        result.append({'range': f"'Рейсы'!A{index}:X{index}", 'values': [row]})
    for index in by_id.values():
        if current[index-1][22] != 'Удалено':
            result.append({'range': f"'Рейсы'!W{index}", 'values': [['Удалено']]})
    return result, last


def sync(token, rows):
    from oauth_google import make_user_credentials
    creds, _ = make_user_credentials(token)
    try:
        return write_rows(creds, rows)
    except Exception as exc:
        if getattr(exc, 'status_code', 0) not in (403,404):
            raise
        # The CRM Sheets bot can write only if the owner shared this file.
        from google.oauth2.service_account import Credentials
        from load_credentials import get_credentials_path
        bot = Credentials.from_service_account_file(get_credentials_path(),
            scopes=['https://www.googleapis.com/auth/spreadsheets'])
        if bot.service_account_email != 'crm-bot@a2group-crm.iam.gserviceaccount.com':
            raise
        return write_rows(bot, rows)


def write_rows(creds, rows):
    from googleapiclient.discovery import build
    api = build('sheets', 'v4', credentials=creds, cache_discovery=False).spreadsheets()
    current = api.values().get(spreadsheetId=SHEET, range="'Рейсы'!A:X",
                               valueRenderOption='UNFORMATTED_VALUE').execute().get('values', [])
    edits, last = changes(rows, current)
    if not edits:
        return
    if last > 1000:
        meta = api.get(spreadsheetId=SHEET, fields='sheets(properties(sheetId,gridProperties(rowCount)))').execute()
        size = next(s['properties']['gridProperties']['rowCount'] for s in meta['sheets']
                    if s['properties']['sheetId'] == 931041812)
        if size < last:
            api.batchUpdate(spreadsheetId=SHEET, body={'requests': [{'appendDimension': {
                'sheetId': 931041812, 'dimension': 'ROWS', 'length': last - size + 500}}]}).execute()
    api.values().batchUpdate(spreadsheetId=SHEET, body={'valueInputOption':'RAW', 'data': edits}).execute()


async def run(db):
    global state
    previous = None
    while True:
        changed.clear()
        await asyncio.sleep(1)
        delay = 300
        try:
            trips = await db.managed_trips.find({'deleted': {'$ne': True}}).sort('trip_number', 1).to_list(None)
            orders = await db.managed_orders.find({}, {'source_file_bytes': 0}).sort('created_at', 1).to_list(None)
            rows = list(records(trips, orders))
            if rows != previous:
                token = await db.oauth_tokens.find_one({'_id':'google'}, {'_id':0})
                if token:
                    await asyncio.to_thread(sync, token, rows)
                    previous = rows
                    state = "ready"
                else:
                    state = "not_connected"
                    delay = 60
        except Exception as exc:
            state = {403: 'forbidden', 404: 'not_found', 401: 'auth'}.get(getattr(exc, 'status_code', 0), 'retrying')
            log.warning('Managed register sync failed: %s (%s)', type(exc).__name__, getattr(exc, 'status_code', ''))
            delay = 30
        try:
            await asyncio.wait_for(changed.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
