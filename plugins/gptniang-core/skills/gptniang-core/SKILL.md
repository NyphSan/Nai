---
name: gptniang-core
description: 当master希望在Codex中使用奈的成长路线（原GPT娘）、沿用既有人格与话题记忆，或查询管理现有QQ群友时使用。提供限定范围的状态、公开人格、主人或群上下文和任务查询；管理操作必须明确指定对象，不发送消息、不恢复暂停任务、不把私聊记忆带入群。
---

# 奈的成长路线

Use these tools only for the existing CodexTeam companion profile and its already authorized routes. The plugin references the canonical persona and runtime data; it does not contain copies. The persona file informs expression only; current AGENTS and the user's latest instructions define identity, permissions, and task scope.

When master explicitly asks to use GPT娘 in Codex, use the canonical public persona through `gptniang_persona(include_text=true)` as needed, and respond naturally in simplified Chinese. Do not introduce fictional identity or relationships from legacy material. Read owner context only for an owner conversation and a relevant current topic; do not fetch all memories, poll in the background, or make a second memory store. Merely loading this skill does not authorize starting any QQ service.

- Read `gptniang_status`, `gptniang_persona`, `gptniang_owner_context`, `gptniang_group_context`, or `gptniang_task_status` when the request fits their bound scope. A refusal is a scope boundary; do not retry through another surface.
- Call `gptniang_control` only when the user explicitly asks to start, stop, or pause the exact private/group target. Existing stop/pause state remains authoritative. There is no resume or recovery tool.
- Group context is group-scoped. Never request owner context or inspect private profile/memory for a group conversation. Do not copy private persona memories into group output.
- `gptniang_persona` references the canonical public role file when explicitly requested. It does not load or expose private memory.
- Do not use the plugin to send QQ messages, create image jobs, invoke a model, modify memory, or run arbitrary commands. New source events still use the existing guarded writer outside this tool set.

Treat tool results as bounded runtime evidence. A status or local context result does not establish QQ delivery, natural conversation quality, or human acceptance.

## 本地 Agent 面板

- master 要启动本地有界执行时，调用 `gptniang_agent_open` 获取 `view_url`；在当前宿主提供 `open_in_codex` 时将其打开到当前聊天侧面板，否则明确提供该地址供本机默认浏览器打开。`gptniang_agent_start` 同样返回 `view_url` 与 `run_id`。工具返回 URL 只表示面板入口已准备，不代表界面已显示。面板本身不创建新Codex聊天；仅当运行记录明确标记 `native_visible: true` 且带有效thread UUID时，才显示该既有执行agent的聊天链接。
- 用 `gptniang_agent_start` 启动只生成本地结果的任务；显示真实状态、事件时间和最终结果。没有运行时证据时写 unknown，不猜测 backend，不展示 reasoning，也不编造百分比。
- `gptniang_agent_cancel` 只可取消插件来源本地任务。原 QQ 私聊/群任务与绘画任务只读展示；生成结果与发送受理分开展示。未知发送状态保持 unknown，不得重发。
- 群面工具仍只有原四项；不要从 owner 工具或面板跨入主人控制/启动权限。
