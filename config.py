import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
SECRETS_DIR = BASE_DIR / "secrets"

for _env_path in (SECRETS_DIR / ".env", BASE_DIR / ".env"):
    if _env_path.exists():
        load_dotenv(dotenv_path=_env_path)
        break


def get_env(name: str, required: bool = True, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None or value == "":
        if required:
            raise ValueError(f"Brak zmiennej {name} w pliku secrets/.env (lub .env)")
        return default
    return value


CALLER_NAME = get_env("CALLER_NAME", required=False, default="Alex Novak") or "Alex Novak"
COMPANY_NAME = get_env("COMPANY_NAME", required=False, default="LogiFlow Automation") or "LogiFlow Automation"