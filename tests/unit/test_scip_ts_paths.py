"""scip_ts_paths.py: the workspace package list the converter shares, and the tsconfig
patch and restore round trip the TypeScript harness runs around scip-typescript."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

_HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", _HARNESS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _workspace(root: Path) -> None:
    (root / "package.json").write_text(json.dumps({"name": "app", "workspaces": ["packages/*"]}))
    shared = root / "packages" / "shared"
    (shared / "src").mkdir(parents=True)
    (shared / "src" / "index.ts").write_text("export const x = 1;\n")
    (shared / "package.json").write_text(
        json.dumps({"name": "@acme/shared", "exports": {".": "./dist/index.js"}})
    )
    # the same name again, later in path order: the first one names the package
    (root / "packages" / "zz-copy").mkdir()
    (root / "packages" / "zz-copy" / "package.json").write_text(
        json.dumps({"name": "@acme/shared"})
    )
    # not a package: a list, no name, a dependency, a dot-directory
    (root / "packages" / "odd").mkdir()
    (root / "packages" / "odd" / "package.json").write_text("[1, 2]")
    (root / "packages" / "anon").mkdir()
    (root / "packages" / "anon" / "package.json").write_text("{}")
    (root / "node_modules" / "dep").mkdir(parents=True)
    (root / "node_modules" / "dep" / "package.json").write_text(json.dumps({"name": "dep"}))
    (root / ".cache" / "x").mkdir(parents=True)
    (root / ".cache" / "x" / "package.json").write_text(json.dumps({"name": "cached"}))
    web = root / "web"
    web.mkdir()
    (web / "package.json").write_text(json.dumps({"name": "web"}))
    (web / "tsconfig.json").write_text(
        '{\n  // comment\n  "compilerOptions": {"strict": true,},\n}\n'
    )


def test_the_converter_maps_packages_through_the_shared_list(tmp_path: Path) -> None:
    _workspace(tmp_path)
    paths = _load("scip_ts_paths")
    names = [
        (n, d.relative_to(tmp_path).as_posix()) for n, d, _ in paths.workspace_packages(tmp_path)
    ]
    assert names == [
        ("app", "."),
        ("@acme/shared", "packages/shared"),
        ("@acme/shared", "packages/zz-copy"),
        ("web", "web"),
    ]
    conv = _load("scip_to_delta")
    assert conv.ts_package_dirs(tmp_path) == {
        "app": "",
        "@acme/shared": "packages/shared",
        "web": "web",
    }
    assert conv.ts_package_dirs(None) == {} and conv.ts_package_dirs(tmp_path / "no") == {}


@pytest.mark.parametrize(
    "fixture",
    [
        b'{ // a fixture\n  "name": "@x/lib",\n}\n',
        b'\xef\xbb\xbf{"name": "@x/lib"}',
        b"\xff\xfe" + '{"name": "@x/lib"}'.encode("utf-16-le"),
        b'{"name": "@x/lib", "weight": NaN}',
    ],
    ids=["jsonc", "utf8-byte-order-mark", "utf16-byte-order-mark", "nan"],
)
def test_the_converter_reads_a_package_json_as_scip_typescript_does(
    tmp_path: Path, fixture: bytes
) -> None:
    """scip-typescript names a file's package by the nearest `package.json`, parsed as
    strict JSON from its text as UTF-8 (`Packages.symbol`, `JSON.parse`), and gives a file
    under one that fails, as one with a comment, a trailing comma, a byte order mark or
    `NaN` does, the anonymous package. So `packages/lib/__fixtures__/package.json`, which
    names `@x/lib` too and comes first in path order, maps no name, and `@x/lib` maps to
    `packages/lib`."""
    lib = tmp_path / "packages" / "lib"
    (lib / "__fixtures__").mkdir(parents=True)
    (lib / "package.json").write_text(json.dumps({"name": "@x/lib"}))
    (lib / "__fixtures__" / "package.json").write_bytes(fixture)
    assert _load("scip_to_delta").ts_package_dirs(tmp_path) == {"@x/lib": "packages/lib"}


def test_the_converter_passes_over_a_package_json_that_is_a_link(tmp_path: Path) -> None:
    """scip-typescript reads a `package.json` only where the name is a file itself
    (`Packages.symbol`: `fs.lstatSync(p).isFile()`), and passes over one that is a link as
    if it were not there. So `packages/lib/__fixtures__/package.json`, a link to
    `../package.json`, maps no name, and `@x/lib` maps to `packages/lib`; the compiler
    follows the link, so for the rewrite the fixture is a scope that names `@x/lib`."""
    lib = tmp_path / "packages" / "lib"
    (lib / "__fixtures__").mkdir(parents=True)
    (lib / "package.json").write_text(json.dumps({"name": "@x/lib"}))
    (lib / "__fixtures__" / "package.json").symlink_to("../package.json")
    assert _load("scip_to_delta").ts_package_dirs(tmp_path) == {"@x/lib": "packages/lib"}
    rewrite = _load("scip_ts_paths")
    assert [d for _n, d, _ in rewrite.workspace_packages(tmp_path)] == [lib / "__fixtures__", lib]


def _proc(root: Path, *flags: str, timeout: float | None = None):
    return subprocess.run(
        [sys.executable, str(_HARNESS / "scip_ts_paths.py"), str(root), *flags],
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout,
    )


def _run(root: Path, *flags: str) -> str:
    return _proc(root, *flags).stdout


def test_patch_then_restore_puts_every_tsconfig_back(tmp_path: Path) -> None:
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    original = tsconfig.read_bytes()

    assert "+1 paths" in _run(tmp_path, "--dry-run")
    assert tsconfig.read_bytes() == original
    assert not (tmp_path / "web" / "tsconfig.json.scip-bak").exists()

    _run(tmp_path)
    cfg = json.loads(tsconfig.read_text())
    assert cfg["compilerOptions"]["paths"] == {"@acme/shared": ["../packages/shared/src/index.ts"]}
    assert cfg["compilerOptions"]["strict"] is True
    assert (tmp_path / "web" / "tsconfig.json.scip-bak").read_bytes() == original

    assert "restored 1 tsconfig(s)" in _run(tmp_path, "--restore")
    assert tsconfig.read_bytes() == original
    assert not (tmp_path / "web" / "tsconfig.json.scip-bak").exists()


def _noemit(text: str) -> str:
    cfg = json.loads(text)
    cfg["compilerOptions"]["noEmit"] = True
    return json.dumps(cfg, indent=2) + "\n"


def _comment(text: str) -> str:
    return text.replace("{", "{ // mine", 1)


@pytest.mark.parametrize("then", ["restored", "patched-again", "patched-after-a-package-came"])
@pytest.mark.parametrize(
    "edit",
    [_noemit, lambda text: text.rstrip("\n"), _comment],
    ids=["option", "final-newline", "comment"],
)
def test_an_edit_made_after_a_patch_is_kept(
    tmp_path: Path, edit: Callable[[str], str], then: str
) -> None:
    """The project's `web/tsconfig.json` is edited after a pass patched it: it is the
    project's own again. A restore leaves it and the backup of the one before it, and says
    so. A later pass does not write over it: where it has entries to add, it backs the
    edited one up under a name of its own, and the restore gives that one back."""
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    backup = tmp_path / "web" / "tsconfig.json.scip-bak"
    original = tsconfig.read_bytes()
    _run(tmp_path)
    tsconfig.write_text(edit(tsconfig.read_text()))
    edited = tsconfig.read_bytes()

    if then != "restored":
        if then == "patched-after-a-package-came":
            new = tmp_path / "packages" / "new"
            (new / "src").mkdir(parents=True)
            (new / "src" / "index.ts").write_text("export const y = 1;\n")
            (new / "package.json").write_text(
                json.dumps({"name": "@acme/new", "exports": "./dist/index.js"})
            )
        _run(tmp_path)
        patched = json.loads(tsconfig.read_text()) if tsconfig.read_bytes() != edited else None
        assert (patched is not None) == (then == "patched-after-a-package-came")
        if patched is not None:
            assert set(patched["compilerOptions"]["paths"]) == {"@acme/shared", "@acme/new"}
            assert patched["compilerOptions"].get("noEmit") == (True if edit is _noemit else None)
    out = _proc(tmp_path, "--restore")
    assert tsconfig.read_bytes() == edited
    assert [p.read_bytes() for p in (tmp_path / "web").glob("*.scip-bak")] == [original]
    assert backup.read_bytes() == original
    if then != "patched-after-a-package-came":
        assert "web/tsconfig.json: changed since it was patched" in out.stderr


def test_patch_keeps_inherited_paths_and_their_base(tmp_path: Path) -> None:
    _workspace(tmp_path)
    (tmp_path / "internal").mkdir()
    (tmp_path / "internal" / "index.ts").write_text("export const i = 1;\n")
    # No baseUrl: the base's paths resolve from the base's own directory.
    (tmp_path / "tsconfig.base.json").write_text(
        json.dumps({"compilerOptions": {"paths": {"@local/internal": ["./internal/index.ts"]}}})
    )
    (tmp_path / "web" / "tsconfig.json").write_text(
        json.dumps({"extends": "../tsconfig.base.json"})
    )
    # A baseUrl the package sets itself: the added paths are written against it.
    api = tmp_path / "api"
    api.mkdir()
    (api / "package.json").write_text(json.dumps({"name": "api"}))
    (api / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"baseUrl": "src", "paths": {"~/*": ["*"]}}})
    )

    _run(tmp_path)
    web = json.loads((tmp_path / "web" / "tsconfig.json").read_text())["compilerOptions"]
    assert web == {
        "paths": {
            "@acme/shared": ["../packages/shared/src/index.ts"],
            "@local/internal": ["../internal/index.ts"],
        }
    }
    api_options = json.loads((api / "tsconfig.json").read_text())["compilerOptions"]
    assert api_options == {
        "baseUrl": "src",
        "paths": {"@acme/shared": ["../../packages/shared/src/index.ts"], "~/*": ["*"]},
    }


def test_a_cycle_through_array_extends_ends_where_typescript_stops_it(tmp_path: Path) -> None:
    _workspace(tmp_path)
    for name, others in (("a", ["b", "c"]), ("b", ["a", "c"]), ("c", ["a", "b"])):
        (tmp_path / f"{name}.json").write_text(
            json.dumps({"extends": [f"./{o}.json" for o in others]})
        )
    (tmp_path / "web" / "tsconfig.json").write_text(json.dumps({"extends": "../a.json"}))

    # the walk keeps the configs it has entered, as TypeScript's resolution
    # stack does (TS18000); a depth cap alone is exponential over arrays
    assert "patched 1 tsconfig(s)" in _proc(tmp_path, timeout=20).stdout


def test_a_base_with_a_byte_order_mark_still_gives_its_paths(tmp_path: Path) -> None:
    _workspace(tmp_path)
    (tmp_path / "internal").mkdir()
    (tmp_path / "internal" / "index.ts").write_text("export const i = 1;\n")
    (tmp_path / "tsconfig.base.json").write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps(
            {"compilerOptions": {"paths": {"@local/internal": ["./internal/index.ts"]}}}
        ).encode()
    )
    (tmp_path / "web" / "tsconfig.json").write_text(
        json.dumps({"extends": "../tsconfig.base.json"})
    )

    _run(tmp_path)
    web = json.loads((tmp_path / "web" / "tsconfig.json").read_text())["compilerOptions"]
    assert web["paths"]["@local/internal"] == ["../internal/index.ts"]
    assert "@acme/shared" in web["paths"]


def test_an_extends_that_cannot_be_followed_leaves_the_package_unpatched(tmp_path: Path) -> None:
    _workspace(tmp_path)
    web = tmp_path / "web" / "tsconfig.json"
    web.write_text(json.dumps({"extends": "@co/tsconfig/base"}))
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "package.json").write_text(json.dumps({"name": "bad"}))
    (bad / "tsconfig.json").write_text(json.dumps({"extends": "../broken.json"}))
    (tmp_path / "broken.json").write_text("{ not json")
    original = web.read_bytes()

    out = _proc(tmp_path)
    assert web.read_bytes() == original
    assert not (tmp_path / "web" / "tsconfig.json.scip-bak").exists()
    assert not (bad / "tsconfig.json.scip-bak").exists()
    assert "extends not followed" in out.stderr
    assert "patched 0 tsconfig(s)" in out.stdout


def test_config_dir_is_matched_in_any_case(tmp_path: Path) -> None:
    _workspace(tmp_path)
    (tmp_path / "tsconfig.base.json").write_text(
        json.dumps({"compilerOptions": {"paths": {"@l/*": ["${ConfigDir}/internal/*"]}}})
    )
    (tmp_path / "web" / "tsconfig.json").write_text(
        json.dumps(
            {"extends": "../tsconfig.base.json", "compilerOptions": {"baseUrl": "${CONFIGDIR}/src"}}
        )
    )

    _run(tmp_path)
    web = json.loads((tmp_path / "web" / "tsconfig.json").read_text())["compilerOptions"]
    assert web["paths"]["@acme/shared"] == ["../../packages/shared/src/index.ts"]
    assert web["paths"]["@l/*"] == ["${ConfigDir}/internal/*"]


def test_restore_gives_back_the_bytes_of_a_crlf_tsconfig(tmp_path: Path) -> None:
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    tsconfig.write_bytes(b'{\r\n  "compilerOptions": {"strict": true}\r\n}\r\n')
    original = tsconfig.read_bytes()

    _run(tmp_path)
    assert (tmp_path / "web" / "tsconfig.json.scip-bak").read_bytes() == original
    _run(tmp_path, "--restore")
    assert tsconfig.read_bytes() == original


@pytest.mark.parametrize("killed", [False, True], ids=["one-pass", "after-a-killed-pass"])
def test_a_tsconfig_that_is_a_link_is_restored_as_the_link_and_its_target_never_changes(
    tmp_path: Path, killed: bool
) -> None:
    """`web/tsconfig.json` is a link to `tsconfig.src.json`: the patched config takes the
    link's name, and the file it leads to, which another config can read, keeps its bytes.
    The restore puts the link back. A killed pass leaves the backup, and the next checkout
    puts the link back at its name: the pass after it still writes nothing through it, and
    leaves that backup, which no config records, as it could be the project's."""
    _workspace(tmp_path)
    web = tmp_path / "web"
    link, target = web / "tsconfig.json", web / "tsconfig.src.json"
    link.rename(target)
    link.symlink_to("tsconfig.src.json")
    original = target.read_bytes()

    if killed:
        _run(tmp_path)
        link.unlink()
        link.symlink_to("tsconfig.src.json")
    assert "patched 1 tsconfig(s)" in _run(tmp_path)
    assert not link.is_symlink()
    assert _options(link)["paths"] == {"@acme/shared": ["../packages/shared/src/index.ts"]}
    assert target.read_bytes() == original

    assert "restored 1 tsconfig(s)" in _run(tmp_path, "--restore")
    assert os.readlink(link) == "tsconfig.src.json"
    assert target.read_bytes() == original
    left = [web / "tsconfig.json.scip-bak"] if killed else []
    assert list(tmp_path.rglob("*.scip-bak")) == left


def test_a_linked_tsconfig_and_the_file_it_leads_to_are_each_patched_from_the_project_s_own(
    tmp_path: Path,
) -> None:
    """The indexer is given `web/tsconfig.json`, a link to `configs/web.json`, and that file
    too. Each takes entries written from its own directory, the same in either order, and
    the restore puts both back."""
    results = []
    for order in (1, -1):
        root = tmp_path / f"order{order}"
        root.mkdir()
        _workspace(root)
        link, target = root / "web" / "tsconfig.json", root / "configs" / "web.json"
        target.parent.mkdir()
        link.rename(target)
        link.symlink_to("../configs/web.json")
        original = target.read_bytes()
        selected = ["web/tsconfig.json", "configs/web.json"][::order]
        flags = [arg for rel in selected for arg in ("--config", rel)]
        assert "patched 2 tsconfig(s)" in _run(root, *flags)
        results.append((_options(link)["paths"], _options(target)["paths"]))
        _run(root, *flags, "--restore")
        assert os.readlink(link) == "../configs/web.json"
        assert target.read_bytes() == original
    entries = {"@acme/shared": ["../packages/shared/src/index.ts"]}
    assert results == [(entries, entries)] * 2


@pytest.mark.parametrize("link", ["web", "web-by-another"])
def test_a_config_that_extends_a_patched_link_reads_what_the_project_wrote(
    tmp_path: Path, link: str
) -> None:
    """`web/tsconfig.json` is a link to `configs/web.json`, itself or through
    `configs/link.json`, and `app/deep/tsconfig.json` extends it. In whichever order the
    three are patched, app's entry for `@acme/shared` leads to the package from app's own
    directory, not to a path written for the file the link leads to."""
    results = []
    for order in (1, -1):
        root = tmp_path / f"order{order}"
        root.mkdir()
        _workspace(root)
        web, target = root / "web" / "tsconfig.json", root / "configs" / "web.json"
        target.parent.mkdir()
        web.rename(target)
        if link == "web":
            web.symlink_to("../configs/web.json")
        else:
            (root / "configs" / "link.json").symlink_to("web.json")
            web.symlink_to("../configs/link.json")
        app = root / "app" / "deep" / "tsconfig.json"
        app.parent.mkdir(parents=True)
        app.write_text(json.dumps({"extends": "../../web/tsconfig.json"}))
        selected = ["web/tsconfig.json", "configs/web.json", "app/deep/tsconfig.json"][::order]
        flags = [arg for rel in selected for arg in ("--config", rel)]
        assert "patched 3 tsconfig(s)" in _run(root, *flags)
        results.append(_options(app)["paths"])
        assert "restored 3 tsconfig(s)" in _run(root, *flags, "--restore")
        assert web.is_symlink() and not list(root.rglob("*.scip-bak"))
    assert results == [{"@acme/shared": ["../../packages/shared/src/index.ts"]}] * 2


def test_a_tsconfig_whose_compiler_options_are_null_is_patched(tmp_path: Path) -> None:
    """The compiler reads a null `compilerOptions` as one that is absent."""
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    tsconfig.write_text('{"compilerOptions": null}')

    assert "patched 1 tsconfig(s)" in _run(tmp_path)
    assert _options(tsconfig)["paths"] == {"@acme/shared": ["../packages/shared/src/index.ts"]}


@pytest.mark.parametrize("survived", [0, 1], ids=["at-the-backup", "at-the-patched"])
@pytest.mark.parametrize("kind", ["file", "link"])
@pytest.mark.parametrize("again", [True, False], ids=["patched-again", "restored-at-once"])
def test_a_patch_stopped_at_any_step_leaves_a_config_at_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, survived: int, again: bool
) -> None:
    """A pass stopped before the backup, or the patched config, takes its name leaves the
    project's config at `web/tsconfig.json`. The next pass patches it, and the restore gives
    the project's back, with nothing of either pass beside it, as it does where it runs
    right after the stop."""
    _workspace(tmp_path)
    tsconfig, source = tmp_path / "web" / "tsconfig.json", tmp_path / "web" / "tsconfig.src.json"
    if kind == "link":
        tsconfig.rename(source)
        tsconfig.symlink_to("tsconfig.src.json")
    original, held = tsconfig.read_bytes(), sorted((tmp_path / "web").iterdir())
    paths = _load("scip_ts_paths")
    packages = paths.workspace_packages(tmp_path)
    replace, done = Path.replace, []

    def stopped(self: Path, target: Path) -> Path:
        if len(done) == survived:
            raise KeyboardInterrupt
        done.append(target)
        return replace(self, target)

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(Path, "replace", stopped)
        paths._patch(tsconfig, tmp_path, packages, dry=False)
    assert tsconfig.read_bytes() == original
    if again:
        assert "patched 1 tsconfig(s)" in _run(tmp_path)
    assert kind == "file" or source.read_bytes() == original
    _run(tmp_path, "--restore")
    assert tsconfig.is_symlink() == (kind == "link")
    assert tsconfig.read_bytes() == original
    assert sorted((tmp_path / "web").iterdir()) == held


@pytest.mark.parametrize("aliased", [True, False], ids=["nothing-to-add", "patched"])
@pytest.mark.parametrize("linked", [True, False], ids=["the-config-s-target", "beside-it"])
def test_a_project_file_named_like_a_temporary_one_is_kept(
    tmp_path: Path, linked: bool, aliased: bool
) -> None:
    """The project's own `web/tsconfig.json.scip-part`, beside the config or the file the
    config links to, is the same after a patch and after the restore, whether the patch
    wrote entries or an alias of the project's left it none to write."""
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    named = tmp_path / "web" / "tsconfig.json.scip-part"
    if aliased:
        tsconfig.write_text(json.dumps({"compilerOptions": {"paths": {"*": ["src/*"]}}}))
    if linked:
        tsconfig.rename(named)
        tsconfig.symlink_to(named.name)
    else:
        named.write_text("the project's\n")
    original, held = tsconfig.read_bytes(), named.read_bytes()
    entries = sorted(tsconfig.parent.iterdir())

    assert f"patched {0 if aliased else 1} tsconfig(s)" in _run(tmp_path)
    assert named.read_bytes() == held
    assert f"restored {0 if aliased else 1} tsconfig(s)" in _run(tmp_path, "--restore")
    assert named.read_bytes() == held
    assert tsconfig.is_symlink() == linked and tsconfig.read_bytes() == original
    assert sorted(tsconfig.parent.iterdir()) == entries


@pytest.mark.parametrize("patched", [True, False], ids=["after-a-patch", "alone"])
@pytest.mark.parametrize("config", ["with-nothing-to-add", "absent"])
@pytest.mark.parametrize("kept", ["link-to-nothing", "file", "copy"])
def test_a_restore_leaves_a_config_no_pass_wrote(
    tmp_path: Path, kept: str, config: str, patched: bool
) -> None:
    """The project keeps its own `web/tsconfig.json.scip-bak`, a file, a copy of its config
    or a link to `missing.json`, and its config's catch-all alias leaves the patch nothing to write, or
    there is no config. The harness restores on exit whether the patch ran or not: the
    config and the project's file both stay as they are."""
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    named = tmp_path / "web" / "tsconfig.json.scip-bak"
    original = json.dumps({"compilerOptions": {"paths": {"*": ["./src/*"]}}}).encode()
    if config == "absent":
        tsconfig.unlink()
    else:
        tsconfig.write_bytes(original)
    if kept == "link-to-nothing":
        named.symlink_to("missing.json")
    else:
        named.write_bytes(original if kept == "copy" else b"the project's\n")

    if patched:
        assert "patched 0 tsconfig(s)" in _run(tmp_path)
    assert "restored 0 tsconfig(s)" in _run(tmp_path, "--restore")
    if config == "absent":
        assert not os.path.lexists(tsconfig)
    else:
        assert not tsconfig.is_symlink() and tsconfig.read_bytes() == original
    if kept == "link-to-nothing":
        assert os.readlink(named) == "missing.json"
    else:
        assert named.read_bytes() == (original if kept == "copy" else b"the project's\n")


@pytest.mark.parametrize("passes", [1, 2], ids=["one-pass", "after-a-killed-pass"])
@pytest.mark.parametrize(
    "kind", ["file", "config", "the-same-config", "link", "link-to-nothing", "directory"]
)
def test_a_project_file_named_like_a_backup_is_kept(tmp_path: Path, kind: str, passes: int) -> None:
    """`web/tsconfig.json.scip-bak` is the project's own, one that holds just what its
    config does included, and so is a file at the name a digest of the config gives: the
    patch reads the config itself, for it and for the `app/tsconfig.json` that extends it,
    and keeps its backup under a name nothing lies at. The restore gives the config back,
    with nothing beside it but the project's files, a pass a kill stopped before its
    restore included."""
    _workspace(tmp_path)
    web = tmp_path / "web"
    tsconfig, named = web / "tsconfig.json", web / "tsconfig.json.scip-bak"
    tsconfig.write_text(json.dumps({"compilerOptions": {"paths": {"@l/*": ["./l/*"]}}}))
    (web / "old.json").write_text(json.dumps({"compilerOptions": {"paths": {"*": ["./old/*"]}}}))
    if kind == "file":
        named.write_text("the project's\n")
    elif kind == "config":
        named.write_bytes((web / "old.json").read_bytes())
    elif kind == "the-same-config":
        named.write_bytes(tsconfig.read_bytes())
    elif kind == "directory":
        named.mkdir()
    else:
        named.symlink_to("old.json" if kind == "link" else "missing.json")
    digest = _load("scip_ts_paths")._digest(tsconfig)
    by_digest = web / f"tsconfig.json.{digest}.scip-bak"
    by_digest.write_text("the project's too\n")
    (tmp_path / "app").mkdir()
    app = tmp_path / "app" / "tsconfig.json"
    app.write_text(json.dumps({"extends": "../web/tsconfig.json"}))

    def held() -> dict[Path, str | bytes | None]:
        return {
            p: os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
            for p in [*web.iterdir(), *app.parent.iterdir()]
        }

    before = held()
    flags = ["--config", "web/tsconfig.json", "--config", "app/tsconfig.json"]
    shared = {"@acme/shared": ["../packages/shared/src/index.ts"]}
    for _ in range(passes):
        assert "patched 2 tsconfig(s)" in _run(tmp_path, *flags)
        assert _options(tsconfig)["paths"] == {**shared, "@l/*": ["./l/*"]}
        assert _options(app)["paths"] == {**shared, "@l/*": ["../web/l/*"]}
        assert {p: held()[p] for p in (named, by_digest)} == {
            p: before[p] for p in (named, by_digest)
        }
    assert "restored 2 tsconfig(s)" in _run(tmp_path, *flags, "--restore")
    assert held() == before


@pytest.mark.parametrize("moved", ["text", "mode", "link"])
def test_a_config_checked_out_after_a_killed_pass_is_the_one_restored(
    tmp_path: Path, moved: str
) -> None:
    """A killed pass leaves its backup, and a later commit's checkout writes that commit's
    config over the patched one, with another alias, as an executable, or as a link. The
    next pass patches and restores the later config, not the one in the older backup, and
    so does a restore with no patch before it."""
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    original = tsconfig.read_bytes()
    _run(tmp_path)
    tsconfig.unlink()
    if moved == "link":
        (tmp_path / "web" / "tsconfig.src.json").write_bytes(original)
        tsconfig.symlink_to("tsconfig.src.json")
    elif moved == "mode":
        tsconfig.write_bytes(original)
        tsconfig.chmod(0o755)
    else:
        original = json.dumps({"compilerOptions": {"paths": {"@l/*": ["./l/*"]}}}).encode()
        tsconfig.write_bytes(original)
    mode = tsconfig.lstat().st_mode

    def unchanged() -> bool:
        return tsconfig.lstat().st_mode == mode and tsconfig.read_bytes() == original

    assert "restored 0 tsconfig(s)" in _run(tmp_path, "--restore")
    assert unchanged()
    assert "patched 1 tsconfig(s)" in _run(tmp_path)
    assert ("@l/*" in _options(tsconfig)["paths"]) == (moved == "text")
    assert "restored 1 tsconfig(s)" in _run(tmp_path, "--restore")
    assert unchanged()


@pytest.mark.parametrize("left", ["no-alias", "unreadable-chain"])
def test_a_later_pass_with_no_alias_to_add_drops_a_killed_pass_s(tmp_path: Path, left: str) -> None:
    """A killed pass leaves `web/tsconfig.json` patched with an alias. By the next pass the
    package exports nothing, or a config `web`'s extends is gone, so the pass adds no alias:
    it puts the project's config back, which the compiler then reads, where a dry run writes
    nothing."""
    _workspace(tmp_path)
    tsconfig, base = tmp_path / "web" / "tsconfig.json", tmp_path / "tsconfig.base.json"
    base.write_text("{}")
    tsconfig.write_text('{"extends": "../tsconfig.base.json"}\n')
    original = tsconfig.read_bytes()
    _run(tmp_path)
    patched = tsconfig.read_bytes()
    assert "@acme/shared" in _options(tsconfig)["paths"]
    if left == "no-alias":
        package = tmp_path / "packages" / "shared" / "package.json"
        package.write_text(json.dumps({"name": "@acme/shared"}))
    else:
        base.unlink()

    assert "patched 0 tsconfig(s)" in _run(tmp_path, "--dry-run")
    assert tsconfig.read_bytes() == patched
    assert "patched 0 tsconfig(s)" in _run(tmp_path)
    assert tsconfig.read_bytes() == original
    assert list((tmp_path / "web").glob("*.scip-bak")) == []


def test_the_compiler_reads_a_patched_config_with_no_diagnostic(
    tmp_path: Path, ts_compiler: str
) -> None:
    """scip-typescript indexes nothing of a project whose config holds a diagnostic, and the
    patched config holds a key of this script's own beside the compiler's."""
    _workspace(tmp_path)
    (tmp_path / "web" / "a.ts").write_text("export const a = 1;\n")
    _run(tmp_path)
    (config,) = _load("scip_ts_projects").run_oracle(tmp_path, ["web/tsconfig.json"])["configs"]
    assert config["parsed"] is True and config["errors"] == []
    assert config["fileNames"] == ["web/a.ts"]


def test_restore_puts_back_a_link_whose_target_is_gone(tmp_path: Path) -> None:
    _workspace(tmp_path)
    tsconfig, source = tmp_path / "web" / "tsconfig.json", tmp_path / "web" / "tsconfig.src.json"
    tsconfig.rename(source)
    tsconfig.symlink_to("tsconfig.src.json")
    _run(tmp_path)
    source.unlink()

    assert "restored 1 tsconfig(s)" in _run(tmp_path, "--restore")
    assert os.readlink(tsconfig) == "tsconfig.src.json"
    assert not list(tmp_path.rglob("*.scip-bak"))


def test_restore_keeps_the_mode_of_a_tsconfig(tmp_path: Path) -> None:
    _workspace(tmp_path)
    tsconfig = tmp_path / "web" / "tsconfig.json"
    tsconfig.chmod(0o755)

    _run(tmp_path)
    _run(tmp_path, "--restore")
    assert tsconfig.stat().st_mode & 0o777 == 0o755  # git reads the executable bit


def _kit(root: Path, web_paths: dict[str, list[str]]) -> Path:
    """A workspace package with a root and a subpath export, and a consumer
    whose own tsconfig sets `web_paths`."""
    _workspace(root)
    kit = root / "packages" / "kit"
    (kit / "src").mkdir(parents=True)
    (kit / "src" / "index.ts").write_text("export const kit = 1;\n")
    (kit / "src" / "feature.ts").write_text("export const feature = 1;\n")
    (kit / "package.json").write_text(
        json.dumps(
            {
                "name": "@acme/kit",
                "exports": {".": "./dist/index.js", "./feature": "./dist/feature.js"},
            }
        )
    )
    web = root / "web" / "tsconfig.json"
    web.write_text(json.dumps({"compilerOptions": {"paths": web_paths}}))
    return web


def test_alias_in_effect_keeps_a_subpath_its_wildcard_matches(tmp_path: Path) -> None:
    # TypeScript tries an exact key before any pattern (matchPatternOrExact),
    # so an added `@acme/kit/feature` would take the import from `@acme/kit/*`
    web = _kit(tmp_path, {"@acme/kit/*": ["./local/*.ts"]})

    _run(tmp_path)
    paths = json.loads(web.read_text())["compilerOptions"]["paths"]
    assert paths == {
        "@acme/shared": ["../packages/shared/src/index.ts"],
        "@acme/kit": ["../packages/kit/src/index.ts"],
        "@acme/kit/*": ["./local/*.ts"],
    }


def test_alias_in_effect_that_does_not_match_leaves_the_subpath_added(tmp_path: Path) -> None:
    # neither pattern fits around `@acme/kit/feature`: one prefix differs,
    # the other suffix does, and a key with two stars matches nothing
    configured = {
        "@acme/other/*": ["./other/*"],
        "@acme/kit/*/x": ["./x/*"],
        "@acme/*/*": ["./two/*"],
    }
    web = _kit(tmp_path, configured)

    _run(tmp_path)
    paths = json.loads(web.read_text())["compilerOptions"]["paths"]
    assert paths == {
        "@acme/shared": ["../packages/shared/src/index.ts"],
        "@acme/kit": ["../packages/kit/src/index.ts"],
        "@acme/kit/feature": ["../packages/kit/src/feature.ts"],
        **configured,
    }


def test_alias_in_effect_keeps_its_exact_key(tmp_path: Path) -> None:
    web = _kit(tmp_path, {"@acme/kit/feature": ["./local/feature.ts"]})

    assert "+2 paths" in _run(tmp_path)
    paths = json.loads(web.read_text())["compilerOptions"]["paths"]
    assert paths == {
        "@acme/shared": ["../packages/shared/src/index.ts"],
        "@acme/kit": ["../packages/kit/src/index.ts"],
        "@acme/kit/feature": ["./local/feature.ts"],
    }


def test_a_named_config_is_patched_and_restored_alone(tmp_path: Path) -> None:
    """`--config` names the files the indexer reads; only those change."""
    _workspace(tmp_path)
    web = tmp_path / "web"
    build = web / "tsconfig.build.json"
    build.write_bytes(b'{"compilerOptions": {"strict": true},\r\n "include": ["src"]}\r\n')
    original = build.read_bytes()
    beside = (web / "tsconfig.json").read_bytes()

    out = _run(tmp_path, "--config", "web/tsconfig.build.json")
    assert "web/tsconfig.build.json: +1 paths" in out and "patched 1 tsconfig(s)" in out
    cfg = json.loads(build.read_text())
    assert cfg["compilerOptions"]["paths"] == {"@acme/shared": ["../packages/shared/src/index.ts"]}
    assert (web / "tsconfig.json").read_bytes() == beside
    assert not (web / "tsconfig.json.scip-bak").exists()

    assert "restored 1" in _run(tmp_path, "--config", "web/tsconfig.build.json", "--restore")
    assert build.read_bytes() == original
    assert sorted(p.name for p in web.iterdir()) == [
        "package.json",
        "tsconfig.build.json",
        "tsconfig.json",
    ]


def _chained(root: Path) -> list[str]:
    """`web/tsconfig.build.json` extends `web/tsconfig.json`, and a config
    in `@acme/shared` extends `web/tsconfig.json` from another package; all
    three are selected."""
    _workspace(root)
    web = root / "web"
    (web / "src").mkdir()
    (web / "src" / "index.ts").write_text("export const w = 1;\n")
    (web / "package.json").write_text(
        json.dumps({"name": "web", "exports": {".": "./dist/index.js"}})
    )
    (web / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"paths": {"@local/*": ["./local/*"]}}})
    )
    (web / "tsconfig.build.json").write_text(json.dumps({"extends": "./tsconfig.json"}))
    shared = root / "packages" / "shared"
    (shared / "tsconfig.build.json").write_text(json.dumps({"extends": "../../web/tsconfig.json"}))
    return ["web/tsconfig.json", "web/tsconfig.build.json", "packages/shared/tsconfig.build.json"]


def _options(path: Path) -> dict:
    return json.loads(path.read_text())["compilerOptions"]


def test_a_named_config_over_a_rewritten_tsconfig_reads_what_the_project_wrote(
    tmp_path: Path,
) -> None:
    """A selected config is computed from the configs as the project wrote
    them: one that extends a rewritten `tsconfig.json` carries that file's
    own aliases and its own workspace entries, never the entries added for
    the parent, and the result is the same in either order."""
    results = []
    for order in (1, -1):
        root = tmp_path / f"order{order}"
        root.mkdir()
        selected = _chained(root)
        originals = {rel: (root / rel).read_bytes() for rel in selected}
        flags = [arg for rel in selected[::order] for arg in ("--config", rel)]
        assert "patched 3 tsconfig(s)" in _run(root, *flags)
        results.append({rel: _options(root / rel) for rel in selected})
        _run(root, *flags, "--restore")
        assert {rel: (root / rel).read_bytes() for rel in selected} == originals
        assert not list(root.rglob("*.scip-bak"))
    assert results[0] == results[1]
    got = results[0]
    assert got["web/tsconfig.json"]["paths"] == {
        "@acme/shared": ["../packages/shared/src/index.ts"],
        "@local/*": ["./local/*"],
    }
    # Same package: the same entries as its parent, each once.
    assert got["web/tsconfig.build.json"]["paths"] == got["web/tsconfig.json"]["paths"]
    # Another package: `web` is added for it, the parent's `@acme/shared`
    # (this package's own name) is not, and the alias resolves from `web`.
    assert got["packages/shared/tsconfig.build.json"]["paths"] == {
        "web": ["../../web/src/index.ts"],
        "@local/*": ["../../web/local/*"],
    }


def test_trailing_comma_strip_leaves_a_quoted_value_alone() -> None:
    cfg = _load("scip_ts_paths")._parse_tsconfig(
        '{"compilerOptions": {"paths": {"@local": ["./file,].ts",],},},}'
    )
    assert cfg is not None
    assert cfg["compilerOptions"]["paths"] == {"@local": ["./file,].ts"]}


def test_module_suffixes_are_those_of_the_last_config_in_the_chain_that_sets_them(
    tmp_path: Path,
) -> None:
    """The compiler takes `moduleSuffixes` whole from the last config in the `extends`
    chain that sets them, the last entry of an array `extends` first. Empty ones, or none
    set, try each name as it is; a config that does not exist sets none. A chain the walk
    cannot follow or a config it cannot parse leaves them unknown, and its aliases too."""
    rewrite = _load("scip_ts_paths")

    def config(name: str, **fields: object) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(fields))
        return path

    def suffixes(path: Path) -> tuple[str, ...] | None:
        options = rewrite.in_effect(path)
        return None if options is None else options.tried

    native = {"moduleSuffixes": [".native", ""]}
    config("native.json", compilerOptions=native)
    config("ios.json", compilerOptions={"moduleSuffixes": [".ios"]})
    config("empty.json", compilerOptions={"moduleSuffixes": []})
    config("loop.json", extends="./loop.json")
    assert suffixes(config("a.json", extends="./native.json")) == (".native", "")
    both = config("b.json", extends=["./native.json", "./ios.json"])
    assert suffixes(both) == (".ios",)
    own = config("c.json", extends="./native.json", compilerOptions={"moduleSuffixes": [".web"]})
    assert suffixes(own) == (".web",)
    assert suffixes(config("d.json", extends="./empty.json")) == ("",)
    assert suffixes(config("e.json", extends="./loop.json")) == ("",)
    assert suffixes(tmp_path / "absent.json") == ("",)
    assert suffixes(config("f.json", extends="./missing.json")) is None
    (tmp_path / "broken.json").write_text("{")
    assert suffixes(tmp_path / "broken.json") is None


def test_an_alias_in_effect_takes_each_specifier_its_key_matches(tmp_path: Path) -> None:
    """An alias a config sets, or one its `extends` chain gives it, takes each specifier
    its key matches, as `_patch` reads it; a config that does not exist sets none."""
    rewrite = _load("scip_ts_paths")
    aliased = {"compilerOptions": {"paths": {"@x/*": ["./generated/*"]}}}
    (tmp_path / "base.json").write_text(json.dumps(aliased))
    (tmp_path / "app.json").write_text(json.dumps({"extends": "./base.json"}))
    for config in ("base.json", "app.json"):
        options = rewrite.in_effect(tmp_path / config)
        assert options.takes("@x/lib") and not options.takes("@y/lib")
    assert not rewrite.in_effect(tmp_path / "absent.json").takes("@x/lib")


class _Recorded:
    """The checkout as it is (`scip_ts_paths.Files`), each path a read asks about kept."""

    def __init__(self) -> None:
        self.asked: list[Path] = []

    def is_file(self, path: Path) -> bool:
        self.asked.append(path)
        return path.is_file()

    def is_dir(self, path: Path) -> bool:
        self.asked.append(path)
        return path.is_dir()

    def entries(self, directory: Path, keep: Callable[[str], bool]) -> list[tuple[str, bool]]:
        self.asked.append(directory)
        return [(e.name, e.is_file()) for e in sorted(directory.iterdir()) if keep(e.name)]


def test_a_pattern_export_of_a_build_directory_expands_over_the_package_s_own_entries(
    tmp_path: Path,
) -> None:
    """`./*` exports `./dist/*.js`, and the package holds neither `dist` nor `src`: the last
    source form of `dist/` is the package's own directory, as `src/a.ts` and then `a.ts`
    are for `./dist/a.js`, so the pattern expands over the package's entries, `a.ts` and
    `lib.ts`, and reads nothing outside the package, such as the host's `/lib`."""
    rewrite = _load("scip_ts_paths")
    lib = tmp_path / "packages" / "lib"
    lib.mkdir(parents=True)
    data = {"name": "@x/lib", "exports": {"./*": "./dist/*.js"}}
    (lib / "package.json").write_text(json.dumps(data))
    (lib / "a.ts").write_text("export const a = 1;\n")
    (lib / "lib.ts").write_text("export const l = 1;\n")
    read = _Recorded()
    sources = rewrite.package_sources("@x/lib", lib, data, read)
    assert sources == {"@x/lib/a": lib / "a.ts", "@x/lib/lib": lib / "lib.ts"}
    assert sources == rewrite.package_sources("@x/lib", lib, data)
    assert [path for path in read.asked if path != lib and lib not in path.parents] == []


@pytest.mark.parametrize("dist", ["empty", "dot-file", "built"])
def test_a_pattern_target_s_roots_hold_the_directory_the_rewrite_expands_it_in(
    tmp_path: Path, dist: str
) -> None:
    """`./*` exports `./dist/*.js`, and `src/a.ts` is the package's source. Where `dist/` is
    empty, or holds only a dot-file, which no `*` matches, the rewrite expands the pattern
    over `src/` (`_expand_pattern`), so the directories a module added or deleted below
    moves the export hold `src` beside `dist`, the target's own, below which the compiler
    takes any entry; where `dist/` holds a build, the rewrite expands there, and maps
    `@x/lib/a` to it, and `src` is none. Through a link (`keys`), the target's own
    directory alone."""
    rewrite = _load("scip_ts_paths")
    lib = tmp_path / "lib"
    (lib / "src").mkdir(parents=True)
    (lib / "dist").mkdir()
    data = {"name": "@x/lib", "exports": {"./*": "./dist/*.js"}}
    (lib / "src" / "a.ts").write_text("export const a = 1;\n")
    if dist == "dot-file":
        (lib / "dist" / ".gitkeep").write_text("")
    elif dist == "built":
        (lib / "dist" / "a.js").write_text("export const a = 1;\n")
    _, roots = rewrite.resolution_candidates(lib, data, rewrite._ON_DISK)
    assert roots == ([lib / "dist"] if dist == "built" else [lib / "dist", lib / "src"])
    assert rewrite.resolution_candidates(lib, data, rewrite._ON_DISK, {"./*"})[1] == [lib / "dist"]
    source = lib / ("dist/a.js" if dist == "built" else "src/a.ts")
    assert rewrite.package_sources("@x/lib", lib, data) == {"@x/lib/a": source}


class _Tree:
    """A tree of the files `paths` names below `top` (`scip_ts_paths.Files`), such as a
    window's base, counting the entries a read takes (`taken`)."""

    def __init__(self, top: Path, paths: list[str]) -> None:
        self._files = {top / p for p in paths}
        self._dirs = {d for f in self._files for d in f.parents}
        self.taken = 0

    def is_file(self, path: Path) -> bool:
        return path in self._files

    def is_dir(self, path: Path) -> bool:
        return path in self._dirs

    def entries(self, directory: Path, keep: Callable[[str], bool]) -> Iterator[tuple[str, bool]]:
        for path in sorted(p for p in self._files | self._dirs if p.parent == directory):
            if keep(path.name):
                self.taken += 1
                yield path.name, path in self._files


@pytest.mark.parametrize("window", ["builds", "removes-the-build"])
def test_a_pattern_target_s_roots_hold_where_the_rewrite_expands_it_at_either_end(
    tmp_path: Path, window: str
) -> None:
    """`./*` exports `./dist/*.js`, and `dist/` holds a dot-file at both ends of a window
    that adds `dist/b.js` and `dist/c.js` and deletes `src/a.ts` and `src/z.ts`, or the
    reverse: the rewrite expands the pattern over `dist/` at the end that holds `b.js` and
    over `src/` at the other, so the roots hold both. Each tree's read takes the first
    entry the `*` takes in a directory, and no other: not the dot-file."""
    rewrite = _load("scip_ts_paths")
    lib = tmp_path / "lib"
    data = {"name": "@x/lib", "exports": {"./*": "./dist/*.js"}}
    built = ["dist/.gitkeep", "dist/b.js", "dist/c.js"]
    source = ["dist/.gitkeep", "src/a.ts", "src/z.ts"]
    head, base = (built, source) if window == "builds" else (source, built)
    for path in head:
        (lib / path).parent.mkdir(parents=True, exist_ok=True)
        (lib / path).write_text("export const x = 1;\n")
    at_base = _Tree(lib, base)
    _, roots = rewrite.resolution_candidates(lib, data, at_base)
    assert sorted(roots) == [lib / "dist", lib / "src"]
    assert at_base.taken == 1  # `a.ts` or `b.js`


@pytest.mark.parametrize("keys", [None, {"./*"}], ids=["every-form", "through-a-link"])
def test_a_pattern_target_s_roots_hold_its_directory_where_no_tree_holds_it_as_one(
    tmp_path: Path, keys: set[str] | None
) -> None:
    """`./*` exports `./current/*.js`, then `./fallback/*.js`, and neither the checkout nor
    the base holds a `current` directory, as where a window deletes a link `current` to a
    directory: the base reads the link as the file git records, and its target is unknown.
    The roots hold `current` before `fallback`, so a link the window changes there counts
    (`_reads_through`)."""
    rewrite = _load("scip_ts_paths")
    lib = tmp_path / "lib"
    (lib / "fallback").mkdir(parents=True)
    (lib / "fallback" / "api.ts").write_text("export const a = 1;\n")
    data = {"name": "@x/lib", "exports": {"./*": ["./current/*.js", "./fallback/*.js"]}}
    at_base = _Tree(lib, ["current", "fallback/api.ts"])
    roots = rewrite.resolution_candidates(lib, data, at_base, keys)[1]
    assert roots == [lib / "current", lib / "fallback"]


def test_a_link_that_loops_or_passes_a_file_in_a_pattern_s_directory_is_no_file(
    tmp_path: Path,
) -> None:
    """`./*` exports `./dist/*.js` with no `dist/`, and `src/` holds `a.ts`, a link to
    itself and a link through `package.json`: the checkout's listing reads both links as
    entries that are no file, as `Path.is_file` does, so the rewrite maps `a` alone and the
    move check reads `src/` after the `dist/` it lacks, and neither raises."""
    rewrite = _load("scip_ts_paths")
    lib = tmp_path / "lib"
    (lib / "src").mkdir(parents=True)
    data = {"name": "@x/lib", "exports": {"./*": "./dist/*.js"}}
    (lib / "package.json").write_text(json.dumps(data))
    (lib / "src" / "a.ts").write_text("export const a = 1;\n")
    (lib / "src" / "loop").symlink_to("loop")
    (lib / "src" / "notdir").symlink_to("../package.json/x")
    listed = list(rewrite._ON_DISK.entries(lib / "src", lambda name: True))
    assert listed == [("a.ts", True), ("loop", False), ("notdir", False)]
    assert rewrite.package_sources("@x/lib", lib, data) == {"@x/lib/a": lib / "src" / "a.ts"}
    roots = rewrite.resolution_candidates(lib, data, rewrite._ON_DISK)[1]
    assert roots == [lib / "dist", lib / "src"]


@pytest.mark.parametrize("target", ["/dist/*.js", ".//dist/*.js"])
def test_a_pattern_target_with_a_leading_slash_reads_inside_its_package(
    tmp_path: Path, target: str
) -> None:
    """`./*` exports `/dist/*.js`, or `.//dist/*.js`, and `typesVersions` sends `*` to
    `/types/*`: the rewrite reads the target inside the package, as the compiler reads
    `.//dist/a.js` as `dist/a.js`, and the move check reads every file and directory
    inside it too, the `typesVersions` path among them, which the compiler reads on the
    host: it rebuilds more, never less. Outside it, it reads the package's own path as a
    file alone, at a path in node_modules it is given, `lib.ts` for the package's own
    directory, which the compiler tries through a link, and with none given nothing."""
    rewrite = _load("scip_ts_paths")
    lib = tmp_path / "lib"
    (lib / "dist").mkdir(parents=True)
    (lib / "dist" / "a.js").write_text("export const a = 1;\n")
    data = {
        "name": "@x/lib",
        "exports": {"./*": target},
        "typesVersions": {"*": {"*": ["/types/*"]}},
    }
    read = _Recorded()
    assert rewrite.package_sources("@x/lib", lib, data, read) == {"@x/lib/a": lib / "dist" / "a.js"}
    assert [path for path in read.asked if lib not in (path, *path.parents)] == []
    files, roots = rewrite.resolution_candidates(lib, data, rewrite._ON_DISK)
    assert files and roots
    assert all(lib in (path, *path.parents) for path in [*files, *roots])
    files, _roots = rewrite.resolution_candidates(lib, data, rewrite._ON_DISK, reached_at=[lib])
    beside = [Path(f"{lib}{ext}") for ext in rewrite.RESOLVED_EXTS]
    assert [path for path in files if lib not in (path, *path.parents)] == beside


def test_a_pattern_s_star_takes_no_entry_named_its_prefix_alone(tmp_path: Path) -> None:
    """`./foo-*` exports `./dist/foo-*.js`, and `dist/` holds `foo-a.js` and a directory
    `foo-` with an `index.js`: the `*` takes `a` and nothing for `foo-`, so the rewrite
    maps `@x/lib/foo-a` alone."""
    rewrite = _load("scip_ts_paths")
    lib = tmp_path / "lib"
    (lib / "dist" / "foo-").mkdir(parents=True)
    (lib / "dist" / "foo-" / "index.js").write_text("export const e = 1;\n")
    (lib / "dist" / "foo-a.js").write_text("export const a = 1;\n")
    data = {"name": "@x/lib", "exports": {"./foo-*": "./dist/foo-*.js"}}
    assert rewrite.package_sources("@x/lib", lib, data) == {
        "@x/lib/foo-a": lib / "dist" / "foo-a.js"
    }


@pytest.mark.parametrize("keys", [None, {"./feature.js"}], ids=["every-entry", "through-a-link"])
def test_a_subpath_s_own_path_is_a_candidate_as_a_file_and_as_a_directory(
    tmp_path: Path, keys: set[str] | None
) -> None:
    """`./feature.js` exports `./source/feature.js`. Under Node10, which reads no
    `exports`, the compiler resolves `@x/lib/feature.js` through a link to the package's
    own path joined with the subpath, `feature.ts` or `feature.js.ts`, then the directory
    `feature.js/` by `feature.js/index.ts`, and where `typesVersions` sends the subpath,
    to `types/feature.ts` for `*` sent to `./types/*` (tsc 5.9.3): the candidates hold
    each, and not `feature/index.ts`, which it does not try, and without `own_path` none
    of them."""
    rewrite = _load("scip_ts_paths")
    lib = tmp_path / "lib"
    data = {"name": "@x/lib", "exports": {"./feature.js": "./source/feature.js"}}
    own = {lib / "feature.ts", lib / "feature.js.ts", lib / "feature.js" / "index.ts"}
    files, _roots = rewrite.resolution_candidates(lib, data, rewrite._ON_DISK, keys)
    assert own <= set(files)
    assert lib / "feature" / "index.ts" not in files
    files, _roots = rewrite.resolution_candidates(lib, data, rewrite._ON_DISK, keys, own_path=False)
    assert not own & set(files)
    versions = {**data, "typesVersions": {"*": {"*": ["./types/*"]}}}
    files, _roots = rewrite.resolution_candidates(lib, versions, rewrite._ON_DISK, keys)
    assert lib / "types" / "feature.ts" in files


@pytest.mark.parametrize(
    "keys", [None, {"./styles.css", "./data.json"}], ids=["every-entry", "through-a-link"]
)
def test_a_subpath_of_another_extension_s_own_path_is_a_candidate_with_its_declaration(
    tmp_path: Path, keys: set[str] | None
) -> None:
    """`./styles.css` and `./data.json` export `./dist/styles.css` and `./dist/data.json`.
    Under Node10, which reads no `exports`, the compiler resolves `@x/lib/styles.css`
    through a link to the declaration `styles.d.css.ts` of the package's own path joined
    with the subpath, and `@x/lib/data.json` to `data.d.json.ts` or `data.json` itself,
    with `allowArbitraryExtensions` or without (tsc 5.9.3): the candidates hold each, as
    they do the forms with an extension after the whole name, and where `typesVersions`
    sends the subpath, `types/styles.d.css.ts` for `*` sent to `./types/*`."""
    rewrite = _load("scip_ts_paths")
    lib = tmp_path / "lib"
    exports = {"./styles.css": "./dist/styles.css", "./data.json": "./dist/data.json"}
    data = {"name": "@x/lib", "exports": exports}
    own = {lib / "styles.d.css.ts", lib / "data.d.json.ts", lib / "data.json"}
    files, _roots = rewrite.resolution_candidates(lib, data, rewrite._ON_DISK, keys)
    assert own | {lib / "styles.css.ts", lib / "data.json.d.ts"} <= set(files)
    files, _roots = rewrite.resolution_candidates(lib, data, rewrite._ON_DISK, keys, own_path=False)
    assert not own & set(files)
    versions = {**data, "typesVersions": {"*": {"*": ["./types/*"]}}}
    files, _roots = rewrite.resolution_candidates(lib, versions, rewrite._ON_DISK, keys)
    assert lib / "types" / "styles.d.css.ts" in files


def test_the_owner_of_a_config_is_the_innermost_package_pathlib_holds_it_in(
    tmp_path: Path,
) -> None:
    """A package holds a config where its directory is the config's or one of its parents
    (`Path.parents`), relative or absolute: `.` holds `src`, and `packages/lib` holds
    `packages/lib/src` but not `packages/lib-x`. The rewrite gives a config the aliases of
    each package but that one (`received`)."""
    rewrite = _load("scip_ts_paths")
    for top in (Path("."), tmp_path):
        dirs = [top, top / "packages" / "lib", top / "packages" / "lib-x"]
        packages = [(name, d, {}) for name, d in zip(("root", "lib", "lib-x"), dirs, strict=True)]
        for config, holder in (
            (top / "src", top),
            (top, top),
            (top / "packages" / "lib" / "src", dirs[1]),
            (top / "packages" / "lib-x", dirs[2]),
        ):
            assert holder in (config, *config.parents)
            assert rewrite.owner(config, packages) == holder
        assert [p[0] for p in rewrite.received(top / "src", packages)] == ["lib", "lib-x"]
    assert rewrite.owner(Path("src"), [("lib", tmp_path, {})]) is None


def test_a_package_json_with_a_byte_order_mark_is_a_scope_as_the_compiler_reads_it(
    tmp_path: Path,
) -> None:
    """The compiler reads a `package.json` past a UTF-8 byte order mark, and as UTF-16
    after a UTF-16 one, either byte order (`sys.readFile`): each is a package scope and
    names its package for the rewrite; the converter reads it as scip-typescript does, a
    package that names none."""
    rewrite = _load("scip_ts_paths")
    data = {"name": "@x/lib", "imports": {"#feature": "./src/index.js"}}
    text = json.dumps(data)
    marked = {
        "be": b"\xfe\xff" + text.encode("utf-16-be"),
        "le": b"\xff\xfe" + text.encode("utf-16-le"),
        "utf8": b"\xef\xbb\xbf" + text.encode(),
    }
    for name, raw in marked.items():
        (tmp_path / name).mkdir()
        (tmp_path / name / "package.json").write_bytes(raw)
    scopes = [(n, d.name, got) for n, d, got in rewrite.package_scopes(tmp_path)]
    assert scopes == [("@x/lib", name, data) for name in sorted(marked)]
    assert [d.name for _n, d, _ in rewrite.workspace_packages(tmp_path)] == sorted(marked)
