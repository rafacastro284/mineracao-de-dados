#!/usr/bin/env python3
"""Extrai links do YouTube dos posts da base de subreddits.

Entrada : baseReddit/<profundidade>/subreddits/*.json  (lista de posts)
Saída   : <out>/youtube_ocorrencias.jsonl  1 linha = 1 link de YouTube em 1 post
          <out>/youtube_videos.json        vídeos únicos (por video_id) com contagens
          <out>/youtube_erros.jsonl        arquivos que não puderam ser lidos

Observações:
- O campo 'url' dos posts é sempre o permalink do próprio post no Reddit, então
  os links ficam em 'title' e 'selftext'. 'text' = title + selftext, por isso
  não é varrido (duplicaria tudo).
- Um post repetido em mais de um arquivo é contado uma vez só.
- Links que não são de vídeo (canal, playlist, @handle) também são guardados,
  com kind != "video" e video_id = null.

Uso:
    python3 script1_extract_youtube_links.py
    python3 script1_extract_youtube_links.py --depth 0 --out Resultados/youtube_links
"""
import argparse
import html
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

# Raiz do projeto = primeira pasta (a partir do script, subindo) que contém baseReddit/
_here = Path(__file__).resolve().parent
ROOT = next((d for d in (_here, *_here.parents) if (d / "baseReddit").is_dir()), _here)
DEFAULT_BASE = ROOT / "baseReddit"
DEFAULT_OUT = ROOT / "Resultados" / "youtube_links"

TEXT_FIELDS = ("title", "selftext")
URL_RE = re.compile(r"https?://[^\s<>\"'\[\]]+", re.IGNORECASE)
# Links sem esquema, ex.: "youtu.be/abc" ou "www.youtube.com/watch?v=..."
BARE_YT_RE = re.compile(
    r"(?<![\w/.])(?:(?:www|m|music)\.)?(?:youtube\.com|youtu\.be)/[^\s<>\"'\[\]]+",
    re.IGNORECASE,
)
MD_ESCAPE_RE = re.compile(r"\\([_*~\\()\[\]])")
TRAILING_PUNCT =".,;:!?*_~'\"\\"
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YT_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com",
}
PATH_VIDEO_PREFIXES = ("shorts", "embed", "live", "v", "e", "video")


def clean_url(u: str) -> str:
    """Tira pontuação colada no fim e ')' que sobra de markdown [txt](url)."""
    while True:
        before = u
        u = u.rstrip(TRAILING_PUNCT)
        if u.endswith(")") and u.count(")") > u.count("("):
            u = u[:-1]
        if u == before:
            return u


def classify(url: str):
    """Retorna (kind, video_id) se for link do YouTube, senão None."""
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    if host not in YT_HOSTS:
        return None
    parts = [s for s in p.path.split("/") if s]
    qs = parse_qs(p.query)

    vid = None
    if host.endswith("youtu.be"):
        vid = parts[0] if parts else None
    elif parts[:1] == ["watch"] or (not parts and "v" in qs):
        vid = (qs.get("v") or [None])[0]
    elif len(parts) >= 2 and parts[0] in PATH_VIDEO_PREFIXES:
        vid = parts[1]
    elif parts[:1] == ["attribution_link"] and "u" in qs:
        return classify("https://www.youtube.com" + qs["u"][0])

    if vid and VIDEO_ID_RE.match(vid[:11]):
        kind = "short" if parts[:1] == ["shorts"] else "video"
        return kind, vid[:11]
    if parts[:1] == ["playlist"] or "list" in qs:
        return "playlist", None
    if parts and (parts[0].startswith("@") or parts[0] in ("channel", "c", "user")):
        return "channel", None
    return "other", None


def find_urls(text: str):
    text = html.unescape(text)  # o Reddit guarda '&amp;' no lugar de '&'
    text = MD_ESCAPE_RE.sub(r"\1", text)  # markdown escapa '_' como '\_' (quebra IDs)
    found = [clean_url(m) for m in URL_RE.findall(text)]
    # Links sem http:// (só os do YouTube, para não pegar lixo)
    no_scheme = URL_RE.sub(" ", text)
    found += ["https://" + clean_url(m) for m in BARE_YT_RE.findall(no_scheme)]
    return found


def load_posts(path: Path):
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError("formato inesperado: esperava lista de posts")
    return [p for p in data if isinstance(p, dict)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", type=Path, default=DEFAULT_BASE, help="pasta com 0/, 1/, ... (padrão: baseReddit)")
    ap.add_argument("--depth", nargs="*", help="profundidades a processar (padrão: todas)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="pasta de saída")
    ap.add_argument("--only-videos", action="store_true", help="ignora canais, playlists etc.")
    args = ap.parse_args()

    depth_dirs = sorted(d for d in args.base.iterdir() if (d / "subreddits").is_dir())
    if args.depth:
        depth_dirs = [d for d in depth_dirs if d.name in args.depth]
    if not depth_dirs:
        sys.exit(f"Nenhuma pasta <profundidade>/subreddits em {args.base}")

    args.out.mkdir(parents=True, exist_ok=True)
    stats = Counter()
    seen_posts = set()
    errors = []
    videos = defaultdict(lambda: {"ocorrencias": 0, "subreddits": Counter(), "score_total": 0})

    occ_path = args.out / "youtube_ocorrencias.jsonl"
    with occ_path.open("w", encoding="utf-8") as occ_f:
        for ddir in depth_dirs:
            files = sorted((ddir / "subreddits").glob("*.json"))
            print(f"[profundidade {ddir.name}] {len(files)} arquivos", file=sys.stderr)
            for i, path in enumerate(files, 1):
                stats["arquivos"] += 1
                try:
                    posts = load_posts(path)
                except Exception as exc:
                    errors.append({"file": str(path.relative_to(args.base)), "error": f"{type(exc).__name__}: {exc}"})
                    continue

                for post in posts:
                    stats["posts"] += 1
                    pid = post.get("id")
                    if pid in seen_posts:
                        stats["posts_duplicados"] += 1
                        continue
                    seen_posts.add(pid)

                    in_post = set()
                    for field in TEXT_FIELDS:
                        for url in find_urls(post.get(field) or ""):
                            res = classify(url)
                            if not res:
                                continue
                            kind, vid = res
                            if args.only_videos and not vid:
                                continue
                            key = vid or url
                            if key in in_post:
                                continue
                            in_post.add(key)
                            stats[f"links_{kind}"] += 1
                            occ_f.write(json.dumps({
                                "post_id": pid,
                                "subreddit": post.get("subreddit"),
                                "profundidade": ddir.name,
                                "campo": field,
                                "kind": kind,
                                "video_id": vid,
                                "url_canonica": f"https://www.youtube.com/watch?v={vid}" if vid else None,
                                "raw_url": url,
                                "post_timestamp": post.get("timestamp"),
                                "post_score": post.get("score"),
                                "post_lang": post.get("lang"),
                                "post_url": post.get("url"),
                            }, ensure_ascii=False) + "\n")
                            if vid:
                                v = videos[vid]
                                v["ocorrencias"] += 1
                                v["subreddits"][post.get("subreddit")] += 1
                                v["score_total"] += post.get("score") or 0
                    if in_post:
                        stats["posts_com_youtube"] += 1
                if i % 500 == 0:
                    print(f"  {i}/{len(files)}", file=sys.stderr)

    ranked = sorted(videos.items(), key=lambda kv: kv[1]["ocorrencias"], reverse=True)
    out_videos = [{
        "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "ocorrencias": v["ocorrencias"],
        "n_subreddits": len(v["subreddits"]),
        "subreddits": dict(v["subreddits"].most_common()),
        "score_total": v["score_total"],
    } for vid, v in ranked]
    (args.out / "youtube_videos.json").write_text(json.dumps(out_videos, ensure_ascii=False, indent=2), encoding="utf-8")
    with (args.out / "youtube_erros.jsonl").open("w", encoding="utf-8") as f:
        for e in errors:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")

    stats["videos_unicos"] = len(videos)
    stats["arquivos_com_erro"] = len(errors)
    print("\n=== Extração de links do YouTube ===")
    for k, v in sorted(stats.items()):
        print(f"{k:24s}{v}")
    print(f"\nSaída em: {args.out}")


if __name__ == "__main__":
    main()
