import pytest

from uspto_trademark_radar.lookups import LOOKUP_FILES
from uspto_trademark_radar.publish import (
    publish_bronze,
    stage_lookups,
    write_bronze_card,
)


def test_bronze_card_content(tmp_path):
    card = write_bronze_card(tmp_path)
    text = card.read_text(encoding="utf-8")
    assert "TRTYRAP" in text and "TRTDXFAP" in text
    assert "append-only" in text
    assert "license_name: us-government-work" in text


def test_publish_bronze_requires_token(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="HF_TOKEN"):
        publish_bronze(tmp_path, "user/bronze")


def test_stage_lookups_copies_all_tables(tmp_path):
    dest = stage_lookups(tmp_path)
    assert dest == tmp_path / "lookups"
    for name in (*LOOKUP_FILES, "_sources.json"):
        assert (dest / name).exists(), name


@pytest.fixture
def silver_build(tmp_path):
    import json

    import pyarrow as pa
    import pyarrow.parquet as pq

    from uspto_trademark_radar.schema import TABLES

    profile = tmp_path / "profile"
    profile.mkdir()
    (tmp_path / "build_meta.json").write_text(json.dumps({
        "build_id": "build-test", "annual_cutoff": "2025-12-31",
        "data_current_through": "2026-11-30",
    }))
    (profile / "build_lineage.json").write_text("{}")
    (profile / "row_counts.csv").write_text(
        "table,rows\n" + "".join(
            f"{table},{1 if table in ('case_file', 'owner') else 0}\n"
            for table in TABLES
        )
    )
    for name in ("null_rates.csv", "date_outliers.csv"):
        (profile / name).write_text("")
    for table in ("case_file", "owner"):
        folder = tmp_path / "data" / table
        folder.mkdir(parents=True)
        pq.write_table(pa.table({"serial_no": ["12345678"]}), folder / "data_0.parquet")
    return tmp_path


def test_publish_silver_replaces_only_stale_shards(silver_build, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from huggingface_hub import CommitOperationAdd, CommitOperationDelete

    from uspto_trademark_radar.publish import publish

    stale = {"data/case_file/data_1.parquet", "data/case_file/data_2.parquet"}
    retained = {"data/case_file/data_0.parquet", "data/owner/data_0.parquet",
                "data/case_file/notes.txt", "data/other/data_3.parquet",
                "annual/source.zip", "README-extra.md"}
    api = MagicMock()
    api.repo_info.return_value = SimpleNamespace(sha="old")
    api.list_repo_files.side_effect = [stale | retained, []]
    monkeypatch.setenv("HF_TOKEN", "fake")
    monkeypatch.setattr("uspto_trademark_radar.publish.HfApi", lambda **kw: api)

    def commit(**kwargs):
        assert kwargs["parent_commit"] == "old"
        assert kwargs["revision"] == "main"
        operations = kwargs["operations"]
        adds = {op.path_in_repo for op in operations if isinstance(op, CommitOperationAdd)}
        deletes = {op.path_in_repo for op in operations
                   if isinstance(op, CommitOperationDelete)}
        assert deletes == stale
        assert "data/owner/data_0.parquet" in adds
        assert "README.md" in adds and "profile/row_counts.csv" in adds
        assert not (adds & (retained - {"data/case_file/data_0.parquet",
                                       "data/owner/data_0.parquet"}))
        api.list_repo_files.side_effect = None
        api.list_repo_files.return_value = retained | adds
        return SimpleNamespace(oid="new", commit_url="test")

    api.create_commit.side_effect = commit
    publish(silver_build, "user/silver")
    api.create_commit.assert_called_once()
    assert [c.kwargs["revision"] for c in api.list_repo_files.call_args_list] == [
        "old", "new",
    ]


def test_silver_deletions_idempotent_and_unknown_glob():
    from uspto_trademark_radar.publish import _silver_deletions

    staged = {"data/case_file/data_0.parquet"}
    assert _silver_deletions(staged | {"misc/data_1.parquet"}, staged) == []
    with pytest.raises(ValueError, match="Unrecognized silver shard"):
        _silver_deletions(staged | {"data/case_file/external.parquet"}, staged)


def test_publish_silver_conflict_not_retried(silver_build, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from uspto_trademark_radar.publish import publish

    api = MagicMock()
    api.repo_info.return_value = SimpleNamespace(sha="old")
    api.list_repo_files.return_value = ["data/case_file/data_1.parquet"]
    api.create_commit.side_effect = RuntimeError("parent changed")
    monkeypatch.setenv("HF_TOKEN", "fake")
    monkeypatch.setattr("uspto_trademark_radar.publish.HfApi", lambda **kw: api)
    with pytest.raises(RuntimeError, match="parent changed"):
        publish(silver_build, "user/silver")
    api.create_commit.assert_called_once()
    api.list_repo_files.assert_called_once()


def test_silver_missing_rows_refuses_before_remote(silver_build, monkeypatch):
    from unittest.mock import MagicMock

    from uspto_trademark_radar.publish import publish

    (silver_build / "data" / "owner" / "data_0.parquet").unlink()
    api = MagicMock()
    monkeypatch.setenv("HF_TOKEN", "fake")
    monkeypatch.setattr("uspto_trademark_radar.publish.HfApi", api)
    with pytest.raises(ValueError, match="owner: staged 0 rows != reconciled 1"):
        publish(silver_build, "user/silver")
    api.assert_not_called()


def test_silver_verifies_commit_inventory(silver_build, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from uspto_trademark_radar.publish import publish

    api = MagicMock()
    api.repo_info.return_value = SimpleNamespace(sha="old")
    api.list_repo_files.side_effect = [[], ["data/case_file/data_1.parquet"]]
    api.create_commit.return_value = SimpleNamespace(oid="new", commit_url="test")
    monkeypatch.setenv("HF_TOKEN", "fake")
    monkeypatch.setattr("uspto_trademark_radar.publish.HfApi", lambda **kw: api)
    with pytest.raises(RuntimeError, match="Silver commit inventory mismatch: new"):
        publish(silver_build, "user/silver")
    assert api.list_repo_files.call_args.kwargs["revision"] == "new"
