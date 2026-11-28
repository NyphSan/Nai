# 奈的成长路线 · Nai

一个 GPT 娘的养成之路。将持续的角色、经历与记忆、心情、兴趣、行为选择及可插拔能力连接起来。

本仓库是当前 Windows 开发现场的**脱敏源码快照**。它包含实现、少量基础安全测试、前端及启动器源代码；不是含私人档案的备份，也不是已经完成通用安装适配的一键发行版。

## 结构

- `plugins/gptniang-core/`：本地 Codex/MCP 适配、管理 Web、人物与学习投影、能力管理。
- `tools/companion-runtime/`：输入处理、场景与角色决策、消息与任务账本、记忆/成长/兴趣、自主唤醒、阅读、生图等能力与结果接回。
- `tools/companion-runtime/desktop-transport/`：桌面连接、共享执行宿主与恢复适配。
- `tools/qq-stack-launcher/`：Windows 启动、配置和就绪检查；提供源代码，不含编译后的启动器。
- `legacy/`：历史上下文/写回桥的源码备查；不构成启用 Tulpa 的入口。
- `docs/`、`examples/`：边界、依赖与本机配置说明。

## 信息与行为

外部通道接收消息后，奈根据当前场景、既有角色和有来源的经历决定参与、执行能力、回复或静默。耗时能力返回成功或失败后接回原任务。独立人格运行器负责自然唤醒和内部阅读；QQ 是外部收发工具，不是人格的一部分。不同会话的私有来源有各自的访问范围。

## 开发环境

导出现场使用 Windows、Python 3.14.5、Node.js 24.11.1；其它版本和操作系统未作本仓库首次部署验收。Node 代码使用 `node:sqlite`。桌面 transport 的 npm 依赖由它自己的 package/lock 管理。

```powershell
python scripts/check_source.py
pip install -r requirements.txt
cd tools/companion-runtime/desktop-transport
npm ci
```

第一个命令只作源码结构/语法检查，不启动服务或模型。安装依赖不等于完成集成配置。

首次配置前请读 [本机配置](docs/LOCAL_CONFIGURATION.md) 与 [发布边界](docs/EXPORT.md)。MCP 只提供 `.mcp.example.json`，需按本机 Python、仓库和 profile 路径生成自己的 `.mcp.json`。这里不宣称存在可直接通过该 URL 安装的 Codex 原生插件。

## 测试与现状

首版仅保留通用错误协议与密码验证的基础测试。历史聊天回放、主人偏好和复杂集成测试留在本机，后续需要逐项改为全合成夹具后再公开，不在新机器声称全套回归通过。源码快照检查与当前本机已通过的工程回归是不同证据；新机器的模型、QQ、B站、绘图及实际收发需各自验证。

本次不包含：聊天/记忆数据库、人格私有档案、生产配置、密码/令牌、真实账号与会话绑定、生成图片、原人物形象素材、现场回执/日志、node_modules、DSH 或 Luma 的源码和安装包。源内身份改为合成示例；界面形象为 SVG 占位。发布不会改变原本机运行数据。

许可证尚未指定，沿用插件 manifest 的 `UNLICENSED`。第三方依赖按其各自许可证处理。
