import streamlit as st 
import pandas as pd
import requests
import time
import plotly.express as px
from datetime import datetime, timedelta
from io import BytesIO
import google.generativeai as genai
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
try:
    # Permite que as threads usem o cache do Streamlit sem avisos de "missing ScriptRunContext"
    from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
except ImportError:
    add_script_run_ctx = get_script_run_ctx = None

# Importação do utils
from utils import check_password, logout_button, FUSO_BR, periodo_em_timestamps, hoje_br, get_admins_map

# Configurações
st.set_page_config(page_title="Relatório Gerencial Intercom", page_icon="📊", layout="wide")

# Bloqueio de senha
usuario = check_password()

if not usuario:
    st.stop()

if usuario == "analista":
    st.error("⛔ Acesso Negado: Área restrita à gestão.")
    st.info("Utilize o menu lateral para acessar o **Painel do Analista**.")
    st.stop()

WORKSPACE_ID = "xwvpdtlu"

# Autenticação Intercom
try:
    INTERCOM_ACCESS_TOKEN = st.secrets["INTERCOM_TOKEN"]
except:
    INTERCOM_ACCESS_TOKEN = st.sidebar.text_input("Intercom Token", type="password", key="token_gerencial")

if not INTERCOM_ACCESS_TOKEN:
    st.warning("⚠️ Configure o Token.")
    st.stop()

HEADERS = {"Authorization": f"Bearer {INTERCOM_ACCESS_TOKEN}", "Accept": "application/json"}

# Configuração da IA
try:
    GEMINI_API_KEY = st.secrets["GEMINI_API_KEY"]
except:
    GEMINI_API_KEY = st.sidebar.text_input("Chave da API Gemini", type="password", key="token_gemini")

if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    
    # Criamos a regra de ouro que a IA nunca pode quebrar
    instrucao_sistema = """Você é um analista de suporte de qualidade sênior. O seu objetivo é analisar conversas de atendimento para identificar falhas no processo, oportunidades de melhoria e medir o nível de criticidade do cliente. Você está estritamente proibido de adicionar textos introdutórios, explicações ou narrar o seu raciocínio. Forneça apenas o texto final no formato exigido."""    
    # Recomendado usar o flash para rapidez ou o pro para maior precisão
    model = genai.GenerativeModel(
        'gemini-3.1-flash-lite',
        system_instruction=instrucao_sistema
    )

def ler_conversa_completa(c_id):
    url = f"https://api.intercom.io/conversations/{c_id}"
    try:
        resp = requests.get(url, headers=HEADERS)
        if resp.status_code == 200:
            data = resp.json()
            txt = f"INÍCIO: {data.get('source', {}).get('body', '')}\n"
            for p in data.get('conversation_parts', {}).get('conversation_parts', []):
                if p.get('body'):
                    role = "CLIENTE" if p.get('author', {}).get('type') in ['user','lead'] else "AGENTE"
                    txt += f"{role}: {p['body']}\n"
            return re.sub(r'<[^>]+>', ' ', txt)
    except:
        pass
    return ""

def chamar_gemini_seguro(prompt):
    if not GEMINI_API_KEY: return "⚠️ Chave da API do Gemini não configurada."
    erro_final = ""
    for attempt in range(3):
        try:
            response = model.generate_content(prompt)
            return response.text
        except Exception as e:
            erro_final = str(e)
            time.sleep(2 ** (attempt + 1))
    return f"Falha na análise da IA. Detalhe do erro: {erro_final}"
# Funções

def format_sla_string(seconds):
    if not seconds or pd.isna(seconds) or seconds == 0: return "-"
    seconds = int(seconds)
    days = seconds // 86400
    rem = seconds % 86400
    hours = rem // 3600
    rem %= 3600
    minutes = rem // 60
    secs = rem % 60
    parts = []
    if days > 0: parts.append(f"{days}d")
    if hours > 0: parts.append(f"{hours}h")
    if minutes > 0: parts.append(f"{minutes}m")
    if days == 0 and hours == 0: parts.append(f"{secs}s")
    return " ".join(parts) if parts else "< 1s"

@st.cache_data(ttl=3600)
def get_attribute_definitions():
    url = "https://api.intercom.io/data_attributes"
    params = {"model": "conversation"}
    try:
        r = requests.get(url, headers=HEADERS, params=params)
        return {item['name']: item['label'] for item in r.json().get('data', [])}
    except:
        return {}

@st.cache_data(ttl=300, show_spinner=False)
def fetch_conversations(start_date, end_date, team_ids=None):
    url = "https://api.intercom.io/conversations/search"
    ts_start, ts_end = periodo_em_timestamps(start_date, end_date)
    
    query_rules = [
        {"field": "created_at", "operator": ">", "value": ts_start},
        {"field": "created_at", "operator": "<", "value": ts_end}
    ]
    if team_ids:
        query_rules.append({"field": "team_assignee_id", "operator": "IN", "value": team_ids})

    payload = {"query": {"operator": "AND", "value": query_rules}, "pagination": {"per_page": 150}}
        
    conversas = []
    has_more = True
    status_text = st.empty()
    
    while has_more:
        try:
            resp = requests.post(url, headers=HEADERS, json=payload)
            data = resp.json()
            batch = data.get('conversations', [])
            conversas.extend(batch)
            status_text.caption(f"📥 Baixando... {len(conversas)} conversas.")
            
            if data.get('pages', {}).get('next'):
                payload['pagination']['starting_after'] = data['pages']['next']['starting_after']
                time.sleep(0.1)
            else:
                has_more = False
        except Exception as e:
            st.error(f"Erro: {e}")
            break
    status_text.empty()
    return conversas

# Quantas buscas de contato/empresa rodam ao mesmo tempo (o mesmo valor do relatório de mesclagens)
CONTATOS_EM_PARALELO = 5
CONTATO_VAZIO = ("-", [], None, None)

class FalhaTemporariaAPI(Exception):
    """Erro passageiro (limite da API, queda de rede). Não entra no cache de 24h."""

_sessao_http = threading.local()

def _get_intercom(url, tentativas=4, headers=None):
    """
    GET no Intercom com espera automática quando a API responde 429 (limite de requisições).
    Devolve o JSON, ou None se o registro não existe (404).
    Qualquer outra falha levanta FalhaTemporariaAPI, para o resultado não ficar guardado no cache.
    """
    sessao = getattr(_sessao_http, "s", None)
    if sessao is None:
        sessao = _sessao_http.s = requests.Session()
    for tentativa in range(tentativas):
        try:
            r = sessao.get(url, headers=headers or HEADERS, timeout=15)
        except requests.RequestException as e:
            if tentativa == tentativas - 1:
                raise FalhaTemporariaAPI(str(e))
            time.sleep(2 ** tentativa)
            continue
        if r.status_code == 200:
            return r.json()
        if r.status_code == 404:
            return None
        if r.status_code == 429 or r.status_code >= 500:
            reset = r.headers.get("X-RateLimit-Reset")
            try:
                espera = int(reset) - int(time.time()) + 1 if reset else 2 ** tentativa
            except ValueError:
                espera = 2 ** tentativa
            time.sleep(min(max(1, espera), 60))
            continue
        raise FalhaTemporariaAPI(f"HTTP {r.status_code}")
    raise FalhaTemporariaAPI("limite de tentativas atingido")

@st.cache_data(ttl=86400, show_spinner=False)
def get_company_info(company_id):
    padrao = {"Empresa": f"ID {company_id}", "Tamanho da Empresa": None, "Segmento da Empresa": None, "Status": None}
    d = _get_intercom(f"https://api.intercom.io/companies/{company_id}")
    if not d:
        return padrao
    attrs = d.get("custom_attributes") or {}
    return {
        "Empresa": d.get("name") or padrao["Empresa"],
        "Tamanho da Empresa": attrs.get("tamanho_da_empresa"),
        "Segmento da Empresa": attrs.get("segmento_da_empresa"),
        "Status": attrs.get("status"),
    }

@st.cache_data(ttl=86400, show_spinner=False)
def get_user_and_company(contact_id):
    """Devolve e-mail, lista de TODAS as empresas, role (user/lead) e member_role (admin/member...) do contato."""
    if not contact_id:
        return CONTATO_VAZIO
    d = _get_intercom(f"https://api.intercom.io/contacts/{contact_id}")
    if not d:
        return CONTATO_VAZIO
    email = d.get('email') or "-"
    role = d.get('role')                                            # "user" ou "lead"
    member_role = (d.get('custom_attributes') or {}).get('member_role')  # "admin", "member", ...
    empresas = []
    for comp in (d.get('companies') or {}).get('data', []):
        if comp.get('id'):
            empresas.append(get_company_info(comp['id']))
    return email, empresas, role, member_role

def _contato_seguro(contact_id):
    try:
        return get_user_and_company(contact_id)
    except FalhaTemporariaAPI:
        return CONTATO_VAZIO

def contact_id_da_conversa(c):
    """Tenta achar o ID do cliente atrelado à conversa."""
    if (c.get('contacts') or {}).get('contacts'):
        return c['contacts']['contacts'][0].get('id')
    author = (c.get('source') or {}).get('author') or {}
    if author.get('type') in ['user', 'lead', 'contact']:
        return author.get('id')
    return None

def buscar_contatos_em_paralelo(contact_ids):
    """Busca vários contatos (e as empresas deles) ao mesmo tempo. Devolve {contact_id: dados}."""
    ids = [cid for cid in dict.fromkeys(contact_ids) if cid]
    resultados = {}
    if not ids:
        return resultados

    ctx = get_script_run_ctx() if get_script_run_ctx else None
    def preparar_thread():
        if ctx is not None:
            add_script_run_ctx(threading.current_thread(), ctx)

    progresso = st.empty()
    with ThreadPoolExecutor(max_workers=CONTATOS_EM_PARALELO, initializer=preparar_thread) as executor:
        futuros = {executor.submit(_contato_seguro, cid): cid for cid in ids}
        for feitos, futuro in enumerate(as_completed(futuros), start=1):
            resultados[futuros[futuro]] = futuro.result()
            if feitos % 20 == 0 or feitos == len(ids):
                progresso.caption(f"👥 Carregando dados dos clientes... {feitos} de {len(ids)}")
    progresso.empty()
    return resultados

def escolher_empresa(empresas, tamanho_conv, segmento_conv):
    """
    Escolhe a empresa da conversa quando o contato está ligado a mais de uma.
    1) Só uma empresa -> ela.
    2) Conversa tem porte/segmento -> a empresa com o mesmo porte e segmento.
    3) Só uma empresa ativa -> ela.
    4) Não dá para saber -> "Várias empresas", sem porte/segmento (não chuta).
    Devolve (nome, porte, segmento).
    """
    if not empresas:
        return "-", None, None
    if len(empresas) == 1:
        e = empresas[0]
        return e["Empresa"], e["Tamanho da Empresa"], e["Segmento da Empresa"]

    if valor_preenchido(tamanho_conv) or valor_preenchido(segmento_conv):
        iguais = [e for e in empresas
                  if (not valor_preenchido(tamanho_conv) or e["Tamanho da Empresa"] == tamanho_conv)
                  and (not valor_preenchido(segmento_conv) or e["Segmento da Empresa"] == segmento_conv)]
        if len(iguais) > 1:
            ativas_iguais = [e for e in iguais if e.get("Status") == "active"]
            if len(ativas_iguais) == 1:
                iguais = ativas_iguais
        if len(iguais) == 1:
            e = iguais[0]
            return e["Empresa"], e["Tamanho da Empresa"], e["Segmento da Empresa"]

    ativas = [e for e in empresas if e.get("Status") == "active"]
    if len(ativas) == 1:
        e = ativas[0]
        return e["Empresa"], e["Tamanho da Empresa"], e["Segmento da Empresa"]

    nomes = " / ".join(e["Empresa"] for e in empresas)
    return f"Várias empresas: {nomes}", None, None

# Data a partir da qual o RevOps preenche porte/segmento em todas as conversas (pedido #638): 01/01/2026 00:00 (Brasília)
DATA_INICIO_CAMPOS_CONVERSA = 1767236400  # 2026-01-01 03:00 UTC

# Atributos de porte/segmento gravados NA CONVERSA (pedido #638: conversas desde 01/01/2026 e todas as novas).
# A API pode devolver a chave pelo nome interno ou pelo rótulo, então aceitamos as duas formas.
CHAVES_PORTE_CONVERSA = ["tamanho_empresa_conversa", "Tamanho empresa conversa"]
CHAVES_SEGMENTO_CONVERSA = ["segmento_empresa_conversa", "Segmento empresa conversa"]

def valor_preenchido(v):
    return v is not None and not (isinstance(v, float) and pd.isna(v)) and str(v).strip() != ""

def pegar_attr_conversa(attrs, chaves, mapping):
    """Procura o atributo na conversa pelo nome interno e também pelo rótulo traduzido."""
    for chave in chaves:
        for k in (chave, mapping.get(chave)):
            if k and valor_preenchido(attrs.get(k)):
                return attrs.get(k)
    return None

def ordenar_faixas(valores):
    def chave(v):
        m = re.search(r"\d+", str(v))
        return (0, int(m.group())) if m else (1, str(v))
    return sorted(valores, key=chave)

def eh_ticket_interno(c):
    """
    Tickets de back-office (Financeiro, etc.) e de tracker também vêm na busca de conversas.
    Eles não são atendimento: são criados pelo time a partir de uma conversa, que já é marcada
    na coluna "Ticket Backoffice". Tickets de cliente (Customer ticket) continuam no painel.
    """
    if not c.get('ticket'):
        return False
    categoria = str((c.get('custom_attributes') or {}).get('Ticket category', '')).lower()
    if 'back-office' in categoria or 'backoffice' in categoria or 'tracker' in categoria:
        return True
    # Sem categoria: considera interno quando foi aberto pelo time (não pelo cliente)
    if not categoria:
        return (c.get('source') or {}).get('delivered_as') == 'admin_initiated'
    return False

# ==========================================
# TEMPO DOS TICKETS DE BACKOFFICE (separar o tempo do Atendimento do tempo com Tecnologia)
# ==========================================
# A busca de tickets precisa da versão 2.10 da API (a mesma do painel do N2)
HEADERS_TICKETS = {**HEADERS, "Intercom-Version": "2.10"}
TICKETS_EM_PARALELO = 5
# Só os tickets deste tipo contam como "Tempo com Tecnologia" (ID 14 = Tecnologia N2, o mesmo do painel do N2).
# Os outros tipos de backoffice (Financeiro etc.) continuam contando como tempo do Atendimento.
TIPO_TECNOLOGIA_ID = "14"
TICKET_VAZIO = None

def ids_tickets_da_conversa(c):
    """IDs dos tickets vinculados à conversa (linked_objects e tickets)."""
    ids = []
    for obj in (c.get('linked_objects') or {}).get('data', []):
        if obj.get('type') == 'ticket' and obj.get('id'):
            ids.append(str(obj['id']))
    for tkt in (c.get('tickets') or []):
        if isinstance(tkt, dict) and tkt.get('id') and str(tkt['id']) not in ids:
            ids.append(str(tkt['id']))
    return ids

def _categoria_estado(estado):
    """O estado do ticket pode vir como texto ('resolved') ou como objeto ({'category': 'resolved', ...})."""
    if isinstance(estado, dict):
        estado = estado.get('category') or estado.get('internal_label') or ''
    return str(estado or '').strip().lower()

def quando_ticket_resolveu(t):
    """
    Momento em que o ticket foi resolvido pela última vez.
    1) Lê o histórico de mudanças de estado do ticket: guarda a última vez que ele virou "resolved".
       Se depois disso ele foi reaberto (voltou para outro estado), a resolução anterior não vale.
    2) Se o histórico não tiver a mudança, mas o ticket está fechado, usa a última atualização.
    3) Ticket ainda aberto: None.
    Devolve (timestamp ou None, fonte).
    """
    resolvido_em = None
    partes = sorted((t.get('ticket_parts') or {}).get('ticket_parts', []), key=lambda p: p.get('created_at') or 0)
    for p in partes:
        # Só as partes que mudam o estado do ticket (comentários e notas não contam)
        eh_mudanca = 'ticket_state' in str(p.get('part_type', '')) or p.get('previous_ticket_state') is not None
        if not eh_mudanca:
            continue
        if _categoria_estado(p.get('ticket_state')) == 'resolved':
            resolvido_em = p.get('created_at')
        else:
            resolvido_em = None  # foi reaberto (ou ainda não resolveu)
    if resolvido_em:
        return resolvido_em, "Histórico do ticket"
    if t.get('open') is False or _categoria_estado(t.get('ticket_state')) == 'resolved':
        return t.get('updated_at'), "Última atualização"
    return None, "Em aberto"

@st.cache_data(ttl=3600, show_spinner=False)
def get_ticket_tempos(ticket_id):
    """Datas de abertura e resolução de um ticket. Guardado por 1 hora (tickets abertos mudam)."""
    t = _get_intercom(f"https://api.intercom.io/tickets/{ticket_id}", headers=HEADERS_TICKETS)
    if not t:
        return TICKET_VAZIO
    resolvido_em, fonte = quando_ticket_resolveu(t)
    return {
        "criado_em": t.get('created_at'),
        "resolvido_em": resolvido_em,
        "fonte": fonte,
        "tipo": (t.get('ticket_type') or {}).get('name', '') or "Sem tipo",
        "tipo_id": str((t.get('ticket_type') or {}).get('id', '')),
    }

def _ticket_seguro(ticket_id):
    try:
        return get_ticket_tempos(ticket_id)
    except FalhaTemporariaAPI:
        return TICKET_VAZIO

def buscar_tickets_em_paralelo(ticket_ids):
    """Busca os tickets vinculados (só das conversas que têm ticket). Devolve {ticket_id: tempos}."""
    ids = [tid for tid in dict.fromkeys(ticket_ids) if tid]
    resultados = {}
    if not ids:
        return resultados

    ctx = get_script_run_ctx() if get_script_run_ctx else None
    def preparar_thread():
        if ctx is not None:
            add_script_run_ctx(threading.current_thread(), ctx)

    progresso = st.empty()
    with ThreadPoolExecutor(max_workers=TICKETS_EM_PARALELO, initializer=preparar_thread) as executor:
        futuros = {executor.submit(_ticket_seguro, tid): tid for tid in ids}
        for feitos, futuro in enumerate(as_completed(futuros), start=1):
            resultados[futuros[futuro]] = futuro.result()
            if feitos % 10 == 0 or feitos == len(ids):
                progresso.caption(f"🎫 Carregando tickets de backoffice... {feitos} de {len(ids)}")
    progresso.empty()
    return resultados

def dividir_tempo_conversa(inicio_conv, fim_conv, tickets, agora):
    """
    Divide o tempo da conversa em:
    - Tempo com Tecnologia: período em que havia ticket de backoffice aberto (tickets que se
      sobrepõem contam uma vez só);
    - Tempo do Atendimento: o resto do tempo total (antes de abrir o ticket e depois de ele voltar);
    - Espera após o Ticket: do último ticket resolvido até o fechamento da conversa.
    Tudo é recortado dentro do período da conversa. Ticket ainda aberto conta até o fim da conversa
    (ou até agora, se a conversa também estiver aberta).
    Devolve (tempo_tecnologia, tempo_atendimento, espera_apos_ticket, situacao). Em segundos.
    """
    fim_ref = fim_conv or agora
    intervalos = []
    ultima_resolucao = None
    algum_aberto = False
    for t in tickets:
        if not t or not t.get("criado_em"):
            continue
        ini = max(t["criado_em"], inicio_conv)
        if t.get("resolvido_em"):
            fim = min(t["resolvido_em"], fim_ref)
            ultima_resolucao = max(ultima_resolucao or 0, t["resolvido_em"])
        else:
            fim = fim_ref
            algum_aberto = True
        if fim > ini:
            intervalos.append((ini, fim))

    if not intervalos:
        return None, None, None, "Sem dados do ticket"

    # Junta os períodos que se sobrepõem (dois tickets abertos ao mesmo tempo contam uma vez)
    intervalos.sort()
    unidos = [list(intervalos[0])]
    for ini, fim in intervalos[1:]:
        if ini <= unidos[-1][1]:
            unidos[-1][1] = max(unidos[-1][1], fim)
        else:
            unidos.append([ini, fim])
    tempo_tec = sum(fim - ini for ini, fim in unidos)

    if not fim_conv:
        return tempo_tec, None, None, "Conversa em aberto"

    total = fim_conv - inicio_conv
    tempo_atend = max(total - tempo_tec, 0)
    espera = None
    if not algum_aberto and ultima_resolucao and fim_conv > ultima_resolucao:
        espera = fim_conv - ultima_resolucao
    situacao = "Ticket em aberto" if algum_aberto else "Ticket resolvido"
    return tempo_tec, tempo_atend, espera, situacao

def process_data(conversas, mapping, admin_map):
    rows = []
    # Busca todos os contatos de uma vez, em paralelo, antes de montar as linhas
    contatos = buscar_contatos_em_paralelo(
        contact_id_da_conversa(c) for c in conversas if not eh_ticket_interno(c)
    )
    # Busca os tickets vinculados (só das conversas que têm ticket) para separar os tempos
    tickets_info = buscar_tickets_em_paralelo(
        tid for c in conversas if not eh_ticket_interno(c) for tid in ids_tickets_da_conversa(c)
    )
    agora = int(time.time())
    for c in conversas:
        if eh_ticket_interno(c):
            continue
        link =f"https://app.intercom.com/a/inbox/{WORKSPACE_ID}/inbox/conversation/{c['id']}"
        admin_id = c.get('admin_assignee_id')
        assignee_name = admin_map.get(str(admin_id), f"ID {admin_id}") if admin_id else "Não atribuído"

        # Pega o ID da Equipe
        team_id = c.get('team_assignee_id')
        nome_equipe = str(team_id) if team_id else "Sem equipe"
        
        # Captura e traduz o estado nativo da conversa
        estado_raw = c.get('state', '')
        mapa_estados = {'closed': 'Fechada', 'open': 'Aberta', 'snoozed': 'Pausada'}
        estado_pt = mapa_estados.get(estado_raw, estado_raw.capitalize())

        # Identifica a origem da primeira mensagem
        source = c.get('source') or {}
        author = source.get('author') or {}
        autor_tipo = author.get('type', '')
        
        if autor_tipo == 'admin':
            origem = "Ativa (Analista)"
        else:
            origem = "Receptiva (Cliente)"
            
        # Dados do cliente (já buscados em paralelo no início)
        contact_id = contact_id_da_conversa(c)
        email_user, empresas_contato, role_contato, member_role = contatos.get(contact_id, CONTATO_VAZIO)

        # Porte e segmento gravados na CONVERSA (pedido #638)
        attrs = c.get('custom_attributes') or {}
        tamanho_conv = pegar_attr_conversa(attrs, CHAVES_PORTE_CONVERSA, mapping)
        segmento_conv = pegar_attr_conversa(attrs, CHAVES_SEGMENTO_CONVERSA, mapping)

        # Escolhe a empresa certa quando o contato está ligado a várias
        empresa_user, tamanho_emp, segmento_emp = escolher_empresa(empresas_contato, tamanho_conv, segmento_conv)

        # Lista todas as empresas do contato com o porte de cada uma (só informativo, não entra nos gráficos)
        if empresas_contato:
            empresas_vinculadas = " / ".join(
                f"{e['Empresa'].strip()} ({e['Tamanho da Empresa'] if valor_preenchido(e['Tamanho da Empresa']) else 'sem porte'})"
                for e in empresas_contato
            )
        else:
            empresas_vinculadas = "-"
        varias_empresas = "Sim" if len(empresas_contato) > 1 else "Não"

        # Regra do painel, campo a campo (porte e segmento separados):
        # 1) Se a CONVERSA tem o valor, usa o da conversa.
        # 2) Se não tem e o contato tem UMA empresa só, usa o da empresa (qualquer data).
        # 3) Se não tem e o contato tem VÁRIAS empresas: antes de 2026 usa a empresa escolhida
        #    (mesmo porte/segmento ou única ativa); em 2026 fica em branco, para não chutar.
        uma_empresa = len(empresas_contato) == 1
        antes_2026 = c.get('created_at', 0) < DATA_INICIO_CAMPOS_CONVERSA
        pode_usar_empresa = uma_empresa or antes_2026

        def resolver(valor_conv, valor_emp):
            if valor_preenchido(valor_conv):
                return valor_conv, "Conversa"
            if pode_usar_empresa and valor_preenchido(valor_emp):
                return valor_emp, "Empresa"
            return None, None

        tamanho_user, fonte_tam = resolver(tamanho_conv, tamanho_emp)
        segmento_user, fonte_seg = resolver(segmento_conv, segmento_emp)

        fontes = {f for f in (fonte_tam, fonte_seg) if f}
        if fontes == {"Conversa"}:
            fonte_porte = "Conversa"
        elif fontes == {"Empresa"}:
            fonte_porte = "Empresa"
        elif fontes == {"Conversa", "Empresa"}:
            fonte_porte = "Conversa + Empresa"
        else:
            fonte_porte = "Sem informação"

        # Verifica se existe ticket de backoffice atrelado e pega o ID
        lista_tickets = ids_tickets_da_conversa(c)
        tem_ticket = "Sim" if (lista_tickets or c.get('tickets')) else "Não"
        id_do_ticket = ", ".join(lista_tickets) if lista_tickets else "-"

        # Estatísticas de tempo
        stats = c.get('statistics') or {}
        time_reply_sec = stats.get('time_to_admin_reply') or stats.get('response_time')
        time_close_sec = stats.get('time_to_close')
        if not time_close_sec:
            if stats.get('last_close_at') and c.get('created_at'):
                time_close_sec = stats.get('last_close_at') - c.get('created_at')

        # Tipos dos tickets vinculados e quais são de Tecnologia
        tickets_conv = [tickets_info.get(tid) for tid in lista_tickets]
        tickets_tec = [t for t in tickets_conv if t and t.get("tipo_id") == TIPO_TECNOLOGIA_ID]
        tipos_ticket = ", ".join(sorted({t["tipo"] for t in tickets_conv if t})) or ("Sem dados do ticket" if lista_tickets else "-")
        tem_ticket_tec = "Sim" if tickets_tec else "Não"

        # Divide o tempo: Atendimento x Tecnologia x Espera depois do ticket.
        # Só os tickets de Tecnologia entram. Sem ticket de Tecnologia, todo o tempo é do Atendimento.
        tempo_tec_sec, tempo_atend_sec, espera_sec = None, time_close_sec, None
        if not lista_tickets:
            situacao_ticket = "Sem ticket"
        elif not any(tickets_conv):
            situacao_ticket = "Sem dados do ticket"
            tempo_atend_sec = None  # não deu para ler o ticket: fica fora das médias para não distorcer
        elif not tickets_tec:
            situacao_ticket = "Sem ticket de Tecnologia"
        else:
            fim_conv = c['created_at'] + time_close_sec if (time_close_sec and estado_raw == 'closed') else None
            tempo_tec_sec, tempo_atend_sec, espera_sec, situacao_ticket = dividir_tempo_conversa(
                c['created_at'], fim_conv, tickets_tec, agora
            )

        # Montagem da linha
        row = {
            "ID": c['id'],
            "timestamp_real": c['created_at'], 
            "Data": datetime.fromtimestamp(c['created_at'], tz=FUSO_BR).strftime("%d/%m/%Y %H:%M"),
            "Equipe": nome_equipe,
            "Origem": origem,
            "Estado": estado_pt,
            "Atendente": assignee_name,
            "E-mail": email_user,        # Nova linha
            "Empresa": empresa_user,
            "Tipo de Contato": role_contato if valor_preenchido(role_contato) else "Sem informação",   # user / lead
            "Papel do Usuário": member_role if valor_preenchido(member_role) else "Sem informação",   # admin / member ...
            "Tamanho da Empresa": tamanho_user if valor_preenchido(tamanho_user) else "Sem informação",
            "Segmento da Empresa": segmento_user if valor_preenchido(segmento_user) else "Sem informação",
            "Fonte Porte/Segmento": fonte_porte,
            "Várias Empresas?": varias_empresas,
            "Empresas Vinculadas (porte)": empresas_vinculadas,
            "Link": link,
            "Tempo Resposta (seg)": time_reply_sec,
            "Tempo Resolução (seg)": time_close_sec,
            "Tempo Resposta": format_sla_string(time_reply_sec),
            "Tempo Resolução": format_sla_string(time_close_sec),
            "Tempo Atendimento (seg)": tempo_atend_sec,
            "Tempo com Tecnologia (seg)": tempo_tec_sec,
            "Espera após Ticket (seg)": espera_sec,
            "Tempo Atendimento": format_sla_string(tempo_atend_sec),
            "Tempo com Tecnologia": format_sla_string(tempo_tec_sec),
            "Espera após Ticket": format_sla_string(espera_sec),
            "Situação do Ticket": situacao_ticket,
            "CSAT Nota": (c.get('conversation_rating') or {}).get('rating'),
            "CSAT Comentario": (c.get('conversation_rating') or {}).get('remark'),
            "Ticket Backoffice": tem_ticket,
            "ID do Ticket": id_do_ticket,
            "Tipos de Ticket": tipos_ticket,
            "Ticket Tecnologia": tem_ticket_tec,
        }
        
        # O script original varre os atributos e traduz os nomes
        # Não repete os campos de porte/segmento da conversa como colunas soltas (já viraram as colunas unificadas acima)
        chaves_unificadas = set()
        for chave in CHAVES_PORTE_CONVERSA + CHAVES_SEGMENTO_CONVERSA:
            chaves_unificadas.add(chave)
            if mapping.get(chave):
                chaves_unificadas.add(mapping.get(chave))
        for key, value in attrs.items():
            if key in chaves_unificadas:
                continue
            nome_bonito = mapping.get(key)
            if nome_bonito: 
                row[nome_bonito] = value
            else: 
                row[key] = value
                
        # Agora sim, o atributo Merged já foi mapeado para dentro do row
        row["Mesclada"] = "Sim" if row.get("Merged") == True else "Não"
        
        rows.append(row)
    
    df = pd.DataFrame(rows)
    coluna_teimosa = "Motivo 2 (Se houver)"
    if not df.empty and coluna_teimosa not in df.columns:
        df[coluna_teimosa] = None 
        
    if not df.empty:
        df = df.sort_values(by="timestamp_real", ascending=True)
    return df

def gerar_excel_multias(df, colunas_selecionadas):
    output = BytesIO()
    with pd.ExcelWriter(output, engine='xlsxwriter') as writer:
        for col in colunas_selecionadas:
            if col in df.columns and col not in ["Data", "Link", "ID", "Qtd. Atributos"]:
                try:
                    resumo = df[col].value_counts().reset_index()
                    resumo.columns = [col, 'Quantidade']
                    nome_aba = col[:30].replace("/", "-")
                    resumo.to_excel(writer, index=False, sheet_name=nome_aba)
                except: pass

        # --- A LISTA ATUALIZADA COM AS NOVAS COLUNAS ---
        cols_fixas = [
            "ID", "Data", "Equipe", "Atendente", "E-mail", "Tipo de Contato", "Papel do Usuário",
            "Empresa", "Tamanho da Empresa",
            "Segmento da Empresa", "Fonte Porte/Segmento", "Várias Empresas?",
            "Empresas Vinculadas (porte)", "Estado", "Tempo Resposta", "Tempo Resolução",
            "Tempo Atendimento", "Tempo com Tecnologia", "Espera após Ticket",
            "Ticket Backoffice", "ID do Ticket", "Tipos de Ticket", "Ticket Tecnologia", "Situação do Ticket", "CSAT Nota",
            "CSAT Comentario", "Link"
        ]
        
        cols_finais = cols_fixas + [c for c in colunas_selecionadas if c not in cols_fixas]
        cols_existentes = [c for c in cols_finais if c in df.columns]
        
        df[cols_existentes].to_excel(writer, index=False, sheet_name='Base Completa')
        writer.sheets['Base Completa'].set_column('A:A', 18) 
    return output.getvalue()

# Interface

st.title("📊 Relatório Gerencial: Atributos & SLA")

with st.sidebar:
    st.header("Filtros")
    if st.button("🧹 Limpar Cache"):
        st.cache_data.clear()
        st.success("Limpo!")

    data_hoje = hoje_br()
    periodo = st.date_input("Período", (data_hoje - timedelta(days=7), data_hoje), format="DD/MM/YYYY")
    team_input = st.text_input("IDs dos Times:", value="2975006")
    
    btn_run = st.button("🚀 Gerar Dados", type="primary")
    logout_button()

if btn_run:
    start, end = periodo
    ids_times = [int(x.strip()) for x in team_input.split(",") if x.strip().isdigit()] if team_input else None
    
    with st.spinner("Analisando dados..."):
        mapa = get_attribute_definitions()
        admins_map = get_admins_map(INTERCOM_ACCESS_TOKEN)
        
        raw = fetch_conversations(start, end, ids_times)
        
        if raw:
            df = process_data(raw, mapa, admins_map)
            st.session_state['df_final'] = df
            st.toast(f"✅ {len(df)} conversas carregadas.")
        else:
            st.warning("Nenhum dado encontrado.")

if 'df_final' in st.session_state:
    df_completo = st.session_state['df_final']
    
    # Cria filtros globais na barra lateral
    with st.sidebar:
        st.markdown("### ⚙️ Filtros Globais")
        
        todos_analistas = sorted(df_completo["Atendente"].astype(str).unique())
        analistas_selecionados = st.multiselect(
            "👤 Analistas:", 
            options=todos_analistas,
            default=todos_analistas,
            help="Remove quem não faz parte da equipa."
        )
        
        todas_origens = sorted(df_completo["Origem"].astype(str).unique())
        origens_selecionadas = st.multiselect(
            "🔄 Origem do Contato:", 
            options=todas_origens,
            default=todas_origens
        )

        # NOVO FILTRO
        filtro_mescladas = st.selectbox(
            "Conversas Mescladas:", 
            ["Incluir Todas", "Apenas Mescladas", "Excluir Mescladas"]
        )
    
    # Aplica os filtros no dataframe principal
    df = df_completo.copy()
    
    if analistas_selecionados:
        df = df[df["Atendente"].isin(analistas_selecionados)]
        
    if origens_selecionadas:
        df = df[df["Origem"].isin(origens_selecionadas)]

    # APLICA A REGRA DO SEU FILTRO AQUI
    if filtro_mescladas == "Apenas Mescladas":
        df = df[df["Mesclada"] == "Sim"]
    elif filtro_mescladas == "Excluir Mescladas":
        df = df[df["Mesclada"] == "Não"]
    
    # Seleção de Colunas
    todas_colunas = list(df.columns)
    COL_EXPANSAO = "Expansão (Passagem de bastão para CSM)"
    
    sugestao = ["Tipo de Atendimento", COL_EXPANSAO, "Motivo de Contato", "Motivo 2 (Se houver)", "Status do atendimento", "Versão do aplicativo", "Motivo da trava (sincronização)", "Mesclada"]
    
    padrao = [c for c in sugestao if c in todas_colunas]
    ignorar = ["Tipos de Ticket", "Ticket Tecnologia", "Situação do Ticket", "ID", "timestamp_real", "Data", "Link", "Atendente", "CSAT Nota", "CSAT Comentario", "Tempo Resposta (seg)", "Tempo Resolução (seg)", "Tempo Resposta", "Tempo Resolução",
               "Tempo Atendimento (seg)", "Tempo com Tecnologia (seg)", "Espera após Ticket (seg)", "Tempo Atendimento", "Tempo com Tecnologia", "Espera após Ticket"]
    
    cols_usuario = st.multiselect("Atributos para análise:", [c for c in todas_colunas if c not in ignorar], default=padrao)

    # KPIs
    st.markdown("### 📌 Resumo")
    
    st.markdown("""
        <style>
        div[data-testid="stMetricValue"] {
            font-size: 1.3rem !important; 
            white-space: normal !important; 
            line-height: 1.2 !important; 
        }
        </style>
    """, unsafe_allow_html=True)
    
    k1, k2, k3, k4, k5 = st.columns(5)
    
    total_conv = len(df)
    preenchidos = df["Motivo de Contato"].notna().sum() if "Motivo de Contato" in df.columns else 0
    resolvidos = df[df["Status do atendimento"] == "Resolvido"].shape[0] if "Status do atendimento" in df.columns else 0
    # Tempo Médio = só o tempo do Atendimento (desconta o período em que havia ticket aberto com Tecnologia)
    tempo_med = df["Tempo Atendimento (seg)"].mean() if "Tempo Atendimento (seg)" in df.columns else 0
    
    top_motivo = "N/A"
    if "Motivo de Contato" in df.columns:
        c = df["Motivo de Contato"].value_counts()
        if not c.empty: top_motivo = c.index[0].split(">")[-1].strip()

    k1.metric("Total Conversas", total_conv)
    k2.metric("Classificados", preenchidos)
    k3.metric("Resolvidos", resolvidos)
    k4.metric("Tempo Médio (Atendimento)", format_sla_string(tempo_med),
              help="Tempo médio de resolução sem o período em que a conversa estava com ticket aberto para a Tecnologia.")
    k5.metric("Top Motivo", top_motivo)

    st.divider()

    # Menu de Navegação à prova de falhas
    aba_selecionada = st.radio(
        "Navegação", 
        ["📊 Distribuição", "👥 Equipe & Performance", "🔀 Cruzamentos", "🔗 Top Motivos", "⏱️ SLA", "📋 Dados"],
        horizontal=True,
        label_visibility="collapsed"
    )

    if aba_selecionada == "📊 Distribuição":
        # --- NOVO: GRÁFICO DE EVOLUÇÃO NO TEMPO ---
        st.subheader("📈 Evolução de Volume no Tempo")
        
        df_tempo = df.copy()
        # Converte o timestamp para data agrupada por dia
        df_tempo['Data_Agrupamento'] = pd.to_datetime(df_tempo['timestamp_real'], unit='s', utc=True).dt.tz_convert(FUSO_BR).dt.date
        vol_tempo = df_tempo.groupby('Data_Agrupamento').size().reset_index(name='Volume')
        
        fig_bar = px.bar(vol_tempo, x='Data_Agrupamento', y='Volume', text='Volume', title="Volume Diário de Conversas")
        fig_bar.update_xaxes(title="Data", tickformat="%d/%m/%Y")
        st.plotly_chart(fig_bar, use_container_width=True)
        
        st.divider()
        
        # --- GRÁFICOS DE DISTRIBUIÇÃO ORIGINAIS ---
        c_filt1, c_filt2 = st.columns([3, 1])
        with c_filt1:
            graf_sel = st.selectbox("Selecione o Atributo:", cols_usuario, key="sel_graf_dist")
        with c_filt2:
            qtd_dist = st.slider("Qtd. Itens:", 5, 50, 10, key="slider_dist_qtd")

        if cols_usuario:
            c1, c2 = st.columns([2, 1])
            
            df_clean = df[df[graf_sel].notna()]
            contagem = df_clean[graf_sel].value_counts().reset_index()
            contagem.columns = ["Opção", "Qtd"]
            contagem = contagem.head(qtd_dist) 
            
            total_registros = contagem["Qtd"].sum()
            contagem["Label"] = contagem.apply(lambda x: f"{x['Qtd']} ({(x['Qtd']/total_registros*100):.1f}%)", axis=1)
            contagem = contagem.sort_values("Qtd", ascending=False).reset_index(drop=True)

            with c1:
                altura_graf = max(600, len(contagem) * 50) 
                fig = px.bar(contagem, x="Qtd", y="Opção", text="Label", orientation='h', title=f"Distribuição: {graf_sel} (Top {qtd_dist})", height=altura_graf)
                fig.update_layout(yaxis={'categoryorder':'total ascending'})
                st.plotly_chart(fig, use_container_width=True)
                
            with c2:
                st.write(f"**Ranking (Top {qtd_dist}):**")
                st.dataframe(contagem[["Opção", "Qtd"]], use_container_width=True, hide_index=True)
        else:
            st.warning("Selecione atributos no topo da página.")

    if aba_selecionada == "👥 Equipe & Performance":
        # --- NOVA SEÇÃO: TAXA DE CLASSIFICAÇÃO ---
        st.subheader("🎯 Taxa de Classificação (Conversas Fechadas)")
        
        # Filtra apenas os chamados com o Estado nativo "Fechada" (closed)
        if "Estado" in df.columns:
            df_calc = df[df["Estado"] == "Fechada"].copy()
        else:
            df_calc = df.copy()

        if "Motivo de Contato" in df_calc.columns and not df_calc.empty:
            total_geral = len(df_calc)
            classificados_geral = df_calc["Motivo de Contato"].notna().sum()
            taxa_geral = (classificados_geral / total_geral * 100) if total_geral > 0 else 0
            
            # Métrica geral e Barra de progresso
            st.metric(
                "Taxa Geral da Equipe", 
                f"{taxa_geral:.1f}%", 
                f"{classificados_geral} de {total_geral} conversas fechadas classificadas", 
                delta_color="off"
            )
            st.progress(min(taxa_geral / 100, 1.0))
            
            # Tabela individual por Analista
            resumo_analistas = df_calc.groupby("Atendente").agg(
                Total=('ID', 'count'),
                Classificados=('Motivo de Contato', lambda x: x.notna().sum())
            ).reset_index()
            
            resumo_analistas['Pendentes'] = resumo_analistas['Total'] - resumo_analistas['Classificados']
            resumo_analistas['Taxa (%)'] = (resumo_analistas['Classificados'] / resumo_analistas['Total'] * 100).round(1)
            
            # Ordenar pelo maior volume Total de conversas
            resumo_analistas = resumo_analistas.sort_values(by="Total", ascending=False)
            
            # Adicionar o símbolo de % para apresentar na tabela
            resumo_analistas_view = resumo_analistas.copy()
            resumo_analistas_view['Taxa (%)'] = resumo_analistas_view['Taxa (%)'].apply(lambda x: f"{x}%")
            
            st.write("**Desempenho Individual (Apenas Fechadas):**")
            st.dataframe(resumo_analistas_view, use_container_width=True, hide_index=True)
        else:
            st.warning("Sem dados de conversas fechadas para calcular a taxa ou o atributo 'Motivo de Contato' não existe.")
            
        st.divider()
        
        st.subheader("Volume de Conversas")
        vol = df['Atendente'].value_counts().reset_index()
        vol.columns = ['Agente', 'Volume']
        st.plotly_chart(px.bar(vol, x='Agente', y='Volume', text='Volume', height=500), use_container_width=True)

    if aba_selecionada == "🔀 Cruzamentos":
        st.header("Cruzamentos")

        CORES_CRUZ = ["#4C51BF", "#F6AD55", "#38B2AC", "#E53E3E", "#9F7AEA", "#ED64A6", "#48BB78", "#4299E1"]
        COR_OUTROS = "#CBD5E0"

        def nome_curto(nome):
            """Mostra só a última parte do motivo ("App > Sincronização > Itens pendentes" -> "Itens pendentes")."""
            nome = str(nome)
            return nome.split(">")[-1].strip() if ">" in nome else nome

        def rotulos_curtos(valores):
            """Nome curto para o eixo; se dois motivos ficarem com o mesmo nome curto, usa o nome completo."""
            valores = list(valores)
            curtos = {v: nome_curto(v) for v in valores}
            repetidos = {c for c in curtos.values() if list(curtos.values()).count(c) > 1}
            return {v: (v if curtos[v] in repetidos else curtos[v]) for v in valores}

        def plot_stack(df_in, x_col, color_col, title, limit=10, ordem_cor=None, modo="Quantidade", max_cores=6):
            top_n = df_in[x_col].value_counts().head(limit).index.tolist()
            d = df_in[df_in[x_col].isin(top_n)].copy()
            d[color_col] = d[color_col].astype(str)

            # Só as categorias mais comuns ganham cor própria; o resto vira "Outros"
            if ordem_cor:
                ordem = [str(c) for c in ordem_cor if str(c) in set(d[color_col])]
                if len(ordem) > max_cores + 2:
                    principais = d[color_col].value_counts().head(max_cores).index
                    ordem = [c for c in ordem if c in principais]
            else:
                ordem = d[color_col].value_counts().head(max_cores).index.tolist()
            d[color_col] = d[color_col].where(d[color_col].isin(ordem), "Outros")
            if (d[color_col] == "Outros").any():
                ordem = ordem + ["Outros"]

            g = d.groupby([x_col, color_col]).size().reset_index(name="Qtd")
            g["Total"] = g.groupby(x_col)["Qtd"].transform("sum")
            g["Pct"] = g["Qtd"] / g["Total"] * 100
            g["Rótulo"] = g["Pct"].apply(lambda v: f"{v:.0f}%" if v >= 8 else "")
            mapa = rotulos_curtos(top_n)
            g["Eixo"] = g[x_col].map(mapa)

            x_val = "Pct" if modo == "%" else "Qtd"
            ordem_eixo = [mapa[v] for v in reversed(top_n)]  # maior volume em cima
            cores = {c: CORES_CRUZ[i % len(CORES_CRUZ)] for i, c in enumerate([c for c in ordem if c != "Outros"])}
            cores["Outros"] = COR_OUTROS

            f = px.bar(
                g, y="Eixo", x=x_val, color=color_col, text="Rótulo", orientation="h",
                title=title, height=max(320, len(top_n) * 35 + 140),
                category_orders={color_col: ordem, "Eixo": ordem_eixo},
                color_discrete_map=cores,
                custom_data=[x_col, color_col, "Qtd", "Pct"],
            )
            f.update_traces(
                textposition="inside", insidetextanchor="middle",
                hovertemplate="<b>%{customdata[0]}</b><br>%{customdata[1]}: %{customdata[2]} conversa(s) (%{customdata[3]:.0f}%)<extra></extra>",
            )
            # Total de conversas no fim de cada barra
            totais = g.groupby("Eixo")[["Total"]].first().reset_index()
            for _, r in totais.iterrows():
                f.add_annotation(x=100 if modo == "%" else r["Total"], y=r["Eixo"], text=f" {int(r['Total'])}",
                                 showarrow=False, xanchor="left", font=dict(size=12, color="#4A5568"))
            f.update_layout(
                legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="left", x=0, title_text=""),
                margin=dict(t=90, r=50), yaxis_title="", xaxis_title="% das conversas" if modo == "%" else "Conversas",
                bargap=0.25,
            )
            if modo == "%":
                f.update_xaxes(range=[0, 108], ticksuffix="%")
            return f

        # --- Prepara as bases de cada cruzamento ---
        col_m1, col_m2 = "Motivo de Contato", "Motivo 2 (Se houver)"
        col_versao, col_tam, col_seg = "Versão do aplicativo", "Tamanho da Empresa", "Segmento da Empresa"

        opcoes = {}
        if col_m1 in df.columns and "Status do atendimento" in df.columns:
            opcoes["1. Status por Motivo"] = "status_motivo"
        if col_m1 in df.columns and "Tipo de Atendimento" in df.columns:
            opcoes["2. Tipo de atendimento por Motivo"] = "tipo_motivo"
        if "Tipo de Atendimento" in df.columns and "Status do atendimento" in df.columns:
            opcoes["3. Status por Tipo de atendimento"] = "status_tipo"
        if col_versao in df.columns and (col_m1 in df.columns or col_m2 in df.columns):
            opcoes["4. Versão do App por Motivo"] = "versao"
        if col_tam in df.columns and col_m1 in df.columns:
            opcoes["5. Tamanho da Empresa por Motivo"] = "tamanho"
        if col_seg in df.columns and col_m1 in df.columns:
            opcoes["6. Segmento da Empresa por Motivo"] = "segmento"
        if col_m1 in df.columns and col_m2 in df.columns:
            opcoes["🔍 Investigação de Motivos (1 vs 2)"] = "investigacao"

        if not opcoes:
            st.info("Não há atributos suficientes neste período para montar os cruzamentos.")
        else:
            c1, c2, c3 = st.columns([2, 2, 1])
            with c1:
                escolha = st.selectbox("Cruzamento:", list(opcoes.keys()), key="sel_cruz")
            tipo = opcoes[escolha]
            if tipo != "investigacao":
                with c2:
                    qtd_cross = st.slider("Quantidade de itens:", 5, 50, 10, key="slider_cross")
                with c3:
                    modo = st.radio("Mostrar em:", ["Quantidade", "%"], horizontal=True, key="modo_cross",
                                    help="Em %, todas as barras ficam do mesmo tamanho: bom para comparar a proporção entre itens com volumes diferentes.")
                st.caption("O número no fim de cada barra é o total de conversas. O % só aparece nas fatias com 8% ou mais; "
                           "passe o mouse para ver o nome completo e os valores de qualquer fatia. Só as 6 categorias mais comuns "
                           "ganham cor própria, e as demais aparecem como **Outros**, em cinza.")

            if tipo == "status_motivo":
                st.plotly_chart(plot_stack(df.dropna(subset=[col_m1, "Status do atendimento"]), col_m1, "Status do atendimento",
                                           escolha, qtd_cross, modo=modo), use_container_width=True)

            elif tipo == "tipo_motivo":
                st.plotly_chart(plot_stack(df.dropna(subset=[col_m1, "Tipo de Atendimento"]), col_m1, "Tipo de Atendimento",
                                           escolha, qtd_cross, modo=modo), use_container_width=True)

            elif tipo == "status_tipo":
                st.plotly_chart(plot_stack(df.dropna(subset=["Tipo de Atendimento", "Status do atendimento"]), "Tipo de Atendimento",
                                           "Status do atendimento", escolha, qtd_cross, modo=modo), use_container_width=True)

            elif tipo == "versao":
                # Cada motivo conta separado: uma conversa com dois motivos entra uma vez em cada um
                base_v = df.dropna(subset=[col_versao]).copy()
                partes = []
                for col in [col_m1, col_m2]:
                    if col in base_v.columns:
                        partes.append(base_v[["ID", col_versao, col]].rename(columns={col: "Motivo"}))
                df_v = pd.concat(partes).dropna(subset=["Motivo"]).drop_duplicates(subset=["ID", "Motivo"])
                if df_v.empty:
                    st.info("Não há conversas no período com a versão do app e pelo menos um motivo preenchido.")
                else:
                    st.plotly_chart(plot_stack(df_v, "Motivo", col_versao, escolha, qtd_cross, modo=modo), use_container_width=True)
                    st.caption("Uma conversa com Motivo 1 e Motivo 2 conta uma vez em cada motivo.")

            elif tipo in ("tamanho", "segmento"):
                col_attr = col_tam if tipo == "tamanho" else col_seg
                base_a = df.dropna(subset=[col_m1])
                base_a = base_a[base_a[col_attr] != "Sem informação"]
                if base_a.empty:
                    st.info("Não há conversas com motivo e esse atributo da empresa preenchidos.")
                else:
                    ordem_attr = ordenar_faixas(base_a[col_attr].unique()) if tipo == "tamanho" else sorted(base_a[col_attr].astype(str).unique())
                    st.plotly_chart(plot_stack(base_a, col_m1, col_attr, escolha, qtd_cross, ordem_cor=ordem_attr, modo=modo),
                                    use_container_width=True)

                    # Visão normalizada: % dos contatos de cada faixa/segmento que vão para cada motivo
                    top_mot = base_a[col_m1].value_counts().head(qtd_cross).index.tolist()
                    sub = base_a[base_a[col_m1].isin(top_mot)]
                    tab = pd.crosstab(sub[col_m1], sub[col_attr], normalize="columns") * 100
                    tab = tab.reindex(index=top_mot, columns=ordem_attr, fill_value=0)
                    tab.index = [rotulos_curtos(top_mot)[m] for m in tab.index]
                    nome_attr = "faixa de tamanho" if tipo == "tamanho" else "segmento"
                    fig_heat = px.imshow(tab, text_auto=".0f", aspect="auto", color_continuous_scale="Blues",
                                         labels=dict(color=f"% do {nome_attr}"),
                                         height=max(320, len(top_mot) * 32 + 140),
                                         title=f"Peso de cada motivo dentro de cada {nome_attr} (%)")
                    fig_heat.update_layout(yaxis_title="", xaxis_title="")
                    st.plotly_chart(fig_heat, use_container_width=True)
                    st.caption(f"Conversas por {nome_attr}: " + " | ".join(
                        f"{v}: {(base_a[col_attr].astype(str) == str(v)).sum()}" for v in ordem_attr))

            elif tipo == "investigacao":
                df_mots = df.dropna(subset=[col_m1, col_m2])
                if df_mots.empty:
                    st.info("Não há conversas no período filtrado que tenham os dois motivos preenchidos ao mesmo tempo.")
                else:
                    c_dir1, c_dir2 = st.columns([1, 2])
                    with c_dir1:
                        direcao = st.radio("Analisar a partir do:", ["Motivo Principal", "Motivo 2 (Secundário)"])
                    col_origem = col_m1 if "Principal" in direcao else col_m2
                    col_destino = col_m2 if "Principal" in direcao else col_m1
                    with c_dir2:
                        motivo_selecionado = st.selectbox(f"Selecione um {col_origem} para investigar:",
                                                          sorted(df_mots[col_origem].unique()))

                    resumo_foco = df_mots[df_mots[col_origem] == motivo_selecionado][col_destino].value_counts().reset_index()
                    resumo_foco.columns = [col_destino, "Quantidade"]
                    total_foco = resumo_foco["Quantidade"].sum()
                    resumo_foco["Label"] = resumo_foco["Quantidade"].astype(str) + " (" + (resumo_foco["Quantidade"] / total_foco * 100).round(0).astype(int).astype(str) + "%)"
                    mapa_f = rotulos_curtos(resumo_foco[col_destino])
                    resumo_foco["Eixo"] = resumo_foco[col_destino].map(mapa_f)

                    fig_foco = px.bar(
                        resumo_foco, y="Eixo", x="Quantidade", orientation="h", text="Label",
                        title=f"Quando o {col_origem} é '{nome_curto(motivo_selecionado)}', o outro motivo é:",
                        height=max(320, len(resumo_foco) * 35 + 120),
                        color_discrete_sequence=["#4C51BF"], custom_data=[col_destino],
                    )
                    fig_foco.update_traces(textposition="outside", cliponaxis=False,
                                           hovertemplate="<b>%{customdata[0]}</b><br>%{x} conversa(s)<extra></extra>")
                    fig_foco.update_layout(yaxis={"categoryorder": "total ascending"}, yaxis_title="", xaxis_title="Conversas",
                                           margin=dict(r=80))
                    st.plotly_chart(fig_foco, use_container_width=True)

    if aba_selecionada == "🔗 Top Motivos":
        col_m1, col_m2 = "Motivo de Contato", "Motivo 2 (Se houver)"
        if col_m1 in df.columns and col_m2 in df.columns:
            qtd_top = st.slider("Quantidade de Motivos no Ranking:", 5, 50, 10)
            rank = pd.concat([df[col_m1], df[col_m2]]).value_counts().reset_index()
            rank.columns = ["Motivo", "Total"]
            rank_cut = rank.head(qtd_top)
            total_abs = rank["Total"].sum()
            rank_cut["Label"] = rank_cut["Total"].apply(lambda x: f"{x} ({(x/total_abs*100):.1f}%)")
            h_mot = max(600, qtd_top*50)

            fig_glob = px.bar(rank_cut, x="Total", y="Motivo", orientation='h', text="Label", title=f"Top {qtd_top} Motivos de Contato", height=h_mot)
            fig_glob.update_layout(yaxis={'categoryorder':'total ascending'})
            st.plotly_chart(fig_glob, use_container_width=True)
            
            with st.expander("Ver lista completa"):
                st.dataframe(rank, use_container_width=True)

    if aba_selecionada == "⏱️ SLA":
        st.header("Análise de Tempo")
        st.caption(
            "Considera só as **conversas fechadas**. Quando a conversa teve ticket de **Tecnologia N2**, "
            "o tempo total é dividido em **Atendimento** (com o analista) e **Tecnologia** (enquanto o ticket estava aberto)."
        )

        filtro_ticket = st.radio(
            "Conversas:",
            ["Todas", "Sem ticket de Tecnologia", "Com ticket de Tecnologia"],
            horizontal=True
        )

        # Base: conversas fechadas com tempo de resolução
        col_total = "Tempo Resolução (seg)"
        df_t = df.copy()
        if "Estado" in df_t.columns:
            df_t = df_t[df_t["Estado"] == "Fechada"]
        df_t = df_t.dropna(subset=[col_total])
        df_t = df_t[df_t["Situação do Ticket"] != "Sem dados do ticket"] if "Situação do Ticket" in df_t.columns else df_t

        if "Ticket Tecnologia" in df_t.columns:
            if filtro_ticket == "Sem ticket de Tecnologia":
                df_t = df_t[df_t["Ticket Tecnologia"] == "Não"]
            elif filtro_ticket == "Com ticket de Tecnologia":
                df_t = df_t[df_t["Ticket Tecnologia"] == "Sim"]

        if df_t.empty:
            st.warning("Sem conversas fechadas com tempo de resolução para este filtro.")
        else:
            # Tempo total = Atendimento + Tecnologia (sem ticket de Tecnologia, a parte da Tecnologia é zero)
            df_t["_total"] = df_t[col_total]
            df_t["_tec"] = df_t["Tempo com Tecnologia (seg)"].fillna(0) if "Tempo com Tecnologia (seg)" in df_t.columns else 0
            df_t["_tec"] = df_t[["_tec", "_total"]].min(axis=1)
            df_t["_atend"] = df_t["_total"] - df_t["_tec"]
            df_t["_tem_tec"] = df_t["Ticket Tecnologia"].eq("Sim") if "Ticket Tecnologia" in df_t.columns else False

            # --- Números gerais ---
            k1, k2, k3, k4 = st.columns(4)
            k1.metric("Conversas fechadas", len(df_t))
            k2.metric("Tempo médio total", format_sla_string(df_t["_total"].mean()))
            k3.metric("Tempo médio no Atendimento", format_sla_string(df_t["_atend"].mean()))
            com_tec = df_t[df_t["_tem_tec"]]
            k4.metric("Tempo médio com Tecnologia", format_sla_string(com_tec["_tec"].mean()) if not com_tec.empty else "-",
                      help=f"Média só das {len(com_tec)} conversa(s) que tiveram ticket de Tecnologia.")

            st.divider()

            # --- Motivos mais demorados ---
            st.subheader("🐢 Motivos mais demorados para finalizar")
            if "Motivo de Contato" not in df_t.columns or df_t["Motivo de Contato"].dropna().empty:
                st.info("Não há conversas com Motivo de Contato preenchido neste filtro.")
            else:
                qtd_sla = st.slider("Quantidade de motivos:", 5, 50, 10, key="slider_sla")
                base_mot = df_t.dropna(subset=["Motivo de Contato"])

                resumo = base_mot.groupby("Motivo de Contato").agg(
                    Conversas=("ID", "count"),
                    Com_Tecnologia=("_tem_tec", "sum"),
                    Total_medio=("_total", "mean"),
                    Atend_medio=("_atend", "mean"),
                    Tec_media_geral=("_tec", "mean"),
                ).reset_index()
                # Tempo com Tecnologia só das conversas do motivo que tiveram ticket
                tec_com_ticket = base_mot[base_mot["_tem_tec"]].groupby("Motivo de Contato")["_tec"].mean()
                resumo["Tec_media_ticket"] = resumo["Motivo de Contato"].map(tec_com_ticket)

                top = resumo.sort_values("Total_medio", ascending=False).head(qtd_sla)

                # Gráfico: uma barra por motivo, dividida em Atendimento + Tecnologia (médias)
                graf = top.melt(id_vars=["Motivo de Contato", "Total_medio"],
                                value_vars=["Atend_medio", "Tec_media_geral"],
                                var_name="Parte", value_name="Segundos")
                graf["Parte"] = graf["Parte"].map({"Atend_medio": "Atendimento", "Tec_media_geral": "Tecnologia"})
                graf["Label"] = graf["Segundos"].apply(lambda v: format_sla_string(v) if v and v > 0 else "")
                ordem = top.sort_values("Total_medio", ascending=True)["Motivo de Contato"].tolist()

                fig_m = px.bar(
                    graf, y="Motivo de Contato", x="Segundos", color="Parte", orientation="h", text="Label",
                    color_discrete_map={"Atendimento": "#4C51BF", "Tecnologia": "#F6AD55"},
                    category_orders={"Parte": ["Atendimento", "Tecnologia"]},
                    height=max(450, len(top) * 55),
                    title=f"Top {len(top)} motivos: tempo médio até finalizar",
                )
                fig_m.update_layout(yaxis={"categoryorder": "array", "categoryarray": ordem},
                                    legend_title_text="", barmode="stack")
                fig_m.update_xaxes(showticklabels=False, title="")
                fig_m.update_traces(hovertemplate="%{y}<br>%{fullData.name}: %{text}<extra></extra>")
                st.plotly_chart(fig_m, use_container_width=True)
                st.caption("A barra inteira é o tempo médio total do motivo. A parte laranja é a média do tempo com a Tecnologia, "
                           "considerando todas as conversas do motivo (as sem ticket contam como zero).")

                # Tabela por motivo
                tabela = top.copy()
                tabela["Tempo médio total"] = tabela["Total_medio"].apply(format_sla_string)
                tabela["No Atendimento"] = tabela["Atend_medio"].apply(format_sla_string)
                tabela["Com Tecnologia (só conversas com ticket)"] = tabela["Tec_media_ticket"].apply(
                    lambda v: format_sla_string(v) if pd.notna(v) else "-")
                tabela["Com ticket de Tecnologia"] = tabela.apply(
                    lambda r: f"{int(r['Com_Tecnologia'])} de {int(r['Conversas'])}", axis=1)
                st.dataframe(
                    tabela[["Motivo de Contato", "Conversas", "Com ticket de Tecnologia", "Tempo médio total",
                            "No Atendimento", "Com Tecnologia (só conversas com ticket)"]],
                    use_container_width=True, hide_index=True
                )

                # Conversas de um motivo, para conferir o tempo de cada chamado
                st.markdown("##### 🔎 Ver as conversas de um motivo")
                motivo_det = st.selectbox("Motivo:", top["Motivo de Contato"].tolist(), key="sel_motivo_sla")
                det = base_mot[base_mot["Motivo de Contato"] == motivo_det].sort_values("_total", ascending=False).copy()
                det["Tempo total"] = det["_total"].apply(format_sla_string)
                det["No Atendimento"] = det["_atend"].apply(format_sla_string)
                det["Com Tecnologia"] = det.apply(lambda r: format_sla_string(r["_tec"]) if r["_tem_tec"] else "-", axis=1)
                cols_det = ["Data", "Atendente", "Empresa", "Tempo total", "No Atendimento", "Com Tecnologia", "ID do Ticket", "Link"]
                cols_det = [c for c in cols_det if c in det.columns]
                st.dataframe(det[cols_det], use_container_width=True, hide_index=True,
                             column_config={"Link": st.column_config.LinkColumn("Link", display_text="🔗 Abrir")})

            st.divider()

            # --- Velocidade por analista (só o tempo do Atendimento) ---
            st.subheader("⚡ Tempo médio no Atendimento por analista")
            tag = df_t.groupby("Atendente")["_atend"].mean().reset_index().sort_values("_atend")
            tag["Label"] = tag["_atend"].apply(format_sla_string)
            f_tag = px.bar(tag, x="_atend", y="Atendente", text="Label", orientation='h',
                           height=max(450, len(tag) * 50), color_discrete_sequence=["#4C51BF"])
            f_tag.update_xaxes(showticklabels=False, title="")
            f_tag.update_yaxes(title="")
            st.plotly_chart(f_tag, use_container_width=True)
            st.caption("Desconta o tempo em que a conversa estava com ticket de Tecnologia aberto.")

    if aba_selecionada == "📋 Dados":
        with st.form("form_filtros_tabela"):
            st.write("🔍 Filtros da Pesquisa")
                
            # Dividindo os filtros em duas linhas para não amontoar
            c_eq, c1, c2, c3, c4 = st.columns(5)
            c5, c6, c_emp, c_tam, c_seg, c_varias = st.columns(6)
                
            with c_eq:
                equipes_unicas = sorted(df["Equipe"].astype(str).unique())
                sel_equipes = st.multiselect("🏢 Equipe (ID):", equipes_unicas)
                    
            with c1:
                agentes_unicos = sorted(df["Atendente"].astype(str).unique())
                sel_agentes = st.multiselect("👤 Analista:", agentes_unicos)
                    
            with c2:
                if "Tipo de Atendimento" in df.columns:
                    tipos_unicos = sorted(df["Tipo de Atendimento"].dropna().astype(str).unique())
                    sel_tipos = st.multiselect("💬 Tipo:", tipos_unicos)
                else:
                    sel_tipos = []
                        
            with c3:
                opcoes_motivo = set()
                if "Motivo de Contato" in df.columns:
                    opcoes_motivo.update(df["Motivo de Contato"].dropna().astype(str).unique())
                if "Motivo 2 (Se houver)" in df.columns:
                    opcoes_motivo.update(df["Motivo 2 (Se houver)"].dropna().astype(str).unique())
                    
                if opcoes_motivo:
                    sel_motivos = st.multiselect("🎯 Motivo:", sorted(list(opcoes_motivo)))
                else:
                    sel_motivos = []
                        
            with c4:
                if "Status do atendimento" in df.columns:
                    status_unicos = sorted(df["Status do atendimento"].dropna().astype(str).unique())
                    sel_status = st.multiselect("🚦 Status:", status_unicos)
                else:
                    sel_status = []
    
            with c5:
                sel_tem_ticket = st.multiselect("🎫 Tem Ticket?", ["Sim", "Não"])
    
            with c6:
                if "Versão do aplicativo" in df.columns:
                    versoes_unicas = sorted(df["Versão do aplicativo"].dropna().astype(str).unique())
                    sel_versao = st.multiselect("📱 Versão:", versoes_unicas)
                else:
                    sel_versao = []
                        
            with c_emp:
                empresas_unicas = sorted(df["Empresa"].astype(str).unique())
                sel_empresa = st.multiselect("🏢 Empresa:", empresas_unicas)
                    
            with c_tam:
                tamanhos_unicos = sorted(df["Tamanho da Empresa"].astype(str).unique())
                sel_tamanho = st.multiselect("📏 Tamanho:", tamanhos_unicos)

            with c_seg:
                segmentos_unicos = sorted(df["Segmento da Empresa"].astype(str).unique()) if "Segmento da Empresa" in df.columns else []
                sel_segmento = st.multiselect("🏷️ Segmento:", segmentos_unicos)

            with c_varias:
                sel_varias = st.multiselect("🏢 Várias empresas?", ["Sim", "Não"])

            c_role, c_member, c_tec, c_tipo = st.columns(4)
            with c_role:
                roles_unicos = sorted(df["Tipo de Contato"].astype(str).unique()) if "Tipo de Contato" in df.columns else []
                sel_role = st.multiselect("🙋 Tipo de Contato (user/lead):", roles_unicos)
            with c_member:
                members_unicos = sorted(df["Papel do Usuário"].astype(str).unique()) if "Papel do Usuário" in df.columns else []
                sel_member = st.multiselect("🔑 Papel do Usuário (admin/member...):", members_unicos)
            with c_tec:
                sel_tec = st.multiselect("🛠️ Ticket de Tecnologia?", ["Sim", "Não"])
            with c_tipo:
                tipos_tk = sorted({t.strip() for v in df.get("Tipos de Ticket", pd.Series(dtype=str)).dropna().astype(str)
                                   for t in v.split(",") if t.strip() and t.strip() != "-"})
                sel_tipo_tk = st.multiselect("🎫 Tipo de Ticket:", tipos_tk)

            aplicar = st.form_submit_button("Aplicar Filtros")
    
        df_view = df.copy()
        
        # Nova regra para aplicar o filtro da equipe
        if sel_equipes:
            df_view = df_view[df_view["Equipe"].isin(sel_equipes)]
            
        if sel_agentes:
            df_view = df_view[df_view["Atendente"].isin(sel_agentes)]
            
        if sel_tipos:
            df_view = df_view[df_view["Tipo de Atendimento"].isin(sel_tipos)]
            
        if sel_motivos:
            condicao1 = df_view["Motivo de Contato"].isin(sel_motivos) if "Motivo de Contato" in df_view.columns else pd.Series(False, index=df_view.index)
            condicao2 = df_view["Motivo 2 (Se houver)"].isin(sel_motivos) if "Motivo 2 (Se houver)" in df_view.columns else pd.Series(False, index=df_view.index)
            df_view = df_view[condicao1 | condicao2]
            
        if sel_status:
            df_view = df_view[df_view["Status do atendimento"].isin(sel_status)]

        # Aplica o filtro de ticket
        if sel_tem_ticket:
            df_view = df_view[df_view["Ticket Backoffice"].isin(sel_tem_ticket)]
        
        if sel_versao:
            df_view = df_view[df_view["Versão do aplicativo"].isin(sel_versao)]

        if sel_empresa:
            df_view = df_view[df_view["Empresa"].isin(sel_empresa)]
            
        if sel_tamanho:
            df_view = df_view[df_view["Tamanho da Empresa"].isin(sel_tamanho)]

        if sel_segmento:
            df_view = df_view[df_view["Segmento da Empresa"].astype(str).isin(sel_segmento)]

        if sel_varias and "Várias Empresas?" in df_view.columns:
            df_view = df_view[df_view["Várias Empresas?"].isin(sel_varias)]

        if sel_role:
            df_view = df_view[df_view["Tipo de Contato"].astype(str).isin(sel_role)]

        if sel_member:
            df_view = df_view[df_view["Papel do Usuário"].astype(str).isin(sel_member)]

        if sel_tec and "Ticket Tecnologia" in df_view.columns:
            df_view = df_view[df_view["Ticket Tecnologia"].isin(sel_tec)]

        if sel_tipo_tk and "Tipos de Ticket" in df_view.columns:
            df_view = df_view[df_view["Tipos de Ticket"].astype(str).apply(
                lambda v: any(t.strip() in sel_tipo_tk for t in v.split(",")))]

        c_resumo, c_botao = st.columns([4, 1])
        
        with c_resumo:
            st.caption(f"Exibindo **{len(df_view)}** conversas após os filtros.")
            
        with c_botao:
            excel = gerar_excel_multias(df_view, cols_usuario)
            st.download_button("📥 Baixar Excel", data=excel, file_name="relatorio_filtrado.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", type="primary", use_container_width=True)
        
        cols_display = ["ID", "Data", "Estado", "Equipe", "Atendente", "E-mail", "Tipo de Contato", "Papel do Usuário", "Empresa", "Tamanho da Empresa", "Segmento da Empresa", "Fonte Porte/Segmento", "Várias Empresas?", "Empresas Vinculadas (porte)", "Link", "Tempo Resolução", "Tempo Atendimento", "Tempo com Tecnologia", "Espera após Ticket", "Ticket Backoffice", "ID do Ticket", "Tipos de Ticket", "Ticket Tecnologia", "Situação do Ticket"] + cols_usuario
        cols_existentes = [c for c in cols_display if c in df_view.columns]
        
        # Exibe a tabela filtrada
        st.dataframe(
            df_view[cols_existentes], 
            use_container_width=True, 
            hide_index=True,
            column_config={
                "Link": st.column_config.LinkColumn("Link", display_text="🔗 Abrir Conversa")
            }
        )
        
        st.divider()
        
        # Área de Análise com Inteligência Artificial
        st.subheader("🤖 Analisar Conversa com IA")
        st.write("Copie o ID de uma conversa da tabela acima e cole aqui para gerar um resumo inteligente.")
        
        col_id, col_btn = st.columns([2, 1])
        with col_id:
            ticket_id_input = st.text_input("ID da Conversa:")
        
        with col_btn:
            # Espaçamento para alinhar o botão com o campo de texto
            st.markdown("<br>", unsafe_allow_html=True)
            analisar_btn = st.button("Gerar Análise", type="primary", use_container_width=True)
            
        if analisar_btn and ticket_id_input:
            with st.spinner("Lendo histórico e chamando a IA..."):
                texto_ticket = ler_conversa_completa(ticket_id_input)
                
                if not texto_ticket:
                    st.error("Não foi possível ler o histórico dessa conversa. Verifique o ID.")
                else:
                    prompt = f"""Extraia as 8 informações solicitadas desta conversa de suporte. 
    Não adicione nenhum texto além das respostas.

    Conversa:
    {texto_ticket}

    Responda EXATAMENTE com este formato, linha por linha:
    * 🎯 **Motivo do contato:** [preencha aqui]
    * 📌 **Quantos problemas relatados:** [preencha aqui]
    * 💭 **Principais dúvidas ou reclamações:** [preencha aqui]
    * 🛠️ **Ação do agente:** [preencha aqui]
    * 📞 **Finalizada por falta de contato?:** [preencha aqui]
    * 🤖 **Potencial para automação por bot?:** [preencha aqui]
    * 🚨 **Nível de criticidade:** [preencha aqui]
    * 💡 **Oportunidade de melhoria:** [preencha aqui]"""

                    resposta = chamar_gemini_seguro(prompt)
                    
                    # A tesoura ajustada para o novo formato com asterisco
                    if "**Motivo do contato:**" in resposta:
                        resposta = "* 🎯 **Motivo do contato:**" + resposta.split("**Motivo do contato:**")[-1]
                    
                    # Truque para forçar a quebra de linha e não deixar o texto grudado
                    resposta = resposta.replace('\n', '\n\n')
                    
                    st.success(f"Análise concluída para o ticket #{ticket_id_input}")
                    with st.expander("Ver Resultado da Análise", expanded=True):
                        st.info(resposta)
