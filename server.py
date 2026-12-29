#!/usr/bin/env python3
"""Freesting, pannello per la TV: orologio, meteo, stato del PC, pulsanti e YouTube.

Le pagine sono HTML/CSS/JS volutamente vecchio stile: devono funzionare sul
browser di una Samsung Smart TV del 2011-2012 (niente flexbox, fetch, HTTPS).
"""
import glob
import html
import ipaddress
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import libreria
import tv

QUI = Path(__file__).resolve().parent
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "freesting"
VIDEO = CACHE / "video"   # questa cartella è condivisa anche con AllShare/DLNA
CACHE_MAX = 5 * 1024**3
DURATA_MAX = 3 * 3600
ID_VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")
LINK_YOUTUBE = re.compile(r"(?:youtu\.be/|youtube\.com/(?:shorts/|live/|embed/|watch\?(?:\S*&)?v=))([A-Za-z0-9_-]{11})")
GIORNI = "lunedì martedì mercoledì giovedì venerdì sabato domenica".split()
MESI = ("gennaio febbraio marzo aprile maggio giugno luglio agosto "
        "settembre ottobre novembre dicembre").split()
# H.264 + AAC in MP4: è ciò che la TV sa decodificare, e il PC non deve convertire nulla.
FORMATO = "bv*[vcodec^=avc1][height<=720]+ba[ext=m4a]/b[ext=mp4][vcodec^=avc1][height<=720]"

config = {"porta": 8080, "citta": "Roma", "collegamenti": []}
meteo = "Meteo in caricamento..."
lavori = {}          # id video -> testo di avanzamento, oppure ("errore", testo)
schede = {}          # id video -> {"title", "channel", "duration"}, dalle ricerche fatte
simili = {}          # id video -> id dei video suggeriti (None = li sto cercando)
coda = []            # id dei prossimi video
cronologia = []      # id già trasmessi, l'ultimo in fondo
preferiti = []       # id salvati, l'ultimo in fondo
playlist = {}        # id playlist -> {"titolo", "video"}, quelle aperte o salvate
salvate = []         # id delle playlist salvate
continua = True      # a coda vuota parte il primo suggerito
lavori_lock = threading.RLock()  # protegge lavori, trasmissione, coda e tutta la libreria
un_download = threading.Lock()   # con 2 GB di RAM ne basta uno alla volta
ultimo_aggiornamento = 0.0
trasmissione = None  # la Trasmissione in corso verso la TV
precaricato = None   # il Flusso del primo video in coda, preparato in anticipo
schermata = None     # {"tv", "testi", "file"} se sulla TV c'è la schermata d'attesa
flussi = {}          # nome del file -> Flusso, quelli che la TV può chiedere
in_onda = None       # percorso di ciò che la TV sta mostrando per conto nostro
serve_stop = False   # True se si scopre che questa TV non accetta un video sopra l'altro
richieste = {}       # percorso -> Event, segnalato quando la TV lo chiede davvero
tv_nota = None       # indirizzo dei comandi della TV, trovato l'ultima volta
falliti = set()      # video che non si è riusciti a preparare: si saltano finché c'è altro
errori_di_fila = 0   # video non riusciti uno dopo l'altro
avviso = ""          # esito dell'ultima richiesta di schermata, per il telecomando
tv_lock = threading.Lock()  # un comando "riproduci" alla volta: la schermata non deve coprire un video

ID_PLAYLIST = re.compile(r"[A-Za-z0-9_-]{10,64}")
LINK_PLAYLIST = re.compile(r"youtube\.com/\S*[?&]list=([A-Za-z0-9_-]{10,64})")

e = html.escape


# ---------- libreria ----------

def carica_libreria():
    global continua
    d = libreria.carica()
    for lista, nome in ((coda, "coda"), (cronologia, "cronologia"), (preferiti, "preferiti")):
        lista[:] = [v for v in d.get(nome, []) if ID_VIDEO.fullmatch(v)]
    salvate[:] = [p for p in d.get("playlist", {}) if ID_PLAYLIST.fullmatch(p)]
    playlist.update({p: d["playlist"][p] for p in salvate})
    schede.update(d.get("schede", {}))
    continua = d.get("continua", True)


def salva_libreria():
    with lavori_lock:
        usati = {*coda, *cronologia, *preferiti, *(v for p in salvate for v in playlist[p]["video"])}
        try:
            libreria.salva({"coda": coda, "cronologia": cronologia, "preferiti": preferiti, "continua": continua,
                            "playlist": {p: playlist[p] for p in salvate},
                            "schede": {v: schede[v] for v in usati if v in schede}})
        except OSError as err:
            print("libreria non salvata:", err, file=sys.stderr, flush=True)


# ---------- informazioni ----------

def scarica_json(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.load(r)


def descrizione_meteo(codice):
    for limite, testo in ((0, "sereno"), (2, "poco nuvoloso"), (3, "coperto"), (48, "nebbia"),
                          (57, "pioviggine"), (67, "pioggia"), (77, "neve"),
                          (82, "rovesci"), (86, "rovesci di neve"), (99, "temporale")):
        if codice <= limite:
            return testo
    return ""


def aggiorna_meteo():
    global meteo
    luogo = None
    while True:
        try:
            if luogo is None:
                q = urllib.parse.urlencode({"name": config["citta"], "count": 1, "language": "it"})
                trovati = scarica_json("https://geocoding-api.open-meteo.com/v1/search?" + q).get("results")
                if not trovati:
                    meteo = "Città non trovata: " + config["citta"]
                    return
                luogo = trovati[0]
            d = scarica_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
                "latitude": luogo["latitude"], "longitude": luogo["longitude"],
                "current": "temperature_2m,weather_code", "timezone": "auto",
                "daily": "temperature_2m_min,temperature_2m_max", "forecast_days": 1}))
            meteo = "%s: %.0f°C, %s (min %.0f°, max %.0f°)" % (
                luogo["name"], d["current"]["temperature_2m"],
                descrizione_meteo(d["current"]["weather_code"]),
                d["daily"]["temperature_2m_min"][0], d["daily"]["temperature_2m_max"][0])
            time.sleep(900)
        except Exception as err:  # rete assente o risposta inattesa: si riprova
            print("meteo:", err, file=sys.stderr)
            meteo = "Meteo non disponibile"
            time.sleep(60)


def temperatura_cpu():
    for nome in glob.glob("/sys/class/hwmon/hwmon*/name"):
        try:
            if Path(nome).read_text().strip() == "coretemp":
                valori = [int(Path(f).read_text()) for f in glob.glob(os.path.dirname(nome) + "/temp*_input")]
                return "%d°C" % (max(valori) // 1000)
        except (OSError, ValueError):
            pass
    return "n.d."


def html_stato():
    t = time.localtime()
    mem = {r.split(":")[0]: int(r.split()[1]) for r in Path("/proc/meminfo").read_text().splitlines()}
    disco = shutil.disk_usage(Path.home())
    minuti = int(float(Path("/proc/uptime").read_text().split()[0]) // 60)
    righe = (
        ("Memoria usata", "%d%%" % (100 - 100 * mem["MemAvailable"] // mem["MemTotal"])),
        ("Disco libero", "%d GB" % (disco.free // 10**9)),
        ("CPU", temperatura_cpu()),
        ("Acceso da", "%dh %02dm" % divmod(minuti, 60)),
    )
    video = trasmissione
    sulla_tv = ('<a class="sulla-tv" href="/tv">Sulla TV: <b>%s</b></a>' % e(video.titolo)
                if video and video.attiva() else "")
    return ('<div class="ora">%s</div><div class="data">%s %d %s</div><div class="meteo">%s</div>%s<div class="pc">%s</div>'
            % (time.strftime("%H:%M", t), GIORNI[t.tm_wday], t.tm_mday, MESI[t.tm_mon - 1], e(meteo), sulla_tv,
               "".join('<span class="dato">%s <b>%s</b></span> ' % r for r in righe)))


# ---------- YouTube ----------

def runtime_js():
    """Primo motore JavaScript che parte davvero: su CPU vecchie alcuni vanno in crash."""
    for nome, comando in (("deno", ["deno", "eval", "1"]), ("quickjs", ["qjs", "-e", "1"])):
        try:
            if subprocess.run(comando, capture_output=True, timeout=60).returncode == 0:
                return nome
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def ytdlp(*argomenti):
    js = ["--no-js-runtimes", "--js-runtimes", RUNTIME] if RUNTIME else []
    return [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-warnings", *js, *argomenti]


def leggi_elenco(indirizzo, quanti=16):
    """(titolo, id dei video) di una ricerca o di una playlist."""
    r = subprocess.run(ytdlp("--flat-playlist", "--playlist-items", "1:%d" % quanti, "-J", indirizzo),
                       capture_output=True, text=True, timeout=90)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[-300:] or "YouTube non risponde")
    dati = json.loads(r.stdout)
    video = [v for v in dati.get("entries") or [] if ID_VIDEO.fullmatch(v.get("id") or "")
             and v.get("title") not in ("[Private video]", "[Deleted video]")]
    for v in video:
        schede[v["id"]] = {c: v.get(c) for c in ("title", "channel", "duration")}
    return dati.get("title") or "", list(dict.fromkeys(v["id"] for v in video))


def elenca(indirizzo):
    return leggi_elenco(indirizzo)[1]


def apri_playlist(lista):
    """Rilegge la playlist da YouTube; se non risponde usa la copia che abbiamo."""
    try:
        titolo, video = leggi_elenco("https://www.youtube.com/playlist?list=" + lista, 200)
        if not video:
            raise RuntimeError("Playlist vuota o privata")
        with lavori_lock:
            playlist[lista] = {"titolo": titolo or "Playlist", "video": video}
    except Exception:
        if lista not in playlist:
            raise
    if lista in salvate:
        salva_libreria()
    return playlist[lista]


def titolo_di(vid):
    file = trova(vid)
    if file:
        return file.stem[:-14]
    if vid not in schede:  # link incollato: il titolo lo dice YouTube
        try:
            d = scarica_json("https://www.youtube.com/oembed?format=json&url=https://youtu.be/" + vid)
            schede[vid] = {"title": d["title"], "channel": d.get("author_name"), "duration": None}
        except (OSError, ValueError, KeyError):
            return "Video"
    return schede[vid]["title"] or "Video"


def cerca_simili(vid, titolo):
    """Il "mix" che YouTube crea da un video; se non c'è, una ricerca con lo stesso titolo."""
    with lavori_lock:
        if vid in simili:
            return
        simili[vid] = None
    trovati = []
    for indirizzo in ("https://www.youtube.com/watch?v=%s&list=RD%s" % (vid, vid), "ytsearch16:" + titolo):
        try:
            trovati = [v for v in elenca(indirizzo) if v != vid]
        except Exception as err:
            print("video simili:", err, file=sys.stderr, flush=True)
        if trovati:
            break
    simili[vid] = trovati


def aggiorna_ytdlp():
    """YouTube cambia spesso: quando un download fallisce, di solito basta aggiornare yt-dlp."""
    global ultimo_aggiornamento
    if time.time() - ultimo_aggiornamento < 6 * 3600:
        return False
    ultimo_aggiornamento = time.time()
    return subprocess.run([sys.executable, "-m", "pip", "install", "-qU", "yt-dlp[default]"]).returncode == 0


def trova(vid):
    """I file si chiamano "Titolo [id].mp4", così il titolo si legge anche in AllShare."""
    return next((f for f in VIDEO.glob("*.mp4") if f.stem.endswith("[%s]" % vid)), None)


def fai_spazio():
    file = sorted(VIDEO.glob("*.mp4"), key=lambda f: f.stat().st_mtime)
    totale = sum(f.stat().st_size for f in file)
    while file and totale > CACHE_MAX:
        vecchio = file.pop(0)
        totale -= vecchio.stat().st_size
        vecchio.unlink()


def prova_download(vid):
    """Scarica il video; restituisce None se è andata bene, altrimenti l'errore."""
    tmp = CACHE / "tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    p = subprocess.Popen(
        ytdlp("--quiet", "--progress", "--newline", "--no-playlist",
              "--progress-template", "download:AVANTI %(progress._percent_str)s",
              "--match-filters", "!is_live & duration <=? %d" % DURATA_MAX,
              "-f", FORMATO, "--merge-output-format", "mp4", "--windows-filenames",
              "--ppa", "Merger+ffmpeg_o:-movflags +faststart",
              "-o", str(tmp / "%(title).80B [%(id)s].%(ext)s"), "https://www.youtube.com/watch?v=" + vid),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    errore = ""
    for riga in p.stdout:
        if riga.startswith("AVANTI"):
            lavori[vid] = "Scarico: " + riga[6:].strip()
        elif riga.strip():
            errore = riga.strip()
            print("yt-dlp:", errore, file=sys.stderr)
    fatti = list(tmp.glob("*.mp4"))
    if p.wait() == 0 and len(fatti) == 1:
        fatti[0].replace(VIDEO / fatti[0].name)
        return None
    return errore or "Video in diretta, troppo lungo o senza un formato adatto alla TV"


def lavora(vid):
    try:
        with un_download:
            lavori[vid] = "Preparo il video..."
            errore = prova_download(vid)
            if errore and errore.startswith("ERROR"):
                lavori[vid] = "Aggiorno yt-dlp e riprovo..."
                if aggiorna_ytdlp():
                    errore = prova_download(vid)
            if errore:
                lavori[vid] = ("errore", errore)
            else:
                fai_spazio()
                lavori.pop(vid, None)
    except Exception as err:
        lavori[vid] = ("errore", str(err))


# ---------- trasmissione alla TV ----------

class Flusso:
    """Un video che arriva da YouTube in un file .ts che cresce.

    yt-dlp scarica video e audio, ffmpeg li unisce senza ricodificarli. La TV può leggere
    il file mentre cresce; quello del prossimo in coda viene preparato in anticipo.
    """
    contatore = itertools.count()

    def __init__(self, vid):
        self.vid, self.info = vid, {}
        self.testo, self.errore = "Chiedo il video a YouTube...", ""
        self.file = CACHE / "diretta" / ("%s-%d.ts" % (vid, next(self.contatore)))
        self.finito = self.fermato = False
        self.pronto = threading.Event()  # si può iniziare a guardare, oppure c'è un errore
        self.processi = []
        self.lucchetto = threading.Lock()
        flussi[self.file.name] = self

    def avvia_processo(self, comando, **opzioni):
        with self.lucchetto:
            if self.fermato:
                raise InterruptedError
            p = subprocess.Popen(comando, **opzioni)
            self.processi.append(p)
            return p

    def chiudi(self):
        with self.lucchetto:
            self.fermato = True
            for p in self.processi:
                if p.poll() is None:
                    p.kill()
        flussi.pop(self.file.name, None)
        self.file.unlink(missing_ok=True)

    def leggi_info(self):
        for tentativo in (1, 2):
            p = self.avvia_processo(
                ytdlp("-J", "--no-playlist", "--match-filters", "!is_live & duration <=? %d" % DURATA_MAX,
                      "-f", FORMATO, "https://www.youtube.com/watch?v=" + self.vid),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            uscita, errori = p.communicate()
            if self.fermato:
                raise InterruptedError
            if p.returncode == 0:
                info = json.loads(uscita or "null")
                if not info or "format_id" not in info:  # scartato dal filtro
                    raise RuntimeError("Video in diretta o troppo lungo")
                return info
            print("yt-dlp:", errori.strip(), file=sys.stderr, flush=True)
            if tentativo == 1:
                self.testo = "Aggiorno yt-dlp e riprovo..."
                if not aggiorna_ytdlp():
                    break
        raise RuntimeError(errori.strip()[-300:] or "YouTube non risponde")

    def scarica(self):
        self.info = self.leggi_info()
        self.file.parent.mkdir(parents=True, exist_ok=True)
        dati = self.file.with_suffix(".json")
        dati.write_text(json.dumps(self.info))
        formati = self.info.get("requested_formats") or [self.info]
        sorgenti = [self.avvia_processo(ytdlp("--quiet", "--load-info-json", str(dati),
                                              "-f", f["format_id"], "-o", "-"), stdout=subprocess.PIPE)
                    for f in formati]
        tubi = [p.stdout.fileno() for p in sorgenti]
        ingressi = [x for t in tubi for x in ("-i", "pipe:%d" % t)]
        ffmpeg = self.avvia_processo(
            ["ffmpeg", "-nostdin", "-v", "error", *ingressi, "-map", "0:v:0", "-map", "%d:a:0" % (len(tubi) - 1),
             "-c", "copy", "-f", "mpegts", "-y", str(self.file)], pass_fds=tubi)
        for p in sorgenti:
            p.stdout.close()
        self.testo = "Carico i primi secondi..."
        while ffmpeg.poll() is None:
            if not self.pronto.is_set() and self.file.exists() and self.file.stat().st_size > 3_000_000:
                self.pronto.set()
            time.sleep(0.2)
        dati.unlink(missing_ok=True)
        if self.fermato:
            raise InterruptedError
        if not self.file.exists() or not self.file.stat().st_size:
            raise RuntimeError("Il video non arriva da YouTube")

    def prepara(self):
        try:
            self.scarica()
        except InterruptedError:
            self.errore = "Interrotto"
            self.file.unlink(missing_ok=True)
        except Exception as err:
            print("flusso:", repr(err), file=sys.stderr, flush=True)
            self.errore = str(err)
        finally:
            self.finito = True
            self.pronto.set()


class Trasmissione:
    """Un video mandato al lettore della TV, dal primo comando alla fine della riproduzione."""

    def __init__(self, vid, completo):
        self.vid, self.completo = vid, completo
        self.titolo = (schede.get(vid) or {}).get("title") or "Video"
        self.durata = (schede.get(vid) or {}).get("duration") or 0
        self.testo, self.errore, self.tv = "Preparo...", False, None
        self.stato_tv, self.posizione = "", 0
        self.flusso = None
        self.fermata = self.inviata = False

    def chiudi(self):
        """Il flusso che la TV sta leggendo resta aperto finché non c'è altro da mostrare."""
        self.fermata = True
        if self.flusso and in_onda != "/diretta/" + self.flusso.file.name:
            self.flusso.chiudi()

    def aspetta_flusso(self):
        with lavori_lock:
            if self.fermata:
                raise InterruptedError
            if not self.flusso:
                self.flusso = Flusso(self.vid)
                threading.Thread(target=self.flusso.prepara, daemon=True).start()
        while not self.flusso.pronto.wait(0.3):
            self.testo = self.flusso.testo
        if self.fermata:
            raise InterruptedError
        if self.flusso.errore:
            raise RuntimeError(self.flusso.errore)
        self.titolo = self.flusso.info.get("title") or self.titolo
        self.durata = self.flusso.info.get("duration") or self.durata

    def attiva(self):
        return not (self.fermata or self.errore or self.stato_tv == "FINITO")

    def sorveglia(self):
        """Segue la riproduzione. Un attimo prima della fine manda già il prossimo video,
        così la TV non chiude il lettore e non ripassa dai canali."""
        global in_onda
        partito, visto, fermo, assente, la_tv_dice, finito = False, 0.0, 0, 0, False, False
        ultimo = time.monotonic()
        while not self.fermata and assente < 60:
            manca = self.durata - self.posizione if self.durata else 999
            time.sleep(0.5 if partito and manca < 15 else 2)
            try:
                stato = tv.stato(self.tv)
                posizione = tv.posizione(self.tv) if stato in ("PLAYING", "PAUSED_PLAYBACK") else 0
                assente = 0
            except (OSError, tv.ErroreTV):
                stato, posizione = "ASSENTE", 0
                assente += 1
            adesso = time.monotonic()
            if stato == "PLAYING":
                partito, fermo = True, 0
                visto += adesso - ultimo
            ultimo = adesso
            if not la_tv_dice and posizione > max(5, self.durata / 2):
                posizione = 0  # subito dopo il cambio la TV può riportare ancora il tempo del video di prima
            la_tv_dice = la_tv_dice or posizione > 0
            if posizione or not la_tv_dice:  # certe TV non riportano la posizione: conto io
                self.posizione = posizione or int(visto)
            self.stato_tv = stato
            alla_fine = not self.durata or self.posizione >= self.durata - 20
            if la_tv_dice and stato == "PLAYING" and self.durata and self.posizione >= self.durata - 1:
                finito = True
                break
            if partito and stato in ("STOPPED", "NO_MEDIA_PRESENT"):
                fermo += 1
                if fermo == 2 or self.durata and alla_fine:  # a metà video: due letture, può essere un'incertezza
                    finito = alla_fine
                    break
        if self.fermata:
            return
        self.stato_tv = "FINITO"
        if not finito:  # fermato dalla TV, o TV spenta: la coda aspetta
            in_onda = None
            return
        if not prossimo(self):
            mostra_schermata(self.tv)
        else:
            nuova = trasmissione
            time.sleep(0.5)
            if not nuova.inviata and not (nuova.flusso and nuova.flusso.pronto.is_set()) and not trova(nuova.vid):
                mostra_schermata(self.tv, in_arrivo=nuova)

    def esegui(self):
        global errori_di_fila, tv_nota
        try:
            self.titolo = titolo_di(self.vid)
            self.testo = "Cerco la TV..."
            self.tv = cerca_tv()
            if self.completo and not trova(self.vid):
                self.testo = "Scarico tutto il video..."
                lavora(self.vid)
                errore = lavori.get(self.vid)
                if isinstance(errore, tuple):
                    raise RuntimeError(errore[1])
            pronto = trova(self.vid)
            if pronto:
                self.titolo = pronto.stem[:-14]
                percorso, tipo = "/file/%s.mp4" % self.vid, "video/mp4"
            else:
                self.aspetta_flusso()
                percorso, tipo = "/diretta/" + self.flusso.file.name, "video/mpeg"
            self.testo = "Avvio sulla TV... Se la TV chiede conferma, scegli Consenti."
            with tv_lock:
                if self.fermata:
                    return
                manda(self.tv, percorso, self.titolo, tipo)
                self.inviata = True
            self.testo = ""
            errori_di_fila = 0
            threading.Thread(target=cerca_simili, args=(self.vid, self.titolo), daemon=True).start()
            self.sorveglia()
        except InterruptedError:
            pass
        except (tv.ErroreTV, OSError) as err:
            print("trasmissione:", repr(err), file=sys.stderr, flush=True)
            tv_nota = None
            self.testo, self.errore = str(err), True
            self.chiudi()
        except Exception as err:
            print("trasmissione:", repr(err), file=sys.stderr, flush=True)
            self.testo, self.errore = str(err), True
            self.chiudi()
            errori_di_fila += 1
            # un video non disponibile non deve fermare la coda
            if not (errori_di_fila < 4 and prossimo(self)) and in_onda:
                mostra_schermata(self.tv)

    def descrizione(self):
        return self.testo or {
            "": "Inviato alla TV", "PLAYING": "In riproduzione", "PAUSED_PLAYBACK": "In pausa",
            "TRANSITIONING": "La TV sta caricando...", "STOPPED": "Fermo", "NO_MEDIA_PRESENT": "Fermo",
            "FINITO": "Finito", "ASSENTE": "La TV non risponde"}.get(self.stato_tv, self.stato_tv)


def cerca_tv():
    """La TV dell'ultima volta, se risponde ancora; altrimenti la cerca sulla rete."""
    global tv_nota
    if tv_nota:
        try:
            tv.stato(tv_nota, 3)
            return tv_nota
        except (OSError, tv.ErroreTV):
            pass
    tv_nota = tv.trova_tv()
    return tv_nota


def manda(indirizzo_tv, percorso, titolo, tipo):
    """Mostra qualcosa sulla TV, se possibile senza passare dallo Stop. Va chiamata con tv_lock."""
    global in_onda, serve_stop
    url = "http://%s:%d%s" % (tv.indirizzo_locale(indirizzo_tv), config["porta"], percorso)
    chiesto = richieste[percorso] = threading.Event()
    diretto = in_onda and not serve_stop
    if diretto:
        try:
            tv.riproduci(indirizzo_tv, url, titolo, tipo, False)
            diretto = chiesto.wait(8)
        except tv.ErroreTV:
            diretto = False
        if not diretto:
            print("Questa TV vuole uno Stop tra un video e l'altro", flush=True)
            serve_stop = True
    if not diretto:
        tv.riproduci(indirizzo_tv, url, titolo, tipo, True)
    in_onda = percorso
    for vecchio in [p for p in richieste if p != percorso]:
        del richieste[vecchio]
    with lavori_lock:  # ora il video di prima non serve più
        tieni = (precaricato, trasmissione and trasmissione.flusso)
        for f in [f for n, f in flussi.items() if "/diretta/" + n != percorso and f not in tieni]:
            f.chiudi()


def da_preparare():
    """Il video che partirà dopo questo, se già si sa."""
    consigli = suggeriti() if continua and trasmissione and trasmissione.attiva() else []
    return next((v for v in coda + consigli if v not in falliti), None)


def precarica():
    """Tiene pronto il prossimo video, senza rubare risorse a quello che sta partendo."""
    global precaricato
    while True:
        time.sleep(1)
        with lavori_lock:
            t = trasmissione
            if t and t.attiva() and (
                    t.testo or simili.get(t.vid) is None or t.flusso and not t.flusso.finito):
                continue
            vid = da_preparare()
            if precaricato and (precaricato.vid != vid or precaricato.errore):
                if precaricato.errore:
                    falliti.add(precaricato.vid)
                precaricato.chiudi()
                precaricato = None
            if vid and not precaricato and not trova(vid):
                precaricato = Flusso(vid)
                threading.Thread(target=precaricato.prepara, daemon=True).start()


# ---------- schermata d'attesa sulla TV ----------

def testi_schermata(indirizzo):
    t = time.localtime()
    return {"indirizzo": "%s:%d" % (indirizzo, config["porta"]),
            "data": "%s %d %s" % (GIORNI[t.tm_wday].capitalize(), t.tm_mday, MESI[t.tm_mon - 1]),
            "meteo": meteo if "°" in meteo else " "}


def disegna_schermata(testi):
    """Scrive i testi e il codice QR sullo sfondo già pronto e restituisce il file JPEG."""
    import segno  # installato da installa.sh; serve solo qui
    cartella = CACHE / "schermata"
    shutil.rmtree(cartella, ignore_errors=True)
    cartella.mkdir(parents=True)
    for nome in ("testo.ttf", "titoli.ttf"):  # nomi semplici: i filtri di ffmpeg non amano i percorsi strani
        shutil.copy(QUI / "static/font" / nome, cartella)
    for nome, testo in testi.items():
        (cartella / (nome + ".txt")).write_text(testo)
    segno.make("http://" + testi["indirizzo"]).save(str(cartella / "qr.png"), scale=8, border=2,
                                                      dark="#0c2a31", light="#d7e3d0")
    scritta = "drawtext=textfile=%s.txt:expansion=none:fontfile=%s.ttf:fontsize=%d:fontcolor=%s:x=%d:y=%d"
    filtro = "[1]scale=400:400:flags=neighbor,format=rgb24[qr];[0]format=rgb24[f];[f][qr]overlay=1330:300:format=rgb," + ",".join((
        scritta % ("indirizzo", "titoli", 96, "0x0c2a31", 220, 455),
        scritta % ("data", "titoli", 60, "white", 120, 850),
        scritta % ("meteo", "testo", 46, "0xc3d8d6", 120, 930)))
    file = cartella / ("%d.jpg" % time.time())  # nome sempre nuovo: la TV non deve riusare la vecchia
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(QUI / "static/schermata.png"), "-i", "qr.png",
                    "-filter_complex", filtro, "-frames:v", "1", "-pix_fmt", "yuvj420p", "-q:v", "2", "-y", file.name],
                   cwd=cartella, check=True, timeout=60)
    return file


def mostra_schermata(indirizzo_tv=None, in_arrivo=None):
    """Mette sulla TV l'indirizzo per collegarsi. Non copre mai un video in corso;
    con in_arrivo copre l'attesa di un video che non è ancora pronto."""
    global schermata, avviso, in_onda
    try:
        indirizzo_tv = indirizzo_tv or cerca_tv()
        ip = tv.indirizzo_locale(indirizzo_tv)
        with tv_lock:
            t = trasmissione
            if t and t.attiva() and (t is not in_arrivo or t.inviata):
                return
            testi = testi_schermata(ip)
            if in_arrivo:
                testi.update(data="Tra poco", meteo=in_arrivo.titolo[:70])
            file = disegna_schermata(testi)
            nuova = schermata = {"tv": indirizzo_tv, "testi": testi, "file": file}
            manda(indirizzo_tv, "/schermata/" + file.name, "Freesting", "image/jpeg")
            if in_arrivo and schermata is nuova:
                schermata = None
            avviso = ""
    except Exception as err:
        print("schermata:", repr(err), file=sys.stderr, flush=True)
        schermata, avviso = None, "Schermata non mostrata: %s" % err
        if in_onda and not in_arrivo:  # almeno il video fermato non deve andare avanti
            in_onda = None
            try:
                tv.comando(indirizzo_tv, "Stop")
            except (OSError, tv.ErroreTV):
                pass


def aggiorna_schermata():
    """Ridisegna la schermata se cambiano meteo o data, ma solo se la TV la sta ancora mostrando."""
    while True:
        time.sleep(60)
        s = schermata
        if not s or trasmissione and trasmissione.attiva():
            continue
        try:
            if (testi_schermata(tv.indirizzo_locale(s["tv"])) != s["testi"]
                    and tv.stato(s["tv"]) == "PLAYING" and schermata is s):
                mostra_schermata(s["tv"])
        except (OSError, tv.ErroreTV):
            pass  # TV spenta


def trasmetti(vid, completo=False):
    global trasmissione, schermata, avviso, precaricato
    with lavori_lock:
        schermata, avviso = None, ""
        if trasmissione:
            trasmissione.chiudi()
        if vid in coda:
            coda.remove(vid)
        if vid in cronologia:
            cronologia.remove(vid)
        falliti.discard(vid)
        cronologia.append(vid)
        del cronologia[:-200]
        trasmissione = Trasmissione(vid, completo)
        if precaricato and precaricato.vid == vid and not precaricato.errore and not completo:
            trasmissione.flusso, precaricato = precaricato, None
        threading.Thread(target=trasmissione.esegui, daemon=True).start()
        salva_libreria()


def suggeriti():
    ultimo = trasmissione.vid if trasmissione else None
    return [v for v in simili.get(ultimo) or [] if v not in coda and v not in cronologia[-50:]]


def prossimo(finito=None):
    """Passa al prossimo in coda e dice se c'era. A coda vuota passa al primo suggerito
    se lo chiede una persona o se la riproduzione continua è accesa."""
    with lavori_lock:
        if finito and trasmissione is not finito:
            return True
        candidati = coda + (suggeriti() if continua or not finito else [])
        scelta = [v for v in candidati if v not in falliti][:1] or coda[:1]
        if scelta:
            trasmetti(scelta[0])
        return bool(scelta)


def metti_in_coda(video):
    with lavori_lock:
        nuovi = [v for v in video if v not in coda]
        coda.extend(nuovi[:300 - len(coda)])


def comanda_lista(azione, vid, lista):
    """Azioni su coda e libreria: non toccano la TV."""
    global continua
    with lavori_lock:
        if azione == "coda":
            metti_in_coda([vid])
        elif azione == "subito" and vid in coda:
            coda.remove(vid)
            coda.insert(0, vid)
        elif azione == "togli" and vid in coda:
            coda.remove(vid)
        elif azione == "svuota":
            coda.clear()
        elif azione == "preferito":
            preferiti.remove(vid) if vid in preferiti else preferiti.append(vid)
        elif azione == "dimentica":
            cronologia.clear()
        elif azione == "continua":
            continua = not continua
        elif azione == "pl_salva" and lista in playlist:
            salvate.remove(lista) if lista in salvate else salvate.append(lista)
        elif azione == "pl_coda" and lista in playlist:
            metti_in_coda(playlist[lista]["video"])
        elif azione == "pl_guarda" and lista in playlist:
            primo, *altri = playlist[lista]["video"]
            coda[:] = [v for v in coda if v not in altri]
            coda[:0] = altri
            trasmetti(primo)
    if vid and azione in ("coda", "preferito"):
        titolo_di(vid)  # link incollato: serve il titolo prima di salvare
    salva_libreria()


def comanda_tv(azione, vid):
    global schermata, in_onda
    t = trasmissione
    if azione in ("ora", "completo"):
        trasmetti(vid, azione == "completo")
    elif azione == "schermata":
        if not (t and t.attiva()):
            threading.Thread(target=mostra_schermata, daemon=True).start()
    elif azione == "ferma" and schermata and not (t and t.attiva()):
        vecchia, schermata, in_onda = schermata, None, None  # secondo "ferma": via anche la schermata
        try:
            tv.comando(vecchia["tv"], "Stop")
        except (OSError, tv.ErroreTV) as err:
            print("comando TV:", err, file=sys.stderr, flush=True)
    elif azione == "salta" or azione == "riprendi" and not (t and t.attiva()):
        if azione == "riprendi" and t and not coda:
            trasmetti(t.vid, t.completo)  # niente in coda: rivedi l'ultimo
        else:
            prossimo()
    elif t:
        if azione == "ferma":
            t.chiudi()
            t.testo = "Fermato"
            if t.tv:
                threading.Thread(target=mostra_schermata, args=(t.tv,), daemon=True).start()
        elif t.tv:
            try:
                tv.comando(t.tv, *(("Play", 10) if azione == "riprendi" else ("Pause", 10)),
                           **({"Speed": "1"} if azione == "riprendi" else {}))
                t.stato_tv = "PLAYING" if azione == "riprendi" else "PAUSED_PLAYBACK"
            except (OSError, tv.ErroreTV) as err:
                print("comando TV:", err, file=sys.stderr, flush=True)


SU_TV = ("pausa", "riprendi", "ferma", "salta", "schermata")
SU_TV_VIDEO = ("ora", "completo")
SU_LISTE = ("svuota", "dimentica", "continua")
SU_LISTE_VIDEO = ("coda", "subito", "togli", "preferito")
SU_PLAYLIST = ("pl_salva", "pl_coda", "pl_guarda")


# ---------- pagine ----------

def pagina(titolo, corpo, ricarica=0, qui=""):
    voci = (("Cerca", "/youtube"), ("Libreria", "/libreria"), ("Telecomando", "/tv"))
    return """<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8"><title>%s</title>%s
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#14424b">
<link rel="stylesheet" href="/stile.css"></head><body><div id="pagina">
<div class="testata"><a class="marchio" href="/"><span class="pungiglione"></span>freesting</a>%s</div>
%s
</div><script src="/app.js"></script></body></html>""" % (
        e(titolo + " - Freesting" if titolo else "Freesting"),
        '<meta http-equiv="refresh" content="%d">' % ricarica if ricarica else "",
        " ".join('<a class="voce%s" href="%s">%s</a>' % (" qui" if u == qui else "", u, n) for n, u in voci), corpo)


def modulo_cerca(testo=""):
    return """<form class="cerca" action="/youtube" method="get"><label for="q">Cerca su YouTube o incolla il link di un video o di una playlist</label>
<input id="q" name="q" type="text" value="%s"><button class="tasto giallo" type="submit">Cerca</button></form>""" % e(testo)


def pagina_home():
    altri = [(c["nome"], c["url"]) for c in config["collegamenti"]] + [("Prova TV", "/prova")]
    return pagina("", modulo_cerca() + '<div id="stato">%s</div><h2>Altro</h2>%s' % (
        html_stato(),
        '<form action="/tv" method="post"><button class="tasto" name="azione" value="schermata">'
        "Mostra l'indirizzo sulla TV</button></form>" + " ".join('<a class="tasto" href="%s">%s</a>' % (e(u), e(n)) for n, u in altri)))


def durata(secondi):
    m, s = divmod(int(secondi), 60)
    return "%d:%02d:%02d" % (m // 60, m % 60, s) if m >= 60 else "%d:%02d" % (m, s)


def tasto(vid, azione, scritta, classe):
    """Modulo con un solo tasto: funziona anche senza JavaScript."""
    return ('<form action="/tv" method="post"><input type="hidden" name="vid" value="%s">'
            '<button class="%s" name="azione" value="%s">%s</button></form>' % (vid, classe, azione, scritta))


def segnalibro(vid):
    salvato = vid in preferiti
    return ('<button class="tasto segna subito%s" name="azione" value="preferito" title="Preferito"><span class="nastro"></span>'
            '<span class="nascosto">Salva o togli dai preferiti</span></button>' % (" segnato" if salvato else ""))


def html_schede(ids):
    pezzi = []
    for vid in ids:
        v = schede.get(vid) or {}
        in_coda = vid in coda
        pezzi.append("""<div class="scheda"><a class="foto" href="/video/%s"><img src="/copertina/%s.jpg" alt="">%s</a>
<a class="nome" href="/video/%s">%s</a><span class="canale">%s</span>
<form action="/tv" method="post"><input type="hidden" name="vid" value="%s">
<button class="tasto giallo" name="azione" value="ora">Guarda</button>
<button class="tasto %s" name="azione" value="coda">%s</button>%s</form></div>""" % (
            vid, vid, '<span class="durata">%s</span>' % durata(v["duration"]) if v.get("duration") else "",
            vid, e(v.get("title") or "Video"), e(v.get("channel") or ""), vid,
            "fatto" if in_coda else "verde subito", "In coda" if in_coda else "+ Coda", segnalibro(vid)))
    return " ".join(pezzi)


def pagina_youtube(testo):
    corpo = modulo_cerca(testo)
    if testo:
        try:
            corpo += html_schede(elenca("ytsearch16:" + testo)) or "<p>Nessun video trovato. Prova con altre parole.</p>"
        except Exception as err:
            corpo += '<p class="errore">Ricerca non riuscita: %s</p>' % e(str(err))
    return pagina(testo or "Cerca", corpo, qui="/youtube")


def pagina_scelta(vid, lista):
    titolo = titolo_di(vid)
    return pagina(titolo, """<p><img src="/copertina/%s.jpg" alt="" width="320" height="180"></p><h1>%s</h1>
%s%s<p><a class="tasto" href="/video/%s?qui=1">Guarda su questo schermo</a>%s</p>""" % (
        vid, e(titolo), tasto(vid, "ora", "Guarda sulla TV", "tasto giallo"),
        tasto(vid, "coda", "+ Coda", "tasto verde subito"), vid,
        ' <a class="tasto" href="/playlist/%s">Apri tutta la playlist</a>' % lista if lista else ""))


def pagina_playlist(lista):
    try:
        p = apri_playlist(lista)
    except Exception as err:
        return pagina("Playlist", '<h1>Playlist non disponibile</h1><p class="errore">%s</p>'
                                  "<p>Controlla che non sia privata.</p>" % e(str(err)))
    tasti = "".join('<button class="tasto %s" name="azione" value="%s">%s</button>' % c for c in (
        ("giallo", "pl_guarda", "Guarda tutta"), ("verde", "pl_coda", "+ Coda tutta"),
        ("", "pl_salva", "Togli dalla libreria" if lista in salvate else "Salva in libreria")))
    return pagina(p["titolo"], '<h1>%s</h1><p>%d video</p><form class="spazio" action="/tv" method="post">'
                  '<input type="hidden" name="lista" value="%s">%s</form>%s' % (
                      e(p["titolo"]), len(p["video"]), lista, tasti, html_schede(p["video"])))


def pagina_libreria():
    elenco = "".join('<a class="tasto" href="/playlist/%s">%s (%d)</a>' % (
        p, e(playlist[p]["titolo"]), len(playlist[p]["video"])) for p in reversed(salvate))
    visti = html_schede(cronologia[:-41:-1])
    return pagina("Libreria", """<h1>Preferiti</h1>%s<h2>Playlist</h2>%s<h2>Visti di recente</h2>%s""" % (
        html_schede(preferiti[::-1]) or "<p>Premi il segnalibro su un video per ritrovarlo qui.</p>",
        elenco or "<p>Incolla il link di una playlist in Cerca, poi salvala.</p>",
        visti + '<form action="/tv" method="post"><button class="tasto rosso" name="azione" value="dimentica">'
                "Cancella la cronologia</button></form>" if visti else "<p>Qui compaiono i video mandati alla TV.</p>"),
        qui="/libreria")


def preparazione(vid):
    p = precaricato
    if vid in falliti:
        return "Non disponibile"
    if trova(vid) or p and p.vid == vid and p.pronto.is_set() and not p.errore:
        return "Pronto"
    return "In preparazione..." if p and p.vid == vid else ""


def stato_telecomando():
    """Tutto ciò che il telecomando mostra; i testi sono già HTML sicuro."""
    t = trasmissione
    with lavori_lock:
        in_coda, consigli = list(coda), suggeriti()[:9]
        dopo = [v for v in in_coda + (consigli if continua else []) if v not in falliti][:1]
    if in_coda:
        html_coda = "".join('<div class="riga"><img src="/copertina/%s.jpg" alt=""><span class="nome">%s</span><span class="canale">%s</span>%s</div>' % (
            v, e((schede.get(v) or {}).get("title") or "Video"), preparazione(v),
            tasto(v, "togli", "Togli", "tasto rosso subito")
            + (tasto(v, "subito", "Prima", "tasto blu subito") if n else "")) for n, v in enumerate(in_coda))
        if len(in_coda) > 1:
            html_coda += ('<form action="/tv" method="post"><button class="tasto subito" name="azione" value="svuota">'
                          "Svuota la coda (%d)</button></form>" % len(in_coda))
    else:
        html_coda = '<p>La coda è vuota. %s</p>' % (
            "Alla fine parte il primo dei prossimi video." if continua else
            'Premi "+ Coda" su un video e partirà alla fine di questo.')
    if consigli:
        html_simili = html_schede(consigli)
    elif t and t.attiva() and simili.get(t.vid, None) is None:
        html_simili = "<p>I suggerimenti arrivano poco dopo l'inizio del video.</p>"
    else:
        html_simili = '<p><a href="/youtube">Cerca un video</a> per avere dei suggerimenti.</p>'
    tempo = ""
    if t and t.attiva():
        stato = t.descrizione()
    elif avviso or schermata:
        stato = avviso or "Sulla TV c'è l'indirizzo per collegarsi. Premi ferma per toglierlo."
    else:
        stato = t.descrizione() if t else "Scegli un video, oppure premi play per avviare la coda."
    if t and t.posizione:
        tempo = durata(t.posizione) + (" di " + durata(t.durata) if t.durata else "")
    return {
        "vid": t.vid if t else "",
        "titolo": e(t.titolo) if t else "Niente sulla TV",
        "stato": e(stato),
        "errore": bool(t and t.errore),
        "suona": bool(t and t.attiva() and t.stato_tv != "PAUSED_PLAYBACK"),
        "tempo": tempo,
        "percento": min(100, 100 * t.posizione // t.durata) if t and t.durata else 0,
        "dopo": "Dopo: " + e((schede.get(dopo[0]) or {}).get("title") or "Video") if dopo else "",
        "coda": html_coda,
        "continua": continua,
        "preferito": bool(t and t.vid in preferiti),
        "simili": html_simili,
    }


def pagina_tv():
    s = stato_telecomando()
    nome = "Pausa" if s["suona"] else "Riproduci"
    return pagina("Telecomando", """<h1 class="nascosto">Telecomando</h1>
<div id="telecomando" class="telecomando%s">
<div class="schermo"><div id="titolo">%s</div><div id="stato-tv">%s</div>
<div class="binario"><div id="avanzamento" style="width: %d%%"></div></div><div id="tempo">%s</div></div>
<form class="pulsantiera" action="/tv" method="post">
<button class="chiave rosso subito" name="azione" value="ferma" title="Ferma"><span class="segno stop"></span><span class="nascosto">Ferma</span></button>
<button id="centrale" class="chiave giallo subito" name="azione" value="%s" title="%s"><span id="segno-centrale" class="segno %s"></span><span id="nome-centrale" class="nascosto">%s</span></button>
<button class="chiave blu subito" name="azione" value="salta" title="Prossimo video"><span class="segno salta"><span></span></span><span class="nascosto">Prossimo video</span></button>
</form>
<div id="dopo" class="dopo">%s</div>
<form class="modi" action="/tv" method="post">
<button id="continua" class="tasto subito%s" name="azione" value="continua">Riproduzione continua: <span id="continua-si">%s</span></button></form>
<form id="piano-b" class="piano-b" action="/tv" method="post"%s><input type="hidden" name="vid" value="%s">
<button id="preferito" class="tasto segna subito%s" name="azione" value="preferito"><span class="nastro"></span> <span id="preferito-si">%s</span></button><br>Non parte?
<button class="link subito" name="azione" value="completo">Scarica prima tutto il video</button></form>
</div>
<div class="accanto"><h2>In coda</h2><div id="coda">%s</div><h2>Prossimi video</h2><div id="simili">%s</div></div>
<div class="fine"></div>""" % (
        " guasto" if s["errore"] else "", s["titolo"], s["stato"], s["percento"], s["tempo"],
        "pausa" if s["suona"] else "riprendi", nome, "pausa" if s["suona"] else "play", nome,
        s["dopo"], " acceso" if s["continua"] else "", "sì" if s["continua"] else "no",
        "" if s["vid"] else ' style="display: none"', s["vid"],
        " segnato" if s["preferito"] else "", "Nei preferiti" if s["preferito"] else "Salva nei preferiti", s["coda"], s["simili"]), qui="/tv")


def pagina_video(vid, riprova, agente):
    titolo = titolo_di(vid)
    file = trova(vid)
    if file:
        os.utime(file)  # visto di recente: sarà l'ultimo a essere cancellato
        return pagina(titolo, riproduttore("/file/%s.mp4" % vid, 110, agente)
                      + "<h1>%s</h1>" % e(titolo) + ALLSHARE)
    with lavori_lock:
        stato = lavori.get(vid)
        if stato is None or (riprova and isinstance(stato, tuple)):
            stato = lavori[vid] = "In coda..."
            threading.Thread(target=lavora, args=(vid,), daemon=True).start()
    if isinstance(stato, tuple):
        return pagina(titolo, '<h1>%s</h1><p class="errore">%s</p><p><a class="tasto" href="/video/%s?qui=1&amp;riprova=1">Riprova</a></p>'
                      % (e(titolo), e(stato[1]), vid))
    return pagina(titolo, '<h1>%s</h1><p class="attesa">%s</p><p>Il video parte da solo appena pronto.</p>'
                  % (e(titolo), e(stato)), ricarica=4)


ALLSHARE = ("<p>Se qui non si vede: Smart Hub, <b>AllShare</b> (o il tasto Source), <b>Freesting</b>, "
            "poi scegli il video dalla cartella.</p>")


def riproduttore(url, spazio, agente):
    """Video alto quanto lo schermo meno `spazio` pixel (i browser del 2011 non hanno le unità vh)."""
    if "AppleWebKit/531.2" in agente:
        # Samsung 2011: il tag <video> esiste ma resta nero; quel browser era fatto per Flash.
        lettore = """<object id="v" type="application/x-shockwave-flash" data="/lettore.swf" width="100%%" height="540">
<param name="movie" value="/lettore.swf"><param name="flashvars" value="file=%s">
<param name="allowfullscreen" value="true"><param name="bgcolor" value="#000000">
<p class="errore">Flash non disponibile su questo browser.</p></object>""" % url
    else:
        lettore = '<video id="v" src="%s" controls autoplay></video>' % url
    return lettore + """
<script>
var v = document.getElementById('v'), h = document.documentElement.clientHeight - %d;
if (h > 200 && document.documentElement.clientWidth > 700) { v.style.height = h + 'px'; v.height = h; }
</script>
<p><a class="tasto" href="%s">Apri il file</a></p>""" % (spazio, url)


def pagina_prova(agente):
    return pagina("Prova TV", """
<p>Schermo: <b id="s">?</b> - Video MP4: <b id="m">?</b><br>Browser: %s<br>
Qui sotto devi vedere barre colorate con un contatore e sentire un fischio.</p>""" % e(agente)
        + riproduttore("/prova.mp4", 290, agente) + """<script>
document.getElementById('s').innerHTML = document.documentElement.clientWidth + ' x ' + document.documentElement.clientHeight;
document.getElementById('m').innerHTML = !v.canPlayType ? 'il browser non ha il lettore video' :
  (v.canPlayType('video/mp4; codecs="avc1.4D401F, mp4a.40.2"') || 'non dichiarato');
</script>""" + ALLSHARE)


# ---------- HTTP ----------

def intervallo(testata, dimensione):
    """Range HTTP -> (inizio, fine) inclusi; None = file intero; ValueError = 416."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", (testata or "").strip())
    if not m or m.group(0) == "bytes=-":
        return None
    a, b = m.groups()
    if not a:
        inizio, fine = max(0, dimensione - int(b)), dimensione - 1
    else:
        inizio, fine = int(a), min(int(b) if b else dimensione - 1, dimensione - 1)
    if inizio > fine:
        raise ValueError
    return inizio, fine


class Richiesta(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 3600  # un video in pausa tiene ferma la connessione a lungo

    def do_GET(self):
        try:
            if not ipaddress.ip_address(self.client_address[0]).is_private:
                return self.testo("Solo rete locale", 403)
            url = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(url.query)
            sezione, _, resto = url.path.lstrip("/").partition("/")
            agente = self.headers.get("User-Agent", "?")
            vid = resto.rsplit(".", 1)[0]
            if self.command == "GET" and url.path in richieste:
                richieste[url.path].set()
            if url.path == "/":
                self.testo(pagina_home())
            elif url.path == "/stato":
                self.testo(html_stato())
            elif url.path == "/youtube":
                testo = q.get("q", [""])[0].strip()[:200]
                link, lista = LINK_YOUTUBE.search(testo), LINK_PLAYLIST.search(testo)
                if lista and lista.group(1).startswith("RD"):
                    lista = None  # "mix" creato al volo da YouTube: conta solo il video
                if link:
                    self.vai("/video/" + link.group(1) + ("?lista=" + lista.group(1) if lista else ""))
                elif lista:
                    self.vai("/playlist/" + lista.group(1))
                else:
                    self.testo(pagina_youtube(testo))
            elif url.path == "/libreria":
                self.testo(pagina_libreria())
            elif sezione == "playlist" and ID_PLAYLIST.fullmatch(resto):
                self.testo(pagina_playlist(resto))
            elif url.path == "/tv":
                self.testo(pagina_tv())
            elif url.path == "/tv/stato":
                self.json(stato_telecomando())
            elif sezione == "diretta" and resto in flussi:
                self.flusso(flussi[resto])
            elif sezione == "schermata" and schermata and resto == schermata["file"].name:
                self.file(schermata["file"], "image/jpeg")
            elif url.path == "/prova":
                self.testo(pagina_prova(agente))
            elif url.path == "/prova.mp4":
                self.file(QUI / "static/prova.mp4", "video/mp4")
            elif url.path == "/stile.css":
                self.file(QUI / "static/stile.css", "text/css; charset=utf-8")
            elif url.path == "/app.js":
                self.file(QUI / "static/app.js", "text/javascript; charset=utf-8")
            elif url.path in ("/font/testo.ttf", "/font/titoli.ttf"):
                self.file(QUI / "static" / url.path[1:], "font/ttf")
            elif url.path == "/lettore.swf":
                self.file(QUI / "static/lettore.swf", "application/x-shockwave-flash")
            elif sezione == "video" and ID_VIDEO.fullmatch(vid):
                self.testo(pagina_video(vid, "riprova" in q, agente) if "qui" in q else
                           pagina_scelta(vid, next(filter(ID_PLAYLIST.fullmatch, q.get("lista", [])), "")))
            elif sezione == "file" and ID_VIDEO.fullmatch(vid):
                self.file(trova(vid) or VIDEO / "assente", "video/mp4")
            elif sezione == "copertina" and ID_VIDEO.fullmatch(vid):
                self.copertina(vid)
            else:
                self.testo(pagina("Non trovata", "<h1>Pagina non trovata</h1>"), 404)
        except (ConnectionError, TimeoutError):
            self.close_connection = True  # la TV ha chiuso o ha saltato avanti nel video

    do_HEAD = do_GET

    def do_POST(self):
        try:
            origine = self.headers.get("Origin")
            if (not ipaddress.ip_address(self.client_address[0]).is_private
                    or origine and urllib.parse.urlsplit(origine).netloc != self.headers.get("Host")):
                self.close_connection = True
                return self.testo("Richiesta rifiutata", 403)  # niente comandi da altri siti
            lunghezza = self.headers.get("Content-Length", "0")
            if not lunghezza.isdecimal() or int(lunghezza) > 1000:
                self.close_connection = True
                return self.testo("Richiesta non valida", 400)
            dati = dict(urllib.parse.parse_qsl(self.rfile.read(int(lunghezza)).decode(errors="replace")))
            azione, vid, lista = dati.get("azione"), dati.get("vid", ""), dati.get("lista", "")
            video_valido = ID_VIDEO.fullmatch(vid)
            if self.path == "/tv" and (azione in SU_TV or azione in SU_TV_VIDEO and video_valido):
                comanda_tv(azione, vid)
            elif self.path == "/tv" and (azione in SU_LISTE or azione in SU_LISTE_VIDEO and video_valido
                                         or azione in SU_PLAYLIST and ID_PLAYLIST.fullmatch(lista)):
                comanda_lista(azione, vid, lista)
            else:
                return self.testo("Richiesta non valida", 400)
            if "xhr" in dati:
                self.json(stato_telecomando())
            else:
                self.vai({"pl_salva": "/playlist/" + lista, "dimentica": "/libreria"}.get(azione, "/tv"))
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def json(self, dati):
        corpo = json.dumps(dati).encode()
        self.testate(200, "application/json", len(corpo), Cache_Control="no-store")
        if self.command != "HEAD":
            self.wfile.write(corpo)

    def vai(self, dove):
        self.testate(303, "text/html; charset=utf-8", 0, Location=dove)

    def flusso(self, t):
        """Il file .ts mentre cresce: niente lunghezza, la connessione si chiude alla fine."""
        if not t.file.exists():
            return self.testo("Non trovato", 404)
        if t.finito:
            return self.file(t.file, "video/mpeg")
        print(self.client_address[0], self.command, self.path, self.headers.get("Range"),
              self.headers.get("User-Agent"), flush=True)
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "video/mpeg")
        self.send_header("Connection", "close")
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org", tv.CARATTERISTICHE["video/mpeg"])
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(t.file, "rb") as f:
            while not t.fermato:
                finito = t.finito  # letto prima di f.read: così l'ultimo pezzo non si perde
                blocco = f.read(65536)
                if blocco:
                    self.wfile.write(blocco)
                elif finito:
                    break
                else:
                    time.sleep(0.2)

    def testate(self, codice, tipo, lunghezza, **altre):
        self.send_response(codice)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(lunghezza))
        for nome, valore in altre.items():
            self.send_header(nome.replace("_", "-"), valore)
        self.end_headers()

    def testo(self, corpo, codice=200):
        dati = corpo.encode()
        self.testate(codice, "text/html; charset=utf-8", len(dati), Cache_Control="no-store")
        if self.command != "HEAD":
            self.wfile.write(dati)

    def copertina(self, vid):
        # Passa dal PC perché la TV non regge l'HTTPS moderno.
        try:
            with urllib.request.urlopen("https://i.ytimg.com/vi/%s/mqdefault.jpg" % vid, timeout=10) as r:
                dati = r.read(2_000_000)
        except OSError:
            return self.testo("", 404)
        self.testate(200, "image/jpeg", len(dati), Cache_Control="max-age=86400")
        if self.command != "HEAD":
            self.wfile.write(dati)

    def file(self, percorso, tipo):
        try:
            f = open(percorso, "rb")
        except FileNotFoundError:
            return self.testo("Non trovato", 404)
        with f:
            totale = os.fstat(f.fileno()).st_size
            try:
                parte = intervallo(self.headers.get("Range"), totale)
            except ValueError:
                return self.testate(416, tipo, 0, Content_Range="bytes */%d" % totale)
            if tipo in tv.CARATTERISTICHE:  # per capire dal registro cosa chiede la TV
                print(self.client_address[0], self.command, self.path, self.headers.get("Range"),
                      self.headers.get("User-Agent"), flush=True)
            inizio, fine = parte or (0, totale - 1)
            altre = {"Accept_Ranges": "bytes"}
            if tipo == "font/ttf":
                altre["Cache_Control"] = "max-age=604800"
            if tipo in tv.CARATTERISTICHE:
                altre.update({"transferMode.dlna.org": "Interactive" if tipo == "image/jpeg" else "Streaming",
                              "contentFeatures.dlna.org": tv.CARATTERISTICHE[tipo]})
            if parte:
                altre["Content_Range"] = "bytes %d-%d/%d" % (inizio, fine, totale)
            self.testate(206 if parte else 200, tipo, fine - inizio + 1, **altre)
            if self.command != "HEAD":
                f.seek(inizio)
                mancano = fine - inizio + 1
                while mancano and (blocco := f.read(min(65536, mancano))):
                    self.wfile.write(blocco)
                    mancano -= len(blocco)

    def log_message(self, *_):
        pass


RUNTIME = None


def main():
    global RUNTIME
    percorso = QUI / "config.json"
    if percorso.exists():
        config.update(json.loads(percorso.read_text()))
    for c in config["collegamenti"]:
        if not c["url"].startswith(("http://", "https://")):
            sys.exit("config.json: l'indirizzo di %r deve iniziare con http:// o https://" % c["nome"])
    VIDEO.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(CACHE / "diretta", ignore_errors=True)  # resti dell'ultima accensione
    carica_libreria()
    RUNTIME = runtime_js()
    print("Motore JavaScript per YouTube:", RUNTIME or "NESSUNO (YouTube potrebbe non funzionare)", flush=True)
    for lavoro in (aggiorna_meteo, precarica, aggiorna_schermata):
        threading.Thread(target=lavoro, daemon=True).start()
    print("Freesting attivo sulla porta", config["porta"], flush=True)
    ThreadingHTTPServer(("0.0.0.0", config["porta"]), Richiesta).serve_forever()


if __name__ == "__main__":
    main()
