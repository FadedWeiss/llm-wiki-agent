"""Compile agent-authored, attributed public research notes into a local design wiki.

No model, network or game-specific answers. Drafts become new raw notes only
on --apply. Existing raw notes can be read but never replaced by this tool.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlsplit

sys.path.insert(0, str(Path(__file__).parent.parent))
from tools._utils import (
    INDEX_FILE, LOG_FILE, OVERVIEW_FILE, RAW_DIR, REPO_ROOT, WIKI_DIR,
    read_file, require_editable, wikilink_refs,
)
from tools.check import RULE, audit, properties, scalar

PUBLIC = RAW_DIR / "公开研究"
MEDIA = {"手册", "配置", "源码", "补丁", "开发", "攻略", "评测", "社区", "实机", "演示", "截图"}
KINDS = {"明示", "观察", "记述", "推断", "分歧"}
VIDEO = {"实机", "演示"}
TIME = re.compile(r"(\d+):([0-5]\d)[–-](\d+):([0-5]\d)")
FIELD = ("版本", "查阅", "别名", "导读", "关联")
STAMP = "\n<!-- research-sha256: "
TODAY = date.today().isoformat()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


@dataclass(frozen=True)
class Rule:
    line: int
    key: str
    title: str
    kind: str
    refs: str
    claim: str


@dataclass
class Note:
    name: str
    data: bytes
    fields: dict[str, str]
    refs: dict[str, tuple[str, str, str]]
    sections: dict[str, list[Rule]]
    questions: dict[str, str]
    gaps: list[str]
    decisions: list[tuple[str, list[str], str]] = field(default_factory=list)

    @property
    def raw(self):
        return PUBLIC / (self.name + ".md")

    @property
    def source(self):
        return self.name + "研究证据"

    @property
    def design(self):
        return self.name + "设计还原"


def citations(refs, spec):
    """Resolve all locators. A video observation needs a nonempty time window."""
    for part in spec.split("；"):
        code, _, loc = part.partition("@")
        require(code in refs and loc.strip(), f"来源未登记或缺位置 {part}")
        url, media, title = refs[code]
        require(not any(k in loc for k in "[]|"), f"位置含格式字符 {part}")
        if media in VIDEO:
            span = TIME.fullmatch(loc)
            require(span, f"录像需要分:秒–分:秒 {part}")
            a, b, c, d = map(int, span.groups())
            require(a * 60 + b < c * 60 + d, f"时间倒置 {part}")
            if urlsplit(url).hostname in {"www.bilibili.com", "www.youtube.com", "youtu.be"}:
                base = url.split("#")[0]
                if not re.search(r"[?&]t=", base):
                    url = base + ("&" if "?" in base else "?") + "t=" + str(a * 60 + b)
        elif media == "源码" and urlsplit(url).hostname == "github.com" and "/blob/" in url:
            span = re.fullmatch(r"([1-9]\d*)(?:[-–]([1-9]\d*))?", loc)
            require(span and int(span[1]) <= int(span[2] or span[1]), f"源码需要行号或行范围 {part}")
            url = url.split("#")[0] + "#L" + span[1] + ("-L" + span[2] if span[2] else "")
        elif media == "手册" and re.fullmatch(r"\d+(?:[–-]\d+)?", loc.partition("§")[0]):
            pages, sep, section = loc.partition("§")
            require(not sep or section.strip(), f"请在页码后注明小节 {part}")
            first, *end = map(int, re.split("[–-]", pages))
            require(0 < first <= (end or [first])[0], f"手册页码无效 {part}")
            url = url.split("#")[0] + "#page=" + str(first)
        yield media, f"[{code} · {loc}]({url})"


def distinct_passages(media: str, refs: str) -> bool:
    """A conflict within one source needs different sections or disjoint file spans."""
    locators = [item.partition("@")[2] for item in refs.split("；")]
    if len(locators) < 2:
        return False
    if media not in {"配置", "源码"}:
        return all(loc.partition("§")[2].strip() for loc in locators)
    spans = []
    for loc in locators:
        name, sep, lines = loc.rpartition(":")
        path = Path(name)
        match = re.fullmatch(r"([1-9]\d*)(?:[–-]([1-9]\d*))?", lines)
        if (not match or (sep and (not path.name or path.is_absolute() or ".." in path.parts
                                   or "\\" in name or ":" in name))):
            return False
        start, end = int(match[1]), int(match[2] or match[1])
        if start > end:
            return False
        spans.append((unicodedata.normalize("NFC", str(path)).casefold(), start, end))
    if any(p == "." for p, _, _ in spans) and not all(p == "." for p, _, _ in spans):
        return False
    return len({p for p, _, _ in spans}) > 1 or min(s[2] for s in spans) < max(s[1] for s in spans)


def parse(data: bytes) -> Note:
    lines = data.decode("utf-8-sig").splitlines()
    require(lines and re.fullmatch(r"# [\w ·（）()：+.,'’—-]{1,80}", lines[0]), "首行应为 # 游戏短名")
    name = lines[0][2:]
    require(name == name.strip() and name.strip("."), "标题有首尾空格或无效")
    note = Note(name, data, {}, {}, {}, {}, [])
    seen, urls, used, headings = set(), set(), set(), set()
    section = ""
    for no, line in enumerate(lines[1:], 2):
        if not line.strip():
            continue
        err = f"{name} 第 {no} 行"
        require(not any(t in line.removeprefix("> ") for t in ("[[", "]]", "<", ">", "\x00")), f"{err} 不应含双链或 HTML")
        require(section == "资料" or "](" not in line, f"{err} 外部链接须集中登记")
        if line.startswith("## "):
            section = line[3:].strip()
            require(section and section not in headings and section != "回到设计问题", f"{err} 空章节或重名")
            require(not any(ch in section for ch in "#|[]"), f"{err} 标题含锚点字符")
            require(headings or section == "资料", f"{err} 请先登记资料")
            require("待核" not in headings, f"{err} 待核应为末节")
            headings.add(section)
            if section not in {"资料", "待核", "关键选择"}:
                note.sections[section] = []
        elif not section:
            key, _, value = line.partition("：")
            require(key in (*FIELD, "补充") and key not in note.fields and value.strip(), f"{err} 字段缺失或重复")
            note.fields[key] = value.strip()
        elif section == "资料":
            m = re.fullmatch(r"- \[([A-Z][A-Z0-9]*)\]\((https?://[^()\s]+)\) (\w+)｜(.+)", line)
            require(m, f"{err} 应为 - [代号](URL) 类型｜题名和版本")
            key, url, media, label = m.groups()
            address = urlsplit(url)
            require(address.hostname and address.username is None and media in MEDIA
                    and "](" not in label and label.strip(), f"{err} 资料类型或网址无效")
            require(url not in urls and key not in note.refs, f"{err} 重复资料")
            urls.add(url)
            note.refs[key] = url, media, label
        elif section == "关键选择":
            m = re.fullmatch(r"- ([^｜]+)｜([^｜]+)｜(.+)", line)
            require(m and m[1].strip() and m[3].strip(), f"{err} 应为 - 决策｜规则编号 规则编号｜说明")
            keys = m[2].split()
            require(len(keys) == len(set(keys)) >= 2, f"{err} 决策须串联不同规则")
            note.decisions.append((m[1], keys, m[3]))
        elif section == "待核":
            require(line.startswith("- ") and line[2:].strip(), f"{err} 缺复核问题")
            note.gaps.append(line[2:])
        elif line.startswith("> "):
            require(section not in note.questions and line[2:].strip(), f"{err} 问题重复或为空")
            note.questions[section] = line[2:]
        else:
            m = re.fullmatch(r"- ([A-Z]+\d+) ([^｜]+)｜(\w+)｜([^｜]+)｜(.+)", line)
            require(m, f"{err} 应为 - 编号 名称｜性质｜来源@位置｜命题")
            key, title, kind, refs, claim = m.groups()
            require(key not in seen and title.strip() and kind in KINDS and claim.strip(), f"{err} 编号重复或性质、取值无效")
            require(len(refs.split("；")) == len(set(refs.split("；"))), f"{err} 证据位置重复")
            origins = {t for t, _ in citations(note.refs, refs)}
            ids = {x.partition("@")[0] for x in refs.split("；")}
            require(kind != "观察" or origins & (VIDEO | {"截图"}), f"{err} 观察缺少画面")
            require(kind != "明示" or origins & {"手册", "开发", "配置", "源码", "补丁"}, f"{err} 明示缺少一手资料")
            require(kind != "分歧" or len(ids) > 1 or distinct_passages(next(iter(origins)), refs),
                    f"{err} 分歧须列双方，同一资料内请分别定位到小节或配置、源码的不同行段")
            used.update(ids)
            seen.add(key)
            note.sections[section].append(Rule(no, key, title, kind, refs, claim))
    require(set(FIELD) <= note.fields.keys(), f"{name} 应包含 {'、'.join(FIELD)}")
    date.fromisoformat(note.fields["查阅"])
    for key in ("别名", "关联"):
        values = note.fields[key].split("、")
        require(len(values) == len(set(values)), f"{name} {key}含重复项")
        require(all(v.strip() == v and v for v in values), f"{name} {key}含空项或多余空格")
    if "补充" in note.fields:
        parent = note.fields["补充"]
        require(parent != name and re.fullmatch(r"[\w ·（）()：+.,'’—-]{1,80}", parent), f"{name} 需指向另一份研究")
    for topic, keys, _ in note.decisions:
        require(set(keys) <= seen, f"{name} {topic} 引用了未知编号 {sorted(set(keys)-seen)}")
    require("关键选择" not in headings or note.decisions, f"{name} 关键选择为空")
    require(note.sections and all(note.sections.values()) and note.sections.keys() == note.questions.keys(),
            f"{name} 每个系统需要设计问题和至少一项机制")
    require(note.gaps, f"{name} 请列出待核问题，无待核项时在末节单列「- 无」")
    if any(gap.strip() == "无" for gap in note.gaps):
        require(len(note.gaps) == 1, f"{name} 待核的「无」不能与其他条目并列")
        note.gaps.clear()
    require(used == note.refs.keys(), f"{name} 有未引用资料 {sorted(note.refs.keys()-used)}")
    return note


def metadata(title, kind, aliases, sources, day, **extra):
    values = dict(title=title, type=kind, tags=["公开研究", "游戏设计"], sources=sources,
                  aliases=aliases, last_updated=day, status="草稿", reviewed=False, **extra)
    body = "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in values.items())
    return "---\n" + body + "---\n\n# " + title + "\n\n"


def seal(body):
    return body + STAMP + digest(body.encode()) + " -->\n"


def evidence_links(note, spec):
    """One download link per configuration bundle, preserving each physical locator."""
    bundles = {}
    results = []
    counts = Counter(part.partition("@")[0] for part in spec.split("；"))
    for part, (media, link) in zip(spec.split("；"), citations(note.refs, spec)):
        code, _, loc = part.partition("@")
        if media != "配置" or counts[code] == 1:
            results.append(link)
            continue
        if code not in bundles:
            bundles[code] = {}
            results.append(code)
        path, _, line = loc.rpartition(":")
        bundles[code].setdefault(path, []).append(line)
    for i, code in enumerate(results):
        if code in bundles:
            parts = [(path + ":" if path else "") + "、".join(spans)
                     for path, spans in bundles[code].items()]
            results[i] = f"[{code} · 配置包]({note.refs[code][0]}) " + "，".join(parts)
    return " · ".join(results)


def render(note: Note, day: str) -> dict[Path, str]:
    fields = note.fields
    path = note.raw.relative_to(REPO_ROOT).as_posix()
    original = metadata(note.source, "source", [], [], day, source_file=path, source_sha256=digest(note.data))
    original += f"原文路径：{path}\n\n[本地研究稿](../../{quote(path)}) · [[{note.design}]]\n\n"
    original += f"研究范围：{fields['版本']}\n\n"
    original += "以下逐字对应本地研究者的中文记录。外部原件见各条定位，转述不充当外部原话。\n\n"
    original += "## 取证目录\n\n" + "".join(f"- [{code} · {label}]({url})　{media}\n"
                                           for code, (url, media, label) in note.refs.items())
    aliases = list(dict.fromkeys([note.name] + ([] if fields["别名"] == "无" else fields["别名"].split("、"))))
    design = metadata(note.design, "synthesis", aliases, [note.source], day)
    design += f"**适用范围**　{fields['版本']}\n\n{fields['导读']}\n\n"
    design += f"[[{note.source}|查证据]] · 查阅于 {fields['查阅']} · 编号可回查原件。章节引问为设计分析。\n\n"
    if "补充" in fields:
        design += f"补充 [[{fields['补充']}设计还原]]，适用条件分别见两份研究的范围。\n\n"
    menu = (["关键选择"] if note.decisions else []) + list(note.sections) + ["待核"]
    design += " · ".join(f"[[#{h}]]" for h in menu) + "\n\n"
    if note.decisions:
        design += "## 关键选择\n\n以下串联多条规则来分析决策，具体效果与待核条件见所引编号。\n\n"
        for topic, keys, answer in note.decisions:
            links = " · ".join(f"[[{note.source}#{key}|{key}]]" for key in keys)
            design += f"**{topic}**　{answer} {links}\n\n"
    for section, rows in note.sections.items():
        design += f"## {section}\n\n> {note.questions[section]}\n\n"
        for row in rows:
            links = evidence_links(note, row.refs)
            original += f"\n## {row.key}\n\n**{row.title}**　{row.kind} · [[{note.design}#{section}|{section}]]\n\n{links}\n\n"
            original += f"原稿第 {row.line} 行\n\n原文摘录：{row.claim}\n"
            design += f"**{row.title}**　{row.claim} [[{note.source}#{row.key}|{row.kind} {row.key}]]\n\n"
    design += "## 待核\n\n" + "".join(f"- {q}\n" for q in (note.gaps or ["无"]))
    if fields["关联"] != "无":
        design += "\n## 回到设计问题\n\n" + " · ".join(f"[[{n}]]" for n in fields["关联"].split("、")) + "\n"
    return {WIKI_DIR / "sources" / (note.source + ".md"): seal(original),
            WIKI_DIR / "syntheses" / (note.design + ".md"): seal(design)}


def existing_pages() -> dict[str, Path]:
    pages = {}
    names = set()
    for p in WIKI_DIR.rglob("*.md"):
        require(p.resolve().is_relative_to(WIKI_DIR.resolve()) and not p.is_symlink(), f"检查链接 {p}")
        require(p.stem.casefold() not in names, f"短名重复 {p.stem}")
        pages[p.stem] = p
        names.add(p.stem.casefold())
    for page in (LOG_FILE, OVERVIEW_FILE, INDEX_FILE):
        require(pages.get(page.stem) == page, f"缺少控制页 {page.name}")
    return pages


def rule_diff(before, after):
    """Moving a note down a line need not reopen every comparison that uses it."""
    def parts(text):
        blocks = RULE.split(text.partition(STAMP)[0])
        scope = re.search(r"^研究范围：(.+)$", blocks[0], re.M)
        catalog = dict(re.findall(r"^- \[([A-Z0-9]+) · (.+)$", blocks[0], re.M))
        rules = {k: re.sub(r"^原稿第 \d+ 行$", "", b, flags=re.M).strip()
                 for k, b in zip(blocks[1::2], blocks[2::2])}
        return scope and scope[1], catalog, rules

    v1, refs1, old = parts(before)
    v2, refs2, new = parts(after)
    removed = old.keys() - new.keys()
    require(not removed, f"不可删除旧编号 {sorted(removed)}")
    changed = set()
    for k, body in old.items():
        codes = re.findall(r"\[([A-Z0-9]+) · ", body)
        if v1 != v2 or body != new[k] or any(refs1.get(c) != refs2.get(c) for c in codes):
            changed.add(k)
    return {"added": sorted(new.keys() - old.keys()), "changed": sorted(changed)}


def coverage(note):
    rows = [r for section in note.sections.values() for r in section]
    types = {v[1] for v in note.refs.values()}
    observed = {code.split("@")[0] for r in rows if r.kind == "观察" for code in r.refs.split("；")}
    video = {note.refs[c][1] for c in observed} & VIDEO
    gaps = []
    if not types - VIDEO - {"截图"}:
        gaps.append("缺图文或配置")
    if not video:
        gaps.append("缺视频画面观察")
    elif "实机" not in video:
        gaps.append("只有演示观察，缺连续实机")
    if not note.decisions:
        gaps.append("缺跨规则决策分析")
    return dict(systems=len(note.sections), references=len(note.refs), records=len(rows),
                decisions=len(note.decisions), evidence=Counter(r.kind for r in rows),
                locators=sum(len(r.refs.split("；")) for r in rows),
                open_questions=len(note.gaps), limitations=gaps)


def current_pages(note, get=read_file):
    """Compare both outputs, including the capture date and any manual edits."""
    text = get(WIKI_DIR / "sources" / (note.source + ".md"))
    meta = properties(text)
    if scalar(meta.get("source_sha256", "")) != digest(note.data):
        return False
    day = scalar(meta.get("last_updated", ""))
    return bool(day) and all(get(p) == body for p, body in render(note, day).items())


def check_parents(notes, existing):
    """Only a main draft can have supplements. Order within a batch doesn't matter."""
    batch = {n.name: n for n in notes}
    roots = {}
    for note in notes:
        parent = note.fields.get("补充")
        design = WIKI_DIR / "syntheses" / (note.design + ".md")
        previous = existing.get(design)
        if previous:
            old = re.search(r"^补充 \[\[(.+?)设计还原\]\]，适用条件", previous, re.M)
            require((old and old[1]) == parent, f"{note.name} 不可改挂主稿，请另建补编")
        if not parent:
            continue
        if parent in batch:
            root = batch[parent]
        else:
            if parent not in roots:
                path = PUBLIC / (parent + ".md")
                require(path.is_file() and not path.is_symlink(), f"未知关联，未找到主稿 {parent}")
                root = parse(path.read_bytes())
                require(root.name == parent and current_pages(root, existing.get),
                        f"主稿 {parent} 尚未入库或需要复核，请先处理或加入本批")
                roots[parent] = root
            root = roots[parent]
        require("补充" not in root.fields, f"{note.name} 补编须直接指向主稿，不能指向补编 {parent}")


def plan(notes: list[Note], allow_revision=False):
    pages = existing_pages()
    names = {name.casefold(): path for name, path in pages.items()}
    require(not PUBLIC.is_symlink() and not RAW_DIR.is_symlink() and not WIKI_DIR.is_symlink(),
            "请在真实实验库根目录运行，避免写入其他库")
    existing = {p: read_file(p) for p in pages.values()}
    check_parents(notes, existing)
    deltas = {}
    mapped = {scalar(properties(t).get("source_file", "")): p for p, t in existing.items()
              if p.parent.name == "sources"}
    changes = {}
    index, overview, log = (existing[p] for p in (INDEX_FILE, OVERVIEW_FILE, LOG_FILE))
    additions, revisions, consumers, known = [], [], {}, set()
    for note in notes:
        require(note.name.casefold() not in known, f"重复稿件 {note.name}")
        known.add(note.name.casefold())
        raw = note.raw
        require(not raw.is_symlink() and raw.resolve().is_relative_to(PUBLIC.resolve()), f"非法路径 {raw}")
        if raw.exists():
            require(raw.read_bytes() == note.data, f"{raw.name} 已有不同的原稿，保留原件。请选用补编短名或直接读取现稿")
        else:
            changes[raw] = note.data
        rel = raw.relative_to(REPO_ROOT).as_posix()
        source = WIKI_DIR / "sources" / (note.source + ".md")
        require(mapped.get(rel, source) == source, f"{rel} 已有来源页")
        require(source not in existing or raw.exists(), f"{note.name} 原稿缺失，请先核对或恢复原稿")
        design = WIKI_DIR / "syntheses" / (note.design + ".md")
        require(source in existing or design not in existing, f"{note.name} 来源页缺失，无法核对旧编号")
        current = existing.get(source, "")
        meta = properties(current)
        same = scalar(meta.get("source_sha256", "")) == digest(note.data)
        day = scalar(meta.get("last_updated", "")) if same else TODAY
        rendered = render(note, day)
        for p, content in rendered.items():
            name = p.stem.casefold()
            require(names.get(name, p) == p, f"短名已被其他页面占用 {p.stem}")
            names[name] = p
            if p in existing and content != existing[p]:
                require_editable(p)
                base, sep, _ = existing[p].rpartition(STAMP)
                require(sep and seal(base) == existing[p], f"{p.name} 有手工编辑或非本工具生成，请另写修订提案")
            if p not in existing or content != existing[p]:
                changes[p] = content.encode()
        if not any(p in changes for p in rendered):
            continue
        if current:
            require(scalar(meta.get("source_file", "")) == rel, f"{source.name} 关联其他原稿")
            deltas[note.name] = rule_diff(current, rendered[source])
            affected = set(deltas[note.name]["changed"])
            revisions.append(note.name)
            consumers[note.name] = sorted(p.stem for p, t in existing.items()
                if p not in rendered and any(Path(k).name == note.source and h in affected for k, h in wikilink_refs(t)))
        else:
            additions.append(note.name)
            if "## 公开游戏研究\n" not in index:
                index += "\n## 公开游戏研究\n"
            # Keep entries inside the public research section even if users append other sections.
            start = index.index("## 公开游戏研究\n") + len("## 公开游戏研究\n")
            link = f" · 补充 [[{note.fields['补充']}设计还原]]" if "补充" in note.fields else ""
            index = index[:start] + f"\n- [[{note.design}]] · [[{note.source}]]{link}\n" + index[start:]
        log += f"\n## [{TODAY}] ingest | {note.source}\n\n"
        log += f"公开研究 · [[{note.design}]] · {note.fields['版本']} · {len(note.refs)} 项资料，"
        log += f"{sum(map(len, note.sections.values()))} 条记录。"
        if note.name in deltas:
            for label, key in [("新增", "added"), ("复核", "changed")]:
                if deltas[note.name][key]:
                    log += label + " " + "、".join(deltas[note.name][key]) + "。"
        if consumers.get(note.name):
            log += "直接引用待复核：" + "、".join(consumers[note.name]) + "。"
        log += "\n"
    if additions and "[[index#公开游戏研究" not in overview:
        overview += "\n## 公开游戏研究\n\n[[index#公开游戏研究|按游戏查设计还原、规则来源与待核项]]\n"
    for p, content in [(INDEX_FILE, index), (OVERVIEW_FILE, overview), (LOG_FILE, log)]:
        if existing[p] != content:
            changes[p] = content.encode()
    for p, data in changes.items():
        if p.is_relative_to(WIKI_DIR):
            require_editable(p)
            require(not p.is_symlink() and not p.parent.is_symlink(), f"拒绝写入软链接 {p}")
            if p.stem not in {"overview", "index", "log"}:
                for name, _ in wikilink_refs(data.decode()):
                    require(not name or name in pages or any(x.stem == name for x in changes), f"未知关联 {name}")
    summary = dict(new=additions, revisions=revisions, delta=deltas, review=consumers,
                   blocked=bool(revisions and not allow_revision),
                   files=[p.relative_to(REPO_ROOT).as_posix() for p in changes],
                   counts={n.name: coverage(n) for n in notes})
    expected = {p: existing.get(p) for p in changes}
    return changes, summary, expected


def audit_vault():
    pages = {k: p for k, p in existing_pages().items() if k not in {"lint-report", "health-report"}}
    result = audit(pages, {k: read_file(p) for k, p in pages.items()}, [], include_health=True)
    errors = [v for v in result["errors"] if not v.startswith("待入库 ")]
    require(not errors, "批次校验失败：" + "、".join(errors[:8]))
    return result


def put(path, data, previous):
    """Write a complete file. Never overwrite a new raw note or a concurrent edit."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.close()
            if previous is None:
                os.link(temp, path)
            else:
                require(not path.is_symlink() and path.read_bytes() == previous,
                        f"检查后文件已变，请重试 {path}")
                temp.chmod(path.stat().st_mode & 0o777)
                temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def apply_changes(changes, expected):
    """Validate once per batch. Keep new raw drafts outside the vault until preflight succeeds."""
    previous, written, created, times = {}, [], [], {}
    try:
        for p, data in changes.items():
            require(not p.is_symlink() and not p.parent.is_symlink(), f"拒绝写入软链接 {p}")
            if p.is_relative_to(PUBLIC):
                require(not p.exists(), f"保留原稿 {p}")
            else:
                require_editable(p)
            if p.exists():
                stat = p.stat()
                times[p] = stat.st_atime_ns, stat.st_mtime_ns
            before = previous[p] = p.read_bytes() if p.exists() else None
            normalized = None if before is None else before.decode().replace("\r\n", "\n").replace("\r", "\n")
            require(normalized == expected[p], f"预检后文件已变，请重试 {p}")
            if not p.parent.exists():
                p.parent.mkdir()
                created.append(p.parent)
            put(p, data, before)
            written.append(p)
        return audit_vault()
    except BaseException:
        for p in reversed(written):
            if p.is_symlink() or not p.exists() or p.read_bytes() != changes[p]:
                print(f"写入后文件再有改动，保留现场 {p}", file=sys.stderr)
            elif previous[p] is None:
                p.unlink()
            else:
                put(p, previous[p], changes[p])
                os.utime(p, ns=times[p])
        for folder in reversed(created):
            if not any(folder.iterdir()):
                folder.rmdir()
        raise


def search_key(value):
    """Match spelling, punctuation and Chinese sequel suffixes, without guessing the game."""
    value = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"(?<=\d)代$", "", re.sub(r"[\W_]+", "", value))


def public_paths():
    """Raw notes live directly under PUBLIC. Include case variants or flag misnamed files."""
    require(not PUBLIC.is_symlink() and not RAW_DIR.is_symlink(), "请在真实实验库根目录运行")
    return sorted(p for p in PUBLIC.rglob("*") if p.suffix.casefold() == ".md")


def brief(games, topic=""):
    """Find the relevant public material before collecting more. No external calls."""
    require(not WIKI_DIR.is_symlink(), "请在实验库真实路径下查找")
    term = search_key(topic) if topic else ""
    require(not topic or term, "检索词不能为空")
    notes = {}
    for path in public_paths():
        require(path.is_file() and not path.is_symlink(), f"不是普通文件 {path}")
        note = parse(path.read_bytes())
        require(path == note.raw, f"原稿与短名不符 {path.name}")
        notes[note.name] = note
    for n in notes.values():
        if "补充" in n.fields:
            parent = notes.get(n.fields["补充"])
            require(parent and "补充" not in parent.fields, f"{n.name} 找不到直接对应的主稿")
    consumers = {}
    if term and notes:
        sources = {n.source for n in notes.values()}
        for name, p in existing_pages().items():
            if p.parent.name not in {"concepts", "syntheses"}:
                continue
            for other, key in wikilink_refs(read_file(p)):
                source = Path(other).name
                if key and source in sources and name != source.removesuffix("研究证据") + "设计还原":
                    consumers.setdefault((source, key), set()).add(name)
    result = {}
    for game in games:
        query = search_key(game)
        require(query, "游戏短名不能为空")
        # The short mod title alone can collide across host games. Only accept
        # the shorthand if the note also lists a combined host + mod alias.
        parts = re.split(r"(?:的\s*)?(?<![a-z])(?:mod(?![a-z])|模组)",
                         unicodedata.normalize("NFKC", game).casefold(), maxsplit=1)
        host, mod = map(search_key, parts) if len(parts) == 2 else ("", "")
        matches, combined, related = [], [], []
        for n in notes.values():
            aliases = [] if n.fields["别名"] == "无" else n.fields["别名"].split("、")
            names = [search_key(a) for a in [n.name, *aliases]]
            if query in names:
                matches.append(n.fields.get("补充", n.name))
            elif host and mod and mod in names and any(
                    name.endswith(mod) and len(name) > len(mod) and host.endswith(name[:-len(mod)])
                    for name in names):
                combined.append(n.fields.get("补充", n.name))
            elif any(query in name for name in names) or (mod and mod in names):
                related.append(n.name)
        if not matches:
            matches = combined
        selected = []
        for n in notes.values():
            parent = n.fields.get("补充", n.name)
            if parent not in matches:
                continue
            page = WIKI_DIR / "sources" / (n.source + ".md")
            design = WIKI_DIR / "syntheses" / (n.design + ".md")
            require(all(not p.is_symlink() and p.resolve().is_relative_to(WIKI_DIR.resolve())
                        for p in (page, design)), "来源或设计页链接异常")
            record = dict(name=n.name, parent=parent, version=n.fields["版本"], date=n.fields["查阅"],
                          raw=n.raw.relative_to(REPO_ROOT).as_posix(), design=n.design,
                          needs_review=not current_pages(n), coverage=coverage(n),
                          systems=list(n.sections), gaps=n.gaps,
                          references={code: ref[0] for code, ref in n.refs.items()})
            if topic:
                record["hits"] = [
                    dict(key=f"{n.source}#{r.key}", title=r.title, kind=r.kind,
                         claim=r.claim, locators=r.refs,
                         used_in=sorted(consumers.get((n.source, r.key), ())))
                    for section, rows in n.sections.items() for r in rows
                    if term in search_key(" ".join((section, r.title, r.claim, r.key)))
                ]
            selected.append(record)
        result[game] = dict(matches=list(dict.fromkeys(matches)), notes=selected,
                            possible=[] if matches else related)
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("draft", nargs="*", type=Path, help="研究稿路径。省略时读取 raw/公开研究/*.md")
    ap.add_argument("--brief", nargs="+", help="按游戏短名或别名查已有版本、资料与待核项")
    ap.add_argument("--topic", help="在 --brief 命中的主稿和补编中找机制或编号")
    ap.add_argument("--apply", action="store_true", help="写入新增原稿和对应的 Wiki 页面")
    ap.add_argument("--accept-revision", action="store_true", help="核对影响后允许重编已有的受管页面")
    ap.add_argument("--verify", action="store_true", help="对已有稿件检查是否仍需更新")
    ap.add_argument("--strict", action="store_true", help="可选，逐稿加查图文或配置、实机观察和关键选择是否同时存在。此项不判定作品完成度")
    ap.add_argument("--evidence", type=Path, help="另核本地 JSON 证据表中的行号、页码、时间窗或定位词")
    args = ap.parse_args(argv)
    try:
        if args.brief:
            require(not (args.draft or args.apply or args.verify or args.evidence or args.accept_revision or args.strict),
                    "--brief 只读，仅与 --topic 组合")
            print(json.dumps(brief(args.brief, args.topic), ensure_ascii=False, indent=2))
            return 0
        require(args.topic is None, "--topic 需要 --brief 指定游戏")
        require(not (args.apply and args.verify), "预检与写入分开运行")
        paths = args.draft or public_paths()
        require(paths, "未找到公开研究稿")
        notes = []
        for path in paths:
            require(path.is_file() and not path.is_symlink(), f"不是普通文件 {path}")
            note = parse(path.read_bytes())
            if path.resolve().is_relative_to(RAW_DIR.resolve()):
                require(path.resolve() == note.raw.resolve(), f"原稿与短名不符 {path.name}")
            notes.append(note)
        changes, summary, expected = plan(notes, args.accept_revision)
        if args.evidence:
            from tools.research_evidence import check_evidence
            summary["locations"] = check_evidence(notes, args.evidence)
        if args.strict and any(item["limitations"] for item in summary["counts"].values()):
            summary["blocked"] = True
        checked = None
        if args.apply and changes and not summary["blocked"]:
            checked = apply_changes(changes, expected)
            summary["applied"] = True
        elif (args.verify or args.apply) and not changes:
            checked = audit_vault()
        if checked is not None:
            summary["audit"] = checked
            summary["pending"] = checked["errors"]
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return int((args.verify and (bool(changes) or bool(summary.get("pending"))))
                   or ((args.apply or args.strict) and summary["blocked"]))
    except (ValueError, OSError) as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
