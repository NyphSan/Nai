# 本机配置与部署边界

1. 建立本机 profile，并通过管理入口或现有配置工具设置主人/机器人身份、会话绑定、通道准入及能力。仓库内的账号、UUID、路径都是合成示例，不能代表真实授权。
2. 代码仍有历史固定路径，发布示例统一使用 `C:/dev/Nai`、`C:/Users/LocalUser`。在迁移机器前需审查这些常量及 profile 路径。首次导出没有批量重构正在运行的实例。
3. `examples/local-settings.example.json` 仅列需要配置的领域，不是运行器直接消费的统一配置文件。真实 worker/model/QQ 配置只在本机保存，不提交。
4. 固定角色卡、记忆目录/数据库和历史账本未附带。不要把现有私聊档案复制到群来源。没有可核绑定或能力探测时保持拒绝，不能为了启动绕过校验。
5. 外部 Luma 服务单独安装和登录；本仓库不接管其账号。模型使用本机合法配置的 Codex CLI；能力证据必须在目标机器重新生成，不使用他人现场的探测 JSON。
6. Web 管理只监听本机。配置密码使用 `python plugins/gptniang-core/web_service.py set-password`，从标准输入提供密码；不要将密码加入 Git、命令参数或示例。浏览器 token、密码摘要与描述符保存在本机用户目录。
7. 启动器源入口是 `tools/qq-stack-launcher/Start-QQStack.ps1`，人格/Web 管理脚本在同目录。仅在完成配置后按说明显式启动；不要清理停止标记、重发未知结果或启动重复消费者。

## 历史依赖

旧 `bridge.py` 仍引用历史 outputs 下的 companion_context_mcp.py，persona core 的旧写回入口仍引用 companion_actions_mcp.py。这两份源保存在 `legacy/` 供迁移核对，**没有自动接回或启用**；其中还存在已退出运行链路的 Tulpa 时代适配。相关旧入口未迁移时应报告不可用。不要将历史 binding.json、访问库或启动回执当作发行配置。

本次首版交付是可审阅开发源码，不把通用部署、全部路径参数化或新机器真人体验算作已完成。
