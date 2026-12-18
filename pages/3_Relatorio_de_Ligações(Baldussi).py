import io
from datetime import datetime, timedelta

import pandas as pd
import requests
import streamlit as st

from agentes import carregar_ramais
from baldussi_api import (
    FUSO_BR, MAX_DIAS, BASE_URL_PADRAO, buscar_historico, normalizar_chamadas,
)
from utils import check_password, hoje_br, get_admins_map

st.set_page_config(page_title="Relatório de Telefonia", page_icon="📞", layout="wide")

if not check_password():
    st.stop()

st.title("📞 Relatório de Telefonia da Equipe")
st.markdown("Acompanhe o volume de ligações recebidas, discadas e tempo de conversação (Baldussi).")


def formatar_segundos(segundos):
    if pd.isna(segundos) or segundos == 0:
        return "00:00"

    segundos = int(segundos)
    m, s = divmod(segundos, 60)
    h, m = divmod(m, 60)

    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


@st.cache_data(ttl=300, show_spinner=False)
def buscar_ligacoes_baldussi(data_inicio, data_fim, usuario, token, base_url):
    """Busca todas as páginas do período. Lança exceção em caso de erro,
    para que um resultado incompleto nunca fique em cache."""
    return buscar_historico(data_inicio, data_fim, usuario, token, base_url)


def agregar_por_agente(linhas, ids_equipe, linhas_selecionadas, min_segundos, nome_do_ramal):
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
        for adm_id in ids_equipe
    }

    for lig in linhas:
        if lig["linha"] not in linhas_selecionadas:
            continue
        stats = stats_por_id.get(lig["agente_id"])
        if stats is None:
            continue

        base = {
            "Data_Timestamp": lig["ts"],
            "Linha": lig["linha"],
            "Telefone": lig["telefone"],
            "Direção": lig["direcao"],
            "Duração (conversa)": formatar_segundos(lig["conversa_s"]),
            "Link": lig["link"],
        }
        papel = lig["papel"]

        if papel == "transferiu":
            destino = nome_do_ramal(lig.get("destino_ramal"))
            stats["transferidas"] += 1
            stats["destinos"].append(destino)
            stats["detalhes"].append({**base, "Ação": "🔄 Transferiu", "Destino": destino})
            continue

        if papel == "recebeu_transf":
            stats["detalhes"].append({**base, "Ação": "📲 Recebeu transferência", "Destino": "-"})
            continue

        efetiva = lig["atendida"] and lig["conversa_s"] >= min_segundos
        curta = lig["atendida"] and not efetiva

        if papel in ("recebeu", "perdida"):
            if efetiva:
                stats["inbound"] += 1
                acao_str = "📥 Recebeu"
            elif curta:
                stats["curtas"] += 1
                acao_str = f"⚡ Recebida (Curta < {min_segundos}s)"
            else:
                stats["inbound_perdidas"] += 1
                acao_str = "📵 Recebida (Não Atendida)"
        else:  # discou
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
            stats["duracao_total"] += lig["conversa_s"]
        stats["detalhes"].append({**base, "Ação": acao_str, "Destino": "-"})

    return stats_por_id


def formatar_data(ts):
    if ts and ts > 0:
        return datetime.fromtimestamp(ts, tz=FUSO_BR).strftime("%d/%m/%Y %H:%M:%S")
    return "Desconhecido"


def limpar_emoji(texto):
    for emoji in ("📥 ", "📤 ", "🔄 ", "📵 ", "⚡ ", "📲 "):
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
    faltando = [s for s in ("BALDUSSI_USUARIO", "BALDUSSI_TOKEN", "AGENTES_PLANILHA_URL") if s not in st.secrets]
    if faltando:
        st.error("Configure nos secrets: " + ", ".join(faltando))
        st.stop()
    if data_fim < data_inicio:
        st.error("A data final não pode ser antes da data de início.")
        st.stop()
    if (data_fim - data_inicio).days > MAX_DIAS:
        st.error(f"A Baldussi só aceita períodos de até {MAX_DIAS} dias. Escolha um período menor.")
        st.stop()

    with st.spinner("Buscando histórico na Baldussi..."):
        try:
            ramal_para_id = carregar_ramais(st.secrets["AGENTES_PLANILHA_URL"])
        except Exception as e:
            st.error(f"Não foi possível ler a planilha de agentes: {e}")
            st.stop()
        try:
            chamadas = buscar_ligacoes_baldussi(
                data_inicio, data_fim,
                st.secrets["BALDUSSI_USUARIO"], st.secrets["BALDUSSI_TOKEN"],
                str(st.secrets.get("BALDUSSI_BASE_URL", BASE_URL_PADRAO)),
            )
        except requests.HTTPError as e:
            st.error(f"A Baldussi respondeu com erro ({e.response.status_code}). O relatório não foi gerado para não mostrar dados incompletos.")
            st.stop()
        except Exception as e:
            st.error(f"Não foi possível buscar as ligações da Baldussi: {e}")
            st.stop()

        st.session_state["dados_relatorio"] = {
            "linhas": normalizar_chamadas(chamadas, ramal_para_id),
            "ramal_para_id": ramal_para_id,
            "total_chamadas": len(chamadas),
            "admins": get_admins_map(),
            "data_inicio": data_inicio,
            "data_fim": data_fim,
        }

if st.session_state["dados_relatorio"] is not None:

    dados = st.session_state["dados_relatorio"]
    linhas = dados["linhas"]
    ramal_para_id = dados["ramal_para_id"]
    admins = dados["admins"]
    data_inicio_mem = dados["data_inicio"]
    data_fim_mem = dados["data_fim"]

    ids_equipe = list(dict.fromkeys(ramal_para_id.values()))
    id_do_ramal = ramal_para_id

    def nome_do_ramal(ramal):
        """Nome de quem tem esse ramal; se não for da equipe, mostra o próprio ramal."""
        if not ramal:
            return "Número externo"
        adm_id = id_do_ramal.get(ramal.lower())
        return admins.get(adm_id, ramal) if adm_id else ramal

    st.caption(f"{dados['total_chamadas']} chamadas da empresa no período (a tabela mostra só as da equipe).")

    # Filtro de linha: só linhas em que algum agente da equipe teve ligação
    linhas_disponiveis = sorted({l["linha"] for l in linhas})
    f1, f2 = st.columns([3, 1])
    with f1:
        linhas_selecionadas = st.multiselect(
            "Linhas da Baldussi",
            options=linhas_disponiveis,
            default=linhas_disponiveis,
            help="Número que recebeu a ligação (DID ou WhatsApp) ou a saída usada. "
                 "Para comparar com um export da Baldussi filtrado por número, deixe marcado só o mesmo.",
        )
    with f2:
        min_segundos = st.number_input(
            "Conversa mínima (segundos)",
            min_value=0, max_value=120, value=10, step=1,
            help="Ligações atendidas com menos tempo de conversa que isso (caixa postal, "
                 "mensagem da operadora, desligou na hora) contam como Curtas, não como atendidas.",
        )

    stats_ligacoes = agregar_por_agente(
        linhas, ids_equipe, set(linhas_selecionadas), int(min_segundos), nome_do_ramal
    )

    tabela_dados = []
    lista_detalhes_export = []

    geral_inbound = 0
    geral_inbound_perdidas = 0
    geral_outbound_atendidas = 0
    geral_transferidas = 0
    geral_duracao = 0

    for adm_id, stats in stats_ligacoes.items():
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
        st.dataframe(df_geral, width="stretch", hide_index=True)

        st.markdown("---")
        st.subheader("🔎 Detalhamento de Ligações por Agente")

        for adm_id, stats in stats_ligacoes.items():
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
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "Link": st.column_config.LinkColumn("Gravação", display_text="Ouvir Ligação")
                    },
                )

    else:
        st.warning("Nenhuma ligação encontrada para o time neste período (ou nas linhas selecionadas).")
