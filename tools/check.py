"""Read-only evidence and incremental review checks for the game design workflow."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tools._utils import (
    RAW_DIR, REPO_ROOT, WIKI_DIR, is_protected, read_file, wikilink_refs,
)
from tools.health import run_health

CONTROL = {"index", "overview", "log"}
TYPES = {"sources": "source", "concepts": "concept", "syntheses": "synthesis", "entities": "entity"}
RULE = re.compile(r"^## ([\w-]*\d+)[ \t]*$", re.M)
LOCATOR = re.compile(r"原稿第\s*([\d、,，–\- ]+)\s*行")


def properties(text: str) -> dict[str, str]:
    """Read the workflow's one-line properties, not arbitrary YAML documents."""
    header = re.match(r"\A\ufeff?---\n(.*?)\n---(?:\n|$)", text, re.S)
    if not header:
        return {}
    return {k: v.strip() for k, v in re.findall(r"^(\w+):[ \t]*(.*)$", header[1], re.M)}


def scalar(value: str) -> str:
    if value.startswith('"'):
        try:
            return json.loads(value)
        except ValueError:
            return ""
    return value.strip("'")


def evidence_lines(body: str, original: str, lines: list[str] | None = None) -> str:
    """Support section-only references and a stricter optional line locator."""
    match = LOCATOR.search(body.split("原文摘录：", 1)[0])
    if not match:
        return original
    if lines is None:
        lines = original.splitlines()
    selected = []
    for part in re.split("[、,，]", match[1]):
        span = re.fullmatch(r"(\d+)(?:\s*[-–]\s*(\d+))?", part.strip())
        if not span:
            return ""
        first, last = int(span[1]), int(span[2] or span[1])
        if not 1 <= first <= last <= len(lines):
            return ""
        selected.extend(lines[first - 1:last])
    return "\n".join(selected)


def source_evidence(path: Path, text: str, meta: dict, errors: list[str],
                    counts: Counter) -> tuple[str, set[str]]:
    """Verify one-to-one raw mapping, version, and quotes within numbered rules."""
    name = path.stem
    paths = re.findall(r"^原文路径：(.+)$", text, re.M)
    if len(paths) != 1 or paths[0] != scalar(meta.get("source_file", "")):
        errors.append(f"{name} 原文路径必须唯一且与 source_file 一致")
        return "", set()
    rel = paths[0]
    raw = REPO_ROOT / rel
    if not rel.startswith("raw/") or ".." in Path(rel).parts or rel != Path(rel).as_posix() or raw.suffix.lower() != ".md" or (
        not raw.resolve().is_relative_to(RAW_DIR.resolve()) or not raw.is_file()
    ):
        errors.append(f"{name} 原文不存在或不在 raw 内")
        return rel, set()
    try:
        data = raw.read_bytes()
        original = data.decode("utf-8")
    except (OSError, UnicodeError):
        errors.append(f"{name} 无法按 UTF-8 读取原文")
        return rel, set()
    if hashlib.sha256(data).hexdigest() != scalar(meta.get("source_sha256", "")):
        errors.append(f"{name} 原文版本已变化或缺少正确的 source_sha256")
    sections = RULE.split(text)
    ids = sections[1::2]
    if not ids or len(set(ids)) != len(ids):
        errors.append(f"{name} 缺少规则编号或编号重复")
    counts["rules"] += len(ids)
    if re.search(r"^原文摘录：", sections[0], re.M):
        errors.append(f"{name} 有摘录未归入规则")
    # Research sources may have hundreds of records in one raw file.
    lines = original.splitlines()
    for num, body in zip(ids, sections[2::2]):
        quotes = re.findall(r"^原文摘录：(.*)$", body, re.M)
        counts["quotes"] += len(quotes)
        evidence = evidence_lines(body, original, lines)
        if not quotes or any(not q.strip() or q not in evidence for q in quotes):
            errors.append(f"{name}#{num} 缺少逐字匹配的摘录或行号不符")
    return rel, set(ids)


def raw_files(errors: list[str]) -> tuple[dict[str, str], list[str], list[str]]:
    files, empty, skipped = {}, [], []
    if not RAW_DIR.is_dir():
        errors.append("找不到 raw 目录")
    for path in sorted(RAW_DIR.rglob("*")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if not path.resolve().is_relative_to(RAW_DIR.resolve()):
            errors.append(f"{rel} 指向 raw 外部")
        elif path.is_file() and path.suffix.lower() == ".md":
            try:
                data = path.read_bytes()
                if not data.decode("utf-8-sig").strip():
                    empty.append(rel)
                files[rel] = hashlib.sha256(data).hexdigest()
            except (OSError, UnicodeError):
                errors.append(f"{rel} 无法按 UTF-8 读取原文")
        elif path.is_file() and path.name != ".gitkeep":
            skipped.append(rel)
    return files, empty, skipped


def plan(pages: dict[str, Path], texts: dict[str, str], errors: list[str]) -> dict:
    """List direct evidence consumers. Shared overview/index links aren't evidence."""
    files, empty, skipped = raw_files(errors)
    known = {}
    users = defaultdict(set)
    protected = []
    for name, path in pages.items():
        text = texts[name]
        if is_protected(text):
            protected.append(name)
        if path.parent.name == "sources":
            meta = properties(text)
            rel = scalar(meta.get("source_file", ""))
            if not rel or rel in known:
                errors.append(f"{name} 缺少 source_file 或原文重复")
            known[rel] = (name, scalar(meta.get("source_sha256", "")))
        elif name not in {"index", "log"}:
            for target, rule in wikilink_refs(text):
                if target and rule:
                    users[Path(target).name].add(name)
    changed = {}
    for rel, (name, expected) in known.items():
        if files.get(rel) != expected:
            changed[rel] = dict(source=name, missing=rel not in files, review=sorted(users[name]))
    return dict(new=sorted(files.keys() - known.keys() - set(empty)), changed=changed,
                empty=empty, skipped=skipped, protected=sorted(protected), errors=errors)


def check_matrices(name: str, text: str, rules: dict[str, set[str]], errors: list[str]) -> int:
    """Check each comparison cell, including tables split for smaller screens."""
    width = total = 0
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.startswith("|"):
            width = 0
            continue
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if cells[0] == "设计问题":
            width = len(cells)
            if width < 3:
                errors.append(f"{name} 第 {line_no} 行至少需要两个案例")
            continue
        if not width or re.fullmatch(r":?-+:?", cells[0]):
            continue
        if len(cells) != width or not cells[0]:
            errors.append(f"{name} 第 {line_no} 行列数或问题不正确，请检查表内竖线转义")
            continue
        for col, cell in enumerate(cells[1:], 2):
            total += 1
            if not re.sub(r"\[\[.*?\]\]", "", cell).strip() or not any(
                anchor in rules.get(Path(target).name, ()) for target, anchor in wikilink_refs(cell)
            ):
                errors.append(f"{name} 第 {line_no} 行第 {col} 列缺少取值或规则引用")
    if not total:
        errors.append(f"{name} 缺少以「设计问题」开头的比较矩阵")
    return total


def audit(pages: dict[str, Path], texts: dict[str, str], errors: list[str], *, include_health=False) -> dict:
    # A second read by health.py must not follow a rejected link or re-open bad input.
    readable = not errors
    counts = Counter(pages=len(pages))
    rules, origins, declared = {}, {}, {}
    headings = {n: set(re.findall(r"^#{1,6} (.+)$", t, re.M)) for n, t in texts.items()}
    for key in CONTROL:
        if pages.get(key) != WIKI_DIR / f"{key}.md":
            errors.append(f"缺少控制页 {key}")
    for name, path in pages.items():
        if name in CONTROL:
            continue
        text = texts[name]
        meta = properties(text)
        kind = TYPES.get(path.parent.name)
        counts[path.parent.name] += 1
        if not kind or scalar(meta.get("type", "")) != kind:
            errors.append(f"{name} 页面类型和目录不符")
        if not scalar(meta.get("title", "")):
            errors.append(f"{name} 缺少标题")
        try:
            date.fromisoformat(scalar(meta.get("last_updated", "")))
        except ValueError:
            errors.append(f"{name} 缺少有效更新日期")
        status = scalar(meta.get("status", ""))
        if status not in {"候选", "草稿", "正式"} or meta.get("reviewed") not in {"true", "false"}:
            errors.append(f"{name} 审核属性无效")
        if kind == "concept":
            counts[status] += 1
        for field in ("tags", "aliases", "sources"):
            try:
                values = json.loads(meta.get(field, ""))
                if not isinstance(values, list) or not all(isinstance(s, str) and s.strip() for s in values):
                    raise ValueError
                if field == "sources":
                    declared[name] = set(values)
                    if kind == "source" and values:
                        errors.append(f"{name} 来源页的 sources 应为空数组")
            except ValueError:
                errors.append(f"{name} {field} 应为单行字符串数组")
        if kind == "source":
            rel, rules[name] = source_evidence(path, text, meta, errors, counts)
            if rel in origins:
                errors.append(f"{name} 与 {origins[rel]} 重复入库")
            origins[rel] = name

    for name, text in texts.items():
        if name.endswith("-比较") and pages[name].parent.name == "syntheses":
            counts["cells"] += check_matrices(name, text, rules, errors)
        cited = set()
        for target, heading in wikilink_refs(text):
            target_name = Path(target).name if target else name
            if target_name not in pages or ("/" in target and
                    target + ".md" != pages[target_name].relative_to(WIKI_DIR).as_posix()):
                errors.append(f"{name} 失效链接 {target}")
            elif heading and heading not in headings[target_name]:
                errors.append(f"{name} 无效锚点 {target_name}#{heading}")
            elif target_name in rules and heading:
                if heading in rules[target_name]:
                    cited.add(target_name)
                elif name not in CONTROL:
                    errors.append(f"{name} 无效规则 {target_name}#{heading}")
        if name in declared and name not in rules:
            if declared[name] != cited:
                errors.append(f"{name} sources 与正文规则引用不一致 {sorted(declared[name] ^ cited)}")
            if (pages[name].parent.name == "concepts" or name.endswith("-比较")) and not cited:
                errors.append(f"{name} 无来源规则引用")

    files, empty, _ = raw_files(errors)
    for rel in sorted(files.keys() - origins.keys() - set(empty)):
        errors.append(f"待入库 {rel}")
    result = dict(counts=counts, errors=errors)
    if readable:
        health = run_health()
        if include_health:
            result["health"] = health
        for issue in health["empty_files"] + health["log_coverage"]:
            errors.append(f"空页、残页或缺少入库日志 {issue['path']}")
        for problem, paths in health["index_sync"].items():
            errors.extend(f"{problem} {path}" for path in paths)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--plan", action="store_true", help="只列出原文变动、直接引用页和保护页")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    pages, texts, errors, names = {}, {}, [], set()
    for p in sorted(WIKI_DIR.rglob("*.md")):
        if p.name in {"health-report.md", "lint-report.md"}:
            continue
        if not p.resolve().is_relative_to(WIKI_DIR.resolve()):
            errors.append(f"{p.name} 指向 wiki 外部")
            continue
        if p.stem.casefold() in names:
            errors.append(f"重复短名 {p.stem}")
        names.add(p.stem.casefold())
        try:
            texts[p.stem] = read_file(p)
        except (OSError, UnicodeError):
            errors.append(f"{p.name} 无法按 UTF-8 读取页面")
            continue
        pages[p.stem] = p
    result = plan(pages, texts, errors) if args.plan else audit(pages, texts, errors)
    if args.json or args.plan:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        c = result["counts"]
        print(f"{c['pages']} 页，{c['rules']} 条规则，{c['quotes']} 条摘录，{len(errors)} 个问题")
        for error in errors:
            print(error)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
