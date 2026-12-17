from pathlib import Path

import pytest

from nyc_live.config import Settings


def test_duckdb_path_follows_data_dir_unless_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NYC_LIVE_DATA_DIR", raising=False)
    monkeypatch.delenv("NYC_LIVE_DUCKDB_PATH", raising=False)
    assert Settings(_env_file=None).duckdb_path == Path("./data/nyc_live.duckdb")  # pyright: ignore[reportCallIssue]

    monkeypatch.setenv("NYC_LIVE_DATA_DIR", "/srv/nyc")
    assert Settings(_env_file=None).duckdb_path == Path("/srv/nyc/nyc_live.duckdb")  # pyright: ignore[reportCallIssue]

    monkeypatch.setenv("NYC_LIVE_DUCKDB_PATH", "/elsewhere/w.duckdb")
    assert Settings(_env_file=None).duckdb_path == Path("/elsewhere/w.duckdb")  # pyright: ignore[reportCallIssue]
