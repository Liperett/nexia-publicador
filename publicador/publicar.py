"""Publicador automático da NEX.IA (Instagram + Facebook) via API oficial da Meta.

Trava de segurança: só publica na página cujo ID está em PAGE_ID_NEXIA e cujo nome contém "NEX".
Qualquer outra página (Deephouserett, MEI no Limite...) é recusada antes de qualquer envio.

Comandos:
    python publicador/publicar.py verificar              # testa token, página e Instagram
    python publicador/publicar.py listar                 # mostra a agenda
    python publicador/publicar.py publicar carrossel-01  # publica um post agora (IG + FB)
    python publicador/publicar.py agenda                 # publica os posts pendentes cujo horário já passou
Vídeo (Reels): entrada da agenda com "video": URL pública do MP4 e "legenda": caminho do .md (a partir de marketing/).
Story (só Instagram): entrada com "story": URL pública de um JPG ou MP4 9:16 (sem legenda; a API não aceita figurinha de link).
Opção: --destino instagram|facebook|ambos (padrão: ambos)
"""
import io
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image

if sys.stdout:  # pythonw (tarefa agendada) roda sem console
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
HERE = ROOT / "publicador"
AGENDA = HERE / "agenda.json"
LOG = HERE / "log.txt"
ENV = ROOT / ".env"
MARKETING = ROOT / "marketing"

GRAPH = "https://graph.facebook.com/v23.0"
PAGE_ID_NEXIA = "1522281487990574"  # página NEX.IA. NÃO alterar.
FUSO = ZoneInfo("America/Sao_Paulo")  # horários da agenda são de Brasília (a nuvem roda em UTC)


def agora():
    return datetime.now(FUSO).replace(tzinfo=None)


# ---------- utilidades ----------

def log(msg):
    linha = f"[{agora():%Y-%m-%d %H:%M:%S}] {msg}"
    if sys.stdout:
        print(linha)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(linha + "\n")


def ler_env():
    env = {}
    if ENV.exists():
        for linha in ENV.read_text(encoding="utf-8").splitlines():
            if "=" in linha and not linha.strip().startswith("#"):
                k, v = linha.split("=", 1)
                env[k.strip()] = v.strip()
    for k in ("NEXIA_PAGE_TOKEN", "NEXIA_IG_ID"):
        env[k] = os.environ.get(k) or env.get(k)  # na nuvem (GitHub Actions) vem dos segredos
        if not env.get(k):
            sys.exit(f"Falta {k} no .env. Rode antes: python publicador/configurar_token.py")
    return env


def api(method, path, token, **params):
    params["access_token"] = token
    files = params.pop("files", None)
    r = requests.request(method, f"{GRAPH}/{path}", data=params if method == "POST" else None,
                         params=None if method == "POST" else params, files=files, timeout=120)
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"{path}: {data['error'].get('message')}")
    return data


def conferir_pagina(token):
    """Trava de segurança: garante que o token é da página NEX.IA."""
    p = api("GET", "me", token, fields="id,name,instagram_business_account{id,username}")
    if p["id"] != PAGE_ID_NEXIA or "NEX" not in p["name"].upper():
        raise SystemExit(f"BLOQUEADO: o token é da página '{p['name']}' ({p['id']}), não da NEX.IA.")
    return p


def legenda(post_id, arquivo=None):
    texto = (MARKETING / (arquivo or f"{post_id}/legenda.md")).read_text(encoding="utf-8")
    return re.split(r"^## Legenda.*$", texto, flags=re.M)[-1].strip()


def slides(post_id):
    pasta = MARKETING / post_id / "slides"
    fs = sorted(pasta.glob("slide_*.png"), key=lambda f: int(f.stem.split("_")[1]))
    if not 1 <= len(fs) <= 10:
        raise SystemExit(f"{post_id}: o post precisa de 1 a 10 imagens (tem {len(fs)}).")
    return fs


def jpeg(path):
    buf = io.BytesIO()
    Image.open(path).convert("RGB").save(buf, "JPEG", quality=92)
    return buf.getvalue()


# ---------- publicação ----------

def subir_fotos(env, fs):
    """Sobe as imagens na página como fotos não publicadas. Servem para o post do FB e como URL pública para o IG."""
    ids, urls = [], []
    for f in fs:
        r = api("POST", f"{PAGE_ID_NEXIA}/photos", env["NEXIA_PAGE_TOKEN"], published="false",
                files={"source": (f.stem + ".jpg", jpeg(f), "image/jpeg")})
        ids.append(r["id"])
        imgs = api("GET", r["id"], env["NEXIA_PAGE_TOKEN"], fields="images")["images"]
        urls.append(max(imgs, key=lambda i: i["width"])["source"])
    return ids, urls


def publicar_facebook(env, foto_ids, texto):
    params = {f"attached_media[{i}]": json.dumps({"media_fbid": fid}) for i, fid in enumerate(foto_ids)}
    r = api("POST", f"{PAGE_ID_NEXIA}/feed", env["NEXIA_PAGE_TOKEN"], message=texto, **params)
    return r["id"]


def esperar_container(token, cid):
    for _ in range(30):
        st = api("GET", cid, token, fields="status_code")["status_code"]
        if st == "FINISHED":
            return
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"container {cid} com status {st}")
        time.sleep(3)
    raise RuntimeError(f"container {cid} não ficou pronto")


def publicar_instagram(env, urls, texto):
    tok, ig = env["NEXIA_PAGE_TOKEN"], env["NEXIA_IG_ID"]
    if len(urls) == 1:  # post de imagem única (19/11/2026)
        car = api("POST", f"{ig}/media", tok, image_url=urls[0], caption=texto)["id"]
        esperar_container(tok, car)
        media = api("POST", f"{ig}/media_publish", tok, creation_id=car)["id"]
        link = api("GET", media, tok, fields="permalink").get("permalink", "")
        return media, link
    filhos = []
    for u in urls:
        c = api("POST", f"{ig}/media", tok, image_url=u, is_carousel_item="true")["id"]
        esperar_container(tok, c)
        filhos.append(c)
    car = api("POST", f"{ig}/media", tok, media_type="CAROUSEL", children=",".join(filhos), caption=texto)["id"]
    esperar_container(tok, car)
    media = api("POST", f"{ig}/media_publish", tok, creation_id=car)["id"]
    link = api("GET", media, tok, fields="permalink").get("permalink", "")
    return media, link


def publicar_reels_instagram(env, video_url, texto):
    tok, ig = env["NEXIA_PAGE_TOKEN"], env["NEXIA_IG_ID"]
    c = api("POST", f"{ig}/media", tok, media_type="REELS", video_url=video_url, caption=texto, share_to_feed="true")["id"]
    for _ in range(60):  # vídeo demora mais que foto para processar
        st = api("GET", c, tok, fields="status_code")["status_code"]
        if st == "FINISHED":
            break
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"container {c} com status {st}")
        time.sleep(5)
    else:
        raise RuntimeError(f"container {c} não ficou pronto")
    media = api("POST", f"{ig}/media_publish", tok, creation_id=c)["id"]
    link = api("GET", media, tok, fields="permalink").get("permalink", "")
    return media, link


def publicar_reels_facebook(env, video_url, texto):
    """Reels da página do Facebook: inicia o envio, o Facebook baixa o vídeo da URL e publica."""
    tok = env["NEXIA_PAGE_TOKEN"]
    ini = api("POST", f"{PAGE_ID_NEXIA}/video_reels", tok, upload_phase="start")
    vid = ini["video_id"]
    up = requests.post(ini.get("upload_url") or f"https://rupload.facebook.com/video-upload/v23.0/{vid}", timeout=300,
                       headers={"Authorization": f"OAuth {tok}", "file_url": video_url}).json()
    if not up.get("success"):
        raise RuntimeError(f"video_reels upload: {up}")
    fim = api("POST", f"{PAGE_ID_NEXIA}/video_reels", tok, upload_phase="finish", video_id=vid,
              video_state="PUBLISHED", description=texto)
    if not fim.get("success"):
        raise RuntimeError(f"video_reels finish: {fim}")
    return vid


def publicar_video_facebook(env, video_url, texto):
    try:
        return publicar_reels_facebook(env, video_url, texto)
    except Exception as e:  # noqa: BLE001 — reserva: vídeo comum da página
        log(f"Reels do Facebook falhou ({e}); publicando como vídeo comum")
    r = requests.post(f"{GRAPH}/{PAGE_ID_NEXIA}/videos", timeout=300,
                      data={"file_url": video_url, "description": texto, "access_token": env["NEXIA_PAGE_TOKEN"]}).json()
    if "error" in r:
        raise RuntimeError(f"videos: {r['error'].get('message')}")
    return r["id"]


def ja_no_instagram(env, texto):
    """Proteção extra contra post duplicado: a legenda já aparece nos últimos posts do IG?"""
    ultimos = api("GET", f"{env['NEXIA_IG_ID']}/media", env["NEXIA_PAGE_TOKEN"], fields="caption,permalink", limit=15)
    inicio = texto.strip()[:80]
    return next((m for m in ultimos.get("data", []) if (m.get("caption") or "").strip()[:80] == inicio), None)


def ja_no_facebook(env, texto):
    """Proteção contra post duplicado no Facebook: a legenda já aparece nos últimos posts da página?"""
    ultimos = api("GET", f"{PAGE_ID_NEXIA}/published_posts", env["NEXIA_PAGE_TOKEN"], fields="id,message", limit=15)
    inicio = texto.strip()[:80]
    return next((m for m in ultimos.get("data", []) if (m.get("message") or "").strip()[:80] == inicio), None)


def publicar_story(env, url):
    tok, ig = env["NEXIA_PAGE_TOKEN"], env["NEXIA_IG_ID"]
    campo = "video_url" if url.lower().endswith(".mp4") else "image_url"
    c = api("POST", f"{ig}/media", tok, media_type="STORIES", **{campo: url})["id"]
    for _ in range(60):
        st = api("GET", c, tok, fields="status_code")["status_code"]
        if st == "FINISHED":
            break
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"container {c} com status {st}")
        time.sleep(5)
    else:
        raise RuntimeError(f"container {c} não ficou pronto")
    return api("POST", f"{ig}/media_publish", tok, creation_id=c)["id"]


def publicar(post, env, destino="ambos"):
    pid = post["id"]
    if post.get("story"):  # Story: só Instagram, sem legenda
        if not post.get("instagram"):
            media = publicar_story(env, post["story"])
            post["instagram"] = {"id": media, "em": f"{agora():%Y-%m-%d %H:%M}"}
            log(f"{pid}: Story no Instagram OK ({media})")
        post["status"] = "publicado"
        return
    texto = legenda(pid, post.get("legenda"))
    if destino in ("ambos", "instagram") and not post.get("instagram"):
        existente = ja_no_instagram(env, texto)
        if existente:
            log(f"{pid}: já está no Instagram ({existente.get('permalink')}), não vou repetir")
            post["instagram"] = {"id": existente["id"], "link": existente.get("permalink", ""), "em": "já existia"}
    video = post.get("video")
    fs = None if video else slides(pid)
    if destino in ("ambos", "facebook") and not post.get("facebook"):
        existente = ja_no_facebook(env, texto)
        if existente:
            log(f"{pid}: já está no Facebook ({existente['id']}), não vou repetir")
            post["facebook"] = {"id": existente["id"], "link": f"https://www.facebook.com/{existente['id']}", "em": "já existia"}
    if post.get("instagram") and post.get("facebook"):
        post["status"] = "publicado"
        return
    if video:
        if destino in ("ambos", "instagram") and not post.get("instagram"):
            media, link = publicar_reels_instagram(env, video, texto)
            post["instagram"] = {"id": media, "link": link, "em": f"{agora():%Y-%m-%d %H:%M}"}
            log(f"{pid}: Instagram (Reels) OK {link}")
        if destino in ("ambos", "facebook") and not post.get("facebook"):
            fb = publicar_video_facebook(env, video, texto)
            post["facebook"] = {"id": fb, "link": f"https://www.facebook.com/{fb}", "em": f"{agora():%Y-%m-%d %H:%M}"}
            log(f"{pid}: Facebook (vídeo) OK {fb}")
        if post.get("instagram") and post.get("facebook"):
            post["status"] = "publicado"
        return
    log(f"{pid}: subindo {len(fs)} imagens")
    foto_ids, urls = subir_fotos(env, fs)
    if destino in ("ambos", "instagram") and not post.get("instagram"):
        media, link = publicar_instagram(env, urls, texto)
        post["instagram"] = {"id": media, "link": link, "em": f"{agora():%Y-%m-%d %H:%M}"}
        log(f"{pid}: Instagram OK {link}")
    if destino in ("ambos", "facebook") and not post.get("facebook"):
        fb = publicar_facebook(env, foto_ids, texto)
        post["facebook"] = {"id": fb, "link": f"https://www.facebook.com/{fb}", "em": f"{agora():%Y-%m-%d %H:%M}"}
        log(f"{pid}: Facebook OK {fb}")
    if post.get("instagram") and post.get("facebook"):
        post["status"] = "publicado"


# ---------- agenda ----------

def carregar():
    return json.loads(AGENDA.read_text(encoding="utf-8"))


def salvar(ag):
    AGENDA.write_text(json.dumps(ag, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    destino = "ambos"
    if "--destino" in args:
        destino = args[args.index("--destino") + 1]
    cmd = args[0]
    ag = carregar()

    if cmd == "listar":
        for p in ag["posts"]:
            print(f"{p['quando']}  {p['status']:<10} {p['id']}  {p['tema']}")
        return

    env = ler_env()
    pagina = conferir_pagina(env["NEXIA_PAGE_TOKEN"])

    if cmd == "verificar":
        ig = pagina.get("instagram_business_account", {})
        print(f"OK: página '{pagina['name']}' ({pagina['id']}), Instagram @{ig.get('username')} ({ig.get('id')})")
        if ig.get("id") != env["NEXIA_IG_ID"]:
            sys.exit("ATENÇÃO: o NEXIA_IG_ID do .env não bate com o Instagram ligado à página.")
        return

    if cmd == "publicar":
        post = next((p for p in ag["posts"] if p["id"] == args[1]), None)
        if not post:
            sys.exit(f"{args[1]} não está na agenda.")
        if post["status"] == "publicado":
            sys.exit(f"{post['id']} já foi publicado.")
        try:
            publicar(post, env, destino)
        finally:
            salvar(ag)
        return

    if cmd == "agenda":
        if not os.environ.get("GITHUB_ACTIONS") and "--local" not in args:
            log("agenda: recusado fora da nuvem (a agenda oficial roda no GitHub Actions; use --local para forçar)")
            return
        agora_ = agora()
        pendentes = [p for p in ag["posts"]  # "pausado" fica parado até voltar a "pendente"
                     if p["status"] not in ("publicado", "pausado") and datetime.strptime(p["quando"], "%Y-%m-%d %H:%M") <= agora_]
        if not pendentes:
            log("agenda: nada para publicar agora")
        for post in pendentes[:1]:  # no máximo 1 por execução, para não despejar vários de uma vez
            try:
                publicar(post, env)
            except Exception as e:  # noqa: BLE001 — registra e tenta de novo na próxima execução
                log(f"{post['id']}: ERRO {e}")
            finally:
                salvar(ag)
        return

    sys.exit(__doc__)


if __name__ == "__main__":
    main()
