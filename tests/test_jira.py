import pytest
import requests

from outrigger import jira


@pytest.fixture(autouse=True)
def restore_settings(monkeypatch, tmp_path):
    saved = (jira.settings.default_url, jira.settings.tool, jira.settings.env_file,
             jira.settings.mention_key, jira.settings.mention_pattern)
    monkeypatch.delenv("JIRA_URL", raising=False)
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    yield
    jira.configure(default_url=saved[0], tool=saved[1], env_file=saved[2], mention_key=saved[3], mention_pattern=saved[4])


def test_configure_refuses_unknown_names():
    with pytest.raises(TypeError):
        jira.configure(nope=1)


def test_jira_url_needs_a_site():
    jira.configure(default_url="")
    with pytest.raises(jira.JiraError, match="JIRA_URL"):
        jira.jira_url()


def test_jira_url_prefers_the_environment(monkeypatch):
    jira.configure(default_url="https://default.example/")
    assert jira.jira_url() == "https://default.example"
    monkeypatch.setenv("JIRA_URL", "https://env.example/")
    assert jira.jira_url() == "https://env.example"


def test_missing_credentials_name_the_tool_and_the_env_file(tmp_path):
    jira.configure(tool="acme", env_file=lambda: tmp_path / "missing.env")
    with pytest.raises(jira.JiraAuthError, match="acme jira auth"):
        jira.credentials()


def test_credentials_come_from_the_env_file(tmp_path, monkeypatch):
    f = tmp_path / "creds.env"
    f.write_text("JIRA_EMAIL=me@example.com\nJIRA_API_TOKEN=tok\n")
    jira.configure(env_file=lambda: f)
    assert jira.credentials() == ("me@example.com", "tok")


def test_normalize_key_and_filter():
    assert jira.normalize_key("cw-3220 something") == "CW-3220"
    assert jira.normalize_key("https://x.example/browse/CW-7") == "CW-7"
    with pytest.raises(ValueError):
        jira.normalize_key("not a key")
    assert jira.normalize_filter("https://x.example/issues/?filter=16579") == "16579"
    with pytest.raises(ValueError):
        jira.normalize_filter("nope")


def test_mentions_follow_the_pattern_and_keep_first_seen_order():
    import re
    jira.configure(mention_pattern=re.compile(r"\bS-\d+\b"))
    issue = jira.parse_issue({"key": "A-1", "fields": {"summary": "S-2 and S-1", "description": "S-2 again"}})
    assert issue.mentions == ["S-2", "S-1"]


def test_as_dict_has_the_mentions_key_only_with_a_pattern():
    import re
    jira.configure(default_url="https://site.example")
    issue = jira.parse_issue({"key": "A-1", "fields": {"summary": "x"}})
    assert "mentions" not in issue.as_dict()
    jira.configure(mention_key="sites", mention_pattern=re.compile(r"S-\d+"))
    keys = list(issue.as_dict())
    assert keys.index("sites") == keys.index("parent") + 1 and keys.index("sites") < keys.index("description")


def test_reach_hint_names_the_tool_and_the_host(monkeypatch):
    jira.configure(default_url="https://site.example", tool="acme")
    text = jira._reach_hint(requests.ConnectionError("dns"))
    assert "acme ignores proxies" in text and "dig +short site.example" in text and "acme jira auth --check" in text
    ssl = jira._reach_hint(requests.exceptions.SSLError("cert"))
    assert "TLS certificate error" in ssl and "acme jira auth --check" in ssl


def test_pick_transition_prefers_the_named_status_then_the_first():
    moves = [jira.Transition("1", "Start", "Doing", "indeterminate"),
             jira.Transition("2", "Review", "In Progress", "indeterminate")]
    assert jira.pick_transition(moves, "indeterminate", prefer=("in progress",)).id == "2"
    assert jira.pick_transition(moves, "indeterminate").id == "1"
    assert jira.pick_transition(moves, "done") is None


def test_search_follows_the_next_page(monkeypatch):
    pages = [{"issues": [{"key": "A-1", "fields": {}}], "nextPageToken": "t", "isLast": False},
             {"issues": [{"key": "A-2", "fields": {}}], "isLast": True}]
    seen = []

    def fake_request(method, path, **kw):
        seen.append(kw["params"].get("nextPageToken"))
        return pages.pop(0)

    monkeypatch.setattr(jira, "_request", fake_request)
    assert [i.key for i in jira.search("assignee = currentUser()", limit=10)] == ["A-1", "A-2"]
    assert seen == [None, "t"]
