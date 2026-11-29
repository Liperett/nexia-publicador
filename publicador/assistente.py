"""Assistente de IA da NEX.IA no direct do Instagram e no Messenger.

Continua as conversas depois do primeiro contato: quando a última mensagem é do cliente (e ainda
não foi respondida), o Claude lê o histórico e responde. Quando entende a dor, ou o cliente pede
preço, prazo ou uma pessoa, ele encaminha para o WhatsApp do Luis e avisa o Luis (resumo +
sugestão de preço) pelo WhatsApp (CallMeBot) e por uma etiqueta no Messenger.

Fica em silêncio quando:
  - a conversa já foi encaminhada (tem o link do WhatsApp do Luis);
  - o Luis respondeu manualmente (há mensagem da página que não foi o robô que enviou);
  - a última mensagem do cliente tem mais de 24h (regra da Meta).

Uso:
    python assistente.py            # responde de verdade
    python assistente.py --simular  # gera as respostas mas não envia
Variáveis: ANTHROPIC_API_KEY (obrigatória), CALLMEBOT_APIKEY (opcional, aviso no WhatsApp).
"""
import hashlib
import json
import os
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone

import anthropic
import requests

import publicar as pub

def _ler(nome_arquivo, var_env):
    """Repositório público: o prompt e a configuração (com a tabela de preços) ficam em segredos do GitHub, não no código."""
    f = pub.HERE / nome_arquivo
    if f.exists():
        return f.read_text(encoding="utf-8")
    return os.environ.get(var_env) or ""


CONFIG = json.loads(_ler("assistente.json", "ASSISTENTE_CONFIG") or '{"ativo": false}')
PROMPT = _ler("assistente_prompt.md", "ASSISTENTE_PROMPT")
RESPOSTAS = json.loads((pub.HERE / "respostas.json").read_text(encoding="utf-8"))
ESTADO = pub.HERE / "estado_assistente.json"
LINK_BASE = f"https://wa.me/{CONFIG['whatsapp_luis']}"
AVISOS_DO_SISTEMA = ("você está respondendo a um comentário", "you are replying to a comment")
ETIQUETA = "🔥 Falar com Luis"

SCHEMA = {
    "type": "object",
    "properties": {
        "resposta": {"type": "string"},
        "encaminhar": {"type": "boolean"},
        "resumo_para_luis": {"type": "string"},
        "sugestao_preco": {"type": "string"},
        "assunto_curto": {"type": "string"},
    },
    "required": ["resposta", "encaminhar", "resumo_para_luis", "sugestao_preco", "assunto_curto"],
    "additionalProperties": False,
}


def hash_texto(t):
    return hashlib.sha1(" ".join((t or "").split()).encode("utf-8")).hexdigest()


def carregar_estado():
    if ESTADO.exists():
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    return {"enviadas": [], "tentadas": []}


def textos_do_robo():
    """Hashes das mensagens automáticas conhecidas (directs iniciais do responder)."""
    hs = set()
    for k, v in RESPOSTAS.items():
        if k.startswith("carrossel") and v.get("direct"):
            hs.add(hash_texto(v["direct"]))
    return hs


def data(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


# ---------- Meta ----------

def conversas(tok, plataforma):
    r = pub.api("GET", f"{pub.PAGE_ID_NEXIA}/conversations", tok, platform=plataforma, limit=10,
                fields="id,updated_time,participants,messages.limit(15){id,message,from,created_time}")
    return r.get("data", [])


def enviar(tok, env, plataforma, destinatario, texto):
    corpo = {"recipient": json.dumps({"id": destinatario}), "messaging_type": "RESPONSE",
             "message": json.dumps({"text": texto}, ensure_ascii=False)}
    caminhos = [f"{pub.PAGE_ID_NEXIA}/messages"]
    if plataforma == "instagram":
        caminhos.append(f"{env['NEXIA_IG_ID']}/messages")
    erro = None
    for c in caminhos:
        try:
            return pub.api("POST", c, tok, **corpo)
        except RuntimeError as e:
            erro = e
    raise erro


def etiquetar_messenger(tok, psid):
    """Marca o cliente com a etiqueta '🔥 Falar com Luis' na caixa de entrada do Messenger."""
    try:
        labels = pub.api("GET", f"{pub.PAGE_ID_NEXIA}/custom_labels", tok, fields="id,page_label_name", limit=100)
        label = next((l["id"] for l in labels.get("data", []) if l.get("page_label_name") == ETIQUETA), None)
        if not label:
            label = pub.api("POST", f"{pub.PAGE_ID_NEXIA}/custom_labels", tok, page_label_name=ETIQUETA)["id"]
        pub.api("POST", f"{label}/label", tok, user=psid)
    except RuntimeError as e:
        pub.log(f"assistente: não consegui etiquetar no Messenger ({e})")


def avisar_luis_whatsapp(texto):
    chave = os.environ.get("CALLMEBOT_APIKEY")
    if not chave:
        pub.log("assistente: CALLMEBOT_APIKEY não configurada; aviso no WhatsApp não enviado")
        return
    try:
        r = requests.get("https://api.callmebot.com/whatsapp.php", timeout=60,
                         params={"phone": "+" + CONFIG["whatsapp_luis"], "text": texto[:3500], "apikey": chave})
        if r.status_code != 200:
            pub.log(f"assistente: CallMeBot respondeu {r.status_code}: {r.text[:120]}")
    except requests.RequestException as e:
        pub.log(f"assistente: falha ao avisar no WhatsApp ({e})")


# ---------- Claude ----------

def gerar(cliente, plataforma, nome, historico):
    linhas = "\n".join(f"{quem}: {texto}" for quem, texto in historico)
    pedido = (f"Plataforma: {'Instagram (direct)' if plataforma == 'instagram' else 'Facebook (Messenger)'}\n"
              f"Nome do cliente: {nome or 'desconhecido'}\n\n"
              f"Histórico da conversa (da mais antiga para a mais recente):\n{linhas}\n\n"
              "Escreva a próxima mensagem da NEX.IA.")
    sistema = PROMPT + "\n\n## Tabela de referência de preços (só para a sugestão ao Luis)\n" + \
        "\n".join(f"- {p}" for p in CONFIG["referencia_precos"])
    resp = cliente.beta.messages.create(
        model=CONFIG["modelo"],
        max_tokens=4000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=sistema,
        output_config={"effort": CONFIG["esforco"], "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": pedido}],
    )
    if resp.stop_reason == "refusal":
        return None
    texto = next((b.text for b in resp.content if b.type == "text"), "")
    return json.loads(texto)


# ---------- principal ----------

def main():
    simular = "--simular" in sys.argv
    if not CONFIG.get("ativo"):
        pub.log("assistente: desativado em assistente.json")
        return
    env = pub.ler_env()
    for k in ("ANTHROPIC_API_KEY", "CALLMEBOT_APIKEY"):  # local: vêm do .env; na nuvem: dos segredos
        if env.get(k) and not os.environ.get(k):
            os.environ[k] = env[k]
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pub.log("assistente: ANTHROPIC_API_KEY não configurada; assistente parado")
        return
    tok = env["NEXIA_PAGE_TOKEN"]
    pub.conferir_pagina(tok)
    ids_da_pagina = {pub.PAGE_ID_NEXIA, env["NEXIA_IG_ID"]}
    estado = carregar_estado()
    estado.setdefault("tentadas", [])
    do_robo = textos_do_robo() | set(estado["enviadas"])
    cliente = anthropic.Anthropic()
    agora = datetime.now(timezone.utc)
    feitas = 0

    for plataforma in ("messenger", "instagram"):
        try:
            lista = conversas(tok, plataforma)
        except RuntimeError as e:
            pub.log(f"assistente {plataforma}: não consegui ler as conversas ({e})")
            continue
        for conv in lista:
            if feitas >= CONFIG["max_conversas_por_execucao"]:
                break
            msgs = [m for m in reversed(conv["messages"]["data"])  # da mais antiga para a mais recente
                    if not (m.get("message") or "").strip().lower().startswith(AVISOS_DO_SISTEMA)]
            if not msgs:
                continue
            ultima = msgs[-1]
            autor_ultima = (ultima.get("from") or {}).get("id")
            if autor_ultima in ids_da_pagina:
                continue  # já respondida
            if ultima["id"] in estado["tentadas"]:
                continue  # já tentamos responder esta mensagem (evita repetir chamadas ao Claude se o envio falhar)
            if agora - data(ultima["created_time"]) > timedelta(hours=CONFIG["janela_horas"]):
                continue  # fora da janela de 24h da Meta
            recentes = [m for m in msgs if agora - data(m["created_time"]) <= timedelta(days=30)]
            da_pagina = [m for m in recentes if (m.get("from") or {}).get("id") in ids_da_pagina]
            if any(LINK_BASE in (m.get("message") or "") for m in da_pagina):
                continue  # já encaminhada ao Luis
            if any(hash_texto(m.get("message")) not in do_robo for m in da_pagina):
                continue  # o Luis respondeu manualmente: o robô não se mete

            cliente_part = next((p for p in conv["participants"]["data"] if p.get("id") not in ids_da_pagina), {})
            nome = (cliente_part.get("name") or cliente_part.get("username") or "").split(" ")[0]
            historico = []
            for m in recentes:
                quem = "NEX.IA" if (m.get("from") or {}).get("id") in ids_da_pagina else "CLIENTE"
                texto = (m.get("message") or "").strip() or "[o cliente enviou um anexo: foto, áudio ou arquivo]"
                historico.append((quem, texto))

            try:
                saida = gerar(cliente, plataforma, nome, historico)
            except anthropic.APIError as e:
                pub.log(f"assistente {plataforma}: erro no Claude ({e}); tenta na próxima execução")
                continue
            if saida is None:
                saida = {"resposta": "Obrigado pela mensagem! O Luis vai continuar esse atendimento com você pelo WhatsApp: {LINK_WHATSAPP}",
                         "encaminhar": True, "resumo_para_luis": "O Claude recusou responder a esta conversa; dê uma olhada.",
                         "sugestao_preco": "", "assunto_curto": "atendimento"}

            resposta = saida["resposta"]
            if saida["encaminhar"]:
                texto_wpp = f"Oi Luis! Vim do {'Instagram' if plataforma == 'instagram' else 'Facebook'} da NEX.IA sobre {saida['assunto_curto'] or 'automação com IA'}."
                link = f"{LINK_BASE}?text={urllib.parse.quote(texto_wpp)}"
                resposta = resposta.replace("{LINK_WHATSAPP}", link) if "{LINK_WHATSAPP}" in resposta else f"{resposta}\n\n👉 {link}"

            if simular:
                pub.log(f"assistente {plataforma} {nome!r}: SIMULAÇÃO{' + ENCAMINHADO' if saida['encaminhar'] else ''} -> {resposta[:90]}...")
                if saida["encaminhar"]:
                    pub.log(f"   resumo: {saida['resumo_para_luis'][:200]} | preço: {saida['sugestao_preco'][:120]}")
                feitas += 1
                continue

            estado["tentadas"].append(ultima["id"])
            try:
                enviar(tok, env, plataforma, cliente_part.get("id"), resposta)
            except RuntimeError as e:
                pub.log(f"assistente {plataforma} {nome!r}: não consegui enviar ({e}); não vou tentar de novo esta mensagem")
                continue
            pub.log(f"assistente {plataforma} {nome!r}: enviado{' + ENCAMINHADO' if saida['encaminhar'] else ''} -> {resposta[:90]}...")
            estado["enviadas"].append(hash_texto(resposta))
            feitas += 1

            if saida["encaminhar"]:
                canal = "Instagram" if plataforma == "instagram" else "Messenger"
                contato = f"@{cliente_part.get('username')}" if plataforma == "instagram" else cliente_part.get("name", "")
                avisar_luis_whatsapp(
                    f"🔥 NEX.IA: novo lead para você\n\n"
                    f"Cliente: {contato} ({canal})\n"
                    f"Assunto: {saida['assunto_curto']}\n\n"
                    f"Resumo: {saida['resumo_para_luis']}\n\n"
                    f"💰 Sugestão de preço: {saida['sugestao_preco']}\n\n"
                    f"O cliente recebeu o link do seu WhatsApp. O robô parou de responder nessa conversa.")
                if plataforma == "messenger":
                    etiquetar_messenger(tok, cliente_part.get("id"))

    estado["enviadas"] = estado["enviadas"][-2000:]
    estado["tentadas"] = estado["tentadas"][-2000:]
    if not simular:
        ESTADO.write_text(json.dumps(estado, indent=0), encoding="utf-8")
    pub.log(f"assistente: {feitas} conversa(s) {'simuladas' if simular else 'respondidas'}")


if __name__ == "__main__":
    main()
