import re
import secrets
import tomllib
from pathlib import Path

from src.api.asgi import app as control_plane_app
from src.execution.circuit_breaker import CircuitBreaker
from src.security import CredentialVault, LocalEnvKeyProvider
from src.storage import InMemoryAuditStorage
from src.version import APP_VERSION, get_app_version
from src.web import create_local_web_app

_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+|-[0-9A-Za-z.-]+)?$")


def test_app_version_matches_pyproject_and_fastapi_apps() -> None:
    pyproject_data = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    expected_version = str(pyproject_data["project"]["version"])

    assert _VERSION_RE.match(APP_VERSION) is not None
    assert get_app_version() == expected_version
    assert control_plane_app.version == APP_VERSION

    storage = InMemoryAuditStorage()
    kms = LocalEnvKeyProvider({"k1": secrets.token_bytes(32)}, active_key_version="k1")
    local_app = create_local_web_app(
        vault=CredentialVault(kms),
        circuit_breaker=CircuitBreaker(),
        storage=storage,
    )
    assert local_app.version == APP_VERSION