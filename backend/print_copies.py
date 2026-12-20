"""Store clean Google Docs in the configured order folders."""
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from hashlib import sha256
from base64 import b64decode
from googleapiclient.http import MediaIoBaseUpload
from docs_gen import TEMPLATES, get_generator
from client_print import document_id, HEADER, STAMPS
from struct import unpack

DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
DOC = 'application/vnd.google-apps.document'
BLANK = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNgYGBgAAAABQABeqhXUAAAAABJRU5ErkJggg==')


def clean_copy(data):
    # Keep the original space reserved for handwritten signatures.
    out = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(out, 'w', ZIP_DEFLATED) as result:
        for path in original.namelist():
            content = original.read(path)
            if path.startswith('word/media/') and not path.endswith('/'):
                size = unpack('>II', content[16:24]) if content.startswith(b'\x89PNG') and len(content) >= 24 else None
                if size in STAMPS:
                    content = BLANK
                elif size not in HEADER:
                    raise ValueError('Неизвестный рисунок в шаблоне. Проверьте печать и подпись.')
            result.writestr(path, content)
    out.seek(0)
    return out


def save_copies(order, token):
    drive, _ = get_generator()._services(token)
    files = drive.files()
    for kind, title in [('client', 'Заявка'), ('act', 'Акт')]:
        folder = TEMPLATES[kind]['folder_id']
        source = document_id(order['doc_url_' + kind])
        meta = files.get(fileId=source, fields='parents,version,mimeType,trashed,appProperties', supportsAllDrives=True).execute()
        if (folder not in meta.get('parents', []) or meta.get('trashed') or meta.get('mimeType') != DOC
                or meta.get('appProperties', {}).get('printKey')):
            raise ValueError('Проверьте папку исходного документа в Google Диске')
        key = sha256((order['id'] + ':' + kind).encode()).hexdigest()
        found = files.list(q=f"'{folder}' in parents and trashed=false and appProperties has {{ key='printKey' and value='{key}' }}",
                           fields='files(id,appProperties)', supportsAllDrives=True, includeItemsFromAllDrives=True).execute()['files']
        props = {'printKey': key, 'revision': 'letterhead-v2:' + source + ':' + str(meta['version'])}
        if found and found[0]['appProperties'].get('revision') == props['revision']:
            continue
        data = files.export(fileId=source, mimeType=DOCX).execute()
        media = MediaIoBaseUpload(clean_copy(data), mimetype=DOCX)
        body = {'name': f"{title} {order['order_number']} — без печати", 'appProperties': props, 'mimeType': DOC}
        if found:
            files.update(fileId=found[0]['id'], body=body, media_body=media, supportsAllDrives=True).execute()
        else:
            body['parents'] = [folder]
            files.create(body=body, media_body=media, supportsAllDrives=True).execute()
