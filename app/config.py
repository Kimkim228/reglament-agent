"""Настройки приложения. Все значения читаются из переменных окружения или файла .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Минимальный загрузчик .env: строки KEY=VALUE, без подстановок."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name)
    if not value:
        return default
    return value.lower() in {"1", "true", "yes", "on", "да"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name).replace(",", "."))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name))
    except ValueError:
        return default


def _env_list(name: str) -> list[str]:
    return [item.strip().lower() for item in _env(name).replace(";", ",").split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    # --- Языковая модель (любой OpenAI-совместимый API: облако или локальный vLLM/Ollama)
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL"))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL"))
    llm_json_mode: bool = field(default_factory=lambda: _env_bool("LLM_JSON_MODE", True))
    llm_timeout: float = field(default_factory=lambda: _env_float("LLM_TIMEOUT", 40.0))
    # Защита публичного стенда: суточный предел токенов (0 — без предела) и число писем в час
    daily_token_limit: int = field(default_factory=lambda: _env_int("LLM_DAILY_TOKEN_LIMIT", 5_000_000))
    max_tickets_per_hour: int = field(default_factory=lambda: _env_int("MAX_TICKETS_PER_HOUR", 30))
    # Пределы на одного посетителя (по IP), чтобы один человек не выбрал общие пределы за всех (0 — без предела)
    tickets_per_client_hour: int = field(default_factory=lambda: _env_int("TICKETS_PER_CLIENT_HOUR", 10))
    emails_per_client_day: int = field(default_factory=lambda: _env_int("EMAILS_PER_CLIENT_DAY", 5))
    chat_per_client_day: int = field(default_factory=lambda: _env_int("CHAT_PER_CLIENT_DAY", 300))
    llm_extra_body: str = field(default_factory=lambda: _env("LLM_EXTRA_BODY"))
    # Цена официального провайдера модели за 1 млн токенов — для расчёта стоимости запроса
    price_in: float = field(default_factory=lambda: _env_float("LLM_PRICE_IN_PER_1M", 0.0))
    price_out: float = field(default_factory=lambda: _env_float("LLM_PRICE_OUT_PER_1M", 0.0))
    price_currency: str = field(default_factory=lambda: _env("LLM_PRICE_CURRENCY", "USD"))
    usd_rate: float = field(default_factory=lambda: _env_float("USD_RUB_RATE", 0.0))

    # --- Эмбеддинги (локально на CPU). Пусто — работаем только на BM25.
    embed_model: str = field(default_factory=lambda: _env("EMBED_MODEL"))
    # Для EMBED_MODEL вида «api:<модель>»: адрес и ключ API эмбеддингов (по умолчанию — те же, что у языковой модели)
    embed_base_url: str = field(default_factory=lambda: _env("EMBED_BASE_URL") or _env("LLM_BASE_URL"))
    embed_api_key: str = field(default_factory=lambda: _env("EMBED_API_KEY") or _env("LLM_API_KEY"))
    embed_cache_dir: str = field(default_factory=lambda: _env("EMBED_CACHE_DIR", str(ROOT / ".cache" / "models")))

    # --- Данные
    regulations_dir: Path = field(default_factory=lambda: Path(_env("REGULATIONS_DIR", str(ROOT / "data" / "regulations"))))
    var_dir: Path = field(default_factory=lambda: Path(_env("VAR_DIR", str(ROOT / "var"))))
    glossary_path: Path = field(default_factory=lambda: Path(_env("GLOSSARY_PATH", str(ROOT / "data" / "glossary.yaml"))))
    divisions_path: Path = field(default_factory=lambda: Path(_env("DIVISIONS_PATH", str(ROOT / "data" / "divisions.yaml"))))

    # --- Поведение агента
    max_agent_steps: int = field(default_factory=lambda: _env_int("AGENT_MAX_STEPS", 7))
    max_clarifications: int = field(default_factory=lambda: _env_int("AGENT_MAX_CLARIFICATIONS", 3))
    search_top_k: int = field(default_factory=lambda: _env_int("SEARCH_TOP_K", 8))
    verify_with_llm: bool = field(default_factory=lambda: _env_bool("VERIFY_WITH_LLM", True))
    # Дополнительные параметры только для шага проверки смысла: проверке можно дать больше времени на рассуждение
    verify_extra_body: str = field(default_factory=lambda: _env("VERIFY_EXTRA_BODY"))

    # --- Почта
    mail_mode: str = field(default_factory=lambda: _env("MAIL_MODE", "demo").lower())  # smtp | http | demo
    # Отправка через HTTP API почтового сервиса (порт 443) — когда хостер закрыл SMTP-порты
    mail_http_provider: str = field(default_factory=lambda: _env("MAIL_HTTP_PROVIDER", "brevo").lower())  # brevo | unisender
    mail_http_api_key: str = field(default_factory=lambda: _env("MAIL_HTTP_API_KEY"))
    mail_http_url: str = field(default_factory=lambda: _env("MAIL_HTTP_URL"))  # необязательно: свой адрес API
    quality_email: str = field(default_factory=lambda: _env("QUALITY_EMAIL", "quality@example.test"))
    quality_senders: list[str] = field(default_factory=lambda: _env_list("QUALITY_SENDERS"))
    bot_email: str = field(default_factory=lambda: _env("BOT_EMAIL", "reglament-bot@example.test"))
    bot_name: str = field(default_factory=lambda: _env("BOT_NAME", "Помощник по регламентам"))
    smtp_host: str = field(default_factory=lambda: _env("SMTP_HOST"))
    smtp_port: int = field(default_factory=lambda: _env_int("SMTP_PORT", 465))
    smtp_user: str = field(default_factory=lambda: _env("SMTP_USER"))
    smtp_password: str = field(default_factory=lambda: _env("SMTP_PASSWORD"))
    smtp_ssl: bool = field(default_factory=lambda: _env_bool("SMTP_SSL", True))
    imap_host: str = field(default_factory=lambda: _env("IMAP_HOST"))
    imap_port: int = field(default_factory=lambda: _env_int("IMAP_PORT", 993))
    imap_user: str = field(default_factory=lambda: _env("IMAP_USER"))
    imap_password: str = field(default_factory=lambda: _env("IMAP_PASSWORD"))
    imap_folder: str = field(default_factory=lambda: _env("IMAP_FOLDER", "INBOX"))
    imap_poll_seconds: int = field(default_factory=lambda: _env_int("IMAP_POLL_SECONDS", 30))

    # --- Доступ
    admin_password: str = field(default_factory=lambda: _env("ADMIN_PASSWORD"))
    demo_mail_enabled: bool = field(default_factory=lambda: _env_bool("DEMO_MAIL_ENABLED", True))
    chat_rate_per_minute: int = field(default_factory=lambda: _env_int("CHAT_RATE_PER_MINUTE", 20))  # 0 — без ограничения

    @property
    def uploads_dir(self) -> Path:
        return self.var_dir / "uploads"

    @property
    def db_path(self) -> Path:
        return self.var_dir / "app.sqlite3"

    @property
    def allowed_quality_senders(self) -> set[str]:
        senders = set(self.quality_senders)
        if self.quality_email:
            senders.add(self.quality_email.lower())
        return senders

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_model)

    @property
    def imap_configured(self) -> bool:
        return bool(self.imap_host and self.imap_user and self.imap_password)

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_user and self.smtp_password)

    @property
    def http_mail_configured(self) -> bool:
        return bool(self.mail_http_api_key and self.mail_http_provider in ("brevo", "unisender"))

    @property
    def mail_sends(self) -> bool:
        """Письма действительно уходят (а не только записываются для страницы «Демо-почта»)."""
        return (self.mail_mode == "smtp" and self.smtp_configured) or (self.mail_mode == "http" and self.http_mail_configured)


settings = Settings()
