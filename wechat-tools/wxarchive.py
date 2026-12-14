"""Read existing offline exports and publish completed incremental updates."""
import datetime
import hashlib
import filecmp
import json
import os
from pathlib import Path
import re
import shutil
import stat
import uuid

import wxcore


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def linked(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 1024)


def candidates(base, filename):
    entries = []
    for folder in Path(base).iterdir():
        if folder.name.startswith(".") or linked(folder) or not folder.is_dir():
            continue
        manifest = folder / filename
        if manifest.is_file() and not linked(manifest):
            entries.append((manifest.stat().st_mtime_ns, folder))
    return sorted(entries, reverse=True)


def snapshot(folder, stage):
    # Reject junctions as well as symlinks before recursively copying an archive.
    for parent, dirs, files in os.walk(folder):
        if any(linked(Path(parent, name)) for name in dirs + files):
            raise ValueError(f"导出目录含链接，已跳过合并：{parent}")
    shutil.copytree(folder, stage, dirs_exist_ok=True)


def select_existing(matches, chooser):
    if len(matches) == 1:
        return matches[0]
    folders = [entry[1] for entry in matches]
    if chooser is None:
        raise ValueError("有多个可补档目录，请选择目标：" + "、".join(p.name for p in folders))
    chosen = chooser(folders)
    if chosen not in folders:
        raise ValueError("未选择覆盖导出的目标目录，本次跳过。")
    return matches[folders.index(chosen)]


def complete_stage(folder, stage, cancel=None):
    """Fill a finished partial export with unchanged files, immediately before publication."""
    stage = Path(stage)
    for parent, dirs, files in os.walk(folder, onerror=_raise_walk_error):
        if cancel and cancel.is_set():
            return False
        parent = Path(parent)
        target = stage / parent.relative_to(folder)
        target.mkdir(exist_ok=True)
        for name in dirs + files:
            if linked(parent / name):
                raise ValueError(f"归档中存在链接，无法覆盖：{parent / name}")
        for name in files:
            if cancel and cancel.is_set():
                return False
            dest = target / name
            if not dest.exists():
                try:
                    os.link(parent / name, dest)
                except OSError:
                    shutil.copy2(parent / name, dest)
    return True


def _raise_walk_error(error):
    raise error


def require_overwrite_dates(since, until):
    if since is None or until is None or since > until:
        raise ValueError("覆盖导出需要填写有效的起始日期和结束日期（含首尾两天）。")


def separate_media(folder, stage):
    """Keep both files when a renderer reuses an old media name for different bytes."""
    renamed = {}
    for path in list((stage / "media").rglob("*")):
        rel = path.relative_to(stage)
        old = folder / rel
        if not path.is_file() or not old.is_file() or filecmp.cmp(old, path, shallow=False):
            continue
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        dest = stage / "media" / "versions" / (digest + path.suffix)
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, dest)
        renamed[rel.as_posix()] = dest.relative_to(stage).as_posix()
    return renamed


def remap_export(value, renamed):
    if not renamed:
        return value
    if isinstance(value, dict):
        return {k: remap_export(v, renamed) for k, v in value.items()}
    if isinstance(value, list):
        return [remap_export(v, renamed) for v in value]
    if isinstance(value, str):
        if value in renamed:
            return renamed[value]
        return re.sub(r'(?<=")media/[^"]+(?=")', lambda m: renamed.get(m[0], m[0]), value)
    return value


def dated_destination(folder, date_range):
    base = re.sub(r"_(?:[0-9]{8}-[0-9]{8}|日期未知)$", "", folder.name)
    dest = folder.with_name(f"{base}_{date_range}")
    serial = 1
    while dest != folder and os.path.lexists(dest):
        serial += 1
        dest = folder.with_name(f"{base}_{serial}_{date_range}")
    return dest


def publish(stage, folder, manifest, version, destination):
    backup = folder.with_name(".previous-" + uuid.uuid4().hex)
    os.rename(folder, backup)
    try:
        if (backup / manifest).stat().st_mtime_ns != version:
            raise RuntimeError("另一项导出已更新此目录，请重试")
        os.rename(stage, destination)
    except BaseException:
        os.rename(backup, folder)
        raise
    shutil.rmtree(backup)


def midnight(timestamp):
    dt = datetime.datetime.fromtimestamp(timestamp)
    return int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def incremental_start(first, last, since, until):
    if since is not None and since < midnight(first):
        return since
    boundary = midnight(last)
    if until is not None and until < boundary:
        return since if since is not None else midnight(first)
    return boundary


def archive_records(folder, meta):
    decoder = json.JSONDecoder()
    if meta["format"] == "single":
        page = (folder / "index.html").read_text(encoding="utf-8")
        start = page.index("<script>window.WX_DATA = ") + len("<script>window.WX_DATA = ")
        records, _ = decoder.raw_decode(page, start)
        yield from records
    else:
        for day in meta["days_meta"]:
            key = day["key"]
            if not re.fullmatch(r"\d{8}", key):
                raise ValueError("聊天日期索引无效")
            data = (folder / "days" / (key + ".js")).read_text(encoding="utf-8")
            rows, _ = decoder.raw_decode(data, data.index("["))
            if len(rows) != day["count"]:
                raise ValueError("聊天日期数据不完整")
            yield from rows


def merge_chat(previous, stage, old, new, options, generated_at, log=None):
    """Merge rendered records, then rebuild every index in the selected format."""
    new = dict(new)
    rows = {}
    checked = set()
    renamed = separate_media(previous, stage) if options.overwrite else {}
    for folder, meta in ((previous, old), (stage, new)):
        count = 0
        occurrences = {}
        for record in archive_records(folder, meta):
            details = record["o"]
            if record["sid"]:
                ident = (record["sid"], details.get("base"), record["t"])
            else:
                ident = (record["id"], record["u"], record["t"], details.get("ss"))
            occurrence = occurrences.get(ident, 0)
            occurrences[ident] = occurrence + 1
            key = (ident, occurrence)
            if options.overwrite and folder == stage:
                checked.add(key)
                record = remap_export(record, renamed)
                saved = rows.get(key)
                label = f"{new['name']} {wxcore.fmt_time(record['t'])} 消息 {record['sid'] or record['id']}"
                if saved:
                    # Keep alternative renderings only when message content or media changed.
                    prior = {k: v for k, v in saved.items() if k not in ("archive_versions", "primary_html")}
                    prior["h"] = saved.get("primary_html", saved["h"])
                    versions = list(saved.get("archive_versions", []))
                    def signature(row):
                        body = re.sub(r' data-ref(?:day|i)="[^"]*"', "", row["h"])
                        return (row["x"], row["o"], row.get("r"), row["k"], body)
                    if signature(prior) != signature(record):
                        if all(signature(v) != signature(prior) for v in versions):
                            versions.append(prior)
                        log.info(f"覆盖导出 · 新旧内容不同，保留旧版本：{label}")
                    versions = [v for v in versions if signature(v) != signature(record)]
                    old_paths = set(re.findall(r'(?:src|href)="(media/[^"]+)"', prior["h"]))
                    new_paths = set(re.findall(r'(?:src|href)="(media/[^"]+)"', record["h"]))
                    improved = prior["o"].get("thumb") and not record["o"].get("thumb") and record["o"].get("img")
                    if (old_paths - new_paths and not improved) or (prior["k"] == "text" and prior["x"] != record["x"]):
                        versions = [v for v in versions if signature(v) != signature(prior)] + [record]
                        record = prior
                    if versions:
                        record["archive_versions"] = versions
                        record["primary_html"] = record["h"]
                        for v in versions:
                            record["h"] += '<details><summary>归档保留的内容</summary>' + v["h"] + '</details>'
                else:
                    log.info(f"覆盖导出 · 新增：{label}")
            rows[key] = record
            count += 1
        if count != meta["count"]:
            raise ValueError("聊天记录数量与索引不一致")
    if options.overwrite:
        for key, row in rows.items():
            if key not in checked and options.since <= row["t"] <= options.until:
                log.info(f"覆盖导出 · 仅见于旧档，已保留：{new['name']} {wxcore.fmt_time(row['t'])} 消息 {row['sid'] or row['id']}")
    ordered = sorted(rows.values(), key=lambda r: (r["t"], r["o"].get("ss") or 0))
    members = {m["id"]: m for m in old["members"] + new["members"]}
    single = new["format"] == "single"
    groups = {}
    targets = {}
    for record in ordered:
        key = "all" if single else record["dk"]
        if not single and not re.fullmatch(r"[0-9]{8}", key):
            raise ValueError("聊天记录的日期无效")
        group = groups.setdefault(key, [])
        sid = record["sid"]
        if sid and (sid not in targets or record["k"] not in ("system", "revoked")):
            targets[sid] = (key, len(group))
        group.append(record)

    days, search, quotes = [], [], {}
    def dump(records):
        return ",\n".join(json.dumps(r, ensure_ascii=False).replace("</", "<\\/") for r in records)

    for key, records in groups.items():
        index = {"d": key, "t": []}
        links_changed = False
        for i, record in enumerate(records):
            ref = record["o"].get("ref") or {}
            sid = str(ref.get("sid") or "")
            if sid:
                quotes.setdefault(sid, []).append([key, i, record["sn"], record["t"],
                                                   (ref.get("text") or "")[:160], record.get("r", 0)])
                if sid in targets:
                    day, offset = targets[sid]
                    pattern = r'data-ref="' + re.escape(sid) + r'"(?: data-refday="[^"]*")?(?: data-refi="\d+")?'
                    body = re.sub(pattern, f'data-ref="{sid}" data-refday="{day}" data-refi="{offset}"', record["h"])
                    links_changed |= body != record["h"]
                    record["h"] = body
            index["t"].append(record["x"])
            if record.get("r"):
                index.setdefault("r", {})[i] = 1
            if "sx" in record:
                index.setdefault("s", {})[i] = record["sx"]
        search.append(index)
        first, last = records[0]["t"], records[-1]["t"]
        days.append(dict(key=key, file="index.html" if single else key + ".html",
                         label="全部消息" if single else wxcore.fmt_day(first), count=len(records),
                         first_time=wxcore.fmt_time(first), last_time=wxcore.fmt_time(last),
                         preview=records[0]["x"][:80], t0=first, t1=last))
        if not single and (not options.overwrite or links_changed or
                           not (last < options.since or first > options.until)):
            (stage / "days" / (key + ".js")).write_text(
                wxcore.day_data_head(key) + dump(records) + wxcore.DAY_DATA_FOOT, encoding="utf-8")
    date_range = f"{wxcore.day_key(ordered[0]['t'])}-{wxcore.day_key(ordered[-1]['t'])}"
    folder = dated_destination(previous, date_range).name
    new.update(folder=folder, entry=folder + "/index.html", days=len(days),
               members=list(members.values()), count=len(ordered), days_meta=days,
               first=days[0]["first_time"], last=days[-1]["last_time"],
               last_short=wxcore.fmt_day_short(ordered[-1]["t"]))
    if single:
        page = wxcore.day_html_head(new, "all", [], len(ordered), generated_at, options.emoji_html,
                                    single=True, defaults=options.defaults, members=new["members"],
                                    self_id=new["self"]) + dump(ordered) + "\n" + wxcore.DAY_HTML_FOOT
    else:
        page = wxcore.continuous_head(new, len(ordered), generated_at, days[0]["key"],
                                      days[-1]["key"], defaults=options.defaults, days_count=len(days),
                                      members=new["members"], self_id=new["self"])
        (stage / "days.js").write_text(wxcore.build_days_js(days), encoding="utf-8")
        (stage / "search.js").write_text(wxcore.build_search_js(search), encoding="utf-8")
    (stage / "quotes.js").write_text(wxcore.build_quotes_js(quotes), encoding="utf-8")
    (stage / "index.html").write_text(page, encoding="utf-8")
    (stage / "session.json").write_text(json.dumps(new, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: v for k, v in new.items() if k != "days_meta"}

