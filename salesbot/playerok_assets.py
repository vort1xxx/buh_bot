"""Supply the CA bundle omitted from the pinned PlayerokAPI wheel."""

import ssl
import tempfile
from pathlib import Path

import certifi


class PlayerokAssetsError(RuntimeError):
    pass


def ensure_playerok_ca(package_directory=None):
    if package_directory is None:
        import playerokapi

        package_directory = Path(playerokapi.__file__).parent
    target = Path(package_directory) / "cacert.pem"
    # Keep a valid bundle already supplied by the operator or an upstream release.
    if target.is_file() and target.stat().st_size:
        try:
            ssl.create_default_context(cafile=str(target))
        except (OSError, ssl.SSLError):
            raise PlayerokAssetsError(
                f"Некорректный CA-файл PlayerokAPI: {target}. Проверьте установку пакета."
            ) from None
        return target
    temporary = None
    try:
        content = Path(certifi.where()).read_bytes()
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".cacert-", suffix=".pem", delete=False
        ) as output:
            temporary = Path(output.name)
            output.write(content)
        ssl.create_default_context(cafile=str(temporary))
        # The installer runs as root; the service user must be able to read this public CA data.
        temporary.chmod(0o644)
        temporary.replace(target)
        return target
    except (OSError, ssl.SSLError):
        raise PlayerokAssetsError(
            f"Не удалось подготовить {target} из certifi. Повторите установщик от root; "
            "он создаёт CA-файл до запуска сервиса."
        ) from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
