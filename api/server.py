import os
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from supabase import create_client, Client
from datetime import datetime
import re
import requests

app = FastAPI()

# Configurações do Supabase
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# Token do Telegram
BOT_TOKEN = os.getenv("BOT_TOKEN")
TELEGRAM_API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"

# Função utilitária
def send_message(chat_id, text):
    url = f"{TELEGRAM_API_URL}/sendMessage"
    requests.post(url, json={"chat_id": chat_id, "text": text})

def registrar_transacao(user_id, tipo, categoria, valor, descricao):
    supabase.table("transacoes").insert({
        "user_id": user_id,
        "tipo": tipo,
        "categoria": categoria,
        "valor": valor,
        "descricao": descricao,
        "data": datetime.now().isoformat()
    }).execute()

def obter_transacoes_usuario(user_id):
    response = supabase.table("transacoes").select("*").eq("user_id", user_id).execute()
    return response.data or []

def resumo_mensal(user_id):
    transacoes = obter_transacoes_usuario(user_id)
    total_gastos = 0
    total_entradas = 0
    gastos_cartoes = {
        "nubank": 0,
        "caixa": 0,
        "inter": 0
    }

    for t in transacoes:
        valor = float(t["valor"])
        if t["tipo"] == "saida":
            total_gastos += valor
            if "nubank" in t["categoria"].lower():
                gastos_cartoes["nubank"] += valor
            elif "caixa" in t["categoria"].lower():
                gastos_cartoes["caixa"] += valor
            elif "inter" in t["categoria"].lower():
                gastos_cartoes["inter"] += valor
        elif t["tipo"] == "entrada":
            total_entradas += valor

    saldo = total_entradas - total_gastos

    return (
        f"📊 *Resumo do mês:*\n\n"
        f"💰 Entradas: R${total_entradas:,.2f}\n"
        f"💸 Saídas: R${total_gastos:,.2f}\n\n"
        f"💳 Nubank: R${gastos_cartoes['nubank']:,.2f}\n"
        f"💳 Caixa: R${gastos_cartoes['caixa']:,.2f}\n"
        f"💳 Inter: R${gastos_cartoes['inter']:,.2f}\n\n"
        f"📈 *Saldo:* R${saldo:,.2f}"
    )

@app.post("/api/server/webhook")
async def webhook(request: Request):
    data = await request.json()
    if "message" not in data:
        return JSONResponse(content={"ok": True})

    message = data["message"]
    chat_id = message["chat"]["id"]
    user_id = str(chat_id)
    text = message.get("text", "").lower().strip()

    # Entradas
    if re.match(r"recebi|ganhei|entrada", text):
        match = re.search(r"(\d+[,.]?\d*)", text)
        if match:
            valor = float(match.group(1).replace(",", "."))
            registrar_transacao(user_id, "entrada", "geral", valor, text)
            send_message(chat_id, f"✅ Entrada de R${valor:,.2f} registrada com sucesso!")
        else:
            send_message(chat_id, "Informe o valor corretamente. Exemplo: 'Recebi 250,00'")

    # Saídas normais
    elif re.match(r"gastei|paguei|saída", text):
        match = re.search(r"(\d+[,.]?\d*)", text)
        if match:
            valor = float(match.group(1).replace(",", "."))
            categoria = "geral"
            if "nubank" in text:
                categoria = "cartão Nubank"
            elif "caixa" in text:
                categoria = "cartão Caixa"
            elif "inter" in text:
                categoria = "cartão Inter"
            registrar_transacao(user_id, "saida", categoria, valor, text)
            send_message(chat_id, f"💸 Gasto de R${valor:,.2f} registrado ({categoria}).")
        else:
            send_message(chat_id, "Informe o valor corretamente. Exemplo: 'Gastei 50 no Nubank'")

    # Pagamento de fatura
    elif "paguei a fatura" in text or "pago a fatura" in text:
        match = re.search(r"(\d+[,.]?\d*)", text)
        if match:
            valor = float(match.group(1).replace(",", "."))
            if "nubank" in text:
                categoria = "fatura Nubank"
            elif "caixa" in text:
                categoria = "fatura Caixa"
            elif "inter" in text:
                categoria = "fatura Inter"
            else:
                categoria = "fatura geral"
            registrar_transacao(user_id, "fatura", categoria, valor, text)
            send_message(chat_id, f"📤 Pagamento de fatura {categoria} no valor de R${valor:,.2f} registrado.")
        else:
            send_message(chat_id, "Informe o valor corretamente. Exemplo: 'Paguei a fatura de 350,00 do Nubank'")

    # Relatório mensal
    elif "relatório" in text or "resumo" in text:
        resumo = resumo_mensal(user_id)
        send_message(chat_id, resumo)

    else:
        send_message(chat_id, "💬 Comandos disponíveis:\n"
                              "- Recebi 100,00\n"
                              "- Gastei 50 no Nubank\n"
                              "- Pago a fatura no valor 300,00 do cartão Inter\n"
                              "- Relatório mensal")

    return JSONResponse(content={"ok": True})
