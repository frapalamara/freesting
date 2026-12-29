# Freesting

Un piccolo server per la rete di casa: orologio, meteo, stato del PC, pulsanti e YouTube,
con pagine adatte anche al browser di una Samsung Smart TV del 2011-2012.

## Installazione (Omarchy / Arch)

```bash
git clone https://github.com/frapalamara/freesting.git
cd freesting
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

## Trasmettere alla TV

Dal telefono apri Freesting, cerca un video o incolla un link:

- **Guarda** lo fa partire sulla TV mentre sta ancora arrivando;
- **+ Coda** lo mette in fila: parte da solo quando finisce quello prima.

Il **Telecomando** ha ferma, pausa/riproduci e prossimo video. Se la coda è vuota, "prossimo" prende il primo suggerito.
Se fermi un video a metà con il telecomando vero della TV, la coda aspetta: premi play o prossimo.

- La TV deve essere accesa. La prima volta può chiedere di autorizzare il PC: scegli *Consenti*.
- In tempo reale non si può saltare avanti nel video; con "Scarica prima tutto il video" sì.
- Il primo video in coda viene preparato in anticipo: quando accanto c'è scritto "Pronto" parte quasi subito.
- Il video successivo viene mandato un attimo prima che finisca quello in corso, così la TV non ripassa dai canali.
- Un video in coda non disponibile viene saltato.

### Playlist, preferiti e riproduzione continua

- **Playlist:** incolla il link in Cerca (dev'essere pubblica o "non in elenco"), poi *Guarda tutta*, *+ Coda tutta* o *Salva in libreria*. Al massimo 200 video.
- **Preferiti:** il segnalibro su ogni video. Li ritrovi in **Libreria**, con le playlist salvate e i video visti di recente.
- **Riproduzione continua:** a coda vuota parte il primo dei prossimi video. Si accende e si spegne dal telecomando.
- **Coda:** *Prima* porta un video in cima.

Tutto questo, coda compresa, resta anche dopo un riavvio, in `~/.local/share/freesting/libreria.json`.

### La schermata d'attesa

Quando la coda finisce, o premi ferma, sulla TV compare l'indirizzo di Freesting con un codice QR, la data e il meteo.
Premi ferma di nuovo per toglierla. Per metterla quando vuoi: Home → **Mostra l'indirizzo sulla TV**.
Non compare da sola se stai guardando altro.

## Pulsanti e città

Modifica `config.json`, poi `systemctl --user restart freesting`:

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
I video visti con "Guarda su questo schermo" si scaricano prima per intero: ne restano al massimo 5 GB in `~/.cache/freesting`;
i più vecchi si cancellano da soli. Niente dirette né video oltre le 3 ore.

yt-dlp non è uno strumento ufficiale: i termini di YouTube non consentono di scaricare i video
senza autorizzazione, e ogni tanto smette di funzionare. In quel caso il server prova ad aggiornarlo da solo.

## Guardare i video

- Nel browser: le Samsung del 2011 usano un piccolo lettore Flash (`static/lettore.swf`, sorgente in `flash/`), tutti gli altri il lettore normale.
- Con il lettore della TV: Smart Hub → AllShare → **Freesting**. Ci trovi i video già scaricati, con il titolo.

## Se qualcosa non va

| Problema | Cosa fare |
|---|---|
| La pagina non si apre dalla TV | Provala dal telefono. `systemctl --user status freesting` e `sudo ufw status` |
| Errore con un video | `journalctl --user -u freesting -n 50` |
| Aggiornare yt-dlp a mano | `.venv/bin/pip install -U "yt-dlp[default]"` |
| Aggiornare il pannello | `git pull && ./installa.sh` |

Non c'è password: chi è sulla tua rete può usarlo. Non aprire la porta sul router verso Internet.

## Disinstallare

```bash
systemctl --user disable --now freesting freesting-dlna
rm ~/.config/systemd/user/freesting*.service
rm -r ~/.cache/freesting ~/.local/share/freesting
sudo rm -f /etc/systemd/logind.conf.d/{freesting,pannello-tv}.conf
sudo ufw status numbered   # poi: sudo ufw delete NUMERO
```

## Licenze

Il carattere [Bricolage Grotesque](https://github.com/ateliertriay/bricolage) è distribuito con licenza OFL (`static/font/LICENZA-OFL.txt`).
