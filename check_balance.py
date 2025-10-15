import os
from supabase import create_client
from dotenv import load_dotenv

load_dotenv()

url = os.getenv("SUPABASE_URL")
key = os.getenv("SUPABASE_KEY")
supabase = create_client(url, key)

user_id = "5947254855"

# busca todas as transações desse usuário
data = supabase.table("transactions").select("*").eq("user_id", user_id).execute().data

entradas = sum(item["amount"] for item in data if item["type"] == "entrada")
saidas = sum(item["amount"] for item in data if item["type"] == "saida")

saldo = entradas - saidas

print(f"Entradas: R${entradas:,.2f}")
print(f"Saídas: R${saidas:,.2f}")
print(f"Saldo atual: R${saldo:,.2f}")
