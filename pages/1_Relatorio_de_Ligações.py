import streamlit as st
import pandas as pd
import requests
import time
from requests.auth import HTTPBasicAuth
from datetime import datetime, timezone, timedelta
import io
from utils import check_password, periodo_em_timestamps, hoje_br, get_agentes_telefonia, get_admins_map

st.set_page_config(page_title="Relatório de Telefonia", page_icon="📞", layout="wide")

if not check_password():
    st.stop()

st.title("📞 Relatório de Telefonia da Equipe")
st.markdown("Acompanhe o volume de ligações recebidas, ativas e tempo de conversação.")

FUSO_BR = timezone(timedelta(hours=-3))
URL_CALLS = "https://api.aircall.io/v1/calls"
MAX_TENTATIVAS_429 = 5

# Lista única da equipe (utils.py ou Secrets)
AGENTS_MAP = get_agentes_telefonia()


def formatar_segundos(segundos):
    if pd.isna(segundos) or segundos == 0:
        return "00:00"

    segundos = int(segundos)
    m, s = divmod(segundos, 60)
    h, m = divmod(m, 60)

    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _email(obj):
    """Devolve o e-mail em minúsculas, mesmo quando o objeto ou o campo vêm como None."""
    return ((obj or {}).get("email") or "").lower()


def _foi_atendida(call):
    return call.get("answered_at") is not None and not call.get("missed_call_reason")


def _normalizar(call):
    """Extrai só o que o relatório usa de cada ligação da API."""
    transferred_to = call.get("transferred_to") or {}
    destino = "Desconhecido"
    if transferred_to:
        if transferred_to.get("name"):
            destino = transferred_to["name"]
        elif transferred_to.get("email"):
            destino = transferred_to["email"].split("@")[0]
        elif transferred_to.get("number"):
            destino = transferred_to["number"]

    atendida = _foi_atendida(call)

    # Tempo em conversa: do atendimento até o fim (sem espera, URA e toque)
    if atendida and call.get("ended_at"):
        duracao_conversa = max(call["ended_at"] - call["answered_at"], 0)
    else:
        duracao_conversa = 0

    return {
        "id": call["id"],
        "started_at": call.get("started_at") or 0,
        "direcao": call.get("direction", "inbound"),
        "atendida": atendida,
        "motivo_perda": call.get("missed_call_reason") or "",
        "duracao_conversa": duracao_conversa,
        "duracao_total": call.get("duration") or 0,
        "telefone": call.get("raw_digits") or "Desconhecido",
        "linha": (call.get("number") or {}).get("name") or "Sem linha",
        "user_email": _email(call.get("user")),
        "transf_by_email": _email(call.get("transferred_by")),
        "destino": destino,
        "link": f"https://assets.aircall.io/calls/{call['id']}/recording",
    }


@st.cache_data(ttl=300, show_spinner=False)
def buscar_ligacoes_aircall(ts_inicio, ts_fim, aircall_id, aircall_token):
    """Busca todas as páginas do período. Lança exceção em caso de erro,
    para que um resultado incompleto nunca fique em cache."""
    auth = HTTPBasicAuth(aircall_id, aircall_token)
    params = {"from": ts_inicio, "to": ts_fim, "order": "desc", "per_page": 50}

    ligacoes = []
    page = 1
    tentativas_429 = 0

    while True:
        params["page"] = page
        response = requests.get(URL_CALLS, auth=auth, params=params, timeout=30)

        if response.status_code == 429:
            tentativas_429 += 1
            if tentativas_429 > MAX_TENTATIVAS_429:
                raise RuntimeError("Limite de requisições da Aircall atingido várias vezes seguidas. Tente de novo em 1 minuto.")
            espera = int(response.headers.get("Retry-After", 10))
            time.sleep(min(max(espera, 1), 60))
            continue

        response.raise_for_status()
        tentativas_429 = 0

        data = response.json()
        for call in data.get("calls", []):
            if call.get("status") == "done":
                ligacoes.append(_normalizar(call))

        if data.get("meta", {}).get("next_page_link"):
            page += 1
        else:
            break

    return ligacoes


def agregar_por_agente(ligacoes, linhas_selecionadas, min_segundos):
    """min_segundos: tempo mínimo de conversa para a ligação contar como atendida.
    Abaixo disso (caixa postal, mensagem da operadora, desligou na hora) vira "Curta"."""
    stats_por_id = {
        adm_id: {
            "inbound": 0,
            "inbound_perdidas": 0,
            "curtas": 0,
            "outbound": 0,
            "outbound_atendidas": 0,
            "transferidas": 0,
            "duracao_total": 0,
            "destinos": [],
            "detalhes": [],
        }
        for adm_id in AGENTS_MAP.values()
    }

    for lig in ligacoes:
        if lig["linha"] not in linhas_selecionadas:
            continue

        dir_str = "Entrada (In)" if lig["direcao"] == "inbound" else "Saída (Out)"
        base = {
            "Data_Timestamp": lig["started_at"],
            "Linha": lig["linha"],
            "Telefone": lig["telefone"],
            "Direção": dir_str,
            "Duração (conversa)": formatar_segundos(lig["duracao_conversa"]),
            "Link": lig["link"],
        }

        if lig["transf_by_email"] in AGENTS_MAP:
            adm_id = AGENTS_MAP[lig["transf_by_email"]]
            stats_por_id[adm_id]["transferidas"] += 1
            stats_por_id[adm_id]["destinos"].append(lig["destino"])
            stats_por_id[adm_id]["detalhes"].append({**base, "Ação": "🔄 Transferiu", "Destino": lig["destino"]})

        if lig["user_email"] in AGENTS_MAP:
            adm_id = AGENTS_MAP[lig["user_email"]]
            stats = stats_por_id[adm_id]

            efetiva = lig["atendida"] and lig["duracao_conversa"] >= min_segundos
            curta = lig["atendida"] and not efetiva

            if lig["direcao"] == "inbound":
                if efetiva:
                    stats["inbound"] += 1
                    acao_str = "📥 Recebeu"
                elif curta:
                    stats["curtas"] += 1
                    acao_str = f"⚡ Recebida (Curta < {min_segundos}s)"
                else:
                    stats["inbound_perdidas"] += 1
                    acao_str = "📵 Recebida (Não Atendida)"
            else:
                stats["outbound"] += 1
                if efetiva:
                    stats["outbound_atendidas"] += 1
                    acao_str = "📤 Ligou (Atendida)"
                elif curta:
                    stats["curtas"] += 1
                    acao_str = f"⚡ Ligou (Curta < {min_segundos}s)"
                else:
                    acao_str = "📤 Ligou (Não Atendida)"

            # Só soma tempo das ligações efetivas, para não distorcer o tempo médio
            if efetiva:
                stats["duracao_total"] += lig["duracao_conversa"]
            stats["detalhes"].append({**base, "Ação": acao_str, "Destino": "-"})

    return stats_por_id


def formatar_data(ts):
    if ts and ts > 0:
        return datetime.fromtimestamp(ts, tz=FUSO_BR).strftime("%d/%m/%Y %H:%M:%S")
    return "Desconhecido"


def limpar_emoji(texto):
    for emoji in ("📥 ", "📤 ", "🔄 ", "📵 ", "⚡ "):
        texto = texto.replace(emoji, "")
    return texto


if "dados_relatorio" not in st.session_state:
    st.session_state["dados_relatorio"] = None

col1, col2, col3 = st.columns([1, 1, 2])
with col1:
    data_inicio = st.date_input("Data de Início", hoje_br() - timedelta(days=7))
with col2:
    data_fim = st.date_input("Data Final", hoje_br())
with col3:
    st.write("")
    st.write("")
    gerar_relatorio = st.button("Gerar Relatório", type="primary")

st.markdown("---")

if gerar_relatorio:
    if "AIRCALL_ID" not in st.secrets or "AIRCALL_TOKEN" not in st.secrets:
        st.error("Credenciais do Aircall não configuradas nos secrets.")
        st.stop()

    ts_start, ts_end = periodo_em_timestamps(data_inicio, data_fim)

    with st.spinner("Buscando histórico, durações e analisando direções..."):
        try:
            ligacoes = buscar_ligacoes_aircall(
                ts_start, ts_end, st.secrets["AIRCALL_ID"], st.secrets["AIRCALL_TOKEN"]
            )
        except requests.HTTPError as e:
            st.error(f"A Aircall respondeu com erro ({e.response.status_code}). O relatório não foi gerado para não mostrar dados incompletos.")
            st.stop()
        except Exception as e:
            st.error(f"Não foi possível buscar as ligações da Aircall: {e}")
            st.stop()

        st.session_state["dados_relatorio"] = {
            "ligacoes": ligacoes,
            "admins": get_admins_map(),
            "data_inicio": data_inicio,
            "data_fim": data_fim,
        }

if st.session_state["dados_relatorio"] is not None:

    dados = st.session_state["dados_relatorio"]
    ligacoes = dados["ligacoes"]
    admins = dados["admins"]
    data_inicio_mem = dados["data_inicio"]
    data_fim_mem = dados["data_fim"]

    # Filtro de linha: só linhas em que algum agente da equipe teve ligação
    linhas_disponiveis = sorted({
        lig["linha"] for lig in ligacoes
        if lig["user_email"] in AGENTS_MAP or lig["transf_by_email"] in AGENTS_MAP
    })
    f1, f2 = st.columns([3, 1])
    with f1:
        linhas_selecionadas = st.multiselect(
            "Linhas da Aircall",
            options=linhas_disponiveis,
            default=linhas_disponiveis,
            help="Para comparar com um export da Aircall filtrado por linha, deixe marcada só a mesma linha.",
        )
    with f2:
        min_segundos = st.number_input(
            "Conversa mínima (segundos)",
            min_value=0, max_value=120, value=10, step=1,
            help="Ligações atendidas com menos tempo de conversa que isso (caixa postal, "
                 "mensagem da operadora, desligou na hora) contam como Curtas, não como atendidas.",
        )

    stats_aircall = agregar_por_agente(ligacoes, set(linhas_selecionadas), int(min_segundos))

    tabela_dados = []
    lista_detalhes_export = []

    geral_inbound = 0
    geral_inbound_perdidas = 0
    geral_outbound_atendidas = 0
    geral_transferidas = 0
    geral_duracao = 0

    for adm_id, stats in stats_aircall.items():
        # Quem não teve nenhuma ligação no período não aparece (evita linhas zeradas)
        if not stats["detalhes"]:
            continue
        nome = admins.get(adm_id, f"ID {adm_id}")

        destinos_formatados = "-"
        if stats["destinos"]:
            contagem_destinos = pd.Series(stats["destinos"]).value_counts()
            destinos_formatados = ", ".join(f"{dest} ({qtd}x)" for dest, qtd in contagem_destinos.items())

        inb = stats["inbound"]
        inb_perdidas = stats["inbound_perdidas"]
        outb_atendidas = stats["outbound_atendidas"]
        transf = stats["transferidas"]
        duracao_total_agente = stats["duracao_total"]

        total_atendidas = inb + outb_atendidas
        tempo_medio = duracao_total_agente / total_atendidas if total_atendidas > 0 else 0

        geral_inbound += inb
        geral_inbound_perdidas += inb_perdidas
        geral_outbound_atendidas += outb_atendidas
        geral_transferidas += transf
        geral_duracao += duracao_total_agente

        tabela_dados.append({
            "Agente": nome,
            "📥 Inbound": inb,
            "📵 Inbound Não Atendidas": inb_perdidas,
            "📤 Outbound (Atendidas)": outb_atendidas,
            f"⚡ Curtas (< {int(min_segundos)}s)": stats["curtas"],
            "🔄 Transferidas": transf,
            "⏱️ Tempo em Conversa": formatar_segundos(duracao_total_agente),
            "⏳ Tempo Médio": formatar_segundos(tempo_medio),
            "🎯 Transferiu para": destinos_formatados,
        })

        for d in stats["detalhes"]:
            lista_detalhes_export.append({
                "Agente": nome,
                "Data/Hora": formatar_data(d["Data_Timestamp"]),
                "Linha": d["Linha"],
                "Telefone": d["Telefone"],
                "Ação": limpar_emoji(d["Ação"]),
                "Direção": d["Direção"],
                "Duração (conversa)": d["Duração (conversa)"],
                "Destino": d["Destino"],
                "Link da Gravação": d["Link"],
                "_ts": d["Data_Timestamp"],  # só para ordenar; removido antes de exportar
            })

    if tabela_dados:
        df_geral = pd.DataFrame(tabela_dados)
        df_geral = df_geral.sort_values(by=["📤 Outbound (Atendidas)", "📥 Inbound"], ascending=[False, False])
        df_detalhes_geral = pd.DataFrame(lista_detalhes_export)

        if not df_detalhes_geral.empty:
            # Ordena pelo timestamp: "Data/Hora" é texto dd/mm/aaaa e ordenaria pelo dia
            df_detalhes_geral = df_detalhes_geral.sort_values(by="_ts", ascending=False).drop(columns=["_ts"])

        buffer = io.BytesIO()
        with pd.ExcelWriter(buffer, engine="xlsxwriter") as writer:
            df_geral.to_excel(writer, sheet_name="Resumo_Geral", index=False)
            if not df_detalhes_geral.empty:
                df_detalhes_geral.to_excel(writer, sheet_name="Detalhamento", index=False)

        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Inbound (Atendidas)", geral_inbound)
        c2.metric("Inbound (Não Atendidas)", geral_inbound_perdidas)
        c3.metric("Outbound (Atendidas)", geral_outbound_atendidas)
        c4.metric("Tempo Total em Conversa", formatar_segundos(geral_duracao))

        geral_total_ligacoes = geral_inbound + geral_outbound_atendidas
        geral_media = geral_duracao / geral_total_ligacoes if geral_total_ligacoes > 0 else 0
        c5.metric("Tempo Médio da Equipe", formatar_segundos(geral_media))

        st.download_button(
            label="📥 Baixar Relatório Completo em Excel",
            data=buffer.getvalue(),
            file_name=f"Relatorio_Telefonia_{data_inicio_mem.strftime('%d-%m')}_a_{data_fim_mem.strftime('%d-%m')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        st.markdown("### 👥 Produtividade por Agente")
        st.dataframe(df_geral, use_container_width=True, hide_index=True)

        st.markdown("---")
        st.subheader("🔎 Detalhamento de Ligações por Agente")

        for adm_id, stats in stats_aircall.items():
            if not stats["detalhes"]:
                continue
            nome = admins.get(adm_id, f"ID {adm_id}")

            with st.expander(f"👤 {nome}"):
                df_detalhes = pd.DataFrame(stats["detalhes"])
                df_detalhes = df_detalhes.sort_values(by="Data_Timestamp", ascending=False)
                df_detalhes["Data/Hora"] = df_detalhes["Data_Timestamp"].map(formatar_data)
                df_detalhes = df_detalhes[
                    ["Data/Hora", "Linha", "Telefone", "Ação", "Direção", "Duração (conversa)", "Destino", "Link"]
                ]

                st.dataframe(
                    df_detalhes,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Link": st.column_config.LinkColumn("Gravação", display_text="Ouvir Ligação")
                    },
                )

    else:
        st.warning("Nenhuma ligação encontrada para o time neste período (ou nas linhas selecionadas).")
