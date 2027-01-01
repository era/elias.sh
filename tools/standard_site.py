#!/usr/bin/env python3
"""Standard.site integration for elias.sh.

  sync     Inject verification <link> tags into the built HTML and write
           output/.well-known/site.standard.publication.
  publish  Upsert the site.standard.publication and site.standard.document
           records on the configured PDS (requires ATPROTO_APP_PASSWORD).

Run via ./build.sh (sync) and `make publish` (publish).
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import mimetypes
import os
import re
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.toml"
MARKDOWN_DIR = ROOT / "markdown"
OUTPUT_DIR = ROOT / "output"

COLLECTIONS = ("posts", "articles")
SOURCE_SUFFIXES = (".md", ".typ")

DOCUMENT_COLLECTION = "site.standard.document"
PUBLICATION_COLLECTION = "site.standard.publication"

# TID syntax: 13 chars of base32-sortable; first char limited to 2-h.
TID_ALPHABET = "234567abcdefghijklmnopqrstuvwxyz"
TID_RE = re.compile(r"^[234567abcdefghij][234567abcdefghijklmnopqrstuvwxyz]{12}$")

LINK_TAG_RE = re.compile(
    r'[ \t]*<link\s+rel="site\.standard\.(?:document|publication)"[^>]*>[ \t]*\r?\n?'
)
HEAD_END_RE = re.compile(r"([ \t]*)</head>")
OG_DESCRIPTION_RE = re.compile(
    r'<meta\s+property="og:description"\s+content="([^"]*)"', re.IGNORECASE
)
PARAGRAPH_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.DOTALL | re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
FRONTMATTER_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$")
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def load_config() -> dict[str, str]:
    with CONFIG_PATH.open("rb") as f:
        raw = tomllib.load(f)
    custom = raw.get("custom_keys", {})
    did = custom.get("atproto_did")
    if not did:
        raise SystemExit("config.toml: [custom_keys] atproto_did is required")
    return {
        "uri": str(raw["uri"]).rstrip("/"),
        "name": str(raw["website_name"]),
        "description": str(custom.get("description", "")),
        "did": str(did),
        "handle": str(custom.get("atproto_handle", "")),
        "icon": str(custom.get("standard_icon", "")).strip(),
    }


def tid_for(seed: str) -> str:
    """Deterministic, TID-shaped record key derived from seed."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    value = int.from_bytes(digest[:8], "big")
    tid = "".join(TID_ALPHABET[(value >> shift) & 0x1F] for shift in range(60, -1, -5))
    if not TID_RE.match(tid):
        raise AssertionError(f"generated invalid TID: {tid}")
    return tid


def publication_rkey(cfg: dict[str, str]) -> str:
    return tid_for(f"{PUBLICATION_COLLECTION}:{cfg['uri']}")


def publication_uri(cfg: dict[str, str]) -> str:
    return f"at://{cfg['did']}/{PUBLICATION_COLLECTION}/{publication_rkey(cfg)}"


def theme_color(r: int, g: int, b: int) -> dict[str, Any]:
    return {"$type": "site.standard.theme.color#rgb", "r": r, "g": g, "b": b}


def publication_record(cfg: dict[str, str]) -> dict[str, Any]:
    record: dict[str, Any] = {
        "$type": PUBLICATION_COLLECTION,
        "url": cfg["uri"],
        "name": cfg["name"],
        # Colors from the site's dark theme (template/index.template).
        "basicTheme": {
            "$type": "site.standard.theme.basic",
            "background": theme_color(26, 26, 26),
            "foreground": theme_color(232, 232, 232),
            "accent": theme_color(222, 165, 132),
            "accentForeground": theme_color(26, 26, 26),
        },
        "preferences": {"showInDiscover": True},
    }
    if cfg["description"]:
        record["description"] = cfg["description"]
    return record


def parse_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value[1:-1]
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return {}
    data: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = FRONTMATTER_LINE_RE.match(line)
        if match:
            data[match.group(1)] = parse_scalar(match.group(2))
    return data


def format_datetime(raw: str) -> str:
    value = raw.strip()
    try:
        if DATE_ONLY_RE.match(value):
            dt = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise SystemExit(f"invalid date {raw!r}: {exc}")
    return (
        dt.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def parse_tags(raw: str) -> list[str]:
    value = raw.strip()
    if not value:
        return []
    if value.startswith("[") and value.endswith("]"):
        parts = value[1:-1].split(",")
    else:
        parts = value.split(",")
    tags = []
    for part in parts:
        tag = parse_scalar(part).strip().lstrip("#").strip()
        if tag:
            tags.append(tag)
    return tags


def clean_text(raw: str) -> str:
    return WHITESPACE_RE.sub(" ", html.unescape(TAG_RE.sub(" ", raw))).strip()


def extract_description(html_text: str) -> str:
    match = OG_DESCRIPTION_RE.search(html_text)
    if match:
        description = clean_text(match.group(1))
        if description:
            return description
    match = PARAGRAPH_RE.search(html_text)
    if match:
        return clean_text(match.group(1))[:150]
    return ""


def collect_documents(cfg: dict[str, str]) -> list[dict[str, Any]]:
    """Built documents from posts/ and articles/, with their ATProto records."""
    pub_uri = publication_uri(cfg)
    docs: list[dict[str, Any]] = []
    for collection in COLLECTIONS:
        source_dir = MARKDOWN_DIR / collection
        output_dir = OUTPUT_DIR / collection
        if not source_dir.is_dir():
            continue
        for source in sorted(source_dir.iterdir()):
            if source.suffix not in SOURCE_SUFFIXES:
                continue
            output_file = output_dir / f"{source.stem}.html"
            if not output_file.exists():
                # Draft, future-dated, or otherwise not built by squid.
                continue
            frontmatter = parse_frontmatter(source.read_text(encoding="utf-8"))
            title = frontmatter.get("title", source.stem).strip()
            date = frontmatter.get("date")
            if not date:
                raise SystemExit(f"{source.relative_to(ROOT)}: missing frontmatter date")
            path = "/" + output_file.relative_to(OUTPUT_DIR).as_posix()
            description = (
                frontmatter.get("excerpt") or frontmatter.get("description") or ""
            ).strip()
            if not description:
                description = extract_description(output_file.read_text(encoding="utf-8"))
            rkey = tid_for(f"{DOCUMENT_COLLECTION}:{path}")
            record: dict[str, Any] = {
                "$type": DOCUMENT_COLLECTION,
                "site": pub_uri,
                "title": title,
                "publishedAt": format_datetime(date),
                "path": path,
            }
            if description:
                record["description"] = description
            tags = parse_tags(frontmatter.get("tags", ""))
            if tags:
                record["tags"] = tags
            docs.append(
                {
                    "path": path,
                    "rkey": rkey,
                    "uri": f"at://{cfg['did']}/{DOCUMENT_COLLECTION}/{rkey}",
                    "out": output_file,
                    "record": record,
                }
            )
    if len({doc["rkey"] for doc in docs}) != len(docs):
        raise SystemExit("rkey collision between documents; refusing to publish")
    return docs


def inject_head_links(
    html_text: str, links: list[tuple[str, str]], source: Path
) -> str:
    text = LINK_TAG_RE.sub("", html_text)
    match = HEAD_END_RE.search(text)
    if not match:
        raise SystemExit(f"{source.relative_to(ROOT)}: no </head> tag")
    indent = match.group(1)
    tags = "".join(
        f'{indent}<link rel="{rel}" href="{href}">\n' for rel, href in links
    )
    return text[: match.start()] + tags + text[match.start() :]


def write_if_changed(path: Path, content: str) -> None:
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        path.write_text(content, encoding="utf-8")


def sync() -> None:
    cfg = load_config()
    docs = collect_documents(cfg)
    pub_uri = publication_uri(cfg)

    for doc in docs:
        out_path: Path = doc["out"]
        original = out_path.read_text(encoding="utf-8")
        updated = inject_head_links(
            original,
            [
                ("site.standard.publication", pub_uri),
                ("site.standard.document", doc["uri"]),
            ],
            out_path,
        )
        write_if_changed(out_path, updated)

    index_path = OUTPUT_DIR / "index.html"
    if index_path.exists():
        original = index_path.read_text(encoding="utf-8")
        write_if_changed(
            index_path,
            inject_head_links(
                original, [("site.standard.publication", pub_uri)], index_path
            ),
        )

    well_known = OUTPUT_DIR / ".well-known" / "site.standard.publication"
    well_known.parent.mkdir(parents=True, exist_ok=True)
    write_if_changed(well_known, pub_uri)

    print(f"standard.site: linked {len(docs)} documents to {pub_uri}")


def http_json(
    method: str, url: str, body: Any = None, *, token: str | None = None
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"User-Agent": "elias.sh-standard-site/1.0"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise SystemExit(f"{method} {url}: HTTP {exc.code}: {detail}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"{method} {url}: {exc.reason}")
    return json.loads(raw) if raw else None


def resolve_pds(did: str) -> str:
    override = os.environ.get("ATPROTO_PDS")
    if override:
        return override.rstrip("/")
    if did.startswith("did:plc:"):
        url = f"https://plc.directory/{did}"
    elif did.startswith("did:web:"):
        parts = did.removeprefix("did:web:").split(":")
        host = parts[0]
        path = "/".join(parts[1:])
        url = f"https://{host}/" + (f"{path}/" if path else ".well-known/") + "did.json"
    else:
        raise SystemExit(f"unsupported DID method for {did}")
    document = http_json("GET", url)
    for service in document.get("service", []):
        if str(service.get("id", "")).endswith("#atproto_pds"):
            return str(service["serviceEndpoint"]).rstrip("/")
    raise SystemExit(f"no #atproto_pds service in DID document for {did}")


def put_record(
    pds: str,
    token: str,
    repo: str,
    collection: str,
    rkey: str,
    record: dict[str, Any],
) -> None:
    # No `validate: true`: Bluesky's PDS only validates its bundled lexicons and
    # rejects unknown record types when validation is explicitly requested.
    http_json(
        "POST",
        f"{pds}/xrpc/com.atproto.repo.putRecord",
        {"repo": repo, "collection": collection, "rkey": rkey, "record": record},
        token=token,
    )


def upload_blob(pds: str, token: str, data: bytes, mime: str) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{pds}/xrpc/com.atproto.repo.uploadBlob",
        data=data,
        headers={
            "Content-Type": mime,
            "Authorization": f"Bearer {token}",
            "User-Agent": "elias.sh-standard-site/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise SystemExit(f"POST {pds}/xrpc/com.atproto.repo.uploadBlob: HTTP {exc.code}: {detail}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"POST {pds}/xrpc/com.atproto.repo.uploadBlob: {exc.reason}")
    return json.loads(raw)["blob"]


def resolve_icon(pds: str, token: str, cfg: dict[str, str]) -> dict[str, Any] | None:
    """Publication icon blob from standard_icon: 'avatar' or an image path."""
    source = cfg["icon"]
    if not source:
        return None
    if source == "avatar":
        query = urllib.parse.urlencode(
            {
                "repo": cfg["did"],
                "collection": "app.bsky.actor.profile",
                "rkey": "self",
            }
        )
        profile = http_json(
            "GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{query}"
        )
        blob = (profile or {}).get("value", {}).get("avatar")
        if not blob:
            raise SystemExit(
                'standard_icon = "avatar" but the Bluesky profile has no avatar; '
                "set standard_icon to an image path instead"
            )
        return blob
    path = (ROOT / source).resolve()
    if not path.is_file():
        raise SystemExit(f"standard_icon: file not found: {source}")
    data = path.read_bytes()
    if len(data) > 1_000_000:
        raise SystemExit(
            f"standard_icon: {source} is {len(data)} bytes; lexicon max is 1000000"
        )
    mime, _ = mimetypes.guess_type(path.name)
    if not mime or not mime.startswith("image/"):
        raise SystemExit(f"standard_icon: {source} is not an image file")
    return upload_blob(pds, token, data, mime)


def publish(dry_run: bool) -> None:
    cfg = load_config()
    docs = collect_documents(cfg)
    if not docs:
        raise SystemExit("standard.site: no built documents found; run ./build.sh first")
    pub_rkey = publication_rkey(cfg)
    pub_record = publication_record(cfg)

    if dry_run:
        payload = {
            "publication": {
                "collection": PUBLICATION_COLLECTION,
                "rkey": pub_rkey,
                "record": pub_record,
                **({"icon_source": cfg["icon"]} if cfg["icon"] else {}),
            },
            "documents": [
                {
                    "collection": DOCUMENT_COLLECTION,
                    "rkey": doc["rkey"],
                    "record": doc["record"],
                }
                for doc in docs
            ],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    password = os.environ.get("ATPROTO_APP_PASSWORD")
    if not password:
        raise SystemExit(
            "set ATPROTO_APP_PASSWORD to a Bluesky app password "
            "(https://bsky.app/settings/app-passwords)"
        )
    identifier = os.environ.get("ATPROTO_IDENTIFIER") or cfg["handle"] or cfg["did"]
    pds = resolve_pds(cfg["did"])
    session = http_json(
        "POST",
        f"{pds}/xrpc/com.atproto.server.createSession",
        {"identifier": identifier, "password": password},
    )
    if session.get("did") != cfg["did"]:
        raise SystemExit(
            f"logged in as {session.get('did')}, expected {cfg['did']} from config.toml"
        )
    token = session["accessJwt"]

    icon = resolve_icon(pds, token, cfg)
    if icon is not None:
        pub_record["icon"] = icon

    put_record(pds, token, cfg["did"], PUBLICATION_COLLECTION, pub_rkey, pub_record)
    print(
        f"publication  {publication_uri(cfg)}"
        + (f"  (icon: {cfg['icon']})" if icon is not None else "")
    )
    for doc in docs:
        put_record(
            pds, token, cfg["did"], DOCUMENT_COLLECTION, doc["rkey"], doc["record"]
        )
        print(f"document     {doc['uri']}  {doc['path']}")
    print(f"standard.site: published {len(docs)} documents")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        nargs="?",
        choices=("sync", "publish"),
        default="sync",
        help="sync (default) or publish",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="with publish: print records without contacting the PDS",
    )
    args = parser.parse_args()
    if args.command == "sync":
        sync()
    else:
        publish(args.dry_run)


if __name__ == "__main__":
    main()
