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
coda = []            # id dei prossimi video; shortcut: solo in memoria, si svuota al riavvio
cronologia = []      # id già trasmessi: non vanno suggeriti di nuovo
lavori_lock = threading.RLock()  # protegge lavori, trasmissione, coda e cronologia
un_download = threading.Lock()   # con 2 GB di RAM ne basta uno alla volta
ultimo_aggiornamento = 0.0
trasmissione = None  # la Trasmissione in corso verso la TV
precaricato = None   # il Flusso del primo video in coda, preparato in anticipo
schermata = None     # {"tv", "testi", "file"} se sulla TV c'è la schermata d'attesa
avviso = ""          # esito dell'ultima richiesta di schermata, per il telecomando
tv_lock = threading.Lock()  # un comando "riproduci" alla volta: la schermata non deve coprire un video

e = html.escape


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


def elenca(indirizzo):
    """Fino a 16 video di una ricerca o di una playlist."""
    r = subprocess.run(ytdlp("--flat-playlist", "--playlist-items", "1:16", "-J", indirizzo),
                       capture_output=True, text=True, timeout=90)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[-300:] or "YouTube non risponde")
    video = [v for v in json.loads(r.stdout).get("entries") or [] if ID_VIDEO.fullmatch(v.get("id") or "")]
    for v in video:
        schede[v["id"]] = {c: v.get(c) for c in ("title", "channel", "duration")}
    return [v["id"] for v in video]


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
        self.fermata = False

    def chiudi(self):
        self.fermata = True
        if self.flusso:
            self.flusso.chiudi()

    def aspetta_flusso(self):
        global precaricato
        with lavori_lock:
            if self.fermata:
                raise InterruptedError
            if precaricato and precaricato.vid == self.vid and not precaricato.errore:
                self.flusso, precaricato = precaricato, None
            else:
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
        """Segue la riproduzione e, quando il video finisce, passa al prossimo in coda."""
        partito, visto, fermo, assente, la_tv_dice = False, 0.0, 0, 0, False
        ultimo = time.monotonic()
        while not self.fermata and assente < 60:
            time.sleep(2)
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
            la_tv_dice = la_tv_dice or posizione > 0
            if posizione or not la_tv_dice:  # certe TV non riportano la posizione: conto io
                self.posizione = posizione or int(visto)
            self.stato_tv = stato
            if partito and stato in ("STOPPED", "NO_MEDIA_PRESENT"):
                fermo += 1
                if fermo == 2:  # due letture di fila: non è un'incertezza della TV
                    break
        if self.fermata:
            return
        self.stato_tv = "FINITO"
        # fermato dalla TV a metà video: la coda aspetta
        if assente < 60 and (not self.durata or self.posizione >= self.durata - 20):
            if not prossimo(self):
                mostra_schermata(self.tv)

    def esegui(self):
        try:
            self.titolo = titolo_di(self.vid)
            self.testo = "Cerco la TV..."
            self.tv = tv.trova_tv()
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
                percorso, tipo = "/diretta/%s.ts" % self.vid, "video/mpeg"
            self.testo = "Avvio sulla TV... Se la TV chiede conferma, scegli Consenti."
            url = "http://%s:%d%s" % (tv.indirizzo_locale(self.tv), config["porta"], percorso)
            with tv_lock:
                if self.fermata:
                    return
                tv.riproduci(self.tv, url, self.titolo, tipo)
            self.testo = ""
            threading.Thread(target=cerca_simili, args=(self.vid, self.titolo), daemon=True).start()
            self.sorveglia()
        except InterruptedError:
            pass
        except Exception as err:
            print("trasmissione:", repr(err), file=sys.stderr, flush=True)
            self.chiudi()
            self.testo, self.errore = str(err), True

    def descrizione(self):
        return self.testo or {
            "": "Inviato alla TV", "PLAYING": "In riproduzione", "PAUSED_PLAYBACK": "In pausa",
            "TRANSITIONING": "La TV sta caricando...", "STOPPED": "Fermo", "NO_MEDIA_PRESENT": "Fermo",
            "FINITO": "Finito", "ASSENTE": "La TV non risponde"}.get(self.stato_tv, self.stato_tv)


def precarica():
    """Tiene pronto il primo video in coda, senza rubare risorse a quello che sta partendo."""
    global precaricato
    falliti = set()  # se non va, si riprova solo quando tocca a lui
    while True:
        time.sleep(1)
        with lavori_lock:
            t, vid = trasmissione, coda[0] if coda else None
            if precaricato and precaricato.vid != vid:
                precaricato.chiudi()
                precaricato = None
            if precaricato and precaricato.errore:
                falliti.add(vid)
                precaricato.chiudi()
                precaricato = None
            occupato = t and t.attiva() and (
                t.testo or simili.get(t.vid) is None or t.flusso and not t.flusso.finito)
            if vid and not precaricato and not occupato and vid not in falliti and not trova(vid):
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


def mostra_schermata(indirizzo_tv=None):
    """Mette sulla TV l'indirizzo per collegarsi. Non copre mai un video in corso."""
    global schermata, avviso
    try:
        indirizzo_tv = indirizzo_tv or tv.trova_tv()
        ip = tv.indirizzo_locale(indirizzo_tv)
        with tv_lock:
            if trasmissione and trasmissione.attiva():
                return
            testi = testi_schermata(ip)
            file = disegna_schermata(testi)
            schermata = {"tv": indirizzo_tv, "testi": testi, "file": file}
            tv.riproduci(indirizzo_tv, "http://%s/schermata/%s" % (testi["indirizzo"], file.name), "Freesting", "image/jpeg")
            avviso = ""
    except Exception as err:
        print("schermata:", repr(err), file=sys.stderr, flush=True)
        schermata, avviso = None, "Schermata non mostrata: %s" % err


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
    global trasmissione, schermata, avviso
    with lavori_lock:
        schermata, avviso = None, ""
        if trasmissione:
            trasmissione.chiudi()
        if vid in coda:
            coda.remove(vid)
        cronologia.append(vid)
        trasmissione = Trasmissione(vid, completo)
        threading.Thread(target=trasmissione.esegui, daemon=True).start()


def suggeriti():
    ultimo = trasmissione.vid if trasmissione else None
    return [v for v in simili.get(ultimo) or [] if v not in coda and v not in cronologia]


def prossimo(finito=None):
    """Passa al prossimo in coda e dice se c'era. Se lo chiede una persona e la coda è vuota, al primo suggerito."""
    with lavori_lock:
        if finito and trasmissione is not finito:
            return True
        scelta = coda[:1] or (suggeriti()[:1] if not finito else [])
        if scelta:
            trasmetti(scelta[0])
        return bool(scelta)


def comanda(azione, vid):
    global schermata
    t = trasmissione
    if azione in ("ora", "completo"):
        trasmetti(vid, azione == "completo")
    elif azione == "coda":
        with lavori_lock:
            if vid not in coda and len(coda) < 100:
                coda.append(vid)
        titolo_di(vid)
    elif azione == "schermata":
        if not (t and t.attiva()):
            threading.Thread(target=mostra_schermata, daemon=True).start()
    elif azione == "ferma" and schermata and not (t and t.attiva()):
        vecchia, schermata = schermata, None  # secondo "ferma": via anche la schermata
        try:
            tv.comando(vecchia["tv"], "Stop")
        except (OSError, tv.ErroreTV) as err:
            print("comando TV:", err, file=sys.stderr, flush=True)
    elif azione == "togli":
        with lavori_lock:
            if vid in coda:
                coda.remove(vid)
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
            try:
                if azione == "riprendi":
                    tv.comando(t.tv, "Play", Speed="1")
                    t.stato_tv = "PLAYING"
                elif azione == "pausa":
                    tv.comando(t.tv, "Pause")
                    t.stato_tv = "PAUSED_PLAYBACK"
                else:
                    threading.Thread(target=mostra_schermata, args=(t.tv,), daemon=True).start()
            except (OSError, tv.ErroreTV) as err:
                print("comando TV:", err, file=sys.stderr, flush=True)


# ---------- pagine ----------

def pagina(titolo, corpo, ricarica=0, qui=""):
    voci = (("Cerca", "/youtube"), ("Telecomando", "/tv"))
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
    return """<form class="cerca" action="/youtube" method="get"><label for="q">Cerca su YouTube o incolla un link</label>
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


def html_schede(ids):
    pezzi = []
    for vid in ids:
        v = schede.get(vid) or {}
        in_coda = vid in coda
        pezzi.append("""<div class="scheda"><a class="foto" href="/video/%s"><img src="/copertina/%s.jpg" alt="">%s</a>
<a class="nome" href="/video/%s">%s</a><span class="canale">%s</span>
<form action="/tv" method="post"><input type="hidden" name="vid" value="%s">
<button class="tasto giallo" name="azione" value="ora">Guarda</button>
<button class="tasto %s" name="azione" value="coda">%s</button></form></div>""" % (
            vid, vid, '<span class="durata">%s</span>' % durata(v["duration"]) if v.get("duration") else "",
            vid, e(v.get("title") or "Video"), e(v.get("channel") or ""), vid,
            "fatto" if in_coda else "verde subito", "In coda" if in_coda else "+ Coda"))
    return " ".join(pezzi)


def pagina_youtube(testo):
    corpo = modulo_cerca(testo)
    if testo:
        try:
            corpo += html_schede(elenca("ytsearch16:" + testo)) or "<p>Nessun video trovato. Prova con altre parole.</p>"
        except Exception as err:
            corpo += '<p class="errore">Ricerca non riuscita: %s</p>' % e(str(err))
    return pagina(testo or "Cerca", corpo, qui="/youtube")


def pagina_scelta(vid):
    titolo = titolo_di(vid)
    return pagina(titolo, """<p><img src="/copertina/%s.jpg" alt="" width="320" height="180"></p><h1>%s</h1>
%s%s<p><a class="tasto" href="/video/%s?qui=1">Guarda su questo schermo</a></p>""" % (
        vid, e(titolo), tasto(vid, "ora", "Guarda sulla TV", "tasto giallo"),
        tasto(vid, "coda", "+ Coda", "tasto verde subito"), vid))


def preparazione(vid):
    p = precaricato
    if trova(vid) or p and p.vid == vid and p.pronto.is_set() and not p.errore:
        return "Pronto"
    return "In preparazione..." if p and p.vid == vid else ""


def stato_telecomando():
    """Tutto ciò che il telecomando mostra; i testi sono già HTML sicuro."""
    t = trasmissione
    with lavori_lock:
        in_coda, consigli = list(coda), suggeriti()[:9]
    dopo = (in_coda or consigli)[:1]
    if in_coda:
        html_coda = "".join('<div class="riga"><img src="/copertina/%s.jpg" alt=""><span class="nome">%s</span><span class="canale">%s</span>%s</div>' % (
            v, e((schede.get(v) or {}).get("title") or "Video"), preparazione(v),
            tasto(v, "togli", "Togli", "tasto rosso subito")) for v in in_coda)
    else:
        html_coda = '<p>La coda è vuota. Premi "+ Coda" su un video e partirà alla fine di questo.</p>'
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
<form id="piano-b" class="piano-b" action="/tv" method="post"%s>Non parte?
<button class="link subito" name="azione" value="completo">Scarica prima tutto il video</button></form>
</div>
<div class="accanto"><h2>In coda</h2><div id="coda">%s</div><h2>Prossimi video</h2><div id="simili">%s</div></div>
<div class="fine"></div>""" % (
        " guasto" if s["errore"] else "", s["titolo"], s["stato"], s["percento"], s["tempo"],
        "pausa" if s["suona"] else "riprendi", nome, "pausa" if s["suona"] else "play", nome,
        s["dopo"], "" if s["vid"] else ' style="display: none"', s["coda"], s["simili"]), qui="/tv")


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
            if url.path == "/":
                self.testo(pagina_home())
            elif url.path == "/stato":
                self.testo(html_stato())
            elif url.path == "/youtube":
                testo = q.get("q", [""])[0].strip()[:200]
                link = LINK_YOUTUBE.search(testo)
                if link:
                    self.vai("/video/" + link.group(1))
                else:
                    self.testo(pagina_youtube(testo))
            elif url.path == "/tv":
                self.testo(pagina_tv())
            elif url.path == "/tv/stato":
                self.json(stato_telecomando())
            elif sezione == "diretta" and trasmissione and vid == trasmissione.vid:
                self.flusso(trasmissione)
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
                self.testo(pagina_video(vid, "riprova" in q, agente) if "qui" in q else pagina_scelta(vid))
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
            azione, vid = dati.get("azione"), dati.get("vid", "")
            if azione == "completo" and not vid and trasmissione:
                vid = trasmissione.vid
            if self.path != "/tv" or not (
                    azione in ("pausa", "riprendi", "ferma", "salta", "schermata")
                    or azione in ("ora", "completo", "coda", "togli") and ID_VIDEO.fullmatch(vid)):
                return self.testo("Richiesta non valida", 400)
            comanda(azione, vid)
            if "xhr" in dati:
                self.json(stato_telecomando())
            else:
                self.vai("/tv")
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def json(self, dati):
        corpo = json.dumps(dati).encode()
        self.testate(200, "application/json", len(corpo), Cache_Control="no-store")
        if self.command != "HEAD":
            self.wfile.write(corpo)

    def vai(self, dove):
        self.testate(303, "text/html; charset=utf-8", 0, Location=dove)

    def flusso(self, trasmissione):
        """Il file .ts mentre cresce: niente lunghezza, la connessione si chiude alla fine."""
        t = trasmissione.flusso
        if not t or not t.file.exists():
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
    RUNTIME = runtime_js()
    print("Motore JavaScript per YouTube:", RUNTIME or "NESSUNO (YouTube potrebbe non funzionare)", flush=True)
    for lavoro in (aggiorna_meteo, precarica, aggiorna_schermata):
        threading.Thread(target=lavoro, daemon=True).start()
    print("Freesting attivo sulla porta", config["porta"], flush=True)
    ThreadingHTTPServer(("0.0.0.0", config["porta"]), Richiesta).serve_forever()


if __name__ == "__main__":
    main()
