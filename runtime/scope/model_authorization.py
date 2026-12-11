"""Model authorization, selection and status commands for personal and project scopes."""

import re
from urllib.parse import urlsplit

from runtime.conversation.control_approval import ControlApproval
from runtime.harness.provider_access import PlannerFallbackAccess, route_key
from runtime.harness.response_access import PersonalPlanningAccess, PersonalPrimaryAccess, PersonalResponseAccess
from runtime.harness.service import Harness
from runtime.memory.service import _SENSITIVE
from runtime.scope.responder import project_model_identity


def conversation_access(store, session_id, user_ref, command, resolved_read, confirmed_command,
                        project_model, response_model, result):
    from runtime.conversation.context_access import ConversationAccess, model_key
    current = store.current(user_ref)
    project_id = current.project_id if current else None
    model = project_model if current else response_model
    available = model is not None and (store.model_access_active(user_ref,project_id,project_model_identity(model))
        if current else PersonalPrimaryAccess(store.db).active(user_ref,route_key(model)))
    if not available and command not in ('停用连续对话','停用会话上下文问答'):
        return result('请先完成当前模式的问答授权；本次没有发送内容。',waiting=True)
    if command in ('停用连续对话','停用会话上下文问答'):
        canonical='停用会话上下文问答'
    else:
        canonical='启用会话上下文问答 '+model_key(model)
    if command.startswith('启用会话上下文问答 ') and command!=canonical:
        return result('模型身份已经变化，请重新预览。',waiting=True)
    if not resolved_read and command!=confirmed_command:
        preview=ControlApproval(store.db).preview(session_id,user_ref,canonical,project_id,canonical=True)
        return result('连续对话影响预览：仅当前用户、本会话、'+('项目 '+current.name if current else '个人模式')+
            '及当前模型；允许发送最近最多8条本模式对话，不包含长期记忆、其他项目或工具结果。'
            '有效期截至本次审批的10分钟期限，可随时停用；可能产生模型费用，不增加工具、执行或通知权限。'
            f'本次未生效，请在本会话回复“确认操作 {preview[0]}”。',waiting=True)
    access=ConversationAccess(store.db)
    if command==confirmed_command and not resolved_read:
        preview=ControlApproval(store.db).preview(session_id,user_ref,canonical,project_id,canonical=True)
        approved,error=ControlApproval(store.db).claim(session_id,user_ref,preview[0])
        if error:
            return result(error,waiting=True)
    if canonical=='停用会话上下文问答':
        access.disable(user_ref,session_id,project_id)
        return result('已停用本模式的连续对话，原单次问答授权不变。')
    access.apply(user_ref,session_id,project_id,model,canonical)
    return result('本会话的连续对话已启用；只使用此模式的最近对话，旧问答授权不变。')


def resolve_project_model_status(store, session_id, user_ref, interactive, result):
    if store.current(user_ref) is None:
        return result("当前为个人模式；请先进入项目查看项目问答模型。", waiting=True)
    return interactive(session_id, user_ref, "项目问答模型", _resolved_read=True)


def resolve_recent_routes(store, session_id, user_ref, command, interactive, result):
    if (re.search(r"这个项目|当前项目|本项目|项目.*模型", command)
            and store.current(user_ref) is None):
        return result("当前为个人模式；请先进入项目查看项目模型路由。", waiting=True)
    return interactive(session_id, user_ref, "最近模型路由", _resolved_read=True)


def recent_routes(store, user_ref, result):
    project = store.current(user_ref)
    if project is not None:
        rows = store.db.execute(
            "SELECT at_utc,provider_id,model_id,status,reason_code,purpose "
            "FROM project_model_routes WHERE user_ref=? AND project_id=? "
            "ORDER BY rowid DESC LIMIT 5", (user_ref, project.project_id)).fetchall()
        if not rows:
            return result(f"项目｜{project.name}｜暂无项目模型路由记录。")
        reasons = {"provider_unavailable": "提供方不可用", "invalid_output": "输出无效",
                   "input_limit": "输入超限", "context_changed": "项目依据或授权已变化"}
        return result(f"项目｜{project.name}｜最近模型路由：\n" + "\n".join(
            f"- {row['at_utc']}｜{row['provider_id']}/{row['model_id']}｜"
            f"{'意图识别' if row['purpose'] == 'intent' else '项目回答'}｜"
            f"{'已返回' if row['purpose'] == 'intent' and row['status'] == 'completed' else '已回答' if row['status'] == 'completed' else '失败'}｜"
            f"原因：{reasons.get(row['reason_code'], '无')}"
            for row in rows))
    rows = store.db.execute(
        "SELECT e.task_id,e.at_utc,e.status,e.skill,e.tool_id,e.reason_code "
        "FROM harness_trace_events e JOIN harness_tasks t ON t.task_id=e.task_id "
        "JOIN harness_sessions s ON s.session_id=t.session_id "
        "WHERE s.user_ref=? AND e.event_type='model.route' "
        "ORDER BY e.rowid DESC LIMIT 5", (user_ref,)).fetchall()
    if not rows:
        return result("暂无个人模型路由记录。")
    status = {"primary": "首选", "fallback": "已切换", "selected": "用户选择", "failed": "失败"}
    reasons = {"provider_unavailable": "提供方不可用", "invalid_output": "规划输出无效",
               "fallback_failed": "备用路径失败", "invalid_capability": "候选能力无效",
               "input_limit": "输入超限", "user_request": "本次指定", "user_default": "默认设置",
               "context_scope": "上下文范围限制", "planning_default": "规划默认设置", "planning_request": "本次指定规划"}
    return result("最近个人模型路由：\n" + "\n".join(
        f"- {row['at_utc']}｜Task {row['task_id'][:8]}｜"
        f"{row['skill']}/{row['tool_id']}｜{status.get(row['status'], '状态待核对')}"
        f"｜原因：{reasons.get(row['reason_code'], '无' if not row['reason_code'] else '需人工核对')}"
        for row in rows))


def planning_status(store, user_ref, planner_model, planner_fallback, result):
    if store.current(user_ref) is not None:
        return result("请先进入个人模式查看规划模型。", waiting=True)
    alternate = planner_fallback
    if alternate is None:
        return result("独立规划模型未配置；使用本地首选路径。")
    status, default = PersonalPlanningAccess(store.db).status(user_ref, route_key(alternate))
    return result(
        f"本地首选：{planner_model.provider_id}/{planner_model.model_id}；"
        f"独立规划：{alternate.provider_id}/{alternate.model_id}｜授权：{status}｜"
        f"默认：{'独立' if default == 'independent' else '本地'}。")


def preview_planning_access(store, user_ref, planner_fallback, result):
    alternate = planner_fallback
    if store.current(user_ref) is not None or alternate is None:
        return result("请先进入个人模式并配置独立 HTTPS 模型；未发送内容。", waiting=True)
    endpoint = urlsplit(alternate.provider.endpoint)
    origin = f"{endpoint.scheme}://{endpoint.hostname}"
    if endpoint.port:
        origin += f":{endpoint.port}"
    code = PersonalPlanningAccess(store.db).preview(user_ref, route_key(alternate))
    return result(
        f"拟允许 {alternate.provider_id}/{alternate.model_id} 经 {origin} 处理本人个人规划。"
        "仅发送当前请求与可用能力标识；不发送历史轮次、记忆、项目资料或工具结果。"
        "私密内容仍留本地；预览新授权会立即停用旧授权并恢复本地默认。"
        "授权持续至撤销或配置变化，外部调用可能产生费用；未设置累计费用上限。"
        f"十分钟内回复“确认独立规划授权 {code}”确认数据去向和潜在费用。", waiting=True)


def confirm_planning_access(store, user_ref, command, planner_fallback, result):
    code = command[len("确认独立规划授权 "):].strip().lower()
    alternate = planner_fallback
    confirmed = (store.current(user_ref) is None and alternate is not None
                 and re.fullmatch(r"[0-9a-f]{8}", code)
                 and PersonalPlanningAccess(store.db).confirm(
                     user_ref, route_key(alternate), code))
    return result("独立个人规划已授权；默认仍为本地。" if confirmed
                  else "授权配置、模式或确认码已变化/过期；请重新预览。",
                  waiting=not confirmed)


def disable_planning_access(store, user_ref, result):
    disabled = PersonalPlanningAccess(store.db).disable(user_ref)
    return result("已撤销独立规划授权并恢复本地默认。" if disabled
                  else "没有可撤销的独立规划授权。", waiting=not disabled)


def select_planning_default(store, user_ref, command, planner_fallback, result):
    alternate = planner_fallback
    if store.current(user_ref) is not None or (alternate is None and command.endswith("独立")):
        return result("仅个人模式且已配置独立模型可选择规划默认路径。", waiting=True)
    route = "independent" if command.endswith("独立") else "primary"
    changed = PersonalPlanningAccess(store.db).set_default(
        user_ref, route_key(alternate) if alternate else "", route)
    return result("个人规划默认路径已设为" + ("独立模型。" if route == "independent" else "本地模型。")
                  if changed else "独立规划授权无效；请先预览并确认。",
                  waiting=not changed)


def primary_response_status(store, user_ref, response_model, result):
    model = response_model
    status = (PersonalPrimaryAccess(store.db).status(
        user_ref, route_key(model))[0] if model else "unconfigured")
    return result(f"个人首选普通问答授权：{status}。不含工具、项目和通知权限。")


def preview_primary_response_access(store, user_ref, response_model, result):
    model = response_model
    if store.current(user_ref) is not None or model is None:
        return result("请先进入个人模式并配置首选回答模型；未发送内容。", waiting=True)
    endpoint = urlsplit(model.provider.endpoint)
    origin = f"{endpoint.scheme}://{endpoint.hostname}"
    if endpoint.port:
        origin += f":{endpoint.port}"
    code = PersonalPrimaryAccess(store.db).preview(user_ref, route_key(model))
    return result(
        f"拟允许 {model.provider_id}/{model.model_id} 经 {origin} 回答个人当次普通问题。"
        "本机 CPA 可依其自身配置转发上游，Stephen 无法核实最终提供方。"
        "不附带历史、记忆、项目、工具结果或凭据；不授权工具、通知、项目、规划备用或独立模型。"
        "无固定期限，可随时停用；模型身份、接入端点或凭据变化后失效。可能产生费用，未设累计上限。"
        f"十分钟内回复“确认首选问答授权 {code}”确认此边界。", waiting=True)


def confirm_primary_response_access(store, user_ref, command, response_model, result):
    code = command[len("确认首选问答授权 "):].strip().lower()
    model = response_model
    confirmed = (store.current(user_ref) is None and model is not None
                 and re.fullmatch(r"[0-9a-f]{8}", code)
                 and PersonalPrimaryAccess(store.db).confirm(
                     user_ref, route_key(model), code))
    return result("个人首选普通问答已单独授权。" if confirmed
                  else "授权配置、模式或确认码已变化/过期；请重新预览。",
                  waiting=not confirmed)


def disable_primary_response_access(store, user_ref, result):
    disabled = PersonalPrimaryAccess(store.db).disable(user_ref)
    return result("已停用个人首选普通问答授权。" if disabled
                  else "没有可停用的首选普通问答授权。", waiting=not disabled)


def response_status(store, user_ref, planner_model, planner_fallback, result):
    alternate = planner_fallback
    if alternate is None:
        return result("独立回答模型未配置；普通回答使用本地首选路径。")
    status, default = PersonalResponseAccess(store.db).status(
        user_ref, route_key(alternate))
    return result(
        f"本地首选：{planner_model.provider_id}/{planner_model.model_id}；"
        f"独立回答：{alternate.provider_id}/{alternate.model_id}｜授权：{status}｜"
        f"默认：{'独立' if default == 'independent' else '本地'}。仅个人普通问答的当前问题可发送。")


def preview_response_access(store, user_ref, planner_fallback, result):
    alternate = planner_fallback
    if store.current(user_ref) is not None or alternate is None:
        return result("请先进入个人模式并配置独立 HTTPS 模型；未发送内容。", waiting=True)
    endpoint = urlsplit(alternate.provider.endpoint)
    origin = f"{endpoint.scheme}://{endpoint.hostname}"
    if endpoint.port:
        origin += f":{endpoint.port}"
    code = PersonalResponseAccess(store.db).preview(user_ref, route_key(alternate))
    return result(
        f"拟允许 {alternate.provider_id}/{alternate.model_id} 经 {origin} 回答本人普通问题。"
        "仅发送当次问题；不带历史轮次、记忆、项目内容、工具结果或凭据。"
        "可逐次指定、设为普通回答默认路径，或在本地首选提供方不可用时自动回落；"
        "每条普通问题最多一次独立回答调用，输出最多 1000 token。"
        "预览新授权会立即停用旧的独立回答授权并恢复本地默认。"
        "授权持续至停用或配置变化，外部调用可能产生费用；未设置累计费用上限。"
        f"十分钟内回复“确认独立回答授权 {code}”确认数据去向和潜在费用。",
        waiting=True)


def confirm_response_access(store, user_ref, command, planner_fallback, result):
    code = command[len("确认独立回答授权 "):].strip().lower()
    alternate = planner_fallback
    confirmed = (store.current(user_ref) is None and alternate is not None
                 and re.fullmatch(r"[0-9a-f]{8}", code)
                 and PersonalResponseAccess(store.db).confirm(
                     user_ref, route_key(alternate), code))
    return result("独立普通回答已授权；默认仍为本地，可逐次指定。" if confirmed
                  else "授权配置、模式或确认码已变化/过期；请重新预览。",
                  waiting=not confirmed)


def disable_response_access(store, user_ref, result):
    disabled = PersonalResponseAccess(store.db).disable(user_ref)
    return result("已撤销独立回答授权并恢复本地默认。" if disabled
                  else "没有可撤销的独立回答授权。", waiting=not disabled)


def select_response_default(store, user_ref, command, planner_fallback, result):
    alternate = planner_fallback
    if store.current(user_ref) is not None or (alternate is None and command.endswith("独立")):
        return result("仅个人模式且已配置独立模型可选择回答默认路径。", waiting=True)
    route = "independent" if command.endswith("独立") else "primary"
    changed = PersonalResponseAccess(store.db).set_default(
        user_ref, route_key(alternate) if alternate else "", route)
    return result("普通回答默认路径已设为" + ("独立模型。" if route == "independent" else "本地模型。")
                  if changed else "独立回答授权无效；请先预览并确认。",
                  waiting=not changed)


def use_independent_planning(store, session_id, user_ref, command, planner_fallback, agent, result):
    alternate = planner_fallback
    request = command[len("用独立模型规划："):].strip()
    if (store.current(user_ref) is not None or alternate is None or not request
            or _SENSITIVE.search(request) or Harness.ordinary_response_allowed(request)
            or not PersonalPlanningAccess(
                store.db).active(user_ref, route_key(alternate))):
        return result("仅本人已授权、需工具或证据的个人任务可指定独立规划；普通问答请用“用独立模型回答：”，不得包含私密资料。",
                      waiting=True)
    return agent.interactive(session_id, user_ref, command)


def use_independent_response(store, session_id, user_ref, command, planner_fallback, agent, result):
    alternate = planner_fallback
    question = command[len("用独立模型回答："):].strip()
    if (store.current(user_ref) is not None or alternate is None or not question
            or _SENSITIVE.search(question) or not Harness.ordinary_response_allowed(question)
            or not PersonalResponseAccess(store.db).active(
                user_ref, route_key(alternate))):
        return result("仅本人已授权的个人普通问答可指定独立模型；不得包含私密资料或需工具的请求。",
                      waiting=True)
    return agent.interactive(session_id, user_ref, command)


def fallback_status(store, user_ref, planner_model, planner_fallback, result):
    primary = (f"{planner_model.provider_id}/{planner_model.model_id}"
               if planner_model else "未配置")
    if planner_fallback is None:
        return result(f"规划首选：{primary}；独立备用路径未配置。")
    alternate = planner_fallback
    status = PlannerFallbackAccess(store.db).status(
        user_ref, route_key(alternate))
    return result(
        f"规划首选：{primary}；备用：{alternate.provider_id}/{alternate.model_id}｜"
        f"用户授权：{status}。仅个人模式、无私有邮件轮次/工具结果/检索记忆的规划可回退。")


def disable_fallback_access(store, user_ref, result):
    disabled = PlannerFallbackAccess(store.db).disable(user_ref)
    return result("已停用规划备用模型；新规划不再向该路径回退。" if disabled
                  else "规划备用模型当前没有可停用的授权。", waiting=not disabled)


def preview_fallback_access(store, user_ref, planner_fallback, result):
    alternate = planner_fallback
    if store.current(user_ref) is not None or alternate is None:
        return result("请先进入个人模式并配置独立备用模型路径；未发送内容。", waiting=True)
    endpoint = urlsplit(alternate.provider.endpoint)
    origin = f"{endpoint.scheme}://{endpoint.hostname}"
    if endpoint.port:
        origin += f":{endpoint.port}"
    code = PlannerFallbackAccess(store.db).preview(user_ref, route_key(alternate))
    return result(
        f"拟允许个人规划失败时一次性切换至 {alternate.provider_id}/{alternate.model_id}｜"
        f"接入点 {origin}。最多发送本次个人会话规划上下文；不发送项目快照、"
        "私有邮件轮次、工具结果或检索记忆。第二路径可能产生额外费用；"
        "服务端仍须确认实际提供方和成本边界。"
        f"十分钟内回复“确认规划备用模型 {code}”表示同意此数据去向与潜在费用。",
        waiting=True)


def confirm_fallback_access(store, user_ref, command, planner_fallback, result):
    code = command[len("确认规划备用模型 "):].lower().strip()
    alternate = planner_fallback
    confirmed = (store.current(user_ref) is None and alternate is not None
                 and re.fullmatch(r"[0-9a-f]{8}", code)
                 and PlannerFallbackAccess(store.db).confirm(
                     user_ref, route_key(alternate), code))
    return result("已允许该个人规划备用路径；可随时停用。" if confirmed
                  else "备用路径配置、模式或确认已变化/过期；请重新预览。",
                  waiting=not confirmed)


def project_response_status(store, user_ref, project, project_model, planner_fallback, result):
    rows = store.db.execute(
        "SELECT role,model_id,status FROM project_model_access "
        "WHERE user_ref=? AND project_id=? ORDER BY role DESC",
        (user_ref, project.project_id)).fetchall()
    routes = []
    for row in rows:
        for name, model in (("本地", project_model), ("独立", planner_fallback)):
            if model is not None and row["model_id"] == project_model_identity(model):
                label = "首选" if row["role"] == "primary" else "备用"
                routes.append(f"{label} {name}｜{getattr(model, 'provider_id', '未标明')}/{model.model_id}｜{row['status']}")
                break
        else:
            label = "首选" if row["role"] == "primary" else "备用"
            routes.append(f"{label}｜模型标识 {row['model_id']}｜{row['status']}（此入口未加载对应模型配置）")
    return result(f"项目｜{project.name}｜问答模型：{'；'.join(routes) or '无'}。敏感项目不可使用模型问答。")


def preview_project_response_access(store, user_ref, project, command, project_model,
                                    planner_fallback, result):
    if project.sensitivity == "sensitive":
        return result("敏感项目不可授权模型问答；请求未执行。", waiting=True)
    independent = command.endswith("独立")
    model = planner_fallback if independent else project_model
    if model is None:
        return result("所选项目问答模型未配置；请求未执行。", waiting=True)
    model_id = project_model_identity(model)
    code = store.preview_model_access(user_ref, project.project_id, model_id,
                                           "alternate" if independent else "primary")
    configured = getattr(getattr(model, "provider", None), "endpoint", "")
    parsed = urlsplit(configured)
    endpoint = (f"{parsed.scheme}://{parsed.hostname}"
                f"{':' + str(parsed.port) if parsed.port else ''}") if parsed.hostname else "未标明"
    provider_name = getattr(model, "provider_id", "未标明")
    return result(
        f"项目｜{project.name}｜{'独立' if independent else '本地'}提供方 {provider_name}｜"
        f"模型/接入点标识 {model_id}｜入口 {endpoint}。"
        "项目问答会向该模型发送当前请求及当前项目中筛选的 Goal、Task、Evidence "
        "和项目记忆快照（最多 8000 字）；不执行工具。"
        "同路径新预览立即使旧授权失效；"
        + ("独立路径在首选故障时可回落，若没有生效首选授权，"
           "也会作为当前项目的唯一问答路径。独立 HTTPS 调用可能产生费用，"
           "未设置累计费用上限。" if independent else "")
        + f"如同意，十分钟内回复“确认项目问答授权 {code}”。", waiting=True)


def confirm_project_response_access(store, user_ref, project, command, project_model,
                                    planner_fallback, result):
    code = command[len("确认项目问答授权 "):].strip().lower()
    pending = store.db.execute(
        "SELECT role,model_id FROM project_model_access WHERE user_ref=? AND project_id=? "
        "AND status='pending' AND approval_code=?",
        (user_ref, project.project_id, code)).fetchone()
    model = next((candidate for candidate in (project_model, planner_fallback)
                  if candidate is not None and pending and
                  pending["model_id"] == project_model_identity(candidate)), None)
    model_id = project_model_identity(model) if model is not None else ""
    if (not re.fullmatch(r"[0-9a-f]{8}", code) or model is None
            or not store.confirm_model_access(user_ref, project.project_id,
                                                   model_id, code, pending["role"])):
        return result("授权预览无效、过期或项目/模型已变化；请重新预览。", waiting=True)
    return result(f"项目｜{project.name} 的只读问答已授权给模型 {model_id}。")


def disable_project_response_access(store, user_ref, project, result):
    changed = store.disable_model_access(user_ref, project.project_id)
    return result("已停用当前项目问答授权。" if changed else "当前项目没有待停用的问答授权。")
