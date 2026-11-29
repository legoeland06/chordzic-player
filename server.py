#!/usr/bin/env python3
"""
player chordZIC — sert une page de capsules pour écouter les grilles JSON.

- lit les fichiers `*.json` du dossier des grilles (défaut ~/ChordZIC/grilles) ;
- convertit le TEXTE de la grille (`input`) en `seq` (même conversion que l'app) ;
- proxifie POST /render-wav vers le moteur chordZIC (:4000) — même origine pour
  le navigateur, donc aucun souci de CORS ;
- met en cache les WAV rendus (nom + mtime + paramètres).

Usage : python3 server.py [--port 8090] [--dir /chemin/grilles]
"""
import argparse
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.expanduser("~/.openclaw/workspace/music_agent"))
import chordzic_parse as cp      # noqa: E402
import walking_bass as wb        # noqa: E402

BACKEND = os.environ.get("CHORDZIC_BACKEND", "http://localhost:4000")
GRID_DIR = os.path.expanduser("~/ChordZIC/grilles")
AUDIO_DIR = os.path.expanduser("~/ChordZIC/audio")
CACHE_DIR = "/tmp/chordzic_player_cache"
NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
TOKEN_RE = re.compile(r"^(\d+):(.+)$")
TEMPO_RE = re.compile(r"^@@TEMPO:(\d{2,3})@@$|^<\s*TEMPO\s*[:=]?\s*(\d{2,3})\s*>$", re.I)


# ─── conversion grille → payload ────────────────────────────────────────────
def parse_with_tempo(text, beats_per_bar):
    events, tempos, t = [], [], 0.0
    for raw in text.split():
        m = TEMPO_RE.match(raw)
        if m:
            v = int(m.group(1) or m.group(2))
            if 20 <= v <= 300:
                tempos.append((round(t, 3), v))
            continue
        if raw.startswith("**"):
            continue
        m = TOKEN_RE.match(raw)
        if not m:
            continue
        den, body = int(m.group(1)), m.group(2)
        rep = 1
        mm = re.match(r"^(.*?)x(\d+)$", body)
        if mm:
            body, rep = mm.group(1), int(mm.group(2))
        dur = (beats_per_bar / den) * rep
        chord = None if body.strip() in ("_", "") else body.strip()
        events.append((round(t, 3), round(dur, 3), chord))
        t += dur
    return events, tempos


SECTIONS = ("intro", "couplet", "refrain", "pont", "final", "titre", "coda", "verse", "chorus")


def structure_from_text(text, beats_per_bar):
    """Balises de section + annotations (`**` et plages `<X>…</X>`) → [StructEv]."""
    ev, stack, t = [], [], 0.0
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("**"):
            ev.append({"beat": round(t, 3), "mark": line[2:].strip()})
            continue
        tags = list(re.finditer(r"<(\/?)([^<>]+)>", line))
        if tags:
            for m in tags:
                name = m.group(2).strip().rstrip("/").strip()
                if not name:
                    continue
                if m.group(1) == "/":
                    for i in range(len(stack) - 1, -1, -1):
                        if stack[i]["name"].lower() == name.lower():
                            o = stack.pop(i)
                            ev.append({"beat": o["beat"], "mark": o["name"],
                                       "end_beat": round(t, 3), "depth": 0})
                            break
                else:
                    stack.append({"name": name, "beat": round(t, 3)})
                    if name.lower().split()[0] in SECTIONS:
                        ev.append({"beat": round(t, 3), "tag": name})
            continue
        for tok in line.split():
            m = TOKEN_RE.match(tok)
            if not m:
                continue
            den, body = int(m.group(1)), m.group(2)
            rep = 1
            mm = re.match(r"^(.*?)x(\d+)$", body)
            if mm:
                body, rep = mm.group(1), int(mm.group(2))
            t += (beats_per_bar / den) * rep
    return ev


def chord_notes(name, octave=4):
    c = wb.parse_chord(name)
    if not c:
        return []
    root, intervals, _ = c
    base = 12 * (octave + 1)
    return [f"{NAMES[(base + root + i) % 12]}{((base + root + i) // 12) - 1}" for i in intervals[:4]]


def blocks_for(d, channel):
    """Blocs MIDI explicites d'un canal (bornes normalisées, triées)."""
    raw = (d.get("midiBlocks") or {}).get(str(channel)) or []
    out = []
    for b in raw:
        if not isinstance(b, dict):
            continue
        try:
            start = float(b.get("startBeat", 0))
            end = float(b.get("endBeat", 0))
        except (TypeError, ValueError):
            continue
        if end <= start:
            continue
        out.append({"startBeat": start, "endBeat": end, "muted": bool(b.get("muted"))})
    out.sort(key=lambda x: x["startBeat"])
    return out


def drop_notes_in_muted_blocks(notes, blocks):
    """Retire les notes qui COMMENCENT dans un bloc muet (lecture/export)."""
    muted = [b for b in blocks if b["muted"]]
    if not muted:
        return notes
    return [n for n in notes
            if not any(b["startBeat"] <= float(n.get("startTime", 0)) < b["endBeat"] for b in muted)]


def clamp_notes_to_blocks(notes, blocks):
    """Miroir de `clampNotesToBlocks` (frontend) : les blocs forment la FENÊTRE
    de lecture — une note qui commence hors bloc NE JOUE PAS, une note qui
    dépasse est coupée à la borne. Le document garde les notes intactes."""
    if not blocks:
        return notes
    out = []
    for n in notes:
        start = float(n.get("startTime", 0))
        b = next((x for x in blocks if x["startBeat"] <= start < x["endBeat"]), None)
        if b is None:
            continue
        dur = float(n.get("duration", 0))
        end = min(start + dur, b["endBeat"])
        if end - start <= 0:
            continue
        out.append({**n, "duration": max(1 / 64, end - start)})
    return out


def _norm_bank(v):
    """128 (« banque percussion » du sélecteur) → 127 par DÉCRÉMENT.
    MIDI n'accepte que 0..127 ; un masquage transformerait 128 en 0."""
    try:
        n = int(v or 0)
    except Exception:
        return 0
    if n <= 0:
        return 0
    # 1-based → 0-based (1 → 0, 128 → 127).
    return min(127, n - 1)


def tracks_payload(d):
    src = [t for t in (d.get("tracks") or []) if isinstance(t, dict)]
    solo_on = any(bool(t.get("solo")) for t in src)
    out = []
    for t in src:
        # `effectiveMute` du frontend : le SOLO prime, sinon le mute décide.
        mute = (not bool(t.get("solo"))) if solo_on else bool(t.get("mute"))
        cfg = {
            "channel": t.get("channel", 0), "program": t.get("program", 0),
            "volume": t.get("volume", 100), "mute": mute,
            "drums": t.get("drums", False),
            "effects": t.get("effects", t.get("fx", {})),
            "transpose": t.get("transpose", 0),
            # BANQUE PAR PISTE (CC0/CC32) : sans ces champs, le player rendait
            # cette piste avec la banque principale (banque ignorée).
            "bank_msb": _norm_bank(t.get("bank_msb")),
            "bank_lsb": _norm_bank(t.get("bank_lsb")),
        }
        if t.get("label"):
            cfg["label"] = t["label"]
        if t.get("kit"):
            cfg["kit"] = t["kit"]
        out.append(cfg)
    return out


def grid_path(name):
    base = os.path.basename(name)
    if not base.endswith(".json"):
        base += ".json"
    return os.path.join(GRID_DIR, base)


def load_grid(name):
    with open(grid_path(name), encoding="utf-8") as f:
        return json.load(f)


def project_info(name):
    d = load_grid(name)
    tracks = [
        {"channel": int(t.get("channel", 0)), "label": t.get("label") or f"Piste {t.get('channel', 0)}",
         "drums": bool(t.get("drums")), "mute": bool(t.get("mute"))}
        for t in (d.get("tracks") or []) if isinstance(t, dict)
    ]
    audio = [
        {"id": t.get("id") or "", "name": t.get("name") or "Audio", "mute": bool(t.get("mute"))}
        for t in (d.get("audioTracks") or []) if isinstance(t, dict)
    ]
    beats = float((d.get("sig") or "4/4").split("/")[0])
    events, tempos = parse_with_tempo(cp.expand_blocks(d.get("input") or ""), beats)
    total = max((s + du for s, du, _ in events), default=0)
    # LONGUEUR MUSICALE réelle : la fin du CONTENU (grille, notes, blocs MIDI).
    # Le WAV rendu va souvent PLUS LOIN (queue de réverbération/delay) : boucler
    # sur la durée du fichier ajoutait cette queue à chaque passage → boucle
    # irrégulière (rapporté le 22/11/2026).
    content_beats = total
    for notes in (d.get("pianoNotes") or {}).values():
        for n in notes or []:
            try:
                content_beats = max(content_beats, float(n.get("startTime", 0)) + float(n.get("duration", 0)))
            except (TypeError, ValueError):
                continue
    for blocks in (d.get("midiBlocks") or {}).values():
        for b in blocks or []:
            try:
                content_beats = max(content_beats, float(b.get("endBeat", 0)))
            except (TypeError, ValueError):
                continue
    tempo_now = int(d.get("tempo") or 120)
    music_sec = beat_to_sec(content_beats, tempo_now, tempos)
    return {
        "name": os.path.basename(name).replace(".json", ""),
        "tempo": int(d.get("tempo") or 120),
        "sig": d.get("sig") or "4/4",
        "pattern": d.get("pattern") or "",
        "bars": round(total / beats) if beats else 0,
        "chords": sum(1 for _, _, c in events if c),
        "mtime": int(os.path.getmtime(grid_path(name))),
        "tracks": tracks,
        "audioTracks": audio,
        "loop": {"start": float(d.get("locL") or 0), "end": float(d.get("locR") or 0),
                 "on": bool(d.get("loopOn"))},
        # Fin MUSICALE (secondes) : la boucle s'arrête là, pas à la fin du WAV
        # (qui contient les queues d'effets).
        "musicEndSec": round(music_sec, 3),
        # Affichage de l'accord pendant la lecture (modal façon chordZIC)
        "timeline": [{"beat": s, "beatEnd": round(s + du, 3), "chord": c}
                     for s, du, c in events if c],
        "tempoMap": [{"beat": b, "bpm": v} for b, v in tempos],
    }


def build_payload(name, walking=None, mute_channels=None):
    """Payload /render-wav construit avec TOUTES les données du fichier JSON.
    Rien n'est imposé : walking = walkingBass, notes = pianoNotes, pistes = tracks,
    et les réglages (use432, volume, groove, reggae/salsa/jazz) suivent le projet."""
    d = load_grid(name)
    beats = float((d.get("sig") or "4/4").split("/")[0])
    text = cp.expand_blocks(d.get("input") or "")
    events, tempos = parse_with_tempo(text, beats)

    body = {
        "seq": [],
        "tempo": int(d.get("tempo") or 120),
        "sig": d.get("sig") or "4/4",
        "pattern": d.get("pattern") or "rock",
        "groove": d.get("groove") or "binaire",
        "walking": bool(d.get("walkingBass", False)),
        "use432": bool(d.get("use432Hz", False)),
    }
    for ev, dur, c in ((e[0], e[1], e[2]) for e in events):
        if not c:
            continue
        notes = chord_notes(c)
        if notes:
            body["seq"].append({"notes": notes, "beats": dur})

    # Pistes : envoyées SEULEMENT si le fichier les décrit (sinon le moteur
    # applique ses pistes par défaut ; une liste vide couperait tout le son).
    mute_channels = set(mute_channels or [])
    tr = tracks_payload(d)
    if tr:
        for t in tr:
            if t["channel"] in mute_channels:
                t["mute"] = True
        body["tracks"] = tr
    elif mute_channels:
        # Projet sans `tracks` : on envoie les rôles PAR DÉFAUT du moteur
        # (mêmes canaux/programmes) avec les mutes demandés par l'utilisateur.
        defaults = [(0, 51, 60), (2, 33, 70), (3, 48, 60), (9, 1, 90), (4, 2, 50), (1, 0, 80)]
        body["tracks"] = [
            {"channel": ch, "program": prog, "volume": vol, "mute": ch in mute_channels,
             "drums": ch == 1, "effects": {}, "transpose": 0}
            for ch, prog, vol in defaults
        ]

    # PianoRoll du projet : c'est LUI que l'app envoie (custom_notes).
    pn = d.get("pianoNotes") or {}
    custom, chans = [], set()
    if isinstance(pn, dict):
        for ch, notes in pn.items():
            try:
                channel = int(ch)
            except Exception:
                continue
            blocks = blocks_for(d, channel)
            heard = clamp_notes_to_blocks(drop_notes_in_muted_blocks(notes or [], blocks), blocks)
            # ⚠️ Le canal est déclaré CUSTOM même si toutes ses notes tombent
            # hors fenêtre : sinon le moteur le GÉNÉRERAIT (piste seed) alors
            # que l'app le laisse silencieux (même règle que `customChannelsOf`).
            chans.add(channel)
            for n in heard:
                custom.append({"channel": channel, "start_time": n.get("startTime", 0),
                               "pitch": n.get("pitch", 60), "duration": n.get("duration", 1),
                               "velocity": n.get("velocity", 96)})
    if custom:
        custom.sort(key=lambda n: (n["start_time"], n["channel"]))
        body["custom_notes"] = custom
        body["custom_channels"] = sorted(chans)

    # KITS de batterie par piste (le kit change le TIMBRE des percussions).
    kits = {str(t["channel"]): t["kit"] for t in (d.get("tracks") or [])
            if isinstance(t, dict) and t.get("kit")}
    if kits:
        body["kits"] = kits
    # Extensions diatoniques (9e/6e) — même valeur que l'app.
    if d.get("diatonicExt") is not None:
        body["diatonic_ext"] = bool(d.get("diatonicExt"))
    # Tonalité détectée par l'assistant d'harmonie.
    if isinstance(d.get("tonality"), dict):
        body["tonality"] = d["tonality"]
    # Courbes de contrôle pitch/volume par piste.
    if isinstance(d.get("automation"), dict) and d["automation"]:
        body["automation"] = d["automation"]

    # A : mêmes instruments par piste que chordZIC (VST3/SFZ/SF2).
    ri = d.get("renderInstruments") or {}
    if isinstance(ri, dict) and ri:
        body["instruments"] = ri
        engs = {v.get("engine") for v in ri.values() if isinstance(v, dict)}
        if "vst3" in engs:
            body["engine"] = "vst3"
        elif "sfz" in engs:
            body["engine"] = "sfz"

    for src, dst in (("reggaeVars", "reggae"), ("salsaVars", "salsa"), ("jazzVars", "jazz")):
        if isinstance(d.get(src), dict) and d[src]:
            body[dst] = d[src]
    if d.get("volume") is not None:
        body["master_vol"] = int(d["volume"])
    if tempos:
        body["tempo_map"] = [{"beat": b, "bpm": v} for b, v in tempos]

    auto = d.get("automation")
    if isinstance(auto, dict) and auto:
        # les courbes de CANAL partent au moteur ; la courbe MASTER est
        # appliquée PLUS TARD, sur le mix final (instruments + audio).
        auto_wo_master = {k: v for k, v in auto.items() if k != "master"}
        if auto_wo_master:
            body["automation"] = auto_wo_master

    struct = structure_from_text(text, beats)
    if struct:
        body["structure"] = struct
    if walking is not None:
        body["walking"] = bool(walking)
    return body


def beat_to_sec(beat, tempo, tempos):
    """Secondes depuis le début pour un beat, avec la carte de tempi."""
    t, b0, bpm = 0.0, 0.0, max(1, int(tempo))
    for b, v in sorted(tempos):
        if b <= 0:
            bpm = v
            continue
        if b >= beat:
            break
        t += (b - b0) * 60.0 / bpm
        b0, bpm = b, v
    return t + (beat - b0) * 60.0 / bpm


def _ff(expr_points, tempo, tempos):
    """[(beat, valeur 0..127)] → expression ffmpeg `volume` (t en secondes)."""
    def _bp(p):
        return (float(p["beat"]), float(p["value"])) if isinstance(p, dict) else (float(p[0]), float(p[1]))
    pts = [(beat_to_sec(b, tempo, tempos), max(0.0, min(1.0, v / 127.0)))
           for b, v in sorted((_bp(p) for p in expr_points), key=lambda x: x[0])]
    if not pts:
        return None
    # t AVANT le premier point = valeur du premier point (PAS d'extrapolation :
    # sinon gain négatif → phase inversée → « mur de sons »).
    expr = f"{pts[-1][1]:.6f}"
    for k in range(len(pts) - 1, 0, -1):
        ta, ga = pts[k - 1]
        tb, gb = pts[k]
        if tb <= ta:
            continue
        lerp = f"{ga:.6f}+({gb:.6f}-{ga:.6f})*(t-{ta:.4f})/({tb - ta:.4f})"
        expr = f"if(lt(t,{tb:.4f}),{lerp},{expr})"
    expr = f"if(lt(t,{pts[0][0]:.4f}),{pts[0][1]:.6f},{expr})"
    return expr


def _track_curves(name):
    """Courbes de VOLUME des pistes AUDIO du projet : {track_id: points}."""
    d = load_grid(name)
    auto = d.get("automation") or {}
    out = {}
    for k, v in auto.items() if isinstance(auto, dict) else []:
        if isinstance(k, str) and k.startswith("a:") and isinstance(v, dict):
            vol = v.get("volume") or {}
            if vol.get("enabled") and vol.get("points"):
                out[k[2:]] = vol["points"]
    return out


def _master_curve(name):
    d = load_grid(name)
    vol = ((d.get("automation") or {}).get("master") or {}).get("volume") or {}
    return vol.get("points") if vol.get("enabled") and vol.get("points") else None


def audio_clips(name, mute_audio=None):
    """Clips des pistes AUDIO du projet, placés en secondes (mute exclu)."""
    d = load_grid(name)
    beats = float((d.get("sig") or "4/4").split("/")[0])
    _, tempos = parse_with_tempo(cp.expand_blocks(d.get("input") or ""), beats)
    tempo = int(d.get("tempo") or 120)
    out = []
    mute_audio = set(mute_audio or [])
    for t in d.get("audioTracks") or []:
        if t.get("mute") or (t.get("id") in mute_audio):
            continue
        gain = max(0.0, min(1.0, float(t.get("volume", 100) or 0) / 100.0))
        for c in t.get("clips") or []:
            if c.get("muted"):
                continue          # bloc audio muet : jamais planifié
            f = c.get("file")
            if not f:
                continue
            path = os.path.join(AUDIO_DIR, os.path.basename(f))
            if not os.path.exists(path):
                continue
            s0 = float(c.get("srcStartSec") or 0)
            s1 = float(c.get("srcEndSec") or 0)
            out.append({
                "track": t.get("id") or t.get("name") or "",
                "path": path,
                "delay_ms": round(beat_to_sec(float(c.get("startBeat") or 0), tempo, tempos) * 1000, 1),
                "s0": s0, "s1": s1, "gain": round(gain, 3),
            })
    return out


def _pcm_of(wav):
    """(data_off, data_len, channels, rate, np.int16 2D) d'un WAV PCM 16 bits."""
    import numpy as np
    if len(wav) < 44 or wav[0:4] != b"RIFF":
        return None
    pos, off, ln, ch, rate = 12, 0, 0, 2, 44100
    while pos + 8 <= len(wav):
        cid = wav[pos:pos + 4]
        clen = int.from_bytes(wav[pos + 4:pos + 8], "little")
        body = pos + 8
        if cid == b"fmt " and body + 16 <= len(wav):
            ch = int.from_bytes(wav[body + 2:body + 4], "little")
            rate = int.from_bytes(wav[body + 4:body + 8], "little")
        elif cid == b"data":
            off = body
            ln = min(clen, len(wav) - body)
            break
        pos = body + clen + (clen & 1)
    if not off or not ln or ch == 0:
        return None
    arr = np.frombuffer(wav[off:off + ln], dtype="<i2").astype(np.float32)
    frames = arr.size // ch
    return off, ln, ch, rate, arr[:frames * ch].reshape(frames, ch)


def _sec_to_beat_array(sec, tempo, tempos):
    """Beat pour chaque seconde (carte de tempo, vectorisé)."""
    import numpy as np
    beat = np.empty_like(sec)
    b0, bpm, t0 = 0.0, float(tempo or 120), 0.0
    segs = []
    for b, v in sorted(tempos or []):
        if b <= 0:
            bpm = float(v or bpm)
            continue
        t1 = t0 + (b - b0) * 60.0 / bpm
        segs.append((t0, t1, b0, bpm))
        b0, bpm, t0 = float(b), float(v or bpm), t1
    import math
    segs.append((t0, math.inf, b0, bpm))
    for ts, te, bs, bp in segs:
        m = (sec >= ts) & (sec < te)
        beat[m] = bs + (sec[m] - ts) * bp / 60.0
    return beat


def _to_pcm16(wav):
    """Normalise un WAV en PCM 16 bits stéréo 44,1 kHz (les moteurs externes
    peuvent sortir du 24 bits ou du flottant, que `_pcm_of` ne lit pas)."""
    import subprocess, tempfile
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fi:
            fi.write(wav)
            src = fi.name
        dst = src + ".16.wav"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src,
                        "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", dst],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(dst, "rb") as f:
            out = f.read()
        os.remove(src); os.remove(dst)
        return out
    except Exception:
        return wav


def _apply_curve(wav, points, tempo, tempos):
    """Applique une courbe de volume (points {beat,value 0..127}) au PCM."""
    import numpy as np
    if not points:
        return wav
    pcm = _pcm_of(wav)
    if pcm is None:
        return wav
    off, ln, _ch, rate, arr = pcm
    xs = [float(p["beat"]) for p in points]
    ys = [max(0.0, min(1.0, float(p["value"]) / 127.0)) for p in points]
    if not xs:
        return wav
    sec = np.arange(arr.shape[0], dtype=np.float64) / float(rate)
    beat = _sec_to_beat_array(sec, tempo, tempos)
    gains = np.interp(beat, xs, ys)  # avant 1er point / après dernier = bornes
    arr = arr * gains[:, None]
    out = bytearray(wav)
    out[off:off + ln] = np.clip(np.round(arr), -32768, 32767).astype("<i2").tobytes()
    return bytes(out)


def _run_ff(cmd):
    import subprocess
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def mix_audio(instrument_wav, clips, name=None):
    """Mixe instruments + clips audio, applique les COURBES DE VOLUME des
    pistes audio (volume de piste) puis la COURBE MASTER sur le mix FINAL."""
    master = _master_curve(name) if name else None
    track_curves = _track_curves(name) if name else {}
    if not clips and not master:
        return instrument_wav
    d = load_grid(name) if name else {}
    tempo = int(d.get("tempo") or 120)
    beats = float((d.get("sig") or "4/4").split("/")[0])
    _, tempos = parse_with_tempo(cp.expand_blocks(d.get("input") or ""), beats)

    import shutil, tempfile
    work = tempfile.mkdtemp(prefix="plmix_")
    try:
        inst = os.path.join(work, "inst.wav")
        with open(inst, "wb") as f:
            f.write(instrument_wav)

        groups = {}
        for c in clips:
            groups.setdefault(c.get("track") or c["path"], []).append(c)

        inputs = ["-i", inst]
        chains, mixins = [], ["[0:a]"]
        idx = 1
        for _tid, cs in groups.items():
            curve = track_curves.get(_tid)
            if curve:
                cmd = ["ffmpeg", "-y", "-loglevel", "error"]
                for c in cs:
                    cmd += ["-i", c["path"]]
                parts, ins = [], []
                for k, c in enumerate(cs):
                    ch = f"[{k}:a]"
                    if c["s1"] > c["s0"]:
                        ch += f"atrim=start={c['s0']}:end={c['s1']},asetpts=PTS-STARTPTS,"
                    ch += f"adelay={int(c['delay_ms'])}|{int(c['delay_ms'])}[c{k}]"
                    parts.append(ch); ins.append(f"[c{k}]")
                premix = os.path.join(work, f"t{idx}.wav")
                parts.append("".join(ins) + f"amix=inputs={len(cs)}:duration=longest:normalize=0[pm]")
                cmd += ["-filter_complex", ";".join(parts), "-map", "[pm]",
                        "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", premix]
                _run_ff(cmd)
                curved = os.path.join(work, f"t{idx}c.wav")
                with open(premix, "rb") as f:
                    curved_bytes = _apply_curve(f.read(), curve, tempo, tempos)
                with open(curved, "wb") as f:
                    f.write(curved_bytes)
                inputs += ["-i", curved]
                mixins.append(f"[{idx}:a]")
                idx += 1
            else:
                for c in cs:
                    inputs += ["-i", c["path"]]
                    ch = f"[{idx}:a]"
                    if c["s1"] > c["s0"]:
                        ch += f"atrim=start={c['s0']}:end={c['s1']},asetpts=PTS-STARTPTS,"
                    ch += f"adelay={int(c['delay_ms'])}|{int(c['delay_ms'])},volume={c['gain']}[a{idx}]"
                    chains.append(ch)
                    mixins.append(f"[a{idx}]")
                    idx += 1

        out = os.path.join(work, "out.wav")
        if len(mixins) == 1:
            return _apply_curve(instrument_wav, master, tempo, tempos) if master else instrument_wav
        else:
            post = ""
            if False:  # (master appliqué en NumPy APRÈS le mix)
                post = ""
            parts = chains + ["".join(mixins)
                              + f"amix=inputs={len(mixins)}:duration=longest:normalize=0{post}[out]"]
            _run_ff(["ffmpeg", "-y", "-loglevel", "error"] + inputs
                    + ["-filter_complex", ";".join(parts), "-map", "[out]",
                       "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", out])
        with open(out, "rb") as f:
            data = f.read()
        if master:
            data = _apply_curve(data, master, tempo, tempos)
        return data
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _channel_banks(name):
    """Banques SF2 PAR CANAL du projet (renderInstruments exportés, A)."""
    d = load_grid(name)
    ri = d.get("renderInstruments") or {}
    out = {}
    for k, v in (ri.items() if isinstance(ri, dict) else []):
        try:
            ch = int(k)
        except Exception:
            continue
        if isinstance(v, dict) and v.get("engine") == "sf2" and v.get("path") and os.path.exists(v["path"]):
            out[ch] = v["path"]
    return out


def _post_render(body):
    import urllib.request as u
    req = u.Request(BACKEND + "/render-wav", data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json"})
    with u.urlopen(req, timeout=900) as r:
        return r.read()


def _sum_wavs(wavs):
    """Somme des WAV PCM 16 bits de même format (pistes rendues séparément)."""
    import numpy as np
    if len(wavs) == 1:
        return wavs[0]
    base = _pcm_of(wavs[0])
    if base is None:
        return wavs[0]
    _off, _ln, ch, _rate, acc = base
    arr = acc.astype(np.float32)
    for w in wavs[1:]:
        p = _pcm_of(w)
        if p is None:
            continue
        a2 = p[4]
        n = min(arr.shape[0], a2.shape[0])
        arr = arr[:n] + a2[:n]
    out = bytearray(wavs[0])
    _o, ln, _c, _r, _a = base
    ints = np.clip(np.round(arr), -32768, 32767).astype("<i2")
    out[_o:_o + min(ln, ints.nbytes)] = ints.tobytes()[:min(ln, ints.nbytes)]
    return bytes(out)


def _render_per_track(name):
    """A2 : une passe PAR CANAL — banques SF2 (CC11 côté serveur) et moteurs
    EXTERNES (VST3/SFZ) avec la COURBE DE VOLUME appliquée au WAV (NumPy)."""
    d = load_grid(name)
    ri = d.get("renderInstruments") or {}
    sf2, ext = {}, {}
    if isinstance(ri, dict):
        for k, v in ri.items():
            try:
                ch = int(k)
            except Exception:
                continue
            if not isinstance(v, dict):
                continue
            eng, path = v.get("engine"), v.get("path")
            if eng == "sf2" and path and os.path.exists(path):
                sf2[ch] = path
            elif eng in ("vst3", "sfz") and path:
                ext[ch] = (eng, path)
    if not sf2 and not ext:
        return None

    template = build_payload(name)
    tracks = template.get("tracks") or []
    allch = [t["channel"] for t in tracks]
    auto = template.get("automation") or {}
    auto_wo_master = {k: v for k, v in auto.items()
                      if k != "master" and not (isinstance(k, str) and k.startswith("a:"))}
    tempo = int(d.get("tempo") or 120)
    beats = float((d.get("sig") or "4/4").split("/")[0])
    _, tempos = parse_with_tempo(cp.expand_blocks(d.get("input") or ""), beats)

    parts = []
    # 1) SF2 : une passe par canal (CC11 appliqué par le serveur).
    for ch, sf in sf2.items():
        body = dict(template)
        body["tracks"] = [{**t, "mute": t["channel"] != ch} for t in tracks]
        body["automation"] = auto_wo_master
        body["soundfont"] = sf
        parts.append(_post_render(body))
    # 2) MOTEURS EXTERNES (VST3/SFZ) : une passe par canal, puis COURBE au WAV.
    for ch, (eng, path) in ext.items():
        body = dict(template)
        body["tracks"] = [{**t, "mute": t["channel"] != ch} for t in tracks]
        body["automation"] = {k: v for k, v in auto_wo_master.items() if k != str(ch)}
        body["instruments"] = {str(ch): {"engine": eng, "path": path}}
        body["engine"] = eng
        w = _post_render(body)
        cv = (auto.get(str(ch)) or {}).get("volume")
        if cv and cv.get("enabled") and cv.get("points"):
            w = _apply_curve(_to_pcm16(w), cv["points"], tempo, tempos)
        parts.append(w)
    # 3) Reste (FluidSynth) : une passe avec la banque live.
    rest = [c for c in allch if c not in sf2 and c not in ext]
    if rest:
        body = dict(template)
        body["tracks"] = [{**t, "mute": t["channel"] not in rest} for t in tracks]
        body["automation"] = auto_wo_master
        body.pop("instruments", None)
        body.pop("engine", None)
        lb = live_bank()
        if lb:
            body["soundfont"] = lb
        parts.append(_post_render(body))
    return _sum_wavs(parts) if parts else None


def live_bank():
    """Banque du moteur LIVE du serveur (celle que l'utilisateur a choisie
    dans chordZIC) — pour rendre avec LA MÊME que ce qu'il entend."""
    try:
        with urllib.request.urlopen(BACKEND + "/live-instrument", timeout=5) as r:
            st = json.load(r)
        sf = ((st or {}).get("fluid") or {}).get("soundfont")
        if sf and os.path.exists(sf):
            return sf
    except Exception:
        pass
    return None


def render(name, walking=None, mute_channels=None, mute_audio=None):
    """Rend (ou relit le cache) le WAV du projet."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    body = build_payload(name, walking, mute_channels)
    bank = live_bank()
    if bank:
        body["soundfont"] = bank
    clips = audio_clips(name, mute_audio)
    audio_sig = [(c["path"], os.path.getmtime(c["path"])) for c in clips]
    key = hashlib.sha1(json.dumps({"n": name, "m": os.path.getmtime(grid_path(name)), "w": walking,
                                   "b": body, "sf": bank, "a": audio_sig, "mc": sorted(mute_channels or []), "ma": sorted(mute_audio or [])}, sort_keys=True, default=str).encode()).hexdigest()[:16]
    path = os.path.join(CACHE_DIR, f"{os.path.basename(name).replace('.json','')}-{key}.wav")
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    wav = _render_per_track(name)
    if wav is None:
        req = urllib.request.Request(BACKEND + "/render-wav",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=900) as r:
            wav = r.read()
    if clips or _master_curve(name):
        wav = mix_audio(wav, clips, name)
    with open(path, "wb") as f:
        f.write(wav)
    return wav


# ─── HTTP ───────────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, ctype, data):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                return self._send(200, "text/html; charset=utf-8", f.read())
        if u.path == "/api/projects":
            files = sorted(f for f in os.listdir(GRID_DIR) if f.endswith(".json"))
            out = []
            for f in files:
                try:
                    out.append(project_info(f))
                except Exception:
                    continue
            return self._send(200, "application/json", json.dumps(out).encode())
        self._send(404, "text/plain", b"not found")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path != "/api/render":
            return self._send(404, "text/plain", b"not found")
        q = urllib.parse.parse_qs(u.query)
        name = (q.get("name") or [""])[0]
        wq = (q.get("walking") or [""])[0]
        walking = None if wq == "" else (wq != "0")
        def _ints(key):
            raw = (q.get(key) or [""])[0]
            return [int(x) for x in raw.split(",") if x.strip().isdigit()]
        mute_channels = _ints("mute")
        mute_audio = [x for x in ((q.get("muteAudio") or [""])[0]).split(",") if x.strip()]
        if not name or not os.path.exists(grid_path(name)):
            return self._send(404, "text/plain", b"projet inconnu")
        try:
            wav = render(name, walking, mute_channels, mute_audio)
        except Exception as e:  # noqa: BLE001
            return self._send(500, "text/plain; charset=utf-8", f"rendu impossible : {e}".encode())
        self._send(200, "audio/wav", wav)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--dir", default=GRID_DIR)
    a = ap.parse_args()
    GRID_DIR = os.path.abspath(os.path.expanduser(a.dir))
    print(f"player chordZIC : {GRID_DIR} → http://0.0.0.0:{a.port}/", flush=True)
    ThreadingHTTPServer(("0.0.0.0", a.port), Handler).serve_forever()
