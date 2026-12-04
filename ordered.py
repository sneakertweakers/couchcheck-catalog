"""Optional ordering and search assets consumed by Catalog 2.1."""
import math
from collections import defaultdict
from datetime import date


def recommendation(show, today):
    row = show["core"]
    premiere, ended = row[2], row[3]
    year = date.fromisoformat(today).year
    age = max(0, year - int(premiere[:4])) if premiere and premiere <= today else None
    rating = row[8] if row[8] is not None else 6
    return (math.log1p(show["weight"]) * 11 + max(0, rating - 4) * 4
            + (max(0, 19 - age * 3) if age is not None else 0)
            + (8 if row[5] in ("Running", "In Development") and age is not None else 0)
            + (4 if ended and ended[:4] == str(year) else 0)
            + sum(2 for field in (row[9], row[4], row[10] or row[11], premiere) if field))


def ordering_indexes(ranked, today, asset, words, platforms):
    scopes = defaultdict(list)
    channels_by_show = {}
    for show in ranked:
        row = show["core"]
        channels = [(kind, chan[0], chan[1].strip().lower()) for kind, chan in
                    zip(("network", "web-channel"), row[10:12]) if chan and chan[1]]
        names = {name for _, _, name in channels}
        identities = {f"{kind}:{cid}" for kind, cid, _ in channels}
        matched = {key for key, platform in platforms.items()
                   if identities.intersection(platform["channels"]) or
                   names.intersection(name.lower() for name in platform["maze"])}
        channels_by_show[row[0]] = names | {f"platform:{key}" for key in matched}
        scopes["all"].append(row)
        for genre in row[4]:
            scopes[f"genre:{genre}"].append(row)
        for key in matched:
            scopes[f"platform:{key}"].append(row)
    normalized = {row[0]: " ".join(words(row[1])) for row in scopes["all"]}
    score = {
        "recommended": None,
        "newest": lambda row: (row[2] is None, -int((row[2] or "0000-00-00").replace("-", "")), row[0]),
        "oldest": lambda row: (row[2] is None, row[2] or "", row[0]),
        "rated": lambda row: (row[8] is None, -(row[8] or 0), row[0]),
        "alphabetical": lambda row: (normalized[row[0]], row[0]),
    }
    network_names = sorted(set().union(*channels_by_show.values()))
    network_ids = {name: index for index, name in enumerate(network_names)}
    directories = {}
    for scope, rows in scopes.items():
        indexes = {}
        for order, key in score.items():
            ordered = sorted(rows, key=key) if key else rows
            pages = []
            for start in range(0, len(ordered), 360):
                chunk = ordered[start:start + 360]
                dates = [row[2] for row in chunk if row[2]]
                pages.append([asset(chunk), sorted({g for row in chunk for g in row[4]}),
                              sorted({network_ids[name] for row in chunk for name in channels_by_show[row[0]]}),
                              min(dates, default=None), max(dates, default=None)])
            indexes[order] = asset(pages)
        directories[scope] = indexes
    return asset({"networks": network_names, "scopes": directories})


def search_documents(prefix, rows, ranks, shows):
    docs = defaultdict(list)
    for offset, (ident, normalized) in enumerate(rows):
        core = shows[str(ident)]["core"]
        # Match title documents without downloading poster or channel data.
        entry = [ident, normalized, offset // 240 if len(rows) > 64 else 0,
                 ranks[ident], core[2], core[5] == "Running"]
        docs[prefix].append(entry)
        if len(prefix) == 2:
            extended = {word[:length] for word in normalized.split() if word.startswith(prefix)
                        for length in (3, 4) if len(word) >= length}
            for key in sorted(extended):
                docs[key].append(entry)
    return docs
