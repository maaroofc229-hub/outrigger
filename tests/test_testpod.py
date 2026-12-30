import pytest

from outrigger import testpod


@pytest.fixture(autouse=True)
def restore_settings():
    saved = (testpod.settings.name_prefix, testpod.settings.owner)
    yield
    testpod.configure(name_prefix=saved[0], owner=saved[1])


def test_configure_refuses_unknown_names():
    with pytest.raises(TypeError):
        testpod.configure(nope=1)


def test_pod_name_and_owner_label_follow_the_settings():
    testpod.configure(name_prefix="acme-test", owner="acme")
    assert testpod.pod_name().startswith("acme-test-")
    m = testpod.pod_manifest("acme-test-x", "ns", "img", ["true"], [])
    assert m["metadata"]["labels"] == {"owner": "acme"}


def test_secret_env_reads_from_a_secret_and_never_holds_the_value():
    e = testpod.parse_secret_env("sec:KEY=VAR")
    assert e == {"name": "VAR", "valueFrom": {"secretKeyRef": {"name": "sec", "key": "KEY"}}}


def test_plain_env_needs_key_value_and_a_valid_name():
    assert testpod.parse_env("A_1=x=y") == {"name": "A_1", "value": "x=y"}
    with pytest.raises(ValueError):
        testpod.parse_env("1BAD=x")


def test_timeout_bounds():
    assert testpod.check_timeout(60) == 60
    with pytest.raises(ValueError):
        testpod.check_timeout(5)


def test_curl_command_puts_the_status_code_after_the_body():
    cmd = testpod.curl_command("http://x", method="post", headers={"A": "b"}, data="{}")
    assert cmd[:6] == ["curl", "-sS", "-w", "\n__HTTP_CODE__:%{http_code}\n", "-X", "POST"]
    assert cmd[-1] == "http://x"
