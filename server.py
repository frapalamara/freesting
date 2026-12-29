#!/usr/bin/env python3
"""Pannello per la TV: orologio, meteo, stato del PC, pulsanti e YouTube.

Le pagine sono HTML/CSS/JS volutamente vecchio stile: devono funzionare sul
browser di una Samsung Smart TV del 2011-2012 (niente flexbox, fetch, HTTPS).
"""
import glob
import html
import ipaddress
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
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pannello-tv"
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
titoli = {}          # id video -> titolo, dalle ricerche fatte
lavori_lock = threading.Lock()
un_download = threading.Lock()   # con 2 GB di RAM ne basta uno alla volta
ultimo_aggiornamento = 0.0
trasmissione = None  # la Trasmissione in corso verso la TV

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
        ("Memoria", "%d%%" % (100 - 100 * mem["MemAvailable"] // mem["MemTotal"])),
        ("Disco libero", "%d GB" % (disco.free // 10**9)),
        ("CPU", temperatura_cpu()),
        ("Acceso da", "%dh %02dm" % divmod(minuti, 60)),
    )
    return ('<div class="ora">%s</div><div class="data">%s %d %s</div><div class="meteo">%s</div><div class="pc">%s</div>'
            % (time.strftime("%H:%M", t), GIORNI[t.tm_wday], t.tm_mday, MESI[t.tm_mon - 1], e(meteo),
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


def cerca(testo):
    r = subprocess.run(ytdlp("--flat-playlist", "-J", "ytsearch12:" + testo),
                       capture_output=True, text=True, timeout=90)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[-300:] or "ricerca fallita")
    video = [v for v in json.loads(r.stdout)["entries"] if ID_VIDEO.fullmatch(v.get("id") or "")]
    titoli.update((v["id"], v.get("title") or v["id"]) for v in video)
    return video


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

class Trasmissione:
    """Manda un video al lettore della TV mentre sta ancora arrivando da YouTube.

    yt-dlp scarica video e audio, ffmpeg li unisce senza ricodificarli in un file .ts che cresce,
    e la TV lo legge da /diretta/ID.ts. Se il video è già completo usa quello.
    """

    def __init__(self, vid, completo):
        self.vid, self.completo = vid, completo
        self.titolo = titoli.get(vid, "Video")
        self.testo, self.errore, self.tv = "Preparo...", False, None
        self.file = CACHE / "diretta" / (vid + ".ts")
        self.finito = self.fermata = False
        self.processi = []
        self.lucchetto = threading.Lock()

    def avvia_processo(self, comando, **opzioni):
        with self.lucchetto:
            if self.fermata:
                raise InterruptedError
            p = subprocess.Popen(comando, **opzioni)
            self.processi.append(p)
            return p

    def chiudi(self):
        with self.lucchetto:
            self.fermata = True
            for p in self.processi:
                if p.poll() is None:
                    p.kill()

    def leggi_info(self):
        for tentativo in (1, 2):
            p = self.avvia_processo(
                ytdlp("-J", "--no-playlist", "--match-filters", "!is_live & duration <=? %d" % DURATA_MAX,
                      "-f", FORMATO, "https://www.youtube.com/watch?v=" + self.vid),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            uscita, errori = p.communicate()
            if self.fermata:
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

    def prepara_flusso(self):
        info = self.leggi_info()
        self.titolo = info.get("title") or self.titolo
        shutil.rmtree(self.file.parent, ignore_errors=True)
        self.file.parent.mkdir(parents=True)
        dati = self.file.with_suffix(".json")
        dati.write_text(json.dumps(info))
        formati = info.get("requested_formats") or [info]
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

        def aspetta():
            ffmpeg.wait()
            self.finito = True
        threading.Thread(target=aspetta, daemon=True).start()
        self.testo = "Carico i primi secondi..."
        while not self.finito and not (self.file.exists() and self.file.stat().st_size > 3_000_000):
            time.sleep(0.2)
        if self.fermata:
            raise InterruptedError
        if not self.file.exists() or not self.file.stat().st_size:
            raise RuntimeError("Il video non arriva da YouTube")

    def esegui(self):
        try:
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
                self.testo = "Chiedo il video a YouTube..."
                self.prepara_flusso()
                percorso, tipo = "/diretta/%s.ts" % self.vid, "video/mpeg"
            if self.fermata:
                return
            self.testo = "Avvio sulla TV... Se la TV chiede conferma, scegli Consenti."
            url = "http://%s:%d%s" % (tv.indirizzo_locale(self.tv), config["porta"], percorso)
            tv.riproduci(self.tv, url, self.titolo, tipo)
            self.testo = "Inviato alla TV"
        except InterruptedError:
            pass
        except Exception as err:
            print("trasmissione:", repr(err), file=sys.stderr, flush=True)
            self.chiudi()
            self.testo, self.errore = str(err), True

    def descrizione(self):
        if self.testo != "Inviato alla TV":
            return self.testo
        try:
            stato = tv.stato(self.tv)
        except (OSError, tv.ErroreTV):
            return "La TV non risponde"
        return {"PLAYING": "In riproduzione", "PAUSED_PLAYBACK": "In pausa", "TRANSITIONING": "La TV sta caricando...",
                "STOPPED": "Fermo", "NO_MEDIA_PRESENT": "Fermo"}.get(stato, stato)


def trasmetti(vid, completo):
    global trasmissione
    with lavori_lock:
        if trasmissione:
            trasmissione.chiudi()
        trasmissione = Trasmissione(vid, completo)
        threading.Thread(target=trasmissione.esegui, daemon=True).start()


def comanda(azione):
    t = trasmissione
    if not t:
        return
    if azione == "ferma":
        t.chiudi()
        t.testo = "Fermato"
    if t.tv:
        try:
            if azione == "riprendi":
                tv.comando(t.tv, "Play", Speed="1")
            else:
                tv.comando(t.tv, {"ferma": "Stop", "pausa": "Pause"}[azione])
        except (OSError, tv.ErroreTV) as err:
            print("comando TV:", err, file=sys.stderr, flush=True)


# ---------- pagine ----------

def pagina(titolo, corpo, ricarica=0):
    return """<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8"><title>%s</title>%s
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="/stile.css"></head><body><div id="pagina">
%s
</div></body></html>""" % (e(titolo), '<meta http-equiv="refresh" content="%d">' % ricarica if ricarica else "", corpo)


INDIETRO = '<p class="barra"><a class="tasto" href="/">Home</a> <a class="tasto" href="/youtube">YouTube</a></p>'


def pagina_home():
    app = [("YouTube", "/youtube"), ("Telecomando", "/tv"), ("Prova TV", "/prova")]
    app += [(c["nome"], c["url"]) for c in config["collegamenti"]]
    return pagina("Pannello", '<div id="stato">%s</div><div class="app">%s</div>%s' % (
        html_stato(),
        " ".join('<a class="icona" href="%s">%s</a>' % (e(u), e(n)) for n, u in app),
        aggiorna_stato("/stato", 20000)))


def pagina_youtube(testo):
    corpo = """<p class="barra"><a class="tasto" href="/">Home</a></p>
<form action="/youtube" method="get"><label for="q">Cerca su YouTube o incolla un link</label>
<input id="q" name="q" type="text" value="%s"> <input class="tasto" type="submit" value="Cerca"></form>""" % e(testo)
    if testo:
        try:
            video = cerca(testo)
            corpo += '<div class="video">%s</div>' % " ".join(
                '<a class="scheda" href="/video/%s"><img src="/copertina/%s.jpg" alt="" width="240" height="135">'
                '<span class="titolo">%s</span><span class="canale">%s</span></a>' % (
                    v["id"], v["id"], e(v.get("title") or ""),
                    e(" - ".join(filter(None, (v.get("channel"), durata(v.get("duration")))))))
                for v in video) if video else "<p>Nessun risultato.</p>"
        except Exception as err:
            corpo += '<p class="errore">Ricerca non riuscita: %s</p>' % e(str(err))
    return pagina("YouTube", corpo)


def durata(secondi):
    if not secondi:
        return "diretta"
    m, s = divmod(int(secondi), 60)
    return "%d:%02d:%02d" % (m // 60, m % 60, s) if m >= 60 else "%d:%02d" % (m, s)


def pagina_scelta(vid):
    file = trova(vid)
    titolo = file.stem[:-14] if file else titoli.get(vid, "Video")
    return pagina(titolo, INDIETRO + """<p><img src="/copertina/%s.jpg" alt="" width="320" height="180"></p><h1>%s</h1>
<form action="/tv/trasmetti" method="post"><input type="hidden" name="vid" value="%s">
<input class="tasto grande" type="submit" value="Guarda sulla TV"></form>
<p><a class="tasto secondario" href="/video/%s?qui=1">Guarda su questo schermo</a></p>""" % (vid, e(titolo), vid, vid))


def html_tv():
    t = trasmissione
    if not t:
        return "<p>Niente in riproduzione. Scegli un video da YouTube.</p>"
    return '<h1>%s</h1><p class="%s">%s</p>' % (e(t.titolo), "errore" if t.errore else "attesa", e(t.descrizione()))


def pagina_tv():
    tasti = " ".join('<button class="tasto grande" name="azione" value="%s">%s</button>' % c
                     for c in (("pausa", "Pausa"), ("riprendi", "Riprendi"), ("ferma", "Ferma")))
    riprova = """<p>Non parte? Così aspetti il download, ma la TV riceve un file normale:</p>
<form action="/tv/trasmetti" method="post"><input type="hidden" name="vid" value="%s">
<input type="hidden" name="completo" value="1">
<input class="tasto secondario" type="submit" value="Scarica tutto e poi trasmetti"></form>""" % trasmissione.vid if trasmissione else ""
    return pagina("Telecomando", INDIETRO + '<div id="stato">%s</div><form action="/tv/comando" method="post">%s</form>%s%s' % (
        html_tv(), tasti, riprova, aggiorna_stato("/tv/stato", 2500)))


def aggiorna_stato(url, ogni):
    return """<script>
setInterval(function () {
  var x = new XMLHttpRequest();
  x.onreadystatechange = function () {
    if (x.readyState == 4 && x.status == 200) document.getElementById('stato').innerHTML = x.responseText;
  };
  x.open('GET', '%s?' + new Date().getTime(), true);
  x.send(null);
}, %d);
</script>""" % (url, ogni)


def pagina_video(vid, riprova, agente):
    titolo = titoli.get(vid, "Video")
    file = trova(vid)
    if file:
        titolo = file.stem[:-14]
        os.utime(file)  # visto di recente: sarà l'ultimo a essere cancellato
        return pagina(titolo, INDIETRO + riproduttore("/file/%s.mp4" % vid, 110, agente)
                      + "<h1>%s</h1>" % e(titolo) + ALLSHARE)
    with lavori_lock:
        stato = lavori.get(vid)
        if stato is None or (riprova and isinstance(stato, tuple)):
            stato = lavori[vid] = "In coda..."
            threading.Thread(target=lavora, args=(vid,), daemon=True).start()
    if isinstance(stato, tuple):
        return pagina(titolo, INDIETRO + '<h1>%s</h1><p class="errore">%s</p><p><a class="tasto" href="/video/%s?qui=1&amp;riprova=1">Riprova</a></p>'
                      % (e(titolo), e(stato[1]), vid))
    return pagina(titolo, INDIETRO + '<h1>%s</h1><p class="attesa">%s</p><p>Il video parte da solo appena pronto.</p>'
                  % (e(titolo), e(stato)), ricarica=4)


ALLSHARE = ("<p>Se qui non si vede: Smart Hub, <b>AllShare</b> (o il tasto Source), <b>Pannello TV</b>, "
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
    return pagina("Prova TV", INDIETRO + """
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
                self.testo(html_tv())
            elif sezione == "diretta" and trasmissione and vid == trasmissione.vid:
                self.flusso(trasmissione)
            elif url.path == "/prova":
                self.testo(pagina_prova(agente))
            elif url.path == "/prova.mp4":
                self.file(QUI / "static/prova.mp4", "video/mp4")
            elif url.path == "/stile.css":
                self.file(QUI / "static/stile.css", "text/css; charset=utf-8")
            elif url.path == "/lettore.swf":
                self.file(QUI / "static/lettore.swf", "application/x-shockwave-flash")
            elif sezione == "video" and ID_VIDEO.fullmatch(vid):
                self.testo(pagina_video(vid, "riprova" in q, agente) if "qui" in q else pagina_scelta(vid))
            elif sezione == "file" and ID_VIDEO.fullmatch(vid):
                self.file(trova(vid) or VIDEO / "assente", "video/mp4")
            elif sezione == "copertina" and ID_VIDEO.fullmatch(vid):
                self.copertina(vid)
            else:
                self.testo(pagina("Non trovata", INDIETRO + "<h1>Pagina non trovata</h1>"), 404)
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
            if self.path == "/tv/trasmetti" and ID_VIDEO.fullmatch(dati.get("vid", "")):
                trasmetti(dati["vid"], "completo" in dati)
            elif self.path == "/tv/comando" and dati.get("azione") in ("pausa", "riprendi", "ferma"):
                comanda(dati["azione"])
            else:
                return self.testo("Richiesta non valida", 400)
            self.vai("/tv")
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def vai(self, dove):
        self.testate(303, "text/html; charset=utf-8", 0, Location=dove)

    def flusso(self, t):
        """Il file .ts mentre cresce: niente lunghezza, la connessione si chiude alla fine."""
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
            while not t.fermata:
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
            if tipo != "text/css; charset=utf-8":  # per capire dal registro cosa chiede la TV
                print(self.client_address[0], self.command, self.path, self.headers.get("Range"),
                      self.headers.get("User-Agent"), flush=True)
            inizio, fine = parte or (0, totale - 1)
            altre = {"Accept_Ranges": "bytes"}
            if tipo in tv.CARATTERISTICHE:
                altre.update({"transferMode.dlna.org": "Streaming",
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
    RUNTIME = runtime_js()
    print("Motore JavaScript per YouTube:", RUNTIME or "NESSUNO (YouTube potrebbe non funzionare)", flush=True)
    threading.Thread(target=aggiorna_meteo, daemon=True).start()
    print("Pannello attivo sulla porta", config["porta"], flush=True)
    ThreadingHTTPServer(("0.0.0.0", config["porta"]), Richiesta).serve_forever()


if __name__ == "__main__":
    main()
