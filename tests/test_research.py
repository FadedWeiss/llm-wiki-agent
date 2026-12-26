"""Offline integration coverage, with tools/ linked exactly like a private vault."""
import csv
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.research import parse
from tools.research_frames import clock

ROOT = Path(__file__).resolve().parents[1]

SAMPLE = """# 测试甲
版本：测试稿一
查阅：2026-01-01
别名：用例甲
导读：仓库被占后，路上的运输队还找得到能交货的地方吗？
关联：无
## 资料
- [M](https://example.org/test.pdf) 手册｜测试书
- [V](https://www.bilibili.com/video/example/?p=2) 实机｜测试录像
- [S](https://github.com/example/project/blob/rev/test) 源码｜测试配置
## 关键选择
- 看到仓库易主后要不要改道？｜A01 A02｜先看能否送达，再看收益何时入账。
## 交付
> 哪个时刻收钱？
- A01 送货｜明示｜M@2–3；S@2-4｜到仓时结算。
- A02 变化｜观察｜V@01:04-01:05｜车辆接近仓库时，余额显示增长。
## 待核
- 仓库易主后能否改道？
"""


class ResearchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.wiki = self.root / "wiki"
        self.raw = self.root / "raw"
        self.raw.mkdir()
        self.wiki.mkdir()
        (self.root / "tools").symlink_to(ROOT / "tools", target_is_directory=True)
        for name in ("index.md", "overview.md", "log.md"):
            shutil.copy(ROOT / "wiki" / name, self.wiki)
        self.note = self.root / "input.md"
        self.note.write_text(SAMPLE)
        self.stored = self.raw / "公开研究" / "测试甲.md"
        self.source = self.wiki / "sources" / "测试甲研究证据.md"
        self.design = self.wiki / "syntheses" / "测试甲设计还原.md"

    def cli(self, *args, tool="research", ok=True):
        proc = subprocess.run([sys.executable, "-B", f"tools/{tool}.py", *map(str, args)],
                              cwd=self.root, text=True, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 0 if ok else 1, proc.stdout + proc.stderr)
        return proc.stdout if ok else proc.stdout + proc.stderr

    def snapshot(self):
        return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
                for d in (self.raw, self.wiki) for p in d.rglob("*")}

    def test_preview_apply_local_links_and_no_op(self):
        before = self.snapshot()
        preview = json.loads(self.cli("--research", self.note, "--strict", tool="ingest"))
        self.assertEqual(preview["new"], ["测试甲"])
        self.assertEqual(before, self.snapshot())
        applied = json.loads(self.cli("--research", "--apply", self.note, tool="ingest"))
        checks = json.loads(self.cli("--json", tool="check"))
        checks["health"] = json.loads(self.cli("--json", tool="health"))
        self.assertEqual(applied["audit"], checks)
        self.assertEqual(self.note.read_bytes(), self.stored.read_bytes())
        for text in ("?p=2&t=64", "#page=2", "#L2-L4", "原文摘录：到仓时结算。"):
            self.assertIn(text, self.source.read_text())
        self.assertIn("[[测试甲研究证据#A01|明示 A01]]", self.design.read_text())
        written = self.snapshot()
        self.assertFalse(json.loads(self.cli("--verify", "--strict"))["files"])
        self.assertFalse(json.loads(self.cli(self.stored.parent, tool="ingest"))["files"])
        self.assertFalse(json.loads(self.cli("--apply"))["files"])
        self.assertEqual(written, self.snapshot())

    def test_conflict_within_one_release(self):
        draft = SAMPLE.replace("源码", "配置").replace("## 待核", """- A03 胜线｜分歧｜S@位置｜两处所需比例不同。
## 待核""")
        for loc in ("设置.xml:2-8；S@提示.csv:2", "设置.xml:2-8；S@设置.xml:9", "2–8；S@9"):
            with self.subTest(loc=loc):
                parse(draft.replace("位置", loc).encode())
        for loc in ("2", "2–8；S@8-10", "设置.xml:2；S@./设置.xml:2",
                    "设置.xml:2；S@2", "设置.xml:2；S@../提示.csv:3", "2-1；S@4"):
            with self.subTest(loc=loc), self.assertRaises(ValueError):
                parse(draft.replace("位置", loc).encode())

    def test_two_sections_in_one_manual_and_compact_tables(self):
        note = SAMPLE.replace("## 待核", """- A03 例外｜分歧｜M@3§甲；M@3§乙｜两节给出不同的入账条件。
## 待核""").replace("源码", "配置").replace("S@2-4", "S@表.ini:5；S@表.ini:8；S@另一表.ini:9")
        self.note.write_text(note)
        self.cli("--apply", self.note)
        self.cli("--verify")
        source = self.source.read_text()
        self.assertIn("3§甲", source)
        self.assertIn("3§乙", source)
        self.assertIn("表.ini:5、8", source)
        self.assertIn("另一表.ini:9", source)
        self.assertEqual(source.count("https://github.com/example/project/blob/rev/test"), 2)
        with self.assertRaises(ValueError):
            parse(note.replace("3§乙", "3§甲").encode())
        self.stored.write_text(note.replace("测试配置", "测试配置第二版"))
        self.assertEqual(json.loads(self.cli())["delta"]["测试甲"]["changed"], ["A01"])

    def test_preserve_reviewed_and_handle_missing_sources(self):
        self.cli("--apply", self.note)
        old = self.design.read_text()
        self.design.write_text(old.replace("reviewed: false", "reviewed: true"))
        before = self.snapshot()
        self.assertIn("受保护", self.cli("--apply", "--accept-revision", ok=False))
        self.assertEqual(before, self.snapshot())
        self.design.write_text(old)
        self.stored.unlink()
        before = self.snapshot()
        self.cli("--verify", ok=False)
        self.assertIn("原稿缺失", self.cli(self.note, "--apply", ok=False))
        self.assertEqual(before, self.snapshot())

    def test_dangling_parent_and_managed_page_repair(self):
        self.cli(self.note, "--apply")
        self.design.unlink()
        self.assertIn("测试甲", json.loads(self.cli())["revisions"])
        self.cli("--apply", "--accept-revision")
        self.assertTrue(self.design.is_file())
        self.note.write_text(SAMPLE.replace("# 测试甲", "# 续编\n补充：不存在"))
        before = self.snapshot()
        self.assertIn("未知关联", self.cli(self.note, "--apply", ok=False))
        self.assertEqual(before, self.snapshot())
        self.source.unlink()
        before = self.snapshot()
        self.assertIn("来源页缺失", self.cli("--apply", ok=False))
        self.assertEqual(before, self.snapshot())

    def test_invalid_inputs(self):
        for old, new in [("A02 变化", "A01 变化"), ("A01 A02", "A01 A04"),
                         ("01:04-01:05", "01:06-01:05"), ("01:04-01:05", "01:04-01:60"),
                         ("V@01:04-01:05", "M@5"), ("M@2–3；S@2-4", "V@00:02-00:05"),
                         ("M@2–3", "M@0"), ("S@2-4", "S@7-3"), ("明示", "断言"),
                         ("M@2–3", "X@3"), ("测试甲", "../题"), ("## 交付", "## 待核"),
                         ("到仓时", "[[ghost]]"), ("到仓时", "<script>"), ("实机", "字幕"),
                         ("测试书", "[点此](file:///etc)"), ("观察", "分歧"),
                         ("https://example.org", "file:///tmp"), ("测试书", "甲｜乙](javascript:0)")]:
            with self.subTest(new=new), self.assertRaises(ValueError):
                parse(SAMPLE.replace(old, new).encode())

    def test_protection_and_batch_rollback(self):
        other = self.root / "another.md"
        other.write_text(SAMPLE.replace("测试甲", "测试乙").replace("关联：无", "关联：幽灵页"))
        before = self.snapshot()
        self.assertIn("未知关联", self.cli(self.note, other, "--apply", ok=False))
        self.assertEqual(before, self.snapshot())
        # Bad link in an unrelated page is discovered only during the global audit.
        with (self.wiki / "overview.md").open("a") as f:
            f.write("\n[[无此目标]]\n")
        before = self.snapshot()
        self.assertIn("校验失败", self.cli(self.note, "--apply", ok=False))
        self.assertEqual(before, self.snapshot())

    def test_protected_existing_raw_and_page(self):
        self.cli(self.note, "--apply")
        self.note.write_text(SAMPLE.replace("送货", "改道"))
        self.assertIn("保留原件", self.cli(self.note, "--apply", "--accept-revision", ok=False))
        self.assertEqual(self.stored.read_text(), SAMPLE)
        for extra in ("\n人工加的条款\n", "\n<!-- manual -->\n"):
            self.design.write_text(self.design.read_text() + extra)
            existing = self.snapshot()
            self.cli("--apply", "--accept-revision", ok=False)
            self.assertEqual(existing, self.snapshot())

    def test_incremental_rule_impact_and_renumbering(self):
        self.cli(self.note, "--apply")
        with (self.wiki / "overview.md").open("a") as f:
            f.write("\n[[测试甲研究证据#A02]]\n")
        with (self.wiki / "index.md").open("a") as f:
            f.write("\n[[测试甲研究证据#A01]]\n")
        changed = SAMPLE.replace("到仓时", "卸货时").replace("## 交付", "\n## 交付")
        self.stored.write_text(changed)
        before = self.snapshot()
        report = json.loads(self.cli("--apply", ok=False))
        self.assertEqual(report["review"], {"测试甲": ["index"]})
        self.assertEqual(report["delta"]["测试甲"], dict(added=[], changed=["A01"]))
        self.assertEqual(before, self.snapshot())
        self.cli("--apply", "--accept-revision")
        self.cli("--verify")
        self.stored.write_text(changed.replace("测试稿一", "测试稿二"))
        self.assertEqual(json.loads(self.cli())["review"]["测试甲"], ["index", "overview"])
        self.stored.write_text(changed.replace("A02", "A03"))
        self.assertIn("不可删除旧编号", self.cli("--apply", "--accept-revision", ok=False))

    def test_new_supplement_and_verification_of_other_pages(self):
        self.cli(self.note, "--apply")
        self.note.write_text(SAMPLE.replace("# 测试甲", "# 测试甲续\n补充：测试甲"))
        before = self.snapshot()
        self.cli("--apply", self.note)
        after = self.snapshot()
        for p in (self.design, self.stored, self.source):
            self.assertEqual(before[str(p)], after[str(p)])
        self.assertIn("补充 [[测试甲设计还原]]", (self.wiki / "index.md").read_text())
        with (self.wiki / "overview.md").open("a") as f:
            f.write("\n[[测试甲研究证据#A99]]\n")
        self.assertIn("无效锚点", self.cli("--verify", ok=False))

    def test_documented_patch_does_not_require_video_or_invented_followup(self):
        draft = """# 测试甲
版本：测试修订版
查阅：2026-01-01
别名：无
导读：只说明本版修过什么。
关联：无
## 资料
- [P](https://example.org/notes) 补丁｜版本公告
## 商路
> 仓库易主还会冻结车辆吗？
- A01 商路修复｜明示｜P@商路修复｜公告列出修复仓库易主时商车冻结的问题。
## 待核
- 无
"""
        self.note.write_text(draft)
        result = json.loads(self.cli(self.note, "--apply"))
        counts = result["counts"]["测试甲"]
        self.assertTrue(result["applied"])
        self.assertIn("缺视频画面观察", counts["limitations"])
        self.assertEqual(counts["open_questions"], 0)
        self.assertIn("## 待核\n\n- 无\n", self.design.read_text())
        self.assertFalse(json.loads(self.cli("--verify"))["files"])
        self.assertTrue(json.loads(self.cli("--verify", "--strict", ok=False))["blocked"])
        for invalid in (draft + "- 仍有疑问\n", draft.split("## 待核")[0],
                        draft.replace("｜明示｜", "｜观察｜")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse(invalid.encode())

    def test_mixed_inputs_and_weak_evidence(self):
        self.stored.parent.mkdir()
        self.stored.write_text(SAMPLE)
        self.assertIn("未调用外部模型", self.cli(self.raw, self.note, tool="ingest", ok=False))
        self.stored.write_text(SAMPLE.replace("实机", "演示"))
        before = self.snapshot()
        result = json.loads(self.cli("--strict", "--apply", ok=False))
        self.assertTrue(result["blocked"])
        self.assertEqual(before, self.snapshot())
        self.assertIn("缺连续实机", str(result))
        self.cli(self.stored, tool="ingest")
        self.assertIn("tools/ingest.py --research", self.cli("--force", tool="refresh"))

    def test_symlinks_and_mismatched_names(self):
        (self.raw / "公开研究").symlink_to(self.root)
        self.assertIn("真实实验库", self.cli(self.note, "--apply", ok=False))
        (self.raw / "公开研究").unlink()
        wrong = self.raw / "错名.md"
        wrong.write_text(SAMPLE)
        self.assertIn("短名不符", self.cli(wrong, "--apply", ok=False))
        (self.wiki / "sources").symlink_to(self.root)
        self.cli(self.note, "--apply", ok=False)
        self.assertFalse((self.root / "测试甲研究证据.md").exists())

    def test_lookup_across_supplements_and_existing_references(self):
        self.assertEqual(json.loads(self.cli("--brief", "新游戏"))["新游戏"]["matches"], [])
        self.note.write_text(SAMPLE.replace("用例甲", "用例甲、Test Game Ⅲ"))
        other = self.root / "extra.md"
        other.write_text(SAMPLE.replace("# 测试甲", "# 测试甲新版\n补充：测试甲")
                         .replace("用例甲", "修订案例"))
        self.cli(other, self.note, "--apply")
        duplicate = self.wiki / "syntheses/外部比较.md"
        duplicate.write_text("对照 [[测试甲研究证据#A01|旧交付]]")
        before = self.snapshot()
        result = json.loads(self.cli("--research", "--brief", "用例甲", "修订案例", "Test-Game III",
                                     "甲新", "--topic", "到仓", tool="ingest"))
        for name in ["用例甲", "修订案例", "Test-Game III"]:
            self.assertEqual(result[name]["matches"], ["测试甲"])
            self.assertEqual(len(result[name]["notes"]), 2)
            main, extra = result[name]["notes"]
            self.assertFalse(main["needs_review"] or extra["needs_review"])
            self.assertEqual(main["hits"][0]["key"], "测试甲研究证据#A01")
            self.assertEqual(main["hits"][0]["used_in"], ["外部比较"])
            self.assertEqual(extra["hits"][0]["used_in"], [])
        self.assertEqual(result["甲新"]["possible"], ["测试甲新版"])
        self.cli("--brief", "测试甲", "--apply", ok=False)
        self.cli("--topic", "交付", ok=False)
        self.assertEqual(before, self.snapshot())
        self.design.write_text(self.design.read_text() + "\n本地加注")
        self.assertTrue(json.loads(self.cli("--brief", "用例甲"))["用例甲"]["notes"][0]["needs_review"])

    def test_explicit_mod_with_host(self):
        self.note.write_text(SAMPLE.replace("用例甲", "用例甲、原作测试甲"))
        self.cli(self.note, "--apply")
        names = ["系列原作的Mod 测试甲", "原作模组《用例甲》", "别作的MOD 测试甲", "Modern"]
        result = json.loads(self.cli("--brief", *names))
        self.assertEqual(result[names[0]]["matches"], ["测试甲"])
        for name in names[1:3]:
            self.assertEqual(result[name]["matches"], [])
            self.assertEqual(result[name]["possible"], ["测试甲"])
        self.assertEqual(result[names[3]]["possible"], [])

    def test_parent_integrity(self):
        a, b = self.root / "a.md", self.root / "b.md"
        a.write_text(SAMPLE.replace("# 测试甲", "# 续一\n补充：续二"))
        b.write_text(SAMPLE.replace("# 测试甲", "# 续二\n补充：续一"))
        before = self.snapshot()
        self.assertIn("指向补编", self.cli(a, b, "--apply", ok=False))
        self.assertEqual(before, self.snapshot())
        a.write_text(SAMPLE.replace("# 测试甲", "# 续一\n补充：测试甲"))
        self.cli(a, self.note, "--apply")
        before = self.snapshot()
        self.assertIn("指向补编", self.cli(b, "--apply", ok=False))
        self.assertEqual(before, self.snapshot())
        child = self.stored.with_name("续一.md")
        child.write_text(child.read_text().replace("补充：测试甲\n", ""))
        self.assertIn("不可改挂", self.cli("--apply", "--accept-revision", ok=False))
        self.stored.write_text(SAMPLE.replace("测试稿一", "测试稿二"))
        b.write_text(SAMPLE.replace("# 测试甲", "# 续二\n补充：测试甲"))
        self.assertIn("需要复核", self.cli(b, "--apply", ok=False))

    def test_verify_reports_unrelated_work_without_overwriting(self):
        self.cli(self.note, "--apply")
        other = self.raw / "原来.md"
        other.write_text("另行入库\n")
        before = self.snapshot()
        report = json.loads(self.cli("--verify", ok=False))
        self.assertIn("原来.md", str(report["pending"]))
        self.assertEqual(before, self.snapshot())

    def test_evidence_map(self):
        cfg = self.root / "evidence.json"
        valid = {"M": {"pages": 3}, "V": {"windows": [[63, 65]]}, "S": {"text": "input.md"}}
        for spec in (valid, {"M": {"pages": 2}}, {"V": {"windows": [[0, 64], [64.5, 67]]}},
                     {"S": {"lines": 3}}, {"S": {"text": "../input.md"}}, {"S": {"root": "raw"}}):
            cfg.write_text(json.dumps({"测试甲": spec}))
            report = self.cli("--evidence", cfg, self.note, ok=spec is valid)
            if spec is valid:
                self.assertEqual(json.loads(report)["locations"]["测试甲"]["checked"], 3)
            else:
                self.assertIn("测试甲#A0", report)
        (self.root / "data").mkdir()
        (self.root / "data" / "facts").write_text("\n\n第三行\n第四行\n")
        cfg.write_text(json.dumps({"测试甲": {"S": {"root": "data"}}}))
        self.note.write_text(SAMPLE.replace("源码", "配置").replace("S@2-4", "S@facts:2-4；S@facts:3"))
        report = json.loads(self.cli("--evidence", cfg, self.note))["locations"]["测试甲"]
        self.assertEqual((report["files_read"], report["checked"]), (1, 2))
        self.note.write_text(self.note.read_text().replace("facts:3", "../input.md:3"))
        self.cli("--evidence", cfg, self.note, ok=False)

    def test_archived_file_line_counts(self):
        cfg = self.root / "evidence.json"
        self.note.write_text(SAMPLE.replace("源码", "配置").replace("S@2-4", "S@unit/test.ini:2-4"))
        for name, total, ok in [("unit/test.ini", 4, True), ("unit/test.ini", 3, False),
                                ("unit/test.ini", "4", False), ("other.ini", 10, False)]:
            cfg.write_text(json.dumps({"测试甲": {"S": {"file_lines": {name: total}}}}))
            result = self.cli("--evidence", cfg, self.note, ok=ok)
            if ok:
                entry = json.loads(result)["locations"]["测试甲"]
                self.assertEqual(entry["by_type"], {"file_lines": 1})
                self.assertEqual(entry["files_read"], 0)
        self.note.write_text(self.note.read_text().replace("unit/test.ini", "../test.ini"))
        cfg.write_text(json.dumps({"测试甲": {"S": {"file_lines": {"../test.ini": 4}}}}))
        self.cli("--evidence", cfg, self.note, ok=False)

    def test_archive_only_keeps_recheckable_metadata(self):
        self.note.write_text(SAMPLE.replace("源码", "配置").replace("S@2-4", "S@a.ini:2-4"))
        self.cli(self.note, "--apply")
        data = self.root / "local"
        data.mkdir()
        (data / "a.ini").write_text("1\n2\n3\nprivate-text")
        (data / "other.ini").write_text("unrelated")
        (data / "manual").write_text("2–3 private-text")
        mapping = {"测试甲": {"S": {"root": "local"}, "M": {"find": "local/manual"},
                              "V": {"windows": [[63, 66]]}}}
        manifest = self.root / "full.json"
        manifest.write_text(json.dumps(mapping))
        before = self.snapshot()
        dest = self.root / "audit"
        args = ["--out", dest, manifest]
        self.cli(*args, tool="research_archive")
        self.assertIn("已存在", self.cli(*args, tool="research_archive", ok=False))
        self.cli("--out", self.raw / "audit", manifest, tool="research_archive", ok=False)
        self.cli("--out", self.root / "repeat", manifest, manifest, tool="research_archive", ok=False)
        self.assertFalse((self.root / "repeat").exists())
        self.assertEqual(before, self.snapshot())
        shutil.rmtree(data)
        offline = dest / "evidence.json"
        self.assertEqual(json.loads(offline.read_text())["测试甲"],
                         {"S": {"file_lines": {"a.ini": 4}}, "V": {"windows": [[63, 66]]}})
        report = json.loads(self.cli("--verify", "--evidence", offline))["locations"]["测试甲"]
        self.assertEqual((report["manual"], report["checked"]), ({"M": 1}, 2))
        for p in dest.rglob("*.json"):
            self.assertNotIn("private-text", p.read_text())
            self.assertNotIn("other.ini", p.read_text())

    def test_archive_combines_maps_and_rejects_changed_images(self):
        self.cli(self.note, "--apply")
        second = self.root / "second.md"
        second.write_text(SAMPLE.replace("测试甲", "测试乙"))
        self.cli(second, "--apply")
        work = self.root / "work"
        work.mkdir()
        (work / "original").write_text("a\nb\nc\nd")
        sheet = {"start": "01:04", "end": "01:05", "sampled": ["01:04", "01:04.5"],
                 "source": {"url": "https://www.bilibili.com/video/example/?p=2"},
                 "file": "sensitive-name.mp4", "caption": "private-text"}
        (work / "frame.json").write_text(json.dumps(sheet))
        first = work / "one.json"
        first.write_text(json.dumps({"测试甲": {"S": {"text": "original"},
                                              "V": {"frames": ["frame.json"]}}}))
        other = self.root / "two.json"
        other.write_text(json.dumps({"测试乙": {"M": {"pages": 3}}}))
        output = self.root / "new"
        args = ["--out", output, first, other]
        image = work / "frame.jpg"
        image.write_bytes(b"unexpected")
        self.assertIn("指纹", self.cli(*args, tool="research_archive", ok=False))
        self.assertFalse(output.exists())
        image.unlink()
        result = json.loads(self.cli(*args, tool="research_archive"))
        self.assertEqual(result, {"notes": 2, "checked": 3, "offline": 3})
        shutil.rmtree(work)
        move = self.root / "moved"
        output.rename(move)
        self.cli("--verify", "--strict", "--evidence", move / "evidence.json")
        frame = next((move / "frames").iterdir()).read_text()
        self.assertNotIn("sensitive-name", frame)
        self.assertNotIn("private-text", frame)

    def test_game_archive_filters_mixed_manifests_and_checks_supplements(self):
        another = self.root / "another.md"
        another.write_text(SAMPLE.replace("测试甲", "同名续作").replace("用例甲", "续作"))
        extra = self.root / "extra.md"
        extra.write_text(SAMPLE.replace("# 测试甲", "# 独立短名\n补充：测试甲")
                         .replace("送货｜", "=1+2｜").replace("用例甲", "补编"))
        self.cli(self.note, another, extra, "--apply")
        (self.wiki / "concepts").mkdir(exist_ok=True)
        (self.wiki / "concepts" / "新概念.md").write_text("[[测试甲研究证据#A01|证据]]\n")
        (self.wiki / "syntheses" / "新问题-比较.md").write_text(
            "| [[独立短名研究证据#A02\\|证据]] | [[测试甲研究证据#B99]] |\n")
        mixed, supplement = self.root / "mixed.json", self.root / "extra.json"
        mixed.write_text(json.dumps({"测试甲": {"M": {"pages": 3}}, "同名续作": {"S": {"text": "无原件"}}}))
        supplement.write_text(json.dumps({"独立短名": {"M": {"pages": 4}}}))
        out = self.root / "result"
        args = ["--out", out, "--game", "用例甲", mixed]
        self.assertIn("缺少证据表", self.cli(*args, tool="research_archive", ok=False))
        self.assertFalse(out.exists())
        self.assertIn("唯一匹配", self.cli("--out", out, "--game", "测试", mixed,
                                          tool="research_archive", ok=False))
        self.cli(*args, supplement, tool="research_archive")
        self.assertEqual(set(json.loads((out / "evidence.json").read_text())), {"测试甲", "独立短名"})
        summary = json.loads((out / "report.json").read_text())
        self.assertEqual(summary["coverage"], {"sections": 2, "explicit": 2, "observed": 2,
                                                "comparisons": 1, "concepts": 1})
        with (out / "来源与定位.tsv").open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f, delimiter="\t"))
        self.assertEqual(len(rows), 6)
        self.assertEqual({r["作品"] for r in rows}, {"测试甲"})
        self.assertIn("'=1+2", {r["机制"] for r in rows})
        self.assertTrue(any(r["跳转地址"].endswith("&t=64") for r in rows))
        with (out / "章节覆盖.tsv").open(encoding="utf-8-sig") as f:
            cover = {r["研究稿"]: r for r in csv.DictReader(f, delimiter="\t")}
        self.assertEqual(cover["独立短名"]["比较页"], "新问题-比较")
        self.assertEqual(cover["测试甲"]["比较页"], "")
        self.assertEqual(cover["测试甲"]["概念页"], "新概念")

    def test_all_frame_tables_are_checked_and_only_matching_crops_indexed(self):
        self.cli(self.note, "--apply")
        cfg = self.root / "map.json"
        cfg.write_text(json.dumps({"测试甲": {"V": {"frames": ["a.json", "b.json", "c.json"]}}}))
        sheet = {"start": "01:04", "end": "01:05", "sampled": ["01:04", "01:04.2"],
                 "source": {"url": "https://www.bilibili.com/video/example/?p=2"}}
        (self.root / "a.json").write_text(json.dumps(sheet))
        (self.root / "b.json").write_text(json.dumps(dict(sheet, sampled=["01:04", "01:05"])))
        (self.root / "c.json").write_text(json.dumps(dict(sheet, end="01:04.6")))
        self.assertIn("时间戳越界", self.cli(self.note, "--evidence", cfg, ok=False))
        (self.root / "b.json").write_text(json.dumps(dict(sheet, crop="80:40:21:11", columns=3, width=160)))
        out = self.root / "result"
        self.cli("--out", out, cfg, tool="research_archive")
        with (out / "来源与定位.tsv").open(encoding="utf-8-sig") as f:
            matches = next(r for r in csv.DictReader(f, delimiter="\t") if r["代号"] == "V")
        sheets = [json.loads((out / name).read_text()) for name in matches["帧时间表"].split("；")]
        self.assertEqual(len(sheets), 2)
        self.assertEqual((sheets[1]["crop"], sheets[1]["columns"], sheets[1]["width"]), ("80:40:21:11", 3, 160))
        self.assertEqual(len(list((out / "frames").glob("*.json"))), 3)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "optional ffmpeg")
    def test_clip_timeline(self):
        self.assertEqual(clock("1:00:30"), 3630)
        video = self.root / "video.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=10:d=3",
                        "-c:v", "ffv1", str(video)], check=True, timeout=20)
        args = [video, "sheet.jpg", "--start", "60:01", "--offset", "60:00", "--step", "0.5", "--end"]
        result = json.loads(self.cli(*args, "60:03", tool="research_frames"))
        self.assertEqual(result["sampled"], ["60:01.000", "60:01.500", "60:02.000", "60:02.500"])
        self.assertEqual(result, json.loads((self.root / "sheet.json").read_text()))
        self.cli(*args, "60:03", tool="research_frames", ok=False)
        args[1] = "extra.jpg"
        self.assertIn("超出", self.cli(*args, "60:04", tool="research_frames", ok=False))
        self.cli(*args, "60:03", "--crop", "80:40:21:11", tool="research_frames")
        self.assertIn("裁切超出", self.cli(video, "outside.jpg", "--start", "0", "--end", "2",
                                       "--crop", "180:42:2:2", tool="research_frames", ok=False))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "optional ffmpeg")
    def test_clip_fractional_seek_excludes_decoder_lookahead(self):
        video = self.root / "delayed.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=24:d=3",
                        "-c:v", "mpeg4", "-bf", "2", str(video)], check=True, timeout=20)
        result = json.loads(self.cli(video, "subsecond.jpg", "--start", "0.8", "--end", "2.25",
                                     "--step", "0.05", "--columns", "6", tool="research_frames"))
        pts = list(map(clock, result["sampled"]))
        self.assertEqual(len(pts), 29)
        self.assertEqual(result["missing"], 0)
        self.assertEqual(pts, sorted(set(pts)))
        self.assertTrue(all(clock("0.8") <= t < clock("2.25") for t in pts))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "optional ffmpeg")
    def test_overlapping_clips_use_local_coverage(self):
        # A partial recording can still report the duration of the full program.
        head, tail = self.root / "head.mkv", self.root / "tail.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=10:d=3",
                        "-c:v", "ffv1", str(head)], check=True, timeout=20)
        shutil.copy(head, tail)
        manifest = self.root / "clips.json"
        clips = [{"file": head.name, "offset": 62}, {"file": tail.name, "offset": "01:03"}]

        def capture(ok=True):
            manifest.write_text(json.dumps({"测试甲": {"V": {"clips": clips}}}))
            result = self.cli("--batch", manifest, self.note, tool="research_frames", ok=ok)
            if not ok:
                return result
            path = self.root / json.loads(result)["测试甲"]["V"]["frames"][0]
            return json.loads(path.read_text())["file"]

        self.assertEqual(capture(), tail.name)
        clips[1]["duration"] = "00:01.8"
        self.assertEqual(capture(), head.name)
        clips[0]["duration"] = 2.5
        self.assertIn("没有单个片段", capture(ok=False))
        clips[1]["duration"] = 0
        self.assertIn("时长", capture(ok=False))
        clips[:] = [{"file": head.name, "offset": 61, "duration": 50}]
        self.assertIn("没有单个片段", capture(ok=False))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "optional ffmpeg")
    def test_clip_batch_and_frame_binding(self):
        video = self.root / "sample.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=10:d=3",
                        "-c:v", "ffv1", str(video)], check=True, timeout=20)
        clips = self.root / "clips.json"
        spec = {"测试甲": {"V": {"clips": [{"file": video.name, "offset": "01:03"}]}, "M": {"pages": 3}}}
        clips.write_text(json.dumps(spec))
        args = ["--batch", clips, self.note]
        raw = self.cli(*args, tool="research_frames")
        manifest = self.root / "locations.json"
        manifest.write_text(raw)
        sheet = self.root / json.loads(raw)["测试甲"]["V"]["frames"][0]
        saved = sheet.stat().st_mtime_ns
        self.assertEqual(self.cli(*args, tool="research_frames"), raw)
        self.assertEqual(saved, sheet.stat().st_mtime_ns)
        result = json.loads(self.cli(self.note, "--strict", "--evidence", manifest))
        self.assertEqual(result["locations"]["测试甲"]["by_type"], {"frames": 1, "pages": 1})
        self.note.write_text(SAMPLE.replace("?p=2", "?p=3"))
        self.assertIn("网址不符", self.cli(self.note, "--evidence", manifest, ok=False))
        self.note.write_text(SAMPLE.replace("01:04-01:05", "01:02-01:06"))
        self.assertIn("未覆盖", self.cli(self.note, "--evidence", manifest, ok=False))
        self.assertIn("没有单个片段", self.cli(*args, tool="research_frames", ok=False))
        self.note.write_text(SAMPLE)
        obj = json.loads(sheet.read_text())
        obj["sampled"] = obj["sampled"][:1]
        sheet.write_text(json.dumps(obj))
        self.assertIn("不足两帧", self.cli(self.note, "--evidence", manifest, ok=False))
        sheet.with_suffix(".jpg").write_bytes(b"edited")
        self.assertIn("不匹配", self.cli(*args, tool="research_frames", ok=False))
        spec["测试甲"]["V"]["clips"][0]["file"] = "../sample.mkv"
        clips.write_text(json.dumps(spec))
        self.assertIn("相对路径", self.cli(*args, tool="research_frames", ok=False))


if __name__ == "__main__":
    unittest.main()
