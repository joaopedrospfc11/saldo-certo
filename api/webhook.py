# api/index.py
import os
import re
import io
import csv
import requests
import logging
from datetime import datetime, timedelta
from typing import Optional, List
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from supabase import create_client, Client
from dotenv import load_dotenv

# -------------------------
# Config / Logging
# -------------------------
load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("saldo_certo")

app = FastAPI()

# Supabase / Telegram config
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
BOT_TOKEN = os.getenv("BOT_TOKEN")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("SUPABASE_URL or SUPABASE_KEY not set in environment.")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN not set in environment.")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
TELEGRAM_API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"

# -------------------------
# Buttons / UI helpers
# -------------------------
def botoes_inline():
    return {
        "inline_keyboard": [
            [
                {"text": "💸 Adicionar despesa", "callback_data": "add_expense"},
                {"text": "💰 Adicionar receita", "callback_data": "add_income"}
            ],
            [
                {"text": "🧾 Exportar CSV", "callback_data": "export_csv"},
                {"text": "📊 Relatório mensal", "callback_data": "monthly_report"}
            ],
            [
                {"text": "📅 Filtrar período", "callback_data": "filter_period"},
                {"text": "⚙️ Limites (/limite)", "callback_data": "set_limit_menu"}
            ],
            [
                {"text": "💵 Saldo atual", "callback_data": "show_balance"},
                {"text": "🗑️ Resetar conta", "callback_data": "reset_confirm"}
            ]
        ]
    }

def send_message(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        r = requests.post(f"{TELEGRAM_API_URL}/sendMessage", json=payload, timeout=10)
        logger.info("sendMessage status %s", r.status_code)
    except Exception as e:
        logger.exception("Erro ao enviar mensagem: %s", e)

def send_document(chat_id, filename: str, file_bytes: bytes, caption: Optional[str] = None):
    try:
        files = {
            'document': (filename, file_bytes),
        }
        data = {'chat_id': chat_id}
        if caption:
            data['caption'] = caption
            data['parse_mode'] = 'Markdown'
        r = requests.post(f"{TELEGRAM_API_URL}/sendDocument", data=data, files=files, timeout=30)
        logger.info("sendDocument status %s", r.status_code)
    except Exception as e:
        logger.exception("Erro ao enviar documento: %s", e)

# -------------------------
# Supabase helpers
# -------------------------
def registrar_transacao(user_id: str, tipo: str, categoria: str, valor: float, descricao: str, card_name: Optional[str] = None, cleared: bool = True):
    data = {
        "user_id": user_id,
        "type": tipo,
        "amount": float(valor),
        "category": categoria,
        "note": descricao,
        "date": datetime.utcnow().isoformat(),
        "cleared": cleared,
        "card_name": card_name or None
    }
    try:
        logger.info("Inserindo transacao: %s", data)
        resp = supabase.table("transactions").insert(data).execute()
        logger.info("Supabase insert response: %s", getattr(resp, "data", resp))
        return True
    except Exception as e:
        logger.exception("Erro ao registrar transacao no Supabase: %s", e)
        return False

def obter_transacoes_usuario(user_id: str):
    try:
        resp = supabase.table("transactions").select("*").eq("user_id", user_id).order("date", {"ascending": False}).execute()
        return resp.data or []
    except Exception as e:
        logger.exception("Erro ao obter transacoes: %s", e)
        return []

def limpar_dados_usuario(user_id: str):
    try:
        resp = supabase.table("transactions").delete().eq("user_id", user_id).execute()
        logger.info("Limpar dados resp: %s", getattr(resp, "data", resp))
        return True
    except Exception as e:
        logger.exception("Erro ao limpar dados: %s", e)
        return False

# -------------------------
# Parser / Normalização
# -------------------------
NUMBER_RE = re.compile(r"\d{1,3}(?:[.,]\d{3})*(?:[.,]\d+)?")

def normalize_number_str(s: str) -> Optional[float]:
    if not s:
        return None
    s = s.strip().replace(" ", "")
    if s.count(".") and s.count(","):
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    else:
        if s.count(","):
            s = s.replace(",", ".")
        if s.count(".") > 1:
            s = s.replace(".", "")
    try:
        return float(s)
    except Exception:
        return None

# detect keywords to help categorize
EXPENSE_WORDS = ["gastei", "paguei", "pago", "comprei", "gasto", "gastos", "debito"]
INCOME_WORDS = ["recebi", "ganhei", "salario", "salário", "bonus", "entrada", "deposito", "depósito"]

FINANCEIRAS = ["nubank", "inter", "itau", "caixa", "santander", "bradesco", "c6", "neon", "picpay", "mercadopago", "mercado pago"]

def extract_transactions_from_text(text: str) -> List[dict]:
    """
    Retorna lista de dicts: {amount, type, category, note, card_name, cleared}
    """
    results = []
    # dividir por linhas; também tenta separar frases em uma única linha por palavras-chave
    lines = re.split(r"[\r\n]+", text)
    if len(lines) == 1:
        # tentar split por ocorrências de palavras-chave preservando palavra
        parts = re.split(r'(?=(?:\b(?:paguei|gastei|recebi|ganhei|comprei)\b))', lines[0], flags=re.IGNORECASE)
        parts = [p.strip() for p in parts if p.strip()]
        if parts:
            lines = parts

    for line in lines:
        low = line.lower()
        match = NUMBER_RE.search(line)
        if not match:
            continue
        raw = match.group(0)
        amount = normalize_number_str(raw)
        if amount is None:
            continue

        # determinar type
        if any(w in low for w in EXPENSE_WORDS):
            ttype = "saida"
        elif any(w in low for w in INCOME_WORDS):
            ttype = "entrada"
        else:
            # default heuristic
            ttype = "entrada" if "salario" in low or "salário" in low else "saida"

        # detectar financeira/cartao
        card_name = None
        for fin in FINANCEIRAS:
            if fin in low:
                card_name = fin
                break

        # detectar compra no cartão (pendente)
        is_card_purchase = bool(re.search(r"(no|com)\s+cart[aã]o", low) or "cartão" in low or "cartao" in low)
        is_card_payment = bool("paguei fatura" in low or "paguei fatura" in low or ("paguei" in low and "cartao" in low) or "fatura" in low)

        # categoria heuristics (more rules can be added)
        category = "geral"
        if any(kw in low for kw in ["mercado", "supermercado", "padaria", "hortifruti"]):
            category = "alimentação"
        elif any(kw in low for kw in ["uber", "taxi", "ônibus", "onibus", "gasolina", "combustivel", "metro", "metrô"]):
            category = "transporte"
        elif any(kw in low for kw in ["aluguel", "condominio", "condomínio", "iptu"]):
            category = "moradia"
        elif any(kw in low for kw in ["remedio", "remédio", "farmacia", "farmácia", "consulta", "medico"]):
            category = "saúde"
        elif any(kw in low for kw in ["cinema", "bar", "show", "lazer"]):
            category = "lazer"
        elif "salario" in low or "salário" in low or "recibo" in low:
            category = "salário"
        elif card_name:
            category = f"cartão {card_name}"

        # decide cleared
        cleared = True
        if is_card_purchase:
            cleared = False
        if is_card_payment:
            # payment affects balance, cleared True and should apply to pending — we'll mark as cleared True
            cleared = True

        note = line.strip()

        # if it's a card payment, tag category accordingly
        if is_card_payment:
            category = "pagamento de fatura"

        results.append({
            "amount": amount,
            "type": ttype,
            "category": category,
            "note": note,
            "card_name": card_name,
            "cleared": cleared
        })
    return results

# -------------------------
# CSV export helper
# -------------------------
def generate_csv_bytes(transactions: List[dict]) -> bytes:
    bio = io.BytesIO()
    text_wrapper = io.TextIOWrapper(bio, encoding="utf-8-sig", newline="", write_through=True)
    writer = csv.writer(text_wrapper, quoting=csv.QUOTE_MINIMAL)
    # header matching your table
    writer.writerow(["id", "user_id", "type", "amount", "category", "note", "date", "cleared", "card_name"])
    for t in transactions:
        writer.writerow([
            t.get("id", ""),
            t.get("user_id", ""),
            t.get("type", ""),
            t.get("amount", ""),
            t.get("category", ""),
            t.get("note", ""),
            t.get("date", ""),
            t.get("cleared", ""),
            t.get("card_name", "")
        ])
    text_wrapper.flush()
    bio.seek(0)
    return bio.read()

# -------------------------
# Routes / Webhook
# -------------------------
@app.get("/")
async def root():
    return {"status": "ok", "message": "🚀 Saldo Certo API com parser completo!"}

@app.post("/webhook")
async def webhook(request: Request):
    try:
        data = await request.json()
        logger.debug("Update recebido: %s", data)

        message = data.get("message")
        callback = data.get("callback_query")

        # --- callbacks de botões inline ---
        if callback:
            chat_id = callback["message"]["chat"]["id"]
            user_id = str(chat_id)
            q = callback.get("data")
            logger.info("Callback recebido: %s", q)

            if q == "show_balance":
                transacoes = obter_transacoes_usuario(user_id)
                total_gastos = sum(float(t["amount"]) for t in transacoes if t.get("type") == "saida")
                total_entradas = sum(float(t["amount"]) for t in transacoes if t.get("type") == "entrada")
                saldo = total_entradas - total_gastos
                send_message(chat_id, f"💵 Seu saldo atual é R${saldo:,.2f}", botoes_inline())

            elif q == "monthly_report":
                transacoes = obter_transacoes_usuario(user_id)
                # compute month start
                now = datetime.utcnow()
                start_month = datetime(now.year, now.month, 1).isoformat()
                total_income = sum(float(t["amount"]) for t in transacoes if t.get("type") == "entrada" and t.get("date", "") >= start_month)
                total_expense = sum(float(t["amount"]) for t in transacoes if t.get("type") == "saida" and t.get("date", "") >= start_month)
                pending_card = sum(float(t["amount"]) for t in transacoes if t.get("type") == "saida" and t.get("category", "").startswith("cartão") and not t.get("cleared"))
                saldo = total_income - total_expense
                text = (
                    f"📅 *Relatório do mês atual*\n\n"
                    f"Receitas: R$ {total_income:.2f}\n"
                    f"Despesas (confirmadas): R$ {total_expense:.2f}\n"
                    f"Compras no cartão (pendentes): R$ {pending_card:.2f}\n"
                    f"Saldo atual: R$ {saldo:.2f}"
                )
                send_message(chat_id, text, botoes_inline())

            elif q == "export_csv":
                transacoes = obter_transacoes_usuario(user_id)
                if not transacoes:
                    send_message(chat_id, "Nenhuma transação para exportar.", botoes_inline())
                else:
                    csv_bytes = generate_csv_bytes(transacoes)
                    send_document(chat_id, "transacoes.csv", csv_bytes, caption="Aqui está seu CSV")
                return JSONResponse(content={"ok": True})

            elif q == "reset_confirm":
                # ask for confirmation by edit? Simplify: do reset immediately
                ok = limpar_dados_usuario(user_id)
                if ok:
                    send_message(chat_id, "✅ Seus dados foram apagados.", botoes_inline())
                else:
                    send_message(chat_id, "❌ Falha ao apagar dados.", botoes_inline())

            elif q in ("add_expense", "add_income"):
                if q == "add_expense":
                    send_message(chat_id, "💸 Envie algo como: `Gastei 50 no Nubank`", botoes_inline())
                else:
                    send_message(chat_id, "💰 Envie algo como: `Recebi 2000 salário`", botoes_inline())
            else:
                send_message(chat_id, "Opção não reconhecida.", botoes_inline())

            return JSONResponse(content={"ok": True})

        # --- mensagens normais ---
        if message:
            chat_id = message["chat"]["id"]
            user_id = str(chat_id)
            text = (message.get("text") or "").strip()
            low = text.lower()

            # greetings
            if low in ("/start", "oi", "olá", "ola"):
                send_message(chat_id, "👋 Olá! Eu sou seu assistente financeiro.\nUse os botões abaixo ou envie mensagens como 'Gastei 50 no mercado'.", botoes_inline())
                return JSONResponse(content={"ok": True})

            # parse and register transactions (supports multiple lines)
            extracted = extract_transactions_from_text(text)
            if extracted:
                confirmations = []
                for item in extracted:
                    amount = item["amount"]
                    ttype = item["type"]
                    category = item["category"]
                    note = item["note"]
                    card_name = item["card_name"]
                    cleared = item["cleared"]
                    ok = registrar_transacao(user_id, ttype, category, amount, note, card_name, cleared)
                    if ok:
                        if ttype == "entrada":
                            confirmations.append(f"✅ Entrada de R${amount:,.2f} registrada.")
                        else:
                            status = "pendente" if not cleared else "confirmada"
                            confirmations.append(f"💸 Gasto de R${amount:,.2f} registrado ({category}) — {status}.")
                    else:
                        confirmations.append(f"❌ Falha ao registrar: R${amount:,.2f}")
                send_message(chat_id, "\n".join(confirmations), botoes_inline())
                return JSONResponse(content={"ok": True})

            # quick commands
            if "saldo" in low:
                transacoes = obter_transacoes_usuario(user_id)
                total_gastos = sum(float(t["amount"]) for t in transacoes if t.get("type") == "saida")
                total_entradas = sum(float(t["amount"]) for t in transacoes if t.get("type") == "entrada")
                saldo = total_entradas - total_gastos
                send_message(chat_id, f"💰 Seu saldo atual é R${saldo:,.2f}", botoes_inline())
                return JSONResponse(content={"ok": True})

            if "resumo" in low or "mensal" in low:
                transacoes = obter_transacoes_usuario(user_id)
                total_gastos = sum(float(t["amount"]) for t in transacoes if t.get("type") == "saida")
                total_entradas = sum(float(t["amount"]) for t in transacoes if t.get("type") == "entrada")
                saldo = total_entradas - total_gastos
                send_message(chat_id, f"📊 Entradas: R${total_entradas:,.2f}\n💸 Saídas: R${total_gastos:,.2f}\n📈 Saldo: R${saldo:,.2f}", botoes_inline())
                return JSONResponse(content={"ok": True})

            if "reset" in low or "limpar" in low:
                ok = limpar_dados_usuario(user_id)
                if ok:
                    send_message(chat_id, "🔄 Seus dados foram apagados.", botoes_inline())
                else:
                    send_message(chat_id, "⚠️ Não foi possível apagar seus dados.", botoes_inline())
                return JSONResponse(content={"ok": True})

            # fallback
            send_message(chat_id, "💬 Comandos:\n- Recebi 100,00\n- Gastei 50 no Nubank\n- 📊 Resumo mensal\n- 💰 Saldo\n- 🔄 Resetar dados", botoes_inline())
            return JSONResponse(content={"ok": True})

        return JSONResponse(content={"ok": True})

    except Exception as e:
        logger.exception("Erro no webhook: %s", e)
        return JSONResponse(content={"ok": False, "error": str(e)}, status_code=500)
