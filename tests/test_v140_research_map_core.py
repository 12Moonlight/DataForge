from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest

from dataforge_workbench.research_map import (
    InputFileRef,
    ResearchMapStore,
    RevisionConflictError,
    load_research_map,
    m2n2_example,
    no_code_example,
    save_research_map,
    simulate_m2n2,
    validate_research_map,
)


@pytest.mark.parametrize("example", [m2n2_example, no_code_example])
def test_round_trip(example, tmp_path):
    original = example()
    original.sources[0].notes += "\nBằng chứng ①  "
    save_research_map(original, "map.json", tmp_path)
    actual = load_research_map("map.json", tmp_path)
    assert actual == original
    assert actual.schema_version == "1.0"
    assert actual.sources[0].section == "3.3"
    assert actual.sources[0].equation == "Eq. 4"
    if example is no_code_example:
        assert not actual.has_code and not actual.executable
        assert all(not n.executable and not n.parameters for n in actual.nodes)
        assert len(actual.sources) == 2
    else:
        assert actual.has_code and actual.executable and actual.nodes[0].executable
        assert actual.sources[0].code_ref
        assert actual.nodes[0].parameters["rules"] == [
            "highest_score",
            "complementarity",
            "uniform",
        ]


@pytest.mark.parametrize("key", ["id", "title", "schema_version", "nodes", "sources"])
def test_missing(key):
    data = m2n2_example().to_dict()
    del data[key]
    with pytest.raises(ValueError, match=key):
        validate_research_map(data)


@pytest.mark.parametrize("key", ["nodes", "sources"])
def test_duplicates_and_missing_ids(key):
    data = m2n2_example().to_dict()
    data[key].append(data[key][0])
    with pytest.raises(ValueError, match="Duplicate"):
        validate_research_map(data)
    del data[key][0]["id"]
    with pytest.raises(ValueError, match="id"):
        validate_research_map(data)


@pytest.mark.parametrize(
    "first,second",
    [
        ("parent_id", "parent_id"),
        ("depends_on", "depends_on"),
        ("parent_id", "depends_on"),
    ],
)
def test_cycles(first, second):
    data = no_code_example().to_dict()
    data["nodes"] = [
        {"id": "a", "title": "A", first: "b" if first == "parent_id" else ["b"]},
        {"id": "b", "title": "B", second: "a" if second == "parent_id" else ["a"]},
    ]
    with pytest.raises(ValueError, match="cycle"):
        validate_research_map(data)


def test_invalid_version_and_references():
    data = m2n2_example().to_dict()
    with pytest.raises(ValueError, match="schema_version"):
        validate_research_map(dict(data, schema_version="2.0"))
    for patch in (
        {"sources": ["missing"]},
        {"depends_on": ["missing"]},
        {"parent_id": "missing"},
    ):
        with pytest.raises(ValueError, match="Unknown"):
            validate_research_map(dict(data, nodes=[dict(data["nodes"][0], **patch)]))


@pytest.mark.parametrize("kind", ["parent", "absolute", "symlink", "windows"])
def test_escape(tmp_path, kind):
    root = tmp_path / "ws"
    root.mkdir()
    path = {
        "parent": "../out",
        "absolute": str(tmp_path / "out"),
        "symlink": "link/out",
        "windows": r"..\out",
    }[kind]
    if kind == "symlink":
        (root / "link").symlink_to(tmp_path, target_is_directory=True)
    example = m2n2_example()
    example.input_files = [InputFileRef(path, sha256(b"").hexdigest(), "data")]
    with pytest.raises(ValueError, match="workspace"):
        validate_research_map(example, root)
    with pytest.raises(ValueError, match="workspace"):
        save_research_map(no_code_example(), path, root)
    with pytest.raises(ValueError, match="workspace"):
        load_research_map(path, root)
    assert not (tmp_path / "out").exists()


def test_cpu(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    best = simulate_m2n2("highest_score")
    assert best["selected_candidate"] == "B"
    assert best["scores"]["B"] > max(best["scores"][c] for c in "CD")
    comp = simulate_m2n2("complementarity")
    assert comp["probabilities"]["C"] == 2 / 3
    assert comp["complementarity_counts"] == {"B": 1, "C": 2, "D": 0}
    uniform = simulate_m2n2("uniform")
    assert uniform["probabilities"] == dict.fromkeys("BCD", 1 / 3)
    for result in (best, comp, uniform):
        assert sum(result["probabilities"].values()) == 1
        assert result["edge_case"] is None and result["creates_model_files"] is False
        assert len(result["per_question"]) == 8
        for i, q in enumerate(result["per_question"], 1):
            assert q["question"] == f"Q{i}" and q["explanation"]
            assert all(isinstance(q[c], bool) for c in "ABCD")
    assert comp["per_question"][6]["contributors"] == ["C"]
    assert not list(tmp_path.iterdir())


def test_sim_edges():
    tied = {"C": [0] * 8, "B": [0] * 8}
    high = simulate_m2n2("highest_score", tied)
    assert high["edge_case"] == "tie" and high["selected_candidate"] == "B"
    assert high["tied_candidates"] == ["B", "C"]
    zero = simulate_m2n2("complementarity", tied)
    assert zero["edge_case"] == "zero_complementarity_weight"
    assert zero["probabilities"] is zero["selected_candidate"] is None
    assert zero["explanation"]
    for invalid in (None, {}, {"B": [1]}):
        with pytest.raises(ValueError):
            simulate_m2n2(candidates=invalid)
    with pytest.raises(ValueError):
        simulate_m2n2("unknown")


def test_siblings_and_history(tmp_path):
    store = ResearchMapStore(tmp_path)
    example = m2n2_example()
    project = store.create_project(example)
    with pytest.raises(ValueError):
        store.create_project(example)
    for branch in ("uniform", "highest_score"):
        project = store.create_branch(
            example.id, "main", branch, branch, {"rule": branch}, project["revision"]
        )
    reopened = ResearchMapStore(tmp_path)
    assert reopened.load_project(example.id) == project
    assert project["map"] == example.to_dict()
    assert project["branches"]["main"]["parameters"]["rule"] == "complementarity"
    for key in ("uniform", "highest_score"):
        branch = project["branches"][key]
        assert branch["parent_branch_id"] == "main"
        assert branch["parameters"] == example.nodes[0].parameters | {"rule": key}
    assert store.diff_branches(example.id, "uniform", "highest_score") == {
        "rule": {"before": "uniform", "after": "highest_score"}
    }
    with pytest.raises(ValueError):
        store.create_branch(example.id, "main", "uniform", "replace", {})
    with pytest.raises(ValueError):
        store.create_branch(example.id, "missing", "other", "orphan", {})
    assert reopened.load_project(example.id) == project


def test_input_provenance(tmp_path):
    source = tmp_path / "data"
    source.write_bytes(b"before")
    example = m2n2_example()
    example.input_files = [
        InputFileRef("data", sha256(b"before").hexdigest(), "questions")
    ]
    store = ResearchMapStore(tmp_path)
    store.create_project(example)
    store.record_run(example.id, "main", {"id": "first", "result": simulate_m2n2()})
    initial = store.record_run(example.id, "main", {"id": "other", "input_files": []})
    assert store.check_staleness(example.id, tmp_path) == initial
    source.write_bytes(b"after")
    changed = store.check_staleness(example.id, tmp_path)
    assert changed["revision"] == initial["revision"] + 1
    old, other = changed["runs"]
    assert old["stale"] and "SHA-256" in old["stale_reason"]
    assert old["input_files"] == example.to_dict()["input_files"]
    assert old["parameters"] == example.nodes[0].parameters
    assert old["result"] == simulate_m2n2()
    assert not other["stale"]
    assert ResearchMapStore(tmp_path).load_project(example.id) == changed
    assert store.check_staleness(example.id) == changed


def test_concurrent_updates(tmp_path):
    store = ResearchMapStore(tmp_path)
    rev = store.create_project(m2n2_example())["revision"]

    def write(key):
        try:
            ResearchMapStore(tmp_path).create_branch("m2n2", "main", key, key, {}, rev)
            return True
        except RevisionConflictError:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(write, ["one", "two"])) == 1
        list(
            pool.map(
                lambda i: ResearchMapStore(tmp_path).record_run(
                    "m2n2", "main", {"id": str(i)}
                ),
                range(6),
            )
        )
    with pytest.raises(RevisionConflictError):
        store.record_run("m2n2", "main", {}, rev)
    after = store.load_project("m2n2")
    assert len(after["branches"]) == 2 and after["revision"] == rev + 7
    assert {r["id"] for r in after["runs"]} == set("012345")


def test_store_guards(tmp_path):
    store = ResearchMapStore(tmp_path)
    with pytest.raises(ValueError):
        store.load_project("../out")
    project = store.create_project(m2n2_example())
    with pytest.raises(ValueError):
        store.record_run(
            "m2n2",
            "main",
            {"input_files": [{"path": "../out", "role": "data", "sha256": "0" * 64}]},
        )
    assert store.load_project("m2n2") == project
    (tmp_path / "research_map" / "m2n2.json").write_text(
        '{"id":"m2n2","store_version":"2.0"}'
    )
    with pytest.raises(ValueError, match="version"):
        store.load_project("m2n2")


def test_invalid_citation_path_and_flags(tmp_path):
    example = m2n2_example()
    example.sources[0].code_ref = "../other.py::run"
    with pytest.raises(ValueError, match="workspace"):
        validate_research_map(example, tmp_path)
    paper = no_code_example()
    paper.nodes[0].executable = True
    with pytest.raises(ValueError, match="executable"):
        validate_research_map(paper)


@pytest.mark.parametrize("field", ["path", "role", "sha256"])
def test_input_required(field):
    data = m2n2_example().to_dict()
    ref = {"path": "data", "role": "input", "sha256": "0" * 64}
    del ref[field]
    with pytest.raises(ValueError, match=field):
        validate_research_map(dict(data, input_files=[ref]))


def test_failed_write_preserves_history(tmp_path, monkeypatch):
    store = ResearchMapStore(tmp_path)
    before = store.create_project(m2n2_example())

    def fail(*args):
        raise OSError("disk unavailable")

    monkeypatch.setattr(
        "dataforge_workbench.research_map.store.atomic_write_text", fail
    )
    with pytest.raises(OSError):
        store.record_run("m2n2", "main", {})
    assert store.load_project("m2n2") == before
