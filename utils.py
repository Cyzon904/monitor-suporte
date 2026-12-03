import streamlit as st
import requests
import time
import pymongo
import datetime
import extra_streamlit_components as stx
from zoneinfo import ZoneInfo

# Fuso oficial dos relatórios. O servidor do Streamlit Cloud roda em UTC,
# então toda conversão de data precisa passar por aqui.
FUSO_BR = ZoneInfo("America/Sao_Paulo")

def periodo_em_timestamps(data_inicio, data_fim):
    """Converte as datas escolhidas na tela em timestamps do dia inteiro no horário de Brasília
    (00:00:00 do início até 23:59:59 do fim)."""
    inicio = datetime.datetime.combine(data_inicio, datetime.time.min, FUSO_BR)
    fim_exclusivo = datetime.datetime.combine(data_fim + datetime.timedelta(days=1), datetime.time.min, FUSO_BR)
    return int(inicio.timestamp()), int(fim_exclusivo.timestamp()) - 1

def hoje_br():
    """Data de hoje no horário de Brasília (no servidor, depois das 21h já seria amanhã)."""
    return datetime.datetime.now(FUSO_BR).date()

def get_cookie_manager():
    return stx.CookieManager(key="auth_cookie_manager")

def check_password():
    """Gerencia a autenticacao via secrets e guarda a sessao em Cookies."""
    if "APP_PASSWORD" not in st.secrets:
        st.error("ERRO: Configure 'APP_PASSWORD' no ficheiro .streamlit/secrets.toml")
        return False

    cookie_manager = get_cookie_manager()
    st.session_state["_cookie_manager"] = cookie_manager
    senha_correta = st.secrets["APP_PASSWORD"]

    # NOVO: Proteção contra o "Cookie Fantasma" no momento do Logout
    if st.session_state.get("logout_requested", False):
        cookie_val = None # Ignora o cookie residual do navegador
    else:
        cookie_val = cookie_manager.get(cookie="monitor_auth")

    if cookie_val == senha_correta:
        return True

    def password_entered():
        senha_digitada = st.session_state.get("password", "")
        
        if senha_digitada == senha_correta:
            st.session_state["password_correct"] = True
            
            # NOVO: Limpa a flag de logout quando o usuário faz um novo login
            st.session_state["logout_requested"] = False 
            
            validade = datetime.datetime.now() + datetime.timedelta(days=30)
            cookie_manager.set("monitor_auth", senha_correta, expires_at=validade)
            
            if "password" in st.session_state:
                del st.session_state["password"]
        else:
            st.session_state["password_correct"] = False

    if st.session_state.get("password_correct", False):
        return True

    st.text_input(
        "🔒 Digite a senha de acesso:", 
        type="password",
        on_change=password_entered,
        key="password"
    )
    
    if "password_correct" in st.session_state and not st.session_state["password_correct"]:
        st.error("😕 Senha incorreta.")
        
    return False

def logout_button():
    """Desenha um botão de sair na barra lateral"""
    st.sidebar.markdown("---") 
    
    if st.sidebar.button("🚪 Sair do Sistema"):
        if "_cookie_manager" in st.session_state:
            st.session_state["_cookie_manager"].delete("monitor_auth")
        
        st.session_state["password_correct"] = False
        
        # NOVO: Ativa a flag para forçar o sistema a ignorar o cookie na próxima leitura
        st.session_state["logout_requested"] = True
        
        st.rerun()

# ==========================================
# FUNÇÕES DE API E INTEGRAÇÕES
# ==========================================

def make_api_request(method, url, json=None, params=None, max_retries=3):
    """
    Faz chamadas API seguras respeitando o Rate Limit do Intercom.
    Usa o header 'X-RateLimit-Reset' para espera inteligente.
    Se o Intercom disser "PARE" (Erro 429), aguardamos o tempo certo em vez de insistir.
    """
    token = st.secrets.get("INTERCOM_TOKEN", "")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json"
    }
    
    for attempt in range(max_retries):
        try:
            if method.upper() == "POST":
                response = requests.post(url, json=json, params=params, headers=headers)
            else:
                response = requests.get(url, params=params, headers=headers)
            
            if response.status_code == 200:
                return response.json()
            elif response.status_code == 429:
                reset_time = response.headers.get("X-RateLimit-Reset")
                
                if reset_time:
                    try:
                        wait_seconds = int(reset_time) - int(time.time()) + 1
                    except ValueError:
                        wait_seconds = (2 ** attempt) + 1
                else:
                    wait_seconds = (2 ** attempt) + 1
                
                wait_seconds = max(1, wait_seconds)
                st.toast(f"⏳ API cheia. Aguardando {wait_seconds}s para o reset...", icon="🛑")
                time.sleep(wait_seconds)
                continue
            
            else:
                print(f"Erro API {response.status_code}: {response.text}")
                return None
                
        except Exception as e:
            print(f"Erro de Conexao: {e}")
            return None
            
    st.error("Falha na conexao com a API apos varias tentativas.")
    return None

def send_slack_alert(message):
    """Envia notificacao para o Slack se o webhook estiver configurado."""
    webhook = st.secrets.get("SLACK_WEBHOOK")
    
    if not webhook:
        print("❌ ERRO: Webhook do Slack nao encontrado nos secrets.") 
        return

    payload = {"text": message}
    
    try:
        requests.post(webhook, json=payload)
    except Exception as e:
        print(f"Erro ao enviar alerta Slack: {e}")

# ==========================================
# FUNÇÕES DE BANCO DE DADOS (MONGO)
# ==========================================

@st.cache_resource
def init_mongo_connection():
    """Conecta ao MongoDB Atlas usando a URI dos secrets."""
    try:
        uri = st.secrets["MONGO_URI"]
        client = pymongo.MongoClient(uri)
        client.admin.command('ping')
        return client
    except Exception as e:
        st.error(f"Erro ao conectar no MongoDB: {e}")
        return None

def salvar_lote_tickets_mongo(lista_tickets):
    """Salva/Atualiza uma lista de tickets no MongoDB."""
    client = init_mongo_connection()
    if not client: return 0
    
    db = client["suporte_db"]
    collection = db["tickets"]
    
    operacoes = []
    for ticket in lista_tickets:
        op = pymongo.UpdateOne(
            {"id": ticket["id"]}, 
            {"$set": ticket}, 
            upsert=True
        )
        operacoes.append(op)
    
    if operacoes:
        resultado = collection.bulk_write(operacoes)
        return resultado.upserted_count + resultado.modified_count
    return 0

def carregar_tickets_mongo(termo_busca=None):
    """
    Traz tickets. Se termo_busca for None, traz TODOS.
    """
    client = init_mongo_connection()
    if not client: return []
    
    db = client["suporte_db"]
    collection = db["tickets"]
    
    filtro = {}
    
    if termo_busca and str(termo_busca).strip() != "":
        termo_str = str(termo_busca).strip()
        regex_busca = {"$regex": termo_str, "$options": "i"}
        
        filtro = {
            "$or": [
                {"id_interno": termo_str},
                {"cliente": regex_busca},
                {"autor_nome": regex_busca},
                {"autor_email": regex_busca},
                {"id": termo_str}
            ]
        }
    
    cursor = collection.find(filtro, {"_id": 0}).sort("updated_at", -1).limit(1000)
    return list(cursor)
import streamlit as st
import requests
import time
import datetime
import hmac
import hashlib
import extra_streamlit_components as stx
from zoneinfo import ZoneInfo

# ==========================================
# DATAS E FUSO HORÁRIO
# ==========================================

# Fuso oficial dos relatórios. O servidor do Streamlit Cloud roda em UTC,
# então toda conversão de data precisa passar por aqui.
FUSO_BR = ZoneInfo("America/Sao_Paulo")

def periodo_em_timestamps(data_inicio, data_fim):
    """Converte as datas escolhidas na tela em timestamps do dia inteiro no horário de Brasília
    (00:00:00 do início até 23:59:59 do fim)."""
    inicio = datetime.datetime.combine(data_inicio, datetime.time.min, FUSO_BR)
    fim_exclusivo = datetime.datetime.combine(data_fim + datetime.timedelta(days=1), datetime.time.min, FUSO_BR)
    return int(inicio.timestamp()), int(fim_exclusivo.timestamp()) - 1

def hoje_br():
    """Data de hoje no horário de Brasília (no servidor, depois das 21h já seria amanhã)."""
    return datetime.datetime.now(FUSO_BR).date()

# ==========================================
# EQUIPE DE ATENDIMENTO (lista única para todas as páginas)
# ==========================================

# E-mail -> ID do analista no Intercom (é esse ID que vira o nome na tela).
# None = a pessoa faz parte do time, mas não tem ID cadastrado aqui (não aparece na telefonia).
# Para tirar os e-mails do código, cadastre a mesma lista nos Secrets como [EQUIPE_ATENDIMENTO]
# e ela passa a valer no lugar desta.
_EQUIPE_PADRAO = {
    "rhayslla.junca@produttivo.com.br": "5281911",
    "douglas.david@produttivo.com.br": "5586698",
    "aline.souza@produttivo.com.br": "5717251",
    "heloisa.atm.slv@produttivo.com.br": "7455039",
    "danielle.ghesini@produttivo.com.br": "7628368",
    "jenyffer.souza@produttivo.com.br": "8115775",
    "bruno.braga@produttivo.com.br": "7450383",
    "jessica.zaruvne@produttivo.com.br": "11020708",
    "marcelo.misugi@produttivo.com.br": None,
}

def get_equipe():
    """Devolve {email: id_intercom} do time. Usa os Secrets se existirem, senão a lista acima."""
    try:
        equipe = st.secrets.get("EQUIPE_ATENDIMENTO")
    except Exception:
        equipe = None
    if not equipe:
        equipe = _EQUIPE_PADRAO
    return {
        str(email).strip().lower(): (str(adm_id).strip() if adm_id not in (None, "") else None)
        for email, adm_id in dict(equipe).items()
    }

def get_agentes_telefonia():
    """Só quem tem ID cadastrado: {email: id_intercom}. Usado nas páginas do Aircall."""
    return {email: adm_id for email, adm_id in get_equipe().items() if adm_id}

def get_emails_equipe():
    """Lista de e-mails do time (usada, por exemplo, no filtro 'Aberto por' do N2)."""
    return list(get_equipe().keys())

# ==========================================
# LOGIN
# ==========================================

COOKIE_NOME = "monitor_auth"

def _token_sessao(senha):
    """
    Gera o valor do cookie a partir da senha, sem guardar a senha em si.
    É um HMAC-SHA256: não dá para voltar do token para a senha, e quando a senha
    muda, todos os cookies antigos param de valer (todo mundo precisa logar de novo).
    Se existir COOKIE_SECRET nos Secrets, ele entra como chave extra.
    """
    try:
        segredo_extra = str(st.secrets.get("COOKIE_SECRET", ""))
    except Exception:
        segredo_extra = ""
    chave = (segredo_extra + "|" + senha).encode("utf-8")
    return hmac.new(chave, b"monitor-suporte:sessao:v1", hashlib.sha256).hexdigest()

def get_cookie_manager():
    return stx.CookieManager(key="auth_cookie_manager")

def check_password():
    """Gerencia a autenticacao via secrets e guarda a sessao em Cookies."""
    if "APP_PASSWORD" not in st.secrets:
        st.error("ERRO: Configure 'APP_PASSWORD' no ficheiro .streamlit/secrets.toml")
        return False

    cookie_manager = get_cookie_manager()
    st.session_state["_cookie_manager"] = cookie_manager
    senha_correta = str(st.secrets["APP_PASSWORD"])
    token_correto = _token_sessao(senha_correta)

    # Proteção contra o "Cookie Fantasma" no momento do Logout
    if st.session_state.get("logout_requested", False):
        cookie_val = None # Ignora o cookie residual do navegador
    else:
        cookie_val = cookie_manager.get(cookie=COOKIE_NOME)

    # Comparação em tempo constante. Cookies antigos (que guardavam a senha pura)
    # não batem com o token e a pessoa só precisa digitar a senha uma vez.
    if cookie_val and hmac.compare_digest(str(cookie_val), token_correto):
        return True

    def password_entered():
        senha_digitada = st.session_state.get("password", "")

        if hmac.compare_digest(senha_digitada.encode("utf-8"), senha_correta.encode("utf-8")):
            st.session_state["password_correct"] = True

            # Limpa a flag de logout quando o usuário faz um novo login
            st.session_state["logout_requested"] = False

            validade = datetime.datetime.now() + datetime.timedelta(days=30)
            cookie_manager.set(COOKIE_NOME, token_correto, expires_at=validade)

            if "password" in st.session_state:
                del st.session_state["password"]
        else:
            st.session_state["password_correct"] = False

    if st.session_state.get("password_correct", False):
        return True

    st.text_input(
        "🔒 Digite a senha de acesso:",
        type="password",
        on_change=password_entered,
        key="password"
    )

    if "password_correct" in st.session_state and not st.session_state["password_correct"]:
        st.error("😕 Senha incorreta.")

    return False

def logout_button():
    """Desenha um botão de sair na barra lateral"""
    st.sidebar.markdown("---")

    if st.sidebar.button("🚪 Sair do Sistema"):
        if "_cookie_manager" in st.session_state:
            st.session_state["_cookie_manager"].delete(COOKIE_NOME)

        st.session_state["password_correct"] = False

        # Ativa a flag para forçar o sistema a ignorar o cookie na próxima leitura
        st.session_state["logout_requested"] = True

        st.rerun()

# ==========================================
# FUNÇÕES DE API E INTEGRAÇÕES
# ==========================================

def make_api_request(method, url, json=None, params=None, max_retries=3, token=None):
    """
    Faz chamadas API seguras respeitando o Rate Limit do Intercom.
    Usa o header 'X-RateLimit-Reset' para espera inteligente.
    Se o Intercom disser "PARE" (Erro 429), aguardamos o tempo certo em vez de insistir.
    `token` é opcional: se não vier, usa o INTERCOM_TOKEN dos secrets.
    """
    token = token or st.secrets.get("INTERCOM_TOKEN", "")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json"
    }

    for attempt in range(max_retries):
        try:
            if method.upper() == "POST":
                response = requests.post(url, json=json, params=params, headers=headers, timeout=30)
            else:
                response = requests.get(url, params=params, headers=headers, timeout=30)

            if response.status_code == 200:
                return response.json()
            elif response.status_code == 429:
                reset_time = response.headers.get("X-RateLimit-Reset")

                if reset_time:
                    try:
                        wait_seconds = int(reset_time) - int(time.time()) + 1
                    except ValueError:
                        wait_seconds = (2 ** attempt) + 1
                else:
                    wait_seconds = (2 ** attempt) + 1

                wait_seconds = max(1, wait_seconds)
                st.toast(f"⏳ API cheia. Aguardando {wait_seconds}s para o reset...", icon="🛑")
                time.sleep(wait_seconds)
                continue

            else:
                print(f"Erro API {response.status_code}: {response.text}")
                return None

        except Exception as e:
            print(f"Erro de Conexao: {e}")
            return None

    st.error("Falha na conexao com a API apos varias tentativas.")
    return None

class _RespostaVazia(Exception):
    pass

@st.cache_data(ttl=3600, show_spinner=False)
def _buscar_admins(token):
    data = make_api_request("GET", "https://api.intercom.io/admins", token=token)
    admins = {str(a['id']): a['name'] for a in (data or {}).get('admins', [])}
    if not admins:
        # Erro não entra no cache: assim uma falha momentânea da API não fica guardada por 1 hora
        raise _RespostaVazia()
    return admins

def get_admins_map(token=None):
    """
    {id_admin: nome} de todos os analistas do Intercom.
    Usada por todas as páginas para trocar o ID pelo nome.
    """
    try:
        return _buscar_admins(token)
    except _RespostaVazia:
        return {}

