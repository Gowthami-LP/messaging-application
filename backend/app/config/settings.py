from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str
    APP_ENV: str = "development"
    DEBUG: bool = True
    MONGODB_URL: str
    DATABASE_NAME: str
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 30
    UPLOAD_DIR: str = "uploads"
    MAX_FILE_SIZE_MB: int = 10
    THREAD_POOL_WORKERS: int = 4
    PROCESS_POOL_WORKERS: int = 2
    DISAPPEARING_CLEANUP_INTERVAL_SECONDS: int = 15
    LOG_LEVEL: str = "INFO"
    LOG_FILE: str = "logs/app.log"

    # Login security
    OTP_PEPPER: str
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    OTP_EXPIRE_MINUTES: int = 10
    OTP_MAX_ATTEMPTS: int = 5
    OTP_RESEND_COOLDOWN_SECONDS: int = 60
    OTP_MAX_PER_HOUR: int = 5
    SECURITY_ANSWER_MAX_ATTEMPTS: int = 5
    RATE_LIMIT_ENABLED: bool = True

    # WebAuthn passkeys
    PASSKEY_RP_ID: str = "localhost"
    PASSKEY_RP_NAME: str = "PulseChat"
    PASSKEY_ORIGIN: str = "http://localhost:8000"

    # Email: "console" prints the code, "smtp" sends it
    EMAIL_BACKEND: str = "console"
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
    )


settings = Settings()
