# api/webhook.py
import os
import re
import io
import csv
import requests
import logging
import openpyxl
import time
from openpyxl.utils import get_column_letter
from datetime import datetime
from pathlib import Path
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
                {"text": "📈 Exportar Excel", "callback_data": "export_excel"}  # 🆕 Novo botão
            ],
            [
                {"text": "📊 Relatório mensal", "callback_data": "monthly_report"},
                {"text": "📅 Filtrar período", "callback_data": "filter_period"}
            ],
            [
                {"text": "⚙️ Limites", "callback_data": "limite_menu"},
                {"text": "🗑️ Resetar conta", "callback_data": "reset_confirm"}
            ],
            [
                {"text": "💵 Saldo atual", "callback_data": "show_balance"}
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
        logger.info("🟢 Inserindo transacao: %s", data)
        # Atualiza também na planilha Excel local
        registrar_na_planilha(tipo, categoria, valor, descricao, card_name)

        resp = supabase.table("transactions").insert(data).execute()

        # 🔍 Log detalhado da resposta do Supabase
        logger.info("📤 Supabase insert response: %s", getattr(resp, "data", resp))
        if hasattr(resp, "data") and resp.data:
            logger.info("✅ Transação salva com sucesso: %s", resp.data)
        else:
            logger.warning("⚠️ Nenhum dado retornado pelo insert — pode não ter salvo corretamente.")

        return True
    except Exception as e:
        logger.exception("❌ Erro ao registrar transacao no Supabase: %s", e)
        return False

# Em produção (Vercel), a planilha será salva na pasta temporária /tmp
if os.getenv("VERCEL"):
    EXCEL_PATH = Path("/tmp/Controle_Financeiro_Interativo.xlsx")
else:
    EXCEL_PATH = Path(__file__).resolve().parent / "Controle_Financeiro_Interativo.xlsx"

def registrar_na_planilha(tipo, categoria, valor, descricao, card_name=None, conta="Padrão", observacao=""):
    """
    Adiciona o lançamento na aba 'Lançamentos' do Excel.
    Se o arquivo não existir, apenas ignora (para evitar erro no servidor).
    """
    try:
        if not EXCEL_PATH.exists():
            print("⚠️ Planilha Excel não encontrada. Ignorando registro local.")
            return

        wb = openpyxl.load_workbook(EXCEL_PATH)
        ws = wb["Lançamentos"]

        # Procura a primeira linha vazia
        next_row = ws.max_row + 1

        ws.cell(row=next_row, column=1).value = datetime.now().strftime("%Y-%m-%d")
        ws.cell(row=next_row, column=2).value = "Entrada" if tipo == "entrada" else "Saída"
        ws.cell(row=next_row, column=3).value = descricao
        ws.cell(row=next_row, column=4).value = categoria
        ws.cell(row=next_row, column=5).value = "Crédito" if tipo == "saida_cartao" else "Dinheiro"
        ws.cell(row=next_row, column=6).value = card_name or ""
        ws.cell(row=next_row, column=7).value = ""
        ws.cell(row=next_row, column=8).value = ""
        ws.cell(row=next_row, column=9).value = float(valor)
        ws.cell(row=next_row, column=10).value = conta
        ws.cell(row=next_row, column=11).value = observacao

        wb.save(EXCEL_PATH)
        print(f"✅ Registro adicionado na planilha Excel: {descricao} - R${valor}")
    except Exception as e:
        print(f"❌ Erro ao atualizar Excel: {e}")

def obter_transacoes_usuario(user_id):
    try:
        response = supabase.table("transactions") \
            .select("*") \
            .eq("user_id", user_id) \
            .order("date", desc=True) \
            .execute()
        return response.data
    except Exception as e:
        print(f"Erro ao obter transacoes: {e}")
        return []

def salvar_limite_usuario(user_id: str, nome: str, valor: float):
    try:
        data = {"user_id": user_id, "nome": nome, "valor": valor}
        supabase.table("limites").insert(data).execute()
        return True
    except Exception as e:
        logger.exception("Erro ao inserir limite: %s", e)
        return False


def obter_limites_usuario(user_id: str):
    try:
        res = supabase.table("limites").select("*").eq("user_id", user_id).execute()
        return res.data or []
    except Exception as e:
        logger.exception("Erro ao buscar limites: %s", e)
        return []

def obter_total_gastos_por_limite(user_id: str, nome_limite: str) -> float:
    """
    Soma todos os gastos associados ao limite informado (por nome de cartão/categoria).
    """
    try:
        response = (
            supabase.table("transactions")
            .select("amount, category, card_name, type")
            .eq("user_id", user_id)
            .execute()
        )

        total = 0.0
        for t in response.data or []:
            if t.get("type") in ("saida", "saida_cartao"):
                categoria = (t.get("category") or "").lower()
                cartao = (t.get("card_name") or "").lower()
                if nome_limite.lower() in (categoria, cartao):
                    total += float(t["amount"])
        return total
    except Exception as e:
        logger.exception("Erro ao somar gastos por limite: %s", e)
        return 0.0



def limpar_dados_usuario(user_id: str):
    try:
        resp = supabase.table("transactions").delete().eq("user_id", user_id).execute()
        logger.info("Limpar dados resp: %s", getattr(resp, "data", resp))
        return True
    except Exception as e:
        logger.exception("Erro ao limpar dados: %s", e)
        return False

def calcular_saldo(supabase, user_id):
    try:
        response = (
            supabase.table("transactions")
            .select("*")
            .eq("user_id", str(user_id))
            .order("date", desc=True)
            .execute()
        )

        transacoes = response.data or []

        total_entradas = sum(float(t["amount"]) for t in transacoes if t.get("type") == "entrada")
        # 💳 Ignora saídas de cartão (não impactam saldo)
        total_saidas = sum(float(t["amount"]) for t in transacoes if t.get("type") == "saida")
        total_entradas = sum(float(t["amount"]) for t in transacoes if t.get("type") == "entrada")
        saldo = total_entradas - total_saidas

        return saldo

    except Exception as e:
        print("Erro ao calcular saldo:", e)
        return 0.0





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
# -------------------------
# 💳 Extração de Cartão de Crédito (nova função)
# -------------------------
padrao_cartao = re.compile(
    r"(?:no|na|com|pelo|pela|usando|utilizando)\s+cart[aã]o(?:\s+de)?\s+cr[eé]dito\s+(\w+)",
    re.IGNORECASE
)

padrao_cartao_simplificado = re.compile(
    r"cart[aã]o(?:\s+de)?\s+cr[eé]dito\s+(\w+)",
    re.IGNORECASE
)

def extrair_cartao(mensagem: str) -> str | None:
    """Extrai o nome do cartão de crédito usado na mensagem."""
    match = padrao_cartao.search(mensagem)
    if match:
        return match.group(1).capitalize()

    match = padrao_cartao_simplificado.search(mensagem)
    if match:
        return match.group(1).capitalize()

    return None

def extract_transactions_from_text(text: str) -> List[dict]:
    """
    Retorna lista de dicts: {amount, type, category, note, card_name, cleared}
    """
    results = []
    lines = re.split(r"[\r\n]+", text)
    if len(lines) == 1:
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

        # 🔹 Detectar palavras de ação
        is_expense = any(w in low for w in EXPENSE_WORDS)
        is_income = any(w in low for w in INCOME_WORDS)

        # 💳 Detecta cartão de crédito
        card_name = extrair_cartao(low)
        if not card_name:
            for fin in FINANCEIRAS:
                if fin in low:
                    card_name = fin.capitalize()
                    break

        # ---------------------------------------
        # 💳 1️⃣ Gasto no cartão de crédito
        # ---------------------------------------
        if re.search(r"gastei\s+[\d,.]+\s*(?:de|em)?\s*.+?\s*(?:no|na|com|pelo|pela)\s*cart[aã]o\s*de\s*cr[eé]dito", low):
            categoria_match = re.search(
                r"gastei\s+[\d,.]+\s*(?:de|em)?\s*(.+?)\s*(?:no|na|com|pelo|pela)\s*cart[aã]o",
                low
            )
            categoria = categoria_match.group(1).strip() if categoria_match else "geral"
            results.append({
                "amount": amount,
                "type": "saida_cartao",
                "category": categoria,
                "note": line.strip(),
                "card_name": card_name,
                "cleared": False  # 💳 pendente
            })
            continue

        # ---------------------------------------
        # 💸 2️⃣ Pagamento de fatura do cartão
        # ---------------------------------------
        if re.search(r"paguei\s+[\d,.]+\s*(?:do|da)\s*cart[aã]o\s*de\s*cr[eé]dito", low) or "paguei fatura" in low:
            results.append({
                "amount": amount,
                "type": "saida",
                "category": "pagamento de fatura",
                "note": line.strip(),
                "card_name": card_name,
                "cleared": True  # ✅ confirmado
            })
            continue

        # ---------------------------------------
        # 💰 3️⃣ Entrada normal (recebi, ganhei)
        # ---------------------------------------
        if is_income:
            category = "salário" if "salario" in low or "salário" in low else "entrada"
            results.append({
                "amount": amount,
                "type": "entrada",
                "category": category,
                "note": line.strip(),
                "card_name": None,
                "cleared": True
            })
            continue

        # ---------------------------------------
        # 💵 4️⃣ Saída comum (sem cartão)
        # ---------------------------------------
        if is_expense:
            category = "geral"
            if any(kw in low for kw in ["mercado", "supermercado", "padaria"]):
                category = "alimentação"
            elif any(kw in low for kw in ["uber", "taxi", "ônibus", "gasolina"]):
                category = "transporte"
            elif any(kw in low for kw in ["aluguel", "condominio", "iptu"]):
                category = "moradia"
            elif any(kw in low for kw in ["remedio", "farmacia", "consulta"]):
                category = "saúde"

            results.append({
                "amount": amount,
                "type": "saida",
                "category": category,
                "note": line.strip(),
                "card_name": card_name,
                "cleared": True
            })
            continue

    return results


# -------------------------
# CSV export helper (ATUALIZADO)
# -------------------------
def generate_csv_bytes(transactions: List[dict]) -> bytes:
    output = io.StringIO()
    # Usando ponto e vírgula como separador (padrão em muitos softwares PT-BR)
    writer = csv.writer(output, delimiter=';', quoting=csv.QUOTE_MINIMAL)

    # ➡️ NOVOS CABEÇALHOS para melhor análise/Dashboard
    writer.writerow([
        "Data_Completa",
        "Data_Ano",
        "Data_Mes",
        "Tipo_Principal",
        "Tipo_Detalhado",
        "Valor_Bruto",
        "Categoria",
        "Cartao",
        "Descricao",
        "Status_Confirmacao",
        "ID_Transacao",
        "ID_Usuario"
    ])

    for t in transactions:
        t_id = t.get("id", "")
        user_id = t.get("user_id", "")
        amount = float(t.get('amount', 0))
        category = t.get("category", "")
        note = t.get("note", "")
        card_name = t.get("card_name", "") or ""
        cleared = t.get("cleared")
        date_iso = t.get("date")

        date_full = ""
        date_year = ""
        date_month = ""

        try:
            if date_iso:
                dt_obj = datetime.fromisoformat(
                    date_iso.replace("Z", "+00:00"))  # Garante compatibilidade com formatos Supabase
                date_full = dt_obj.strftime("%d/%m/%Y %H:%M:%S")
                date_year = str(dt_obj.year)
                date_month = dt_obj.strftime("%Y-%m")  # Formato ano-mês para fácil ordenação
        except Exception:
            date_full = date_iso

        # Definindo Tipos para o Dashboard
        if t.get("type") == "entrada":
            tipo_principal = "Receita"
            tipo_detalhado = "Entrada Comum"
        elif t.get("type") == "saida":
            tipo_principal = "Despesa"
            tipo_detalhado = "Saída Comum"  # Ou 'Pagamento Fatura'
        elif t.get("type") == "saida_cartao":
            tipo_principal = "Despesa"
            tipo_detalhado = "Gasto Cartão Crédito"
        else:
            tipo_principal = "Outros"
            tipo_detalhado = t.get("type", "desconhecido")

        # ⚠️ FORMATO NUMÉRICO INTERNACIONAL COM PONTO PARA FÁCIL IMPORTAÇÃO
        # É mais fácil o usuário trocar a formatação do Excel/Sheets do que o Python
        # fazer a formatação de moeda local que quebra a importação.
        valor_str = f"{amount:.2f}"

        writer.writerow([
            date_full,
            date_year,
            date_month,
            tipo_principal,
            tipo_detalhado,
            valor_str,
            category.title(),  # Padroniza categoria
            card_name.title(),  # Padroniza cartão
            note,
            "Confirmado" if cleared else "Pendente",
            t_id,
            user_id
        ])

    # Gera bytes em UTF-8 com BOM pra abrir bonito no Excel/Sheets
    csv_bytes = ("\ufeff" + output.getvalue()).encode("utf-8")
    return csv_bytes


# -------------------------
# Routes / Webhook
# -------------------------
@app.get("/api/webhook")
async def root():
    return {"status": "ok", "message": "🚀 Saldo Certo API com parser completo!"}

@app.post("/api/webhook")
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
                total_entradas = sum(float(t["amount"]) for t in transacoes if t.get("type") == "entrada")
                total_saidas = sum(float(t["amount"]) for t in transacoes if t.get("type") == "saida")
                saldo = total_entradas - total_saidas

                total_entradas_fmt = f"{total_entradas:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                total_saidas_fmt = f"{total_saidas:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                saldo_fmt = f"{saldo:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

                texto = (
                    f"📊 *Resumo geral:*\n\n"
                    f"💰 Entradas: R$ {total_entradas_fmt}\n"
                    f"💸 Saídas: R$ {total_saidas_fmt}\n"
                    f"💵 *Saldo atual:* R$ {saldo_fmt}"
                )

                send_message(chat_id, texto, botoes_inline())



            elif q == "monthly_report":

                from collections import defaultdict

                transacoes = obter_transacoes_usuario(user_id)

                now = datetime.utcnow()

                start_month = datetime(now.year, now.month, 1).isoformat()

                total_income = sum(

                    float(t["amount"])

                    for t in transacoes

                    if t.get("type") == "entrada" and t.get("date", "") >= start_month

                )

                total_expense = sum(

                    float(t["amount"])

                    for t in transacoes

                    if t.get("type") == "saida" and t.get("date", "") >= start_month

                )

                saldo = total_income - total_expense

                # 💳 Totais por cartão de crédito

                card_totals = defaultdict(float)

                for t in transacoes:

                    if (

                            t.get("type") == "saida_cartao"

                            and t.get("date", "") >= start_month

                    ):
                        card = (t.get("card_name") or "desconhecido").title()

                        card_totals[card] += float(t["amount"])

                # 🔹 Texto dos cartões

                cards_text = (

                        "\n".join([

                            f"💳 {c}: R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

                            for c, v in card_totals.items()

                        ])

                        or "Nenhum gasto com cartão."

                )

                # 🧾 Texto final

                text = (

                    f"📅 *Relatório do mês atual*\n\n"

                    f"💰 Receitas: R$ {total_income:,.2f}\n"

                    f"💸 Despesas confirmadas: R$ {total_expense:,.2f}\n"

                    f"💵 Saldo atual: R$ {saldo:,.2f}\n\n"

                    f"*Gastos no cartão de crédito:*\n{cards_text}"

                ).replace(",", "X").replace(".", ",").replace("X", ".")

                send_message(chat_id, text, botoes_inline())




            elif q == "export_csv":

                transacoes = obter_transacoes_usuario(user_id)

                if not transacoes:

                    send_message(chat_id, "⚠️ Nenhuma transação encontrada para exportar.", botoes_inline())

                else:

                    csv_bytes = generate_csv_bytes(transacoes)

                    send_document(

                        chat_id,

                        filename=f"transacoes_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.csv",

                        file_bytes=csv_bytes,

                        caption="📁 *Planilha CSV gerada com sucesso!*"

                    )

                return JSONResponse(content={"ok": True})

            elif q == "export_excel":
                try:
                    if EXCEL_PATH.exists():
                        with open(EXCEL_PATH, "rb") as f:
                            send_document(
                                chat_id,
                                filename="Controle_Financeiro_Interativo.xlsx",
                                file_bytes=f.read(),
                                caption="📊 *Planilha Excel atualizada com seus lançamentos!*"
                            )
                    else:
                        send_message(chat_id, "⚠️ A planilha ainda não foi gerada ou está fora do diretório.",
                                     botoes_inline())
                except Exception as e:
                    logger.exception("Erro ao exportar Excel: %s", e)
                    send_message(chat_id, "❌ Erro ao tentar exportar a planilha.", botoes_inline())





            elif q == "reset_confirm":

                ok = limpar_dados_usuario(user_id)

                if ok:

                    send_message(chat_id, "✅ Seus dados foram apagados.", botoes_inline())

                else:

                    send_message(chat_id, "❌ Falha ao apagar dados.", botoes_inline())



            elif q == "filter_period":

                send_message(

                    chat_id,

                    "📅 Envie o período que deseja filtrar, por exemplo:\n`01/09/2025 a 30/09/2025`",

                    botoes_inline()

                )




            elif q == "limite_menu":

                botoes = {

                    "inline_keyboard": [

                        [{"text": "➕ Adicionar limite", "callback_data": "limite_add"}],

                        [{"text": "✏️ Editar limite", "callback_data": "limite_edit"}],

                        [{"text": "❌ Excluir limite", "callback_data": "limite_delete"}],

                        [{"text": "📋 Ver limites", "callback_data": "limite_list"}],

                        [{"text": "🧹 Remover todos os limites", "callback_data": "limite_clear"}],

                        [{"text": "⬅️ Voltar", "callback_data": "voltar_menu"}],

                    ]

                }

                send_message(chat_id, "💳 *Menu de limites:*", botoes)



            elif q == "limite_list":

                try:

                    limites = obter_limites_usuario(user_id)

                    if limites:

                        texto = "💳 *Seus limites cadastrados:*\n\n"

                        for l in limites:
                            texto += f"🏦 {l['nome']}: R$ {float(l['valor']):,.2f}\n"

                        send_message(chat_id, texto, botoes_inline())

                    else:

                        send_message(chat_id, "❌ Nenhum limite cadastrado ainda.", botoes_inline())

                except Exception as e:

                    logger.exception("Erro ao buscar limites: %s", e)

                    send_message(chat_id, "⚠️ Não foi possível carregar seus limites.", botoes_inline())



            elif q == "limite_add":

                send_message(

                    chat_id,

                    "🆕 Envie o nome e valor do limite no formato:\n\n`Nubank 2500` ou `Inter 1500.50`",

                    botoes_inline()

                )


            elif q == "limite_edit":

                send_message(

                    chat_id,

                    "✏️ Envie o nome do limite que deseja alterar e o novo valor, no formato:\n\n`Nubank 3000`",

                    botoes_inline()

                )

            elif q == "limite_delete":
                limites = obter_limites_usuario(user_id)
                if not limites:
                    send_message(chat_id, "❌ Nenhum limite cadastrado para excluir.", botoes_inline())
                else:
                    botoes = {"inline_keyboard": []}
                    for l in limites:
                        nome = l["nome"]
                        botoes["inline_keyboard"].append([
                            {"text": f"🗑️ Remover {nome}", "callback_data": f"del_{nome.lower()}"}
                        ])
                    botoes["inline_keyboard"].append(
                        [{"text": "⬅️ Voltar", "callback_data": "limite_menu"}]
                    )
                    send_message(chat_id, "Escolha o limite que deseja remover:", botoes)

            elif q.startswith("del_"):
                nome = q.replace("del_", "").strip().title()
                try:
                    limites = obter_limites_usuario(user_id)
                    existente = next((l for l in limites if l["nome"].lower() == nome.lower()), None)
                    if existente:
                        supabase.table("limites").delete().eq("id", existente["id"]).execute()
                        send_message(chat_id, f"🗑️ Limite '{nome}' removido com sucesso.", botoes_inline())
                    else:
                        send_message(chat_id, f"⚠️ Limite '{nome}' não encontrado.", botoes_inline())
                except Exception as e:
                    logger.exception("Erro ao remover limite: %s", e)
                    send_message(chat_id, "❌ Ocorreu um erro ao tentar remover o limite.", botoes_inline())



            elif q == "limite_delete":
                send_message(
                    chat_id,
                    "🗑️ Envie o nome do limite que deseja excluir (ex: `Nubank`).",
                    botoes_inline()
                )

            elif q == "limite_clear":
                try:
                    supabase.table("limites").delete().eq("user_id", user_id).execute()
                    send_message(chat_id, "🧹 Todos os limites foram removidos com sucesso!", botoes_inline())
                except Exception as e:
                    logger.exception("Erro ao limpar limites: %s", e)
                    send_message(chat_id, "⚠️ Ocorreu um erro ao remover os limites.", botoes_inline())

            elif q.startswith("ask_delete_"):
                transacao_id = q.replace("ask_delete_", "")
                botoes = {
                    "inline_keyboard": [
                        [
                            {"text": "✅ Confirmar", "callback_data": f"confirm_delete_{transacao_id}"},
                            {"text": "❌ Cancelar", "callback_data": "cancel_delete"}
                        ]
                    ]
                }
                send_message(chat_id, "⚠️ Tem certeza que deseja deletar esta transação?", botoes)

            elif q.startswith("confirm_delete_"):
                transacao_id = q.replace("confirm_delete_", "")
                supabase.table("transactions").delete().eq("id", transacao_id).execute()
                send_message(chat_id, "✅ Transação deletada com sucesso!", botoes_inline())

            elif q == "cancel_delete":
                send_message(chat_id, "❌ Exclusão cancelada.", botoes_inline())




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

            # --- Comando /gerenciar ---
            if low == "/gerenciar":
                # Busca as últimas 5 transações e envia com botões de deletar
                data = supabase.table("transactions").select("*").eq("user_id", user_id).order("date", desc=True).limit(
                    5).execute()
                if not data.data:
                    send_message(chat_id, "⚠️ Nenhum lançamento encontrado.", botoes_inline())
                    return JSONResponse(content={"ok": True})

                for item in data.data:
                    tipo = "💰 Receita" if item["type"] == "entrada" else "💸 Gasto"
                    texto = f"{tipo}\n📝 {item['note']}\n💵 R$ {item['amount']:.2f}"

                    botoes = {
                        "inline_keyboard": [
                            [{"text": "🗑️ Deletar", "callback_data": f"ask_delete_{item['id']}"}]
                        ]
                    }
                    send_message(chat_id, texto, botoes)

                return JSONResponse(content={"ok": True})

            # --- 📅 Filtrar período ---
            import re
            match_period = re.match(r"(\d{2}/\d{2}/\d{4})\s*(?:a|-|até)\s*(\d{2}/\d{2}/\d{4})", low)
            if match_period:
                try:
                    start_str, end_str = match_period.groups()
                    start = datetime.strptime(start_str, "%d/%m/%Y")
                    end = datetime.strptime(end_str, "%d/%m/%Y") + timedelta(days=1)

                    transacoes = obter_transacoes_usuario(user_id)
                    filtradas = [
                        t for t in transacoes
                        if start <= datetime.fromisoformat(t["date"]) < end
                    ]

                    total_entradas = sum(float(t["amount"]) for t in filtradas if t["type"] == "entrada")
                    total_saidas = sum(float(t["amount"]) for t in filtradas if t["type"] in ("saida", "saida_cartao"))
                    saldo = total_entradas - total_saidas

                    total_entradas_fmt = f"{total_entradas:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                    total_saidas_fmt = f"{total_saidas:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                    saldo_fmt = f"{saldo:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

                    texto = (
                        f"📅 *Período:* {start_str} → {end_str - timedelta(days=1):%d/%m/%Y}\n\n"
                        f"💰 Entradas: R$ {total_entradas_fmt}\n"
                        f"💸 Saídas: R$ {total_saidas_fmt}\n"
                        f"💵 *Saldo:* R$ {saldo_fmt}"
                    )

                    send_message(chat_id, texto, botoes_inline())
                    return JSONResponse(content={"ok": True})

                except Exception as e:
                    send_message(chat_id,
                                 "⚠️ Não consegui entender o formato da data. Tente `01/09/2025 a 30/09/2025`.",
                                 botoes_inline())
                    logger.exception("Erro ao filtrar período: %s", e)
                    return JSONResponse(content={"ok": True})


            # --- 💳 Adicionar ou editar limite ---

            elif re.match(r"^[a-zA-ZÀ-ÿ0-9\s]+\s+\d+[.,]?\d*$", text):

                try:

                    partes = text.rsplit(" ", 1)

                    nome = partes[0].strip().title()

                    valor = float(partes[1].replace(",", "."))

                    limites = obter_limites_usuario(user_id)

                    existente = next((l for l in limites if l["nome"].lower() == nome.lower()), None)

                    if existente:

                        # Atualiza

                        supabase.table("limites").update({"valor": valor}).eq("id", existente["id"]).execute()

                        send_message(chat_id, f"✏️ Limite '{nome}' atualizado para R$ {valor:,.2f}", botoes_inline())

                    else:

                        # Cria novo

                        salvar_limite_usuario(user_id, nome, valor)

                        send_message(chat_id, f"✅ Limite '{nome}' cadastrado com sucesso: R$ {valor:,.2f}",
                                     botoes_inline())

                except Exception as e:

                    logger.exception("Erro ao salvar limite: %s", e)

                    send_message(chat_id, "⚠️ Não consegui cadastrar/editar o limite. Tente algo como `Nubank 2500`.",
                                 botoes_inline())


            # --- ❌ Excluir limite ---

            elif re.match(r"^[a-zA-ZÀ-ÿ0-9\s]+$", text):

                try:

                    nome = text.strip().title()

                    limites = obter_limites_usuario(user_id)

                    existente = next((l for l in limites if l["nome"].lower() == nome.lower()), None)

                    if existente:

                        supabase.table("limites").delete().eq("id", existente["id"]).execute()

                        send_message(chat_id, f"🗑️ Limite '{nome}' excluído com sucesso.", botoes_inline())

                    else:

                        # Ignora se o texto não for um nome de limite

                        pass

                except Exception as e:

                    logger.exception("Erro ao excluir limite: %s", e)

                    send_message(chat_id, "⚠️ Não consegui excluir o limite. Tente algo como `Nubank`.",
                                 botoes_inline())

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
                            confirmations.append(f"✅ Entrada de R${amount:,.2f} registrada ({category}).")
                        else:
                            status = "pendente" if not cleared else "confirmada"
                            confirmations.append(f"💸 Gasto de R${amount:,.2f} registrado ({category}) — {status}.")
                    else:
                        confirmations.append(f"❌ Falha ao registrar: R${amount:,.2f}")

                # 🔍 Verifica limites do usuário após cada gasto
                if ttype in ("saida", "saida_cartao"):
                    try:
                        limites = obter_limites_usuario(user_id)
                        for limite in limites:
                            nome_limite = limite["nome"]
                            valor_limite = float(limite["valor"])
                            total_gasto = obter_total_gastos_por_limite(user_id, nome_limite)

                            if valor_limite <= 0:
                                continue

                            perc_usado = (total_gasto / valor_limite) * 100

                            if 80 <= perc_usado < 100:
                                send_message(
                                    chat_id,
                                    f"⚠️ *Atenção!* Você já utilizou {perc_usado:.1f}% do limite *{nome_limite}* "
                                    f"(R$ {total_gasto:,.2f} / R$ {valor_limite:,.2f}).".replace(",", "X").replace(".",
                                                                                                                   ",").replace(
                                        "X", "."),
                                    botoes_inline()
                                )

                            elif perc_usado >= 100:
                                send_message(
                                    chat_id,
                                    f"🚨 *Limite excedido!* O limite *{nome_limite}* foi ultrapassado!\n\n"
                                    f"💰 Gastos: R$ {total_gasto:,.2f}\n"
                                    f"💳 Limite: R$ {valor_limite:,.2f}".replace(",", "X").replace(".", ",").replace("X",
                                                                                                                    "."),
                                    botoes_inline()
                                )
                    except Exception as e:
                        logger.exception("Erro ao verificar limites: %s", e)

                # 🔹 Após registrar, calcula o saldo atualizado com função dedicada:
                saldo = calcular_saldo(supabase, user_id)

                confirmations.append(
                    f"\n💰 *Saldo atual:* R${saldo:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                )

                send_message(chat_id, "\n".join(confirmations), botoes_inline())
                return JSONResponse(content={"ok": True})

            # quick commands
            if "saldo" in low:
                saldo = calcular_saldo(supabase, user_id)
                saldo_formatado = f"{saldo:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                send_message(chat_id, f"💰 Seu saldo atual é R${saldo_formatado}", botoes_inline())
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
