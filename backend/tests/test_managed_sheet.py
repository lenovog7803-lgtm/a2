from managed_sheet import HEADERS, changes, records

def test_trip_then_order_and_update():
    t = [{'id':'t','name':'Рейс №7','start_date':'2026-12-01'}]
    row = list(records(t, []))[0]
    assert len(row) == len(HEADERS) and isinstance(row[2], int)
    orders = [{'trip_id':'t', 'id':'1', 'client_contact':'Иван', 'client_phone':'+375', 'client_email':'i@example.com'},
              {'trip_id':'t', 'id':'2', 'direction':'backward', 'rate':789, 'rate_currency':'BYN'}]
    rows = list(records(t, orders))
    assert rows[0][9:12] == ['Иван','+375','i@example.com']
    assert rows[1][6:8] == [789,'BYN'] and rows[1][14]=='Обратка'
    assert changes(rows, [HEADERS,row])[1] == 3
    assert not changes(rows,[HEADERS,*rows])[0]
    edits,_ = changes([rows[1]], [HEADERS,*rows])
    assert edits[0]['range'].endswith('W2')
    orders[1]['rate']=500
    edits,_ = changes(list(records(t,orders)), [HEADERS,*reversed(rows)])
    assert len(edits)==1 and edits[0]['range'].endswith('A2:X2')

def test_payment():
    from managed_sheet import payment_form
    assert payment_form({'payment_type':'vat'}) == 'Безнал с НДС'
    assert payment_form({'payment_type':'cash','payment_terms':'безнал по оригиналам'}) == 'Безнал без НДС'
    assert payment_form({'payment_type':'cash','payment_terms':'наличными'}) == 'Наличные'
    assert payment_form({'payment_type':'cash'}) == 'Нал / без НДС'
