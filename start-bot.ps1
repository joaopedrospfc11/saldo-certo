# === start-bot.ps1 ===
$botToken = "8319337394:AAGyfkeyBkLyXXu2bf1F09ZCl-EjMCnfD1s"
$localPort = 8000

Write-Host "Encerrando sessões anteriores do ngrok..."
Stop-Process -Name "ngrok" -ErrorAction SilentlyContinue

Write-Host "Iniciando servidor FastAPI com Uvicorn..."
Start-Process powershell -ArgumentList "-NoExit", "-Command", ".\.venv\Scripts\python.exe -m uvicorn api.server:app --reload"
Start-Sleep -Seconds 5

Write-Host "Iniciando túnel ngrok na porta $localPort..."
$ngrok = Start-Process ngrok -ArgumentList "http $localPort --region sa" -NoNewWindow -PassThru
Start-Sleep -Seconds 5

try {
    $tunnelInfo = Invoke-RestMethod -Uri "http://127.0.0.1:4040/api/tunnels"
    $ngrokUrl = $tunnelInfo.tunnels[0].public_url
    Write-Host "Túnel criado com sucesso: $ngrokUrl"
} catch {
    Write-Host "Erro ao obter URL do ngrok. Verifique se ele está rodando."
    Exit
}

$webhookUrl = "$ngrokUrl/api/server/webhook"
Write-Host "Atualizando webhook do Telegram para: $webhookUrl"

$response = Invoke-RestMethod -Uri "https://api.telegram.org/bot$botToken/setWebhook" `
    -Method Post -Body @{url = $webhookUrl}

Write-Host "Resposta do Telegram:"
$response

Write-Host ""
Write-Host "Tudo pronto! O bot está ativo. Envie uma mensagem no Telegram para testar."
Write-Host "Para parar: feche esta janela ou pressione Ctrl+C"
