"""证据文件的完整性检查。

`docs/evidence/` 下的 JSON 是文档里引用的事实来源，被引用就必须能被解析。
这个测试存在的原因很具体：`pdf-spike-compare.json` 曾被写成「文件名叫 .json、
内容带 `#` 注释头」的非法 JSON —— `json.load` 直接抛 `JSONDecodeError`，
而文档正引用着它。手工检查会漏，机器检查不会。

不测 log 文件：它们是自由格式文本，没有结构契约可断言。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parent.parent / "docs" / "evidence"

# 字段 → 是否允许为空列表
REQUIRED_ROW_FIELDS = {
    "file": str,
    "pages": int,
    "base_chars": int,
    "mineru_chars": int,
}


def _json_evidence_files() -> list[Path]:
    return sorted(EVIDENCE.glob("*.json"))


class EvidenceJsonTest(unittest.TestCase):
    def test_evidence_dir_exists(self):
        self.assertTrue(EVIDENCE.is_dir(), f"缺少证据目录 {EVIDENCE}")

    def test_every_json_file_parses(self):
        # 空列表会让下面的循环变成空转 —— 那也是失败，不是通过
        files = _json_evidence_files()
        self.assertTrue(files, "docs/evidence 下没有 .json 文件")
        for path in files:
            with self.subTest(file=path.name):
                try:
                    json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    self.fail(f"{path.name} 不是合法 JSON: {exc}")

    def test_pdf_spike_compare_has_ten_samples(self):
        data = json.loads((EVIDENCE / "pdf-spike-compare.json").read_text(encoding="utf-8"))
        self.assertIn("meta", data)
        self.assertIn("rows", data)
        # 交付口径是 10 个样本；少于 10 说明数据被截断或生成失败
        self.assertEqual(len(data["rows"]), 10)
        files = [row["file"] for row in data["rows"]]
        self.assertEqual(len(set(files)), 10, "存在重复样本")

    def test_pdf_spike_rows_have_expected_shape(self):
        data = json.loads((EVIDENCE / "pdf-spike-compare.json").read_text(encoding="utf-8"))
        for row in data["rows"]:
            with self.subTest(file=row.get("file")):
                for field, kind in REQUIRED_ROW_FIELDS.items():
                    self.assertIn(field, row)
                    self.assertIsInstance(row[field], kind, f"{field} 类型不对")

    def test_pdf_spike_covers_scanned_sample(self):
        # 扫描件（基线 0 字符）是本次结论的关键样本，丢了就等于结论没有依据
        data = json.loads((EVIDENCE / "pdf-spike-compare.json").read_text(encoding="utf-8"))
        scanned = [r for r in data["rows"] if r["base_chars"] == 0]
        self.assertEqual(len(scanned), 1, "扫描件样本应恰好 1 个")
        self.assertGreater(scanned[0]["mineru_chars"], 0, "MinerU 应在扫描件上产出文本")


if __name__ == "__main__":
    unittest.main()
