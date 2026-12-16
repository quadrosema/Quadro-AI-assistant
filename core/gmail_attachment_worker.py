"""Windowless, text-only attachment parser. Private stdin; bounded JSON stdout.

No credentials, Gmail client, GUI, browser, file paths, OCR, model or actions.
"""
import base64
import io
import json
import logging
import re
import sys
import unicodedata

MAX_BYTES = 16 * 1024 * 1024
MAX_CHARS = 24000
MAX_PAGES = 20


def failure(code, reason):
    return {'status': 'error', 'code': code, 'reason': reason}


def clean_text(value):
    return ''.join(c for c in value if c in '\n\r\t' or unicodedata.category(c) not in {'Cc', 'Cf'}).replace('\r\n', '\n')


def pdf_page_text(page):
    plain = clean_text(page.extract_text() or '')
    # Some PDFs position individual glyphs and leave out the space characters.
    if len(plain) > MAX_CHARS or not re.search(r'[a-zA-Z]{25,}', plain):
        return plain
    try:
        layout = clean_text(page.extract_text(extraction_mode='layout', layout_mode_space_vertically=False,
                                              layout_mode_scale_weight=1.6) or '')
    except Exception:
        return plain
    # Layout can reorder columns or omit rotated text. Accept spacing repairs only.
    if len(layout.split()) > len(plain.split()) and ''.join(layout.split()) == ''.join(plain.split()):
        return '\n'.join(' '.join(line.split()) for line in layout.splitlines())
    return plain


def extract_text(raw):
    if raw.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')): encoding = 'utf-32'
    elif raw.startswith((b'\xff\xfe', b'\xfe\xff')): encoding = 'utf-16'
    else: encoding = 'utf-8-sig'
    try: text = raw.decode(encoding)
    except UnicodeError: return failure('text_encoding', 'This text file is not valid UTF-8 or BOM-marked UTF-16/32.')
    if '\x00' in text or any(unicodedata.category(c) == 'Cc' and c not in '\n\r\t' for c in text):
        return failure('binary_text', 'This file contains binary/control data rather than supported plain text.')
    text = clean_text(text)
    if not text.strip(): return failure('empty_text', 'This text attachment is empty or contains only whitespace.')
    return {'status': 'success', 'text': text[:MAX_CHARS], 'partial': len(text) > MAX_CHARS,
        'warnings': ['Text was truncated at 24,000 characters.'] if len(text) > MAX_CHARS else [], 'kind': 'text'}


def extract_pdf(raw):
    if not raw.startswith(b'%PDF-'): return failure('invalid_pdf', 'The attachment is not a recognizable PDF.')
    try:
        from pypdf import PdfReader, apply_configuration
    except ImportError:
        return failure('pdf_dependency', 'The local PDF reader dependency is missing. Install the project requirements.')
    try:
        # Parsing limits apply only in this disposable process. No external image
        # decoder is permitted; forms/scripts/links/embedded files are not run.
        with apply_configuration(maximum_declared_stream_length=16_000_000,
                array_based_stream_maximum_output_length=16_000_000,
                zlib_maximum_output_length=16_000_000, lzw_maximum_output_length=16_000_000,
                run_length_maximum_output_length=16_000_000, stream_decoding_work_maximum_length=32_000_000,
                stream_parsing_work_maximum_count=200_000, page_tree_maximum_entries=2000,
                page_tree_maximum_page_entries=100_000, page_tree_maximum_depth=30,
                array_maximum_element_count=20_000, dictionary_maximum_element_count=20_000,
                xform_maximum_invocations_per_extraction=100, jbig2dec_binary=None):
            reader = PdfReader(io.BytesIO(raw), strict=True, root_object_recovery_limit=500,
                xref_stream_maximum_entries=200_000)
            if reader.is_encrypted:
                return failure('encrypted_pdf', 'This PDF is encrypted/password-protected; this reader cannot read it.')
            total = len(reader.pages)
            fragments, remaining, empty, failed, inspected = [], MAX_CHARS, 0, 0, 0
            clipped = False
            for number in range(min(total, MAX_PAGES)):
                if remaining < 30: clipped = True; break
                inspected += 1
                try: page_text = pdf_page_text(reader.pages[number])
                except Exception: failed += 1; continue
                if not page_text.strip(): empty += 1; continue
                block = f'[Page {number + 1}]\n' + page_text
                if len(block) > remaining: clipped = True
                fragments.append(block[:remaining])
                remaining -= len(fragments[-1])
                if remaining > 2: remaining -= 2
            if not fragments:
                return failure('no_pdf_text', 'No readable text was extracted. The PDF may be image-only/scanned, empty, or unreadable; OCR is not enabled.')
            warnings = []
            if inspected < total: warnings.append(f'Only {inspected} of {total} pages were inspected (limit 20 pages / 24,000 characters).')
            if clipped: warnings.append('Extracted text was truncated at the character limit.')
            if empty: warnings.append(f'{empty} inspected page(s) had no extractable text; image-only content was not read.')
            if failed: warnings.append(f'{failed} inspected page(s) could not be extracted.')
            return {'status': 'success', 'text': '\n\n'.join(fragments)[:MAX_CHARS], 'partial': bool(warnings),
                'warnings': warnings, 'kind': 'pdf', 'pages_total': total, 'pages_inspected': inspected}
    except Exception:
        return failure('invalid_pdf', 'This PDF could not be parsed safely; it may be malformed or exceed the parser limits.')


def run(request):
    if not isinstance(request, dict) or request.get('action') != 'extract' or request.get('kind') not in {'pdf', 'text'}:
        return failure('invalid_request', 'Unsupported attachment extraction request.')
    encoded = request.get('data')
    if not isinstance(encoded, str) or len(encoded) > (MAX_BYTES + 2) // 3 * 4:
        return failure('file_size', 'Attachment exceeds the 16 MiB read limit.')
    try: raw = base64.b64decode(encoded, validate=True)
    except ValueError: return failure('invalid_data', 'Invalid attachment data.')
    if len(raw) > MAX_BYTES: return failure('file_size', 'Attachment exceeds the 16 MiB read limit.')
    return extract_pdf(raw) if request['kind'] == 'pdf' else extract_text(raw)


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)  # Parser diagnostics can contain document text.
    sys.stdout.reconfigure(encoding='utf-8')
    try:
        limit = (MAX_BYTES + 2) // 3 * 4 + 4096
        data = sys.stdin.buffer.read(limit + 1)
        if len(data) > limit: raise ValueError('request_size')
        result = run(json.loads(data.decode('utf-8')))
    except Exception: result = failure('parser_failed', 'The attachment parser could not complete this request.')
    print(json.dumps(result, ensure_ascii=False), flush=True)
