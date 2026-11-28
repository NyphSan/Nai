@echo off
chcp 65001 >nul
echo 奈的成长路线 - 连接现有 Codex 服务
echo 请先从菜单正常退出 Codex，再运行此入口。
echo 如果 Codex 尚未退出，检查会拒绝启动，不会强制结束进程。
"%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\powershell\pwsh.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\companion-runtime\desktop-transport\desktop_connection.ps1" -Mode LaunchDesktop -Approved
if errorlevel 1 (
  echo 启动未完成。请保留当前状态，把上面的提示告诉当前任务。
  pause
  exit /b 1
)
echo 请查看上方状态：desktop_network_connected 只证明 Desktop PID 到 gateway 的 TCP 已建立，不代表 WebSocket/RPC 完成。
echo attention_required 表示启动已提交但 TCP 连接未确认。
echo 连接未确认时不要重复启动，先把结果交回当前任务。
pause
