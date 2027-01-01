"""Small, standalone OTA monitor. Uses only the Python standard library."""
import argparse
import concurrent.futures
import gzip
import hashlib
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ENDPOINT = "https://android.googleapis.com/checkin"
MAX_RESPONSE = 4 * 1024 * 1024


def varint(n):
    if n < 0:
        raise ValueError("negative integer")
    out = bytearray()
    while n > 127:
        out.append(128 | (n & 127))
        n >>= 7
    out.append(n)
    return bytes(out)


def field(number, value):
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    if isinstance(value, str):
        value = value.encode()
    return varint(number << 3 | 2) + varint(len(value)) + value


def read_varint(buf, pos):
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(buf):
            raise ValueError("truncated protobuf")
        b = buf[pos]
        pos += 1
        value |= (b & 127) << shift
        if b < 128:
            return value, pos
    raise ValueError("invalid varint")


def fields(buf):
    pos = 0
    while pos < len(buf):
        key, pos = read_varint(buf, pos)
        number, kind = key >> 3, key & 7
        if not number:
            raise ValueError("invalid field")
        if kind == 0:
            value, pos = read_varint(buf, pos)
        elif kind in (1, 2, 5):
            length = {1: 8, 5: 4}.get(kind)
            if kind == 2:
                length, pos = read_varint(buf, pos)
            if pos + length > len(buf):
                raise ValueError("truncated field")
            value = buf[pos:pos + length]
            pos += length
        else:
            raise ValueError("unsupported wire type")
        yield number, value


def fingerprint_parts(fp):
    match = re.fullmatch(r"([^/]+)/([^/]+)/([^:]+):([^/]+)/([^/]+)/([^:]+):user/release-keys", fp)
    if not match:
        raise ValueError("invalid fingerprint")
    return match.groups()


def request_body(fp):
    brand, product, device, android, tag, incremental = fingerprint_parts(fp)
    # No account cookies, authentication tokens or real device identifiers.
    identity = hashlib.sha256(fp.encode()).hexdigest()
    mac = "02:" + ":".join(identity[i:i+2] for i in range(0, 10, 2))
    build = field(1, fp) + field(7, 0) + field(9, device)
    checkin = field(1, build) + field(8, "WIFI::") + field(9, 0) + field(14, 2) + field(18, 0)
    payload = (field(2, 0) + field(4, checkin) + field(6, "en-US")
               + field(9, mac) + field(12, "UTC") + field(14, 3)
               + field(16, identity[:16]) + field(19, "wifi")
               + field(20, 0) + field(22, 0) + field(29, 1))
    return gzip.compress(payload, mtime=0)


def valid_url(url, redirect=False):
    try:
        u = urllib.parse.urlsplit(url)
        host = u.hostname or ""
        return (u.scheme == "https" and not u.username and not u.password
                and u.port in (None, 443) and not u.fragment
                and (host == "android.googleapis.com" or (redirect and host.endswith(".gvt1.com")))
                and (u.path.startswith(("/packages/ota/", "/packages/ota-api/"))
                     or (redirect and u.path.startswith("/packages/"))))
    except ValueError:
        return False


def parse_response(buf):
    settings = {}
    for number, value in fields(buf):
        if number != 5 or not isinstance(value, bytes):
            continue
        pair = dict(fields(value))
        key, val = pair.get(1), pair.get(2)
        if not isinstance(key, bytes) or not isinstance(val, bytes):
            continue
        name = key.decode("utf-8", "replace")
        if name not in {"update_url", "update_title", "update_description", "update_size"}:
            continue
        value = val.decode("utf-8", "replace").strip()
        if name in settings and settings[name] != value:
            raise ValueError("conflicting OTA response settings")
        settings[name] = value
    if not settings.get("update_url"):
        return None
    if not valid_url(settings["update_url"]):
        raise ValueError("invalid OTA URL")
    return settings


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PackageRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not valid_url(newurl, redirect=True):
            raise ValueError("unexpected package redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check(device):
    fp = device["fingerprint"]
    parts = fingerprint_parts(fp)
    req = urllib.request.Request(ENDPOINT, data=request_body(fp), headers={
        "Content-Type": "application/x-protobuffer", "Content-Encoding": "gzip",
        "Accept-Encoding": "gzip", "User-Agent": f"Dalvik/2.1.0 (Linux; U; Android {parts[3]}; {device['model']} Build/{parts[4]})",
    })
    opener = urllib.request.build_opener(NoRedirect())
    for attempt in range(2):
        try:
            with opener.open(req, timeout=20) as resp:
                raw = resp.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise ValueError("response too large")
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                        raw = gz.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise ValueError("expanded response too large")
                return parse_response(raw)
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt:
                raise
            time.sleep(3)
    return None


class RemoteZip(io.RawIOBase):
    """Seekable bounded HTTP range reader, never downloads the whole firmware."""
    def __init__(self, url):
        if not valid_url(url):
            raise ValueError("invalid package URL")
        self.url, self.pos, self.total, self.budget = url, 0, None, 8 * 1024 * 1024
        self.opener = urllib.request.build_opener(PackageRedirect())
        self._range(0, 0)

    def _range(self, start, end):
        num = end - start + 1
        if num <= 0 or num > self.budget:
            raise ValueError("metadata read budget exceeded")
        req = urllib.request.Request(self.url, headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"})
        with self.opener.open(req, timeout=15) as response:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
            if response.status != 206 or not match:
                raise ValueError("package server did not honor byte range")
            a, b, total = map(int, match.groups())
            if (a, b) != (start, end) or total <= b or (self.total is not None and self.total != total):
                raise ValueError("inconsistent range")
            self.total = total
            content = response.read(num + 1)
            if len(content) != num:
                raise ValueError("invalid response length")
            self.budget -= num
            return content

    def seekable(self): return True
    def readable(self): return True
    def tell(self): return self.pos

    def seek(self, offset, whence=0):
        pos = offset if whence == 0 else self.pos + offset if whence == 1 else self.total + offset
        if pos < 0:
            raise ValueError("negative seek")
        self.pos = pos
        return pos

    def read(self, n=-1):
        n = min(self.total - self.pos, n if n >= 0 else self.total)
        if n <= 0:
            return b""
        data = self._range(self.pos, self.pos + n - 1)
        self.pos += n
        return data


def classify_metadata(metadata):
    if metadata.get("pre-build") or metadata.get("pre-build-incremental"):
        return "incremental"
    return "unknown"  # Absence of source constraints does not prove a full firmware.


def package_metadata(url):
    with RemoteZip(url) as remote:
        with zipfile.ZipFile(remote) as archive:
            info = archive.getinfo("META-INF/com/android/metadata")
            if info.file_size > 128 * 1024:
                raise ValueError("metadata too large")
            with archive.open(info) as f:
                raw = f.read(128 * 1024 + 1)
            if len(raw) > 128 * 1024:
                raise ValueError("metadata too large")
            keys = {"pre-build", "pre-build-incremental", "post-build", "post-build-incremental", "post-timestamp", "ota-type", "pre-device"}
            meta = {}
            for line in raw.decode("utf-8", "replace").splitlines():
                name, sep, value = line.partition("=")
                if sep and name in keys:
                    meta[name] = value
            return meta, remote.total


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def load_json(path, fallback):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else fallback


def single_line(s):
    return " ".join(str(s or "").split())


def probe(device):
    result = check(device)
    if not result:
        return None
    url = result["update_url"]
    item = {**device, "url": url, "title": single_line(result.get("update_title")) or "OTA available",
            "size": single_line(result.get("update_size")), "changelog": result.get("update_description", "")[:12000],
            "packageType": "unknown", "metadata": {}}
    try:
        meta, length = package_metadata(url)
        item.update(metadata=meta, packageType=classify_metadata(meta), sizeBytes=length)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        pass
    return item


def next_fingerprint(item):
    target = item.get("metadata", {}).get("post-build")
    if not target:
        return None
    try:
        old_parts = fingerprint_parts(item["fingerprint"])
        new_parts = fingerprint_parts(target)
        if old_parts[:3] == new_parts[:3] and target != item["fingerprint"]:
            return target
    except ValueError:
        pass
    return None


def device_key(item):
    return item["codename"] + "|" + item["region"]


def record_id(record):
    return hashlib.sha256((record["codename"] + "|" + record["region"] + "|" + record["url"]).encode()).hexdigest()


def announce(item, token, chat_id):
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("invalid BOT_TOKEN format")
    message = "\n".join([item["model"] + " (" + item["codename"] + ")", "Region: " + item["region"],
                         "Build: " + item["title"], "Size: " + (item["size"] or "Unknown"),
                         "Package: " + item["packageType"], item["url"],
                         item["changelog"][:1800], "@tecnonamanupdate"])
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": message[:4000], "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage", data=body)
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as resp:
            if not json.loads(resp.read(65536)).get("ok"):
                raise RuntimeError("Telegram rejected message")
    except (OSError, ValueError, RuntimeError):
        raise RuntimeError("Telegram send failed") from None


def main():
    p = argparse.ArgumentParser(description="Transsion OTA monitor")
    p.add_argument("-d", "--config-dir", default="configs")
    p.add_argument("-c", "--config")
    p.add_argument("--device")
    p.add_argument("--region")
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--timeout", type=int, default=1800, help="overall probe budget in seconds")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--skip-telegram", action="store_true")
    p.add_argument("--output", default="data/updates.json")
    args = p.parse_args()
    config = Path(args.config or (Path(args.config_dir) / "devices.json"))
    rows = load_json(config, {})["devices"]
    rows = [r for r in rows if (not args.device or r["codename"].lower() == args.device.lower())
            and (not args.region or r["region"] == args.region.upper())]
    if not rows:
        p.error("no matching devices")
    path = Path(args.output)
    db = load_json(path, {"schemaVersion": 1, "updates": [], "notified": []})
    records = {record_id(r): r for r in db["updates"]}
    cursors = db.setdefault("fingerprints", {})
    for row in rows:
        target = cursors.get(device_key(row))
        if target:
            try:
                if fingerprint_parts(target)[:3] == fingerprint_parts(row["fingerprint"])[:3]:
                    row["fingerprint"] = target
            except ValueError:
                pass
    failures = 0
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(args.jobs, 8)))
    futures = {pool.submit(probe, item): item for item in rows}
    try:
        for future in concurrent.futures.as_completed(futures, timeout=args.timeout):
            device = futures[future]
            try:
                item = future.result()
            except Exception as exc:
                failures += 1
                print(f"Probe error {device['codename']} {device['region']}: {type(exc).__name__}", flush=True)
                continue
            if not item:
                print(f"No OTA offered: {device['codename']} {device['region']}", flush=True)
                continue
            print(f"Device: {item['model']} ({item['codename']})\nRegion: ({item['region']})\nBuild: {item['fingerprint']}\nNew OTA update found: {item['title']}\nSize: {item['size']}\nURL: {item['url']}", flush=True)
            target = next_fingerprint(item)
            if target and not any(r["fingerprint"] == target and device_key(r) == device_key(item)
                                  for r in records.values()):
                cursors[device_key(item)] = target
            records[record_id(item)] = item
    except TimeoutError:
        failures += 1
        print("Probe budget exceeded; preserving partial results.")
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    db["updates"] = sorted(records.values(), key=record_id)
    if not args.dry_run:
        atomic_json(path, db)
        token = os.environ.get("BOT_TOKEN", "")
        chat = os.environ.get("CHAT_ID") or "@tecnonamanupdate"
        if token and not args.skip_telegram:
            announced = set(db["notified"])
            known_titles = set(load_json(Path("data/previous_titles.json"), []))
            pending = [r for r in db["updates"] if record_id(r) not in announced and r["title"] not in known_titles]
            for item in pending[:10]:
                try:
                    announce(item, token, chat)
                except RuntimeError:
                    failures += 1
                    print("Telegram send failed; will retry next run.")
                    break
                announced.add(record_id(item))
                db["notified"] = sorted(announced)
                atomic_json(path, db)
                time.sleep(1)
        elif not args.skip_telegram:
            print("BOT_TOKEN missing; catalog saved, Telegram disabled.")
    print(f"Probed {len(rows)} configured target(s); {failures} error(s); {len(records)} catalog record(s).")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
