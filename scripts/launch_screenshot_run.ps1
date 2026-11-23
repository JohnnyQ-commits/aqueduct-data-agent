# README 截图用 run：分离进程跑 ecommerce_daily_stat（全 dw_demo 合成数据）
# 2026-11-23 19:48 实录：换端口重启 UI 时 Stop-Process 无差别杀进程误杀了管道——
# 修复：只杀命令行带 "ui --port" 的进程，绝不裸杀 aqueduct
$env:AQUEDUCT_LLM_CLI_EFFORT = "low"
Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_BASE_URL -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_MODEL -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_SMALL_FAST_MODEL -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_DEFAULT_HAIKU_MODEL -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_DEFAULT_SONNET_MODEL -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_DEFAULT_OPUS_MODEL -ErrorAction SilentlyContinue
Remove-Item Env:ANTHROPIC_DEFAULT_MODEL -ErrorAction SilentlyContinue
Set-Location E:\test\aqueduct
Start-Process -FilePath "E:\test\aqueduct\.venv\Scripts\aqueduct.exe" `
  -ArgumentList "dev", "examples/ecommerce_daily_stat.md", "--output", "output/ecommerce_daily_stat", "--resume" `
  -WorkingDirectory "E:\test\aqueduct" `
  -RedirectStandardOutput "E:\test\aqueduct\logs\screenshot_run_out.log" `
  -RedirectStandardError "E:\test\aqueduct\logs\screenshot_run_err.log" `
  -WindowStyle Hidden
Write-Host "run resumed"
