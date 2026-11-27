#!/usr/bin/env python3
"""Coleta título e descrição dos vídeos do YouTube e detecta o idioma (langdetect).

Entrada : Resultados/youtube_links/youtube_videos.json   (saída do script1)
Saída   : Resultados/youtube_metadados/metadados.jsonl     1 linha por vídeo (todos, inclusive erros)
          Resultados/youtube_metadados/videos_en.json      só os vídeos detectados como inglês
          Resultados/youtube_metadados/resumo_idiomas.json contagem de vídeos por idioma
          Resultados/youtube_metadados/metadados_youtube.xlsx planilha com abas
              videos_en (filtrados), todos (inclui indisponíveis) e idiomas

Como funciona:
- Para cada video_id, o yt-dlp lê a página do vídeo (sem baixar nada) e devolve
  título, descrição, canal, duração etc.
- O idioma é detectado com langdetect sobre "título + descrição", depois de
  tirar URLs, @menções, #hashtags e e-mails (que atrapalham a detecção).
- A detecção do langdetect é aleatória por padrão; fixamos a semente
  (DetectorFactory.seed = 0) para o resultado ser sempre o mesmo.
- Retomável: vídeos já presentes em metadados.jsonl são pulados. Se cair a
  internet ou você interromper com Ctrl+C, é só rodar de novo.

Uso:
    pip install langdetect yt-dlp
    python3 script2_coletar_metadados_youtube.py
    python3 script2_coletar_metadados_youtube.py --limite 20        # teste rápido
    python3 script2_coletar_metadados_youtube.py --workers 8 --prob-min 0.9
    python3 script2_coletar_metadados_youtube.py --refazer-erros    # tenta de novo os que falharam
    export YOUTUBE_API_KEY="sua-chave"
    python3 script2_coletar_metadados_youtube.py --api-falhas       # recupera pela API oficial
                                                                     # os que o yt-dlp não leu
"""
import argparse
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    import yt_dlp
    from langdetect import DetectorFactory, detect_langs
    from langdetect.lang_detect_exception import LangDetectException
except ImportError as exc:
    sys.exit(f"Falta biblioteca: {exc.name}. Instale com: pip install langdetect yt-dlp")

DetectorFactory.seed = 0  # resultados reproduzíveis

_here = Path(__file__).resolve().parent
ROOT = next((d for d in (_here, *_here.parents) if (d / "Resultados").is_dir()), _here)
DEFAULT_IN = ROOT / "Resultados" / "youtube_links" / "youtube_videos.json"
DEFAULT_OUT = ROOT / "Resultados" / "youtube_metadados"

# Ruído comum em descrições do YouTube que confunde o detector de idioma
NOISE_RE = re.compile(
    r"https?://\S+|www\.\S+|\S+@\S+\.\S+|[@#]\w+|\d+:\d+(?::\d+)?",
    re.IGNORECASE,
)
YDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "noplaylist": True,
    # não precisamos dos formatos de vídeo, só dos metadados
    "extractor_args": {"youtube": {"skip": ["dash", "hls"]}},
}


def limpar_texto(texto: str) -> str:
    texto = NOISE_RE.sub(" ", texto or "")
    return re.sub(r"\s+", " ", texto).strip()


def detectar_idioma(titulo: str, descricao: str):
    """Retorna (idioma, probabilidade, texto_usado). Usa título + descrição;
    se a descrição estiver vazia, usa só o título (menos confiável)."""
    texto = limpar_texto(f"{titulo}. {descricao}")
    if len(re.sub(r"[\W\d_]", "", texto)) < 3:  # quase nenhuma letra
        return None, 0.0, "vazio"
    try:
        melhor = detect_langs(texto)[0]
    except LangDetectException:
        return None, 0.0, "falhou"
    fonte = "titulo+descricao" if limpar_texto(descricao) else "so_titulo"
    return melhor.lang, round(melhor.prob, 4), fonte


_local = threading.local()


def ydl():
    """Um YoutubeDL por thread (não é seguro compartilhar entre threads)."""
    if not hasattr(_local, "ydl"):
        _local.ydl = yt_dlp.YoutubeDL(YDL_OPTS)
    return _local.ydl


def coletar(video, tentativas=3):
    vid = video["video_id"]
    url = f"https://www.youtube.com/watch?v={vid}"
    base = {"video_id": vid, "url": url, "ocorrencias_reddit": video.get("ocorrencias"),
            "subreddits": video.get("subreddits")}
    for t in range(1, tentativas + 1):
        try:
            info = ydl().extract_info(url, download=False)
            break
        except yt_dlp.utils.DownloadError as exc:
            msg = str(exc).replace("ERROR: ", "")
            # erros definitivos: não adianta tentar de novo
            if any(s in msg for s in ("unavailable", "Private video", "removed", "terminated",
                                      "copyright", "age", "members-only", "not available")):
                return {**base, "status": "indisponivel", "erro": msg[:300]}
            if t == tentativas:
                return {**base, "status": "erro", "erro": msg[:300]}
            time.sleep(5 * t)  # provável limite de requisições: espera e tenta de novo
        except Exception as exc:
            if t == tentativas:
                return {**base, "status": "erro", "erro": f"{type(exc).__name__}: {exc}"[:300]}
            time.sleep(5 * t)

    titulo = info.get("title") or ""
    descricao = info.get("description") or ""
    idioma, prob, fonte = detectar_idioma(titulo, descricao)
    return {
        **base,
        "status": "ok",
        "fonte_coleta": "yt-dlp",
        "titulo": titulo,
        "descricao": descricao,
        "idioma": idioma,
        "idioma_prob": prob,
        "idioma_fonte": fonte,
        "idioma_youtube": info.get("language"),  # idioma declarado pelo canal (pode ser None)
        "canal": info.get("channel"),
        "canal_id": info.get("channel_id"),
        "duracao_s": info.get("duration"),
        "visualizacoes": info.get("view_count"),
        "data_publicacao": info.get("upload_date"),
        "categorias": info.get("categories"),
        "tags": info.get("tags"),
    }


# Colunas da planilha: (chave no registro, título da coluna, largura)
COLUNAS_EXCEL = [
    ("video_id", "video_id", 14), ("url", "url", 44), ("titulo", "título", 50),
    ("descricao", "descrição", 70), ("idioma", "idioma", 8), ("idioma_prob", "prob. idioma", 11),
    ("idioma_fonte", "fonte idioma", 16), ("idioma_youtube", "idioma YouTube", 13),
    ("canal", "canal", 26), ("duracao_s", "duração (s)", 11), ("visualizacoes", "visualizações", 14),
    ("data_publicacao", "publicado em", 12), ("ocorrencias_reddit", "citações Reddit", 14),
    ("subreddits", "subreddits", 40), ("categorias", "categorias", 20), ("tags", "tags", 40),
    ("status", "status", 12), ("fonte_coleta", "fonte coleta", 12), ("erro", "erro", 50),
    ("erro_ytdlp", "erro yt-dlp", 50),
]
# Caracteres de controle que o Excel não aceita dentro de uma célula
_ILEGAIS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _celula(valor):
    if isinstance(valor, dict):
        valor = ", ".join(f"{k} ({n})" for k, n in valor.items())
    elif isinstance(valor, list):
        valor = ", ".join(map(str, valor))
    if isinstance(valor, str):
        valor = _ILEGAIS_RE.sub("", valor)[:32000]  # limite do Excel: 32.767 caracteres
        if valor.startswith(("=", "+", "-", "@")):
            valor = "'" + valor  # evita o Excel interpretar título/descrição como fórmula
    return valor


def exportar_excel(path: Path, abas: dict, por_idioma: Counter):
    """Grava um .xlsx com uma aba por lista de vídeos + uma aba de resumo por idioma."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)
    cabecalho = Font(bold=True, color="FFFFFF")
    fundo = PatternFill("solid", fgColor="305496")

    for nome, registros in abas.items():
        ws = wb.create_sheet(nome[:31])
        ws.append([titulo for _, titulo, _ in COLUNAS_EXCEL])
        for r in registros:
            ws.append([_celula(r.get(chave)) for chave, _, _ in COLUNAS_EXCEL])
        for i, (chave, _, largura) in enumerate(COLUNAS_EXCEL, 1):
            letra = get_column_letter(i)
            ws.column_dimensions[letra].width = largura
            ws[f"{letra}1"].font, ws[f"{letra}1"].fill = cabecalho, fundo
            if chave == "url":
                for (c,) in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                    if c.value:
                        c.hyperlink, c.style = c.value, "Hyperlink"
        for row in ws.iter_rows(min_row=2):  # descrição sem quebrar linha (fica 1 linha por vídeo)
            for c in row:
                c.alignment = Alignment(vertical="top", wrap_text=False)
        ws.freeze_panes = "C2"  # fixa cabeçalho e as colunas id/url
        ws.auto_filter.ref = ws.dimensions

    ws = wb.create_sheet("idiomas")
    ws.append(["idioma", "vídeos"])
    for lang, n in por_idioma.most_common():
        ws.append([lang, n])
    for c in ws[1]:
        c.font, c.fill = cabecalho, fundo
    ws.column_dimensions["A"].width = 12

    wb.save(path)


API_URL = "https://www.googleapis.com/youtube/v3/videos"
_DUR_RE = re.compile(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")


def _duracao_iso(d):
    """'PT1H2M3S' -> 3723 segundos."""
    m = _DUR_RE.fullmatch(d or "")
    if not m:
        return None
    dias, h, mi, s = (int(x or 0) for x in m.groups())
    return dias * 86400 + h * 3600 + mi * 60 + s


def recuperar_com_api(feitos: dict, ids_entrada: set, chave: str):
    """Reconsulta pela YouTube Data API v3 os vídeos que o yt-dlp não conseguiu ler
    (restrição de idade, bloqueio de país, só membros...). A API devolve os
    metadados sem precisar reproduzir o vídeo. Custo: 1 unidade a cada 50 vídeos.
    Vídeos apagados/privados continuam sem retorno. Altera `feitos` no lugar."""
    import requests

    falhas = [k for k, r in feitos.items()
              if k in ids_entrada and r["status"] in ("indisponivel", "erro")]
    print(f"\nAPI: reconsultando {len(falhas)} vídeos que falharam no yt-dlp "
          f"(~{-(-len(falhas) // 50)} unidades de cota)", file=sys.stderr)
    recuperados = 0
    for i in range(0, len(falhas), 50):
        lote = falhas[i:i + 50]
        resp = requests.get(API_URL, timeout=30, params={
            "part": "snippet,contentDetails,statistics", "id": ",".join(lote),
            "maxResults": 50, "key": chave})
        if resp.status_code != 200:  # não imprime a URL (ela contém a chave)
            try:
                motivo = resp.json()["error"]["message"]
            except Exception:
                motivo = resp.text[:200]
            sys.exit(f"Erro da API (HTTP {resp.status_code}): {motivo}")
        for item in resp.json().get("items", []):
            sn, cd, st = item["snippet"], item.get("contentDetails", {}), item.get("statistics", {})
            antigo = feitos[item["id"]]
            idioma, prob, fonte = detectar_idioma(sn.get("title", ""), sn.get("description", ""))
            feitos[item["id"]] = {
                **{k: antigo.get(k) for k in ("video_id", "url", "ocorrencias_reddit", "subreddits")},
                "status": "ok",
                "fonte_coleta": "api",
                "erro_ytdlp": antigo.get("erro"),  # guarda por que o yt-dlp falhou
                "titulo": sn.get("title", ""),
                "descricao": sn.get("description", ""),
                "idioma": idioma, "idioma_prob": prob, "idioma_fonte": fonte,
                "idioma_youtube": sn.get("defaultAudioLanguage") or sn.get("defaultLanguage"),
                "canal": sn.get("channelTitle"),
                "canal_id": sn.get("channelId"),
                "duracao_s": _duracao_iso(cd.get("duration")),
                "visualizacoes": int(st["viewCount"]) if "viewCount" in st else None,
                "data_publicacao": (sn.get("publishedAt") or "")[:10].replace("-", "") or None,
                "categorias": [f"categoryId={sn['categoryId']}"] if sn.get("categoryId") else None,
                "tags": sn.get("tags"),
                "restricao_idade": cd.get("contentRating", {}).get("ytRating") == "ytAgeRestricted",
            }
            recuperados += 1
    print(f"API: {recuperados} recuperados, {len(falhas) - recuperados} sem retorno "
          f"(apagados/privados)", file=sys.stderr)
    return recuperados


def ler_jsonl(path: Path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--entrada", type=Path, default=DEFAULT_IN)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--workers", type=int, default=4, help="downloads em paralelo (padrão 4; muito alto = bloqueio)")
    ap.add_argument("--limite", type=int, help="processa só os N primeiros vídeos (teste)")
    ap.add_argument("--idioma", default="en", help="idioma a filtrar (padrão: en)")
    ap.add_argument("--prob-min", type=float, default=0.8, help="probabilidade mínima do langdetect (padrão 0.8)")
    ap.add_argument("--refazer-erros", action="store_true", help="tenta de novo os vídeos com status 'erro'")
    ap.add_argument("--sem-excel", action="store_true", help="não gera o metadados_youtube.xlsx")
    ap.add_argument("--api-falhas", action="store_true",
                    help="reconsulta pela YouTube Data API os vídeos que falharam (requer YOUTUBE_API_KEY)")
    args = ap.parse_args()

    videos = json.loads(args.entrada.read_text(encoding="utf-8"))
    if args.limite:
        videos = videos[: args.limite]
    args.out.mkdir(parents=True, exist_ok=True)
    meta_path = args.out / "metadados.jsonl"

    # Retomada: carrega o que já foi coletado
    feitos = {r["video_id"]: r for r in ler_jsonl(meta_path)}
    if args.refazer_erros:
        feitos = {k: r for k, r in feitos.items() if r["status"] != "erro"}
        with meta_path.open("w", encoding="utf-8") as f:
            for r in feitos.values():
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    pendentes = [v for v in videos if v["video_id"] not in feitos]
    print(f"{len(videos)} vídeos | {len(videos) - len(pendentes)} já coletados | {len(pendentes)} a coletar",
          file=sys.stderr)

    inicio = time.time()
    with meta_path.open("a", encoding="utf-8") as out, ThreadPoolExecutor(args.workers) as pool:
        futuros = [pool.submit(coletar, v) for v in pendentes]
        try:
            for i, fut in enumerate(as_completed(futuros), 1):
                r = fut.result()
                feitos[r["video_id"]] = r
                out.write(json.dumps(r, ensure_ascii=False) + "\n")
                out.flush()  # grava na hora, para poder retomar
                if i % 25 == 0 or i == len(pendentes):
                    vel = i / (time.time() - inicio)
                    falta = (len(pendentes) - i) / vel / 60 if vel else 0
                    print(f"  {i}/{len(pendentes)}  ({vel:.1f} vídeos/s, ~{falta:.0f} min restantes)",
                          file=sys.stderr)
        except KeyboardInterrupt:
            print("\nInterrompido. Rode de novo para continuar de onde parou.", file=sys.stderr)
            pool.shutdown(wait=False, cancel_futures=True)
            sys.exit(1)

    ids = {v["video_id"] for v in videos}

    if args.api_falhas:
        chave = os.environ.get("YOUTUBE_API_KEY")
        if not chave:
            sys.exit("Defina a chave antes: export YOUTUBE_API_KEY=\"sua-chave\"")
        if recuperar_com_api(feitos, ids, chave):
            tmp = meta_path.with_suffix(".tmp")  # regrava o jsonl de forma segura
            with tmp.open("w", encoding="utf-8") as f:
                for r in feitos.values():
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            tmp.replace(meta_path)

    # Resumo e filtro de idioma (só sobre os vídeos da entrada atual)
    resultados = [r for k, r in feitos.items() if k in ids]
    ok = [r for r in resultados if r["status"] == "ok"]
    selecionados = [r for r in ok if r["idioma"] == args.idioma and r["idioma_prob"] >= args.prob_min]
    selecionados.sort(key=lambda r: r.get("ocorrencias_reddit") or 0, reverse=True)

    (args.out / f"videos_{args.idioma}.json").write_text(
        json.dumps(selecionados, ensure_ascii=False, indent=2), encoding="utf-8")
    por_idioma = Counter(r["idioma"] or "indefinido" for r in ok)
    (args.out / "resumo_idiomas.json").write_text(
        json.dumps(dict(por_idioma.most_common()), ensure_ascii=False, indent=2), encoding="utf-8")

    if not args.sem_excel:
        xlsx = args.out / "metadados_youtube.xlsx"
        todos = sorted(resultados, key=lambda r: r.get("ocorrencias_reddit") or 0, reverse=True)
        exportar_excel(xlsx, {f"videos_{args.idioma}": selecionados, "todos": todos}, por_idioma)

    status = Counter(r["status"] for r in resultados)
    print("\n=== Coleta de metadados do YouTube ===")
    print(f"{'vídeos na entrada':28s}{len(videos)}")
    for k in ("ok", "indisponivel", "erro"):
        print(f"{'status ' + k:28s}{status.get(k, 0)}")
    print(f"{'idiomas (top 8)':28s}{dict(por_idioma.most_common(8))}")
    print(f"{'em ' + args.idioma + f' (prob >= {args.prob_min})':28s}{len(selecionados)}")
    print(f"\nSaída em: {args.out}")


if __name__ == "__main__":
    main()
