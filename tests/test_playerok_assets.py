import ssl
from pathlib import Path

import certifi
import pytest

from salesbot.playerok_assets import PlayerokAssetsError, ensure_playerok_ca


def test_missing_bundle_is_restored_from_certifi_and_is_usable(tmp_path):
    target = ensure_playerok_ca(tmp_path)
    assert target.name == "cacert.pem"
    assert target.read_bytes() == Path(certifi.where()).read_bytes()
    assert ssl.create_default_context(cafile=str(target)).cert_store_stats()["x509_ca"] > 0
    assert not list(tmp_path.glob(".cacert-*"))


def test_existing_valid_ca_bundle_is_preserved(tmp_path):
    target = tmp_path / "cacert.pem"
    data = Path(certifi.where()).read_bytes()
    target.write_bytes(data + b"\n# custom bundle marker\n")
    original = target.read_bytes()
    ensure_playerok_ca(tmp_path)
    assert target.read_bytes() == original


def test_invalid_existing_bundle_is_not_silently_replaced(tmp_path):
    target = tmp_path / "cacert.pem"
    target.write_text("invalid custom CA")
    with pytest.raises(PlayerokAssetsError, match="Некорректный CA-файл"):
        ensure_playerok_ca(tmp_path)
    assert target.read_text() == "invalid custom CA"


def test_readonly_package_directs_operator_to_root_installer(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError("read-only package")

    monkeypatch.setattr("salesbot.playerok_assets.tempfile.NamedTemporaryFile", denied)
    with pytest.raises(PlayerokAssetsError, match="установщик от root"):
        ensure_playerok_ca(tmp_path)
    assert not (tmp_path / "cacert.pem").exists()


def test_real_sdk_constructor_missing_file_is_fixed_without_network(tmp_path, monkeypatch):
    from playerokapi import account as sdk

    package = tmp_path / "sdk"
    temporary = tmp_path / "sdk-tmp"
    package.mkdir()
    temporary.mkdir()
    monkeypatch.setattr(sdk, "__file__", str(package / "account.py"))
    monkeypatch.setattr(sdk.tempfile, "gettempdir", lambda: str(temporary))
    # Isolate just the real constructor's certificate copy; never contact Playerok.
    monkeypatch.setattr(sdk.Account, "_refresh_clients", lambda self: None)
    with pytest.raises(FileNotFoundError) as caught:
        sdk.Account(token="test-only-token")
    assert Path(caught.value.filename) == package / "cacert.pem"
    ensure_playerok_ca(package)
    account = sdk.Account(token="test-only-token")
    assert Path(account._cert_path).is_file()
    assert (temporary / "cacert.pem").read_bytes() == Path(certifi.where()).read_bytes()
