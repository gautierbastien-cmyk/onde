#!/usr/bin/env python3
"""Passerelle « Xtream Codes » pour la playlist radios-fr (lecteurs IPTV comme Octo+).

Ces lecteurs n'acceptent qu'une adresse de serveur + identifiant + mot de passe et
appellent /player_api.php. On leur présente chaque radio comme une chaîne en direct ;
la lecture redirige (302) vers le vrai flux.

  python3 xtream-radios.py [port]        (mot de passe dans ~/onde-relais/.xtream, sinon « onde »)

Dans le lecteur : serveur http(s)://hôte[:port], identifiant au choix, mot de passe = celui du fichier.
"""
import json
import os
import re
import sys
import threading
import time
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote

RAW = "https://raw.githubusercontent.com/gautierbastien-cmyk/radios-fr/main/"
# Mot de passe seul : playlist complète ; mot de passe suivi de « -courte » : playlist courte (75 radios),
# pour les lecteurs qui peinent à afficher 2 600 radios (Octo+ se fige dans sa rubrique Radios).
PLAYLISTS = {"": RAW + "radios-fr-full.m3u", "-courte": RAW + "radios-fr-short.m3u"}
EPG = RAW + "epg.xml"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8496
SECRET_FILE = Path.home() / "onde-relais" / ".xtream"
PASSWORD = SECRET_FILE.read_text().strip() if SECRET_FILE.exists() else os.environ.get("XTREAM_PASSWORD", "onde")
REFRESH = 6 * 3600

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
        byid[n] = url
        streams.append({
            "num": len(streams) + 1, "name": l.rsplit(",", 1)[-1].strip(), "stream_type": "radio_streams",
            "stream_id": n, "stream_icon": attr("tvg-logo"), "epg_channel_id": attr("tvg-id") or None,
            "added": "1764633600", "is_adult": 0, "category_id": cats[group], "category_ids": [int(cats[group])],
            "custom_sid": "", "tv_archive": 0, "direct_source": "", "tv_archive_duration": 0,
        })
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

        # Lecture : /live/<user>/<pass>/<id>.<ext> ou /<user>/<pass>/<id>
        m = re.match(r"^/(?:live/)?[^/]+/([^/]+)/(\d+)(?:\.\w+)?$", path)
        if m:
            v = variant_of(m.group(1))
            if v is None:
                return self.send(403, {"error": "auth"})
            url = ensure(v)["byid"].get(int(m.group(2)))
            return self.send(302, headers=[("Location", url)]) if url else self.send(404, {"error": "inconnu"})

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
                return self.send(200, [s for s in state["streams"] if not c or s["category_id"] == c])
            if action in ("get_short_epg", "get_simple_data_table"):
                return self.send(200, {"epg_listings": []})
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
