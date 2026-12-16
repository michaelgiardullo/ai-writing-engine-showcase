import pytest

from src.config import Settings
from pydantic import ValidationError


def test_valid_data_root(tmp_path):
    """Verify that an existing directory is accepted."""

    settings = Settings(data_root=tmp_path)

    assert settings.data_root == tmp_path


def test_invalid_data_root(tmp_path):
    """Reject a directory that does not exist."""

    with pytest.raises(ValidationError):
        Settings(data_root=tmp_path / "missing")


def test_collection_path(tmp_path):
    """Return the correct directory for an existing collection."""

    collection = tmp_path / "craft"
    collection.mkdir()

    settings = Settings(data_root=tmp_path)

    assert settings.get_collection_path("craft") == collection


def test_missing_collection(tmp_path):
    """Reject a collection directory that does not exist."""

    settings = Settings(data_root=tmp_path)

    with pytest.raises(NotADirectoryError):
        settings.get_collection_path("missing")


def test_invalid_collection_name(tmp_path):
    """Reject attempts to access paths outside the data root."""

    settings = Settings(data_root=tmp_path)

    with pytest.raises(ValueError):
        settings.get_collection_path("../Downloads")


def test_obsolete_cloud_setting_is_ignored(tmp_path, monkeypatch):
    """Old configuration must not prevent local operation or enable cloud writes."""
    env = tmp_path / ".env"
    env.write_text(f"DATA_ROOT='{tmp_path}'\nSHARED_ROOT='/not-mounted/ai-writing-engine'\n")
    monkeypatch.delenv("DATA_ROOT", raising=False)
    settings = Settings(_env_file=env)
    assert settings.data_root == tmp_path
    assert "shared_root" not in Settings.model_fields
