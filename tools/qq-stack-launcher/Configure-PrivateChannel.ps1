[CmdletBinding()]
param([string]$PeerId='',[switch]$CheckOnly)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$project=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
$node='C:/apps/Luma/node.exe'
$manager=Join-Path $project 'tools/companion-runtime/companion_manage.mjs'
$profile=Join-Path $project 'outputs/2026-10-27-gpt-companion-roadmap/runtime-data'
$resultFile=Join-Path $project 'outputs/2026-10-31-tulpa-removal/private-config-user-result.json'
function Invoke-ChannelManager([string[]]$Arguments){
 $text=& $node $manager @Arguments
 if([string]::IsNullOrWhiteSpace(($text|Out-String))){throw '管理入口没有返回结果'}
 $value=($text|Out-String)|ConvertFrom-Json
 if($LASTEXITCODE -ne 0 -or $value.status -eq 'refused'){throw '操作未获受理；已保存的配置不会自动撤销，请查看任务记录'}
 return $value
}
$form=[Windows.Forms.Form]::new();$form.Text='奈的成长路线 · 私聊准入设置';$form.ClientSize=[Drawing.Size]::new(600,390)
$form.StartPosition='CenterScreen';$form.FormBorderStyle='FixedDialog';$form.MaximizeBox=$false
$label=[Windows.Forms.Label]::new();$label.SetBounds(22,18,555,55);$label.Text='由你选择允许进入 AI 处理的私聊。允许后可接收并回复该 QQ；其他联系人的权限、暂停状态和私聊记忆保持独立。';$form.Controls.Add($label)
$inputLabel=[Windows.Forms.Label]::new();$inputLabel.SetBounds(22,82,85,25);$inputLabel.Text='对方 QQ 号';$form.Controls.Add($inputLabel)
$inputBox=[Windows.Forms.TextBox]::new();$inputBox.SetBounds(115,78,240,28);$inputBox.Text=$PeerId;$form.Controls.Add($inputBox)
$review=[Windows.Forms.Button]::new();$review.SetBounds(370,76,205,31);$review.Text='查看配置预览';$form.Controls.Add($review)
$details=[Windows.Forms.TextBox]::new();$details.SetBounds(22,124,553,150);$details.Multiline=$true;$details.ReadOnly=$true;$details.ScrollBars='Vertical';$details.Text='尚未修改配置。请先输入 QQ 号并查看预览。';$form.Controls.Add($details)
$apply=[Windows.Forms.Button]::new();$apply.SetBounds(22,293,290,37);$apply.Text='允许此私聊并启动接收';$apply.Enabled=$false;$form.Controls.Add($apply)
$close=[Windows.Forms.Button]::new();$close.SetBounds(445,293,130,37);$close.Text='关闭';$close.Add_Click({$form.Close()});$form.Controls.Add($close)
$notice=[Windows.Forms.Label]::new();$notice.SetBounds(22,344,553,35);$notice.Text='打开此窗口或查看预览都不会放行消息。';$form.Controls.Add($notice)
$script:reviewPeer=$null
$inputBox.Add_TextChanged({$apply.Enabled=$false;$script:reviewPeer=$null})
$review.Add_Click({
 try {
  $peer=$inputBox.Text.Trim();if($peer -notmatch '^[1-9][0-9]{4,12}$'){throw '请输入有效的 QQ 号'}
  $plan=Invoke-ChannelManager @('private-configure','--root',$profile,'--peer',$peer)
  $details.Text="选择的 QQ：$peer`r`n`r`n允许后：接收该联系人的新私聊，由原角色判断并回复或静默。`r`n保留：其他联系人配置、原记忆、暂停及未知发送记录。`r`n该私聊使用独立会话，不读取其他联系人的私聊记忆。"
  $script:reviewPeer=$peer;$apply.Enabled=$true;$notice.Text='尚未放行。点击“允许此私聊并启动接收”才会应用。'
 }catch{$details.Text=$_.Exception.Message;$apply.Enabled=$false}
})
$apply.Add_Click({
 if(-not $script:reviewPeer -or $script:reviewPeer -ne $inputBox.Text.Trim()){return}
 $apply.Enabled=$false;$review.Enabled=$false
 $configurationSaved=$false
 try {
  $configured=Invoke-ChannelManager @('private-configure','--root',$profile,'--peer',$script:reviewPeer,'--apply')
  $runtime=$configured.runtimeRoot;if(-not $runtime){$runtime=$configured.root}
  if(-not $runtime -or -not $configured.sessionId){throw '配置结果缺少会话信息，未启动接收'}
  @{status='user_configured';peer_id=$script:reviewPeer;runtime_root=$runtime;session_id=$configured.sessionId;start_status='not_requested';at=[DateTime]::UtcNow.ToString('o')}|ConvertTo-Json|Set-Content -LiteralPath $resultFile -Encoding utf8
  $configurationSaved=$true
  $started=Invoke-ChannelManager @('start','--root',$runtime,'--session-id',$configured.sessionId)
  @{status='user_configured';peer_id=$script:reviewPeer;runtime_root=$runtime;session_id=$configured.sessionId;start_status=$started.status;at=[DateTime]::UtcNow.ToString('o')}|ConvertTo-Json|Set-Content -LiteralPath $resultFile -Encoding utf8
  $notice.Text='配置已保存，接收启动请求已受理。实际接收与回复由本任务继续验证。'
 }catch{$notice.Text=if($configurationSaved){'配置已保存，接收启动尚未成功。已保留结果供任务继续诊断。'}else{$_.Exception.Message}}
 finally{$review.Enabled=$true}
})
if($CheckOnly){'configuration_window_constructed';$form.Dispose();exit 0}
[void]$form.ShowDialog()
