#!/usr/bin/env python3
# SaldoCerto.py - Bot financeiro consolidado (suporte a cartão, financeiras, limites, CSV seguro)

import os
import sqlite3
import logging
import re
import io
import csv
from datetime import datetime, timedelta, timezone
from typing import List, Tuple, Optional

import telegram
from telegram import Update, InputFile, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    MessageHandler,
    CommandHandler,
    CallbackQueryHandler,
    filters
)

# ===== CONFIGURAÇÃO =====
# Preferir variável de ambiente (bom para Vercel), mas permitir token hardcoded para testes locais.
TELEGRAM_TOKEN = os.environ.get("BOT_TOKEN") or "8319337394:AAFrrd64nlaGcMPJyQ5j7247QdFNAVAVTIA"
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# usar /tmp para persistência no ambiente serverless (Vercel). Se /tmp não existir (local), usa arquivo local.
DEFAULT_DB_PATH = os.path.join("/tmp", "saldo_certo.db")
if not os.path.isdir("/tmp"):
    DB = "saldo_certo.db"
else:
    DB = DEFAULT_DB_PATH

conn = None

STOPWORDS = {"de", "do", "da", "em", "no", "na", "para", "ao", "à", "e", "com", "o", "a", "um", "uma", "por", "dos", "das"}

CATEGORIES_EXPENSE = {
    "alimentação": ["mercado", "supermercado", "restaurante", "almoço", "lanchonete", "fastfood", "refeição"],
    "transporte": ["uber", "taxi", "ônibus", "onibus", "gasolina", "combustivel", "metrô", "metro"],
    "moradia": ["aluguel", "condomínio", "condominio", "iptu"],
    "saúde": ["remédio", "remedio", "medicamento", "farmácia", "farmacia", "consulta"],
    "lazer": ["cinema", "bar", "show", "lazer"],
    # categoria para compras no cartão
    "cartão de crédito": ["cartão", "cartao", "crédito", "credito"]
}
CATEGORIES_INCOME = {"salário": ["salário", "salario"], "outros": ["bonus", "bônus", "presente", "devolução"]}

# Lista de financeiras/bancos para detectar no texto (pode estender)
FINANCEIRAS = [
    "nubank", "inter", "itau", "itáu", "santander", "bradesco", "c6", "neon",
    "picpay", "caixa", "banco do brasil", "bb", "banrisul", "next", "original",
    "mercado pago", "mercadopago"
]

# ===== BANCO DE DADOS =====
def init_db():
    global conn
    conn = sqlite3.connect(DB, check_same_thread=False)
    c = conn.cursor()
    # criar tabela com cleared e financeira (compatível com versões antigas que não tinham essas colunas)
    c.execute("""CREATE TABLE IF NOT EXISTS transactions(
        id INTEGER PRIMARY KEY,
        user_id TEXT,
        type TEXT,
        amount REAL,
        category TEXT,
        note TEXT,
        date TEXT,
        cleared INTEGER DEFAULT 1,
        financeira TEXT DEFAULT NULL
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS categories_learned(
        word TEXT PRIMARY KEY,
        category TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS limits(
        user_id TEXT,
        category TEXT,
        limit_value REAL,
        PRIMARY KEY (user_id, category)
    )""")
    conn.commit()
    ensure_cleared_column()
    ensure_financeira_column()

def ensure_cleared_column():
    """
    Verifica se a coluna 'cleared' existe; se não existir, adiciona com default 1.
    """
    c = conn.cursor()
    c.execute("PRAGMA table_info(transactions)")
    cols = [r[1] for r in c.fetchall()]
    if "cleared" not in cols:
        try:
            c.execute("ALTER TABLE transactions ADD COLUMN cleared INTEGER DEFAULT 1")
            conn.commit()
            logger.info("Coluna 'cleared' adicionada ao banco.")
        except sqlite3.OperationalError:
            logger.exception("Falha ao tentar adicionar coluna 'cleared'.")

def ensure_financeira_column():
    c = conn.cursor()
    c.execute("PRAGMA table_info(transactions)")
    cols = [r[1] for r in c.fetchall()]
    if "financeira" not in cols:
        try:
            c.execute("ALTER TABLE transactions ADD COLUMN financeira TEXT DEFAULT NULL")
            conn.commit()
            logger.info("Coluna 'financeira' adicionada ao banco.")
        except sqlite3.OperationalError:
            logger.exception("Falha ao tentar adicionar coluna 'financeira'.")

# ===== TRANSAÇÕES =====
def add_transaction(user_id: str, amount: float, category: str, note: str = "", ttype: str = None, financeira: Optional[str] = None) -> List[str]:
    """
    Regras:
     - compras no cartão: stored as negative expense, cleared=0 (pendente), opcionalmente com financeira
     - pagamento de fatura: stored as expense (negative), cleared=1 (afeta saldo) e aplica pending FIFO (opcionalmente por financeira)
     - transações normais: stored with cleared=1
    Retorna lista de mensagens de alerta a serem enviadas ao usuário.
    """
    alerts: List[str] = []
    if ttype is None:
        ttype = "income" if amount >= 0 else "expense"

    c = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()

    # Compra no cartão (registrada como pendente)
    if category == "cartão de crédito" and ttype == "expense":
        amt = -abs(amount)
        c.execute(
            "INSERT INTO transactions(user_id,type,amount,category,note,date,cleared,financeira) VALUES (?,?,?,?,?,?,?,?)",
            (str(user_id), "expense", float(amt), category, note, now_iso, 0, financeira)
        )
        conn.commit()
        pretty_fin = f" ({financeira.capitalize()})" if financeira else ""
        alerts.append(f"💳 Compra no cartão registrada (pendente){pretty_fin}: R$ {abs(amt):.2f}")
        return alerts

    # Pagamento de fatura (reduz saldo e aplica pending)
    if category == "pagamento de fatura":
        amt = -abs(amount)
        c.execute(
            "INSERT INTO transactions(user_id,type,amount,category,note,date,cleared,financeira) VALUES (?,?,?,?,?,?,?,?)",
            (str(user_id), "expense", float(amt), category, note, now_iso, 1, financeira)
        )
        conn.commit()
        alerts.append(f"📉 Pagamento de fatura registrado: R$ {abs(amt):.2f}")
        apply_payment_to_pending(user_id, abs(amt), financeira=financeira)
        alerts += check_limit_alerts_for_user(user_id)
        return alerts

    # Caso padrão (afeta saldo)
    amt = float(amount)
    if ttype == "expense":
        amt = -abs(amt)
    elif ttype == "income":
        amt = abs(amt)

    c.execute(
        "INSERT INTO transactions(user_id,type,amount,category,note,date,cleared,financeira) VALUES (?,?,?,?,?,?,?,?)",
        (str(user_id), ttype, amt, category, note, now_iso, 1, financeira)
    )
    conn.commit()

    if ttype == "expense":
        alerts += check_limit_alerts_for_user(user_id, specific_category=category)
    return alerts

def apply_payment_to_pending(user_id: str, payment_amount: float, financeira: Optional[str] = None):
    """
    Aplica pagamento a pendentes (cartão de crédito) FIFO.
    Se 'financeira' for informada, aplica apenas às pendentes daquela financeira.
    """
    c = conn.cursor()
    remaining = payment_amount
    if financeira:
        c.execute("""SELECT id, ABS(amount) as val FROM transactions
                     WHERE user_id=? AND cleared=0 AND category=? AND LOWER(COALESCE(financeira,''))=? ORDER BY date ASC""",
                  (str(user_id), "cartão de crédito", financeira.lower()))
    else:
        c.execute("""SELECT id, ABS(amount) as val FROM transactions
                     WHERE user_id=? AND cleared=0 AND category=? ORDER BY date ASC""", (str(user_id), "cartão de crédito"))
    rows = c.fetchall()
    for row in rows:
        if remaining <= 0:
            break
        tr_id, tr_val = row[0], row[1]
        if remaining >= tr_val:
            c.execute("UPDATE transactions SET cleared=1 WHERE id=?", (tr_id,))
            remaining -= tr_val
        else:
            # pagamento parcial: não faz split por enquanto
            logger.info(f"Pagamento parcial: R$ {remaining:.2f} insuficiente para quitar transação id {tr_id} (R$ {tr_val:.2f}).")
            remaining = 0
            break
    conn.commit()
    logger.info("apply_payment_to_pending: restante após aplicar pagamento: R$ %.2f" % remaining)

def get_balance(user_id: str) -> float:
    c = conn.cursor()
    c.execute("SELECT COALESCE(SUM(amount),0) FROM transactions WHERE user_id=? AND cleared=1", (str(user_id),))
    r = c.fetchone()[0]
    return float(r or 0.0)

def get_total_expense(user_id: str, since: Optional[str] = None, category: Optional[str] = None, include_pending: bool = False) -> float:
    c = conn.cursor()
    query = "SELECT SUM(amount) FROM transactions WHERE user_id=? AND amount<0"
    params = [str(user_id)]
    if not include_pending:
        query += " AND cleared=1"
    if since:
        query += " AND date>=?"
        params.append(since)
    if category:
        query += " AND category=?"
        params.append(category)
    c.execute(query, tuple(params))
    r = c.fetchone()[0]
    return abs(r or 0.0)

def get_total_income(user_id: str, since: Optional[str] = None) -> float:
    c = conn.cursor()
    query = "SELECT SUM(amount) FROM transactions WHERE user_id=? AND amount>0"
    params = [str(user_id)]
    if since:
        query += " AND date>=?"
        params.append(since)
    c.execute(query, tuple(params))
    r = c.fetchone()[0]
    return float(r or 0.0)

def get_transactions(user_id: str, since: Optional[str] = None, include_pending: bool = True):
    """
    Retorna linhas com (date, amount, category, note, cleared, financeira)
    Compatível com versões antigas (se 'financeira' não existir no schema, PRAGMA tratou disso).
    """
    c = conn.cursor()
    query = "SELECT date,amount,category,note,cleared,financeira FROM transactions WHERE user_id=?"
    params = [str(user_id)]
    if since:
        query += " AND date>=?"
        params.append(since)
    if not include_pending:
        query += " AND cleared=1"
    query += " ORDER BY date DESC"
    c.execute(query, tuple(params))
    return c.fetchall()

# ===== FUNÇÕES DE RESUMO POR FINANCEIRA =====
def get_card_totals_by_financeira(user_id: str, since: Optional[str] = None):
    """
    Retorna dict {financeira: {"total": X, "pending": Y}} para compras em cartão no período.
    'financeira' é lowercase no DB; aqui formatamos com capitalização simples.
    """
    c = conn.cursor()
    params = [str(user_id)]
    where_since = ""
    if since:
        where_since = " AND date>=?"
        params.append(since)

    # total por financeira (inclui pendentes e cleared)
    q_total = f"""
        SELECT LOWER(COALESCE(financeira,'sem')) as fin, SUM(ABS(amount)) 
        FROM transactions
        WHERE user_id=? AND category='cartão de crédito' {where_since}
        GROUP BY fin
    """
    c.execute(q_total, tuple(params))
    totals = {row[0]: (row[1] or 0.0) for row in c.fetchall()}

    # pendentes por financeira
    q_pending = f"""
        SELECT LOWER(COALESCE(financeira,'sem')) as fin, SUM(ABS(amount))
        FROM transactions
        WHERE user_id=? AND category='cartão de crédito' AND cleared=0 {where_since}
        GROUP BY fin
    """
    c.execute(q_pending, tuple(params))
    pendings = {row[0]: (row[1] or 0.0) for row in c.fetchall()}

    # combinar
    result = {}
    keys = set(list(totals.keys()) + list(pendings.keys()))
    for k in keys:
        pretty = "Sem financeira" if k == "sem" else " ".join([w.capitalize() for w in k.split()])
        result[pretty] = {
            "total": float(totals.get(k, 0.0)),
            "pending": float(pendings.get(k, 0.0))
        }
    return result

# ===== CSV: gerador seguro (não fecha BytesIO prematuramente) =====
def generate_csv_bytes(user_id: str, since: Optional[str] = None, include_pending: bool = True, monthly: bool = False):
    """
    Retorna (bio, filename) com bio sendo um BytesIO aberto e pronto para enviar.
    O chamador deve:
      bio.seek(0)
      await send_document(... document=InputFile(bio, filename=...))
      bio.close()
    """
    rows = get_transactions(user_id, since, include_pending)
    if not rows:
        return None
    bio = io.BytesIO()
    # Criar TextIOWrapper e manter referência para evitar fechamento inesperado
    text_wrapper = io.TextIOWrapper(bio, encoding='utf-8-sig', newline='', write_through=True)
    writer = csv.writer(text_wrapper, quoting=csv.QUOTE_MINIMAL)
    writer.writerow(["date", "amount", "category", "note", "cleared", "financeira"])
    for r in rows:
        # garantir que sempre haja 6 colunas (compat com retornos antigos)
        row_list = list(r)
        while len(row_list) < 6:
            row_list.append("")
        writer.writerow(row_list)
    # flush do wrapper para garantir que bytes estejam no buffer
    text_wrapper.flush()
    # Não fechar text_wrapper; fecharemos bio pelo chamador após envio
    bio.seek(0)
    filename = "transacoes_mes.csv" if monthly else "transacoes.csv"
    return bio, filename

# ===== LIMITES =====
def set_limit(user_id: str, category: str, limit_value: float):
    c = conn.cursor()
    c.execute("""INSERT INTO limits(user_id, category, limit_value)
                 VALUES (?, ?, ?)
                 ON CONFLICT(user_id, category) DO UPDATE SET limit_value=excluded.limit_value
              """, (str(user_id), category, limit_value))
    conn.commit()

def get_limit(user_id: str, category: str) -> Optional[float]:
    c = conn.cursor()
    c.execute("SELECT limit_value FROM limits WHERE user_id=? AND category=?", (str(user_id), category))
    r = c.fetchone()
    return float(r[0]) if r else None

def check_limit_for_category(user_id: str, category: str) -> Optional[str]:
    limit = get_limit(user_id, category)
    if limit is None:
        return None
    now = datetime.now(timezone.utc)
    start_month = datetime(now.year, now.month, 1, tzinfo=timezone.utc).isoformat()
    total = get_total_expense(user_id, since=start_month, category=category)
    pct = (total / limit) * 100 if limit > 0 else 0
    if pct >= 100:
        return f"⚠️ Você ultrapassou o limite para *{category}*: R$ {total:.2f} / R$ {limit:.2f} (100%+)."
    if pct >= 80:
        return f"🔔 Você atingiu {int(pct)}% do limite para *{category}*: R$ {total:.2f} / R$ {limit:.2f}."
    return None

def check_limit_alerts_for_user(user_id: str, specific_category: Optional[str] = None) -> List[str]:
    c = conn.cursor()
    alerts: List[str] = []
    if specific_category:
        msg = check_limit_for_category(user_id, specific_category)
        if msg:
            alerts.append(msg)
        return alerts
    c.execute("SELECT category FROM limits WHERE user_id=?", (str(user_id),))
    rows = c.fetchall()
    for (cat,) in rows:
        msg = check_limit_for_category(user_id, cat)
        if msg:
            alerts.append(msg)
    return alerts

# ===== UTILITÁRIOS (parsing número) =====
def normalize_number_token(token: str) -> str:
    return re.sub(r"[^\d,.\-]", "", token)

def find_number_matches(text: str) -> List[Tuple[str, int, int]]:
    pattern = re.compile(r"(?:r\$|\$)?\s*-?\d{1,3}(?:[.,]\d{3})*(?:[.,]\d+)?|\b-?\d+[.,]?\d*\b", flags=re.IGNORECASE)
    matches = []
    for m in pattern.finditer(text):
        raw = m.group(0)
        raw_norm = normalize_number_token(raw)
        if raw_norm == "" or raw_norm in {"-", ".", ","}:
            continue
        matches.append((raw_norm, m.start(), m.end()))
    return matches

# ===== INTERPRETAÇÃO V2 =====
def interpret_text_v2(text: str) -> List[Tuple[float, str, str, str, Optional[str]]]:
    """
    Interpreta texto livre e extrai transações.
    Retorna lista de (amount, type, category, note, financeira_or_none).
    """
    text_clean = text.lower()
    number_matches = find_number_matches(text_clean)
    if not number_matches:
        return []

    expense_words = ["gastei", "paguei", "pago", "comprei", "gasto", "gastos"]
    income_words = ["recebi", "ganhei", "salário", "salario", "bonus", "bônus", "entrada", "ganho", "depósito", "deposito"]
    results: List[Tuple[float, str, str, str, Optional[str]]] = []

    for raw_num, start_idx, end_idx in number_matches:
        try:
            num = raw_num
            if num.count(",") and num.count("."):
                if num.rfind(",") > num.rfind("."):
                    num = num.replace(".", "").replace(",", ".")
                else:
                    num = num.replace(",", "")
            else:
                num = num.replace(",", ".")
            amount = float(num)
        except Exception:
            continue

        ctx_start = max(0, start_idx - 80)
        ctx_end = min(len(text_clean), end_idx + 80)
        window_text = text_clean[ctx_start:ctx_end]

        if any(w in window_text for w in expense_words):
            ttype = "expense"
            amount = -abs(amount)
        elif any(w in window_text for w in income_words):
            ttype = "income"
            amount = abs(amount)
        else:
            ttype = "income" if amount >= 0 else "expense"

        # DETECÇÃO APRIMORADA DE CARTÃO E FINANCEIRA
        is_credit_purchase = bool(re.search(r"(no|com)\s+cart[aã]o", window_text) or re.search(r"cart[aã]o\s+de", window_text))
        is_credit_payment = bool(re.search(r"paguei.*cart[aã]o", window_text) or "fatura" in window_text or "paguei fatura" in window_text)

        detected_financeira = None
        for fin in FINANCEIRAS:
            pattern = r"\b" + re.escape(fin) + r"\b"
            if re.search(pattern, text_clean):
                detected_financeira = fin
                break

        if is_credit_payment:
            category = "pagamento de fatura"
            note = "pagamento de cartão de crédito"
            if detected_financeira:
                pretty = " ".join([w.capitalize() for w in detected_financeira.split()])
                note = f"pagamento de cartão de crédito ({pretty})"
            ttype = "expense"
            amount = -abs(amount)
            results.append((amount, ttype, category, note, detected_financeira))
            continue

        if is_credit_purchase:
            category = "cartão de crédito"
            if detected_financeira:
                pretty = " ".join([w.capitalize() for w in detected_financeira.split()])
                note = f"compra no cartão ({pretty})"
            else:
                note = "compra no cartão"
            results.append((-abs(amount), "expense", category, note, detected_financeira))
            continue

        category = None
        pool = CATEGORIES_EXPENSE.items() if ttype == "expense" else CATEGORIES_INCOME.items()
        for cat, keywords in pool:
            if any(kw in window_text for kw in keywords):
                category = cat
                break

        if not category:
            left_portion = text_clean[:start_idx]
            right_portion = text_clean[end_idx:]
            left_words = re.findall(r"\w+", left_portion)
            right_words = re.findall(r"\w+", right_portion)
            nearest_words = []
            if left_words:
                nearest_words.extend(left_words[-3:][::-1])
            if right_words:
                nearest_words.extend(right_words[:3])
            for w in nearest_words:
                if w in STOPWORDS or re.match(r"-?\d+[.,]?\d*", w):
                    continue
                learned = get_learned_category(w)
                if learned:
                    category = learned
                    break

        if not category:
            category = "sugerir"

        note = text_clean.strip()
        results.append((amount, ttype, category, note, detected_financeira))

    return results

# ===== APRENDIZADO =====
def learn_category(word: str, category: str):
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO categories_learned(word, category) VALUES (?, ?)", (word.lower(), category))
    conn.commit()

def get_learned_category(word: str):
    c = conn.cursor()
    c.execute("SELECT category FROM categories_learned WHERE word=?", (word.lower(),))
    r = c.fetchone()
    return r[0] if r else None

# ===== INTERFACE / TECLADO =====
def get_main_keyboard():
    keyboard = [
        [InlineKeyboardButton("💸 Adicionar despesa", callback_data="add_expense"),
         InlineKeyboardButton("💰 Adicionar receita", callback_data="add_income")],
        [InlineKeyboardButton("🧾 Exportar CSV", callback_data="export_csv"),
         InlineKeyboardButton("📊 Relatório mensal", callback_data="monthly_report")],
        [InlineKeyboardButton("📅 Filtrar período", callback_data="filter_period"),
         InlineKeyboardButton("⚙️ Limites (/limite)", callback_data="set_limit_menu")],
        [InlineKeyboardButton("💵 Saldo atual", callback_data="show_balance"),
         InlineKeyboardButton("🗑️ Resetar conta", callback_data="reset_confirm")]
    ]
    return InlineKeyboardMarkup(keyboard)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Olá! Eu sou seu assistente financeiro.\n\n"
        "Envie mensagens como:\n"
        "➡️ 'Gastei 50 no mercado'\n"
        "➡️ 'Gastei 20 no mercado com cartão de crédito Nubank'\n"
        "➡️ 'Paguei 1000 de cartão'\n"
        "➡️ 'Recebi 2000 salário'\n\n"
        "Use /limite <categoria> <valor> para definir limites (ex: /limite alimentação 1000)\n"
        "Toque nos botões para relatórios e exportar CSV 📁",
        reply_markup=get_main_keyboard()
    )

async def cmd_set_limit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    args = context.args
    if not args or len(args) < 2:
        await update.message.reply_text("Uso: /limite <categoria> <valor>\nEx: /limite alimentação 1000", reply_markup=get_main_keyboard())
        return
    category = args[0].lower()
    try:
        value = float(args[1].replace(",", "."))
    except Exception:
        await update.message.reply_text("Valor inválido. Use números, ex: 1000 ou 1000.50", reply_markup=get_main_keyboard())
        return
    set_limit(user_id, category, value)
    await update.message.reply_text(f"✅ Limite definido: {category} = R$ {value:.2f} (mensal)", reply_markup=get_main_keyboard())

async def cmd_ajustar_db(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        ensure_cleared_column()
        ensure_financeira_column()
        await update.message.reply_text("✅ Banco verificado/ajustado: colunas 'cleared' e 'financeira' presentes.", reply_markup=get_main_keyboard())
    except Exception as e:
        logger.exception("Erro ao ajustar DB via /ajustar_db")
        await update.message.reply_text(f"❌ Erro ao ajustar DB: {e}", reply_markup=get_main_keyboard())

async def cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    bal = get_balance(user_id)
    await update.message.reply_text(f"💰 Saldo atual: R$ {bal:.2f}", reply_markup=get_main_keyboard())

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Comandos:\n"
        "/start - mostrar menu\n"
        "/limite <categoria> <valor> - definir limite mensal\n"
        "/saldo - ver saldo atual\n"
        "/ajustar_db - corrigir schema do DB\n"
        "Envie: 'Gastei 50 no mercado', 'Gastei 20 no cartão Nubank', 'Paguei 1000 de cartão', 'Recebi 2000 salário'",
        reply_markup=get_main_keyboard()
    )

# ===== HANDLER DE MENSAGENS =====
async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    user_id = update.effective_user.id
    text_lower = text.lower()

    if any(g in text_lower for g in ["oi", "olá", "ola", "bom dia", "boa tarde", "boa noite"]):
        await update.message.reply_text("Olá! 😊 Use o menu abaixo para começar.", reply_markup=get_main_keyboard())
        return

    transactions = interpret_text_v2(text)
    if not transactions:
        await update.message.reply_text(
            "🤔 Não entendi transações. Tente: 'Gastei 50 no mercado' ou 'Recebi 500 salário'.",
            reply_markup=get_main_keyboard()
        )
        return

    inserted = 0
    messages_to_send: List[str] = []
    for amount, ttype, category, note, financeira in transactions:
        # normalize financeira to lower for DB storage
        fin_norm = financeira.lower() if financeira else None
        alerts = add_transaction(user_id, amount, category, note, ttype, fin_norm)
        messages_to_send += alerts
        inserted += 1
        # aprendizado automático
        for word in re.findall(r"\w+", note):
            if word not in STOPWORDS and not re.match(r"-?\d+[.,]?\d*", word):
                learn_category(word, category)

    bal = get_balance(user_id)
    base_reply = f"✅ {inserted} transação(ões) processadas.\n💰 Saldo atual: R$ {bal:.2f}"
    if messages_to_send:
        full = base_reply + "\n\n" + "\n".join(messages_to_send)
    else:
        full = base_reply
    await update.message.reply_text(full, reply_markup=get_main_keyboard())

async def safe_edit_or_reply(query: telegram.CallbackQuery, text: str, reply_markup=None, parse_mode=None):
    try:
        original_text = None
        if query.message and query.message.text:
            original_text = query.message.text
        if original_text and original_text != text:
            await query.edit_message_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        else:
            await query.message.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except telegram.error.BadRequest:
        try:
            await query.message.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        except Exception:
            logger.exception("Erro ao enviar mensagem de fallback.")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data

    # Reset confirm
    if data == "reset_confirm":
        keyboard = [
            [InlineKeyboardButton("✅ Confirmar reset", callback_data="reset_account")],
            [InlineKeyboardButton("❌ Cancelar", callback_data="cancel_reset")]
        ]
        await query.message.reply_text(
            "⚠️ Tem certeza de que deseja apagar TODAS as suas transações? Esta ação é irreversível.",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    if data == "cancel_reset":
        await query.message.reply_text("Ufa 😅 Nada foi apagado!", reply_markup=get_main_keyboard())
        return

    if data == "reset_account":
        c = conn.cursor()
        c.execute("DELETE FROM transactions WHERE user_id=?", (str(user_id),))
        c.execute("DELETE FROM limits WHERE user_id=?", (str(user_id),))
        conn.commit()
        await query.message.reply_text("✅ Todos os dados foram apagados. Conta zerada!", reply_markup=get_main_keyboard())
        return

    if data == "show_balance":
        bal = get_balance(user_id)
        await query.message.reply_text(f"💰 Seu saldo atual é: R$ {bal:.2f}", reply_markup=get_main_keyboard())
        return

    if data == "monthly_report":
        now = datetime.now(timezone.utc)
        start_month = datetime(now.year, now.month, 1, tzinfo=timezone.utc).isoformat()
        total_income = get_total_income(user_id, start_month)
        total_expense = get_total_expense(user_id, start_month)
        total_card_pending = get_total_expense(user_id, since=start_month, category="cartão de crédito", include_pending=True)
        bal = get_balance(user_id)

        # Totais por financeira
        card_by_fin = get_card_totals_by_financeira(user_id, since=start_month)

        # monta texto do relatório
        lines = [
            "📅 *Relatório do mês atual*",
            "",
            f"Receitas: R$ {total_income:.2f}",
            f"Despesas (confirmadas): R$ {total_expense:.2f}",
            f"Compras no cartão (pendentes total): R$ {total_card_pending:.2f}",
            "",
            "*Gastos por cartão / financeira:*"
        ]
        if card_by_fin:
            for fin, vals in sorted(card_by_fin.items()):
                lines.append(f"💳 {fin}: R$ {vals['total']:.2f} (pendentes: R$ {vals['pending']:.2f})")
        else:
            lines.append("Nenhuma compra no cartão registrada este mês.")

        lines.append("")
        lines.append(f"Saldo atual: R$ {bal:.2f}")

        reply_text = "\n".join(lines)
        await query.message.reply_text(reply_text, parse_mode="Markdown", reply_markup=get_main_keyboard())

        # enviar CSV do mês atual (se houver)
        transactions = get_transactions(user_id, since=start_month, include_pending=True)
        if transactions:
            csv_bytes = generate_csv_bytes(user_id, since=start_month, include_pending=True, monthly=True)
            if csv_bytes:
                bio, filename = csv_bytes
                try:
                    bio.seek(0)
                    await query.message.reply_document(document=InputFile(bio, filename=filename), reply_markup=get_main_keyboard())
                finally:
                    try:
                        bio.close()
                    except Exception:
                        pass
        return

    if data == "export_csv":
        keyboard = [
            [InlineKeyboardButton("Últimos 7 dias", callback_data="export_7d")],
            [InlineKeyboardButton("Mês atual", callback_data="export_month")],
            [InlineKeyboardButton("Todo histórico", callback_data="export_all")],
            [InlineKeyboardButton("Voltar", callback_data="back_main")]
        ]
        await query.message.reply_text("Escolha o período para exportar CSV:", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    if data.startswith("export_"):
        now = datetime.now(timezone.utc)
        if data == "export_7d":
            since = (now - timedelta(days=7)).isoformat()
            monthly_flag = False
        elif data == "export_month":
            since = datetime(now.year, now.month, 1, tzinfo=timezone.utc).isoformat()
            monthly_flag = True
        else:
            since = None
            monthly_flag = False
        csv_bytes = generate_csv_bytes(user_id, since=since, include_pending=True, monthly=monthly_flag)
        if not csv_bytes:
            await query.message.reply_text("Nenhuma transação para exportar nesse período.", reply_markup=get_main_keyboard())
            return
        bio, filename = csv_bytes
        try:
            bio.seek(0)
            await query.message.reply_document(document=InputFile(bio, filename=filename), reply_markup=get_main_keyboard())
        finally:
            try:
                bio.close()
            except Exception:
                pass
        return

    if data == "filter_period":
        keyboard = [
            [InlineKeyboardButton("Últimos 7 dias", callback_data="filter_7d")],
            [InlineKeyboardButton("Mês atual", callback_data="filter_month")],
            [InlineKeyboardButton("Todo histórico", callback_data="filter_all")],
            [InlineKeyboardButton("Voltar", callback_data="back_main")]
        ]
        await query.message.reply_text("Escolha o período para visualizar transações:", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    if data.startswith("filter_"):
        now = datetime.now(timezone.utc)
        if data == "filter_7d":
            since = (now - timedelta(days=7)).isoformat()
        elif data == "filter_month":
            since = datetime(now.year, now.month, 1, tzinfo=timezone.utc).isoformat()
        else:
            since = None
        txs = get_transactions(user_id, since=since, include_pending=True)
        if not txs:
            await query.message.reply_text("Nenhuma transação encontrada nesse período.", reply_markup=get_main_keyboard())
            return
        text_lines = []
        for date, amount, category, note, cleared, financeira in txs[:200]:
            status = "✅" if cleared == 1 else "⏳ (pendente cartão)"
            fin_text = f" — {financeira.capitalize()}" if financeira else ""
            text_lines.append(f"{date[:19]} — R$ {amount:.2f} — {category}{fin_text} — {status}\n    {note}")
        text = "📋 Transações:\n\n" + "\n\n".join(text_lines)
        await query.message.reply_text(text, reply_markup=get_main_keyboard())
        return

    if data == "set_limit_menu":
        await query.message.reply_text("Use o comando /limite <categoria> <valor> para definir limites mensais. Ex: /limite alimentação 1000", reply_markup=get_main_keyboard())
        return

    if data == "back_main":
        await query.message.reply_text("Voltando ao menu principal.", reply_markup=get_main_keyboard())
        return

    await query.message.reply_text("Opção não reconhecida.", reply_markup=get_main_keyboard())

# ===== RODA O BOT (local polling) =====
def main():
    init_db()
    if TELEGRAM_TOKEN is None:
        logger.warning("TELEGRAM_TOKEN não definido — rodando localmente exigirá definir BOT_TOKEN no ambiente.")
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("limite", cmd_set_limit))
    app.add_handler(CommandHandler("saldo", cmd_balance))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("ajustar_db", cmd_ajustar_db))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message_handler))
    app.add_handler(CallbackQueryHandler(button_handler))
    print("🤖 Bot rodando em polling (apenas para desenvolvimento)...")
    app.run_polling()

if __name__ == "__main__":
    main()
