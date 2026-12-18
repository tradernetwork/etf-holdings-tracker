"""Who is calling: the address rate limits and visitor hashes are keyed on."""
import ipaddress
import os

from slowapi.util import get_remote_address


def client_ip(request) -> str:
    """Real caller address.

    Railway's edge adds its own hop to X-Forwarded-For, so uvicorn resolves every caller to one of
    a few edge addresses. It sends the true client in X-Real-IP. TRUST_X_REAL_IP is set only in
    Dockerfile.railway: behind any other proxy a client could forge that header.
    """
    if os.environ.get('TRUST_X_REAL_IP') == '1':
        try:
            return str(ipaddress.ip_address(request.headers.get('x-real-ip', '').strip()))
        except ValueError:
            pass
    return get_remote_address(request)
