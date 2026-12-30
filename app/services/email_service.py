"""OTP emails. EMAIL_BACKEND=console prints them in the server terminal."""

import smtplib
import ssl
from email.message import EmailMessage

from app.config.settings import settings
from app.utils.logging_config import get_logger

logger = get_logger("email")


def deliver(to: str, subject: str, body: str) -> None:
    if settings.EMAIL_BACKEND != "smtp":
        logger.warning("DEV EMAIL to=%s subject=%s\n%s", to, subject, body)
        return
    message = EmailMessage()
    message["From"] = settings.SMTP_FROM or settings.SMTP_USERNAME
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    context = ssl.create_default_context()
    use_ssl = settings.SMTP_PORT == 465
    if use_ssl:
        server = smtplib.SMTP_SSL(settings.SMTP_HOST, 465, timeout=10, context=context)
    else:
        server = smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10)
    with server as smtp:
        if not use_ssl:
            smtp.starttls(context=context)
        smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
        smtp.send_message(message)


def send_otp_email(to: str, otp: str, purpose: str) -> None:
    subject = "Verify your email" if purpose == "verify" else "Password recovery code"
    body = f"Your code is {otp}. It expires in {settings.OTP_EXPIRE_MINUTES} minutes."
    try:
        deliver(to, subject, body)
    except (smtplib.SMTPException, OSError):
        logger.exception("Could not send %s email", purpose)
