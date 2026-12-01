"""证据格式化、引用落地校验与环境变量兼容的纯函数单元测试（零第三方依赖）。"""

from __future__ import annotations

import pytest

from backend.app.agents.nodes.answer import _format_evidence
from backend.app.agents.settings import _env_first
from scripts.eval_rag import extract_cited_indices, is_citation_grounded


# --------------------------------------------------------------------------- #
# _format_evidence：优先使用完整 content，防止 400 字 chunk 在 180 字处被截断
# --------------------------------------------------------------------------- #


def test_format_evidence_uses_full_content_not_truncated_snippet():
    tail_clause = "超出报销标准部分需由部门总监特批后方可入账。"
    full_text = ("A" * 220) + tail_clause
    evidence = [
        {
            "idx": 1,
            "title": "财务报销制度",
            "chapter": "第 2 章 费用标准",
            "section": "2.2 超标处理",
            "content": full_text,
            "snippet": full_text[:180],
        }
    ]
    formatted = _format_evidence(evidence)
    assert tail_clause in formatted
    assert formatted.startswith("[1] 财务报销制度（第 2 章 费用标准 · 2.2 超标处理）：")


def test_format_evidence_falls_back_to_snippet_for_legacy_checkpoint():
    evidence = [
        {
            "idx": 2,
            "title": "员工手册",
            "chapter": "第 3 章",
            "section": "3.1 年假",
            "snippet": "入职满一年享受 5 天年假。",
        }
    ]
    formatted = _format_evidence(evidence)
    assert "入职满一年享受 5 天年假。" in formatted


# --------------------------------------------------------------------------- #
# eval_rag：引用编号提取与引用落地校验
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("入职满三年有 5 天年假 [1]。", [1]),
        ("请假需提前申请 [1][3]，病假需附医院证明 [1]。", [1, 3]),
        ("见制度条款 [2, 3] 和 [1，2]。", [2, 3, 1]),
        ("这里没有引用编号 [abc]。", []),
        ("", []),
    ],
)
def test_extract_cited_indices(reply, expected):
    assert extract_cited_indices(reply) == expected


def test_is_citation_grounded_verifies_cited_index_matches_expected_section():
    case = {"expected_source": "01-员工手册.md", "expected_section": "3.1 年假"}
    evidence = [
        {"idx": 1, "source_file": "01-员工手册.md", "chapter": "第 3 章", "section": "3.3 事假"},
        {"idx": 2, "source_file": "02-财务报销.md", "chapter": "第 1 章", "section": "1.1 总则"},
        {"idx": 3, "source_file": "01-员工手册.md", "chapter": "第 3 章", "section": "3.1 年假"},
    ]

    # 期望小节排在 [3]，模型只标了 [1] → 检索虽然召回了，但引用没有落地到正确小节
    assert is_citation_grounded("年假为 5 天 [1]。", evidence, case) is False
    # 模型标了 [3] 或 [1][3] → 引用落地为 True
    assert is_citation_grounded("年假为 5 天 [3]。", evidence, case) is True
    assert is_citation_grounded("按规定 [1, 3]。", evidence, case) is True
    # 没标角标或越界编号 → False
    assert is_citation_grounded("年假为 5 天。", evidence, case) is False
    assert is_citation_grounded("年假为 5 天 [9]。", evidence, case) is False


# --------------------------------------------------------------------------- #
# settings._env_first：兼容 .env.example 标准名与旧名
# --------------------------------------------------------------------------- #


def test_env_first_respects_priority_and_default(monkeypatch):
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.delenv("AGENT_TRANSPORT_MODEL", raising=False)
    assert _env_first("AGENT_MODEL", "AGENT_TRANSPORT_MODEL", default="deepseek-chat") == "deepseek-chat"

    monkeypatch.setenv("AGENT_TRANSPORT_MODEL", "legacy-model")
    assert _env_first("AGENT_MODEL", "AGENT_TRANSPORT_MODEL", default="deepseek-chat") == "legacy-model"

    monkeypatch.setenv("AGENT_MODEL", "new-model")
    assert _env_first("AGENT_MODEL", "AGENT_TRANSPORT_MODEL", default="deepseek-chat") == "new-model"
