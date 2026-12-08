"""SMTP delivery for the existing redacted alert payload."""
from email.message import EmailMessage
from email.utils import parseaddr
import smtplib
import ssl

from . import config


def settings():
    host = config.env("ALERT_SMTP_HOST")
    mode = config.env("ALERT_SMTP_TLS", "starttls")
    sender = config.env("ALERT_SMTP_FROM")
    recipients = [item.strip() for item in config.env("ALERT_SMTP_TO").split(",") if item.strip()]
    username, password = config.env("ALERT_SMTP_USERNAME"), config.env("ALERT_SMTP_PASSWORD")
    try:
        port = int(config.env("ALERT_SMTP_PORT", "465" if mode == "implicit" else "587"))
        if (not host or any(char.isspace() for char in host) or not 1 <= port <= 65535
                or mode not in {"starttls", "implicit"} or not 1 <= len(recipients) <= 10
                or bool(username) != bool(password)
                or any("\n" in address or "\r" in address or parseaddr(address)[1] != address or "@" not in address
                       for address in [sender, *recipients])):
            return None
    except ValueError:
        return None
    return host, port, mode, sender, recipients, username, password


def send(text):
    configured = settings()
    if not configured:
        return "not_configured", ""
    host, port, mode, sender, recipients, username, password = configured
    message = EmailMessage()
    message["Subject"] = "Complaint Agent 治理告警"
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content(text)
    tls = ssl.create_default_context()
    try:
        connection = (smtplib.SMTP_SSL(host, port, timeout=8, context=tls)
                      if mode == "implicit" else smtplib.SMTP(host, port, timeout=8))
        with connection as smtp:
            if mode == "starttls":
                smtp.ehlo()
                smtp.starttls(context=tls)
                smtp.ehlo()
            if username:
                smtp.login(username, password)
            refused = smtp.send_message(message)
            return "sent", f"{len(refused)} 个收件地址被拒绝" if refused else ""
    except (smtplib.SMTPException, OSError) as error:
        return "failed", type(error).__name__
