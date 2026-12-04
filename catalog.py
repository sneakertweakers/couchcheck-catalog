#!/usr/bin/env python3
"""Build the standalone, attributed TVmaze catalog with Python's standard library."""
import argparse
import gzip
import hashlib
import html
import json
import os
import re
import tempfile
import time
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from ordered import ordering_indexes, recommendation, search_documents

API = "https://api.tvmaze.com"
WIDTH = 256
ATTRIBUTION = {
    "name": "TVmaze", "url": "https://www.tvmaze.com",
    "license": "CC BY-SA 4.0", "licenseUrl": "https://creativecommons.org/licenses/by-sa/4.0/",
    "changes": "Selected fields, normalized summaries and verified premiere records by CouchCheck.",
}
TYPES_AS_GENRES = {"Reality", "Documentary", "Animation"}
RETRYABLE_SERVER_ERRORS = (500, 502, 503, 504)


def payload(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")


def atom(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(data)
        name = temp.name
    try:
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def blank():
    return {"schema": 1, "next": 0, "sweep": 0, "complete": False, "cycle": 0,
            "watermark": 0, "queue": [], "shows": {}, "pilots": {}}


def load(path):
    if not path.exists():
        return blank()
    state = json.loads(gzip.decompress(path.read_bytes()))
    if state.get("schema") != 1 or not isinstance(state.get("shows"), dict) or not isinstance(state.get("pilots"), dict):
        raise ValueError("Unsupported catalog checkpoint")
    return state


def save(path, state):
    atom(path, gzip.compress(payload(state), compresslevel=6, mtime=0))


class BudgetReached(Exception):
    pass


class TVmaze:
    def __init__(self, limit, seconds=0.60):
        self.remaining = limit
        self.seconds = seconds
        self.last = 0

    def get(self, path):
        for attempt in range(4):
            if self.remaining <= 0:
                raise BudgetReached()
            self.remaining -= 1
            time.sleep(max(0, self.seconds - (time.monotonic() - self.last)))
            self.last = time.monotonic()
            try:
                req = Request(API + path, headers={"User-Agent": "CouchCheck-Catalog/1.0 (+https://couchcheck.sneakertweakers.us/support)",
                                                     "Accept-Encoding": "gzip"})
                with urlopen(req, timeout=20) as res:
                    data = res.read(4_000_001)
                    if len(data) > 4_000_000:
                        raise ValueError("Unexpected provider response size")
                    return json.loads(gzip.decompress(data) if res.headers.get("Content-Encoding") == "gzip" else data)
            except HTTPError as exc:
                exc.close()
                if exc.code == 404:
                    return None
                if exc.code not in (429, *RETRYABLE_SERVER_ERRORS) or attempt == 3:
                    raise
                retry = exc.headers.get("Retry-After", "")
                if retry.isdigit() and int(retry) > 90:
                    raise
                delay = int(retry) if retry.isdigit() else 0
            except (URLError, TimeoutError):
                if attempt == 3:
                    raise
                delay = 0
            time.sleep(max(delay, 5 * (2 ** attempt)))


def text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def day(value):
    try:
        return date.fromisoformat(value).isoformat() if isinstance(value, str) and len(value) == 10 else None
    except ValueError:
        return None


def numeric(value):
    return value if type(value) is int and value > 0 else None


def channel(value):
    if not isinstance(value, dict):
        return None
    country = value.get("country") or {}
    return [numeric(value.get("id")), text(value.get("name")), text(country.get("code")), text(country.get("timezone"))]


def poster(value):
    if not isinstance(value, str):
        return None
    parsed = urlparse(value)
    return value if parsed.scheme == "https" and parsed.netloc == "static.tvmaze.com" else None


def normalize(raw):
    sid, title = numeric(raw.get("id")), text(raw.get("name"))
    if not sid or not title:
        raise ValueError("Invalid TVmaze show identity")
    genres = sorted(set(g for g in (raw.get("genres") or []) if isinstance(g, str) and g))
    kind = text(raw.get("type"))
    if kind in TYPES_AS_GENRES and kind not in genres:
        genres.append(kind)
    synopsis = html.unescape(raw.get("summary") or "")
    synopsis = re.sub(r"<(script|style)\b[^>]*>[\s\S]*?</\1\s*>", "", synopsis, flags=re.I)
    synopsis = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", synopsis)).strip()[:1400]
    # Bound ASCII wire expansion as well as character count for multilingual summaries.
    while len(payload(synopsis)) > 2400:
        synopsis = synopsis[:len(synopsis) // 2]
    image = raw.get("image") or {}
    rating = (raw.get("rating") or {}).get("average")
    rating = rating if type(rating) in (int, float) and 0 <= rating <= 10 else None
    row = [sid, title, day(raw.get("premiered")), day(raw.get("ended")), genres, text(raw.get("status")), kind,
           numeric(raw.get("averageRuntime")), rating, poster(image.get("medium")), channel(raw.get("network")),
           channel(raw.get("webChannel")), text(raw.get("language"))]
    return {"core": row, "synopsis": synopsis, "updated": numeric(raw.get("updated")) or 0,
            "weight": numeric(raw.get("weight")) or 0}


def put(state, raw, force_pilot=False):
    show = normalize(raw)
    key = str(show["core"][0])
    old = state["shows"].get(key)
    if old and old["updated"] > show["updated"]:
        return
    state["shows"][key] = show
    if (force_pilot or old and old["updated"] < show["updated"]) and key in state["pilots"]:
        # Retain the last verified value until the recheck succeeds.
        state["pilots"][key]["due"] = 0


def remove(state, key):
    state["shows"].pop(key, None)
    state["pilots"].pop(key, None)


def ingest_index(state, get, checkpoint):
    while not state["complete"]:
        index = state["next"]
        rows = get(f"/shows?page={index}")
        if rows is None:
            if index == 0:
                raise ValueError("TVmaze returned an empty initial index")
            state["complete"] = True
            checkpoint()
            break
        if not isinstance(rows, list):
            raise ValueError("Invalid index page")
        for row in rows:
            put(state, row)
        state["next"] += 1
        if state["next"] % 12 == 0:
            checkpoint()


def ingest_changes(state, get, checkpoint, now, changes=360, sweep=3):
    if not state["complete"]:
        raise ValueError("Finish the initial show index before daily sync")
    # Revisit the last index page because the index and updates endpoint have different cache clocks.
    for index in range(max(0, state["next"] - 1), max(0, state["next"] - 1) + 4):
        rows = get(f"/shows?page={index}")
        if rows is None:
            break
        for row in rows:
            put(state, row)
        state["next"] = max(state["next"], index + 1)
        checkpoint()
    previous = state["watermark"]
    if not state["queue"]:
        age = now - previous
        period = "?since=week" if previous and age < 6 * 86400 else "?since=month" if not previous or age < 25 * 86400 else ""
        changed = get("/updates/shows" + period)
        if not isinstance(changed, dict):
            raise ValueError("Invalid show updates feed")
        state["queue"] = sorted([[ts, key] for key, ts in changed.items() if key.isdecimal() and type(ts) is int
                                 and (key not in state["shows"] or state["shows"][key]["updated"] < ts)])
        state["watermark"] = now
        checkpoint()
    for _, key in state["queue"][:changes]:
        row = get(f"/shows/{key}")
        if row is None:
            remove(state, key)
        else:
            put(state, row, force_pilot=True)
        state["queue"].pop(0)
        if not len(state["queue"]) % 25:
            checkpoint()
    for _ in range(sweep):
        index = state["sweep"] % state["next"]
        rows = get(f"/shows?page={index}")
        if rows is not None:
            ids = {str(row["id"]) for row in rows}
            old_ids = [key for key in state["shows"] if int(key) // 250 == index and key not in ids]
            for key in old_ids:
                # The show index is cached for up to a day. Confirm deletion at the show endpoint.
                if get(f"/shows/{key}") is None:
                    remove(state, key)
            for row in rows:
                put(state, row)
        state["sweep"] += 1
        checkpoint()


def priority(show):
    row = show["core"]
    return (show["weight"] + (row[8] or 0) * 9 + (16 if row[7] and row[7] <= 35 else 0)
            + (12 if row[9] else 0))


def backfill(state, get, checkpoint, now, limit):
    if not state["complete"]:
        raise ValueError("Finish the initial show index before premiere verification")
    ranked = sorted(state["shows"], key=lambda k: (-priority(state["shows"][k]), int(k)))
    due = [k for k in ranked if k not in state["pilots"] or state["pilots"][k]["due"] <= now]
    grouped = defaultdict(list)
    for key in due:
        genres = state["shows"][key]["core"][4]
        grouped[genres[0] if genres else ""].append(key)
    # Reserve one position in each four for aging ID order. This prevents new or retried
    # high-ranked titles from starving the rest of the catalog.
    by_id = iter(sorted(due, key=lambda k: (k in state["pilots"], int(k))))
    preferred = iter(k for group in zip_longest_columns(grouped.values()) for k in group)
    used = set()
    deferred = consecutive_failures = 0
    for index in range(min(limit, len(due))):
        order = by_id if (index + state["cycle"]) % 4 == 3 else preferred
        key = next((k for k in order if k not in used), None)
        if key is None:
            key = next((k for k in by_id if k not in used), None)
        if key is None:
            break
        used.add(key)
        try:
            raw = get(f"/shows/{key}/episodebynumber?season=1&number=1")
        except (URLError, TimeoutError) as error:
            if isinstance(error, HTTPError) and error.code not in RETRYABLE_SERVER_ERRORS:
                raise
            deferred += 1
            consecutive_failures += 1
            if consecutive_failures >= 3:
                print("Stopped after three consecutive premiere lookup failures.")
                raise
            continue
        consecutive_failures = 0
        pilot = None
        if raw and numeric(raw.get("id")) and raw.get("season") == 1 and raw.get("number") == 1 and raw.get("type") == "regular":
            stamp = text(raw.get("airstamp"))
            if stamp:
                try:
                    parsed = datetime.fromisoformat(stamp)
                    stamp = stamp if parsed.tzinfo else None
                except ValueError:
                    stamp = None
            pilot = [raw["id"], text(raw.get("name")) or "Untitled episode", day(raw.get("airdate")), stamp,
                     numeric(raw.get("runtime")), text(raw.get("airtime"))]
        due = now + (180 if pilot and (pilot[2] or pilot[3]) and pilot[4] else 21) * 86400
        state["pilots"][key] = {"record": pilot, "due": due}
        if index % 25 == 24:
            checkpoint()
    state["cycle"] += 1
    checkpoint()
    if deferred:
        print(f"Deferred {deferred} failed premiere lookups for a later run.")


def zip_longest_columns(groups):
    from itertools import zip_longest
    return ([item for item in row if item is not None] for row in zip_longest(*groups))


def folded(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value.lower()) if not unicodedata.category(c).startswith("M"))


def words(value):
    return re.findall(r"[^\W_]+", folded(value))


def build(state, output, keep_previous=False):
    if not state["complete"] or not state["shows"]:
        raise ValueError("A public snapshot requires a complete show index")
    def asset(data):
        data = payload(data)
        if len(data) > 1_000_000:
            raise ValueError("A catalog asset exceeds the 1 MB mobile budget")
        digest = hashlib.sha256(data).hexdigest()
        path = output / "catalog" / f"{digest}.json"
        if not path.exists():
            atom(path, data)
        return {"sha256": digest, "bytes": len(data)}

    today = datetime.now(timezone.utc).date().isoformat()
    definitions = json.loads(Path(__file__).with_name("platforms.json").read_text(encoding="utf-8"))
    recommended = sorted(state["shows"].values(), key=lambda show: (-recommendation(show, today), show["core"][0]))
    ranks = {show["core"][0]: index for index, show in enumerate(recommended)}
    parts, prefixes = defaultdict(list), defaultdict(list)
    for key, show in state["shows"].items():
        row = show["core"]
        parts[row[0] // WIDTH].append((key, show))
        tokens = words(row[1])
        # First-character entries support one-character search without requesting every bucket.
        buckets = {word[:length] for word in tokens for length in (1, 2)}
        for prefix in buckets:
            prefixes[prefix].append([row[0], " ".join(tokens)])
    descriptors = []
    for part, indexed in sorted(parts.items()):
        indexed.sort(key=lambda pair: int(pair[0]))
        rows = [show["core"] for _, show in indexed]
        pilots = [[int(key), state["pilots"][key]["record"]] for key, _ in indexed if key in state["pilots"]]
        summaries = [[int(key), show["synopsis"]] for key, show in indexed if show["synopsis"]]
        minutes = [record[4] for _, record in pilots if record and record[4] and record[2]]
        genre_coverage = {}
        pilot_by_id = dict(pilots)
        for row in rows:
            record = pilot_by_id.get(row[0])
            dated = bool(record and record[2])
            runtime = record[4] if dated else None
            for genre in row[4]:
                counts = genre_coverage.setdefault(genre, [0, 0, 0, None])
                counts[0] += 1
                counts[1] += dated
                if runtime:
                    counts[2] += 1
                    counts[3] = min(counts[3], runtime) if counts[3] else runtime
        dates = [row[2] for row in rows if row[2]]
        genres = sorted({genre for row in rows for genre in row[4]})
        networks = sorted({chan[1] for row in rows for chan in row[10:12] if chan and chan[1]})
        descriptors.append([part, asset(rows), asset(pilots), asset(summaries), genres, networks,
                            min(dates, default=None), max(dates, default=None), min(minutes, default=None),
                            len(rows), sum(bool(record and record[2]) for _, record in pilots),
                            len(minutes), max(priority(show) for _, show in indexed), genre_coverage])
    descriptors.sort(key=lambda part: (-part[12], part[0]))
    # Use one vocabulary for the directory. The full index repeats thousands of
    # original channels across partitions, which can exceed a single mobile file.
    genres = sorted({genre for part in descriptors for genre in part[4]})
    channels = sorted({channel for part in descriptors for channel in part[5]})
    genre_ids = {value: index for index, value in enumerate(genres)}
    channel_ids = {value: index for index, value in enumerate(channels)}
    directory = {
        "genres": genres, "networks": channels,
        "parts": [[*part[:4], [genre_ids[g] for g in part[4]], [channel_ids[n] for n in part[5]], *part[6:13],
                   [[genre_ids[g], *counts] for g, counts in sorted(part[13].items())]] for part in descriptors],
    }
    # Keep rare network names in the per-partition directory. Store large title indexes separately.
    title_directory = {}
    search_directory = {}
    search_small, search_count = {}, 0
    def flush_search():
        if search_small:
            ref = asset(search_small)
            for key in search_small:
                search_directory[key] = [ref]
            search_small.clear()
    small, count = {}, 0
    def title_asset(entries):
        ids = sorted({row[0] for values in entries.values() for row in values})
        # A title page includes lightweight show rows, so rendering results never
        # triggers one network request for every matching show's ID partition.
        return asset({"entries": entries, "rows": [state["shows"][str(sid)]["core"] for sid in ids]})
    def flush_small():
        if small:
            ref = title_asset(small)
            for key in small:
                title_directory[key] = [ref]
            small.clear()
    for prefix, index_rows in sorted(prefixes.items()):
        index_rows.sort(key=lambda row: (row[1], row[0]))
        if len(index_rows) > 64:
            title_directory[prefix] = [title_asset({prefix: index_rows[offset:offset + 240]}) for offset in range(0, len(index_rows), 240)]
        else:
            if count + len(index_rows) > 420:
                flush_small()
                count = 0
            small[prefix] = index_rows
            count += len(index_rows)
        for key, documents in search_documents(prefix, index_rows, ranks, state["shows"]).items():
            if len(documents) > 1000:
                search_directory[key] = [asset(documents[offset:offset + 3000])
                                         for offset in range(0, len(documents), 3000)]
                continue
            if search_count + len(documents) > 1000:
                flush_search()
                search_count = 0
            search_small[key] = documents
            search_count += len(documents)
    flush_small()
    flush_search()
    # Prefix references are loaded independently from the startup manifest.
    title_groups = defaultdict(dict)
    for prefix, refs in title_directory.items():
        title_groups[hashlib.sha256(prefix[0].encode("utf-8")).hexdigest()[:2]][prefix] = refs
    title = {key: asset(value) for key, value in title_groups.items()}
    search_groups = defaultdict(dict)
    for prefix, refs in search_directory.items():
        search_groups[hashlib.sha256(prefix[0].encode("utf-8")).hexdigest()[:2]][prefix] = refs
    by_rank = sorted(state["shows"].values(), key=lambda s: (-priority(s), s["core"][0]))
    recent = sorted((s for s in by_rank if s["core"][2] and s["core"][2] <= today),
                    key=lambda s: s["core"][2], reverse=True)
    starter = asset({"featured": [s["core"] for s in by_rank[:24]],
                     "recent": [s["core"] for s in recent[:24]]})
    body = {"schema": 1, "attribution": ATTRIBUTION, "width": WIDTH, "starter": starter,
            "directory": asset(directory), "title": title,
            "browse": ordering_indexes(recommended, today, asset, words, definitions),
            "orderedStarter": asset({"featured": [s["core"] for s in recommended[:24]],
                                     "recent": [s["core"] for s in recent[:24]]}),
            "search": {key: asset(value) for key, value in search_groups.items()},
            "premiereOrder": asset([show["core"][0] for show in recommended
                                    if state["pilots"].get(str(show["core"][0]), {}).get("record")]),
            "coverage": {"indexComplete": state["complete"], "shows": len(by_rank),
                         "premieres": sum(part[10] for part in descriptors), "runtimes": sum(part[11] for part in descriptors),
                         "checked": len(state["shows"].keys() & state["pilots"].keys())}}
    manifest = {**body, "version": hashlib.sha256(payload(body)).hexdigest(),
                "generatedAt": datetime.now(timezone.utc).isoformat()}
    active = output / "manifest.json"
    if sum(p.is_file() for p in output.rglob("*")) + 4 > 20_000:
        raise ValueError("Free static asset count would be exceeded")
    if keep_previous and active.exists():
        atom(output / "manifest.previous.json", active.read_bytes())
    atom(active, payload(manifest))
    atom(output / "_headers", b"/manifest*.json\n  Cache-Control: no-cache\n/catalog/*\n  Cache-Control: public, max-age=31536000, immutable\n")
    atom(output / "index.html", b"<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><title>CouchCheck Catalog</title><h1>CouchCheck Catalog</h1><p>Public television metadata from <a href=\"https://www.tvmaze.com/\">TVmaze</a>, normalized by CouchCheck under <a href=\"https://creativecommons.org/licenses/by-sa/4.0/\">CC BY-SA 4.0</a>.</p><p><a href=\"/manifest.json\">Current snapshot</a></p></html>")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("index", "backfill", "daily", "build", "check"))
    parser.add_argument("--state", type=Path, default=Path("state/checkpoint.json.gz"))
    parser.add_argument("--output", type=Path, default=Path("dist"))
    parser.add_argument("--requests", type=int, default=600)
    parser.add_argument("--keep-previous", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.requests <= 3600:
        parser.error("Requests must be between 1 and 3600 per resumable run")
    state = load(args.state)
    if args.action == "check":
        if not args.state.is_file():
            raise ValueError("Checkpoint missing")
        if state["next"] < 0 or state["complete"] and (not state["next"] or not state["shows"]):
            raise ValueError("Invalid catalog checkpoint cursor")
        pending = len(state["shows"].keys() - state["pilots"].keys())
        print(f"shows={len(state['shows'])} indexComplete={state['complete']} premierePending={pending}")
        return
    if args.action == "build":
        print(json.dumps(build(state, args.output, args.keep_previous)["coverage"]))
        return
    client = TVmaze(args.requests)
    now = int(time.time())
    def checkpoint():
        save(args.state, state)

    try:
        if args.action == "index":
            ingest_index(state, client.get, checkpoint)
        elif args.action == "backfill":
            backfill(state, client.get, checkpoint, now, args.requests)
        else:
            ingest_changes(state, client.get, checkpoint, now, changes=max(1, args.requests // 2))
            backfill(state, client.get, checkpoint, now, client.remaining)
    except BudgetReached:
        print("Request budget reached. Saved work will resume from the checkpoint.")
    finally:
        checkpoint()
    print(f"shows={len(state['shows'])} premiere_checks={len(state['pilots'])} indexComplete={state['complete']}")


if __name__ == "__main__":
    main()
