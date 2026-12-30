import pytest

from outrigger import datadog


@pytest.fixture(autouse=True)
def restore(monkeypatch):
    saved = datadog.settings.env_file
    monkeypatch.delenv("DD_API_KEY", raising=False)
    monkeypatch.delenv("DD_APP_KEY", raising=False)
    yield
    datadog.configure(env_file=saved)


def test_configure_refuses_unknown_names():
    with pytest.raises(TypeError):
        datadog.configure(nope=1)


def test_missing_keys_name_the_env_file(tmp_path):
    datadog.configure(env_file=lambda: tmp_path / "none.env")
    with pytest.raises(datadog.DatadogError, match="none.env"):
        datadog._headers()


def test_keys_come_from_the_env_file(tmp_path):
    f = tmp_path / "dd.env"
    f.write_text("DD_API_KEY=a\nDD_APP_KEY=b\n")
    datadog.configure(env_file=lambda: f)
    assert datadog._headers() == {"DD-API-KEY": "a", "DD-APPLICATION-KEY": "b"}


def test_base_follows_dd_site(monkeypatch):
    assert datadog._base() == "https://api.datadoghq.com"
    monkeypatch.setenv("DD_SITE", "datadoghq.eu")
    assert datadog._base() == "https://api.datadoghq.eu"


def test_scope_tags_first_value_wins():
    assert datadog.scope_tags("a:1, b:2,region:x,region:y") == {"a": "1", "b": "2", "region": "x"}


def test_monitor_service_by_tag_then_metric_name():
    m = {"tags": ["team:x", "service:api"], "query": "avg:other{*}"}
    assert datadog.monitor_service(m, ["api", "web"]) == "api"
    assert datadog.monitor_service({"tags": [], "query": "avg:web.latency{*}"}, ["api", "web"]) == "web"
    assert datadog.monitor_service({"tags": [], "query": "avg:x{*}"}, ["api"]) is None
