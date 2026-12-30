import pytest

from outrigger import pvc


@pytest.fixture(autouse=True)
def restore_settings():
    saved = (pvc.settings.marker_prefix, pvc.settings.name_prefix, pvc.settings.temp_suffix,
             pvc.settings.mount_aliases, pvc.settings.default_pvc, pvc.settings.diff_presets)
    yield
    pvc.configure(marker_prefix=saved[0], name_prefix=saved[1], temp_suffix=saved[2],
                  mount_aliases=saved[3], default_pvc=saved[4], diff_presets=saved[5])


def test_configure_refuses_unknown_names():
    with pytest.raises(TypeError):
        pvc.configure(no_such=1)


def test_markers_and_names_follow_the_settings():
    pvc.configure(marker_prefix="__ACME_PVC", name_prefix="acme-pvc")
    assert pvc.BEGIN == "__ACME_PVC_BEGIN__"
    assert pvc.DIFF_END == "__ACME_PVC_DIFF_END__"
    assert pvc.pod_name("data").startswith("acme-pvc-data")


def test_default_settings_are_generic():
    assert pvc.BEGIN == "__PVC_BEGIN__"
    assert pvc.pod_name("data") == "pvc-data"
    assert pvc.DEFAULT_PVC == ""


def test_pod_name_is_short_and_distinct_per_mode_and_memory():
    assert pvc.pod_name("data", read_only=True) != pvc.pod_name("data")
    assert pvc.pod_name("data", memory="2Gi") != pvc.pod_name("data")
    assert len(pvc.pod_name("x" * 200)) <= 63


def test_memory_limit_accepts_sizes_and_refuses_the_rest():
    assert pvc.memory_limit("2Gi") == "2Gi"
    assert pvc.memory_limit("512m") == "512Mi"
    assert pvc.memory_limit(None) == pvc.DEFAULT_MEMORY
    with pytest.raises(ValueError):
        pvc.memory_limit("0Mi")
    with pytest.raises(ValueError):
        pvc.memory_limit("100Ti")


def test_pvc_path_maps_relative_and_mount_paths():
    assert pvc.pvc_path("a/b") == "/data/a/b"
    assert pvc.pvc_path("/data/a") == "/data/a"
    with pytest.raises(ValueError):
        pvc.pvc_path("/elsewhere")
    with pytest.raises(ValueError):
        pvc.pvc_path("a/../b")


def test_mount_aliases_are_a_setting():
    pvc.configure(mount_aliases=("/mnt/other",))
    assert pvc.pvc_path("/mnt/other/x") == "/data/x"
    with pytest.raises(ValueError, match="/mnt/other"):
        pvc.pvc_path("/nope")


def test_cp_refuses_the_same_or_nested_paths():
    with pytest.raises(ValueError):
        pvc.cp_script("a", "a")
    with pytest.raises(ValueError):
        pvc.cp_script("a", "a/b")


def test_parse_cp_reads_both_sides_between_markers():
    out = f"{pvc.CP_BEGIN}\n== /data/a\nabc  ./f\n== /data/b\nabd  ./f\n{pvc.CP_END}"
    src, dst = pvc.parse_cp(out)
    assert src == {"./f": "abc"} and dst == {"./f": "abd"}


def test_write_refuses_big_content_and_the_root():
    with pytest.raises(ValueError):
        pvc.write_script("x", b"0" * (pvc.MAX_WRITE_BYTES + 1))
    with pytest.raises(ValueError):
        pvc.write_script("", b"x")


def test_write_stages_at_the_temp_suffix():
    pvc.configure(temp_suffix=".acme-tmp")
    assert ".acme-tmp" in pvc.write_script("f.txt", b"x")


def test_parse_ls_rows_and_refuses_missing_markers():
    text = (f"{pvc.LS_BEGIN}\n-rw-r--r-- 1 u g 12 2026-01-02 03:04:05.000000000 +0000 a.txt\n"
            f"{pvc.LS_END}\n")
    rows = pvc.parse_ls(text)
    assert rows[0]["name"] == "a.txt" and rows[0]["size"] == 12
    with pytest.raises(ValueError):
        pvc.parse_ls("no markers")


def test_stage_dir_is_checked_and_named_by_the_setting():
    pvc.configure(name_prefix="acme-pvc")
    assert pvc.stage_dir("put", "0123abcd") == "/tmp/acme-pvc-put-0123abcd"
    with pytest.raises(ValueError):
        pvc.stage_dir("sideways", "0123abcd")


def test_diff_problems_lists_files_and_paired_json():
    result = {
        "files": {"a.txt": {"a": ["m1", 1], "b": ["m2", 1]}, "only.txt": {"a": ["m", 1], "b": None}},
        "paired": {"k": {"same": False, "in_a": True, "in_b": True, "keys": [["x.y", "1", "2"]], "n_keys": 1}},
    }
    problems = pvc.diff_problems(result)
    assert "a.txt: md5 differs (1 vs 1 bytes)" in problems
    assert "only.txt: only in a" in problems
    assert any("x.y" in p for p in problems)
    assert pvc.diff_problems({"files": {}, "paired": {}}) == []


def test_diff_script_passes_the_dirs_and_the_rules_through():
    script = pvc.diff_script("/data/a", "/data/b", prefix="p", pair_ext=".json", pair_key="k", ignore=("x.y",))
    assert "python3 -c" in script and "/data/a" in script and "x.y" in script
