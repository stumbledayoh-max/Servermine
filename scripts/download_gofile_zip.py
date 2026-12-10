#!/usr/bin/env python3
"""Download the single ZIP archive from a public GoFile share."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import requests

API = "https://api.gofile.io"
USER_AGENT = "Mozilla/5.0"
LOCALE = "en-US"
# GoFile currently uses this public seed to derive its short-lived website token.
TOKEN_SECRET = "12af056dacea0b"


def fail(message: str) -> None:
    raise SystemExit(f"::error::{message}")


def share_id_from_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or parsed.hostname not in {"gofile.io", "www.gofile.io"}:
        fail("Use a public GoFile share URL, for example https://gofile.io/d/ABC123")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 2 or parts[0] != "d" or not re.fullmatch(r"[A-Za-z0-9_-]+", parts[1]):
        fail("The GoFile URL must have the form https://gofile.io/d/<share-id>")
    return parts[1]


def account_token(session: requests.Session) -> str:
    response = session.post(f"{API}/accounts", timeout=(20, 60))
    response.raise_for_status()
    body = response.json()
    if body.get("status") != "ok" or not body.get("data", {}).get("token"):
        fail(f"GoFile account setup failed: {body.get('status', 'unknown response')}")
    return body["data"]["token"]


def content_headers(token: str) -> dict[str, str]:
    window = str(int(time.time()) // 14400)
    seed = f"{USER_AGENT}::{LOCALE}::{token}::{window}::{TOKEN_SECRET}"
    website_token = hashlib.sha256(seed.encode()).hexdigest()
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, */*",
        "Authorization": f"Bearer {token}",
        "X-Website-Token": website_token,
        "X-BL": LOCALE,
    }


def find_zip(session: requests.Session, token: str, share_id: str) -> tuple[str, str]:
    headers = content_headers(token)
    pending = [share_id]
    seen: set[str] = set()
    candidates: list[tuple[str, str]] = []

    while pending:
        content_id = pending.pop()
        if content_id in seen:
            continue
        seen.add(content_id)
        response = session.get(
            f"{API}/contents/{content_id}",
            params={"cache": "true", "sortField": "createTime", "sortDirection": "1"},
            headers=headers,
            timeout=(20, 60),
        )
        response.raise_for_status()
        body = response.json()
        if body.get("status") != "ok":
            fail(f"GoFile could not read share {content_id}: {body.get('status', 'unknown response')}")
        data = body.get("data", {})
        if data.get("type") == "folder":
            children = data.get("children", {})
            values = children.values() if isinstance(children, dict) else children
            for child in values:
                if not isinstance(child, dict):
                    continue
                if child.get("type") == "folder" and child.get("id"):
                    pending.append(str(child["id"]))
                elif child.get("type") == "file" and str(child.get("name", "")).lower().endswith(".zip"):
                    candidates.append((str(child.get("name", "project.zip")), str(child.get("link", ""))))
        elif data.get("type") == "file" and str(data.get("name", "")).lower().endswith(".zip"):
            candidates.append((str(data.get("name", "project.zip")), str(data.get("link", ""))))

    candidates = [(name, link) for name, link in candidates if link]
    if not candidates:
        fail("The share does not contain a downloadable ZIP archive.")
    if len(candidates) != 1:
        names = ", ".join(name for name, _ in candidates)
        fail(f"Expected exactly one ZIP in the GoFile share; found: {names}")
    return candidates[0]


def download_zip(session: requests.Session, token: str, name: str, link: str, destination: Path) -> None:
    parsed = urlparse(link)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".gofile.io"):
        fail("GoFile returned an unexpected download host; refusing to download it.")

    filename = Path(name).name
    if not filename.lower().endswith(".zip"):
        fail("The file provided by GoFile is not a ZIP archive.")
    partial = destination.with_suffix(destination.suffix + ".part")
    headers = {
        "User-Agent": USER_AGENT,
        "Cookie": f"accountToken={token}",
        "Referer": "https://gofile.io/",
        "Origin": "https://gofile.io",
    }
    with session.get(link, headers=headers, stream=True, timeout=(30, 180)) as response:
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "").lower()
        if "text/html" in content_type:
            fail("GoFile returned a web page instead of the archive; the share may require a password or be unavailable.")
        with partial.open("wb") as stream:
            for chunk in response.iter_content(chunk_size=8 * 1024 * 1024):
                if chunk:
                    stream.write(chunk)
    partial.replace(destination)
    if not zipfile.is_zipfile(destination):
        destination.unlink(missing_ok=True)
        fail("The downloaded file is not a valid ZIP archive.")
    print(f"Downloaded {filename} ({destination.stat().st_size:,} bytes).")


def safe_extract(archive: Path, destination: Path) -> None:
    root = destination.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            member = Path(info.filename)
            target = (root / member).resolve()
            if target != root and root not in target.parents:
                fail(f"Unsafe ZIP entry path: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(info) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output, length=8 * 1024 * 1024)


def main() -> None:
    url = os.environ.get("GOFILE_URL", "").strip()
    if not url:
        fail("Set the GOFILE_URL workflow input.")
    share_id = share_id_from_url(url)
    archive = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "unity-project.zip"
    extracted = Path(os.environ.get("GITHUB_WORKSPACE", ".")) / "unity-source"

    with requests.Session() as session:
        token = account_token(session)
        name, link = find_zip(session, token, share_id)
        download_zip(session, token, name, link, archive)

    safe_extract(archive, extracted)
    projects = sorted(extracted.rglob("ProjectSettings/ProjectVersion.txt"))
    if len(projects) != 1:
        fail(f"Expected one Unity project (ProjectSettings/ProjectVersion.txt); found {len(projects)}.")
    project_root = projects[0].parent.parent.resolve()
    workspace = Path(os.environ.get("GITHUB_WORKSPACE", ".")).resolve()
    relative = project_root.relative_to(workspace)
    version_file = projects[0]
    version_match = re.search(r"^m_EditorVersion:\s*([0-9]+\.[0-9]+\.[0-9]+[a-z][0-9]+)\s*$", version_file.read_text(encoding="utf-8"), re.MULTILINE)
    if not version_match:
        fail("Could not read a valid Unity editor version from ProjectSettings/ProjectVersion.txt.")
    output_file = os.environ.get("GITHUB_OUTPUT")
    if not output_file:
        fail("GITHUB_OUTPUT is not set; this script must run inside GitHub Actions.")
    with open(output_file, "a", encoding="utf-8") as output:
        output.write(f"project_path={relative.as_posix()}\n")
        output.write(f"unity_version={version_match.group(1)}\n")
    print(f"Unity project found at {relative.as_posix()} (Unity {version_match.group(1)}).")


if __name__ == "__main__":
    main()
