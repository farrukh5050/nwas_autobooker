import os
import smtplib
from email.mime.text import MIMEText
from html import escape
import sys
from pathlib import Path
from dotenv import load_dotenv

# Ensure dotenv works inside PyInstaller .exe
if getattr(sys, "frozen", False):
    # running in a bundle
    base_path = Path(getattr(sys, "_MEIPASS"))  # temporary folder where .env gets extracted
else:
    # running in normal Python
    base_path = Path(__file__).parent

dotenv_path = base_path / ".env"

load_dotenv(dotenv_path)

company = (
    "Scotts NWAS Portal"
    if os.getenv("NWAS_USERNAME") == "Nicola.wilson3"
    else "StreetCars NWAS Portal"
)

EMAIL_PASSWORD = str(os.getenv("EMAIL_PASSWORD"))
CC_RAW = os.getenv("CC", "") 
cc = [email.strip() for email in CC_RAW.split(",") if email.strip()]

def send_mail(query, jrny_id=None):
    subject = "Ghost failed to resolve address"

    body = f"""
    <html>
    <body style="font-family: Arial, sans-serif; font-size: 16px; color: #333333;">
        <p style="font-size: 22px; font-weight: bold; color: #1565c0;">
            {escape(company)}
        </p>
        <p style="font-weight: bold; color: #c62828;">
            Ghost could not resolve the address:
        </p>
        <p>{escape(str(query))}</p>
    """
    if jrny_id:
        body += f"<p><strong>Journey ID:</strong> {escape(str(jrny_id))}</p>"
    body += "</body></html>"
    _deliver(subject, body)


def send_alert(subject, message):
    """Operational alert. Journey ids and reasons only: no patient details."""
    body = (
        '<html><body style="font-family: Arial, sans-serif; font-size: 16px; color: #333333;">'
        f'<p style="font-size: 22px; font-weight: bold; color: #1565c0;">{escape(company)}</p>'
        f'<p style="font-weight: bold; color: #c62828;">{escape(subject)}</p>'
        f"<p>{escape(message)}</p></body></html>"
    )
    _deliver(subject, body)


def _deliver(subject, body):
    smtp_server = "secure.emailsrvr.com"
    smtp_port = 465
    user = "farakh@streetcars.co.uk"
    password = EMAIL_PASSWORD
    to = "farakh@streetcars.co.uk"

    if not all([smtp_server, smtp_port, user, password, to]):
        print("Email not sent: missing email environment variables.")
        return

    msg = MIMEText(body, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    msg["Cc"] = ", ".join(cc)

    try:
        with smtplib.SMTP_SSL(smtp_server, smtp_port) as server:
            server.login(user, password)
            server.sendmail(user, [to] + cc, msg.as_string())
    except Exception as e:
        print(f"Email not sent: {e}")


if __name__ == "__main__":
    send_mail("Test query", "This is a test email please ignore.")
