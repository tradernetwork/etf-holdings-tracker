from types import SimpleNamespace

from api.client_ip import client_ip


def req(**headers):
    return SimpleNamespace(headers={k.replace('_', '-'): v for k, v in headers.items()},
                           client=SimpleNamespace(host='152.233.30.101'))


def test_header_ignored_unless_trusted(monkeypatch):
    monkeypatch.delenv('TRUST_X_REAL_IP', raising=False)
    assert client_ip(req(x_real_ip='8.8.8.8')) == '152.233.30.101'


def test_real_ip_used_behind_railway(monkeypatch):
    monkeypatch.setenv('TRUST_X_REAL_IP', '1')
    assert client_ip(req(x_real_ip='8.8.8.8')) == '8.8.8.8'


def test_junk_or_missing_header_falls_back(monkeypatch):
    monkeypatch.setenv('TRUST_X_REAL_IP', '1')
    assert client_ip(req(x_real_ip='not-an-ip')) == '152.233.30.101'
    assert client_ip(req()) == '152.233.30.101'
