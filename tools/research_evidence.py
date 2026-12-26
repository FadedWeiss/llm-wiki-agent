"""Offline check for locators in a public research batch. Never visits external links."""

from collections import Counter
from functools import lru_cache
from pathlib import Path
import json
import math
import re


def inside(base, name):
    if not isinstance(name, str) or not name or Path(name).is_absolute() or ".." in Path(name).parts:
        raise ValueError("证据文件须用相对路径")
    result = (base / name).resolve()
    if not result.is_relative_to(base):
        raise ValueError("证据文件不能指向证据表目录外")
    return result


def check_evidence(notes, manifest: Path, *, frame_hits=None):
    """A trusted local map, kept outside the raw notes. Unmapped sources remain explicit."""
    mapping = json.loads(manifest.read_text(encoding="utf-8"))
    base = manifest.parent.resolve()
    if not isinstance(mapping, dict):
        raise ValueError("证据表需要按游戏短名、资料代号两层登记")

    @lru_cache(maxsize=None)
    def local(name):
        return inside(base, name)

    @lru_cache(maxsize=None)
    def lines(path):
        if not path.is_file():
            raise ValueError(f"缺少本地文本 {path.name}")
        return path.read_text(encoding="utf-8-sig").splitlines()

    @lru_cache(maxsize=None)
    def normalized(path):
        return " ".join(" ".join(lines(path)).casefold().split())

    def check_span(locator, total, content=None):
        m = re.fullmatch(r"([1-9]\d*)(?:[–-]([1-9]\d*))?", locator)
        if not m or type(total) is not int or not int(m[1]) <= int(m[2] or m[1]) <= total:
            raise ValueError("页码或行号超界")
        if content is not None and not any(t.strip() for t in content[int(m[1])-1:int(m[2] or m[1])]):
            raise ValueError("仅指向空白行")

    @lru_cache(maxsize=None)
    def times(file, url):
        from tools.research_frames import clock
        import argparse
        sheet = json.loads("\n".join(lines(local(file))))
        try:
            if (not isinstance(sheet, dict) or sheet.get("source", {}).get("url") != url
                    or not isinstance(sheet["sampled"], list)):
                raise ValueError("帧表与录像网址不符")
            a, b = clock(sheet["start"]), clock(sheet["end"])
            pts = [clock(t) for t in sheet["sampled"]]
            if not pts or pts != sorted(set(pts)) or not a <= pts[0] <= pts[-1] < b:
                raise ValueError("时间戳越界或不连续递增")
            return a, b, pts
        except (AttributeError, KeyError, TypeError, argparse.ArgumentTypeError) as e:
            raise ValueError("帧表格式无效") from e

    def validate(spec, locator, media, url):
        if not isinstance(spec, dict) or len(spec) != 1:
            raise ValueError("每个来源只填一个限定条件")
        key, value = next(iter(spec.items()))
        if key in {"text", "root", "find"} and not isinstance(value, str):
            raise ValueError("证据文件须用相对路径")
        if key in {"windows", "frames"} and media in {"实机", "演示"}:
            first, last = [60*int(a) + int(b) for a, b in re.findall(r"(\d+):(\d+)", locator)]
            if key == "frames":
                if not isinstance(value, list) or not value or not all(isinstance(f, str) for f in value):
                    raise ValueError("需要帧表路径列表")
                # A matching first sheet must not hide a corrupt supplementary crop.
                matches = []
                for file in value:
                    a, b, pts = times(file, url)
                    if a <= first < last <= b and sum(first <= t < last for t in pts) >= 2:
                        matches.append(file)
                if not matches:
                    raise ValueError("单段帧表未覆盖所引区间或区间内不足两帧")
                return key, matches
            if (not isinstance(value, list) or not value
                    or not all(isinstance(pair, list) and len(pair) == 2 and
                               all(type(n) in {int, float} and math.isfinite(n) for n in pair)
                               and 0 <= pair[0] < pair[1] for pair in value)
                    or not any(a <= first < last <= b for a, b in value)):
                raise ValueError("时间范围超出本地连续镜头")
        elif (key == "pages" and media == "手册") or (key == "lines" and media in {"配置", "源码"}):
            check_span(locator.partition("§")[0] if key == "pages" else locator, value)
        elif key == "file_lines" and media in {"配置", "源码"}:
            # Preserve file and line boundaries without keeping the source assets.
            name, sep, span = locator.rpartition(":")
            if (not sep or not isinstance(value, dict) or not name or name not in value
                    or Path(name).is_absolute() or ".." in Path(name).parts or "\\" in name):
                raise ValueError("行数清单中没有有效的相对文件名")
            check_span(span, value[name])
        elif key in {"text", "root"} and media in {"配置", "源码"}:
            path = local(value)
            if key == "root":
                rel, sep, locator = locator.rpartition(":")
                if not sep or not path.is_dir():
                    raise ValueError("需填目录及 文件:行号")
                file = local(str(path.relative_to(base) / rel))
                if not file.is_relative_to(path) or ".." in Path(rel).parts or Path(rel).is_absolute():
                    raise ValueError("路径越出资料目录")
                path = file
            content = lines(path)
            check_span(locator, len(content), content)
        elif key == "find":
            text = normalized(local(value))
            if " ".join(locator.casefold().split()) not in text:
                raise ValueError("文本内找不到此定位词")
        else:
            raise ValueError("核对方式与资料类型不匹配")
        return key, []

    results = {}
    for note in notes:
        spec = mapping.get(note.name)
        if not isinstance(spec, dict) or not spec or spec.keys() - note.refs.keys():
            raise ValueError(f"{note.name} 缺少证据映射或有未登记的代号")
        verified, hand = Counter(), Counter()
        seen = {}
        before = lines.cache_info().misses
        for section in note.sections.values():
            for rule in section:
                for item in rule.refs.split("；"):
                    code, _, loc = item.partition("@")
                    if code not in spec:
                        hand[code] += 1
                        continue
                    try:
                        if item not in seen:
                            seen[item], hits = validate(spec[code], loc, note.refs[code][1], note.refs[code][0])
                            if hits and frame_hits is not None:
                                frame_hits[note.name, item] = hits
                        verified[seen[item]] += 1
                    except (OSError, ValueError) as e:
                        raise ValueError(f"{note.name}#{rule.key} 第 {rule.line} 行 {item} · {e}") from e
        results[note.name] = dict(checked=sum(verified.values()), unique=len(seen), by_type=verified,
                                  files_read=lines.cache_info().misses-before, manual=hand)
    return results
