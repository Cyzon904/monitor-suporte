"""Ramal da Baldussi de cada agente, lido de uma planilha (a mesma do Monitor Operacional).

Fonte: secret AGENTES_PLANILHA_URL (link CSV da aba publicada no Google Sheets).
Colunas: Email | Intercom_ID | Ramal | Ativo   (Ativo: "sim"/"não"; vazio conta como sim)
"""
import pandas as pd
import streamlit as st


@st.cache_data(ttl=300, show_spinner=False)
def carregar_ramais(url):
    """Retorna {ramal em minúsculas: id do Intercom}. Levanta exceção se a planilha não abrir."""
    df = pd.read_csv(url, dtype=str).fillna("")
    df = df.rename(columns=lambda c: str(c).strip().lower().replace(" ", "_"))
    for c in ("intercom_id", "ramal", "ativo"):
        if c not in df.columns:
            df[c] = ""
    df = df[(df["intercom_id"].str.strip() != "") & (df["ramal"].str.strip() != "")]
    df = df[~df["ativo"].str.strip().str.lower().isin(["não", "nao", "n", "false", "0"])]
    return {r.strip().lower(): i.strip() for r, i in zip(df["ramal"], df["intercom_id"])}
