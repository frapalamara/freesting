"""Ciò che deve sopravvivere a un riavvio: coda, cronologia, preferiti, playlist salvate."""
import json
import os
from pathlib import Path

FILE = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "freesting" / "libreria.json"


def carica():
    try:
        dati = json.loads(FILE.read_text())
        return dati if isinstance(dati, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        print("libreria illeggibile, la metto da parte:", err, flush=True)
        try:
            FILE.replace(FILE.with_suffix(".rotto"))
        except OSError:
            pass
        return {}


def salva(dati):
    """Scrive a parte e poi sostituisce: se manca la corrente resta la versione di prima."""
    FILE.parent.mkdir(parents=True, exist_ok=True)
    nuovo = FILE.with_suffix(".nuovo")
    nuovo.write_text(json.dumps(dati, ensure_ascii=False))
    nuovo.replace(FILE)
