from pathlib import Path

import pytest

from outrigger import http_client as hc
from outrigger import request_log


@pytest.fixture(autouse=True)
def restore_options(monkeypatch):
    """Each test sees the default options, and a fresh copy of them afterwards."""
    monkeypatch.setattr(hc, "options", hc.Options())
    yield


def test_verify_switch_turns_tls_checking_off(monkeypatch):
    monkeypatch.setenv("OUTRIGGER_SSL_VERIFY", "0")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    assert hc.requests_verify() is False


def test_verify_switch_follows_the_configured_name(monkeypatch):
    hc.configure(verify_env="MYTOOL_TLS")
    monkeypatch.setenv("MYTOOL_TLS", "no")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    assert hc.requests_verify() is False
    monkeypatch.setenv("OUTRIGGER_SSL_VERIFY", "0")
    monkeypatch.setenv("MYTOOL_TLS", "1")
    assert hc.requests_verify() is True


def test_ca_bundle_path_wins_over_environment(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/my-ca.pem")
    assert hc.requests_verify() == "/tmp/my-ca.pem"
    monkeypatch.delenv("SSL_CERT_FILE")


def test_non_darwin_uses_certifi_bundle():
    base = hc._ORIG_CERTIFI_WHERE()
    assert hc.build_ca_bundle(platform="linux") == base


def test_darwin_without_keychain_uses_certifi_bundle(tmp_path: Path):
    base = hc._ORIG_CERTIFI_WHERE()
    missing = tmp_path / "no-keychain"
    assert hc.build_ca_bundle(keychain=str(missing), platform="darwin") == base


def test_trust_hint_names_the_configured_switch():
    hc.configure(verify_env="MYTOOL_TLS")
    assert "MYTOOL_TLS=0" in hc.trust_hint()
    assert "unbxd" not in hc.trust_hint().lower()


def test_local_socks_detection():
    assert hc._is_local_socks_proxy("socks5h://127.0.0.1:1080")
    assert hc._is_local_socks_proxy("socks5://localhost:9")
    assert not hc._is_local_socks_proxy("http://127.0.0.1:8080")
    assert not hc._is_local_socks_proxy("socks5h://proxy.example.com:1080")


def test_internal_suffixes_are_configurable(monkeypatch):
    hc.configure(internal_suffixes=[".corp.example"])
    assert hc.options.internal_suffixes == (".corp.example",)
    hc.configure(internal_suffixes=())
    assert hc.options.internal_suffixes == ()


def test_urlopen_dry_run_answer_marks_the_request_used():
    token = request_log._recorded.set([])
    run_token = request_log.kit_run.DRY_RUN.set(True)
    try:
        with hc.urlopen("https://api.example.com/ping") as response:
            assert response.status == 200
        entries = request_log._recorded.get()
    finally:
        request_log.kit_run.DRY_RUN.reset(run_token)
        request_log._recorded.reset(token)
    assert entries[0]["answer_used"] is True
    assert entries[0]["status"] == "offline: not sent"


def test_unknown_option_is_rejected():
    with pytest.raises(TypeError):
        hc.configure(no_such_option=1)
