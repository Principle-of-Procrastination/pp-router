from dataclasses import dataclass, field
from pathlib import Path
import os

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    database_path: Path = field(default_factory=lambda: ROOT / "data/pprouter.db")
    deepseek_api_key: str = ""
    moonshot_api_key: str = ""
    allowed_origins: tuple[str, ...] = (
        "http://127.0.0.1:5173",
        "http://localhost:5173",
        "http://127.0.0.1:4000",
        "http://localhost:4000",
    )
    timeout_seconds: float = 180
    router_timeout_seconds: float = 5
    max_concurrent: int = 16
    cookie_secure: bool = False
    session_seconds: int = 8 * 3600
    max_body_bytes: int = 20 * 1024 * 1024
    tencent_inference_api_key: str = ""
    # Postgres URL (postgresql://…); when empty the gateway uses the SQLite file above.
    database_url_override: str = ""

    @property
    def is_sqlite(self) -> bool:
        return not self.database_url_override

    @property
    def database_url(self) -> str:
        if self.database_url_override:
            return postgres_url(self.database_url_override, "asyncpg")
        return f"sqlite+aiosqlite:///{self.database_path.resolve()}"

    @property
    def migration_url(self) -> str:
        if self.database_url_override:
            return postgres_url(self.database_url_override, "asyncpg")
        return f"sqlite:///{self.database_path.resolve()}"

    def configured(self, provider: str) -> bool:
        if provider == "deepseek":
            return bool(self.tencent_inference_api_key or self.deepseek_api_key)
        return bool(self.moonshot_api_key)

    @classmethod
    def from_env(cls):
        load_dotenv(ROOT / ".env")
        path = Path(os.getenv("PPROUTER_DATABASE_PATH", "data/pprouter.db"))
        if not path.is_absolute():
            path = ROOT / path
        origins = os.getenv("PPROUTER_ALLOWED_ORIGINS", "")
        settings = cls(
            database_path=path,
            database_url_override=os.getenv("PPROUTER_DATABASE_URL", "").strip(),
            deepseek_api_key=os.getenv("DEEPSEEK_API_KEY", "").strip(),
            tencent_inference_api_key=os.getenv("TENCENT_INFERENCE_API_KEY", "").strip(),
            moonshot_api_key=os.getenv("MOONSHOT_API_KEY", "").strip(),
            allowed_origins=tuple(x.strip().rstrip("/") for x in origins.split(",") if x.strip())
            if origins
            else cls().allowed_origins,
            timeout_seconds=float(os.getenv("PPROUTER_TIMEOUT_SECONDS", "180")),
            router_timeout_seconds=float(os.getenv("PPROUTER_ROUTER_TIMEOUT_SECONDS", "5")),
            max_concurrent=int(os.getenv("PPROUTER_MAX_CONCURRENT", "16")),
            cookie_secure=os.getenv("PPROUTER_COOKIE_SECURE", "false").lower() == "true",
        )
        if "*" in settings.allowed_origins:
            raise ValueError("Use explicit allowed origins")
        if settings.timeout_seconds <= 0 or settings.router_timeout_seconds <= 0:
            raise ValueError("Timeouts must be positive")
        if settings.max_concurrent < 1:
            raise ValueError("Concurrency must be positive")
        if settings.database_url_override:
            postgres_url(settings.database_url_override, "asyncpg")
        return settings


def postgres_url(url: str, driver: str) -> str:
    scheme, sep, rest = url.partition("://")
    if not sep or scheme.split("+")[0] not in ("postgres", "postgresql"):
        raise ValueError("PPROUTER_DATABASE_URL must be a postgresql:// URL")
    return f"postgresql+{driver}://{rest}"
