"""Resposta automática aos comentários com palavra-chave (Instagram + Facebook da NEX.IA).

Lê os comentários dos posts publicados (agenda.json) e, quando um comentário tem a palavra-chave
do post (respostas.json):
  1. tenta mandar o conteúdo por direct (resposta privada ao comentário), se "direct_ativo";
  2. responde no comentário ("Te mandei no direct!" ou, se o direct falhar, a resposta completa).
Não repete: pula comentários que a página já respondeu.

Uso:
    python publicador/responder.py            # responde de verdade
    python publicador/responder.py --simular  # só mostra o que responderia
Permissões: instagram_manage_comments, pages_manage_engagement, pages_read_user_content;
para o direct: instagram_manage_messages, pages_messaging, pages_manage_metadata (+ Acesso Avançado aprovado pela Meta).
"""
import json
import re
import sys
import time
import unicodedata
import zlib
from datetime import datetime, timedelta

import publicar as pub

RESPOSTAS = pub.HERE / "respostas.json"
DIAS = 60             # só olha posts publicados nos últimos 60 dias
MAX_POR_EXECUCAO = 40
PAUSA = 3             # segundos entre respostas, para não parecer spam


def normalizar(texto):
    sem_acento = "".join(c for c in unicodedata.normalize("NFKD", texto or "") if not unicodedata.combining(c))
    return re.findall(r"[A-Z0-9]+", sem_acento.upper())


def escolher_resposta(regra, texto, comment_id):
    """Devolve o modelo de resposta se o comentário pedir, ou None."""
    tokens = normalizar(texto)
    if "numeros" in regra:
        if len(tokens) <= 4:
            for t in tokens:
                if t in regra["numeros"]:
                    return regra["numeros"][t]
        return None
    for palavra in regra["palavras"]:
        # palavra curta (ex.: IA) só vale em comentário curto, para não responder a qualquer frase
        if palavra in tokens and (len(palavra) > 3 or len(tokens) <= 4):
            opcoes = regra["respostas"]
            return opcoes[zlib.crc32(comment_id.encode()) % len(opcoes)]
    return None


def paginar(path, token, **params):
    data = pub.api("GET", path, token, **params)
    while True:
        yield from data.get("data", [])
        prox = data.get("paging", {}).get("next")
        if not prox:
            return
        data = pub.requests.get(prox, timeout=60).json()


def comentarios_instagram(tok, media_id):
    return paginar(f"{media_id}/comments", tok, limit=50,
                   fields="id,text,username,timestamp,replies{username}")


def comentarios_facebook(tok, post_id):
    return paginar(f"{post_id}/comments", tok, limit=100, filter="toplevel",
                   fields="id,message,from{id,name},comments.limit(50){from{id}}")


def main():
    simular = "--simular" in sys.argv
    regras = json.loads(RESPOSTAS.read_text(encoding="utf-8"))
    env = pub.ler_env()
    tok = env["NEXIA_PAGE_TOKEN"]
    pagina = pub.conferir_pagina(tok)
    meu_ig = pagina.get("instagram_business_account", {}).get("username", "")
    limite = pub.agora() - timedelta(days=DIAS)
    feitas = 0

    direct_ligado = {"IG": regras.get("direct_ativo", False), "FB": regras.get("direct_ativo", False)}

    def enviar_direct(canal, comment_id, mensagem):
        """Resposta privada (direct/Messenger) ao autor do comentário. Devolve True se enviou."""
        corpo = {"recipient": json.dumps({"comment_id": comment_id}),
                 "message": json.dumps({"text": mensagem}, ensure_ascii=False)}
        caminhos = [f"{pub.PAGE_ID_NEXIA}/messages"] + ([f"{env['NEXIA_IG_ID']}/messages"] if canal == "IG" else [])
        erro = None
        for path in caminhos:
            try:
                pub.api("POST", path, tok, **corpo)
                return True
            except RuntimeError as e:
                erro = e
        pub.log(f"{canal}: direct não enviado ({erro}). Respondendo só no comentário.")
        if any(k in str(erro).lower() for k in ("permission", "permiss", "(#10)", "(#200)", "(#3)")):
            direct_ligado[canal] = False  # sem permissão: não tenta mais nesta execução
        return False

    def responder(canal, post_id, comment_id, texto, regra, modelo, u, alvo):
        nonlocal feitas
        dm = regra.get("direct") if direct_ligado[canal] else None
        if simular:
            acao, resposta = ("SIMULAÇÃO direct+comentário" if dm else "SIMULAÇÃO"), modelo
        else:
            if dm and enviar_direct(canal, comment_id, dm):
                opcoes = regras["publica_apos_direct"]
                acao, resposta = "direct + comentário", opcoes[zlib.crc32(comment_id.encode()) % len(opcoes)]
            else:
                acao, resposta = "comentário", modelo
        resposta = resposta.replace("{u}", u).strip()
        if not simular:
            path = f"{comment_id}/replies" if canal == "IG" else f"{comment_id}/comments"
            pub.api("POST", path, tok, message=resposta)
            time.sleep(PAUSA)
        feitas += 1
        pub.log(f"{canal} {post_id}: {acao} {alvo!r} ({texto[:40]!r}) -> {resposta[:60]}...")

    for post in pub.carregar()["posts"]:
        regra = regras.get(post.get("regra", post["id"]))
        if not regra or post["status"] != "publicado":
            continue
        quando = datetime.strptime(post["quando"], "%Y-%m-%d %H:%M")
        if quando < limite:
            continue

        # ---- Instagram
        ig = post.get("instagram", {}).get("id")
        if ig:
            for c in comentarios_instagram(tok, ig):
                if feitas >= MAX_POR_EXECUCAO:
                    break
                usuario = c.get("username")
                if not usuario and not simular:
                    pub.log("IG: o token não mostra o autor dos comentários (falta instagram_manage_comments). Pulando o Instagram.")
                    break
                if usuario == meu_ig:
                    continue
                if any(r.get("username") == meu_ig for r in c.get("replies", {}).get("data", [])):
                    continue  # já respondido
                modelo = escolher_resposta(regra, c.get("text"), c["id"])
                if modelo:
                    u = f"@{usuario}" if usuario else ""
                    responder("IG", post["id"], c["id"], c.get("text", ""), regra, modelo, u, usuario)

        # ---- Facebook
        fb = post.get("facebook", {}).get("id")
        if fb:
            try:
                comentarios = list(comentarios_facebook(tok, fb))
            except RuntimeError as e:
                pub.log(f"FB {post['id']}: não consegui ler os comentários ({e})")
                comentarios = []
            for c in comentarios:
                if feitas >= MAX_POR_EXECUCAO:
                    break
                autor = c.get("from") or {}
                if autor.get("id") == pub.PAGE_ID_NEXIA:
                    continue
                if any((r.get("from") or {}).get("id") == pub.PAGE_ID_NEXIA for r in c.get("comments", {}).get("data", [])):
                    continue  # já respondido
                modelo = escolher_resposta(regra, c.get("message"), c["id"])
                if modelo:
                    nome = (autor.get("name") or "").split(" ")[0]
                    responder("FB", post["id"], c["id"], c.get("message", ""), regra, modelo, nome, nome)

    pub.log(f"respostas: {feitas} {'simuladas' if simular else 'enviadas'}")


if __name__ == "__main__":
    main()
