#!/usr/bin/env python3
"""Bot do Telegram que monitora feeds RSS sobre o Flamengo.

Uso:
    export TELEGRAM_BOT_TOKEN="123456:ABC..."
    export TELEGRAM_CHAT_ID="@seu_canal"   # ou o ID numérico
    python bot_flamengo.py --verificar   # testa os feeds
    python bot_flamengo.py               # fica rodando, a cada 5 minutos
    python bot_flamengo.py --uma-vez     # um ciclo e encerra (GitHub Actions)
"""
import calendar
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import feedparser
import requests

BASE = Path(__file__).resolve().parent
ARQ_FEEDS = BASE / "feeds.json"
ARQ_ENVIADOS = BASE / "enviados.json"

INTERVALO = 5 * 60          # segundos
MAX_IDS_POR_FEED = 1000     # limita o crescimento do JSON
MAX_RESUMO = 400
PAUSA_ENVIO = 3             # evita o limite de mensagens do Telegram
PAUSA_FEEDS = 2             # segundos entre a leitura de um feed e outro
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
PALAVRAS_PADRAO = ["Flamengo", "Fla"]

log = logging.getLogger("flabot")


def carregar_json(caminho, padrao):
    if not caminho.exists():
        return padrao
    # Um JSON corrompido interrompe o bot, para não reenviar tudo.
    return json.loads(caminho.read_text(encoding="utf-8"))


def salvar_json(caminho, dados):
    """Gravação atômica: não corrompe o arquivo se o processo cair."""
    tmp = caminho.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, caminho)


def limpar_html(texto):
    texto = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", texto or "")
    texto = re.sub(r"<[^>]+>", " ", texto)
    return " ".join(html.unescape(texto).split())


def cortar(texto, limite):
    if len(texto) <= limite:
        return texto
    return texto[:limite].rsplit(" ", 1)[0] + "…"


def id_do_item(item):
    base = item.get("id") or item.get("link") or item.get("title", "")
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


def passa_filtro(item, palavras):
    """Busca por palavra inteira: 'Fla' não casa com 'inflação' ou 'Flávio'."""
    conteudo = " ".join(c.get("value", "") for c in item.get("content", []))
    texto = limpar_html(f"{item.get('title', '')} {item.get('summary', '')} {conteudo}")
    padrao = r"\b(?:" + "|".join(map(re.escape, palavras)) + r")\b"
    return re.search(padrao, texto, re.IGNORECASE) is not None


def formatar(item, fonte):
    titulo = cortar(limpar_html(item.get("title")) or "(sem título)", 300)
    resumo = cortar(limpar_html(item.get("summary")), MAX_RESUMO)
    link = item.get("link", "")
    partes = [f"🔴⚫ <b>{html.escape(titulo)}</b>"]
    if resumo and resumo != titulo:
        partes.append(html.escape(resumo))
    partes.append(f"📰 {html.escape(fonte)}")
    if link:
        partes.append(f'🔗 <a href="{html.escape(link)}">Ler matéria completa</a>')
    return "\n\n".join(partes)


def enviar(token, chat_id, texto, tentativas=3):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for _ in range(tentativas):
        try:
            r = requests.post(url, json={"chat_id": chat_id, "text": texto,
                                         "parse_mode": "HTML"}, timeout=20)
        except requests.RequestException as e:
            # Não registra a exceção inteira: a URL contém o token.
            log.error("Falha de rede no Telegram: %s", type(e).__name__)
            return False
        if r.ok:
            return True
        if r.status_code == 429:
            espera = r.json().get("parameters", {}).get("retry_after", 30)
            time.sleep(espera + 1)
            continue
        log.error("Telegram respondeu %s: %s", r.status_code, r.text[:200])
        return False
    return False


def baixar_feed(url):
    r = requests.get(url, timeout=20,
                     headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    feed = feedparser.parse(r.content)
    if not feed.entries and (feed.bozo or not feed.get("version")):
        raise ValueError("a resposta não é um feed RSS/Atom válido")
    return feed


def data_item(item):
    t = item.get("published_parsed") or item.get("updated_parsed")
    return calendar.timegm(t) if t else 0


def processar_feed(cfg, estado, token, chat_id):
    url, nome = cfg["url"], cfg.get("nome", cfg["url"])
    feed = baixar_feed(url)
    itens = sorted(feed.entries, key=data_item)   # mais antigos primeiro
    if cfg.get("estrangeiro"):
        palavras = cfg.get("palavras") or PALAVRAS_PADRAO
        itens = [i for i in itens if passa_filtro(i, palavras)]

    # Primeira leitura de um feed: só memoriza, para não inundar o chat.
    if url not in estado:
        estado[url] = [id_do_item(i) for i in itens][-MAX_IDS_POR_FEED:]
        salvar_json(ARQ_ENVIADOS, estado)
        log.info("%s: %d itens antigos memorizados", nome, len(estado[url]))
        return

    for item in itens:
        uid = id_do_item(item)
        # Compara com todos os feeds: evita repetir o mesmo item entre fontes.
        if any(uid in ids for ids in estado.values()):
            continue
        if enviar(token, chat_id, formatar(item, nome)):
            estado[url] = (estado[url] + [uid])[-MAX_IDS_POR_FEED:]
            salvar_json(ARQ_ENVIADOS, estado)
            log.info("Enviado: %s", item.get("title"))
        time.sleep(PAUSA_ENVIO)


def ciclo(token, chat_id):
    # Relido a cada ciclo: dá para editar feeds.json sem reiniciar.
    feeds = carregar_json(ARQ_FEEDS, [])
    estado = carregar_json(ARQ_ENVIADOS, {})
    for n, cfg in enumerate(feeds):
        if n:
            time.sleep(PAUSA_FEEDS)
        try:
            processar_feed(cfg, estado, token, chat_id)
        except Exception as e:  # um feed com problema não derruba os outros
            log.warning("Erro em %s: %s", cfg.get("nome", cfg.get("url")), e)


def verificar():
    """Testa cada feed sem enviar nada ao Telegram."""
    for n, cfg in enumerate(carregar_json(ARQ_FEEDS, [])):
        if n:
            time.sleep(PAUSA_FEEDS)
        try:
            print(f"OK    {cfg['nome']}: {len(baixar_feed(cfg['url']).entries)} itens")
        except Exception as e:
            print(f"FALHA {cfg['nome']}: {e}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if "--verificar" in sys.argv:
        return verificar()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        sys.exit("Defina TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID.")
    if not ARQ_FEEDS.exists():
        sys.exit("Arquivo feeds.json não encontrado.")
    if "--uma-vez" in sys.argv:
        # Erros de configuração sobem e fazem a execução falhar.
        ciclo(token, chat_id)
        return
    while True:
        inicio = time.monotonic()
        try:
            ciclo(token, chat_id)
        except (OSError, ValueError) as e:
            log.error("Erro ao ler feeds.json ou enviados.json: %s", e)
        time.sleep(max(0, INTERVALO - (time.monotonic() - inicio)))


if __name__ == "__main__":
    main()
