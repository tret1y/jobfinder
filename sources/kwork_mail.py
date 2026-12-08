"""Уведомления из выделенного IMAP-ящика с пересылкой от Kwork."""
import imaplib
import json
import os
import re
import ssl
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from store import Post


def enabled():
    return bool(os.getenv("KWORK_IMAP_HOST"))


def parse_projects(raw: bytes) -> list[Post]:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    body = message.get_body(preferencelist=("html", "plain"))
    if body is None:
        return []
    try:
        published = parsedate_to_datetime(str(message["Date"])).isoformat()
    except (ValueError, TypeError, OverflowError):
        return []
    content = body.get_content()
    if body.get_content_type() == "text/html":
        soup = BeautifulSoup(content, "html.parser")
        links = []
        for anchor in soup.select("a[href]"):
            cell = anchor.find_parent("td")
            row = cell.find_parent("tr") if cell else None
            cells = row.find_all("td", recursive=False) if row else []
            budget = cells[-1].get_text(" ", strip=True) if len(cells) >= 3 and cell is cells[0] else None
            title = cell.get_text(" ", strip=True) if budget else anchor.get_text(" ", strip=True)
            links.append((anchor["href"], title, budget))
    else:
        links = [(url, line.replace(url, "").strip(), None) for line in content.splitlines()
                 for url in re.findall(r"https://[^\s<>]+", line)]
    posts = {}
    for url, title, budget in links:
        try:
            target = urlsplit(url)
        except ValueError:
            continue
        if target.scheme != "https" or target.netloc.lower() not in {"kwork.ru", "www.kwork.ru"}:
            continue
        match = re.fullmatch(r"/projects/(\d+)(?:/view)?/?", target.path)
        if target.path == "/new_offer":
            match = re.fullmatch(r"([0-9]+)", parse_qs(target.query).get("project", [""])[0])
        if not match:
            continue
        project_id = match[1]
        text = title if title and not title.startswith("https://") else str(message["Subject"] or "")
        if project_id not in posts:
            posts[project_id] = Post("kwork", project_id, f"https://kwork.ru/projects/{project_id}",
                                     text, published, budget)
    return list(posts.values())


def fetch_mail(cursor: str, hours: int) -> tuple[list[Post], str]:
    host = os.environ["KWORK_IMAP_HOST"]
    with imaplib.IMAP4_SSL(host, timeout=20, ssl_context=ssl.create_default_context()) as client:
        client.login(os.environ["KWORK_IMAP_USER"], os.environ["KWORK_IMAP_PASSWORD"])
        folders = ["INBOX"]
        if host.lower() == "imap.mail.ru":
            status, matches = client.list('""', "INBOX/Newsletters")
            if status != "OK":
                raise RuntimeError("Список папок недоступен")
            if any(matches or []):
                folders.append("INBOX/Newsletters")
        positions = json.loads(cursor) if cursor.startswith("{") else {"INBOX": cursor}
        projects = []
        for folder in folders:
            if client.select(folder, readonly=True)[0] != "OK":
                raise RuntimeError(f"Папка {folder} недоступна")
            batch, positions[folder] = _read_folder(client, positions.get(folder, ""), hours)
            projects.extend(batch)
        return projects, json.dumps(positions)


def _read_folder(client, cursor, hours):
    epoch = client.response("UIDVALIDITY")[1][0].decode("ascii")
    previous, _, last = cursor.partition(":")
    last_uid = int(last) if previous == epoch and last.isdigit() else 0
    since = datetime.now(timezone.utc) - timedelta(hours=hours, days=1)
    date = imaplib.Time2Internaldate(since).strip('"').split()[0]
    status, data = client.uid("search", None, "SINCE", date, "UID", f"{last_uid + 1}:*")
    if status != "OK":
        raise RuntimeError("Поиск писем не выполнен")
    projects = []
    for uid in sorted(int(v) for v in data[0].split() if int(v) > last_uid)[:50]:
        status, parts = client.uid("fetch", str(uid), "(BODY.PEEK[])")
        if status != "OK":
            raise RuntimeError("Письмо не прочитано")
        for part in parts:
            if isinstance(part, tuple):
                projects.extend(parse_projects(part[1]))
        last_uid = uid
    return projects, f"{epoch}:{last_uid}"
