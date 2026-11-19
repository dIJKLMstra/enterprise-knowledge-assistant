"""Self-contained walkthrough: python -m scripts.demo_knowledge_loop [--live]."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

# Also support direct execution from the repository root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.generate import Answer, DeepSeekGenerator
from app.knowledge_loop import print_loop_step, run_knowledge_loop
from app.orchestrator import OrchestrationError
from app.retrieve import RetrievedChunk
from app.tools import ToolContext

QUESTION = "项目 A 为什么延期？请继续追查阻塞依赖的具体原因。"
RECORDS = (
    RetrievedChunk(1, 1, "project-1.md", "项目记录", 0,
                   "项目 A 周报：上线被组件 B 阻塞，等待 B 发布后恢复。", .9, ("public",)),
    RetrievedChunk(2, 2, "project-2.md", "项目记录", 0,
                   "组件 B 发布记录：回归测试未通过，修复后重新验收，发布时间推迟。", .9, ("public",)),
)


def scripted_generator():
    replies = [
        {"tool": "search_documents", "args": {"query": "项目 A 延期原因"}},
        {"tool": "search_documents", "args": {"query": "组件 B 发布推迟原因"}},
        {"tool": "answer_with_citations", "args": {"chunk_ids": [1, 2]}},
        "项目 A 依赖组件 B，因此随 B 的发布推迟而延期[1]。"
        "组件 B 推迟的原因是回归测试未通过，需要修复后重新验收[2]。",
    ]
    model = Mock(timeout=10, max_retries=0)
    model.complete.side_effect = [
        Answer(text=json.dumps(reply, ensure_ascii=False) if isinstance(reply, dict) else reply,
               prompt_tokens=30, completion_tokens=20, model="scripted-demo")
        for reply in replies
    ]
    return model


def retrieve_demo(conn, embedder, query, **kwargs):
    # Deliberately tiny local corpus; no company database is used.
    normalized = query.lower().replace(" ", "")
    if "组件b" in normalized:
        return [RECORDS[1]]
    if "项目a" in normalized:
        return [RECORDS[0]]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="项目延期追查 Demo")
    parser.add_argument("--live", action="store_true", help="调用真实模型，检索使用两份内置样例")
    args = parser.parse_args(argv)
    print("真实模型演示：检索使用两份内置样例。" if args.live else
          "离线演示：模型回复和检索资料使用固定样例，执行真实循环与 ToolRunner。")
    print(f"问题：{QUESTION}")
    model = scripted_generator()
    if args.live:
        settings = Settings.from_env()
        model = DeepSeekGenerator(
            api_key=settings.deepseek_api_key or "", model=settings.deepseek_model,
            base_url=settings.deepseek_base_url,
        )

    conn = Mock()

    def execute(sql, params):
        rows = []
        if "SELECT c.id" in sql:
            ids, tags = params
            rows = [(c.chunk_id, c.document_id, c.source_path, c.chunk_index, c.content, c.acl_tags)
                    for c in RECORDS if c.chunk_id in ids and set(c.acl_tags) & set(tags)]
        return Mock(fetchall=lambda: rows)

    conn.execute.side_effect = execute
    with patch("app.tools.retrieve", side_effect=retrieve_demo):
        try:
            result = run_knowledge_loop(
                ToolContext(conn, Mock(), ("public",), model),
                QUESTION, on_step=print_loop_step,
            )
        except OrchestrationError:
            return 2
    print("\n最终回答")
    print(result.answer.text)
    for citation in result.answer.citations:
        print(f"[{citation.index}] {citation.chunk.label} · {citation.chunk.content}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
