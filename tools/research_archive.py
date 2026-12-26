"""将已入库的公开研究证据表合并为可搬移的离线定位记录。"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import tempfile
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tools._utils import read_file, wikilink_refs
from tools.research import brief, citations, current_pages, digest, existing_pages, parse, public_paths, require
from tools.research_evidence import check_evidence, inside
from tools.research_frames import check_folder, fingerprint


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def frame_record(base, name, folder, url):
    path = inside(base, name)
    data = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(data, dict) and isinstance(data.get("source"), dict)
            and data["source"].get("url") == url, "帧表与录像网址不符")
    # Old sheets have no width. Preserve available crop geometry, never local names or captions.
    result = {k: data[k] for k in ("start", "end", "offset", "sampled", "step", "missing",
                                   "columns", "width", "crop", "image_sha256") if k in data}
    result["source"] = {k: data["source"][k] for k in ("url", "sha256") if k in data["source"]}
    for key in ("missing", "columns", "width"):
        if key in result:
            require(type(result[key]) is int and result[key] >= (0 if key == "missing" else 1),
                    f"帧表参数无效 {key}")
    if "crop" in result:
        require(isinstance(result["crop"], str) and re.fullmatch(r"\d+:\d+:\d+:\d+", result["crop"]),
                "帧表裁切参数无效")
    if "step" in result:
        require(type(result["step"]) in (int, float) and 0 < result["step"] < math.inf, "帧表步长无效")
    if "offset" in result:
        require(re.fullmatch(r"(?:\d+:){0,2}\d+(?:\.\d+)?", str(result["offset"])), "帧表起点无效")
    for obj, key in ((result, "image_sha256"), (result["source"], "sha256")):
        if key in obj:
            require(isinstance(obj[key], str) and re.fullmatch(r"[0-9a-fA-F]{64}", obj[key]),
                    "帧表指纹无效")
    image = path.with_suffix(".jpg")
    if image.exists():
        require(not image.is_symlink() and image.is_file()
                and fingerprint(image) == data.get("image_sha256"), f"画面指纹不符 {path.name}")
    token = digest(json.dumps(result, sort_keys=True).encode())
    dest = folder / "frames" / (token + ".json")
    dest.parent.mkdir(exist_ok=True)
    write_json(dest, result)
    return dest.relative_to(folder).as_posix()


def tsv_row(writer, *values):
    """Do not let a public label become a spreadsheet formula or another row."""
    def cell(value):
        s = re.sub(r"[\x00-\x1f\x7f]", " ", str(value))
        return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s
    writer.writerow([cell(v) for v in values])


def export_tables(folder, notes, mapping, frame_hits, methods):
    # Count a link only when it reaches a numbered source rule in this archive.
    by_rule = defaultdict(set)
    sources = {note.source for note in notes}
    for title, path in existing_pages().items():
        if path.parent.name == "concepts":
            category = "concept"
        elif path.parent.name == "syntheses" and title.endswith("-比较"):
            category = "comparison"
        else:
            continue
        for other, key in wikilink_refs(read_file(path)):
            source = Path(other).name
            if source in sources and key:
                by_rule[source, key, category].add(title)

    totals = Counter()
    with (folder / "来源与定位.tsv").open("w", encoding="utf-8-sig", newline="") as loc, \
         (folder / "章节覆盖.tsv").open("w", encoding="utf-8-sig", newline="") as cov:
        index, coverage = (csv.writer(f, delimiter="\t") for f in (loc, cov))
        index.writerow("作品 研究稿 系统 编号 性质 机制 原稿行号 代号 资料类型 原始地址 定位 核对方式 帧时间表 跳转地址 离线方式".split())
        coverage.writerow("作品 研究稿 系统 记录数 入库 明示 观察 比较直引 概念直引 明示编号 观察编号 比较页 概念页".split())
        for note in notes:
            parent = note.fields.get("补充", note.name)
            for section, rules in note.sections.items():
                keys = defaultdict(list)
                compared, concepts = set(), set()
                for rule in rules:
                    keys[rule.kind].append(rule.key)
                    compared.update(by_rule[note.source, rule.key, "comparison"])
                    concepts.update(by_rule[note.source, rule.key, "concept"])
                    for item, (media, link) in zip(rule.refs.split("；"), citations(note.refs, rule.refs)):
                        code, _, locator = item.partition("@")
                        method = methods.get((note.name, code), "manual")
                        portable = next(iter(mapping[note.name].get(code, {})), "manual")
                        frames = "；".join(frame_hits.get((note.name, item), ()))
                        tsv_row(index, parent, note.name, section, rule.key, rule.kind, rule.title,
                                rule.line, code, media, note.refs[code][0], locator, method, frames,
                                link.rpartition("](")[2][:-1], portable)
                flags = [1, int(bool(keys["明示"])), int(bool(keys["观察"])),
                         int(bool(compared)), int(bool(concepts))]
                totals.update(dict(zip(("sections", "explicit", "observed", "comparisons", "concepts"), flags)))
                tsv_row(coverage, parent, note.name, section, len(rules), *flags, " ".join(keys["明示"]),
                        " ".join(keys["观察"]), "；".join(sorted(compared)), "；".join(sorted(concepts)))
    return totals


def archive(manifests, out, game=None):
    check_folder(out)
    require(not out.is_symlink() and not out.exists(), f"输出目录已存在 {out}")
    paths = {p.stem: p for p in public_paths()}
    notes, mapping, hashes, original, methods = [], {}, {}, {}, {}
    selected = None
    if game is not None:
        match = brief([game])[game]
        require(len(match["matches"]) == 1, "请用能唯一匹配作品的主稿名或别名")
        selected = {n["name"] for n in match["notes"]}

    @lru_cache(maxsize=None)
    def text_info(path):
        data = path.read_bytes()
        return {"lines": len(data.decode("utf-8-sig").splitlines()), "sha256": digest(data)}

    # Publish a new directory only after the original and portable maps both pass.
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        folder = Path(tmp) / "archive"
        folder.mkdir()
        for manifest in manifests:
            spec = json.loads(manifest.read_text(encoding="utf-8"))
            require(isinstance(spec, dict) and spec, "需要非空证据表")
            batch = []
            for name in spec:
                if selected is not None and name not in selected:
                    continue
                require(name not in mapping, f"重复登记研究稿 {name}")
                path = paths.get(name)
                require(path and path.is_file() and not path.is_symlink(), f"找不到已入库稿件 {name}")
                note = parse(path.read_bytes())
                require(note.raw == path and current_pages(note), f"请先核对来源页与设计页 {name}")
                batch.append(note)
            if not batch:
                continue
            original.update(check_evidence(batch, manifest))
            notes.extend(batch)
            base = manifest.parent.resolve()
            for note in batch:
                keep, files = {}, {}
                mapping[note.name] = keep
                hashes[note.name] = {"raw_sha256": digest(note.data), "files": files}
                for code, item in spec[note.name].items():
                    kind, value = next(iter(item.items()))
                    methods[note.name, code] = kind
                    if kind in {"text", "find"}:
                        files[code] = text_info(inside(base, value))
                        # Keyword matches cannot be repeated without the original text.
                        if kind == "text":
                            keep[code] = {"lines": files[code]["lines"]}
                    elif kind == "root":
                        root = inside(base, value)
                        prefix = code + "@"
                        used = {loc.removeprefix(prefix).rpartition(":")[0]
                                for rows in note.sections.values() for row in rows
                                for loc in row.refs.split("；") if loc.startswith(prefix)}
                        files[code] = {n: text_info(inside(root, n)) for n in sorted(used)}
                        keep[code] = {"file_lines": {n: info["lines"] for n, info in files[code].items()}}
                    elif kind == "frames":
                        keep[code] = {"frames": [frame_record(base, f, folder, note.refs[code][0])
                                                 for f in value]}
                    else:
                        keep[code] = item
                require(keep, f"{note.name} 只有网页定位词，无法脱离原文自动复核")
        if selected is not None:
            missing = selected - mapping.keys()
            require(not missing, "单作留档缺少证据表 " + "、".join(sorted(missing)))
        target = folder / "evidence.json"
        write_json(target, mapping)
        hits = {}
        offline = check_evidence(notes, target, frame_hits=hits)
        coverage = export_tables(folder, notes, mapping, hits, methods)
        write_json(folder / "report.json", dict(original=original, offline=offline, fingerprints=hashes,
                                                coverage=coverage))
        folder.rename(out)
    return dict(notes=len(notes), checked=sum(x["checked"] for x in original.values()),
                offline=sum(x["checked"] for x in offline.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game", help="单作完整留档。主稿名或别名须唯一匹配，同时收齐其全部补编")
    parser.add_argument("--out", required=True, type=Path, help="新建的留档目录，放在 raw 和 wiki 外")
    parser.add_argument("manifests", type=Path, nargs="+", help="已核对的本地证据表，一个短名只列一次")
    try:
        print(json.dumps(archive(**vars(parser.parse_args()))))
        return 0
    except (ValueError, OSError) as exc:
        print(f"留档失败。{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
