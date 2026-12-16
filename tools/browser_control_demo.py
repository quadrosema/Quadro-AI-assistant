"""Local-only acceptance page for background browser control. No real submissions.

Run with the project's Python interpreter: tools/browser_control_demo.py
"""
import argparse
from email.parser import BytesParser
from email.policy import default
import hashlib
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

DOWNLOAD_BYTES = b'JARVIS BROWSER DOWNLOAD OK\n'
PAGE = '''<!doctype html><html><head><title>Jarvis browser practice</title></head><body>
<h1>Jarvis browser practice</h1><p>Local test page. No real messages, payments or accounts.</p>
<form action="/submit" method="get">
<label>Your name <input name="name"></label>
<label>Language <select name="language"><option value="en">English</option><option value="ar">Arabic</option></select></label>
<label><input type="checkbox" name="confirmed" value="yes">Confirm practice</label>
<button type="submit">Submit practice</button></form>
<a href="/download">Download test file</a>
<form action="/upload" method="post" enctype="multipart/form-data">
<label>Practice file <input type="file" name="file"></label>
<button type="submit">Upload practice</button></form>
<a href="/">Reset page</a>
</body></html>'''


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def respond(self, body, *, attachment=False):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream' if attachment else 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        if attachment:
            self.send_header('Content-Disposition', 'attachment; filename="jarvis-test.txt"')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path == '/download':
            return self.respond(DOWNLOAD_BYTES, attachment=True)
        if parsed.path == '/submit':
            fields = parse_qs(parsed.query)
            name = escape(fields.get('name', [''])[0])
            language = escape(fields.get('language', [''])[0])
            confirmed = fields.get('confirmed', ['no'])[0] == 'yes'
            return self.respond(f'<html><head><title>Practice received</title></head><body><h1>Practice received</h1>'
                                 f'<p>Name: {name}</p><p>Language: {language}</p><p>Confirmed: {confirmed}</p>'
                                 '<a href="/">Reset page</a></body></html>')
        self.respond(PAGE)

    def do_POST(self):
        if urlsplit(self.path).path != '/upload':
            return self.send_error(404)
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= 1024 * 1024:
            return self.send_error(413)
        raw = self.rfile.read(length)
        message = BytesParser(policy=default).parsebytes(
            ('Content-Type: ' + self.headers.get('Content-Type', '') + '\r\nMIME-Version: 1.0\r\n\r\n').encode() + raw)
        parts = list(message.iter_parts())
        uploaded = next((part for part in parts if part.get_filename()), None)
        if not uploaded:
            return self.send_error(400, 'No uploaded file')
        content = uploaded.get_payload(decode=True)
        # No files saved and no uploaded file contents executed or rendered.
        self.respond('<html><head><title>Upload received</title></head><body><h1>Upload received</h1>'
                     f'<p>Filename: {escape(uploaded.get_filename())}</p><p>Bytes: {len(content)}</p>'
                     f'<p>SHA256: {hashlib.sha256(content).hexdigest()}</p><a href="/">Reset page</a></body></html>')


def make_server(port=0):
    return ThreadingHTTPServer(('127.0.0.1', port), Handler)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8766)
    args = parser.parse_args()
    server = make_server(args.port)
    print(f'Local browser practice page: http://127.0.0.1:{server.server_port}/', flush=True)
    print('Keep this window running during the test. Ctrl+C stops it. No real website actions occur.', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
