#!/usr/bin/env python3
"""
Vertigo Archive -> Are.na
Lee los posts nuevos de Tumblr y añade a un canal de Are.na cada imagen.
Fuentes, por orden: API v2 de Tumblr (si hay TUMBLR_API_KEY), API v1 (sin clave) y RSS.

Variables de entorno:
  ARENA_TOKEN    Token personal de Are.na con permiso de escritura (secret de GitHub).
  ARENA_CHANNEL  Slug del canal de Are.na (por defecto: vertigo-archive).
  TUMBLR_API_KEY OAuth Consumer Key de la app registrada en Tumblr (secret de GitHub).
  TUMBLR_BLOG    Identificador del blog para la API (por defecto: vertigoarchive.com).
  TUMBLR_RSS     URL del feed, solo si no hay API key (por defecto: https://vertigoarchive.com/rss).
  STATE_FILE     Archivo donde se guardan los posts ya procesados (por defecto: state.json).
  DRY_RUN        Si vale 1, no publica nada: solo muestra lo que haría.
  RSS_FILE       (Solo pruebas) leer el feed de un archivo local en vez de la URL.
  API_FILE       (Solo pruebas) leer la respuesta de la API v2 de un archivo local.
  V1_FILE        (Solo pruebas) leer la respuesta de la API v1 de un archivo local.

Primera ejecución: si no existe STATE_FILE, marca todo lo que hay ahora en el feed
como ya visto y no publica nada. A partir de ahí solo sube lo nuevo.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser

ARENA_API = os.environ.get("ARENA_API", "https://api.are.na/v3/blocks")
TOKEN = os.environ.get("ARENA_TOKEN", "")
CHANNEL = os.environ.get("ARENA_CHANNEL", "vertigo-archive")
RSS_URL = os.environ.get("TUMBLR_RSS", "https://vertigoarchive.com/rss")
TUMBLR_API_KEY = os.environ.get("TUMBLR_API_KEY", "").strip()
TUMBLR_BLOG = os.environ.get("TUMBLR_BLOG", "vertigoarchive.com")
API_FILE = os.environ.get("API_FILE")
V1_FILE = os.environ.get("V1_FILE")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
RSS_FILE = os.environ.get("RSS_FILE")

# La cuenta gratuita de Are.na admite 30 escrituras/minuto: 2,5 s entre bloques deja margen.
PAUSE_BETWEEN_BLOCKS = float(os.environ.get("PAUSE", "2.5"))
# Si el repo es público, GitHub desactiva los workflows programados tras 60 días sin actividad.
# Cada 30 días se actualiza la fecha del state.json para que haya un commit y no se pare.
KEEPALIVE_DAYS = 30
MAX_SEEN = 2000  # cuántos IDs de post recordar como máximo
MAX_TUMBLR_FAILURES = 6  # horas seguidas sin respuesta de Tumblr antes de marcar la ejecución como fallida


# ---------------------------------------------------------------- estado

def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    state["seen"] = state["seen"][-MAX_SEEN:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- feed

def fetch_feed():
    if RSS_FILE:
        with open(RSS_FILE, "rb") as f:
            return f.read()
    # Parámetro único en cada petición para que Tumblr no devuelva una copia en caché del feed.
    sep = "&" if "?" in RSS_URL else "?"
    url = f"{RSS_URL}{sep}nocache={int(time.time())}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "vertigo-archive-sync/1.0",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


class PostHTML(HTMLParser):
    """Saca de la descripción del RSS: imágenes (la mayor del srcset), blog de origen y texto."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.images = []
        self.source_blog = None
        self.text_parts = []
        self._in_source_link = False
        self._figure_depth = 0
        self._p_depth = 0
        self._current_p = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "figure":
            self._figure_depth += 1
        elif tag == "a" and "tumblr_blog" in (a.get("class") or "") and self.source_blog is None:
            self._in_source_link = True
        elif tag == "p" and not self._figure_depth:
            self._p_depth += 1
            self._current_p = []
        elif tag == "img":
            url = biggest_from_srcset(a.get("srcset")) or a.get("src")
            if url and url not in self.images:
                self.images.append(url)

    def handle_endtag(self, tag):
        if tag == "figure" and self._figure_depth:
            self._figure_depth -= 1
        elif tag == "a" and self._in_source_link:
            self._in_source_link = False
        elif tag == "p" and self._p_depth:
            self._p_depth -= 1
            text = " ".join("".join(self._current_p).split())
            if text:
                self.text_parts.append(text)

    def handle_data(self, data):
        if self._in_source_link:
            self.source_blog = (self.source_blog or "") + data.strip()
        if self._p_depth and not self._figure_depth:
            self._current_p.append(data)


def biggest_from_srcset(srcset):
    """'url1 100w, url2 1280w' -> url2"""
    if not srcset:
        return None
    best, best_w = None, -1
    for part in srcset.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        w = 0
        if len(bits) > 1 and bits[1].endswith("w"):
            try:
                w = int(bits[1][:-1])
            except ValueError:
                pass
        if w > best_w:
            best, best_w = bits[0], w
    return best


def parse_feed(xml_bytes):
    root = ET.fromstring(xml_bytes)
    posts = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        title = (item.findtext("title") or "").strip()
        html = item.findtext("description") or ""
        p = PostHTML()
        p.feed(html)
        # El primer párrafo de un reblog es "blog-de-origen:"; no es pie de foto.
        caption = [t for t in p.text_parts if not (p.source_blog and t.rstrip(":").strip() == p.source_blog)]
        posts.append({
            "id": guid,
            "link": link,
            "title": title,
            "images": p.images,
            "source_blog": p.source_blog,
            "caption": "\n\n".join(caption),
        })
    posts.reverse()  # el RSS viene del más nuevo al más antiguo; publicamos en orden cronológico
    return posts


# ---------------------------------------------------------------- API de Tumblr (NPF)

def fetch_api():
    if API_FILE:
        with open(API_FILE, "rb") as f:
            return json.loads(f.read())
    from urllib.parse import urlencode
    qs = urlencode({"api_key": TUMBLR_API_KEY, "npf": "true", "limit": 20})
    url = f"https://api.tumblr.com/v2/blog/{TUMBLR_BLOG}/posts?{qs}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; vertigo-archive-sync/1.0; +https://vertigoarchive.com)",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"La API de Tumblr respondió {e.code}: {detail}") from None


def _blocks_text_and_images(blocks, images, texts):
    for b in blocks or []:
        t = b.get("type")
        if t == "image":
            media = b.get("media") or []
            if media:
                # media viene ordenado de más ancho a más estrecho
                best = max(media, key=lambda m: m.get("width") or 0)
                url = best.get("url")
                if url and url not in images:
                    images.append(url)
        elif t == "text":
            txt = (b.get("text") or "").strip()
            if txt:
                texts.append(txt)


def parse_api(data):
    posts = []
    for p in (data.get("response") or {}).get("posts", []):
        if p.get("state") not in (None, "published"):
            continue
        images, texts = [], []
        trail = p.get("trail") or []
        for item in trail:
            _blocks_text_and_images(item.get("content"), images, texts)
        _blocks_text_and_images(p.get("content"), images, texts)
        source = None
        if trail:
            last = trail[-1]
            source = (last.get("blog") or {}).get("name") or last.get("broken_blog_name")
        source = source or p.get("reblogged_from_name")
        caption = "\n\n".join(texts)
        posts.append({
            "id": p.get("id_string") or str(p.get("id")),
            "link": p.get("post_url") or "",
            "title": (texts[0].splitlines()[0][:120] if texts else ""),
            "images": images,
            "source_blog": source,
            "caption": caption,
        })
    posts.reverse()  # la API devuelve del más nuevo al más antiguo
    return posts


# ---------------------------------------------------------------- API antigua de Tumblr (v1, sin clave)

def fetch_v1():
    if V1_FILE:
        with open(V1_FILE, encoding="utf-8") as f:
            raw = f.read()
    else:
        url = f"https://{TUMBLR_BLOG}/api/read/json?num=20&nocache={int(time.time())}"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; vertigo-archive-sync/1.0; +https://vertigoarchive.com)",
            "Cache-Control": "no-cache",
        })
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8", "replace")
    # La respuesta es "var tumblr_api_read = {...};"
    start, end = raw.find("{"), raw.rfind("}")
    return json.loads(raw[start:end + 1])


def parse_v1(data):
    posts = []
    for p in data.get("posts", []):
        html = " ".join(str(p.get(k) or "") for k in (
            "regular-body", "photo-caption", "video-caption", "link-description", "quote-text"))
        parsed = PostHTML()
        parsed.feed(html)
        images = []
        for ph in p.get("photos") or []:
            u = ph.get("photo-url-1280")
            if u and u not in images:
                images.append(u)
        if p.get("photo-url-1280") and p["photo-url-1280"] not in images:
            images.append(p["photo-url-1280"])
        for u in parsed.images:
            if u not in images:
                images.append(u)
        source = parsed.source_blog or p.get("reblogged-from-name")
        caption = [t for t in parsed.text_parts if not (source and t.rstrip(":").strip() == source)]
        posts.append({
            "id": str(p.get("id")),
            "link": p.get("url-with-slug") or p.get("url") or "",
            "title": (p.get("regular-title") or "").strip(),
            "images": images,
            "source_blog": source,
            "caption": "\n\n".join(caption),
        })
    posts.reverse()
    return posts


def post_key(value):
    """Normaliza un ID: tanto 'https://blog/post/123/slug' (RSS) como '123' (API) -> '123'."""
    m = re.search(r"/post/(\d+)", value or "")
    if m:
        return m.group(1)
    return str(value or "").strip()


def _with_retries(label, fn, tries=3, wait=20):
    """Tumblr a veces responde 429 (demasiadas peticiones) o falla un momento: reintenta con pausa."""
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except Exception as e:
            if attempt == tries:
                raise
            print(f"Aviso: {label} falló ({e}). Reintento {attempt}/{tries - 1} en {wait * attempt}s.")
            time.sleep(wait * attempt)


def get_posts():
    """Prueba las fuentes en orden: API v2 (si hay clave), API v1 (sin clave) y RSS."""
    if TUMBLR_API_KEY or API_FILE:
        try:
            posts = parse_api(fetch_api())
            print("Fuente: API de Tumblr (v2)")
            return posts
        except Exception as e:
            print(f"Aviso: la API v2 de Tumblr falló ({e}). Pruebo la API v1.")
    try:
        posts = _with_retries("la API v1 de Tumblr", lambda: parse_v1(fetch_v1()))
        print("Fuente: API de Tumblr (v1, sin clave)")
        return posts
    except Exception as e:
        print(f"Aviso: la API v1 de Tumblr falló ({e}). Uso el RSS.")
    posts = _with_retries("el RSS de Tumblr", lambda: parse_feed(fetch_feed()), tries=2)
    print("Fuente: RSS")
    return posts


# ---------------------------------------------------------------- Are.na

def arena_post(body):
    data = json.dumps(body).encode("utf-8")
    for attempt in range(4):
        req = urllib.request.Request(
            ARENA_API,
            data=data,
            method="POST",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "vertigo-archive-sync/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            if e.code == 429 and attempt < 3:
                wait = int(e.headers.get("Retry-After") or 60)
                print(f"  Límite de Are.na alcanzado, espero {wait}s…")
                time.sleep(wait)
                continue
            raise RuntimeError(f"Are.na respondió {e.code}: {detail}") from None
    raise RuntimeError("Are.na: demasiados reintentos")


def blocks_for(post):
    """Un bloque por imagen. Si el post no tiene imágenes (vídeo, texto…), un bloque con el enlace al post."""
    desc_lines = []
    if post["caption"]:
        desc_lines.append(post["caption"])
    if post["source_blog"]:
        desc_lines.append(f"Vía {post['source_blog']}")
    description = "\n\n".join(desc_lines)

    values = post["images"] or [post["link"]]
    blocks = []
    for value in values:
        body = {
            "value": value,
            "channel_ids": [CHANNEL],
            "original_source_url": post["link"],
            "original_source_title": "Vertigo Archive",
        }
        if post["title"]:
            body["title"] = post["title"][:250]
        if description:
            body["description"] = description
        blocks.append(body)
    return blocks


# ---------------------------------------------------------------- main

def main():
    state = load_state()
    try:
        posts = get_posts()
    except Exception as e:
        # Tumblr no responde (p. ej. 429). No es grave: lo nuevo se recoge en la siguiente hora.
        # Solo se marca como fallo si lleva demasiadas horas seguidas así.
        if state is None:
            raise
        fails = state.get("tumblr_failures", 0) + 1
        state["tumblr_failures"] = fails
        save_state(state)
        print(f"Tumblr no responde ({e}). Fallo seguido número {fails}; se reintentará en la próxima ejecución.")
        if fails >= MAX_TUMBLR_FAILURES:
            sys.exit(f"Tumblr lleva {fails} ejecuciones seguidas sin responder.")
        return
    for p in posts:
        p["id"] = post_key(p["id"])

    if state is None:
        state = {"seen": [p["id"] for p in posts], "last_keepalive": now_iso()}
        save_state(state)
        print(f"Primera ejecución: marco {len(posts)} posts actuales como ya vistos. No publico nada.")
        return

    if state.pop("tumblr_failures", None) and not DRY_RUN:
        save_state(state)

    if not DRY_RUN and not TOKEN:
        sys.exit("Falta ARENA_TOKEN (revisa el secret del repositorio).")

    seen = {post_key(x) for x in state["seen"]}
    partial_ids = {post_key(k) for k in state.get("partial", {})}
    # Los IDs de Tumblr crecen con el tiempo: nunca publicamos algo más antiguo que lo último ya visto
    # (salvo un post que se quedó a medias), para no volcar posts viejos por accidente.
    numeric_seen = [int(x) for x in seen if x.isdigit()]
    newest_seen = max(numeric_seen) if numeric_seen else 0
    new_posts = [
        p for p in posts
        if p["id"] not in seen
        and (p["id"] in partial_ids or not p["id"].isdigit() or int(p["id"]) > newest_seen)
    ]
    print(f"{len(posts)} posts en el feed, {len(new_posts)} nuevos.")
    if posts:
        print(f"Post más reciente en el feed: {posts[-1]['link']}")

    if len(new_posts) == len(posts) and posts:
        print("Aviso: todos los posts del feed son nuevos. Si has reblogueado más de 20 desde la "
              "última ejecución, puede que alguno anterior se haya quedado fuera.")

    failed = 0
    # Un post a medias (falla una de sus imágenes) no se marca como visto y se reintenta entero
    # en la siguiente ejecución. Para no duplicar las que sí subieron, se guarda su progreso.
    partial = state.setdefault("partial", {})

    for post in new_posts:
        blocks = blocks_for(post)
        done = next((v for k, v in partial.items() if post_key(k) == post["id"]), 0)
        print(f"- {post['link']} ({len(blocks)} bloque/s){' [ya subidos ' + str(done) + ']' if done else ''}")
        ok = True
        for i, body in enumerate(blocks):
            if i < done:
                continue
            if DRY_RUN:
                print("  DRY_RUN →", json.dumps(body, ensure_ascii=False))
                continue
            try:
                res = arena_post(body)
                print(f"  ✓ bloque {res.get('id', '?')} ({res.get('type', '?')})")
                partial[post["id"]] = i + 1
                time.sleep(PAUSE_BETWEEN_BLOCKS)
            except Exception as e:
                print(f"  ✗ {e}")
                ok = False
                failed += 1
                break
        if ok and not DRY_RUN:
            state["seen"].append(post["id"])
            for k in [k for k in partial if post_key(k) == post["id"]]:
                partial.pop(k, None)
        if not DRY_RUN:
            save_state(state)

    # Mantener vivo el workflow programado en repos públicos
    last = state.get("last_keepalive")
    try:
        last_dt = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        stale = (datetime.now(timezone.utc) - last_dt).days >= KEEPALIVE_DAYS
    except (TypeError, ValueError):
        stale = True
    if stale and not DRY_RUN:
        state["last_keepalive"] = now_iso()
        save_state(state)
        print("Keepalive actualizado.")

    if failed:
        sys.exit(f"{failed} post(s) fallaron; se reintentarán en la próxima ejecución.")


if __name__ == "__main__":
    main()
