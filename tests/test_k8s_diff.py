from outrigger import k8s_diff as kd


class Recorder:
    def __init__(self):
        self.lines = []

    def print(self, text="", highlight=True, **_):
        self.lines.append(str(text))


def test_between_markers_uses_the_configured_prefix():
    saved = kd.settings.marker_prefix
    try:
        kd.configure(marker_prefix="__MINE_MANIFEST")
        out = f"noise\n{kd.BEGIN}\nkind: Service\n{kd.END}\nmore"
        assert kd.between_markers(out).strip() == "kind: Service"
        assert kd.BEGIN == "__MINE_MANIFEST_BEGIN__"
    finally:
        kd.configure(marker_prefix=saved)


def test_console_is_settable():
    rec = Recorder()
    saved = kd.settings.console
    try:
        kd.configure(console=rec)
        kd.settings.console.print("[green]identical[/green]: x", highlight=False)
        assert rec.lines == ["[green]identical[/green]: x"]  # a caller's console renders its own markup
    finally:
        kd.configure(console=saved)


def test_default_console_strips_markup(capsys):
    kd._PlainConsole().print("[green]identical[/green]: x", highlight=False)
    assert capsys.readouterr().out == "identical: x\n"


def test_unknown_setting_is_refused():
    try:
        kd.configure(nope=1)
    except TypeError:
        return
    raise AssertionError("expected TypeError")
