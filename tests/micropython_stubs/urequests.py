"""urequests.post over real HTTP to the in-process test API. The nominal
timeout the firmware passes is scaled down for the wall clock and, when it
fires, added whole to the fake clock."""

import http.client
import socket
from urllib.parse import urlsplit

import network
import utime

TIME_SCALE = 0.1


class Response:
    def __init__(self, status_code, content):
        self.status_code = status_code
        self.content = content

    @property
    def text(self):
        return self.content.decode()

    def close(self):
        pass


def post(url, data=None, headers=None, timeout=None):
    if not network.link_is_up():
        raise OSError("[Errno 113] EHOSTUNREACH")
    parts = urlsplit(url)
    real_timeout = None if timeout is None else timeout * TIME_SCALE
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=real_timeout)
    try:
        conn.request("POST", parts.path, body=data, headers=headers or {})
        r = conn.getresponse()
        return Response(r.status, r.read())
    except socket.timeout:
        utime.advance(timeout)
        raise
    finally:
        conn.close()
