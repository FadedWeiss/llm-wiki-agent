"""Make a timestamped contact sheet for a local gameplay clip. Requires ffmpeg/ffprobe."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
import tempfile
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


def clock(label):
    """Seconds, MM:SS or H:MM:SS, with an optional decimal part."""
    try:
        parts = str(label).split(":")
        if not re.fullmatch(r"(?:\d+:)?(?:[0-5]?\d:)?\d+(?:\.\d+)?", str(label)):
            raise ValueError
        if any(Decimal(x) >= 60 for x in parts[1:]):
            raise ValueError
        return sum(Decimal(x) * 60 ** i for i, x in enumerate(reversed(parts)))
    except (ValueError, InvalidOperation):
        raise argparse.ArgumentTypeError(f"时间无效 {label}") from None


def timestamp(seconds):
    minutes, seconds = divmod(round(seconds, 3), 60)
    return f"{int(minutes):02}:{seconds:06.3f}"


def fingerprint(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def local_video(video):
    if not video.is_file() or video.is_symlink():
        raise ValueError("仅接受普通本地视频文件")
    return ["-protocol_whitelist", "file,pipe", "-i", str(video.resolve())]


def probe_video(video):
    proc = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                           "-show_entries", "format=duration:stream=width,height", "-of", "json",
                           *local_video(video)], capture_output=True, check=True, text=True, timeout=30)
    data = json.loads(proc.stdout)
    if not data.get("streams") or "duration" not in data.get("format", {}):
        raise ValueError(f"无视频轨道或时长 {video.name}")
    dims = data["streams"][0]
    return Decimal(data["format"]["duration"]), dims["width"], dims["height"]


def check_folder(path):
    for name in ("raw", "wiki"):
        if path.resolve().is_relative_to((Path(__file__).parent.parent / name).resolve()):
            raise ValueError("请将临时帧放在原稿与笔记目录外")


def sheet(video, output, start, end, offset, step, width, columns, crop=None, *, info=None, source=None):
    src = local_video(video)
    if start < offset or end <= start or step < Decimal("0.02"):
        raise ValueError("检查原片起点、截取范围与抽样间隔")
    count = math.ceil((end - start) / step)
    if count > 48 or not 1 <= columns <= 8 or not 120 <= width <= 960:
        raise ValueError("每图最多 48 帧，1–8 列，单帧宽度 120–960")
    if end - start > 1800:
        raise ValueError("请拆成每段不超过 30 分钟的范围")
    target = output.with_suffix(".json")
    if output.suffix.lower() != ".jpg" or output.exists() or target.exists():
        raise ValueError("输出须为新建 .jpg，且对应 .json 不存在")
    check_folder(output)
    length, w, h = info or probe_video(video)
    region = ""
    if crop:
        if not re.fullmatch(r"\d+:\d+:\d+:\d+", crop):
            raise ValueError("裁切填写 宽:高:左:上")
        cw, ch, left, top = map(int, crop.split(":"))
        if min(cw, ch) < 2 or left + cw > w or top + ch > h:
            raise ValueError(f"裁切超出原片 {w}×{h}")
        region = f"crop={crop}:exact=1,"
    if end > length + offset:
        raise ValueError(f"超出可用片段。该段结束于 {timestamp(length + offset)}")
    columns = min(columns, count)
    rows = (count + columns - 1) // columns
    # A decoder may emit frames past input -t. Only log frames in the requested tile.
    filters = (f"select='lt(t,{end-start})*lt(selected_n,{count})*gte(t,selected_n*{step})',"
               f"showinfo,{region}scale={width}:-2,"
               f"tile={columns}x{rows}:nb_frames={count}:padding=1")
    with tempfile.TemporaryDirectory() as tmp:
        staged = Path(tmp) / "sheet.jpg"
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-ss", str(start-offset),
               "-t", str(end-start), *src, "-map", "0:v:0", "-an", "-sn", "-dn",
               "-vf", filters, "-frames:v", "1", "-q:v", "2", str(staged)]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=180)
        times = [start + Decimal(t) for t in re.findall(r"pts_time:\s*([-\d.e+]+)", result.stderr)]
        if not staged.is_file() or not times or len(times) > count or any(t < start or t >= end for t in times):
            raise ValueError("未获得可定位的画面，请核对视频时间轴")
        index = dict(file=video.name, start=timestamp(start), end=timestamp(end),
                     offset=timestamp(offset), step=float(step), columns=columns, width=width,
                     sampled=[timestamp(t) for t in times], missing=count-len(times))
        if crop:
            index["crop"] = crop
        if source:
            index.update(source=source, image_sha256=fingerprint(staged))
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("xb") as f:
            f.write(staged.read_bytes())
        try:
            with target.open("x", encoding="utf-8") as f:
                json.dump(index, f, indent=2, ensure_ascii=False)
                f.write("\n")
        except BaseException:
            output.unlink()
            raise
    return index


def batch(manifest, drafts, width=320, columns=4, step=Decimal("0.25")):
    """Turn clip mappings into frame tables only for intervals cited in these drafts."""
    from tools.research import parse, VIDEO, TIME, require
    from tools.research_evidence import inside

    base = manifest.resolve().parent
    folder = base / "frames"
    check_folder(folder)
    require(not folder.is_symlink(), "帧表目录不能是软链接")
    mapping = json.loads(manifest.read_text(encoding="utf-8"))
    require(isinstance(mapping, dict), "请按短名、资料代号登记片段")

    inspect = lru_cache(maxsize=None)(probe_video)
    video_hash = lru_cache(maxsize=None)(fingerprint)

    def segments(clips):
        require(isinstance(clips, list), "clips 应为片段列表")
        result = []
        for clip in clips:
            require(isinstance(clip, dict) and "file" in clip
                    and not clip.keys() - {"file", "offset", "duration"},
                    "需要本地片段 file，可选 offset 和 duration")
            path = inside(base, clip["file"])
            start = clock(clip.get("offset", 0))
            duration = clock(clip["duration"]) if "duration" in clip else None
            require(duration is None or duration > 0, "可用片段时长必须为正")
            result.append((start, duration, path))
        # A partial MP4 can retain the duration of the whole recording. Prefer
        # the closest preceding cut, preserving manifest order for equal starts.
        return sorted(result, key=lambda segment: segment[0], reverse=True)

    def capture(url, clips, a, b):
        for start, duration, path in clips:
            if start > a or (duration is not None and b > start + duration):
                continue
            info = inspect(path)
            if b > start + info[0]:
                continue
            sha = video_hash(path)
            # Cover each cited span in one sheet, up to 48 frames per sheet.
            interval = max(step, Decimal(math.ceil((b-a)*1000/48)) / 1000)
            source = dict(url=url, sha256=sha)
            token = json.dumps([url, sha, str(start), a, b, str(interval), width, columns])
            target = folder / (hashlib.sha256(token.encode()).hexdigest()[:24] + ".jpg")
            meta = target.with_suffix(".json")
            require(not meta.is_symlink() and not target.is_symlink(), "帧表不可为软链接")
            if target.is_file() and meta.is_file():
                saved = json.loads(meta.read_text(encoding="utf-8"))
                require(isinstance(saved, dict) and saved.get("source") == source
                        and saved.get("image_sha256") == fingerprint(target),
                        f"缓存与画面不匹配 {target.name}")
            else:
                sheet(path, target, Decimal(a), Decimal(b), start, interval, width, columns,
                      info=info, source=source)
            return meta.relative_to(base).as_posix()
        raise ValueError(f"{url} 没有单个片段覆盖 {timestamp(a)}–{timestamp(b)}")

    seen = set()
    for path in drafts:
        require(path.is_file() and not path.is_symlink(), f"不是普通研究稿 {path}")
        note = parse(path.read_bytes())
        spec = mapping.get(note.name)
        require(note.name not in seen and isinstance(spec, dict), f"重复或未登记的研究稿 {note.name}")
        seen.add(note.name)
        for key, (url, media, _) in note.refs.items():
            if media not in VIDEO:
                continue
            clips = spec.get(key)
            require(isinstance(clips, dict) and set(clips) == {"clips"}, f"{note.name} 缺少录像片段 {key}")
            candidates = segments(clips["clips"])
            spans = {item.split("@", 1)[1] for rows in note.sections.values() for r in rows
                     for item in r.refs.split("；") if item.startswith(key + "@")}
            sheets = []
            for span in sorted(spans):
                m, s, n, t = map(int, TIME.fullmatch(span).groups())
                sheets.append(capture(url, candidates, m*60+s, n*60+t))
            spec[key] = {"frames": sheets}
    return {name: spec for name, spec in mapping.items() if name in seen}


def main():
    ap = argparse.ArgumentParser(description=__doc__, epilog="批量复核用 --batch 片段表.json 研究稿.md …")
    if sys.argv[1:2] == ["--batch"]:
        ap.prog += " --batch"
        ap.add_argument("manifest", type=Path)
        ap.add_argument("drafts", type=Path, nargs="+")
        ap.add_argument("--step", type=clock, default=Decimal("0.25"))
        ap.add_argument("--columns", type=int, default=4)
        ap.add_argument("--width", type=int, default=320)
        args = ap.parse_args(sys.argv[2:])
        try:
            print(json.dumps(batch(**vars(args)), ensure_ascii=False, indent=2))
            return 0
        except (ValueError, OSError, InvalidOperation, subprocess.SubprocessError, argparse.ArgumentTypeError) as e:
            print(f"批量抽帧失败。{e}", file=sys.stderr)
            return 1
    ap.add_argument("video", type=Path)
    ap.add_argument("output", type=Path, help="新建联系表 .jpg，同时在旁边输出 .json 时间表")
    ap.add_argument("--start", required=True, type=clock, help="原片上的起点，如 39:07")
    ap.add_argument("--end", required=True, type=clock, help="原片上的终点，不含本帧")
    ap.add_argument("--offset", default=Decimal(0), type=clock, help="本地片段第一帧对应的原片时间")
    ap.add_argument("--step", default=Decimal(5), type=clock, help="采样间隔秒数，粗读 5，复核 0.25")
    ap.add_argument("--columns", type=int, default=4)
    ap.add_argument("--width", type=int, default=384)
    ap.add_argument("--crop", help="只看面板或目标，按原视频像素给出 宽:高:左:上")
    args = ap.parse_args()
    try:
        print(json.dumps(sheet(**vars(args)), ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, InvalidOperation, subprocess.SubprocessError) as e:
        print(f"抽帧失败。{e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
