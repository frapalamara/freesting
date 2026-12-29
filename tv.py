"""Comanda il lettore di rete della TV (DLNA/AllShare): trovala, mandale un video, pausa, stop."""
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html import escape

PORTA_RICERCA = 8201  # fissa: il firewall deve lasciar entrare la risposta della TV
SERVIZIO = "urn:schemas-upnp-org:service:AVTransport:1"
RENDERER = "urn:schemas-upnp-org:device:MediaRenderer:1"
FLAG = "DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
# TS = flusso in tempo reale, senza salti; MP4 = file completo, si può andare avanti e indietro
CARATTERISTICHE = {"video/mpeg": "DLNA.ORG_OP=00;" + FLAG, "video/mp4": "DLNA.ORG_OP=01;" + FLAG,
                   "image/jpeg": "DLNA.ORG_PN=JPEG_LRG;DLNA.ORG_OP=01;DLNA.ORG_CI=0;"
                                 "DLNA.ORG_FLAGS=00D00000000000000000000000000000"}


class ErroreTV(Exception):
    pass


def descrizioni(attesa=4):
    """Indirizzi delle schede dei lettori che rispondono sulla rete."""
    trovati = []
    richiesta = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
                 'MAN: "ssdp:discover"\r\nMX: 2\r\nST: %s\r\n\r\n' % RENDERER).encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.bind(("", PORTA_RICERCA))
        s.settimeout(0.5)
        fine = time.monotonic() + attesa
        for _ in range(2):  # UDP: un pacchetto può perdersi
            s.sendto(richiesta, ("239.255.255.250", 1900))
        while time.monotonic() < fine:
            try:
                dati, (ip, _) = s.recvfrom(4096)
            except TimeoutError:
                continue
            for riga in dati.decode(errors="replace").splitlines():
                nome, _, valore = riga.partition(":")
                url = valore.strip()
                if (nome.strip().lower() == "location" and url not in trovati
                        and url.startswith("http://") and urllib.parse.urlsplit(url).hostname == ip):
                    trovati.append(url)
                    fine = min(fine, time.monotonic() + 1)  # un secondo per eventuali altri lettori
    return trovati


def leggi_scheda(url):
    """(nome, indirizzo dei comandi) oppure None se non è un lettore comandabile."""
    with urllib.request.urlopen(url, timeout=5) as r:
        radice = ET.fromstring(r.read(200_000))
    testo = lambda nodo, nome: next((n.text or "" for n in nodo.iter() if n.tag.endswith("}" + nome)), "").strip()
    for servizio in radice.iter():
        if servizio.tag.endswith("}service") and ":AVTransport:" in testo(servizio, "serviceType"):
            comandi = urllib.parse.urljoin(url, testo(servizio, "controlURL"))
            if urllib.parse.urlsplit(comandi).hostname == urllib.parse.urlsplit(url).hostname:
                return "%s %s" % (testo(radice, "manufacturer"), testo(radice, "friendlyName")), comandi
    return None


def trova_tv():
    """Indirizzo dei comandi della TV; se ci sono più lettori preferisce la Samsung."""
    schede = []
    for url in descrizioni():
        try:
            scheda = leggi_scheda(url)
            if scheda:
                schede.append(scheda)
        except (OSError, ET.ParseError):
            pass
    if not schede:
        raise ErroreTV("TV non trovata: deve essere accesa e collegata alla stessa rete")
    schede.sort(key=lambda s: "samsung" not in s[0].lower())
    print("TV trovata:", *schede[0], flush=True)
    return schede[0][1]


def comando(tv, azione, attesa=10, **argomenti):
    corpo = ('<?xml version="1.0" encoding="utf-8"?>'
             '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
             's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
             '<u:%s xmlns:u="%s"><InstanceID>0</InstanceID>%s</u:%s></s:Body></s:Envelope>'
             % (azione, SERVIZIO, "".join("<%s>%s</%s>" % (n, escape(v), n) for n, v in argomenti.items()), azione))
    richiesta = urllib.request.Request(tv, corpo.encode(), {
        "Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": '"%s#%s"' % (SERVIZIO, azione)})
    try:
        with urllib.request.urlopen(richiesta, timeout=attesa) as r:
            risposta = ET.fromstring(r.read(200_000))
    except urllib.error.HTTPError as err:
        print("TV:", azione, err.code, err.read(2000).decode(errors="replace"), flush=True)
        raise ErroreTV("La TV ha rifiutato il comando %s" % azione) from err
    except ET.ParseError as err:
        raise ErroreTV("Risposta della TV non comprensibile") from err
    return {n.tag: n.text or "" for n in risposta.iter() if not len(n)}


def indirizzo_locale(tv):
    """L'IP di questo PC visto dalla TV."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((urllib.parse.urlsplit(tv).hostname, 9))
        return s.getsockname()[0]


def riproduci(tv, url, titolo, tipo, ferma_prima):
    scheda = ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
              'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
              '<item id="1" parentID="0" restricted="1"><dc:title>%s</dc:title>'
              '<upnp:class>object.item.%s</upnp:class><res protocolInfo="http-get:*:%s:%s">%s</res></item></DIDL-Lite>'
              % (escape(titolo), "imageItem.photo" if tipo == "image/jpeg" else "videoItem", tipo, CARATTERISTICHE[tipo], escape(url)))
    if ferma_prima:  # fa tornare la TV al canale: da evitare quando si sostituisce un nostro video
        try:
            comando(tv, "Stop")
        except ErroreTV:
            pass  # era già ferma
    # attesa lunga: la prima volta la TV può chiedere di autorizzare il PC
    comando(tv, "SetAVTransportURI", 60, CurrentURI=url, CurrentURIMetaData=scheda)
    comando(tv, "Play", 30, Speed="1")


def stato(tv, attesa=10):
    return comando(tv, "GetTransportInfo", attesa).get("CurrentTransportState", "")


def posizione(tv):
    """Secondi trascorsi; 0 se la TV non lo dice."""
    try:
        ore, minuti, secondi = comando(tv, "GetPositionInfo").get("RelTime", "").split(":")
        return int(ore) * 3600 + int(minuti) * 60 + int(float(secondi))
    except ValueError:
        return 0
