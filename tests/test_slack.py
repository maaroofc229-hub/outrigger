import pytest

from outrigger import slack


@pytest.fixture(autouse=True)
def restore(monkeypatch):
    saved = (slack.settings.env_file, slack.settings.ticket_key)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_USER_ID", raising=False)
    yield
    slack.configure(env_file=saved[0], ticket_key=saved[1])


def test_configure_refuses_unknown_names():
    with pytest.raises(TypeError):
        slack.configure(nope=1)


def test_missing_credentials_name_the_env_file(tmp_path):
    slack.configure(env_file=lambda: tmp_path / "none.env")
    with pytest.raises(slack.SlackError, match="none.env"):
        slack.credentials()


def test_credentials_come_from_the_env_file(tmp_path):
    f = tmp_path / "s.env"
    f.write_text("SLACK_BOT_TOKEN=xoxb-1\nSLACK_USER_ID=U0123456789\n")
    slack.configure(env_file=lambda: f)
    assert slack.credentials() == ("xoxb-1", "U0123456789")


def test_parse_list_id_takes_the_id_or_a_url():
    assert slack.parse_list_id("F0123456789AB") == "F0123456789AB"
    assert slack.parse_list_id("https://x.slack.com/lists/T1/F0123456789AB") == "F0123456789AB"
    with pytest.raises(slack.SlackError):
        slack.parse_list_id("nope")


def test_a_ticket_url_in_a_row_uses_the_configured_key_hook():
    item = {"fields": [{"key": "name", "value": '{"originalUrl": "https://site.example/browse/CW-7"}'}]}
    assert slack.list_item_label(item) == "https://site.example/browse/CW-7"
    slack.configure(ticket_key=lambda url: url.rsplit("/", 1)[-1])
    assert slack.list_item_label(item) == "CW-7"


def test_list_item_complete_reads_the_checkbox_and_the_reminder():
    assert slack.list_item_complete({"archived": True})
    assert slack.list_item_complete({"saved": {"state": "completed"}})
    assert slack.list_item_complete({"fields": [{"key": "todo_completed", "checkbox": True}]})
    assert not slack.list_item_complete({"fields": [{"key": "name", "text": "open"}]})


def test_list_rows_skip_done_and_blank(monkeypatch):
    items = [{"fields": [{"key": "name", "text": "a"}]},
             {"fields": [{"key": "name", "text": "b"}], "archived": True},
             {"fields": []}]
    assert slack.list_rows(items) == [("a", False)]
    assert slack.list_rows(items, skip_done=False, skip_blank=False) == [("a", False), ("b", True), ("(empty)", False)]


def test_a_reply_error_names_the_missing_scope(monkeypatch):
    monkeypatch.setattr(slack.requests, "Session", lambda: pytest.fail("no network in tests"))
    monkeypatch.setattr(slack, "_call", lambda m, t, p: (_ for _ in ()).throw(slack.SlackError("Slack x: missing_scope")))
    monkeypatch.setattr(slack, "_token", lambda: "xoxb-test")
    with pytest.raises(slack.SlackError, match="missing_scope"):
        slack.resolve_channel("#devops")
