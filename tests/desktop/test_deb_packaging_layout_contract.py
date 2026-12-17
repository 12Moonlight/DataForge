"""Check tracked Linux bundle layout; this does not build or inspect a package."""

import ast
import importlib
import json
from pathlib import Path
import re

import pytest


DESKTOP = Path(__file__).resolve().parents[2] / "apps" / "desktop"
SCRIPTS = DESKTOP / "scripts"
REVIEWED_TAURI_CLI = "2.12.1"
# In this CLI version, tauri-bundler's Linux debian.rs emits this envelope
# and uses usr/lib/<productName> plus the resolved resource target.
REVIEWED_AR = (b"debian-binary", b"control.tar.gz", b"data.tar.gz")
CLI = "node_modules/@tauri-apps/cli"
LINUX_CLI = "@tauri-apps/cli-linux-x64-gnu"


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _merge_patch(base, patch):
    # Tauri's tracked platform config uses JSON Merge Patch (RFC 7396).
    if not isinstance(patch, dict):
        return patch
    result = dict(base) if isinstance(base, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = _merge_patch(result.get(key), value)
    return result


def _linux_config(tauri_dir):
    base = _read_json(tauri_dir / "tauri.conf.json")
    linux = tauri_dir / "tauri.linux.conf.json"
    if linux.is_file():
        return _merge_patch(base, _read_json(linux))
    for name in ("tauri.linux.conf.json5", "Tauri.linux.toml"):
        assert not (tauri_dir / name).exists(), f"review the Linux evidence layout for {name}"
    return base


def _main_assignment(path, name):
    # Observe the source recipe without importing or invoking the builder.
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    main = next(statement for statement in tree.body
                if isinstance(statement, ast.FunctionDef) and statement.name == "main")
    values = [
        statement.value for statement in main.body if isinstance(statement, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in statement.targets)
    ]
    assert len(values) == 1, f"review the Linux sidecar layout: expected one {name} assignment"
    return values[0]


def _sidecar_recipe(path):
    bundle = _main_assignment(path, "final_bundle")
    suffix = []
    while (isinstance(bundle, ast.BinOp) and isinstance(bundle.op, ast.Div)
           and isinstance(bundle.right, ast.Constant) and isinstance(bundle.right.value, str)):
        suffix.append(bundle.right.value)
        bundle = bundle.left
    assert isinstance(bundle, ast.Name) and bundle.id == "tauri_root" and suffix, (
        "review the Linux sidecar layout: expected a fixed builder path under src-tauri"
    )
    command = _main_assignment(path, "command")
    assert isinstance(command, ast.List), "review the Linux sidecar invocation"
    args = [part.value if isinstance(part, ast.Constant) else None for part in command.elts]
    assert "--onedir" in args and args.count("--name") == 1, "review the Linux sidecar format"
    entry = args[args.index("--name") + 1]
    assert isinstance(entry, str) and suffix[0] == entry, "review the staged sidecar entry name"
    return tuple(reversed(suffix)), entry


def _path_components(value):
    assert isinstance(value, str), "expected a stock Debian resource path"
    parts = tuple(value.split("/"))
    assert all(p not in {".", ".."} and re.fullmatch(r"[A-Za-z0-9_.+-]+", p) for p in parts), (
        f"review the noncanonical stock Debian resource path: {value!r}"
    )
    return parts


def _check_layout(reader, config, bundle, entry, packages):
    wrapper = packages[CLI]
    assert (wrapper["version"], wrapper["optionalDependencies"][LINUX_CLI],
            packages["node_modules/" + LINUX_CLI]["version"]) == (REVIEWED_TAURI_CLI,) * 3, (
        "review the stock Debian envelope for the new locked Tauri CLI"
    )
    assert reader.AR_NAMES == REVIEWED_AR, "review the reader's stock Debian envelope"
    product = _path_components(config["productName"])
    assert len(product) == 1, "review the Linux Debian product directory"
    # The reviewed Tauri bundler copies these into data/ after stock resources.
    # A custom mapping is allowed only after reviewing this stock evidence contract.
    deb = config["bundle"].get("linux", {}).get("deb", {})
    assert not deb.get("files"), "custom Debian files require layout review"
    resources = config["bundle"]["resources"]
    assert isinstance(resources, dict), "review the Linux resource mapping"
    matches = []
    for source, target in resources.items():
        prefix = tuple(source.removeprefix("./").split("/"))
        if bundle[:len(prefix)] == prefix:
            matches.append(_path_components(target) + bundle[len(prefix):])
    assert len(matches) == 1, "review the single Linux mapping of the staged sidecar"
    relative = matches[0]
    expected_root = ("usr", "lib", *product, *relative)
    assert (reader.ROOT, reader.inventory.RESOURCE_ROOT, reader.inventory.ENTRY) == (
        expected_root, "/".join(relative), entry,
    ), f"Debian reader resource layout drift: tracked source now expects {'/'.join(expected_root)}/{entry}"


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("read_deb_installed_inventory")


def test_debian_reader_matches_tracked_linux_bundle_layout(reader):
    bundle, entry = _sidecar_recipe(SCRIPTS / "build_sidecar.py")
    _check_layout(reader, _linux_config(DESKTOP / "src-tauri"), bundle, entry,
                  _read_json(DESKTOP / "package-lock.json")["packages"])


def test_linux_resource_override_cannot_silently_drift_from_reader(reader, tmp_path):
    (tmp_path / "tauri.conf.json").write_bytes((DESKTOP / "src-tauri" / "tauri.conf.json").read_bytes())
    bundle, entry = _sidecar_recipe(SCRIPTS / "build_sidecar.py")
    patch = {"bundle": {"resources": {bundle[0]: "relocated-sidecar"}}}
    (tmp_path / "tauri.linux.conf.json").write_text(json.dumps(patch), encoding="utf-8")
    with pytest.raises(AssertionError, match="resource layout drift"):
        _check_layout(reader, _linux_config(tmp_path), bundle, entry,
                      _read_json(DESKTOP / "package-lock.json")["packages"])



def test_linux_custom_deb_files_require_stock_layout_review(reader, tmp_path):
    (tmp_path / "tauri.conf.json").write_bytes((DESKTOP / "src-tauri" / "tauri.conf.json").read_bytes())
    bundle, entry = _sidecar_recipe(SCRIPTS / "build_sidecar.py")
    patch = {"bundle": {"linux": {"deb": {"files": {
        "/usr/share/doc/dataforge/packaging-note.txt": "packaging-note.txt",
    }}}}}
    (tmp_path / "tauri.linux.conf.json").write_text(json.dumps(patch), encoding="utf-8")
    with pytest.raises(AssertionError, match="custom Debian files require layout review"):
        _check_layout(reader, _linux_config(tmp_path), bundle, entry,
                      _read_json(DESKTOP / "package-lock.json")["packages"])
