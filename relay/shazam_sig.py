"""Reconnaissance Shazam côté serveur : empreinte audio + requête.

Portage numpy de src/services/recognition/shazam/signature.ts (algorithme SongRec / shazamio) :
spectrogramme 16 kHz, pics par bandes, sérialisation « vnd.shazam.sig » + CRC32.
"""
import base64
import json
import struct
import time
import urllib.request
import uuid
import zlib

import numpy as np

SAMPLE_RATE = 16000
FFT = 2048
BINS = FFT // 2 + 1
RING = 256
HANN = 0.5 - 0.5 * np.cos(2 * np.pi * (np.arange(FFT) + 1) / 2049)
NEIGHBORS = [-10, -7, -4, -3, 1, 2, 5, 8]
OTHER = [-53, -45, 165, 172, 179, 186, 193, 200, 214, 221, 228, 235, 242, 249]
UA = "Dalvik/2.1.0 (Linux; U; Android 5.0.2; VS980 4G Build/LRX22G)"


def compute(samples):
    """samples : int16 mono 16 kHz → (nombre d'échantillons, {bande: [(passe, magnitude, bin corrigé)]})."""
    s = np.asarray(samples, dtype=np.float64)
    n_frames = len(s) // 128
    padded = np.concatenate([np.zeros(FFT), s[: n_frames * 128]])
    fft_out = np.zeros((RING, BINS))
    spread = np.zeros((RING, BINS))
    fft_pos = spread_pos = written = 0
    bands = {0: [], 1: [], 2: [], 3: []}
    bins = np.arange(10, 1015)
    mag = lambda x: np.log(np.maximum(1 / 64, x)) * 1477.3 + 6144
    for k in range(n_frames):
        ex = padded[(k + 1) * 128:(k + 1) * 128 + FFT] * HANN
        f = np.fft.rfft(ex)
        last = np.maximum((f.real ** 2 + f.imag ** 2) / (1 << 17), 1e-10)
        fft_out[fft_pos] = last
        fft_pos = (fft_pos + 1) % RING

        sl = last.copy()
        sl[:-2] = np.maximum(np.maximum(last[:-2], last[1:-1]), last[2:])
        m = sl
        for former in (-1, -3, -6):
            i = (spread_pos + former) % RING
            m = np.maximum(spread[i], m)
            spread[i] = m
        spread[spread_pos] = sl
        spread_pos = (spread_pos + 1) % RING
        written += 1
        if written < 46:
            continue

        f46 = fft_out[(fft_pos - 46) % RING]
        s49 = spread[(spread_pos - 49) % RING]
        v = f46[10:1015]
        ok = (v >= 1 / 64) & (v >= s49[9:1014])
        mn = np.zeros(len(bins))
        for o in NEIGHBORS:
            mn = np.maximum(mn, s49[10 + o:1015 + o])
        ok &= v > mn
        mo = mn
        for o in OTHER:
            mo = np.maximum(mo, spread[(spread_pos + o) % RING][9:1014])
        ok &= v > mo
        if not ok.any():
            continue
        b = bins[ok]
        peak = mag(f46[b])
        before, after = mag(f46[b - 1]), mag(f46[b + 1])
        var1 = peak * 2 - before - after
        good = var1 > 0
        b, peak, before, after, var1 = b[good], peak[good], before[good], after[good], var1[good]
        corrected = b * 64 + (after - before) * 32 / var1
        hz = corrected * (SAMPLE_RATE / 2 / 1024 / 64)
        for bi, pm, cb, h in zip(b, peak, corrected, hz):
            band = 0 if 250 < h < 520 else 1 if 520 < h < 1450 else 2 if 1450 < h < 3500 else 3 if 3500 < h <= 5500 else None
            if band is not None:
                bands[band].append((written - 46, int(pm), int(cb)))
    return n_frames * 128, {k: v for k, v in bands.items() if v}


def encode(n_samples, bands):
    body = b""
    for band in sorted(bands):
        peaks, last = bytearray(), 0
        for p, m, c in bands[band]:
            if p - last >= 255:
                peaks += struct.pack("<BI", 0xFF, p)
                last = p
            peaks += struct.pack("<BHH", p - last, m & 0xFFFF, c & 0xFFFF)
            last = p
        body += struct.pack("<II", 0x60030040 + band, len(peaks)) + bytes(peaks) + b"\0" * (-len(peaks) % 4)
    head = struct.pack("<IIIIIIIIIIIIII", 0xCAFE2580, 0, len(body) + 8, 0x94119C00, 0, 0, 0, 3 << 27, 0, 0,
                       int(n_samples + SAMPLE_RATE * 0.24), (15 << 19) + 0x40000, 0x40000000, len(body) + 8)
    data = bytearray(head + body)
    struct.pack_into("<I", data, 4, zlib.crc32(bytes(data[8:])) & 0xFFFFFFFF)
    return bytes(data)


def recognize(pcm_bytes):
    """PCM s16le mono 16 kHz → {"title", "artist", "cover"} ou None."""
    samples = np.frombuffer(pcm_bytes[: len(pcm_bytes) // 2 * 2], dtype="<i2")
    n, bands = compute(samples)
    if not bands:
        return None
    uri = "data:audio/vnd.shazam.sig;base64," + base64.b64encode(encode(n, bands)).decode()
    now = int(time.time() * 1000)
    body = json.dumps({"geolocation": {"altitude": 300, "latitude": 45, "longitude": 2},
                       "signature": {"samplems": int(n / SAMPLE_RATE * 1000), "timestamp": now, "uri": uri},
                       "timestamp": now, "timezone": "Europe/Paris"}).encode()
    url = (f"https://amp.shazam.com/discovery/v5/fr/FR/android/-/tag/{str(uuid.uuid4()).upper()}/{uuid.uuid4()}"
           "?sync=true&webv3=true&sampling=true&connected=&shazamapiversion=v3&sharehub=true&video=v3")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": UA, "Content-Language": "fr_FR"})
    with urllib.request.urlopen(req, timeout=15) as res:
        data = json.loads(res.read())
    track = data.get("track")
    if not track:
        return None
    images = track.get("images") or {}
    return {"title": track.get("title", ""), "artist": track.get("subtitle", ""),
            "cover": images.get("coverarthq") or images.get("coverart") or ""}
