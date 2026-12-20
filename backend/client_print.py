"""Generate disposable paper copies of the two public Google Docs."""
import re
from io import BytesIO

import requests
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject

# Original pixel sizes of the two A2 header assets and combined seal/signature.
HEADER = {(799, 312), (2000, 498)}
STAMPS = {(281, 242), (304, 287)}


def strip_stamp(page):
    resources = page['/Resources']
    objects = resources.get('/XObject', {})
    stamps = set()
    for name, ref in objects.items():
        obj = ref.get_object()
        size = (obj.get('/Width'), obj.get('/Height'))
        if size in STAMPS:
            stamps.add(name)
        elif size not in HEADER:
            raise ValueError('Изменился шаблон документа. Проверьте печать и подпись.')
    if not stamps:
        return
    # Keep vector strokes and fills (including the table grid) untouched.
    stream = page.get_contents()
    stream.operations = [(args, op) for args, op in stream.operations
                         if not (op == b'Do' and args[0] in stamps)]
    page.replace_contents(stream)
    clean = DictionaryObject(resources)
    clean[NameObject('/XObject')] = DictionaryObject({k:v for k,v in objects.items() if k not in stamps})
    page[NameObject('/Resources')] = clean


def document_id(url):
    match = re.match(r'https://docs\.google\.com/document/(?:u/\d+/)?d/([\w-]+)(?:[/?#]|$)', url or '')
    if not match:
        raise ValueError('Сначала создайте заявку-договор и акт для клиента')
    return match[1]


def export_pdf(url):
    # Never use the owner's OAuth credentials for user-editable URLs.
    response = requests.get(
        f'https://docs.google.com/document/d/{document_id(url)}/export?format=pdf',
        timeout=(5, 25),
    )
    response.raise_for_status()
    if not response.content.startswith(b'%PDF'):
        raise ValueError('Проверьте доступ по ссылке к заявке и акту')
    return response.content


def client_packet(order):
    writer = PdfWriter()
    for field in ('doc_url_client', 'doc_url_act'):
        reader = PdfReader(BytesIO(export_pdf(order.get(field))))
        pages = [p for p in reader.pages if re.search(r'[a-zа-яё]{2}', p.extract_text(), re.I)
                 and not re.fullmatch(r'\s*(?:стр(?:аница)?\.?\s*)?\d+(?:\s*(?:из|/)\s*\d+)?\s*', p.extract_text(), re.I)]
        if not pages:
            raise ValueError('Для печати нужны текстовые документы Google')
        for page in pages:
            strip_stamp(writer.add_page(page, excluded_keys=['/Annots']))
    # Two collated sets, even when the browser prints a single copy.
    single = BytesIO()
    writer.write(single)
    writer = PdfWriter()
    for _ in range(2):
        writer.append(PdfReader(BytesIO(single.getvalue())))
    result = BytesIO()
    writer.write(result)
    return result.getvalue()
