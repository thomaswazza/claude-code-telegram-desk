"""Sends one or more files to you on Telegram as documents (sendDocument):
no recompression, original quality kept. Handy to let Claude send you a file.

    python send_file.py <path> [<path> ...] [--caption "text"]
"""
import json
import mimetypes
import pathlib
import sys
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as c  # noqa: E402

LIMIT = 50 * 1024 * 1024  # Bot API upload limit


def send_file(path, caption=None):
    p = pathlib.Path(path)
    if not p.is_file():
        raise FileNotFoundError(p)
    if p.stat().st_size > LIMIT:
        raise RuntimeError(f"{p.name} is over 50 MB (Telegram bot limit)")
    b = uuid.uuid4().hex
    # without this field, Telegram turns an mp4 sent as a document into a video
    fields = {"chat_id": c.owner_id(), "disable_content_type_detection": "true"}
    if caption:
        fields["caption"] = caption[:1000]
    body = b""
    for k, v in fields.items():
        body += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    name = "".join(ch for ch in p.name if ch not in '"\r\n')
    body += (f'--{b}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
             f"Content-Type: {mime}\r\n\r\n").encode() + p.read_bytes() + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{c.token()}/sendDocument", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            res = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read().decode("utf-8")).get("description", "")
        except Exception:
            desc = ""
        raise RuntimeError(f"Telegram sendDocument failed: HTTP {e.code} {desc}".strip()) from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Telegram sendDocument failed: {e.reason}") from None
    if not res.get("ok"):
        raise RuntimeError(res.get("description", "Telegram error"))
    return p.name


if __name__ == "__main__":
    args = sys.argv[1:]
    caption = None
    if "--caption" in args:
        i = args.index("--caption")
        caption = args[i + 1] if i + 1 < len(args) else None
        del args[i:i + 2]
    if not args:
        sys.exit(__doc__)
    for a in args:
        print("sent:", send_file(a, caption))
        caption = None  # caption on the first file only
