"""风险规格表与动作视图的单元测试。

这些都是纯函数（不碰网络、不碰 Milvus、不碰 LLM），所以能在 CI 里秒级跑完。
覆盖的是「改一行表就会破坏语义」的地方：风险升级规则、闸门映射、卡片字段可编辑性。
"""

from __future__ import annotations

import pytest

from backend.app.agents.nodes.action_spec import (
    EDITABLE_BLOCK,
    GATE_BY_RISK,
    RISK_BY_OP,
    check_resume_permission,
    compute_risk,
    fields_of,
    is_unapproved_irreversible,
    label_of,
    resolve_approver,
    server_of,
    summary_of,
)

# --------------------------------------------------------------------------- #
# compute_risk：风险不只由「调哪个工具」决定，还要看「带什么参数」
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("op", "args", "base", "expected"),
    [
        # 只读：不会改数据，直通执行
        ("query_ticket", {}, "read", "read"),
        ("list_tickets", {}, "read", "read"),
        ("search_kb", {}, "read", "read"),
        # 可逆写：默认这一档
        ("create_ticket", {}, "write_reversible", "write_reversible"),
        ("update_ticket", {}, "write_reversible", "write_reversible"),
        # close_ticket 不通知 = 可逆（能重开）
        ("close_ticket", {"notify_reporter": False}, "write_reversible", "write_reversible"),
        ("close_ticket", {}, "write_reversible", "write_reversible"),
        # close_ticket + 通知提单人 = 消息发出去撤不回 → 不可逆
        ("close_ticket", {"notify_reporter": True}, "write_reversible", "write_irreversible"),
        # 发布知识文章：发布后全员可见 → 不可逆（这一档由 RISK_BY_OP 直接给出，不靠参数升级）
        ("publish_kb_article", {}, "write_irreversible", "write_irreversible"),
    ],
)
def test_compute_risk_upgrades_by_args(op, args, base, expected):
    assert compute_risk(op, args, base) == expected


@pytest.mark.parametrize("op", [k for k, v in RISK_BY_OP.items() if v == "write_irreversible"])
def test_irreversible_ops_in_table_stay_irreversible(op):
    """表里已经标成不可逆的 op，compute_risk 不得把它降级。

    这条替代了旧的「base 故意传 read 看硬编码分支能不能兜回来」用例——那种入参在生产里
    不存在（两个调用点都从 RISK_BY_OP 取 base），测的是一段死逻辑。
    """
    assert compute_risk(op, {}, RISK_BY_OP[op]) == "write_irreversible"


def test_close_ticket_without_notify_stays_reversible_but_with_notify_upgrades():
    """同一 op、只差一个参数，风险档位必须不同——这是本项目最关键的一条业务规则。"""
    quiet = compute_risk("close_ticket", {"notify_reporter": False}, "write_reversible")
    noisy = compute_risk("close_ticket", {"notify_reporter": True}, "write_reversible")
    assert quiet == "write_reversible"
    assert noisy == "write_irreversible"
    assert quiet != noisy


def test_compute_risk_falls_back_to_base_for_unknown_op():
    """未知 op 不动 base（genuine 的兜底应该是「按调用方给的默认档」，不是悄悄变成只读）。"""
    assert compute_risk("some_new_tool", {}, "write_reversible") == "write_reversible"


# --------------------------------------------------------------------------- #
# GATE_BY_RISK：三档风险必须一一对应三道闸门
# --------------------------------------------------------------------------- #


def test_gate_mapping_is_complete_and_unique():
    assert GATE_BY_RISK == {
        "read": "execute",
        "write_reversible": "confirm",
        "write_irreversible": "approve",
    }
    # 三档各去不同节点，不能有两个风险共用一道门
    assert len(set(GATE_BY_RISK.values())) == len(GATE_BY_RISK)


@pytest.mark.parametrize("op", sorted(RISK_BY_OP))
def test_every_known_op_has_a_gate(op):
    """表里每个 op 的风险档位都要能在 GATE_BY_RISK 里找到下一跳，否则图会断。"""
    risk = compute_risk(op, {}, RISK_BY_OP[op])
    assert risk in GATE_BY_RISK


# --------------------------------------------------------------------------- #
# server_of：op → 哪个 MCP server（唯一推导入口）
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("op", "server"),
    [
        ("search_kb", "kb"),
        ("publish_kb_article", "kb"),
        ("query_ticket", "ticket"),
        ("close_ticket", "ticket"),
        ("", "ticket"),  # 空 op 走默认 server，不能抛异常
    ],
)
def test_server_of(op, server):
    assert server_of(op) == server


# --------------------------------------------------------------------------- #
# 中文标签 / 摘要 / 卡片字段
# --------------------------------------------------------------------------- #


def test_label_of_defaults_when_missing():
    assert label_of({"label": "关工单"}) == "关工单"
    assert label_of({}) == "操作"


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        # 标题里已经带了「建工单：」前缀 → 摘要不能重复成「建工单：建工单：…」
        ({"label": "建工单", "args": {"title": "建工单：打印机连不上"}}, "建工单：打印机连不上"),
        ({"label": "建工单", "args": {"title": "打印机连不上"}}, "建工单：打印机连不上"),
        ({"label": "关工单", "args": {"ticket_no": "TK-1"}}, "关工单：TK-1"),
        # 没有可用标题 → 只给动作名，不留一个光秃秃的冒号
        ({"label": "列工单", "args": {}}, "列工单"),
    ],
)
def test_summary_of_dedupes_label(action, expected):
    assert summary_of(action) == expected


def test_fields_of_marks_identity_fields_readonly():
    """reporter / tenant_id 是身份字段，卡片上不许改（否则等于让人改自己的身份）。"""
    fields = fields_of(
        {
            "label": "建工单",
            "args": {"title": "打印机连不上", "reporter": "u-1001", "tenant_id": "tenant-demo"},
            "sources": {"title": "from_user"},
        }
    )
    by_name = {f["name"]: f for f in fields}

    assert by_name["title"]["label"] == "标题"
    assert by_name["title"]["source"] == "from_user"
    assert by_name["title"]["editable"] is True

    for name in EDITABLE_BLOCK:
        assert by_name[name]["editable"] is False, f"{name} 必须只读"

    # 没给 sources 的字段默认标记为「模型推断」，前端据此提示用户核对
    assert by_name["reporter"]["source"] == "agent_inferred"


def test_fields_of_keeps_arg_order():
    """"卡片字段顺序跟着 args 走（人的眼睛按「标题 → 描述 → 优先级」读更顺）。"""
    fields = fields_of({"args": {"title": "A", "description": "B", "urgency": "高"}})
    assert [f["name"] for f in fields] == ["title", "description", "urgency"]


# --------------------------------------------------------------------------- #
# is_unapproved_irreversible：execute_action 进门的第一句，全链路唯一"必须永远为真"的不变量
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        # 不可逆 + 没有任何审批记录 → 必须拦下（这一条是防止有人改图绕过闸门）
        ({"risk": "write_irreversible"}, True),
        ({"risk": "write_irreversible", "approval": None}, True),
        # 不可逆 + 审批记录里没有 approver（比如只有 pending 一条）→ 仍然拦
        ({"risk": "write_irreversible", "approval": {"status": "pending"}}, True),
        ({"risk": "write_irreversible", "approval": {"approver": ""}}, True),
        # 不可逆 + 真有批准人、结论是批准 → 放行
        (
            {"risk": "write_irreversible", "approval": {"approver": "u-9001", "decision": "approved"}},
            False,
        ),
        # 审批人改了参数后放行（edited）同样是批准
        (
            {"risk": "write_irreversible", "approval": {"approver": "u-9001", "decision": "edited"}},
            False,
        ),
        # **关键**：审批人点的是驳回。approver 有值（谁做的决定），但不是批准 → 必须拦
        (
            {
                "risk": "write_irreversible",
                "approval": {"approver": "u-9001", "decision": "rejected"},
                "outcome": "rejected",
            },
            True,
        ),
        # 老 checkpoint 没有 decision 字段 → 按"未批准"处理（宁可拦住，不猜）
        ({"risk": "write_irreversible", "approval": {"approver": "u-9001"}}, True),
        # 可逆写 / 只读：这一步不管（它由前面的确认闸门负责）
        ({"risk": "write_reversible"}, False),
        ({"risk": "write_reversible", "approval": {}}, False),
        ({"risk": "read"}, False),
        # risk 缺失或 State 为空 → 不是不可逆动作，不拦（避免 KeyError 把正常链路搞崩）
        ({}, False),
        ({"approval": {"approver": "u-9001", "decision": "approved"}}, False),
    ],
)
def test_is_unapproved_irreversible(state, expected):
    assert is_unapproved_irreversible(state) is expected


# --------------------------------------------------------------------------- #
# resolve_approver / check_resume_permission：恢复前前置拦截（不推进 checkpoint）
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("op", "roles", "expected_ok"),
    [
        ("close_ticket", ("employee",), False),
        ("close_ticket", ("kb_owner",), False),
        ("close_ticket", ("approver",), True),
        ("close_ticket", ("employee", "approver"), True),
        ("publish_kb_article", ("employee",), False),
        ("publish_kb_article", ("approver",), False),
        ("publish_kb_article", ("kb_owner",), True),
        ("unknown_op", ("approver",), True),
        ("unknown_op", ("kb_owner",), True),
        ("unknown_op", ("employee",), False),
    ],
)
def test_resolve_approver(op, roles, expected_ok):
    ok, _, _ = resolve_approver(op, roles)
    assert ok is expected_ok


def test_check_resume_permission_confirm_requires_requester():
    payload = {"type": "confirm", "requested_by": "u-1001"}
    state = {"user_id": "u-1001", "action": {"op": "create_ticket"}}

    assert check_resume_permission(payload, state, user_id="u-1001", roles=("employee",)) is None
    denied_other = check_resume_permission(payload, state, user_id="u-2002", roles=("employee",))
    assert denied_other is not None and "保持挂起" in denied_other
    # 确认门只认提单人本人，主管也不能替员工确认
    denied_approver = check_resume_permission(payload, state, user_id="u-9001", roles=("approver",))
    assert denied_approver is not None


def test_check_resume_permission_confirm_falls_back_to_state_user_id():
    """老 checkpoint 的 confirm payload 里没有 requested_by 时，回退读 state.user_id。"""
    payload = {"type": "confirm"}
    state = {"user_id": "u-1001"}
    assert check_resume_permission(payload, state, user_id="u-1001", roles=("employee",)) is None
    assert check_resume_permission(payload, state, user_id="u-2002", roles=("employee",)) is not None


def test_check_resume_permission_approve_checks_role():
    close_state = {"user_id": "u-1001", "action": {"op": "close_ticket"}}
    payload = {"type": "approve", "requested_by": "u-1001"}

    denied_emp = check_resume_permission(payload, close_state, user_id="u-1001", roles=("employee",))
    assert denied_emp is not None and "主管" in denied_emp
    assert check_resume_permission(payload, close_state, user_id="u-9001", roles=("approver",)) is None

    kb_state = {"user_id": "u-1001", "action": {"op": "publish_kb_article"}}
    assert check_resume_permission(payload, kb_state, user_id="u-9001", roles=("approver",)) is not None
    assert check_resume_permission(payload, kb_state, user_id="u-3001", roles=("kb_owner",)) is None


def test_check_resume_permission_allows_clarify():
    assert check_resume_permission({"type": "clarify"}, {"user_id": "u-1001"}, user_id="u-1001", roles=("employee",)) is None
