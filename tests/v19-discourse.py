#!/usr/bin/env python3
"""Register the synthetic first administrator through Discourse and local mail."""

from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
import http.cookiejar
import json
import os
import queue
import re
import socket
import socketserver
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml


received = queue.Queue()


class MailSink(socketserver.StreamRequestHandler):
    def reply(self, line):
        self.wfile.write(line + b'\r\n')
        self.wfile.flush()

    def handle(self):
        self.reply(b'220 qa.local ESMTP')
        recipients = []
        while line := self.rfile.readline(65537):
            command = line.rstrip(b'\r\n')
            verb = command.split(b' ', 1)[0].upper()
            if verb in (b'EHLO', b'HELO'):
                self.wfile.write(b'250-qa.local\r\n250 8BITMIME\r\n')
                self.wfile.flush()
            elif verb == b'MAIL':
                recipients = []
                self.reply(b'250 OK')
            elif verb == b'RCPT':
                recipients.append(command.decode(errors='replace'))
                self.reply(b'250 OK')
            elif verb == b'DATA':
                self.reply(b'354 End with dot')
                parts = []
                while True:
                    part = self.rfile.readline(65537)
                    if not part:
                        return
                    if part in (b'.\r\n', b'.\n'):
                        break
                    parts.append(part[1:] if part.startswith(b'..') else part)
                received.put((recipients, b''.join(parts)))
                self.reply(b'250 queued')
            elif verb == b'QUIT':
                self.reply(b'221 bye')
                return
            elif verb in (b'RSET', b'NOOP'):
                self.reply(b'250 OK')
            else:
                self.reply(b'502 unsupported')


class ThreadedSink(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class RegistrationForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.token = None
        self.emails = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input' and attrs.get('name') == 'authenticity_token':
            self.token = attrs.get('value')
        if tag == 'option' and attrs.get('value'):
            self.emails.add(attrs['value'])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    with open('/var/discourse/containers/app.yml', encoding='utf-8') as stream:
        config = yaml.safe_load(stream)
    domain = config['env']['DISCOURSE_HOSTNAME']
    email = config['env']['DISCOURSE_DEVELOPER_EMAILS']
    if domain != 'discourse.qa.test' or email != 'owner@qa.test':
        raise RuntimeError('Discourse does not have the expected synthetic setup inputs')
    password = os.environ['TKL_TEST_APP_PASS']
    hostname = socket.gethostname()
    context = ssl.create_default_context(cafile='/etc/ssl/certs/cert.pem')
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        urllib.request.HTTPSHandler(context=context), NoRedirect())
    base = 'https://' + hostname

    def request(path, data=None, method=None, headers=None):
        hdr = {'Host': domain}
        if headers:
            hdr.update(headers)
        req = urllib.request.Request(base + path, data=data, headers=hdr, method=method)
        try:
            with opener.open(req, timeout=40) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303):
                return exc.code, exc.headers, exc.read()
            raise

    sink = ThreadedSink(('127.0.0.1', 2525), MailSink)
    threading.Thread(target=sink.serve_forever, daemon=True).start()
    old = []
    configured = False
    try:
        settings = subprocess.run(['postconf', '-n'], capture_output=True,
                                  text=True, check=True).stdout
        old = [line.split('=', 1)[1].strip() for line in settings.splitlines()
               if line.startswith('relayhost =')]
        subprocess.run(['postconf', '-e', 'relayhost = [127.0.0.1]:2525'], check=True)
        configured = True
        subprocess.run(['postfix', 'reload'], check=True)

        status, _, body = request('/finish-installation/register')
        form = RegistrationForm()
        form.feed(body.decode('utf-8'))
        if status != 200 or not form.token or email not in form.emails:
            raise RuntimeError('administrator registration form is unavailable')
        payload = urllib.parse.urlencode({'authenticity_token': form.token, 'email': email,
                                          'username': 'qaowner', 'password': password}).encode()
        status, headers, _ = request('/finish-installation/register', payload, 'POST',
                                     {'Content-Type': 'application/x-www-form-urlencoded'})
        if status not in (302, 303) or '/finish-installation/confirm-email' not in headers.get('Location', ''):
            raise RuntimeError('administrator registration did not reach email confirmation')

        deadline = time.monotonic() + 180
        token = None
        while time.monotonic() < deadline:
            try:
                recipients, raw = received.get(timeout=min(5, max(0.01, deadline - time.monotonic())))
            except queue.Empty:
                continue
            if not any(email.lower() in item.lower() for item in recipients):
                continue
            message = BytesParser(policy=policy.default).parsebytes(raw)
            for part in message.walk():
                if part.get_content_maintype() != 'text':
                    continue
                match = re.search(r'https://' + re.escape(domain) + r'/u/activate-account/([0-9a-f]+)',
                                  part.get_content())
                if match:
                    token = match.group(1)
                    break
            if token:
                break
        if not token:
            raise RuntimeError('administrator activation email did not reach the local sink')

        _, _, body = request('/session/csrf.json', headers={'X-Requested-With': 'XMLHttpRequest'})
        csrf = json.loads(body)['csrf']
        _, _, body = request('/session/hp.json', headers={'X-Requested-With': 'XMLHttpRequest'})
        challenge = json.loads(body)
        payload = urllib.parse.urlencode({'password_confirmation': challenge['value'],
                                          'challenge': challenge['challenge'][::-1]}).encode()
        _, _, body = request('/u/activate-account/' + token + '.json', payload, 'PUT',
                             {'Content-Type': 'application/x-www-form-urlencoded',
                              'X-CSRF-Token': csrf, 'X-Requested-With': 'XMLHttpRequest'})
        if json.loads(body).get('success') != 'OK':
            raise RuntimeError('administrator activation failed')
        _, _, body = request('/session/current.json', headers={'X-Requested-With': 'XMLHttpRequest'})
        current = json.loads(body).get('current_user', {})
        if current.get('username') != 'qaowner' or current.get('admin') is not True:
            raise RuntimeError('activated administrator session was not established')
        print('Verified HTTPS administrator registration and local activation email')
    finally:
        if configured:
            if old:
                subprocess.run(['postconf', '-e', 'relayhost = ' + old[0]], check=True)
            else:
                subprocess.run(['postconf', '-X', 'relayhost'], check=True)
            subprocess.run(['postfix', 'reload'], check=True)
        sink.shutdown()
        sink.server_close()


if __name__ == '__main__':
    main()
