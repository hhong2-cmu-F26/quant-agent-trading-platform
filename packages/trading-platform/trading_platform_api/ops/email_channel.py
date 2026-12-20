"""Outbound SMTP over TLS. Only the polling worker needs credentials."""

import os
import smtplib
import ssl
from email.headerregistry import Address
from email.message import EmailMessage
from urllib.parse import urlsplit


def dashboard_origin(value: str) -> str:
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or any(c.isspace() or c == chr(92) for c in value)
    ):
        raise ValueError(
            "Set an HTTPS dashboard origin without credentials, path, query or fragment"
        )
    # Rebuild rather than echoing arbitrary input into a notification.
    host = url.hostname.encode("idna").decode("ascii")
    if not all(c.isalnum() or c in ".-" for c in host):
        raise ValueError("Invalid dashboard hostname")
    return f"https://{host}" + (f":{url.port}" if url.port else "")


class EmailChannel:
    def __init__(self):
        self.host = os.environ["TRADING_PLATFORM_SMTP_HOST"]
        self.port = int(os.getenv("TRADING_PLATFORM_SMTP_PORT", "465"))
        self.username = os.environ["TRADING_PLATFORM_SMTP_USER"]
        self.password = os.environ["TRADING_PLATFORM_SMTP_PASSWORD"]
        self.sender = Address(addr_spec=os.environ["TRADING_PLATFORM_EMAIL_FROM"])
        self.recipient = Address(addr_spec=os.environ["TRADING_PLATFORM_EMAIL_TO"])
        if not all(
            (
                self.host,
                self.username,
                self.password,
                self.sender.domain,
                self.recipient.domain,
            )
        ):
            raise ValueError("Incomplete notification settings")

    def send(self, text: str) -> None:
        message = EmailMessage()
        message["Subject"] = "Trading platform update"
        message["From"] = self.sender
        message["To"] = self.recipient
        message.set_content(text)
        with smtplib.SMTP_SSL(
            self.host, self.port, context=ssl.create_default_context(), timeout=10
        ) as smtp:
            smtp.login(self.username, self.password)
            smtp.send_message(message)
