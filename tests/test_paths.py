from pathlib import Path, PurePosixPath

import pytest

from plasmasds_utility import ConfigError, PathError, _paths

VALID_KEYS = {
    "a.h5": ("a.h5",),
    "atomic_data/Na/rates.h5": ("atomic_data", "Na", "rates.h5"),
    "dummy/x.txt": ("dummy", "x.txt"),
    "a b/c d.txt": ("a b", "c d.txt"),
    "ünï/çødé.h5": ("ünï", "çødé.h5"),
    ".hidden": (".hidden",),
    "a..b": ("a..b",),
    "net.onnx": ("net.onnx",),
    "console.txt": ("console.txt",),
    "com10": ("com10",),
}

# (key, text expected in the error message)
INVALID_KEYS = [
    ("", "empty"),
    ("/abs/x.h5", "leading '/'"),
    ("a//b", "an empty part"),
    ("a/", "an empty part"),
    ("./a", "'.' is not allowed"),
    ("a/./b", "'.' is not allowed"),
    ("../a", "'..' is not allowed"),
    ("a/../b", "'..' is not allowed"),
    ("..", "'..' is not allowed"),
    ("a\\b", "'\\\\' is not allowed"),
    ("..\\a", "'\\\\' is not allowed"),
    ("C:/x", "':' is not allowed"),
    ("C:x", "':' is not allowed"),
    ("a:stream", "':' is not allowed"),
    ("a\x00b", "'\\x00' is not allowed"),
    ("a\nb", "'\\n' is not allowed"),
    ("a\x1fb", "'\\x1f' is not allowed"),
    ("a?b", "'?' is not allowed"),
    ("a*b", "'*' is not allowed"),
    ("a<b", "'<' is not allowed"),
    ("a>b", "'>' is not allowed"),
    ("a|b", "'|' is not allowed"),
    ('a"b', "'\"' is not allowed"),
    ("a./x", "ends in a dot or a space"),
    ("a /x", "ends in a dot or a space"),
    ("x.h5.", "ends in a dot or a space"),
    ("NUL", "reserved device name"),
    ("data/con", "reserved device name"),
    ("nul.h5", "reserved device name"),
    ("Com1.tar.gz", "reserved device name"),
    ("lpt9", "reserved device name"),
    ("aux/x", "reserved device name"),
]


@pytest.mark.parametrize(("key", "parts"), VALID_KEYS.items())
def test_valid_keys(key, parts):
    assert _paths.check_key(key) == parts


@pytest.mark.parametrize(("key", "reason"), INVALID_KEYS)
def test_invalid_keys_name_the_key_and_the_reason(key, reason):
    with pytest.raises(PathError, match="invalid data key") as error:
        _paths.check_key(key)
    assert repr(key) in str(error.value)
    assert reason in str(error.value)


@pytest.mark.parametrize("key", [None, 5, b"a.h5", PurePosixPath("a/b"), Path("a")])
def test_keys_must_be_strings(key):
    with pytest.raises(PathError, match="keys are strings with '/' separators, got"):
        _paths.check_key(key)


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("key", VALID_KEYS)
def test_local_path_stays_inside_its_base(home, key, private):
    base = home / "client" / ("private" if private else "public")
    path = _paths.local_path(home / "client", key, private=private)
    assert path.is_relative_to(base)
    assert path != base


def test_local_path_private_and_public(home):
    client = home / "client"
    key = "atomic_data/Na/rates.h5"
    assert _paths.local_path(client, key, private=True) == (
        client / "private" / "atomic_data" / "Na" / "rates.h5"
    )
    assert _paths.local_path(client, key, private=False) == (
        client / "public" / "atomic_data" / "Na" / "rates.h5"
    )


@pytest.mark.parametrize(("key", "reason"), INVALID_KEYS[:4])
def test_local_path_rejects_invalid_keys(home, key, reason):
    with pytest.raises(PathError, match="invalid data key"):
        _paths.local_path(home, key, private=True)


SETTINGS = {
    "private_root": "private_html",
    "public_root": "public_html",
    "staging_root": ".plasmasds_partial",
    "public_url": "https://deep.reak.bme.hu/~data",
}


def test_private_remote():
    assert _paths.private_remote(
        SETTINGS, "renate-od", "atomic_data/Na/rates.h5"
    ) == PurePosixPath("private_html/renate-od/atomic_data/Na/rates.h5")


def test_private_remote_is_posix_on_every_platform():
    path = _paths.private_remote(SETTINGS, "renate-od", "a/b.h5")
    assert str(path) == "private_html/renate-od/a/b.h5"


def test_private_remote_with_an_absolute_root():
    settings = {**SETTINGS, "private_root": "/srv/data"}
    assert str(_paths.private_remote(settings, "renate-od", "a.h5")) == (
        "/srv/data/renate-od/a.h5"
    )


@pytest.mark.parametrize(("key", "reason"), INVALID_KEYS[:4])
def test_private_remote_rejects_invalid_keys(key, reason):
    with pytest.raises(PathError, match="invalid data key"):
        _paths.private_remote(SETTINGS, "renate-od", key)


def test_public_remote():
    assert _paths.public_remote(
        SETTINGS, "renate-od", "atomic_data/Na/rates.h5"
    ) == PurePosixPath("public_html/renate-od/atomic_data/Na/rates.h5")


@pytest.mark.parametrize(("key", "reason"), INVALID_KEYS[:4])
def test_public_remote_rejects_invalid_keys(key, reason):
    with pytest.raises(PathError, match="invalid data key"):
        _paths.public_remote(SETTINGS, "renate-od", key)


def test_public_url():
    assert _paths.public_url(SETTINGS, "renate-od", "atomic_data/Na/rates.h5") == (
        "https://deep.reak.bme.hu/~data/renate-od/atomic_data/Na/rates.h5"
    )


def test_public_url_tolerates_a_trailing_slash():
    settings = {**SETTINGS, "public_url": "https://deep.reak.bme.hu/~data/"}
    assert _paths.public_url(settings, "renate-od", "a.h5") == (
        "https://deep.reak.bme.hu/~data/renate-od/a.h5"
    )


@pytest.mark.parametrize(
    ("key", "encoded"),
    [
        ("a b/c d.h5", "a%20b/c%20d.h5"),
        ("ü/é.h5", "%C3%BC/%C3%A9.h5"),
        ("a#b.h5", "a%23b.h5"),
        ("a&b=c.h5", "a%26b%3Dc.h5"),
        ("a%b.h5", "a%25b.h5"),
    ],
)
def test_public_url_percent_encodes_the_key(key, encoded):
    assert _paths.public_url(SETTINGS, "renate-od", key) == (
        f"https://deep.reak.bme.hu/~data/renate-od/{encoded}"
    )


@pytest.mark.parametrize(("key", "reason"), INVALID_KEYS[:4])
def test_public_url_rejects_invalid_keys(key, reason):
    with pytest.raises(PathError, match="invalid data key"):
        _paths.public_url(SETTINGS, "renate-od", key)


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("key", ["x.h5", "a/x.h5", "a/b/c/x.h5"])
def test_staged_path_mirrors_the_target_below_the_staging_root(private, key):
    remote = (_paths.private_remote if private else _paths.public_remote)(
        SETTINGS, "renate-od", key
    )
    staged = _paths.staged_path(SETTINGS, remote, 12, 345)
    assert staged.parent == PurePosixPath(".plasmasds_partial", remote.parent)
    assert staged.name == f".{remote.name}.12-345.part"


def test_staged_paths_of_two_trees_prefixes_or_keys_differ():
    remotes = [
        _paths.private_remote(SETTINGS, "renate-od", "a/x.h5"),
        _paths.public_remote(SETTINGS, "renate-od", "a/x.h5"),
        _paths.private_remote(SETTINGS, "renate", "a/x.h5"),
        _paths.private_remote(SETTINGS, "renate-od", "b/x.h5"),
        _paths.private_remote(SETTINGS, "renate-od", "a/y.h5"),
    ]
    staged = {_paths.staged_path(SETTINGS, remote, 1, 2) for remote in remotes}
    assert len(staged) == len(remotes)


def test_staged_path_of_an_absolute_root_stays_below_the_staging_root():
    settings = {**SETTINGS, "private_root": "/srv/data"}
    remote = _paths.private_remote(settings, "renate-od", "a.h5")
    assert _paths.staged_path(settings, remote, 1, 2) == PurePosixPath(
        ".plasmasds_partial/srv/data/renate-od/.a.h5.1-2.part"
    )


@pytest.mark.parametrize("root", ["../elsewhere", "a/../../b", "/srv/../etc"])
def test_staged_path_never_leads_out_of_the_staging_root(root):
    settings = {**SETTINGS, "private_root": root}
    remote = _paths.private_remote(settings, "renate-od", "a.h5")
    with pytest.raises(PathError, match="out of the staging folder"):
        _paths.staged_path(settings, remote, 1, 2)


@pytest.mark.parametrize(
    "staging_root",
    ["", ".", "..", "a/../b", "private_html", "public_html", "public_html/stage"],
)
@pytest.mark.parametrize("private", [True, False])
def test_staging_root_in_a_served_tree_or_climbing_out_is_refused(
    staging_root, private
):
    settings = {**SETTINGS, "staging_root": staging_root}
    remote = (_paths.private_remote if private else _paths.public_remote)(
        settings, "renate-od", "a/x.h5"
    )
    with pytest.raises(ConfigError, match="staging_root"):
        _paths.staged_path(settings, remote, 1, 2)


@pytest.mark.parametrize("staging_root", ["public_html2", "stage/public_html", "/srv"])
def test_staging_root_beside_the_served_trees_is_accepted(staging_root):
    settings = {**SETTINGS, "staging_root": staging_root}
    for remote in (
        _paths.private_remote(settings, "renate-od", "x.h5"),
        _paths.public_remote(settings, "renate-od", "x.h5"),
    ):
        staged = _paths.staged_path(settings, remote, 1, 2)
        assert not staged.is_relative_to(settings["private_root"])
        assert not staged.is_relative_to(settings["public_root"])
