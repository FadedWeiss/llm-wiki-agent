"""Offline regression tests. Exercise the same linked tools/ as a local vault."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools import _utils, ingest


class GameDesignWikiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "tools").symlink_to(Path(__file__).resolve().parents[1] / "tools", target_is_directory=True)
        self.wiki = self.root / "wiki"
        for folder in ("sources", "concepts", "syntheses"):
            (self.wiki / folder).mkdir(parents=True)
        self.raw = self.root / "raw" / "记录 A.md"
        self.raw.parent.mkdir()
        self.raw.write_bytes("第一轮可以换位。\r\n第二轮只许原地等待。\r\n".encode())
        self.source = self.wiki / "sources" / "规则.md"
        self.concept = self.wiki / "concepts" / "换位.md"
        self.matrix = self.wiki / "syntheses" / "位置-比较.md"
        digest = hashlib.sha256(self.raw.read_bytes()).hexdigest()
        self.page(self.source, "source", """
原文路径：raw/记录 A.md
## R01
原稿第 1 行
原文摘录：第一轮可以换位。
## R02
原稿第 2 行
原文摘录：第二轮只许原地等待。
见 [[换位]]、[[位置-比较]]。
""", f'source_file: "raw/记录 A.md"\nsource_sha256: "{digest}"\n')
        self.page(self.concept, "concept", "能否改变站位？[[规则#R01|第一轮]] [[位置-比较]] [[index]]")
        self.page(self.matrix, "synthesis", r"""
| 设计问题 | 甲 | 乙 |
| --- | --- | --- |
| 能换位吗？ | 可以 [[规则#R01\|一]] | 否 [[规则#R02\|二]] |
见 [[换位]]、[[log]]。
""")
        (self.wiki / "overview.md").write_text("设计问题的入口。" * 20 + "[[换位]]")
        (self.wiki / "index.md").write_text("[[规则]] [[换位|位置]] [对照](syntheses/位置-比较.md)")
        (self.wiki / "log.md").write_text("## [2026-01-01] ingest | 规则\n")

    def page(self, path, kind, body, extra=""):
        sources = "[]" if kind == "source" else '["规则"]'
        aliases = '["重新排布"]' if kind == "concept" else "[]"
        path.write_text(
            f'---\ntitle: "{path.stem}"\ntype: {kind}\ntags: []\naliases: {aliases}\n'
            f"sources: {sources}\nlast_updated: 2026-01-01\nstatus: 草稿\nreviewed: false\n"
            f"{extra}---\n{body}\n" + "记录当次选择的条件。" * 12, encoding="utf-8"
        )

    def command(self, *args, code=0):
        run = subprocess.run([sys.executable, "-B", *args], cwd=self.root,
                             capture_output=True, encoding="utf-8")
        self.assertEqual(run.returncode, code, run.stderr + run.stdout)
        return run.stdout

    def audit(self, *args, code=0):
        return json.loads(self.command("tools/check.py", "--json", *args, code=code))

    def test_linked_workspace_and_local_search(self):
        report = self.audit()
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["counts"]["cells"], 2)
        self.assertEqual(report["counts"]["quotes"], 2)
        self.assertIn("up to date", self.command("tools/refresh.py", "--dry-run"))
        self.command("tools/ingest.py", "--validate-only")
        self.command("-c", """
from tools import build_graph, lint, query
pages = lint.all_wiki_pages()
assert not lint.find_broken_links(pages)
assert not lint.find_missing_entities(pages)
assert not lint.find_orphans(pages)
assert not build_graph.find_phantom_hubs(pages, min_refs=1)
assert '换位' in [p.stem for p in query.find_relevant_pages('重新排布', query.read_file(query.INDEX_FILE))]
""")

    def test_unreadable_page_preserves_json_report(self):
        self.source.write_bytes(b"\xff")
        for flags in ((), ("--plan",)):
            self.assertIn("规则.md 无法按 UTF-8 读取页面", self.audit(*flags, code=1)["errors"])

    def test_plan_tracks_changed_missing_new_empty_skipped_and_manual(self):
        self.raw.write_bytes(self.raw.read_bytes().replace(b"\r\n", b"\n"))
        (self.raw.parent / "新.md").write_text("新资料")
        (self.raw.parent / "空.md").write_text("\ufeff \n")
        (self.raw.parent / "原件.pdf").touch()
        self.concept.write_text(self.concept.read_text().replace("reviewed: false", "reviewed: true"))
        self.matrix.write_text(self.matrix.read_text() + "\n<!-- manual -->")
        plan = self.audit("--plan")
        self.assertEqual(plan["new"], ["raw/新.md"])
        self.assertEqual(plan["empty"], ["raw/空.md"])
        self.assertEqual(plan["skipped"], ["raw/原件.pdf"])
        self.assertEqual(set(plan["protected"]), {"换位", "位置-比较"})
        change = plan["changed"]["raw/记录 A.md"]
        self.assertEqual(set(change["review"]), {"位置-比较", "换位"})
        self.assertFalse(change["missing"])
        self.assertIn("1 stale", self.command("tools/refresh.py", "--dry-run"))
        self.assertIn("版本已变化", str(self.audit(code=1)["errors"]))
        self.raw.unlink()
        self.assertTrue(self.audit("--plan")["changed"]["raw/记录 A.md"]["missing"])

    def test_bad_evidence_and_moved_quotes(self):
        original = self.source.read_text()
        for bad in ("摘录：伪造。", "摘录：第二轮只许原地等待。", "摘录： "):
            with self.subTest(bad=bad):
                self.source.write_text(original.replace("摘录：第一轮可以换位。", bad))
                self.assertIn("规则#R01", str(self.audit(code=1)["errors"]))
        self.source.write_text(original.replace("## R02", "## R01"))
        self.assertIn("编号重复", str(self.audit(code=1)["errors"]))

    def test_invalid_cell_anchor_declaration_and_index(self):
        original = self.matrix.read_text()
        self.matrix.write_text(original.replace(r"[[规则#R02\|二]]", ""))
        self.assertIn("第 3 列", str(self.audit(code=1)["errors"]))
        self.matrix.write_text(original.replace("R02", "R99"))
        self.assertIn("无效锚点", str(self.audit(code=1)["errors"]))
        self.matrix.write_text(original.replace('["规则"]', "[]"))
        self.assertIn("正文规则引用不一致", str(self.audit(code=1)["errors"]))
        (self.wiki / "index.md").write_text("换位（此处没有链接）")
        self.assertIn("on_disk_not_in_index", str(self.audit(code=1)["errors"]))
        self.command("tools/ingest.py", "--validate-only", code=1)

    def test_duplicate_source_and_path_escape(self):
        copy = self.source.with_name("另一页.md")
        copy.write_text(self.source.read_text())
        self.assertIn("重复入库", str(self.audit(code=1)["errors"]))
        copy.unlink()
        self.source.write_text(self.source.read_text().replace("raw/记录 A.md", "raw/../wiki/index.md"))
        self.assertIn("不在 raw", str(self.audit(code=1)["errors"]))
        self.raw.unlink()
        self.raw.symlink_to(self.wiki / "log.md")
        self.assertIn("raw 外部", str(self.audit("--plan", code=1)["errors"]))

    def test_preflight_preserves_whole_write_set(self):
        self.command("-c", """
import json
from unittest.mock import patch
from tools import ingest, _utils
target = ingest.WIKI_DIR / 'concepts' / '换位.md'
new_page = ingest.WIKI_DIR / 'sources' / 'new.md'
for marker in ['---\\nreviewed: true\\n---', '<!-- manual -->']:
    target.write_text(marker)
    data = dict(slug='new', source_page='new', concept_pages=[dict(path='concepts/换位.md',content='changed')])
    with patch.object(ingest, 'call_llm', return_value=json.dumps(data)):
        try:
            ingest.ingest('raw/记录 A.md')
        except PermissionError:
            pass
        else:
            raise AssertionError('manual content was not protected')
        assert not new_page.exists() and target.read_text() == marker
try:
    _utils.write_file(ingest.WIKI_DIR / '../raw/记录 A.md', 'changed')
except ValueError:
    pass
else:
    raise AssertionError('write escaped the wiki')
""")
        self.assertIn("第一轮", self.raw.read_text())

    def test_conversion_keeps_existing_markdown(self):
        pdf = self.raw.with_suffix(".pdf")
        pdf.touch()
        before = self.raw.read_bytes()
        module = Mock()
        module.MarkItDown.return_value.convert.return_value.text_content = "转换结果"
        with patch.dict(sys.modules, {"markitdown": module}):
            self.assertEqual(ingest.convert_to_md(pdf), "转换结果")
        self.assertEqual(self.raw.read_bytes(), before)

    def test_link_resolution(self):
        content = r"[[#章节]] [[样例#R01|说明]] [[sources/样例.md#R01\|表格]]"
        self.assertEqual(list(_utils.wikilink_refs(content)),
                         [("", "章节"), ("样例", "R01"), ("sources/样例", "R01")])
        self.assertEqual(_utils.extract_wikilinks(content, unique=True), ["样例"])
