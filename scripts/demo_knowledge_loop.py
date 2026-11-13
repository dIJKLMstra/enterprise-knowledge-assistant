"""Offline, scripted walkthrough of the real loop. Run from the repository root."""
import argparse
import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.knowledge_loop import print_loop_step, run_knowledge_loop
from app.orchestrator import OrchestrationError
from app.tools import ToolContext
from app.config import Settings
from app.generate import DeepSeekGenerator
from tests.test_knowledge_loop import chunk, finish, generator, search

parser = argparse.ArgumentParser(description="项目延期追查 Demo")
parser.add_argument("--live", action="store_true", help="调用真实模型，检索使用两份内置样例")
args = parser.parse_args()
print("真实模型演示：检索使用两份内置样例。" if args.live else
      "离线演示：模型回复和检索资料使用固定样例，执行真实循环与 ToolRunner。")
print("问题：项目 A 为什么延期？请继续追查阻塞依赖的具体原因。")
model = generator([
    search("项目 A 延期原因"),
    search("组件 B 发布推迟原因"),
    finish([1, 2]),
    "项目 A 依赖组件 B，因此随 B 的发布推迟而延期[1]。"
    "组件 B 推迟的原因是回归测试未通过，需要修复后重新验收[2]。",
])
records = [
    [chunk(1, "项目 A 周报：上线被组件 B 阻塞，等待 B 发布后恢复。")],
    [chunk(2, "组件 B 发布记录：回归测试未通过，修复后重新验收，发布时间推迟。")],
]
if args.live:
    settings = Settings.from_env()
    model = DeepSeekGenerator(
        api_key=settings.deepseek_api_key or "", model=settings.deepseek_model,
        base_url=settings.deepseek_base_url,
    )


def retrieve_demo(conn, embedder, query, **kwargs):
    # Deliberately tiny local search corpus. No live company database is used.
    normalized = query.lower().replace(" ", "")
    if "组件b" in normalized:
        return records[1]
    if "项目a" in normalized:
        return records[0]
    return []


with patch("app.tools.retrieve", side_effect=retrieve_demo):
    try:
        result = run_knowledge_loop(
        ToolContext(Mock(), Mock(), ("public",), model),
        "项目 A 为什么延期？请继续追查阻塞依赖的具体原因。", on_step=print_loop_step,
        )
    except OrchestrationError:
        raise SystemExit(2)
print("\n最终回答")
print(result.answer.text)
for citation in result.answer.citations:
    print(f"[{citation.index}] {citation.chunk.label} · {citation.chunk.content}")
