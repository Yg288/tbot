#!/usr/bin/env python3
"""Telegram Bot API helper, standalone build.

Token comes from the BOT_TOKEN environment variable. No Muse,
no connector, no approval cards."""

import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.request
import uuid


def _token():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN environment variable is not set")
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _url(method):
    return f"https://api.telegram.org/bot{_token()}/{method}"


def _retry_after(body):
    """Seconds Telegram asks us to wait on a 429, or None."""
    try:
        wait = json.loads(body)["parameters"]["retry_after"]
        return max(1, min(int(wait), 120))
    except (ValueError, KeyError, TypeError):
        return None


def call(method, params=None, timeout=35, retries=3):
    data = json.dumps(params or {}).encode("utf-8")
    last = None
    attempt = 0
    rate_waits = 0
    while True:
        request = urllib.request.Request(
            _url(method),
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                    request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            last = RuntimeError(f"Telegram HTTP {exc.code}: {body[:300]}")
            if exc.code == 429:
                # Rate limited (e.g. many products posted to the group
                # at once): Telegram says exactly how long to wait.
                # Wait it out and resend instead of dropping the
                # message -- a 429 means it was not accepted, so
                # resending cannot duplicate it.
                wait = _retry_after(body)
                if wait is not None and rate_waits < 5:
                    rate_waits += 1
                    time.sleep(wait + 1)
                    continue
                raise last from exc
            if exc.code < 500:
                raise last from exc
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            last = exc
        attempt += 1
        if attempt >= retries:
            raise last
        time.sleep(attempt)


def send_file(method, chat_id, field, path, extra=None, timeout=180,
              thumb_path=None):
    boundary = uuid.uuid4().hex
    filename = os.path.basename(path)
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    parts = []

    def field_part(name, value):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )

    field_part("chat_id", str(chat_id))
    for name, value in (extra or {}).items():
        field_part(name, str(value))
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="{field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    )
    with open(path, "rb") as handle:
        parts.append(handle.read())
    if thumb_path:
        parts.append(
            f"\r\n--{boundary}\r\nContent-Disposition: form-data; "
            f'name="thumbnail"; filename="thumb.jpg"\r\n'
            f"Content-Type: image/jpeg\r\n\r\n".encode("utf-8")
        )
        with open(thumb_path, "rb") as handle:
            parts.append(handle.read())
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    rate_waits = 0
    while True:
        request = urllib.request.Request(
            _url(method),
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                    request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            error_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429:
                # Not accepted, so waiting and resending is safe.
                wait = _retry_after(error_body)
                if wait is not None and rate_waits < 5:
                    rate_waits += 1
                    time.sleep(wait + 1)
                    continue
            raise RuntimeError(
                f"Telegram HTTP {exc.code}: {error_body[:300]}") from exc


if __name__ == "__main__":
    method = sys.argv[1] if len(sys.argv) > 1 else "getMe"
    params = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    print(json.dumps(call(method, params)))


def download_file(file_id, dest, timeout=60):
    """Download a file the user sent the bot (photo/document)."""
    info = call("getFile", {"file_id": file_id})
    file_path = (info.get("result") or {}).get("file_path") or ""
    if not file_path or ".." in file_path:
        raise RuntimeError("Telegram returned no file path")
    url = f"https://api.telegram.org/file/bot{_token()}/{file_path}"
    request = urllib.request.Request(url)
    with urllib.request.build_opener(NoRedirect()).open(
            request, timeout=timeout) as response, open(dest, "wb") as out:
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            out.write(chunk)
    return dest
