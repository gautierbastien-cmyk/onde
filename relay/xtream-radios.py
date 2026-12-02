#!/usr/bin/env python3
"""Passerelle « Xtream Codes » pour la playlist radios-fr (lecteurs IPTV comme Octo+).

Ces lecteurs n'acceptent qu'une adresse de serveur + identifiant + mot de passe et
appellent /player_api.php. On leur présente chaque radio comme une chaîne en direct ;
la lecture redirige (302) vers le vrai flux.

  python3 xtream-radios.py [port]        (mot de passe dans ~/onde-relais/.xtream, sinon « onde »)

Dans le lecteur : serveur http(s)://hôte[:port], identifiant au choix, mot de passe = celui du fichier.
"""
import base64
import json
import os
import struct
import subprocess
import uuid
import re
import sys
import threading
import time
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tuile_radio  # noqa: E402

try:
    import shazam_sig  # numpy requis
except Exception:
    shazam_sig = None

RAW = "https://raw.githubusercontent.com/gautierbastien-cmyk/radios-fr/main/"
# Mot de passe seul : playlist complète ; mot de passe suivi de « -courte » : playlist courte (75 radios),
# pour les lecteurs qui peinent à afficher 2 600 radios (Octo+ se fige dans sa rubrique Radios).
PLAYLISTS = {"": RAW + "radios-fr-full.m3u", "-courte": RAW + "radios-fr-short.m3u"}
EPG = RAW + "epg.xml"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8496
SECRET_FILE = Path.home() / "onde-relais" / ".xtream"
PASSWORD = SECRET_FILE.read_text().strip() if SECRET_FILE.exists() else os.environ.get("XTREAM_PASSWORD", "onde")
REFRESH = 6 * 3600
CACHE = Path.home() / "onde-relais" / "xtream-cache"
# Fichier présent : la lecture passe par le Pi et devient une vidéo (image + titre en cours) ; absent : redirection directe
VIDEO_FLAG = Path.home() / "onde-relais" / ".xtream-video"
IMG = "/radios/img/"  # sous /radios/* pour la route Caddy
CACHE.mkdir(parents=True, exist_ok=True)
gen = threading.Semaphore(2)  # le Pi 3 est vite à genoux
icy_sem = threading.Semaphore(4)
titles = {}  # stream_id -> (instant, titre)
recog = {}  # stream_id -> (instant, titre, pochette) reconnus par Shazam pendant l'écoute
rf_now = {}  # url -> (morceau en cours ?, pochette) d'après l'API Radio France
RECOG_TTL = 300

states = {k: {"at": 0, "cats": [], "streams": [], "byid": {}, "m3u": b""} for k in PLAYLISTS}
lock = threading.Lock()


def sid(url):
    return zlib.crc32(url.encode()) & 0x7FFFFFFF


def load(variant):
    req = urllib.request.Request(PLAYLISTS[variant], headers={"User-Agent": "onde-xtream/1.0"})
    text = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    lines = [l.strip() for l in text.splitlines()]
    cats, streams, byid = {}, [], {}
    for i, l in enumerate(lines):
        if not l.startswith("#EXTINF") or i + 1 >= len(lines) or not lines[i + 1].startswith("http"):
            continue
        attr = lambda k: (re.search(rf'{k}="([^"]*)"', l) or [None, ""])[1]
        group = attr("group-title") or "Autres"
        # Pas d'emoji dans les catégories (affichage Strand/Onde)
        group = re.sub(r"^[^\w(]+", "", group).strip() or group
        if group not in cats:
            cats[group] = str(len(cats) + 1)
        url = lines[i + 1]
        n = sid(url)
        if n in byid:
            continue
        byid[n] = {"url": url, "logo": attr("tvg-logo"), "name": l.rsplit(",", 1)[-1].strip()}
        streams.append({
            "num": len(streams) + 1, "name": l.rsplit(",", 1)[-1].strip(), "stream_type": "radio_streams",
            "stream_id": n, "stream_icon": attr("tvg-logo"), "epg_channel_id": attr("tvg-id") or None,
            "added": "1764633600", "is_adult": 0, "category_id": cats[group], "category_ids": [int(cats[group])],
            "custom_sid": "", "tv_archive": 0, "direct_source": "", "tv_archive_duration": 0,
        })
    if variant == "-courte":  # vignettes préparées d'avance pour la liste courte
        threading.Thread(target=lambda: [vignette(s["stream_id"]) for s in streams], daemon=True).start()
    with lock:
        states[variant].update(at=time.time(), byid=byid, streams=streams, m3u=text.encode(),
                     cats=[{"category_id": c, "category_name": g, "parent_id": 0} for g, c in cats.items()])


def ensure(variant):
    st = states[variant]
    if time.time() - st["at"] > REFRESH or not st["streams"]:
        try:
            load(variant)
        except Exception as e:  # garde la dernière version connue
            print("playlist injoignable:", variant, e, file=sys.stderr, flush=True)
    return st


def variant_of(password):
    return next((v for v in PLAYLISTS if password == PASSWORD + v), None)


def info(n):
    for st in states.values():
        if n in st["byid"]:
            return st["byid"][n]
    return None


def logo_bytes(n):
    f = CACHE / f"logo-{n}"
    if f.exists():
        return f.read_bytes()
    i = info(n)
    if not i or not i["logo"]:
        return None
    req = urllib.request.Request(i["logo"], headers={"User-Agent": "Mozilla/5.0"})
    data = urllib.request.urlopen(req, timeout=10).read()
    f.write_bytes(data)
    return data


def vignette(n):
    """Vignette 16:9 floutée, générée une fois puis gardée sur disque. None si impossible."""
    f = CACHE / f"v-{n}.jpg"
    if f.exists():
        return f
    try:
        with gen:
            if not f.exists():
                data = logo_bytes(n)
                if not data:
                    return None
                tmp = f.with_suffix(".tmp")
                tmp.write_bytes(tuile_radio.vignette(data, "flou"))
                os.replace(tmp, f)
        return f
    except Exception as e:
        print("vignette", n, e, file=sys.stderr, flush=True)
        return None


def read_icy_title(url):
    """Titre ICY. Les pubs de début (preroll) ont un titre vide : on lit jusqu'à ~40 blocs."""
    req = urllib.request.Request(url, headers={"Icy-MetaData": "1", "User-Agent": "VLC/3.0.20 LibVLC/3.0.20"})
    with urllib.request.urlopen(req, timeout=8) as res:
        metaint = int(res.headers.get("icy-metaint") or 0)
        if not metaint:
            return ""
        deadline = time.time() + 30
        for _ in range(40):
            if time.time() > deadline:
                break
            res.read(metaint)
            length = res.read(1)[0] * 16
            if length:
                m = re.search(r"StreamTitle='(.*?)';", res.read(length).decode("utf-8", "replace"), re.S)
                if m and m.group(1).strip():
                    return m.group(1).strip()
    return ""


RF = {"franceinter": 1, "francemusique": 4, "franceculture": 5, "mouv": 6, "fip": 7, "fiprock": 64, "fipjazz": 65,
      "fipgroove": 66, "fipworld": 69, "fipnouveautes": 70, "fipreggae": 71, "fipelectro": 74, "fipmetal": 77, "fippop": 78}


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return json.loads(urllib.request.urlopen(req, timeout=10).read())


def radio_france_title(url):
    m = re.match(r"https?://[^/]*radiofrance\.fr/([^/?]+)", url)
    slug = re.sub(r"[-_.](hifi|midfi|lofi|aac|mp3|m3u8).*$", "", m.group(1), flags=re.I).replace("-", "").replace("_", "").lower() if m else ""
    if slug not in RF:
        return None
    now = time.time()
    steps = [s for s in get_json(f"https://api.radiofrance.fr/livemeta/pull/{RF[slug]}").get("steps", {}).values()
             if s.get("start", 0) <= now <= s.get("end", 0)]
    if not steps:
        return ""
    cur = max(steps, key=lambda s: s.get("depth") or 0)
    rf_now[url] = (cur.get("embedType") == "song", cur.get("visual") or "")
    if cur.get("embedType") == "song" and cur.get("title"):
        artist = cur.get("performers") or cur.get("authors") or ""
        title = cur["title"][:1].upper() + cur["title"][1:]
        return f"{artist} - {title}" if artist else title
    return cur.get("titreEmission") or cur.get("title") or ""  # émission en cours


def nts_title(url):
    m = re.search(r"ntslive\.net/stream(2?)$", url)
    if not m:
        return None
    ch = get_json("https://www.nts.live/api/v2/live")["results"][1 if m.group(1) else 0]
    return ch.get("now", {}).get("broadcast_title", "")


lot_cache = {"at": 0, "schedule": []}


def lot_title(url):
    """The Lot Radio : émission en cours d'après le programme intégré à sa page d'accueil (relu toutes les 15 min)."""
    if "thelotradio.com" not in url:
        return None
    from datetime import datetime
    if time.time() - lot_cache["at"] > 900:
        req = urllib.request.Request("https://www.thelotradio.com/", headers={"User-Agent": "Mozilla/5.0"})
        page = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace").replace('\\"', '"')
        lot_cache["schedule"] = re.findall(r'"summary":"((?:[^"\\]|\\.)*)","(?:description":"(?:[^"\\]|\\.)*",")?start":"([^"]+)","end":"([^"]+)"', page)
        lot_cache["at"] = time.time()
    now = time.time()
    for summary, start, end in lot_cache["schedule"]:
        try:
            if datetime.fromisoformat(start).timestamp() <= now < datetime.fromisoformat(end).timestamp():
                return "Rediffusion" if summary.strip().upper() == "RESTREAM" else summary.strip()
        except ValueError:
            continue
    return ""


def fetch_title(i):
    url = i["url"]
    for special in (radio_france_title, nts_title, lot_title):
        try:
            r = special(url)
        except Exception:
            r = ""
        if r is not None:
            return r
    if re.search(r"\.m3u8?(\?|$)", url):
        return ""
    try:
        with icy_sem:
            return read_icy_title(url)
    except Exception:
        return ""


refreshing = set()


def current_title(n, max_age=45, wait=False):
    """Titre en cours (API Radio France, NTS ou ICY), en cache. Sans wait : réponse immédiate, mise à jour en fond."""
    i = info(n)
    if not i:
        return ""
    hit = titles.get(n)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]

    def refresh():
        try:
            title = fetch_title(i)
            # « Radio X » ou slogan égal au nom de la radio : pas un vrai titre
            if title and re.sub(r"\W", "", title.lower()) in re.sub(r"\W", "", i["name"].lower()):
                title = ""
            titles[n] = (time.time(), title)
        finally:
            refreshing.discard(n)

    if wait:
        refresh()
        return titles.get(n, (0, ""))[1]
    if n not in refreshing:
        refreshing.add(n)
        threading.Thread(target=refresh, daemon=True).start()
    return hit[1] if hit else ""


def epg_now(n):
    r = recog.get(n)
    title = r[1] if r and time.time() - r[0] < RECOG_TTL else current_title(n)
    if not title:
        return []
    now = int(time.time())
    start, end = now - now % 60, now - now % 60 + 600
    fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    b64 = lambda s: base64.b64encode(s.encode()).decode()
    artist, _, track = title.partition(" - ")
    return [{"id": str(n), "epg_id": str(n), "title": b64(title), "lang": "fr", "start": fmt(start), "end": fmt(end),
             "description": b64(f"{track or title} — {artist}" if track else title), "channel_id": str(n),
             "start_timestamp": str(start), "stop_timestamp": str(end), "now_playing": 1, "has_archive": 0}]


def recognition_loop(n, i, recdir, stop, t0, on_result=lambda: None):
    """Shazam sur les extraits PCM de recdir : dès 4 s de son, puis sur 12 s ; ensuite toutes les 30 s."""
    if not shazam_sig:
        return
    tries = 0
    while not stop.is_set():
        if rf_now.get(i["url"], (False, ""))[0]:  # Radio France donne déjà morceau et pochette
            stop.wait(30)
            continue
        done = sorted(recdir.glob("r*.raw"), key=lambda f: f.stat().st_mtime)[:-1]  # le dernier est en cours
        want = 1 if tries == 0 else 3  # 4 s, puis 12 s (DJ sets mixés : il faut plus de son)
        if len(done) < want:
            stop.wait(0.5)
            continue
        pcm = b"".join(f.read_bytes() for f in done[-want:])
        ok = False
        try:
            r = shazam_sig.recognize(pcm)
            if r and r["title"]:
                t = f"{r['artist']} - {r['title']}" if r["artist"] else r["title"]
                recog[n] = (time.time(), t, r["cover"])
                print(f"reconnu {n} en {time.time() - t0:.1f} s : {t}", file=sys.stderr, flush=True)
                on_result()
                ok = True
        except Exception as e:
            print("shazam", n, e, file=sys.stderr, flush=True)
        if not ok:
            print(f"non reconnu {n} à {time.time() - t0:.1f} s ({len(pcm) // 32000} s de son)", file=sys.stderr, flush=True)
        tries += 1
        stop.wait(30 if ok or tries > 6 else 4)  # échec au démarrage : nouvel extrait toutes les 4 s
        if ok:
            tries = 0  # morceau suivant : on repart sur un extrait court


# ——— Écoute en parallèle (lecture directe) : le Pi écoute la radio en son seul pour la reconnaître ———
LISTEN_IDLE = 600  # arrêt sans nouvelles du lecteur (image ou guide redemandés) depuis 10 min
listeners = {}  # stream_id -> {"last": instant, "stop": Event}
listen_lock = threading.Lock()


def touch(n):
    l = listeners.get(n)
    if l:
        l["last"] = time.time()


def start_listener(n, i):
    """Une seule radio écoutée à la fois : lancer celle-ci arrête les autres."""
    with listen_lock:
        for k, l in list(listeners.items()):
            if k != n:
                l["stop"].set()
        if n in listeners and not listeners[n]["stop"].is_set():
            touch(n)
            return
        stop = threading.Event()
        listeners[n] = {"last": time.time(), "stop": stop}
    threading.Thread(target=listen, args=(n, i, stop), daemon=True).start()


def listen(n, i, stop):
    recdir = CACHE / f"rec-{n}-{uuid.uuid4().hex[:8]}"
    recdir.mkdir(exist_ok=True)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-user_agent", "VLC/3.0.20 LibVLC/3.0.20", "-reconnect", "1", "-reconnect_streamed", "1",
           "-reconnect_delay_max", "5", "-i", i["url"],
           "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "segment",
           "-segment_time", "4", "-segment_format", "s16le", "-segment_wrap", "5", str(recdir / "r%d.raw")]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.time()
    threading.Thread(target=recognition_loop, args=(n, i, recdir, stop, t0), daemon=True).start()
    try:
        while not stop.wait(5):
            if proc.poll() is not None:  # flux coupé : on relance
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if time.time() - listeners.get(n, {"last": 0})["last"] > LISTEN_IDLE:
                break
    finally:
        stop.set()
        proc.kill()
        proc.wait()
        with listen_lock:
            if listeners.get(n, {}).get("stop") is stop:
                del listeners[n]
        for f in recdir.glob("*"):
            f.unlink(missing_ok=True)
        recdir.rmdir()
        print(f"écoute arrêtée {n}", file=sys.stderr, flush=True)


cover_cache = {}


def cover_now(n):
    """Pochette du morceau en cours (Shazam ou Radio France), en octets, sinon None."""
    i = info(n)
    url = ""
    if i and rf_now.get(i["url"], (False, ""))[0]:
        url = rf_now[i["url"]][1]
    else:
        r = recog.get(n)
        if r and time.time() - r[0] < RECOG_TTL:
            url = r[2]
    if not url:
        return None
    if url not in cover_cache:
        if len(cover_cache) > 20:
            cover_cache.clear()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            cover_cache[url] = urllib.request.urlopen(req, timeout=8).read()
        except Exception:
            return None
    return cover_cache[url]


def id3_tag(title, jpeg):
    """En-tête ID3v2.3 : titre + image (APIC). Les lecteurs bâtis sur ffmpeg l'affichent comme une pochette."""
    def frame(fid, data):
        return fid.encode() + struct.pack(">I", len(data)) + b"\0\0" + data
    body = b""
    if title:
        body += frame("TIT2", b"\x01" + title.encode("utf-16"))
    if jpeg:
        body += frame("APIC", b"\x00image/jpeg\x00\x03\x00" + jpeg)
    n = len(body)
    return b"ID3\x03\x00\x00" + bytes([(n >> 21) & 127, (n >> 14) & 127, (n >> 7) & 127, n & 127]) + body


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("XTREAM_DEBUG"):
            super().log_message(fmt, *args)

    def send(self, status, body=b"", ctype="application/json", headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def base(self):
        proto = self.headers.get("X-Forwarded-Proto")
        if proto:  # derrière Caddy
            return proto, self.headers.get("X-Forwarded-Host") or self.headers.get("Host")
        host = self.headers.get("Host") or "localhost"
        return "http", host if ":" in host else f"{host}:{PORT}"  # certains lecteurs omettent le port

    def video(self, n, i):
        """Flux MPEG-TS : le son de la radio + une image (logo, nom, titre en cours) rafraîchie toutes les 15 s."""
        if self.command == "HEAD":
            return self.send(200, b"", "video/mp2t")
        frame = CACHE / f"live-{n}-{uuid.uuid4().hex[:8]}.jpg"
        try:
            logo = logo_bytes(n)
        except Exception:
            logo = None

        covers = {}

        def cover_bytes(url):
            if not url:
                return None
            if url not in covers:
                try:
                    covers.clear()
                    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                    covers[url] = urllib.request.urlopen(req, timeout=8).read()
                except Exception:
                    covers[url] = None
            return covers[url]

        def render(title, cover_url=""):
            cov = cover_bytes(cover_url)
            data = (tuile_radio.ecran_lecture(logo, i["name"], title, "flou", cov) if logo
                    else tuile_radio.ecran_sans_logo(i["name"], title))
            tmp = frame.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, frame)

        r0 = recog.get(n)
        fresh = r0 and time.time() - r0[0] < RECOG_TTL
        title = r0[1] if fresh else titles.get(n, (0, ""))[1]
        render(title, r0[2] if fresh else "")  # dernier morceau reconnu : affiché tout de suite
        current_title(n)  # lance la recherche du titre sans retarder le démarrage
        recdir = CACHE / f"rec-{frame.stem}"
        recdir.mkdir(exist_ok=True)
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
               "-user_agent", "VLC/3.0.20 LibVLC/3.0.20", "-reconnect", "1", "-reconnect_streamed", "1",
               "-reconnect_delay_max", "5", "-i", i["url"],
               "-thread_queue_size", "1", "-f", "image2", "-loop", "1", "-framerate", "1", "-i", str(frame),
               "-map", "1:v", "-map", "0:a:0", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage,zerolatency",
               "-pix_fmt", "yuv420p", "-r", "1", "-g", "2", "-c:a", "aac", "-b:a", "192k",
               "-f", "mpegts", "pipe:1",
               # extraits de 4 s en PCM 16 kHz pour la reconnaissance (3-4 s suffisent à Shazam)
               "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "segment",
               "-segment_time", "4", "-segment_format", "s16le", "-segment_wrap", "5", str(recdir / "r%d.raw")]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        t0 = time.time()
        stop = threading.Event()
        changed = threading.Event()

        def shown():
            """(titre, pochette) : morceau Radio France > reconnaissance récente > titre du flux ou émission."""
            api = current_title(n, max_age=10, wait=True)
            song, visual = rf_now.get(i["url"], (False, ""))
            if song:
                return api, visual
            r = recog.get(n)
            if r and time.time() - r[0] < RECOG_TTL:
                return r[1], r[2]
            return api, ""

        def recognize():
            recognition_loop(n, i, recdir, stop, t0, changed.set)

        def refresh():
            last = (title, "")
            while not stop.is_set():
                changed.wait(10)
                changed.clear()
                if stop.is_set():
                    break
                cur = shown()
                if cur != last:
                    last = cur
                    try:
                        render(*cur)
                    except Exception:
                        pass

        threading.Thread(target=recognize, daemon=True).start()
        threading.Thread(target=refresh, daemon=True).start()
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            stop.set()
            changed.set()
            proc.kill()
            proc.wait()
            for f in (frame, frame.with_suffix(".tmp"), *recdir.glob("*")):
                f.unlink(missing_ok=True)
            recdir.rmdir()

    def proxy(self, n, i):
        """Flux audio relayé tel quel, précédé d'un en-tête ID3 portant l'écran de lecture (lancement rapide)."""
        req = urllib.request.Request(i["url"], headers={"User-Agent": "VLC/3.0.20 LibVLC/3.0.20"})
        try:
            up = urllib.request.urlopen(req, timeout=10)
        except Exception:
            return self.send(302, headers=[("Location", i["url"])])
        ctype = (up.headers.get("Content-Type") or "audio/mpeg").split(";")[0].strip().lower()
        tag = b""
        if ctype in ("audio/mpeg", "audio/mp3", "audio/aac", "audio/aacp", "audio/x-aac"):
            title = current_title(n)
            r = recog.get(n)
            api_song = rf_now.get(i["url"], (False, ""))[0]
            if shazam_sig and not api_song and not (r and time.time() - r[0] < 60):
                # l'image ne changera plus une fois envoyée : on attend le premier résultat Shazam (6 s max),
                # pendant que le flux de la radio s'accumule (le lecteur le reçoit d'un coup ensuite)
                deadline, asked = time.time() + 6, time.time()
                while time.time() < deadline and not (recog.get(n) and recog[n][0] >= asked):
                    time.sleep(0.2)
                title = current_title(n)
                r = recog.get(n)
            fresh = r and time.time() - r[0] < RECOG_TTL
            try:
                logo = logo_bytes(n)
                cov = cover_now(n)
                img = (tuile_radio.ecran_lecture(logo, i["name"], r[1] if fresh else title, "flou", cov) if logo
                       else tuile_radio.ecran_sans_logo(i["name"], title))
            except Exception:
                img = None
            tag = id3_tag(r[1] if fresh else (title or i["name"]), img)
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if tag:
                self.wfile.write(tag)
            last = 0
            while True:
                chunk = up.read1(16384)
                if not chunk:
                    break
                self.wfile.write(chunk)
                if time.time() - last > 30:  # écoute en cours : l'écoute Shazam continue
                    touch(n)
                    last = time.time()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            up.close()

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        self.do_GET()

    def do_GET(self):
        path, _, query = self.path.partition("?")
        q = {k: v[0] for k, v in parse_qs(query).items()}
        if self.command == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            q.update({k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()})
        path = re.sub(r"^/+", "/", path)

        # Vignettes : /radios/img/<id>.jpg
        m = re.match(r"^" + IMG + r"(\d+)\.jpg$", path)
        if m:
            n = int(m.group(1))
            touch(n)
            cov = cover_now(n) if n in listeners else None
            if cov:  # en écoute : pochette du morceau en cours
                return self.send(200, cov, "image/jpeg", [("Cache-Control", "no-cache")])
            f = vignette(n)
            if f:
                return self.send(200, f.read_bytes(), "image/jpeg", [("Cache-Control", "no-cache")])
            i = info(n)
            return self.send(302, headers=[("Location", i["logo"])]) if i and i["logo"] else self.send(404, {"error": "inconnu"})

        # Lecture : /live/<user>/<pass>/<id>.<ext> ou /<user>/<pass>/<id>
        m = re.match(r"^/(?:live/)?[^/]+/([^/]+)/(\d+)(?:\.\w+)?$", path)
        if m:
            v = variant_of(m.group(1))
            if v is None:
                return self.send(403, {"error": "auth"})
            n = int(m.group(2))
            i = ensure(v)["byid"].get(n)
            if not i:
                return self.send(404, {"error": "inconnu"})
            hls = re.search(r"\.m3u8?(\?|$)", i["url"])
            if VIDEO_FLAG.exists() or hls:  # HLS : pas d'en-tête ID3 possible, on passe par la vidéo
                return self.video(n, i)
            if self.command != "GET":
                return self.send(200, b"", "audio/mpeg")
            start_listener(n, i)
            return self.proxy(n, i)

        name = path.rsplit("/", 1)[-1]
        v = variant_of(q.get("password"))
        ok = v is not None
        state = ensure(v) if ok else states[""]
        if name == "player_api.php":
            if not ok:
                return self.send(200, {"user_info": {"auth": 0}})
            action = q.get("action", "")
            if not action:
                proto, host = self.base()
                hostname, _, port = host.partition(":")
                now = int(time.time())
                return self.send(200, {
                    "user_info": {"username": q.get("username", ""), "password": q["password"], "message": "Radios FR",
                                  "auth": 1, "status": "Active", "exp_date": None, "is_trial": "0",
                                  "active_cons": "0", "created_at": "1764633600", "max_connections": "5",
                                  "allowed_output_formats": ["m3u8", "ts"]},
                    "server_info": {"url": hostname, "port": port or ("443" if proto == "https" else "80"),
                                    "https_port": port or "443", "server_protocol": proto, "rtmp_port": "0",
                                    "timezone": "Europe/Paris", "timestamp_now": now,
                                    "time_now": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "process": True},
                })
            if action == "get_live_categories":
                return self.send(200, state["cats"])
            if action == "get_live_streams":
                c = q.get("category_id")
                proto, host = self.base()
                img = f"{proto}://{host}{IMG}"
                return self.send(200, [dict(s, stream_icon=f"{img}{s['stream_id']}.jpg" if s["stream_icon"] else "")
                                       for s in state["streams"] if not c or s["category_id"] == c])
            if action in ("get_short_epg", "get_simple_data_table"):
                n = int(q.get("stream_id") or 0)
                touch(n)
                return self.send(200, {"epg_listings": epg_now(n) if info(n) else []})
            return self.send(200, [])  # films, séries : rien
        if name == "get.php":
            return self.send(200 if ok else 403, state["m3u"] if ok else b"", "audio/x-mpegurl")
        if name == "xmltv.php":
            return self.send(302, headers=[("Location", EPG)])
        if name == "health":
            return self.send(200, {k: len(ensure(k)["streams"]) for k in PLAYLISTS})
        self.send(404, {"error": "introuvable"})


if __name__ == "__main__":
    print("Passerelle Xtream :", {k or "complète": len(ensure(k)["streams"]) for k in PLAYLISTS}, f"port {PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
