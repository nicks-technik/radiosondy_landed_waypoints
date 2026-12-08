#!/usr/bin/env python3
"""radiosondy.info update watcher.

Watches the radiosondes that radiosondy.info's tracker (tracker@radiosondy.info)
announces by email and mails an update to radiosonde@hornick.de whenever
something changed: a sonde is announced for the first time, or a row appears in
a sonde's "Status Changes" table on its archive page. Runs silently when there
is nothing new.

Read-only w.r.t. the mailbox: the inbox is only searched, never modified.
State (already announced mails, already reported table rows) lives outside the
git checkout, in ~/.hermes/logs/radiosondy_status_state.json.

Usage:
    python check_status_changes.py [--dry-run] [--quiet]
"""

from __future__ import annotations

import argparse
import email
import imaplib
import io
import json
import logging
import os
import re
import smtplib
import sys
import time
import zipfile
from datetime import datetime
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import requests
from bs4 import BeautifulSoup

# --- Configuration -----------------------------------------------------------
GMAIL_ADDRESS = os.environ.get("RADIOSONDY_GMAIL_ADDRESS", "nick2faktor@gmail.com")
APP_PASSWORD_FILE = Path(
    os.environ.get("RADIOSONDY_APP_PASSWORD_FILE", "/home/hermes/.hermes/secrets/gmail_app_password")
)
RECIPIENT = os.environ.get("RADIOSONDY_NOTIFY_ADDRESS", "radiosonde@hornick.de")
TRACKER_SENDER = "tracker@radiosondy.info"
SONDE_PAGE_URL = "https://radiosondy.info/sonde_archive.php?sondenumber={sonde}"
PREDICT_KML_URL = "https://radiosondy.info/local_storage/PREDICT/{sonde}_predict.kml"
STATUS_TABLE_ID = "Table6"
STATE_FILE = Path(
    os.environ.get("RADIOSONDY_STATE_FILE", "/home/hermes/.hermes/logs/radiosondy_status_state.json")
)
ENV_FILE = Path("/home/hermes/.hermes/.env")
GPX_DIR = Path(os.environ.get("RADIOSONDY_GPX_DIR", "gpx"))

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}
REQUEST_TIMEOUT_S = 30
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

logger = logging.getLogger("radiosondy-status")

SONDE_TOKEN_RE = re.compile(r"\b[A-Z]{1,3}[0-9][A-Z0-9]{4,9}\b")
NEAREST_CITY_RE = re.compile(r"(?:Nearest City|Nächste Stadt)\s*:\s*([^<\"\[\]]+)", re.IGNORECASE)
LANDING_TIME_RE = re.compile(
    r"Balloon landing at [^<]*?at\s+(\d{4}-\d{2}-\d{2}T[\d:.]+Z)", re.IGNORECASE
)
# "Entfernung von Deinem QTH 4.05 km · 51° NE" in the tracker mail.
TRACKER_QTH_RE = re.compile(
    r"Entfernung von Deinem QTH[^0-9]{0,20}([0-9]+(?:[.,][0-9]+)?)\s*km"
    r"(?:\s*·\s*([0-9]+)°\s*([A-Z]{1,2}))?",
    re.IGNORECASE,
)
# "Liebe(r) Nick Horn (nicklmhf)" - the radiosondy.info account the mail went to.
TRACKER_RECEIVER_RE = re.compile(
    r"Liebe\(r\)\s+[^(]{0,80}\(([A-Za-z0-9_.\-]+)\)", re.IGNORECASE
)


# --- Helpers -----------------------------------------------------------------
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            logger.warning("State file unreadable, starting fresh: %s", STATE_FILE)
    return {"sondes": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


def read_app_password() -> str:
    return APP_PASSWORD_FILE.read_text(encoding="utf-8").strip()


def norm(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


# ---Mailbox: find announced sondes ------------------------------------------
def tracker_body_text(message: email.message.Message) -> str:
    """Readable text of a tracker mail (HTML part preferred)."""
    body = message.get_body(preferencelist=("html", "plain"))
    if body is None:
        return ""
    content = body.get_content()
    if body.get_content_type() == "text/html":
        content = BeautifulSoup(content, "html.parser").get_text(" ")
    return norm(content)


def parse_tracker_distance(text: str) -> str | None:
    """'Entfernung von Deinem QTH 4.05 km · 51° NE' -> '4.05 km · 51° NE'."""
    match = TRACKER_QTH_RE.search(text)
    if not match:
        return None
    value = match.group(1).replace(",", ".")
    if match.group(2) and match.group(3):
        return f"{value} km · {match.group(2)}° {match.group(3)}"
    return f"{value} km"


def parse_tracker_receiver(text: str) -> str | None:
    """'Liebe(r) Nick Horn (nicklmhf)' -> 'nicklmhf'."""
    match = TRACKER_RECEIVER_RE.search(text)
    return match.group(1) if match else None


def find_announced_mails(password: str) -> list[dict]:
    """Every tracker mail in the inbox: sonde, message_id and the mail's details."""
    found: dict[str, dict] = {}
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=30) as imap:
            imap.login(GMAIL_ADDRESS, password)
            imap.select("INBOX")
            typ, data = imap.search(None, "FROM", TRACKER_SENDER)
            if typ != "OK" or not data or not data[0]:
                return []
            for msg_id in data[0].split():
                typ, msg_data = imap.fetch(msg_id, "(BODY.PEEK[])")
                if typ != "OK" or not msg_data:
                    continue
                part = msg_data[0]
                raw = part[1] if isinstance(part, tuple) and len(part) > 1 else b""
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                message = email.message_from_bytes(raw, policy=policy.default)
                subject = str(message["Subject"] or "")
                message_id = str(message["Message-ID"] or "").strip("<>")
                sonde = sonde_from_subject(subject)
                if not sonde or not message_id:
                    continue
                text = tracker_body_text(message)
                found[message_id] = {
                    "sonde": sonde,
                    "message_id": message_id,
                    "distance": parse_tracker_distance(text),
                    "receiver": parse_tracker_receiver(text),
                }
    except (imaplib.IMAP4.error, OSError) as exc:
        logger.error("Mailbox search failed: %s", exc)
        raise
    return list(found.values())


def watched_sondes(password: str, state: dict) -> dict[str, dict]:
    """Tracker mail details for every sonde we watch, keyed by sonde number.

    The watched set is exactly the tracker mails in the inbox: a sonde whose mail
    has been deleted disappears from the list again. If two receivers got a mail
    for the same sonde, it is listed once with both receivers.
    """
    announced: dict[str, dict] = {}
    for record in find_announced_mails(password):
        entry = announced.setdefault(record["sonde"], {"distance": None, "receivers": []})
        if record["distance"]:
            entry["distance"] = record["distance"]
        if record["receiver"] and record["receiver"] not in entry["receivers"]:
            entry["receivers"].append(record["receiver"])

    state["sondes"] = {
        sonde: entry for sonde, entry in state["sondes"].items() if sonde in announced
    }
    for sonde in announced:
        state["sondes"].setdefault(sonde, {"rows": []})
    return announced


def sonde_from_subject(subject: str) -> str | None:
    """'[INFO] Idar-Oberstein (DE) D23029639 2026-11-17' -> 'D23029639'."""
    tokens = subject.split()
    for index, token in enumerate(tokens):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", token) and index > 0:
            candidate = tokens[index - 1]
            if SONDE_TOKEN_RE.fullmatch(candidate):
                return candidate
    match = SONDE_TOKEN_RE.search(subject)
    return match.group(0) if match else None


# --- Website: parse the Status Changes table ---------------------------------
def parse_status_rows(html: str) -> list[list[str]]:
    """Parse the 'Status Changes' table (Table6) of a sonde archive page."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", id=STATUS_TABLE_ID)
    if table is None:
        logger.warning("status table #%s not found", STATUS_TABLE_ID)
        return []
    rows: list[list[str]] = []
    body = table.find("tbody")
    for tr in (body or table).find_all("tr"):
        cells = [norm(td.get_text(" ")) for td in tr.find_all(["td", "th"])]
        if not cells or cells == [""]:
            continue
        if cells[0].lower() == "launch site":
            continue  # header row
        rows.append(cells)
    return rows


def fetch_sonde_html(sonde: str, session: requests.Session, attempts: int = 3) -> str:
    url = SONDE_PAGE_URL.format(sonde=sonde)
    last_error: requests.exceptions.RequestException | None = None
    for attempt in range(1, attempts + 1):
        try:
            response = session.get(url, timeout=REQUEST_TIMEOUT_S)
            response.raise_for_status()
            return response.text
        except requests.exceptions.RequestException as exc:
            last_error = exc
            logger.warning("%s: fetch attempt %d/%d failed: %s", sonde, attempt, attempts, exc)
            if attempt < attempts:
                time.sleep(2 * attempt)
    raise last_error  # type: ignore[misc]


def parse_nearest_city(html: str) -> str | None:
    """'Nearest City: Schönau (DE) [2.01 km]' -> 'Schönau (DE)'."""
    match = NEAREST_CITY_RE.search(html)
    if not match:
        return None
    return norm(match.group(1)) or None


def format_landing_time(raw: str) -> str:
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return raw
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def fetch_landing_time(sonde: str, session: requests.Session) -> str | None:
    """Predicted landing time from radiosondy.info's prediction KML."""
    try:
        response = session.get(PREDICT_KML_URL.format(sonde=sonde), timeout=REQUEST_TIMEOUT_S)
    except requests.exceptions.RequestException as exc:
        logger.warning("%s: prediction KML fetch failed: %s", sonde, exc)
        return None
    if response.status_code != 200:
        return None
    match = LANDING_TIME_RE.search(response.text)
    return format_landing_time(match.group(1)) if match else None


def fetch_status_changes(sonde: str, session: requests.Session) -> list[list[str]]:
    return parse_status_rows(fetch_sonde_html(sonde, session))


# --- Notification ------------------------------------------------------------
# One row of the sonde overview:
# (sonde, nearest city, landing time, QTH distance, receiver).
OverviewRow = tuple[str, str | None, str | None, str, str]

def format_receivers(receivers: list[str]) -> str:
    """'nickl' / ['nickl', 'nicklmhf'] -> 'nickl' / 'nickl, nicklmhf'."""
    return ", ".join(receivers) if receivers else "-"


def _overview_section(overview: list[OverviewRow]) -> tuple[list[str], list[str]]:
    """The 'all watched sondes' table, youngest (latest landing) first."""
    ordered = sorted(overview, key=lambda row: row[2] or "", reverse=True)
    lines = ["", f"Alle überwachten Sonden ({len(ordered)}):", ""]
    html_parts = [
        f"<p><b>Alle überwachten Sonden ({len(ordered)}):</b></p>",
        '<table border="0" cellpadding="4" cellspacing="0">',
        (
            "<tr><th>Sonde</th><th>Nächste Stadt</th><th>Landung</th>"
            "<th>Entfernung vom QTH</th><th>Empfänger</th></tr>"
        ),
    ]
    for watched_sonde, city, landing, distance, receiver in ordered:
        watched_url = SONDE_PAGE_URL.format(sonde=watched_sonde)
        lines.append(
            f"  {watched_sonde} | {city or '-'} | Landung: {landing or '-'}"
            f" | {distance} | {receiver} | {watched_url}"
        )
        html_parts.append(
            "<tr>"
            f'<td><a href="{watched_url}">{watched_sonde}</a></td>'
            f"<td>{escape(city or '-')}</td>"
            f"<td>{escape(landing or '-')}</td>"
            f"<td>{escape(distance)}</td>"
            f"<td>{escape(receiver)}</td>"
            "</tr>"
        )
    html_parts.append("</table>")
    return lines, html_parts


def newest_gpx_per_sonde(sondes: list[str]) -> list[Path]:
    """The newest GPX file per sonde, keeping the order of ``sondes``."""
    try:
        candidates = list(GPX_DIR.glob("*_gpx_waypoint.gpx"))
    except OSError as exc:
        logger.warning("cannot list %s: %s", GPX_DIR, exc)
        return []
    newest: dict[str, Path] = {}
    for path in candidates:
        sonde = path.name.split("_", 1)[0]
        if sonde not in sondes:
            continue
        previous = newest.get(sonde)
        if previous is None or path.stat().st_mtime > previous.stat().st_mtime:
            newest[sonde] = path
    return [newest[sonde] for sonde in sondes if sonde in newest]


def merge_gpx(paths: list[Path]) -> str | None:
    """Merge the waypoints of several GPX files into one GPX document."""
    waypoints = []
    for path in paths:
        try:
            root = ET.fromstring(path.read_text(encoding="utf-8"))
        except (ET.ParseError, OSError) as exc:
            logger.warning("%s: cannot read GPX: %s", path, exc)
            continue
        waypoints.extend(
            ET.tostring(wpt, encoding="unicode").strip() for wpt in root.findall("wpt")
        )
    if not waypoints:
        return None
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="radiosondy-status">\n'
        + "\n".join(waypoints)
        + "\n</gpx>\n"
    )


def waypoints_attachment(overview: list[OverviewRow] | None) -> tuple[str, bytes] | None:
    """ZIP holding one merged GPX with every watched sonde's waypoints."""
    if not overview:
        return None
    xml = merge_gpx(newest_gpx_per_sonde([row[0] for row in overview]))
    if not xml:
        return None
    gpx_name = f"radiosondy_waypoints_{datetime.now():%Y-%m-%d}.gpx"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(gpx_name, xml)
    return gpx_name.removesuffix(".gpx") + ".zip", buffer.getvalue()


def _finish_message(
    subject: str,
    lines: list[str],
    html_parts: list[str],
    attachment: tuple[str, bytes] | None = None,
) -> EmailMessage:
    lines += [
        "",
        "Details bitte auf der obigen Seite prüfen.",
        "",
        "-- via radiosondy-status (Hermes)",
    ]
    html_parts.append("<p>Details bitte auf der obigen Seite prüfen.</p>")
    html_parts.append("<p>-- via radiosondy-status (Hermes)</p>")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = RECIPIENT
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="gmail.com")
    msg.set_content("\n".join(lines), charset="utf-8")
    msg.add_alternative("".join(html_parts), subtype="html")
    if attachment:
        name, data = attachment
        msg.add_attachment(data, maintype="application", subtype="zip", filename=name)
    return msg


def build_message(
    sonde: str,
    new_rows: list[list[str]],
    overview: list[OverviewRow] | None = None,
) -> EmailMessage:
    url = SONDE_PAGE_URL.format(sonde=sonde)
    statuses = [row[4] if len(row) > 4 else "?" for row in new_rows]
    subject = f"[Radiosondy] {sonde} Status Änderung: {', '.join(statuses)}"

    lines = [
        f"Radiosonde: {sonde}",
        f"Link: {url}",
        "",
        "Neue Einträge im Abschnitt 'Status Änderungen':",
        "",
    ]
    for row in new_rows:
        lines.append("  " + " | ".join(row))

    html_parts = [
        f'<p>Radiosonde: <a href="{url}">{sonde}</a><br>',
        f'Link: <a href="{url}">{url}</a></p>',
        "<p><b>Neue Einträge im Abschnitt 'Status Änderungen':</b></p>",
        '<table border="0" cellpadding="4" cellspacing="0">',
    ]
    for row in new_rows:
        cells = "".join(f"<td>{escape(cell)}</td>" for cell in row)
        html_parts.append(f"<tr>{cells}</tr>")
    html_parts.append("</table>")

    if overview:
        overview_lines, overview_html = _overview_section(overview)
        lines += overview_lines
        html_parts += overview_html

    attachment = waypoints_attachment(overview)
    if attachment:
        logger.info("attaching %s (%d watched sonde(s))", attachment[0], len(overview or []))
    else:
        logger.info("no GPX files for the watched sondes - mail goes without attachment")

    return _finish_message(subject, lines, html_parts, attachment)


def build_new_sonde_message(
    sonde: str,
    overview: list[OverviewRow] | None = None,
) -> EmailMessage:
    """Notification for a sonde announced by a tracker mail."""
    url = SONDE_PAGE_URL.format(sonde=sonde)
    subject = f"[Radiosondy] Neue Sonde {sonde}"
    lines = [f"Neue Sonde: {sonde}", f"Link: {url}"]
    html_parts = [
        f'<p>Neue Sonde: <a href="{url}">{sonde}</a><br>',
        f'Link: <a href="{url}">{url}</a></p>',
    ]
    if overview:
        overview_lines, overview_html = _overview_section(overview)
        lines += overview_lines
        html_parts += overview_html

    attachment = waypoints_attachment(overview)
    if attachment:
        logger.info("attaching %s (%d watched sonde(s))", attachment[0], len(overview or []))

    return _finish_message(subject, lines, html_parts, attachment)


def send_message(msg: EmailMessage, password: str) -> None:
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
        smtp.login(GMAIL_ADDRESS, password)
        smtp.send_message(msg)


def send_new_sonde_notification(sonde: str, password: str) -> None:
    """Mail the sonde overview for a newly announced sonde.

    Used by the hourly tracker-mail handler so a new sonde is reported right
    away; raises on failure so the caller can alert.
    """
    state = load_state()
    session = requests.Session()
    session.headers.update(HTTP_HEADERS)
    records = watched_sondes(password, state)
    overview: list[OverviewRow] = []
    for watched in sorted(records):
        try:
            html = fetch_sonde_html(watched, session)
        except requests.exceptions.RequestException as exc:
            logger.warning("%s: fetch failed: %s", watched, exc)
            continue
        record = records[watched]
        overview.append((
            watched,
            parse_nearest_city(html),
            fetch_landing_time(watched, session),
            record["distance"] or "-",
            format_receivers(record["receivers"]),
        ))
    save_state(state)
    send_message(build_new_sonde_message(sonde, overview), password)


def telegram_alert(text: str) -> None:
    """One ❌ to the News Group when the run itself fails."""
    if not ENV_FILE.exists():
        return
    env = {}
    for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"')
    token = env.get("NEWS_TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("NEWS_TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text},
            timeout=10,
        )
    except requests.exceptions.RequestException as exc:
        logger.error("Telegram alert failed: %s", exc)


# --- Main --------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="do not send mail")
    parser.add_argument("--quiet", action="store_true", help="suppress change output")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    state = load_state()
    password = read_app_password()
    session = requests.Session()
    session.headers.update(HTTP_HEADERS)

    tracked_before = set(state["sondes"])
    records = watched_sondes(password, state)

    # Detect sondes whose tracker mail was deleted from the inbox
    removed = tracked_before - set(records.keys())

    # Collect all changes and build overview
    all_new_rows: list[list[str]] = []
    details: dict[str, tuple[str | None, str | None, str, str]] = {}
    overview_rows: list[OverviewRow] = []

    for sonde in sorted(records):
        try:
            html = fetch_sonde_html(sonde, session)
        except requests.exceptions.RequestException as exc:
            logger.error("%s: fetch failed: %s", sonde, exc)
            continue

        city = parse_nearest_city(html)
        landing = fetch_landing_time(sonde, session)
        details[sonde] = (
            city,
            landing,
            records[sonde]["distance"] or "-",
            format_receivers(records[sonde]["receivers"]),
        )
        rows = parse_status_rows(html)

        known = [tuple(r) for r in state["sondes"][sonde].get("rows", [])]
        new_rows = [r for r in rows if tuple(r) not in known]
        if sonde not in tracked_before:
            # Rows that already existed when the sonde was first picked up are the
            # baseline, not an update - but they still have to be remembered.
            new_rows = []

        state["sondes"][sonde]["rows"] = rows
        all_new_rows.extend(new_rows)
        details[sonde] = details.get(sonde, ("-", "-", "-", "-"))

    # Build overview including all watched sondes and removed ones
    overview_rows = []
    for watched in sorted(records):
        if watched in details:
            overview_rows.append(
                (watched, *details[watched])
            )
    # Also include removed sondes
    for sonde in sorted(removed):
        state["sondes"].setdefault(sonde, {"rows": []})
        overview_rows.append((sonde, None, None, "-", "-"))

    # Determine if there's anything to report
    has_new_rows = len(all_new_rows) > 0
    has_removed = len(removed) > 0
    has_new = len(records) > len(tracked_before)  # new sondes in inbox

    if not has_new_rows and not has_removed and not has_new:
        logger.info("run finished, 0 notification(s) sent (no changes)")
        if not args.dry_run:
            save_state(state)
        return 0

    # Build the full overview table of ALL watched sondes
    overview_table_lines: list[str] = []
    overview_table_html: list[str] = []
    if records:
        ordered = sorted(records, key=lambda s: details.get(s, ("", "", "-", "-"))[1] or "", reverse=True)
        overview_table_lines.append("")
        overview_table_lines.append(f"Alle überwachten Sonden ({len(ordered)}):")
        overview_table_lines.append("")
        overview_table_html.append("<p><b>Alle überwachten Sonden ({len(ordered)}):</b></p>")
        overview_table_html.append('<table border="0" cellpadding="4" cellspacing="0">')
        overview_table_html.append(
            "<tr><th>Sonde</th><th>Nächste Stadt</th><th>Landung</th>"
            "<th>Entfernung vom QTH</th><th>Empfänger</th></tr>"
        )
        for watched in ordered:
            det = details.get(watched, ("", "", "-", "-"))
            city, landing, distance, receiver = det[0], det[1], det[2], det[3]
            url = SONDE_PAGE_URL.format(sonde=watched)
            overview_table_lines.append(
                f"  {watched} | {city or '-'} | Landung: {landing or '-'}"
                f" | {distance} | {receiver} | {url}"
            )
            overview_table_html.append(
                f'<tr><td><a href="{url}">{watched}</a></td>'
                f'<td>{escape(city or "-")}</td>'
                f'<td>{escape(landing or "-")}</td>'
                f'<td>{escape(distance)}</td>'
                f'<td>{escape(receiver)}</td></tr>'
            )
        overview_table_html.append("</table>")
        overview_table_lines.append("")
        overview_table_lines.append("-- via radiosondy-status (Hermes)")
        overview_table_html.append("<p>-- via radiosondy-status (Hermes)</p>")

    # Build the consolidated email
    subject_parts = []
    email_lines: list[str] = []
    html_parts: list[str] = []

    if has_new_rows:
        subject_parts.append("[Radiosondy] Status Änderung")
        email_lines.extend([
            "Es wurden neue Einträge im Abschnitt 'Status Änderungen' gefunden:",
            "",
        ])
        for row in all_new_rows:
            email_lines.append("  " + " | ".join(row))
        email_lines.extend(["", "-- via radiosondy-status (Hermes)"])
        html_parts.extend([
            '<p>Es wurden neue Einträge im Abschnitt \'Status Änderungen\' gefunden:</p>',
        ])
        for row in all_new_rows:
            cells = "".join(f"<td>{escape(cell)}</td>" for cell in row)
            html_parts.append(f"<tr>{cells}</tr>")
        html_parts.append("</table>")

    if has_removed:
        if subject_parts:
            subject_parts.append(" und ")
        subject_parts.append("[Radiosondy] Uberwachte Sonden aktualisiert")
        email_lines.extend([
            "Die folgenden Sonden wurden aus dem Tracker entfernt (Mail geloscht aus dem Postfach):",
            "",
        ])
        for sonde in sorted(removed):
            email_lines.append(f"  {sonde}")
        email_lines.extend(["", "-- via radiosondy-status (Hermes)"])
        html_parts.extend([
            '<p>Die folgenden Sonden wurden aus dem Tracker entfernt (Mail geloscht aus dem Postfach):</p>',
        ])
        for sonde in sorted(removed):
            html_parts.append(f'<p>• {sonde}</p>')

    # ADD new sondes section
    if has_new:
        new_sondes = [s for s in records if s not in tracked_before]
        if subject_parts:
            subject_parts.append(" und ")
        subject_parts.append("[Radiosondy] Neue Sonde(n) erkannt")
        email_lines.extend([
            "Die folgenden Sonden wurden neu im Tracker gefunden (letzte 24h):",
            "",
        ])
        for sonde in sorted(new_sondes):
            email_lines.append(f"  {sonde}")
        email_lines.extend(["", "-- via radiosondy-status (Hermes)"])
        html_parts.extend([
            '<p>Die folgenden Sonden wurden neu im Tracker gefunden (letzte 24h):</p>',
        ])
        for sonde in sorted(new_sondes):
            html_parts.append(f'<p>• {sonde}</p>')

    # ADD the full overview table
    if overview_table_lines:
        email_lines.extend(overview_table_lines)
        html_parts.extend(overview_table_html)

    # Add common footer
    email_lines.extend(["", "Details bitte auf der obigen Seite prufen.", "", "-- via radiosondy-status (Hermes)"])
    html_parts.extend([
        '<p>Details bitte auf der obigen Seite prufen.</p>',
        '<p>-- via radiosondy-status (Hermes)</p>',
    ])

    # Send single email if there's anything to report
    subject = "".join(subject_parts) if subject_parts else "[Radiosondy] Update"
    msg = _finish_message(subject, email_lines, html_parts)

    if args.dry_run:
        logger.info("dry run: would send email with subject: %s", subject)
    else:
        try:
            send_message(msg, password)
            notified_count = 1
            logger.info("run finished, %d notification(s) sent", notified_count)
        except (smtplib.SMTPException, OSError) as exc:
            logger.error("Sending failed: %s", exc)
            telegram_alert(f"❌ radiosondy-status: notification failed: {exc}")
            notified_count = 0

    notified_count = 0

    if not args.dry_run:
        save_state(state)
    logger.info("run finished, %d notification(s) sent", notified_count)
    return 0


if __name__ == "__main__":
    sys.exit(main())
