import ssl
from functools import cache

import httpx


@cache
def cached_ssl_context() -> ssl.SSLContext:
    return httpx.create_ssl_context()
