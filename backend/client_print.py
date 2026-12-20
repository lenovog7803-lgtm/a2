"""Generate disposable paper copies of the two public Google Docs."""
import re
from io import BytesIO

import requests
from pypdf import PdfReader, PdfWriter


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
            writer.add_page(page, excluded_keys=['/Annots'])
    # Signature and seal in the CRM templates are raster images.
    writer.remove_images()
    if any(len(page.images) for page in writer.pages):
        raise ValueError('Не удалось убрать изображения из документов')
    # Two collated sets, even when the browser prints a single copy.
    single = BytesIO()
    writer.write(single)
    writer = PdfWriter()
    for _ in range(2):
        writer.append(PdfReader(BytesIO(single.getvalue())))
    result = BytesIO()
    writer.write(result)
    return result.getvalue()
