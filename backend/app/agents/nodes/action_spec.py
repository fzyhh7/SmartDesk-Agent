"""动作的"规格表"：风险等级、工具归属的服务、风险到闸门的映射、字段中文名。

这个文件只放表和"读表的函数"，不放流程。想改 Agent 的行为（比如"关单+通知要审批"），
先来这里改表，通常不用碰节点逻辑——这也是面试里"你的策略写在哪"的答案。
"""

from __future__ import annotations

from typing import Any, Mapping

# 每个 op 归哪个 MCP server 管。为什么不在 classify 让模型输出：
# 这是 op 的 1:1 确定性映射，模型多吐一个字段只多一个能填错的地方。
SERVER_BY_OP: dict[str, str] = {
    "search_kb": "kb",
    "publish_kb_article": "kb",
}
DEFAULT_SERVER = "ticket"


def server_of(op: str) -> str:
    """op → server 名字（唯一的推导入口，plan_action 与 execute 都从这里取）。"""
    return SERVER_BY_OP.get(op or "", DEFAULT_SERVER)


# 每个工具"默认"多危险（read 直通 / write_reversible 确认 / write_irreversible 审批）
RISK_BY_OP: dict[str, str] = {
    "query_ticket": "read",
    "list_tickets": "read",
    "search_kb": "read",
    "create_ticket": "write_reversible",
    "update_ticket": "write_reversible",
    "close_ticket": "write_reversible",
    "publish_kb_article": "write_irreversible",
}


def compute_risk(op: str, args: dict[str, Any], base: str) -> str:
    """风险不只由"调哪个工具"决定，还要看"带什么参数"（本项目拓展）。

    只处理**表里记不住的**那一种升级：同一个 op，换个参数就换了危险程度。
    - close_ticket 默认可撤销（能重开）；一旦 notify_reporter=True 就会对外发消息，
      撤不回来 → 升级为 write_irreversible，必须走审批。
    - publish_kb_article 这类"天生不可逆"的，写在 RISK_BY_OP 里就够了，不要在这里再判一次
      （两处判断 = 两处会漂移的真相）。

    `base` 由调用方从 RISK_BY_OP 取（plan_action / human_gate 都这么调），本函数只做"要不要升"。
    """
    if op == "close_ticket" and bool(args.get("notify_reporter")):
        return "write_irreversible"
    return base


# 风险 → 第几道闸门（read 直通执行，不需要人）
GATE_BY_RISK: dict[str, str] = {
    "read": "execute",
    "write_reversible": "confirm",
    "write_irreversible": "approve",
}


# 审批结论里哪些算"批准"（edited = 审批人改了参数后放行，同样是批准）
APPROVED_DECISIONS = {"approved", "edited"}

# 谁能批：审批权来自 Context.roles（不是模型说了算），纯表放这里方便 API/CLI 恢复前预检与单测
APPROVER_ROLES: dict[str, tuple[tuple[str, ...], str]] = {
    "publish_kb_article": (("kb_owner",), "知识库 owner"),
    "close_ticket": (("approver",), "主管"),
}
DEFAULT_APPROVER: tuple[tuple[str, ...], str] = (("approver", "kb_owner"), "有权限的同事")


def resolve_approver(op: str, roles: tuple[str, ...]) -> tuple[bool, list[str], str]:
    """按动作类型与调用方角色，判定是否具备审批资格。"""
    allowed_roles, label = APPROVER_ROLES.get(op, DEFAULT_APPROVER)
    ok = any(role in allowed_roles for role in roles)
    return ok, list(allowed_roles), label


def check_resume_permission(
    interrupt_payload: Mapping[str, Any] | None,
    state_values: Mapping[str, Any] | None,
    *,
    user_id: str,
    roles: tuple[str, ...] | list[str],
) -> str | None:
    """恢复前权限预检：无权操作返回拒绝原因，放行返回 None。

    为什么必须在 `Command(resume=...)` 之前拦截，而不能在节点里 `while True: interrupt()` 循环：
    LangGraph 恢复节点时会从头重放且使用**本次调用的 `runtime.context`**；如果节点里循环调用
    多次 `interrupt()`，前一次无权用户的输入会被重放并误用后续审批人的身份执行。
    前置拦截可在不推进 checkpoint 的情况下直接返回 403，确保挂起会话与 pending 待办保持完好。
    """
    payload = interrupt_payload or {}
    values = state_values or {}
    gate_type = str(payload.get("type") or "")
    requester = str(payload.get("requested_by") or values.get("user_id") or "")

    if gate_type == "confirm":
        if requester and user_id != requester:
            return (
                f"这一步只等提单人本人（{requester}）确认，当前身份不能替他确认。"
                "会话仍保持挂起，请让本人拿同一条 thread resume。"
            )
        return None

    if gate_type == "approve":
        op = str((values.get("action") or {}).get("op") or "")
        role_tuple = tuple(str(r) for r in roles)
        can_decide, _, approver_label = resolve_approver(op, role_tuple)
        if not can_decide:
            role_text = "、".join(role_tuple) or "无角色"
            return (
                f"这件事要{approver_label}审批，当前身份（{role_text}）不能点通过。"
                f"发起人：{requester or '未知'}。会话仍保持挂起，请让有权限的同事拿同一条 thread resume。"
            )
        return None

    return None


def is_unapproved_irreversible(state: Mapping[str, Any]) -> bool:
    """最后一道闸门复核：不可逆动作没有「批准」凭证 → 不许执行。

    `execute_action` 是唯一能改数据的节点，它进门先问这一句。正常路径上路由已经保证
    不会带着"未批准的不可逆动作"走到这里，这一层防的是**以后有人改图 / 改路由 / 改闸门
    映射，把审批绕过去**——所以它是全链路唯一一条"必须永远成立"的不变量。

    凭证要求「有批准人 **且** 结论是批准」两件事同时成立：
    `approve_action` 在**驳回**时同样会把 `approver` 写进 state（那是"谁做的这个决定"），
    只看 approver 会让"被驳回的不可逆动作"在这层被放行。`decision` 缺省视为未批准
    （老 checkpoint 没有这个字段 → 宁可拦住，也不猜）。

    抽成纯函数而不是写在节点里，是为了能单测：节点带副作用（会真的调 MCP 改库），
    而这句判断本身零依赖。
    """
    if not state or state.get("risk") != "write_irreversible":
        return False
    approval = state.get("approval") or {}
    decided_ok = approval.get("decision") in APPROVED_DECISIONS
    return not (bool(approval.get("approver")) and decided_ok)


# 卡片上给人看的字段中文名（模型填的是英文 key）
FIELD_LABELS: dict[str, str] = {
    "title": "标题",
    "description": "描述",
    "urgency": "优先级",
    "category": "分类",
    "reporter": "提单人",
    "ticket_no": "工单号",
    "patch": "要改的字段",
    "resolution": "解决说明",
    "notify_reporter": "通知提单人",
    "content": "正文",
    "tags": "标签",
    "change_note": "变更说明",
    "status": "状态",
    "limit": "条数",
}

# --------------------------------------------------------------------------- #
# 视图：卡片上的字段 / 标题都从 action 现算，不再另存一份"草稿"
# --------------------------------------------------------------------------- #
EDITABLE_BLOCK = {"reporter", "tenant_id"}  # 身份字段不许在卡片上改


def label_of(action: dict[str, Any]) -> str:
    """动作中文名，例如「关工单」。"""
    return str((action or {}).get("label") or "操作")


def summary_of(action: dict[str, Any]) -> str:
    """确认卡/审批卡的一句话摘要，避免出现「建工单：建工单：…」。"""
    args = (action or {}).get("args") or {}
    label = label_of(action)
    head = str(args.get("title") or args.get("ticket_no") or "").strip()
    for prefix in (f"{label}：", f"{label}:", label):
        if head.startswith(prefix):
            head = head[len(prefix):].strip()
            break
    return f"{label}：{head}" if head else label


def fields_of(action: dict[str, Any]) -> list[dict[str, Any]]:
    """把 args 变成前端能直接渲染的卡片字段（值 + 中文标签 + 来源 + 能否编辑）。"""
    args = (action or {}).get("args") or {}
    sources = (action or {}).get("sources") or {}
    return [
        {
            "name": name,
            "label": FIELD_LABELS.get(name, name),
            "value": value,
            "source": sources.get(name, "agent_inferred"),
            "editable": name not in EDITABLE_BLOCK,
        }
        for name, value in args.items()
    ]
