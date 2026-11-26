#!/usr/bin/env python3
"""ETAPA 1 - Extrair links dos posts.

Entrada : data/0/subreddits/**/*.json   (somente leitura)
Saída   : data/0/links/01_occurrences_raw.jsonl  (1 linha = 1 link encontrado em 1 post)
          data/0/links/01_extract_errors.jsonl   (arquivos/posts problemáticos)

Decisões:
- NÃO deduplica entre posts: cada (post, link) é uma linha. É isso que preserva o
  rastreio "de qual subreddit veio". A deduplicação global acontece na etapa 2,
  em outra tabela.
- Guarda a URL exatamente como foi encontrada (raw_url), só com limpeza de pontuação.
- Varre 'title' e 'selftext' separados. O campo 'text' parece ser title+selftext
  concatenados; varrê-lo duplicaria tudo.
- Também inclui o campo 'url' quando ele NÃO é o permalink do próprio post.
- Só entram subreddits EM INGLÊS (desligue com --todos-idiomas). O idioma é decidido
  por subreddit, não por post, usando o campo 'lang' dos posts:
    fração_en = posts com lang == 'en' / posts com >= 40 caracteres de texto
  Só contam posts com texto suficiente porque o detector erra muito em títulos curtos
  ('me_irl' sai como turco, 'Maybe Maybe Maybe' como somali): abaixo de 20 caracteres
  acerta inglês em ~41% dos posts; a partir de 40, em mais de 90%.
  Inglês = fração_en >= 0.5 (--min-en). Subreddits com menos de 15 posts com texto
  suficiente não têm sinal confiável e são decididos à mão em DECISAO_MANUAL.
  A tabela com a decisão de cada subreddit vai para 01_idioma_subreddits.csv.
"""
import argparse
import csv
import html
import json
import re
import sys
from collections import Counter
from urllib.parse import urlsplit

from common import (EXTRACT_ERRORS, LANG_SUBS, RAW_OCC, SUBREDDITS_DIR, ensure_out,
                    write_jsonl_atomic)

URL_RE = re.compile(r"https?://[^\s<>\"'\]]+", re.IGNORECASE)
TRAILING_PUNCT = ".,;:!?*_~'\""
TEXT_FIELDS = ("title", "selftext")

MIN_CHARS_LANG = 40      # posts mais curtos não entram na conta do idioma
MIN_POSTS_LANG = 15      # abaixo disso o subreddit vai para DECISAO_MANUAL
# Subreddits sem texto suficiente para o detector (títulos são quase só o nome do sub,
# ou só imagem). Conferidos à mão: todos são comunidades de língua inglesa.
DECISAO_MANUAL = {
    "me_irl": True, "meirl": True, "maybemaybemaybe": True, "anime_irl": True,
    "blursedimages": True, "greentext": True, "comedyheaven": True, "196": True,
    "terf_trans_alliance": True, "shitposting": True,
}


def clean_url(u: str) -> str:
    """Remove pontuação colada no fim ('veja https://a.com/x.') e ')' sobrando de
    markdown '[txt](https://a.com)', mas preserva ')' balanceado (Wikipedia: /Foo_(bar))."""
    while True:
        before = u
        u = u.rstrip(TRAILING_PUNCT)
        if u.endswith(")") and u.count(")") > u.count("("):
            u = u[:-1]
        if u == before:
            return u


def load_posts(path):
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list) or not all(isinstance(p, dict) for p in data):
        raise ValueError("formato inesperado: esperava objeto ou lista de objetos")
    return data


def is_own_permalink(url: str) -> bool:
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    return host.endswith("reddit.com") and "/comments/" in p.path


def post_text(post) -> str:
    return f"{post.get('title') or ''} {post.get('selftext') or ''}".strip()


def classify_languages(posts_by_sub, min_en):
    """Decide, para cada subreddit, se ele é de língua inglesa. Devolve {sub_lower: bool}
    e as linhas da tabela de auditoria."""
    decisions, rows = {}, []
    for sub, posts in sorted(posts_by_sub.items()):
        langs = Counter(p.get("lang") or "unknown" for p in posts)
        reliable = [p for p in posts if len(post_text(p)) >= MIN_CHARS_LANG]
        n_en = sum(p.get("lang") == "en" for p in reliable)
        frac = n_en / len(reliable) if reliable else None
        if len(reliable) >= MIN_POSTS_LANG:
            is_en, method = frac >= min_en, "automatico"
        elif sub in DECISAO_MANUAL:
            is_en, method = DECISAO_MANUAL[sub], "manual"
        else:
            sys.exit(f"r/{sub} tem só {len(reliable)} posts com texto suficiente para "
                     "detectar o idioma: decida à mão em DECISAO_MANUAL.")
        decisions[sub] = is_en
        rows.append({
            "subreddit": sub, "posts": len(posts), "posts_com_texto": len(reliable),
            "fracao_en": "" if frac is None else round(frac, 3),
            "idiomas_mais_comuns": " ".join(f"{k}:{v}" for k, v in langs.most_common(3)),
            "metodo": method, "ingles": is_en,
        })
    return decisions, rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--min-en", type=float, default=0.5,
                    help="fração mínima de posts em inglês para o subreddit entrar (padrão 0.5)")
    ap.add_argument("--todos-idiomas", action="store_true",
                    help="não filtra por idioma (comportamento antigo)")
    args = ap.parse_args()
    ensure_out()
    stats = Counter({"posts_duplicados_ignorados": 0, "posts_com_url_nao_permalink": 0})  # zeros aparecem no relatório
    seen_posts = set()
    occurrences, errors = [], []

    files = sorted(SUBREDDITS_DIR.rglob("*.json"))
    if not files:
        sys.exit(f"Nenhum .json em {SUBREDDITS_DIR}")

    # 1ª passada: carrega e deduplica os posts (o idioma precisa de todos os posts do sub)
    valid_posts = []                             # (arquivo, post)
    posts_by_sub = {}
    for path in files:
        stats["arquivos"] += 1
        rel = path.relative_to(SUBREDDITS_DIR).as_posix()
        try:
            posts = load_posts(path)
        except Exception as exc:  # JSON inválido, encoding, etc.
            errors.append({"file": rel, "error": f"{type(exc).__name__}: {exc}"})
            continue
        for post in posts:
            stats["posts"] += 1
            post_id, sub = post.get("id"), post.get("subreddit")
            if not post_id or not sub:
                errors.append({"file": rel, "error": "post sem id ou subreddit"})
                continue
            if post_id in seen_posts:           # mesmo post em 2 arquivos: não conta 2x
                stats["posts_duplicados_ignorados"] += 1
                continue
            seen_posts.add(post_id)
            valid_posts.append((rel, post))
            posts_by_sub.setdefault(sub.lower(), []).append(post)

    decisions, lang_rows = classify_languages(posts_by_sub, args.min_en)
    with LANG_SUBS.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(lang_rows[0]))
        w.writeheader()
        w.writerows(lang_rows)
    stats["subreddits"] = len(decisions)
    stats["subreddits_em_ingles"] = sum(decisions.values())

    # 2ª passada: extrai os links (só dos subreddits em inglês, salvo --todos-idiomas)
    for rel, post in valid_posts:
        post_id, sub = post["id"], post["subreddit"]
        if not args.todos_idiomas and not decisions[sub.lower()]:
            stats["posts_ignorados_outro_idioma"] += 1
            continue
        candidates = []                      # (campo, texto)
        for field in TEXT_FIELDS:
            candidates.append((field, post.get(field) or ""))
        url_field = post.get("url") or ""
        if url_field and not is_own_permalink(url_field):
            candidates.append(("url", url_field))
            stats["posts_com_url_nao_permalink"] += 1

        found_in_post = set()                # 1 ocorrência por (post, url)
        for field, text in candidates:
            text = html.unescape(text)       # reddit guarda '&amp;' no lugar de '&'
            for match in URL_RE.findall(text):
                raw = clean_url(match)
                if len(raw) < 11 or raw in found_in_post:
                    continue
                found_in_post.add(raw)
                occurrences.append({
                    "post_id": post_id,
                    "subreddit": sub,
                    "post_timestamp": post.get("timestamp"),
                    "source_file": rel,
                    "field": field,
                    "raw_url": raw,
                })
        if found_in_post:
            stats["posts_com_links"] += 1

    n = write_jsonl_atomic(RAW_OCC, occurrences)
    write_jsonl_atomic(EXTRACT_ERRORS, errors)

    print("=== Etapa 1: extração ===")
    for k, v in stats.items():
        print(f"{k:32s}{v}")
    print(f"{'ocorrências de links':32s}{n}")
    print(f"{'erros (ver 01_extract_errors)':32s}{len(errors)}")


if __name__ == "__main__":
    main()
