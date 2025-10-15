from supabase import create_client
import os
from dotenv import load_dotenv

load_dotenv()

url = os.getenv("SUPABASE_URL")
key = os.getenv("SUPABASE_KEY")
supabase = create_client(url, key)

def obter_transacoes_usuario(user_id):
    try:
        response = supabase.table("transactions") \
            .select("*") \
            .eq("user_id", user_id) \
            .order("date", desc=True) \
            .execute()
        print("DATA:", response.data)
    except Exception as e:
        print("Erro ao obter transacoes:", e)

obter_transacoes_usuario("5947254855")  # <-- troque pelo seu chat_id real
