"""Histórico de chamadas da Baldussi para o Relatório de Ligações.

Segredos necessários (Settings > Secrets do app):
    BALDUSSI_USUARIO = "..."
    BALDUSSI_TOKEN   = "..."
    BALDUSSI_BASE_URL = "https://cloud3.baldussi.com.br/suite/api"   # opcional

A parte de leitura/cálculo (normalizar_chamadas) não usa o Streamlit, para poder ser testada sozinha.
"""
import re
from datetime import datetime, timezone, timedelta

import requests

FUSO_BR = timezone(timedelta(hours=-3))
BASE_URL_PADRAO = "https://cloud3.baldussi.com.br/suite/api"
POR_PAGINA = 1000          # máximo permitido pela API
MAX_PAGINAS = 30           # trava de segurança (30.000 chamadas)
MAX_DIAS = 60              # a API só aceita períodos de até 2 meses

RE_RAMAL = re.compile(r"^[a-z0-9_]+-\d+$", re.I)
RE_RAMAL_NO_TEXTO = re.compile(r"RAMAL:\s*([A-Za-z0-9_]+-\d+)")
RE_LINHA = re.compile(r"\((DID|WPP):\s*([^)]+)\)", re.I)
RE_GATEWAY = re.compile(r"GATEWAY:\s*([^\s>]+)")


# ---------------------------------------------------------------------------
# Busca na API (levanta exceção em qualquer falha: resultado incompleto nunca vira relatório)
# ---------------------------------------------------------------------------

def buscar_historico(data_inicio, data_fim, usuario, token, base_url=BASE_URL_PADRAO):
    """Todas as chamadas entre data_inicio 00:00 e data_fim 23:59 (horário de Brasília)."""
    if (data_fim - data_inicio).days > MAX_DIAS:
        raise ValueError(f"A Baldussi só aceita períodos de até {MAX_DIAS} dias. Escolha um período menor.")

    headers = {"usuario": usuario, "token": token, "Accept": "application/json"}
    params = {
        "data_inicial": data_inicio.strftime("%d/%m/%Y"), "hora_inicial": "00:00",
        "data_final": data_fim.strftime("%d/%m/%Y"), "hora_final": "23:59",
        "quantidade": POR_PAGINA,
    }
    url = base_url.rstrip("/") + "/listar_historico_chamada"

    chamadas, pos = [], 0
    for _ in range(MAX_PAGINAS):
        resp = requests.get(url, headers=headers, params={**params, "pos_registro_inicial": pos}, timeout=30)
        if resp.status_code == 403:
            raise RuntimeError("A chave da Baldussi não tem permissão para /listar_historico_chamada.")
        resp.raise_for_status()
        dados = resp.json()
        if isinstance(dados, list):
            dados = dados[0] if dados else {}
        lote = dados.get("dados") or []
        chamadas.extend(lote)
        pos += len(lote)
        total = int(dados.get("qtd_total_resultados", pos) or 0)
        if not lote or pos >= total:
            return chamadas
    raise RuntimeError("Há chamadas demais no período. Escolha um período menor.")


# ---------------------------------------------------------------------------
# Leitura e cálculo
# ---------------------------------------------------------------------------

def ts_da_data(texto):
    """'15/12/2026 16:19:34' (Brasília) -> timestamp, ou None."""
    try:
        return datetime.strptime(str(texto).strip(), "%d/%m/%Y %H:%M:%S").replace(tzinfo=FUSO_BR).timestamp()
    except (ValueError, TypeError):
        return None


def segundos(texto):
    """'00:06:43,605' -> 403.6"""
    try:
        h, m, s = str(texto).replace(",", ".").split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except (ValueError, TypeError):
        return 0.0


def numero_externo(texto):
    return re.sub(r"\s*\((DID|WPP):.*\)", "", str(texto or ""), flags=re.I).strip()


def _transferencias(detalhado):
    """Lista [(ramal_que_transferiu, destino)] lida do percurso detalhado.

    O percurso é um texto com etapas na ordem, tipo:
    '... RAMAL: agivisss-14 -> ... -> TRANSFERÊNCIA -> ... -> RAMAL: agivisss-15'
    destino = próximo ramal depois da transferência, ou None se foi para fora.
    """
    texto = str(detalhado or "")
    achados = []
    for m in re.finditer(r"TRANSFER", texto, flags=re.I):
        antes = RE_RAMAL_NO_TEXTO.findall(texto[:m.start()])
        depois = RE_RAMAL_NO_TEXTO.findall(texto[m.end():])
        achados.append((antes[-1] if antes else None, depois[0] if depois else None))
    return achados


def normalizar_chamadas(chamadas, ramal_para_id):
    """Transforma o histórico em linhas por agente.

    ramal_para_id: {ramal_em_minúsculas: id_intercom}.
    Cada item devolvido: {id, ts, agente_id, papel, direcao, atendida, conversa_s,
    telefone, linha, destino, link}, onde papel é:
      'recebeu'      - atendeu ligação recebida (o último ramal do percurso)
      'perdida'      - ligação recebida que tocou no ramal e não foi atendida
      'discou'       - ligou para fora
      'transferiu'   - passou a ligação para outro ramal (destino = quem recebeu)
      'recebeu_transf' - recebeu uma ligação discada que outro agente transferiu
    Ligação interna (ramal para ramal, sem transferência) e abandono na URA/fila ficam de fora.
    """
    saida, vistos = [], set()
    for c in chamadas:
        cid = str(c.get("chamada_id", ""))
        if cid in vistos:
            continue
        ts = ts_da_data(c.get("data"))
        if ts is None:
            continue
        vistos.add(cid)

        origem = str(c.get("origem", "")).strip()
        destino = str(c.get("destino", "")).strip()
        detalhado = str(c.get("recursos_detalhado", ""))
        etapas = [e.strip() for e in str(c.get("recursos", "")).split("->")]
        atendida = str(c.get("sip_code", "")) == "200"
        links = c.get("link_gravacao") or []
        link = links[0] if links else ""
        entrada = origem not in ("", "-") and not RE_RAMAL.match(origem)

        ramais = [r.lower() for r in RE_RAMAL_NO_TEXTO.findall(detalhado)]
        if not ramais and RE_RAMAL.match(destino):
            ramais = [destino.lower()]

        base = {"id": cid, "ts": ts, "link": link}

        if entrada:
            m = RE_LINHA.search(origem)
            linha = f"{m.group(1).upper()} {m.group(2).strip()}" if m else "Sem linha"
            telefone = numero_externo(origem) or "Desconhecido"
            if "RAMAL" not in etapas:
                continue                                   # abandonou na URA/fila
            talk = float(c.get("tempo_operador_total_filas") or 0) or segundos(c.get("duracao_real"))
            if not atendida:
                ag = ramal_para_id.get(destino.lower()) if destino else None
                if ag:
                    saida.append({**base, "agente_id": ag, "papel": "perdida", "direcao": "Entrada (In)",
                                  "atendida": False, "conversa_s": 0, "telefone": telefone,
                                  "linha": linha, "destino": "-"})
                continue
            final = ramais[-1] if ramais else None
            ag = ramal_para_id.get(final) if final else None
            if ag:
                saida.append({**base, "agente_id": ag, "papel": "recebeu", "direcao": "Entrada (In)",
                              "atendida": True, "conversa_s": talk, "telefone": telefone,
                              "linha": linha, "destino": "-"})
            for quem, para in _transferencias(detalhado):
                ag_t = ramal_para_id.get((quem or "").lower())
                if ag_t:
                    saida.append({**base, "agente_id": ag_t, "papel": "transferiu", "direcao": "Entrada (In)",
                                  "atendida": True, "conversa_s": 0, "telefone": telefone,
                                  "linha": linha, "destino_ramal": (para or "").lower() or None})
            continue

        # Ligação que começou num ramal
        ag = ramal_para_id.get(origem.lower())
        externo = destino not in ("", "-") and not RE_RAMAL.match(destino)
        transfs = _transferencias(detalhado)
        if not (externo or transfs):
            continue                                       # interna, sem transferência
        gw = RE_GATEWAY.search(detalhado)
        linha = f"Saída ({gw.group(1)})" if gw else "Saída"
        telefone = destino if externo else "-"
        if ag:
            saida.append({**base, "agente_id": ag, "papel": "discou", "direcao": "Saída (Out)",
                          "atendida": atendida, "conversa_s": segundos(c.get("duracao_real")) if atendida else 0,
                          "telefone": telefone, "linha": linha, "destino": "-"})
        for quem, para in transfs:
            ag_t = ramal_para_id.get((quem or "").lower())
            if ag_t:
                saida.append({**base, "agente_id": ag_t, "papel": "transferiu", "direcao": "Saída (Out)",
                              "atendida": True, "conversa_s": 0, "telefone": telefone,
                              "linha": linha, "destino_ramal": (para or "").lower() or None})
            ag_r = ramal_para_id.get((para or "").lower())
            if ag_r:
                saida.append({**base, "agente_id": ag_r, "papel": "recebeu_transf", "direcao": "Saída (Out)",
                              "atendida": True, "conversa_s": 0, "telefone": telefone,
                              "linha": linha, "destino": "-"})
    return saida
