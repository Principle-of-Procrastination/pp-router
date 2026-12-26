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
    gemini_api_key: str = field(default="", repr=False)
    gemini_demo_safety: str = ""
    # Postgres URL (postgresql://…); when empty the gateway uses the SQLite file above.
    database_url_override: str = ""
    # Redis URL for limits shared across gateway processes; empty keeps them in memory.
    redis_url: str = ""
    # Singapore inference gateway over CCN; empty means no sg provider.
    sg_api_base: str = ""
    sg_client_cert: str = ""
    sg_client_key: str = ""
    sg_ca: str = ""
    sg_max_queue: int = 32
    sg_health_seconds: float = 5
    # Content safety: "off" (default) or "required" (every request checked; see safety.py).
    safety: str = "off"
    keywords_path: str = ""
    tms_secret_id: str = ""
    tms_secret_key: str = ""
    tms_region: str = "ap-guangzhou"
    tms_endpoint: str = "https://tms.tencentcloudapi.com"
    tms_block_on: tuple[str, ...] = ("Block",)
    safety_on_outage: str = "block"
    # Images can't be screened by text moderation: refuse them unless explicitly allowed.
    safety_images: str = "refuse"
    strikes_in_row: int = 3
    strikes_per_day: int = 10
    suspension_seconds: int = 24 * 3600

    @property
    def is_sqlite(self) -> bool:
        return not self.database_url_override

    @property
    def shared_limits(self) -> bool:
        return bool(self.redis_url)

    @property
    def multi_process(self) -> bool:
        # More than one gateway may run only when both storage and limits are shared.
        return self.shared_limits and not self.is_sqlite

    @property
    def max_request_seconds(self) -> float:
        # Classifier call plus two completion attempts, with a margin for bookkeeping.
        return self.router_timeout_seconds + 2 * self.timeout_seconds + 60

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
        if provider == "gemini":
            return bool(self.gemini_api_key)
        if provider == "sg":
            return bool(self.sg_api_base)
        return provider == "kimi" and bool(self.moonshot_api_key)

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
            redis_url=os.getenv("PPROUTER_REDIS_URL", "").strip(),
            sg_api_base=os.getenv("PP_SG_API_BASE", "").strip(),
            sg_client_cert=os.getenv("PP_SG_CLIENT_CERT", "").strip(),
            sg_client_key=os.getenv("PP_SG_CLIENT_KEY", "").strip(),
            sg_ca=os.getenv("PP_SG_CA", "").strip(),
            sg_max_queue=int(os.getenv("PP_SG_MAX_QUEUE", "32")),
            sg_health_seconds=float(os.getenv("PP_SG_HEALTH_SECONDS", "5")),
            safety=os.getenv("PP_SAFETY", "off").strip().lower(),
            keywords_path=os.getenv("PP_KEYWORDS_PATH", "").strip(),
            tms_secret_id=os.getenv("PP_TMS_SECRET_ID", "").strip(),
            tms_secret_key=os.getenv("PP_TMS_SECRET_KEY", "").strip(),
            tms_region=os.getenv("PP_TMS_REGION", "ap-guangzhou").strip(),
            tms_endpoint=os.getenv("PP_TMS_ENDPOINT", "https://tms.tencentcloudapi.com").strip(),
            tms_block_on=tuple(
                x.strip() for x in os.getenv("PP_TMS_BLOCK_ON", "Block").split(",") if x.strip()
            ),
            safety_on_outage=os.getenv("PP_SAFETY_ON_OUTAGE", "block").strip().lower(),
            safety_images=os.getenv("PP_SAFETY_IMAGES", "refuse").strip().lower(),
            strikes_in_row=int(os.getenv("PP_STRIKES_IN_ROW", "3")),
            strikes_per_day=int(os.getenv("PP_STRIKES_PER_DAY", "10")),
            suspension_seconds=int(os.getenv("PP_SUSPENSION_SECONDS", str(24 * 3600))),
            deepseek_api_key=os.getenv("DEEPSEEK_API_KEY", "").strip(),
            tencent_inference_api_key=os.getenv("TENCENT_INFERENCE_API_KEY", "").strip(),
            moonshot_api_key=os.getenv("MOONSHOT_API_KEY", "").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_demo_safety=os.getenv("PP_GEMINI_DEMO_SAFETY", "").strip(),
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
        if settings.redis_url and not settings.redis_url.startswith(("redis://", "rediss://")):
            raise ValueError("PPROUTER_REDIS_URL must be a redis:// or rediss:// URL")
        settings.check_sg()
        settings.check_safety()
        if settings.sg_api_base and settings.safety != "required":
            raise ValueError("PP_SG_API_BASE needs PP_SAFETY=required: no foreign model unfiltered")
        settings.check_gemini()
        return settings

    def check_gemini(self):
        if not self.gemini_demo_safety:
            if self.gemini_api_key and self.safety != "required":
                raise ValueError("GEMINI_API_KEY needs PP_SAFETY=required")
            return
        if self.gemini_demo_safety != "local_google":
            raise ValueError("PP_GEMINI_DEMO_SAFETY must be empty or local_google")
        if not self.gemini_api_key or self.safety != "off" or self.sg_api_base:
            raise ValueError("Gemini demo needs GEMINI_API_KEY, PP_SAFETY=off and no SG gateway")
        if not self.keywords_path or not Path(self.keywords_path).is_file():
            raise ValueError("Gemini demo needs a readable PP_KEYWORDS_PATH")

    def check_safety(self):
        if self.safety not in ("off", "required"):
            raise ValueError("PP_SAFETY must be off or required")
        if self.safety_on_outage not in ("block", "allow"):
            raise ValueError("PP_SAFETY_ON_OUTAGE must be block or allow")
        if self.safety_images not in ("refuse", "allow"):
            raise ValueError("PP_SAFETY_IMAGES must be refuse or allow")
        if not set(self.tms_block_on) <= {"Block", "Review"} or not self.tms_block_on:
            raise ValueError("PP_TMS_BLOCK_ON lists Block and/or Review")
        if self.safety != "required":
            return
        if not self.keywords_path or not Path(self.keywords_path).is_file():
            raise ValueError("PP_SAFETY=required needs a readable PP_KEYWORDS_PATH")
        if not (self.tms_secret_id and self.tms_secret_key):
            raise ValueError("PP_SAFETY=required needs PP_TMS_SECRET_ID and PP_TMS_SECRET_KEY")
        if not self.tms_endpoint.startswith("https://"):
            raise ValueError("PP_TMS_ENDPOINT must be https://")

    def check_sg(self):
        if not self.sg_api_base:
            return
        if not self.sg_api_base.startswith("https://"):
            raise ValueError("PP_SG_API_BASE must be an https:// URL")
        files = {
            "PP_SG_CLIENT_CERT": self.sg_client_cert,
            "PP_SG_CLIENT_KEY": self.sg_client_key,
            "PP_SG_CA": self.sg_ca,
        }
        missing = [name for name, path in files.items() if not path or not Path(path).is_file()]
        if missing:
            raise ValueError("Singapore mTLS needs readable files: " + ", ".join(missing))
        if self.sg_max_queue < 0 or self.sg_health_seconds <= 0:
            raise ValueError("PP_SG_MAX_QUEUE must be >= 0 and PP_SG_HEALTH_SECONDS > 0")


def postgres_url(url: str, driver: str) -> str:
    scheme, sep, rest = url.partition("://")
    if not sep or scheme.split("+")[0] not in ("postgres", "postgresql"):
        raise ValueError("PPROUTER_DATABASE_URL must be a postgresql:// URL")
    return f"postgresql+{driver}://{rest}"
