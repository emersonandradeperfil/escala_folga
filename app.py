"""
API de Operação de Equipes e Escalas - escala_db (Flask + MongoDB)
Coleções: perfil, ciclos, escalas, solicitacoes, auditoria, feriados
"""

from datetime import date, datetime, timedelta, timezone
from functools import wraps
import os
import re
from bson import ObjectId
from bson.errors import InvalidId
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory
from pymongo import MongoClient, ASCENDING, DESCENDING
from pymongo.errors import ConfigurationError, DuplicateKeyError
from werkzeug.security import generate_password_hash, check_password_hash

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017/escala_db")

client = MongoClient(MONGO_URI)
try:
    db = client.get_default_database()
except ConfigurationError:
    db = client["escala_db"]

DB_NAME = db.name

col_perfil = db["perfil"]
col_ciclos = db["ciclos"]
col_escalas = db["escalas"]
col_solicitacoes = db["solicitacoes"]
col_auditoria = db["auditoria"]
col_feriados = db["feriados"]

STATUS_ESCALA_VALIDOS = {
    "trabalho", "folga", "F", "FF", "FE", "FA", "FB",
    "feriado", "ferias", "atestado", "hora_extra"
}
STATUS_AUSENCIA = {"folga", "F", "FF", "FE", "FA", "FB", "ferias", "atestado"}
TIPOS_SOLICITACAO_VALIDOS = {"folga", "troca"}
STATUS_SOLICITACAO_VALIDOS = {"pendente", "aprovada", "recusada", "cancelada"}

HORARIOS_PERIODO = {
    "manhã": ("Manhã", "08:00 às 17:00"),
    "manha": ("Manhã", "08:00 às 17:00"),
    "tarde": ("Tarde", "14:00 às 23:00"),
    "madrugada": ("Madrugada", "20:00 às 05:00"),
}
ORDEM_PERIODO = {
    "manhã": 1,
    "manha": 1,
    "tarde": 2,
    "madrugada": 3,
}


def eh_coordenador(doc: dict | None) -> bool:
    if not doc:
        return False
    if doc.get("coordenador") is True or doc.get("master") is True:
        return True
    papel = str(doc.get("papel") or "").strip().lower()
    cargo = str(doc.get("cargo") or "").strip().lower()
    return papel == "coordenador" or cargo == "coordenador"


def eh_coordenador_master(doc: dict | None) -> bool:
    if not doc:
        return False
    return bool(doc.get("coordenador") is True or doc.get("master") is True)


def normalizar_minusculo(valor: str | None) -> str | None:
    if valor is None:
        return None
    texto = " ".join(str(valor).strip().split()).lower()
    return texto or None

CONECTORES_NOME = {"de", "da", "do", "das", "dos", "e"}


def formatar_nome_proprio(valor: str | None) -> str | None:
    if valor is None:
        return None
    limpo = " ".join(str(valor).strip().split())
    if not limpo:
        return None

    def _cap_parte(parte: str) -> str:
        if not parte:
            return parte
        return "-".join(
            sub[:1].upper() + sub[1:].lower() if sub else ""
            for sub in parte.split("-")
        )

    palavras = limpo.split(" ")
    resultado = []
    for idx, palavra in enumerate(palavras):
        low = palavra.lower()
        if idx > 0 and low in CONECTORES_NOME:
            resultado.append(low)
        else:
            resultado.append(_cap_parte(palavra))
    return " ".join(resultado)


def formatar_horario_padrao(
    horario_raw: str | None,
    entrada_raw: str | None = None,
    saida_raw: str | None = None,
    turno_raw: str | None = None,
) -> str:
    ent = str(entrada_raw or "").strip()
    sai = str(saida_raw or "").strip()
    if ent and sai:
        return f"{ent} às {sai}"

    texto = str(horario_raw or "").strip()
    if texto:
        partes = re.split(r"\s*(?:às|as|-)\s*", texto, maxsplit=1, flags=re.IGNORECASE)
        if len(partes) == 2 and partes[0].strip() and partes[1].strip():
            return f"{partes[0].strip()} às {partes[1].strip()}"
        return texto

    chave = str(turno_raw or "").strip().lower()
    _, padrao = HORARIOS_PERIODO.get(chave, ("Manhã", "08:00 às 17:00"))
    return formatar_horario_padrao(padrao)


def aparece_na_escala_publica(doc: dict | None) -> bool:
    if not doc or doc.get("ativo", True) is False:
        return False
    if eh_coordenador_master(doc):
        return False
    papel = str(doc.get("papel") or "").strip().lower()
    if papel == "funcionario":
        return True
    if papel == "admin":
        return bool(doc.get("exibir_escala") is True)
    return False


def normalizar_status_escala(status_raw: str | None) -> str:
    st = str(status_raw or "trabalho").strip()
    if st in {"hora_extra", "HE", "fb"}:
        return "FB"
    return st


def normalizar_periodo_e_horario(
    turno_raw: str | None,
    horario_raw: str | None = None,
    entrada_raw: str | None = None,
    saida_raw: str | None = None,
) -> tuple[str, str]:
    chave = str(turno_raw or "").strip().lower()
    turno_norm, horario_padrao = HORARIOS_PERIODO.get(chave, ("Manhã", "08:00 às 17:00"))
    horario_final = formatar_horario_padrao(horario_raw, entrada_raw, saida_raw, turno_norm)
    return (turno_norm, horario_final)


def gerar_proxima_matricula() -> str:
    maior_num = 0
    for doc in col_perfil.find({"matricula": {"$ne": None}}, {"matricula": 1}):
        mat = str(doc.get("matricula") or "").strip()
        digitos = "".join(ch for ch in mat if ch.isdigit())
        if digitos:
            try:
                val = int(digitos)
                if val > maior_num:
                    maior_num = val
            except ValueError:
                pass
    return f"{maior_num + 1:04d}"


def chave_ordenacao_perfil(doc: dict) -> tuple[int, int, str]:
    ordem_raw = doc.get("ordem")
    tem_ordem = 0 if isinstance(ordem_raw, (int, float)) else 1
    ordem_val = int(ordem_raw) if isinstance(ordem_raw, (int, float)) else 999999
    turno_norm = str(doc.get("turno") or "").strip().lower()
    peso_turno = ORDEM_PERIODO.get(turno_norm, 99)
    nome = str(doc.get("nome") or "").strip().lower()
    if tem_ordem == 0:
        return (0, ordem_val, nome)
    return (1, peso_turno, nome)


def agora_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hoje_local_iso() -> str:
    return date.today().isoformat()


def serializar_doc(doc: dict | None) -> dict | None:
    if not doc:
        return None
    item = dict(doc)
    if "_id" in item:
        item["id"] = str(item.pop("_id"))
    tem_hash = bool(item.pop("senha_hash", None))
    tem_legada = bool(item.pop("senha", None))
    if "papel" in item:
        item["tem_senha"] = tem_hash or tem_legada
    if "status" in item:
        item["status"] = normalizar_status_escala(item["status"])
    for k, v in list(item.items()):
        if isinstance(v, ObjectId):
            item[k] = str(v)
    return item


def parse_object_id(valor: str | None) -> ObjectId | None:
    if not valor:
        return None
    try:
        return ObjectId(str(valor).strip())
    except (InvalidId, TypeError):
        return None


def registrar_auditoria(
    ator_id: str,
    ator_nome: str,
    ator_papel: str,
    acao: str,
    colecao: str,
    alvo_id: str | None = None,
    detalhes: dict | None = None,
) -> None:
    col_auditoria.insert_one({
        "ator_id": ator_id,
        "ator_nome": ator_nome,
        "ator_papel": ator_papel,
        "acao": acao,
        "colecao": colecao,
        "alvo_id": alvo_id,
        "detalhes": detalhes or {},
        "criado_em": agora_iso(),
    })


def garantir_indices() -> None:
    try:
        info_indices = col_perfil.index_information()
        for nome_idx, meta in info_indices.items():
            if nome_idx == "_id_":
                continue
            campos = [c[0] for c in meta.get("key", [])]
            if any(c in {"login", "matricula", "email"} for c in campos):
                col_perfil.drop_index(nome_idx)
    except Exception:
        pass

    try:
        col_perfil.create_index(
            [("matricula", ASCENDING)],
            unique=True,
            partialFilterExpression={"matricula": {"$type": "string"}},
        )
    except DuplicateKeyError:
        col_perfil.create_index([("matricula", ASCENDING)], sparse=True)
    except Exception:
        pass

    try:
        col_perfil.create_index([("email", ASCENDING)], sparse=True)
        col_perfil.create_index([("login", ASCENDING)], sparse=True)
    except Exception:
        pass

    try:
        col_escalas.create_index([("funcionario_id", ASCENDING), ("data", ASCENDING)])
        col_escalas.create_index([("data", ASCENDING), ("turno", ASCENDING)])
        col_solicitacoes.create_index([("solicitante_id", ASCENDING), ("status", ASCENDING)])
        col_auditoria.create_index([("criado_em", DESCENDING)])
        col_feriados.create_index([("data", ASCENDING)], unique=True)
    except Exception:
        pass


def obter_usuario_atual():
    dados_json = request.get_json(silent=True) if request.method in {"POST", "PUT", "PATCH"} else {}
    if not isinstance(dados_json, dict):
        dados_json = {}

    user_id_raw = (
        request.headers.get("X-User-Id")
        or request.args.get("usuario_id")
        or dados_json.get("usuario_id")
    )
    oid = parse_object_id(user_id_raw)
    if not oid:
        return None, ("Sessão inválida ou ausente. Faça login novamente.", 401)

    usuario = col_perfil.find_one({"_id": oid})
    if not usuario:
        return None, ("Usuário não encontrado na coleção 'perfil'.", 401)

    if usuario.get("ativo", True) is False:
        return None, ("Usuário inativo.", 403)

    return usuario, None


def exigir_usuario(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        usuario, erro = obter_usuario_atual()
        if erro:
            msg, codigo = erro
            return jsonify({"erro": msg}), codigo
        request.usuario_atual = usuario
        return f(*args, **kwargs)
    return wrapper


def exigir_admin(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        usuario, erro = obter_usuario_atual()
        if erro:
            msg, codigo = erro
            return jsonify({"erro": msg}), codigo
        if usuario.get("papel") != "admin":
            return jsonify({"erro": "Acesso restrito a administradores."}), 403
        request.usuario_atual = usuario
        return f(*args, **kwargs)
    return wrapper


def definir_status_dia_funcionario(
    funcionario: dict,
    data: str,
    status_dia: str,
    ator_id: str,
    ciclo_id: str | None = None,
) -> dict:
    func_id = str(funcionario["_id"])
    status_norm = normalizar_status_escala(status_dia)
    turno_norm, horario_padrao = normalizar_periodo_e_horario(
        funcionario.get("turno"), funcionario.get("horario")
    )
    existente = col_escalas.find_one({"funcionario_id": func_id, "data": data})
    if existente:
        col_escalas.update_one(
            {"_id": existente["_id"]},
            {
                "$set": {
                    "status": status_norm,
                    "turno": turno_norm,
                    "horario": funcionario.get("horario") or existente.get("horario") or horario_padrao,
                    "setor": funcionario.get("setor") or existente.get("setor") or "geral",
                    "atualizado_em": agora_iso(),
                }
            },
        )
        return col_escalas.find_one({"_id": existente["_id"]})

    doc = {
        "ciclo_id": ciclo_id,
        "funcionario_id": func_id,
        "funcionario_nome": funcionario.get("nome"),
        "matricula": funcionario.get("matricula"),
        "email": funcionario.get("email"),
        "data": data,
        "turno": turno_norm,
        "horario": funcionario.get("horario") or horario_padrao,
        "setor": funcionario.get("setor") or "geral",
        "status": status_norm,
        "observacao": None,
        "publicada": True,
        "criado_por": ator_id,
        "criado_em": agora_iso(),
        "atualizado_em": agora_iso(),
    }
    res = col_escalas.insert_one(doc)
    doc["_id"] = res.inserted_id
    return doc


def obter_status_efetivo_dia(funcionario_id: str, data: str) -> str:
    esc = col_escalas.find_one({"funcionario_id": funcionario_id, "data": data})
    return normalizar_status_escala(esc.get("status", "trabalho")) if esc else "trabalho"


def contar_cobertura_dia(data: str, turno: str | None = None, setor: str | None = None) -> int:
    filtro_perf = {"ativo": {"$ne": False}}
    if turno:
        filtro_perf["turno"] = turno
    if setor and setor != "geral":
        filtro_perf["setor"] = setor

    funcionarios = [f for f in col_perfil.find(filtro_perf) if aparece_na_escala_publica(f)]
    if not funcionarios:
        return 0

    ids_str = [str(f["_id"]) for f in funcionarios]
    ausentes = col_escalas.count_documents({
        "funcionario_id": {"$in": ids_str},
        "data": data,
        "status": {"$in": list(STATUS_AUSENCIA)},
    })
    return max(0, len(ids_str) - ausentes)


# ============================================================================
# ROTAS DE PÁGINAS (INDEX E ADMIN)
# ============================================================================

@app.route("/", methods=["GET"])
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/index.html", methods=["GET"])
def index_html():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/admin.html", methods=["GET"])
def admin_html():
    return send_from_directory(BASE_DIR, "admin.html")


@app.route("/admin", methods=["GET"])
def admin_alias():
    return send_from_directory(BASE_DIR, "admin.html")


@app.route("/api/status", methods=["GET"])
def status():
    return jsonify({
        "status": "ok",
        "app": "Operação de Equipes e Escalas API",
        "banco": DB_NAME,
        "colecoes": ["perfil", "ciclos", "escalas", "solicitacoes", "auditoria", "feriados"],
    }), 200


# ============================================================================
# AUTENTICAÇÃO
# ============================================================================

@app.route("/api/auth/matricula", methods=["POST"])
def login_matricula():
    dados = request.get_json(silent=True) or {}
    matricula = str(dados.get("matricula", "")).strip()
    if not matricula:
        return jsonify({"erro": "Informe o número de matrícula."}), 400

    usuario = col_perfil.find_one({"matricula": matricula})
    if not usuario:
        return jsonify({"erro": "Matrícula não encontrada."}), 404
    if usuario.get("ativo", True) is False:
        return jsonify({"erro": "Cadastro inativo. Procure o administrador."}), 403

    return jsonify({"perfil": serializar_doc(usuario)}), 200


@app.route("/api/auth/admin/login", methods=["POST"])
def login_admin():
    dados = request.get_json(silent=True) or {}
    login_val = str(dados.get("login", "")).strip().lower()
    senha = str(dados.get("senha", "")).strip()

    if not login_val or not senha:
        return jsonify({"erro": "Informe login (ou e-mail) e senha."}), 400

    usuario = col_perfil.find_one({
        "papel": "admin",
        "$or": [
            {"login": login_val},
            {"email": login_val},
            {"matricula": login_val},
        ],
    })
    if not usuario:
        return jsonify({"erro": "Credenciais de administrador inválidas."}), 401
    if usuario.get("ativo", True) is False:
        return jsonify({"erro": "Conta de administrador inativa."}), 403

    senha_hash = usuario.get("senha_hash")
    senha_legada = usuario.get("senha")

    valido = False
    if senha_hash:
        valido = check_password_hash(senha_hash, senha)
    elif senha_legada and senha_legada == senha:
        valido = True
        col_perfil.update_one(
            {"_id": usuario["_id"]},
            {"$set": {"senha_hash": generate_password_hash(senha)}, "$unset": {"senha": ""}},
        )

    if not valido:
        return jsonify({"erro": "Credenciais de administrador inválidas."}), 401

    return jsonify({"perfil": serializar_doc(usuario)}), 200


# ============================================================================
# PERFIS / USUÁRIOS
# ============================================================================

@app.route("/api/perfis", methods=["GET"])
@exigir_usuario
def listar_perfis():
    u = request.usuario_atual
    u_id = str(u["_id"])
    if u.get("papel") == "admin":
        brutos = [
            d for d in col_perfil.find({})
            if (not eh_coordenador_master(d) or str(d["_id"]) == u_id)
        ]
        brutos.sort(key=chave_ordenacao_perfil)
        docs = [serializar_doc(d) for d in brutos]
        return jsonify({"total": len(docs), "perfis": docs}), 200

    brutos = [d for d in col_perfil.find({"ativo": {"$ne": False}}) if aparece_na_escala_publica(d)]
    brutos.sort(key=chave_ordenacao_perfil)
    docs = [serializar_doc(d) for d in brutos]
    return jsonify({"total": len(docs), "perfis": docs}), 200


@app.route("/api/perfis", methods=["POST"])
@exigir_admin
def criar_perfil():
    u = request.usuario_atual
    dados = request.get_json(silent=True) or {}
    nome = formatar_nome_proprio(dados.get("nome"))
    papel = normalizar_minusculo(dados.get("papel", "funcionario")) or "funcionario"
    email = normalizar_minusculo(dados.get("email"))
    matricula = normalizar_minusculo(dados.get("matricula"))
    login_val = normalizar_minusculo(dados.get("login"))
    senha = str(dados.get("senha", "")).strip()

    if not nome or papel not in {"admin", "funcionario"}:
        return jsonify({"erro": "Informe o nome completo e o perfil."}), 400

    if papel == "funcionario" and not matricula:
        matricula = gerar_proxima_matricula()

    if papel == "admin" and (not (login_val or email) or not senha):
        return jsonify({"erro": "Para admin, informe login (ou e-mail) e senha."}), 400

    if matricula and col_perfil.find_one({"matricula": matricula}):
        if papel == "funcionario" and not dados.get("matricula"):
            matricula = gerar_proxima_matricula()
        else:
            return jsonify({"erro": "Já existe um cadastro com esta matrícula."}), 409

    if login_val and col_perfil.find_one({"login": login_val}):
        return jsonify({"erro": "Já existe um cadastro com este login."}), 409

    turno_norm, horario_final = normalizar_periodo_e_horario(
        dados.get("turno"),
        dados.get("horario"),
        dados.get("entrada"),
        dados.get("saida"),
    )
    total_existentes = col_perfil.count_documents({"papel": "funcionario", "ativo": {"$ne": False}})
    # Apenas o coordenador pode cadastrar um admin já marcado para exibir na escala
    exibir_escala = bool(dados.get("exibir_escala", False)) if (papel == "admin" and eh_coordenador(u)) else False

    novo = {
        "nome": nome,
        "matricula": matricula,
        "email": email,
        "papel": papel,
        "turno": turno_norm,
        "horario": horario_final,
        "exibir_escala": exibir_escala,
        "ordem": total_existentes + 1,
        "ativo": bool(dados.get("ativo", True)),
        "criado_em": agora_iso(),
    }
    if login_val:
        novo["login"] = login_val
    setor_limpo = normalizar_minusculo(dados.get("setor"))
    if setor_limpo:
        novo["setor"] = setor_limpo
    if senha:
        novo["senha_hash"] = generate_password_hash(senha)

    try:
        res = col_perfil.insert_one(novo)
    except DuplicateKeyError:
        garantir_indices()
        if papel == "funcionario" and not dados.get("matricula"):
            novo["matricula"] = gerar_proxima_matricula()
        res = col_perfil.insert_one(novo)

    novo["_id"] = res.inserted_id

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "criar_perfil", "perfil", str(res.inserted_id),
        {
            "nome": nome,
            "papel": papel,
            "matricula": novo.get("matricula"),
            "turno": turno_norm,
            "horario": horario_final,
            "exibir_escala": exibir_escala,
        }
    )
    return jsonify(serializar_doc(novo)), 201


@app.route("/api/perfis/reordenar", methods=["PATCH"])
@exigir_admin
def reordenar_perfis():
    u = request.usuario_atual
    dados = request.get_json(silent=True) or {}
    itens = dados.get("itens")
    if not isinstance(itens, list):
        return jsonify({"erro": "Informe 'itens' como lista de {id, ordem}."}), 400

    atualizados = 0
    for item in itens:
        if not isinstance(item, dict):
            continue
        oid = parse_object_id(item.get("id"))
        if not oid:
            continue
        try:
            ordem_val = int(item.get("ordem"))
        except (ValueError, TypeError):
            continue
        col_perfil.update_one(
            {"_id": oid},
            {"$set": {"ordem": ordem_val, "atualizado_em": agora_iso()}},
        )
        atualizados += 1

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "reordenar_perfis", "perfil", None, {"atualizados": atualizados}
    )
    return jsonify({"atualizados": atualizados}), 200


@app.route("/api/perfis/<perfil_id>", methods=["PATCH"])
@exigir_admin
def atualizar_perfil(perfil_id: str):
    u = request.usuario_atual
    oid = parse_object_id(perfil_id)
    if not oid:
        return jsonify({"erro": "ID de perfil inválido."}), 400

    atual = col_perfil.find_one({"_id": oid})
    if not atual:
        return jsonify({"erro": "Perfil não encontrado."}), 404

    eh_proprio = str(u["_id"]) == perfil_id
    ator_eh_coord = eh_coordenador(u)
    alvo_eh_coord = eh_coordenador(atual)

    if alvo_eh_coord and not eh_proprio:
        return jsonify({"erro": "Não é permitido editar outro coordenador."}), 403

    dados = request.get_json(silent=True) or {}
    campos = {}
    remover_campos = {}

    for campo in ("email", "matricula", "login", "setor"):
        if campo in dados:
            campos[campo] = normalizar_minusculo(dados[campo])

    if "nome" in dados:
        campos["nome"] = formatar_nome_proprio(dados["nome"])

    if "ordem" in dados and dados["ordem"] is not None:
        try:
            campos["ordem"] = int(dados["ordem"])
        except (ValueError, TypeError):
            pass

    if any(k in dados for k in ("turno", "horario", "entrada", "saida")):
        turno_base = dados.get("turno") if "turno" in dados else atual.get("turno")
        horario_base = dados.get("horario") if "horario" in dados else atual.get("horario")
        entrada_val = str(dados.get("entrada") or "").strip()
        saida_val = str(dados.get("saida") or "").strip()
        if entrada_val or saida_val:
            turno_norm, horario_final = normalizar_periodo_e_horario(
                turno_base,
                None,
                entrada_val or None,
                saida_val or None,
            )
        else:
            turno_norm, horario_final = normalizar_periodo_e_horario(
                turno_base,
                horario_base,
            )
        if "turno" in dados:
            campos["turno"] = turno_norm
        campos["horario"] = horario_final

    if "matricula" in campos and campos["matricula"]:
        dup_mat = col_perfil.find_one({"matricula": campos["matricula"], "_id": {"$ne": oid}})
        if dup_mat:
            return jsonify({"erro": "Já existe outro cadastro com esta matrícula."}), 409

    if "login" in campos and campos["login"]:
        dup_log = col_perfil.find_one({"login": campos["login"], "_id": {"$ne": oid}})
        if dup_log:
            return jsonify({"erro": "Já existe outro cadastro com este login."}), 409

    if "papel" in dados:
        novo_papel = str(dados["papel"]).strip().lower()
        if novo_papel not in {"admin", "funcionario"}:
            return jsonify({"erro": "Papel inválido ('admin' ou 'funcionario')."}), 400
        papel_atual = str(atual.get("papel") or "funcionario").strip().lower()
        if eh_proprio and novo_papel != papel_atual:
            return jsonify({"erro": "Não é permitido alterar o próprio perfil/papel."}), 403
        if alvo_eh_coord and novo_papel != "admin":
            return jsonify({"erro": "Não é permitido rebaixar o papel do coordenador."}), 403
        campos["papel"] = novo_papel

    papel_efetivo = campos.get("papel", str(atual.get("papel") or "funcionario").lower())
    if "exibir_escala" in dados:
        if papel_efetivo != "admin" or alvo_eh_coord:
            campos["exibir_escala"] = False
        else:
            novo_exibir = bool(dados["exibir_escala"])
            atual_exibir = bool(atual.get("exibir_escala", False))
            if novo_exibir != atual_exibir and not ator_eh_coord and not eh_proprio:
                return jsonify({"erro": "Apenas o coordenador ou o próprio administrador pode alterar a exibição na escala."}), 403
            campos["exibir_escala"] = novo_exibir
    elif papel_efetivo == "funcionario":
        campos["exibir_escala"] = False

    if "ativo" in dados:
        if alvo_eh_coord and bool(dados["ativo"]) is False:
            return jsonify({"erro": "Não é permitido desativar o coordenador."}), 403
        campos["ativo"] = bool(dados["ativo"])

    if "senha" in dados and str(dados["senha"]).strip():
        if not ator_eh_coord and not eh_proprio:
            return jsonify({"erro": "Apenas o coordenador pode alterar a senha de outros usuários."}), 403
        campos["senha_hash"] = generate_password_hash(str(dados["senha"]).strip())
        remover_campos["senha"] = ""

    if not campos:
        return jsonify({"erro": "Nenhum campo válido enviado."}), 400

    campos["atualizado_em"] = agora_iso()
    operacao = {"$set": campos}
    if remover_campos:
        operacao["$unset"] = remover_campos
    col_perfil.update_one({"_id": oid}, operacao)
    atualizado = col_perfil.find_one({"_id": oid})

    campos_aud = {k: v for k, v in campos.items() if k != "senha_hash"}
    if "senha_hash" in campos:
        campos_aud["senha_alterada"] = True

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "atualizar_perfil", "perfil", perfil_id, {"alteracoes": campos_aud}
    )
    return jsonify(serializar_doc(atualizado)), 200


@app.route("/api/perfis/<perfil_id>", methods=["DELETE"])
@exigir_admin
def excluir_perfil(perfil_id: str):
    """
    Remove apenas o cadastro da coleção 'perfil', preservando os lançamentos de
    'escalas' para consulta de histórico no Admin.
    """
    u = request.usuario_atual
    oid = parse_object_id(perfil_id)
    if not oid:
        return jsonify({"erro": "ID de perfil inválido."}), 400

    if str(u["_id"]) == perfil_id:
        return jsonify({"erro": "Não é possível excluir o próprio usuário logado."}), 400

    atual = col_perfil.find_one({"_id": oid})
    if not atual:
        return jsonify({"erro": "Perfil não encontrado."}), 404

    col_perfil.delete_one({"_id": oid})

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "excluir_perfil", "perfil", perfil_id,
        {"nome": atual.get("nome"), "matricula": atual.get("matricula"), "papel": atual.get("papel")}
    )
    return jsonify({"removido": True, "id": perfil_id}), 200


# ============================================================================
# FERIADOS
# ============================================================================

@app.route("/api/feriados", methods=["GET"])
@exigir_usuario
def listar_feriados():
    filtro = {}
    if ano := request.args.get("ano"):
        filtro["data"] = {"$regex": f"^{ano.strip()}-"}
    if mes_prefixo := request.args.get("mes"):
        filtro["data"] = {"$regex": f"^{mes_prefixo.strip()}-"}
    docs = [serializar_doc(d) for d in col_feriados.find(filtro).sort("data", ASCENDING)]
    return jsonify({"total": len(docs), "feriados": docs}), 200


@app.route("/api/feriados", methods=["POST"])
@exigir_admin
def criar_feriado():
    u = request.usuario_atual
    dados = request.get_json(silent=True) or {}
    data = str(dados.get("data", "")).strip()
    nome = str(dados.get("nome", "")).strip()

    if not data or not nome:
        return jsonify({"erro": "Informe 'data' (YYYY-MM-DD) e 'nome' do feriado."}), 400

    col_feriados.update_one(
        {"data": data},
        {"$set": {"data": data, "nome": nome, "atualizado_em": agora_iso()}},
        upsert=True,
    )
    doc = col_feriados.find_one({"data": data})
    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "salvar_feriado", "feriados", str(doc["_id"]), {"data": data, "nome": nome}
    )
    return jsonify(serializar_doc(doc)), 201


@app.route("/api/feriados/<feriado_id>", methods=["DELETE"])
@exigir_admin
def remover_feriado(feriado_id: str):
    u = request.usuario_atual
    oid = parse_object_id(feriado_id)
    if not oid:
        return jsonify({"erro": "ID de feriado inválido."}), 400

    atual = col_feriados.find_one({"_id": oid})
    if not atual:
        return jsonify({"erro": "Feriado não encontrado."}), 404

    col_feriados.delete_one({"_id": oid})
    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "remover_feriado", "feriados", feriado_id, {"data": atual.get("data"), "nome": atual.get("nome")}
    )
    return jsonify({"removido": True, "id": feriado_id}), 200


# ============================================================================
# CICLOS
# ============================================================================

@app.route("/api/ciclos", methods=["GET"])
@exigir_usuario
def listar_ciclos():
    u = request.usuario_atual
    filtro = {}
    if u.get("papel") != "admin":
        filtro["status"] = "publicado"
    docs = [serializar_doc(d) for d in col_ciclos.find(filtro).sort("data_inicio", DESCENDING)]
    return jsonify({"total": len(docs), "ciclos": docs}), 200


@app.route("/api/ciclos", methods=["POST"])
@exigir_admin
def criar_ciclo():
    u = request.usuario_atual
    dados = request.get_json(silent=True) or {}

    titulo = str(dados.get("titulo", "")).strip()
    data_inicio = str(dados.get("data_inicio", "")).strip()
    data_fim = str(dados.get("data_fim", "")).strip()
    status_ciclo = str(dados.get("status", "rascunho")).strip().lower()

    if not titulo or not data_inicio or not data_fim:
        return jsonify({"erro": "Campos obrigatórios: 'titulo', 'data_inicio', 'data_fim'."}), 400
    if status_ciclo not in {"rascunho", "publicado"}:
        return jsonify({"erro": "Status do ciclo deve ser 'rascunho' ou 'publicado'."}), 400

    cobertura_minima = dados.get("cobertura_minima", 1)
    try:
        cobertura_minima = max(0, int(cobertura_minima))
    except (ValueError, TypeError):
        return jsonify({"erro": "'cobertura_minima' deve ser inteiro."}), 400

    doc = {
        "titulo": titulo,
        "data_inicio": data_inicio,
        "data_fim": data_fim,
        "setor": str(dados.get("setor", "")).strip() or None,
        "turno": str(dados.get("turno", "")).strip() or None,
        "cobertura_minima": cobertura_minima,
        "status": status_ciclo,
        "criado_por": str(u["_id"]),
        "criado_em": agora_iso(),
        "atualizado_em": agora_iso(),
    }
    res = col_ciclos.insert_one(doc)
    doc["_id"] = res.inserted_id

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "criar_ciclo", "ciclos", str(res.inserted_id), {"titulo": titulo, "status": status_ciclo}
    )
    return jsonify(serializar_doc(doc)), 201


@app.route("/api/ciclos/<ciclo_id>", methods=["PATCH"])
@exigir_admin
def atualizar_ciclo(ciclo_id: str):
    u = request.usuario_atual
    oid = parse_object_id(ciclo_id)
    if not oid:
        return jsonify({"erro": "ID de ciclo inválido."}), 400

    ciclo_atual = col_ciclos.find_one({"_id": oid})
    if not ciclo_atual:
        return jsonify({"erro": "Ciclo não encontrado."}), 404

    dados = request.get_json(silent=True) or {}
    campos = {}

    for campo in ("titulo", "data_inicio", "data_fim", "setor", "turno"):
        if campo in dados:
            campos[campo] = str(dados[campo]).strip() if dados[campo] is not None else None

    if "status" in dados:
        novo_status = str(dados["status"]).strip().lower()
        if novo_status not in {"rascunho", "publicado"}:
            return jsonify({"erro": "Status inválido ('rascunho' ou 'publicado')."}), 400
        campos["status"] = novo_status
        if novo_status == "publicado":
            campos["publicado_em"] = agora_iso()

    if "cobertura_minima" in dados:
        try:
            campos["cobertura_minima"] = max(0, int(dados["cobertura_minima"]))
        except (ValueError, TypeError):
            return jsonify({"erro": "'cobertura_minima' deve ser inteiro."}), 400

    if not campos:
        return jsonify({"erro": "Nenhum campo válido enviado para atualização."}), 400

    campos["atualizado_em"] = agora_iso()
    col_ciclos.update_one({"_id": oid}, {"$set": campos})
    atualizado = col_ciclos.find_one({"_id": oid})

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "atualizar_ciclo", "ciclos", ciclo_id, {"alteracoes": campos}
    )
    return jsonify(serializar_doc(atualizado)), 200


# ============================================================================
# ESCALAS (PÚBLICA SOMENTE LEITURA + AUTENTICADAS)
# ============================================================================

@app.route("/api/escalas/publica", methods=["GET"])
def escala_publica():
    data_inicio = str(request.args.get("data_inicio", "")).strip()
    data_fim = str(request.args.get("data_fim", "")).strip()
    ano = str(request.args.get("ano", "")).strip()

    brutos = [
        d for d in col_perfil.find(
            {"ativo": {"$ne": False}},
            {
                "nome": 1,
                "email": 1,
                "matricula": 1,
                "papel": 1,
                "turno": 1,
                "horario": 1,
                "setor": 1,
                "ordem": 1,
                "exibir_escala": 1,
                "coordenador": 1,
                "master": 1,
            },
        )
        if aparece_na_escala_publica(d)
    ]
    brutos.sort(key=chave_ordenacao_perfil)
    funcionarios = [serializar_doc(d) for d in brutos]

    mes_atual = hoje_local_iso()[:7]
    meses_set = {mes_atual}
    for reg in col_escalas.find(
        {"status": {"$nin": ["trabalho", None, ""]}},
        {"data": 1},
    ):
        dt = str(reg.get("data") or "")
        if len(dt) >= 7:
            meses_set.add(dt[:7])

    meses_disponiveis = sorted(meses_set)

    filtro_esc = {}
    if data_inicio or data_fim:
        filtro_esc["data"] = {}
        if data_inicio:
            filtro_esc["data"]["$gte"] = data_inicio
        if data_fim:
            filtro_esc["data"]["$lte"] = data_fim

    escalas = [
        serializar_doc(d)
        for d in col_escalas.find(
            filtro_esc,
            {"funcionario_id": 1, "funcionario_nome": 1, "matricula": 1, "data": 1, "status": 1, "turno": 1, "horario": 1},
        )
    ]

    filtro_fer = {"data": {"$regex": f"^{ano}-"}} if ano else {}
    feriados = [serializar_doc(d) for d in col_feriados.find(filtro_fer).sort("data", ASCENDING)]

    return jsonify({
        "funcionarios": funcionarios,
        "escalas": escalas,
        "feriados": feriados,
        "meses_disponiveis": meses_disponiveis,
    }), 200


@app.route("/api/escalas", methods=["GET"])
@exigir_usuario
def listar_escalas():
    u = request.usuario_atual
    filtro = {}

    if data := request.args.get("data"):
        filtro["data"] = data.strip()
    if data_inicio := request.args.get("data_inicio"):
        filtro.setdefault("data", {})["$gte"] = data_inicio.strip()
    if data_fim := request.args.get("data_fim"):
        filtro.setdefault("data", {})["$lte"] = data_fim.strip()
    if setor := request.args.get("setor"):
        filtro["setor"] = setor.strip()

    if u.get("papel") != "admin":
        filtro["funcionario_id"] = str(u["_id"])
        ciclos_publicados = [
            str(c["_id"]) for c in col_ciclos.find({"status": "publicado"}, {"_id": 1})
        ]
        filtro["$or"] = [
            {"ciclo_id": {"$in": ciclos_publicados}},
            {"ciclo_id": None, "publicada": True},
        ]
    elif funcionario_id := request.args.get("funcionario_id"):
        filtro["funcionario_id"] = funcionario_id.strip()

    docs = [serializar_doc(d) for d in col_escalas.find(filtro).sort([("data", ASCENDING), ("turno", ASCENDING)])]
    return jsonify({"total": len(docs), "escalas": docs}), 200


@app.route("/api/escalas/disponibilidade", methods=["GET"])
@exigir_admin
def consultar_disponibilidade_colega():
    funcionario_id = str(request.args.get("funcionario_id", "")).strip()
    if not funcionario_id:
        return jsonify({"erro": "Informe 'funcionario_id'."}), 400

    func_oid = parse_object_id(funcionario_id)
    funcionario = col_perfil.find_one({"_id": func_oid}) if func_oid else None
    if not funcionario:
        return jsonify({"erro": "Funcionário não encontrado."}), 404

    data_ref = str(request.args.get("data_ref", "")).strip() or hoje_local_iso()
    try:
        ref_dt = date.fromisoformat(data_ref[:10])
    except ValueError:
        ref_dt = date.today()

    inicio_default = ref_dt.replace(day=1)
    if ref_dt.month == 12:
        fim_default = ref_dt.replace(year=ref_dt.year + 1, month=1, day=1) - timedelta(days=1)
    else:
        fim_default = ref_dt.replace(month=ref_dt.month + 1, day=1) - timedelta(days=1)

    data_inicio = str(request.args.get("data_inicio", "")).strip() or inicio_default.isoformat()
    data_fim = str(request.args.get("data_fim", "")).strip() or fim_default.isoformat()

    try:
        dt_ini = date.fromisoformat(data_inicio)
        dt_fim = date.fromisoformat(data_fim)
    except ValueError:
        return jsonify({"erro": "Datas inválidas. Use YYYY-MM-DD."}), 400

    if dt_ini > dt_fim or (dt_fim - dt_ini).days > 62:
        return jsonify({"erro": "Intervalo inválido (máximo 62 dias)."}), 400

    registros = list(col_escalas.find({
        "funcionario_id": funcionario_id,
        "data": {"$gte": data_inicio, "$lte": data_fim},
    }))
    mapa_status = {r["data"]: normalizar_status_escala(r.get("status", "trabalho")) for r in registros}

    hoje_str = hoje_local_iso()
    dias = []
    atual = dt_ini
    while atual <= dt_fim:
        iso = atual.isoformat()
        st = mapa_status.get(iso, "trabalho")
        disponivel = (st not in STATUS_AUSENCIA) and (iso >= hoje_str)
        dias.append({
            "data": iso,
            "status": st,
            "disponivel": disponivel,
        })
        atual += timedelta(days=1)

    return jsonify({
        "funcionario": serializar_doc(funcionario),
        "data_inicio": data_inicio,
        "data_fim": data_fim,
        "dias": dias,
    }), 200


@app.route("/api/escalas/celula", methods=["PUT"])
@exigir_admin
def salvar_celula_escala():
    u = request.usuario_atual
    dados = request.get_json(silent=True) or {}
    funcionario_id = str(dados.get("funcionario_id", "")).strip()
    data = str(dados.get("data", "")).strip()
    status_dia = normalizar_status_escala(dados.get("status", "trabalho"))

    if not funcionario_id or not data:
        return jsonify({"erro": "Informe 'funcionario_id' e 'data'."}), 400

    func_oid = parse_object_id(funcionario_id)
    funcionario = col_perfil.find_one({"_id": func_oid}) if func_oid else None
    if not funcionario:
        return jsonify({"erro": "Funcionário não encontrado em 'perfil'."}), 404

    if status_dia not in STATUS_ESCALA_VALIDOS:
        return jsonify({"erro": f"Status inválido: {status_dia}"}), 400

    ciclo_id = str(dados.get("ciclo_id", "")).strip() or None
    doc = definir_status_dia_funcionario(funcionario, data, status_dia, str(u["_id"]), ciclo_id)

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "salvar_celula_escala", "escalas", str(doc["_id"]),
        {"funcionario_id": funcionario_id, "data": data, "status": status_dia}
    )
    return jsonify(serializar_doc(doc)), 200


@app.route("/api/escalas/lote", methods=["POST"])
@exigir_admin
def salvar_escala_lote():
    u = request.usuario_atual
    dados = request.get_json(silent=True) or {}
    funcionario_id = str(dados.get("funcionario_id", "")).strip()
    data_inicio = str(dados.get("data_inicio", "")).strip()
    data_fim = str(dados.get("data_fim", "")).strip()
    status_dia = normalizar_status_escala(dados.get("status", "trabalho"))

    if not funcionario_id or not data_inicio or not data_fim:
        return jsonify({"erro": "Informe 'funcionario_id', 'data_inicio' e 'data_fim'."}), 400
    if status_dia not in STATUS_ESCALA_VALIDOS:
        return jsonify({"erro": f"Status inválido: {status_dia}"}), 400

    func_oid = parse_object_id(funcionario_id)
    funcionario = col_perfil.find_one({"_id": func_oid}) if func_oid else None
    if not funcionario:
        return jsonify({"erro": "Funcionário não encontrado."}), 404

    try:
        dt_ini = date.fromisoformat(data_inicio)
        dt_fim = date.fromisoformat(data_fim)
    except ValueError:
        return jsonify({"erro": "Datas inválidas. Use YYYY-MM-DD."}), 400

    if dt_ini > dt_fim:
        return jsonify({"erro": "A data de início deve ser anterior ou igual ao término."}), 400
    if (dt_fim - dt_ini).days > 90:
        return jsonify({"erro": "Intervalo máximo permitido por lote é de 90 dias."}), 400

    atual = dt_ini
    total = 0
    while atual <= dt_fim:
        definir_status_dia_funcionario(funcionario, atual.isoformat(), status_dia, str(u["_id"]))
        total += 1
        atual += timedelta(days=1)

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "salvar_escala_lote", "escalas", funcionario_id,
        {"data_inicio": data_inicio, "data_fim": data_fim, "status": status_dia, "dias": total}
    )
    return jsonify({
        "atualizados": total,
        "funcionario_id": funcionario_id,
        "status": status_dia,
        "data_inicio": data_inicio,
        "data_fim": data_fim,
    }), 200


@app.route("/api/escalas", methods=["POST"])
@exigir_admin
def criar_escala():
    u = request.usuario_atual
    dados = request.get_json(silent=True) or {}

    funcionario_id = str(dados.get("funcionario_id", "")).strip()
    data = str(dados.get("data", "")).strip()
    status_dia = normalizar_status_escala(dados.get("status", "trabalho"))

    if not funcionario_id or not data:
        return jsonify({"erro": "Campos obrigatórios: 'funcionario_id' e 'data' (YYYY-MM-DD)."}), 400
    if status_dia not in STATUS_ESCALA_VALIDOS:
        return jsonify({"erro": f"Status inválido. Use um de: {sorted(STATUS_ESCALA_VALIDOS)}"}), 400

    func_oid = parse_object_id(funcionario_id)
    funcionario = col_perfil.find_one({"_id": func_oid}) if func_oid else None
    if not funcionario:
        return jsonify({"erro": "Funcionário não encontrado em 'perfil'."}), 404

    existente = col_escalas.find_one({"funcionario_id": funcionario_id, "data": data})
    if existente:
        return jsonify({
            "erro": "Já existe escala cadastrada para este funcionário nesta data.",
            "escala_existente_id": str(existente["_id"]),
        }), 409

    turno_norm, horario_final = normalizar_periodo_e_horario(
        dados.get("turno") or funcionario.get("turno"),
        dados.get("horario") or funcionario.get("horario"),
    )

    doc = {
        "ciclo_id": str(dados.get("ciclo_id", "")).strip() or None,
        "funcionario_id": funcionario_id,
        "funcionario_nome": funcionario.get("nome"),
        "matricula": funcionario.get("matricula"),
        "email": funcionario.get("email"),
        "data": data,
        "turno": turno_norm,
        "horario": horario_final,
        "setor": str(dados.get("setor", funcionario.get("setor") or "geral")).strip(),
        "status": status_dia,
        "observacao": str(dados.get("observacao", "")).strip() or None,
        "publicada": bool(dados.get("publicada", True)),
        "criado_por": str(u["_id"]),
        "criado_em": agora_iso(),
        "atualizado_em": agora_iso(),
    }
    res = col_escalas.insert_one(doc)
    doc["_id"] = res.inserted_id

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "criar_escala", "escalas", str(res.inserted_id),
        {"funcionario_id": funcionario_id, "data": data, "status": status_dia}
    )
    return jsonify(serializar_doc(doc)), 201


@app.route("/api/escalas/<escala_id>", methods=["PATCH"])
@exigir_admin
def atualizar_escala(escala_id: str):
    u = request.usuario_atual
    oid = parse_object_id(escala_id)
    if not oid:
        return jsonify({"erro": "ID de escala inválido."}), 400

    atual = col_escalas.find_one({"_id": oid})
    if not atual:
        return jsonify({"erro": "Escala não encontrada."}), 404

    dados = request.get_json(silent=True) or {}
    campos = {}

    if "status" in dados:
        novo_status = normalizar_status_escala(dados["status"])
        if novo_status not in STATUS_ESCALA_VALIDOS:
            return jsonify({"erro": f"Status inválido. Use um de: {sorted(STATUS_ESCALA_VALIDOS)}"}), 400
        campos["status"] = novo_status

    for campo in ("data", "turno", "horario", "setor", "observacao", "ciclo_id"):
        if campo in dados:
            campos[campo] = str(dados[campo]).strip() if dados[campo] is not None else None

    if "publicada" in dados:
        campos["publicada"] = bool(dados["publicada"])

    if not campos:
        return jsonify({"erro": "Nenhum campo válido enviado."}), 400

    campos["atualizado_em"] = agora_iso()
    col_escalas.update_one({"_id": oid}, {"$set": campos})
    atualizada = col_escalas.find_one({"_id": oid})

    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "atualizar_escala", "escalas", escala_id, {"alteracoes": campos}
    )
    return jsonify(serializar_doc(atualizada)), 200


@app.route("/api/escalas/<escala_id>", methods=["DELETE"])
@exigir_admin
def remover_escala(escala_id: str):
    u = request.usuario_atual
    oid = parse_object_id(escala_id)
    if not oid:
        return jsonify({"erro": "ID de escala inválido."}), 400

    atual = col_escalas.find_one({"_id": oid})
    if not atual:
        return jsonify({"erro": "Escala não encontrada."}), 404

    col_escalas.delete_one({"_id": oid})
    registrar_auditoria(
        str(u["_id"]), u.get("nome", ""), u.get("papel", ""),
        "remover_escala", "escalas", escala_id, {"registro_removido": serializar_doc(atual)}
    )
    return jsonify({"removido": True, "id": escala_id}), 200


# ============================================================================
# SOLICITAÇÕES (TROCA / FOLGA)
# ============================================================================

@app.route("/api/solicitacoes", methods=["GET"])
@exigir_usuario
def listar_solicitacoes():
    u = request.usuario_atual
    uid = str(u["_id"])
    filtro = {}

    if u.get("papel") != "admin":
        filtro["solicitante_id"] = uid
    elif funcionario_id := request.args.get("funcionario_id"):
        filtro["solicitante_id"] = funcionario_id.strip()

    if status_filtro := request.args.get("status"):
        filtro["status"] = status_filtro.strip().lower()
    if tipo_filtro := request.args.get("tipo"):
        filtro["tipo"] = tipo_filtro.strip().lower()
    if data_alvo := request.args.get("data_alvo"):
        filtro["data_alvo"] = data_alvo.strip()

    docs = [serializar_doc(d) for d in col_solicitacoes.find(filtro).sort("criado_em", DESCENDING)]
    return jsonify({"total": len(docs), "solicitacoes": docs}), 200


@app.route("/api/solicitacoes", methods=["POST"])
@exigir_usuario
def criar_solicitacao():
    u = request.usuario_atual
    uid = str(u["_id"])
    dados = request.get_json(silent=True) or {}

    tipo = str(dados.get("tipo", "")).strip().lower()
    data_alvo = str(dados.get("data_alvo", "")).strip()
    mensagem = str(dados.get("mensagem", "")).strip()
    hoje_str = hoje_local_iso()

    if tipo not in TIPOS_SOLICITACAO_VALIDOS:
        return jsonify({"erro": "'tipo' deve ser 'folga' ou 'troca'."}), 400
    if not data_alvo:
        return jsonify({"erro": "Informe 'data_alvo' (YYYY-MM-DD)."}), 400
    if data_alvo < hoje_str:
        return jsonify({"erro": "Não é permitido fazer solicitação para uma data anterior a hoje."}), 400

    escala_dia = col_escalas.find_one({"funcionario_id": uid, "data": data_alvo})

    duplicada = col_solicitacoes.find_one({
        "solicitante_id": uid,
        "data_alvo": data_alvo,
        "status": "pendente",
    })
    if duplicada:
        return jsonify({
            "erro": "Já existe uma solicitação pendente para esta data.",
            "solicitacao_id": str(duplicada["_id"]),
        }), 409

    colega_matricula = str(dados.get("colega_matricula", "")).strip() or None
    colega_alvo_id = str(dados.get("colega_alvo_id", "")).strip() or None
    colega_nome = None
    data_troca = str(dados.get("data_troca", "")).strip() or None

    if data_troca and data_troca < hoje_str:
        return jsonify({"erro": "A data para troca não pode ser anterior a hoje."}), 400

    if tipo == "troca":
        if not colega_alvo_id and not colega_matricula:
            return jsonify({"erro": "Selecione o colaborador para troca."}), 400

        colega_doc = None
        if colega_alvo_id:
            c_oid = parse_object_id(colega_alvo_id)
            colega_doc = col_perfil.find_one({"_id": c_oid}) if c_oid else None
        elif colega_matricula:
            colega_doc = col_perfil.find_one({"matricula": colega_matricula})

        if not colega_doc:
            return jsonify({"erro": "Colaborador selecionado não encontrado."}), 404
        if str(colega_doc["_id"]) == uid:
            return jsonify({"erro": "Selecione outro colaborador para realizar a troca."}), 400

        colega_alvo_id = str(colega_doc["_id"])
        colega_nome = colega_doc.get("nome")
        colega_matricula = colega_doc.get("matricula")

    doc = {
        "tipo": tipo,
        "solicitante_id": uid,
        "solicitante_nome": u.get("nome"),
        "solicitante_matricula": u.get("matricula"),
        "data_alvo": data_alvo,
        "escala_id": str(escala_dia["_id"]) if escala_dia else None,
        "mensagem": mensagem or None,
        "colega_alvo_id": colega_alvo_id,
        "colega_nome": colega_nome,
        "colega_matricula": colega_matricula,
        "data_troca": data_troca,
        "status": "pendente",
        "resposta_admin": None,
        "decidido_por": None,
        "decidido_em": None,
        "criado_em": agora_iso(),
    }
    res = col_solicitacoes.insert_one(doc)
    doc["_id"] = res.inserted_id

    registrar_auditoria(
        uid, u.get("nome", ""), u.get("papel", ""),
        "criar_solicitacao", "solicitacoes", str(res.inserted_id),
        {"tipo": tipo, "data_alvo": data_alvo, "mensagem": mensagem}
    )
    return jsonify(serializar_doc(doc)), 201


@app.route("/api/solicitacoes/<solicitacao_id>/cancelar", methods=["PATCH"])
@exigir_usuario
def cancelar_solicitacao(solicitacao_id: str):
    u = request.usuario_atual
    uid = str(u["_id"])
    oid = parse_object_id(solicitacao_id)
    if not oid:
        return jsonify({"erro": "ID de solicitação inválido."}), 400

    sol = col_solicitacoes.find_one({"_id": oid})
    if not sol:
        return jsonify({"erro": "Solicitação não encontrada."}), 404

    if sol.get("solicitante_id") != uid and u.get("papel") != "admin":
        return jsonify({"erro": "Você só pode cancelar suas próprias solicitações."}), 403

    if sol.get("status") != "pendente":
        return jsonify({"erro": f"Apenas solicitações 'pendente' podem ser canceladas (atual: {sol.get('status')})."}), 409

    col_solicitacoes.update_one(
        {"_id": oid},
        {"$set": {"status": "cancelada", "decidido_em": agora_iso()}},
    )
    atualizada = col_solicitacoes.find_one({"_id": oid})

    registrar_auditoria(
        uid, u.get("nome", ""), u.get("papel", ""),
        "cancelar_solicitacao", "solicitacoes", solicitacao_id
    )
    return jsonify(serializar_doc(atualizada)), 200


@app.route("/api/solicitacoes/<solicitacao_id>/decidir", methods=["PATCH"])
@exigir_admin
def decidir_solicitacao(solicitacao_id: str):
    u = request.usuario_atual
    admin_id = str(u["_id"])
    oid = parse_object_id(solicitacao_id)
    if not oid:
        return jsonify({"erro": "ID de solicitação inválido."}), 400

    sol = col_solicitacoes.find_one({"_id": oid})
    if not sol:
        return jsonify({"erro": "Solicitação não encontrada."}), 404

    if sol.get("status") != "pendente":
        return jsonify({"erro": f"Solicitação já processada (status atual: {sol.get('status')})."}), 409

    dados = request.get_json(silent=True) or {}
    decisao = str(dados.get("decisao", "")).strip().lower()
    resposta_admin = str(dados.get("resposta_admin", "")).strip() or None

    if decisao not in {"aprovada", "recusada"}:
        return jsonify({"erro": "'decisao' deve ser 'aprovada' ou 'recusada'."}), 400

    alerta_cobertura = None

    if decisao == "aprovada":
        func_sol = col_perfil.find_one({"_id": parse_object_id(sol["solicitante_id"])})
        escala_oid = parse_object_id(sol.get("escala_id"))
        escala_sol = col_escalas.find_one({"_id": escala_oid}) if escala_oid else col_escalas.find_one({
            "funcionario_id": sol["solicitante_id"],
            "data": sol["data_alvo"],
        })

        if sol.get("tipo") == "folga" and func_sol:
            definir_status_dia_funcionario(func_sol, sol["data_alvo"], "F", admin_id)

            turno_ref = (escala_sol or func_sol).get("turno")
            setor_ref = (escala_sol or func_sol).get("setor")
            cobertura_restante = contar_cobertura_dia(sol["data_alvo"], turno_ref, setor_ref)
            ciclo = (
                col_ciclos.find_one({"_id": parse_object_id(escala_sol.get("ciclo_id"))})
                if (escala_sol and escala_sol.get("ciclo_id"))
                else None
            )
            minimo = ciclo.get("cobertura_minima") if ciclo else None
            if minimo is not None and cobertura_restante < minimo:
                alerta_cobertura = (
                    f"Atenção: cobertura no dia {sol['data_alvo']} ficou em {cobertura_restante} "
                    f"(mínimo configurado: {minimo})."
                )

        elif sol.get("tipo") == "troca" and func_sol:
            colega_id = str(dados.get("colega_alvo_id") or sol.get("colega_alvo_id") or "").strip() or None
            data_troca = str(dados.get("data_troca") or sol.get("data_troca") or "").strip() or None
            data_alvo = sol["data_alvo"]

            if colega_id:
                func_col = col_perfil.find_one({"_id": parse_object_id(colega_id)})
                if not func_col:
                    return jsonify({"erro": "Colaborador selecionado para troca não encontrado."}), 404

                definir_status_dia_funcionario(func_sol, data_alvo, "F", admin_id)
                definir_status_dia_funcionario(func_col, data_alvo, "trabalho", admin_id)

                if data_troca and data_troca != data_alvo:
                    definir_status_dia_funcionario(func_sol, data_troca, "trabalho", admin_id)
                    definir_status_dia_funcionario(func_col, data_troca, "F", admin_id)

                sol["colega_alvo_id"] = colega_id
                sol["colega_nome"] = func_col.get("nome")
                sol["colega_matricula"] = func_col.get("matricula")
                sol["data_troca"] = data_troca

            elif data_troca:
                st_alvo = obter_status_efetivo_dia(sol["solicitante_id"], data_alvo)
                st_troca = obter_status_efetivo_dia(sol["solicitante_id"], data_troca)
                if st_alvo == st_troca:
                    st_alvo, st_troca = "trabalho", "F"
                definir_status_dia_funcionario(func_sol, data_alvo, st_troca, admin_id)
                definir_status_dia_funcionario(func_sol, data_troca, st_alvo, admin_id)
                sol["data_troca"] = data_troca

    col_solicitacoes.update_one(
        {"_id": oid},
        {
            "$set": {
                "status": decisao,
                "resposta_admin": resposta_admin,
                "colega_alvo_id": sol.get("colega_alvo_id"),
                "colega_nome": sol.get("colega_nome"),
                "colega_matricula": sol.get("colega_matricula"),
                "data_troca": sol.get("data_troca"),
                "decidido_por": admin_id,
                "decidido_em": agora_iso(),
            }
        },
    )
    atualizada = col_solicitacoes.find_one({"_id": oid})

    registrar_auditoria(
        admin_id, u.get("nome", ""), u.get("papel", ""),
        f"decidir_solicitacao_{decisao}", "solicitacoes", solicitacao_id,
        {"decisao": decisao, "resposta_admin": resposta_admin, "alerta_cobertura": alerta_cobertura}
    )

    payload = serializar_doc(atualizada)
    if alerta_cobertura:
        payload["alerta_cobertura"] = alerta_cobertura
    return jsonify(payload), 200


# ============================================================================
# AUDITORIA
# ============================================================================

@app.route("/api/auditoria", methods=["GET"])
@exigir_admin
def listar_auditoria():
    filtro = {}
    if colecao := request.args.get("colecao"):
        filtro["colecao"] = colecao.strip()
    if ator_id := request.args.get("ator_id"):
        filtro["ator_id"] = ator_id.strip()

    limite = min(200, max(1, int(request.args.get("limite", 50) or 50)))
    docs = [serializar_doc(d) for d in col_auditoria.find(filtro).sort("criado_em", DESCENDING).limit(limite)]
    return jsonify({"total": len(docs), "auditoria": docs}), 200


if __name__ == "__main__":
    garantir_indices()
    print(f"Iniciando API em http://localhost:5000 (Banco: {DB_NAME})")
    app.run(host="0.0.0.0", port=5000, debug=True)