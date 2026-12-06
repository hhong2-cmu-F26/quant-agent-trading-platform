from pathlib import Path


def default_data_dir() -> Path:
    # In a checkout, state lives in data/ at the repository root. A checkout from
    # before packages/ held every service keeps using its existing apps/data/.
    for parent in Path(__file__).resolve().parents:
        if (parent / "docker-compose.yml").is_file() and (
            parent / "packages" / "api"
        ).is_dir():
            legacy = parent / "apps" / "data"
            return legacy if legacy.is_dir() else parent / "data"
    return Path.cwd() / "data"
