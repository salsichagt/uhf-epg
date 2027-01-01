#!/usr/bin/env python3
import copy
import gzip
import json
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CHANNELS_FILE = ROOT / "channels.txt"
OUT_XML = ROOT / "epg.xml"
OUT_GZ = ROOT / "epg.xml.gz"
STATUS = ROOT / "status.json"

SOURCE_BY_SUFFIX = {
    "us": "https://iptv-epg.org/files/epg-us.xml.gz",
    "uk": "https://iptv-epg.org/files/epg-uk.xml.gz",
    "ca": "https://iptv-epg.org/files/epg-ca.xml.gz",
    "mx": "https://iptv-epg.org/files/epg-mx.xml.gz",
    "au": "https://iptv-epg.org/files/epg-au.xml.gz",
}

PAST_HOURS = 8
FUTURE_DAYS = 3
USER_AGENT = "uhf-favorites-epg/1.1"
DOWNLOAD_TIMEOUT = 300
MAX_ATTEMPTS = 3


def load_ids():
    return {
        line.strip()
        for line in CHANNELS_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def parse_xmltv_time(value):
    if not value:
        return None
    value = value.strip()
    for pattern in ("%Y%m%d%H%M%S %z", "%Y%m%d%H%M %z", "%Y%m%d%H%M%S", "%Y%m%d%H%M"):
        try:
            dt = datetime.strptime(value, pattern)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    return None


def output_id_for(source_id, wanted_ids):
    """Match exact XMLTV IDs, or the preferred @East feed for a base ID."""
    if source_id in wanted_ids:
        return source_id
    if source_id.endswith("@East"):
        base = source_id[:-5]
        if base in wanted_ids:
            return base
    return None


def fetch_relevant_once(url, wanted_ids, window_start, window_end):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    channels = []
    programmes = []

    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as response:
        with gzip.GzipFile(fileobj=response) as stream:
            for _, elem in ET.iterparse(stream, events=("end",)):
                if elem.tag == "channel":
                    source_id = elem.get("id", "")
                    out_id = output_id_for(source_id, wanted_ids)
                    if out_id:
                        item = copy.deepcopy(elem)
                        item.set("id", out_id)
                        channels.append(item)
                    elem.clear()

                elif elem.tag == "programme":
                    source_id = elem.get("channel", "")
                    out_id = output_id_for(source_id, wanted_ids)
                    if out_id:
                        start = parse_xmltv_time(elem.get("start"))
                        stop = parse_xmltv_time(elem.get("stop"))
                        in_window = (
                            start is None
                            or stop is None
                            or (stop >= window_start and start <= window_end)
                        )
                        if in_window:
                            item = copy.deepcopy(elem)
                            item.set("channel", out_id)
                            programmes.append(item)
                    elem.clear()

    return channels, programmes


def fetch_relevant(url, wanted_ids, window_start, window_end):
    last_error = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return fetch_relevant_once(url, wanted_ids, window_start, window_end)
        except Exception as exc:
            last_error = exc
            if attempt == MAX_ATTEMPTS:
                break
            delay = 10 * attempt
            print(
                f"Download/parse attempt {attempt}/{MAX_ATTEMPTS} failed for {url}: "
                f"{exc}. Retrying in {delay}s...",
                flush=True,
            )
            time.sleep(delay)
    raise last_error


def main():
    wanted = load_ids()
    suffixes = sorted({cid.rsplit(".", 1)[-1].lower() for cid in wanted})
    unsupported = sorted(set(suffixes) - set(SOURCE_BY_SUFFIX))
    if unsupported:
        raise SystemExit(f"Unsupported channel suffixes: {', '.join(unsupported)}")

    now = datetime.now(timezone.utc)
    window_start = now - timedelta(hours=PAST_HOURS)
    window_end = now + timedelta(days=FUTURE_DAYS)

    previous = ET.parse(OUT_XML).getroot() if OUT_XML.exists() else ET.Element("tv")
    found_channels = {}
    programmes = []
    per_source = {}

    for suffix in suffixes:
        source_ids = {cid for cid in wanted if cid.lower().endswith("." + suffix)}
        url = SOURCE_BY_SUFFIX[suffix]
        error = None
        try:
            channels, shows = fetch_relevant(url, source_ids, window_start, window_end)
            if not channels or not shows:
                raise ValueError("Empty source feed")
        except Exception as exc:
            error = str(exc)
            print(f"Using cached {suffix} guide: {error}", flush=True)
            channels = [copy.deepcopy(c) for c in previous.findall("channel") if c.get("id") in source_ids]
            shows = []
            for p in previous.findall("programme"):
                if p.get("channel") not in source_ids:
                    continue
                start = parse_xmltv_time(p.get("start"))
                stop = parse_xmltv_time(p.get("stop"))
                if start and stop and stop >= window_start and start <= window_end:
                    shows.append(copy.deepcopy(p))


        for channel in channels:
            found_channels[channel.get("id")] = channel

        programmes.extend(shows)
        per_source[suffix] = {
            "requested_channels": len(source_ids),
            "found_channels": len({c.get("id") for c in channels}),
            "programmes": len(shows),
            "source": url,
            "mode": "cached" if error else "fresh",
            "error": error,
            "coverage_end_utc": max((parse_xmltv_time(p.get("stop")).isoformat() for p in shows if parse_xmltv_time(p.get("stop"))), default=None),
        }

    if not any(s['mode'] == 'fresh' for s in per_source.values()):
        raise SystemExit('All sources failed; preserving existing guide')

    tv = ET.Element(
        "tv",
        {
            "generator-info-name": "UHF Favorites EPG Filter",
            "generator-info-url": "https://iptv-epg.org/",
        },
    )

    tsn_counts = {}
    for n in range(1, 6):
        cid = f"TSN{n}.ca"
        if cid not in wanted:
            continue
        channel = found_channels.get(cid)
        count = sum(p.get("channel") == cid for p in programmes)
        tsn_counts[cid] = count
        if channel is None or not count:
            print(f"::warning::Missing channel or listings for {cid}")
        if channel is None:
            continue
        # Keep upstream names and avoid accumulating aliases on cached builds.
        for name in (f"TSN{n}", f"TSN {n}"):
            for old in channel.findall("display-name"):
                if old.text == name:
                    channel.remove(old)
            alias = ET.Element("display-name")
            alias.text = name
            channel.insert(0, alias)

    for channel_id in sorted(found_channels):
        tv.append(found_channels[channel_id])

    programmes.sort(key=lambda p: (p.get("start", ""), p.get("channel", "")))
    for programme in programmes:
        tv.append(programme)

    ET.indent(tv, space="  ")
    ET.ElementTree(tv).write(OUT_XML, encoding="utf-8", xml_declaration=True)

    with OUT_XML.open("rb") as source, gzip.open(OUT_GZ, "wb", compresslevel=9) as target:
        target.write(source.read())

    missing = sorted(wanted - set(found_channels))
    status = {
        "updated_utc": now.isoformat(),
        "requested_unique_channels": len(wanted),
        "found_channels": len(found_channels),
        "missing_channels": missing,
        "programmes": len(programmes),
        "window_start_utc": window_start.isoformat(),
        "window_end_utc": window_end.isoformat(),
        "epg_xml_bytes": OUT_XML.stat().st_size,
        "epg_gz_bytes": OUT_GZ.stat().st_size,
        "sources": per_source,
        "tsn_programmes": tsn_counts,
        "degraded": any(s["mode"] == "cached" for s in per_source.values()),
    }
    STATUS.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(status, indent=2))


if __name__ == "__main__":
    main()
