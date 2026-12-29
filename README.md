# Pannello TV

Un piccolo server per la rete di casa: orologio, meteo, stato del PC, pulsanti e YouTube,
con pagine adatte anche al browser di una Samsung Smart TV del 2011-2012.

## Installazione (Omarchy / Arch)

```bash
git clone https://github.com/TUO-UTENTE/pannello-tv.git
cd pannello-tv
./installa.sh
```

Lo script installa i pacchetti, avvia il server a ogni accensione, apre la porta nel firewall
solo per la tua rete e alla fine scrive l'indirizzo da aprire, per esempio `http://192.168.1.50:8080`.
Non spostare la cartella dopo l'installazione (o rilancia `./installa.sh`).

Sulla TV: Smart Hub → Web Browser → scrivi l'indirizzo **con `http://`**, poi salvalo nei preferiti.
Apri per prima cosa **Prova TV**: dice se la TV riesce a riprodurre i video.

Consigli:
- nel router assegna al PC un indirizzo IP fisso, così il preferito resta valido;
- se il disco è cifrato, dopo un riavvio va inserita la password sul PC prima che il server parta;
- se il PC va in sospensione da solo, il pannello non risponde: disattiva la sospensione.

## Trasmettere alla TV (come un Chromecast)

Dal telefono apri il pannello → **YouTube** → cerca, o incolla un link → **Guarda sulla TV**.
Il video parte mentre sta ancora arrivando. Dal **Telecomando** metti in pausa o fermi.

- La TV deve essere accesa. La prima volta può chiedere di autorizzare il PC: scegli *Consenti*.
- Durante la trasmissione in tempo reale non si può saltare avanti; con "Scarica tutto e poi trasmetti" sì.

## Pulsanti e città

Modifica `config.json`, poi `systemctl --user restart pannello-tv`:

```json
{
  "porta": 8080,
  "citta": "Milano",
  "collegamenti": [
    {"nome": "Router", "url": "http://192.168.1.1/"}
  ]
}
```

La TV è vecchia: molti siti `https://` moderni non si apriranno. Se cambi la porta, rilancia `./installa.sh`.

## Come funziona YouTube

La TV non riesce più ad aprire youtube.com, quindi il PC scarica il video con
[yt-dlp](https://github.com/yt-dlp/yt-dlp) in H.264 (massimo 720p) e lo passa alla TV, senza convertirlo.
I video visti con "Guarda su questo schermo" si scaricano prima per intero: ne restano al massimo 5 GB in `~/.cache/pannello-tv`;
i più vecchi si cancellano da soli. Niente dirette né video oltre le 3 ore.

yt-dlp non è uno strumento ufficiale: i termini di YouTube non consentono di scaricare i video
senza autorizzazione, e ogni tanto smette di funzionare. In quel caso il server prova ad aggiornarlo da solo.

## Guardare i video

- Nel browser: le Samsung del 2011 usano un piccolo lettore Flash (`static/lettore.swf`, sorgente in `flash/`), tutti gli altri il lettore normale.
- Con il lettore della TV: Smart Hub → AllShare → **Pannello TV**. Ci trovi i video già scaricati, con il titolo.

## Se qualcosa non va

| Problema | Cosa fare |
|---|---|
| La pagina non si apre dalla TV | Provala dal telefono. `systemctl --user status pannello-tv` e `sudo ufw status` |
| Errore con un video | `journalctl --user -u pannello-tv -n 50` |
| Aggiornare yt-dlp a mano | `.venv/bin/pip install -U "yt-dlp[default]"` |
| Aggiornare il pannello | `git pull && ./installa.sh` |

Non c'è password: chi è sulla tua rete può usarlo. Non aprire la porta sul router verso Internet.

## Disinstallare

```bash
systemctl --user disable --now pannello-tv pannello-tv-dlna
rm ~/.config/systemd/user/pannello-tv*.service
rm -r ~/.cache/pannello-tv
sudo rm -f /etc/systemd/logind.conf.d/pannello-tv.conf
sudo ufw status numbered   # poi: sudo ufw delete NUMERO
```
