"""Test ciblé : plusieurs stratégies sur le même actif (Radar + MACD). Fichiers d'état redirigés vers un dossier temporaire
(jamais le vrai journal ni les vraies positions), sans Neon, sans réseau."""
import os
import sys
import tempfile

# Chaîne vide (et non pop) : server.py appelle load_dotenv() qui remettrait sinon la vraie DATABASE_URL du .env.
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402
import storage  # noqa: E402

# Garde-fou : ce test écrit des positions et des lignes de journal, jamais dans la vraie base.
assert storage.BACKEND != "postgres", "BACKEND postgres : test interrompu avant toute écriture"

TMP = tempfile.mkdtemp(prefix="test_strategies_")
storage.BASE_DIR = TMP
storage.JOURNAL_FILE = os.path.join(TMP, "journal_history.json")
storage.POSITIONS_FILE = os.path.join(TMP, "positions_state.json")

client = TestClient(server.app)
MACD = "MACD_RSI_MA200"
CLE_MACD = "US100|" + MACD


def vider_etat():
    server.open_positions.clear()
    server.journal_log.clear()
    server.market_state.clear()
    server.last_alerts.clear()


def radar(status, direction="SELL", **champs):
    base = {"symbol": "US100", "status": status, "direction": direction, "quality": "A", "grade": "★★", "rr": "3.0",
            "entry_price": "27500.00", "sl_price": "27600.00", "tp_price": "27200.00", "current_price": "27490.00",
            "trade_id": "US100-111", "version": "R6.7", "tf": "M5", "pd_zone": "PREMIUM", "pd_pct": 70}
    base.update(champs)
    return base


def macd(status, direction="SELL", **champs):
    base = {"symbol": "US100", "status": status, "direction": direction, "quality": "--", "grade": "--", "rr": "2.2",
            "entry_price": "27591.05", "sl_price": "27690.00", "tp_price": "27120.50", "current_price": "27591.05",
            "trade_id": "MACD-US100-222", "version": "MACD1.2", "tf": "M5", "pd_zone": "--", "pd_pct": 50,
            "sweep_lvl": "0", "sweep_type": "--", "htf_aligned": True, "strategy": MACD,
            "config": "AUTO US100 SHORT Z0:ON SL1.8 TP2.2"}
    base.update(champs)
    return base


def envoyer(payload):
    r = client.post("/webhook", json=payload)
    assert r.status_code == 200, (r.status_code, r.text)
    return r


# 1. Une entrée Radar puis une entrée MACD sur le même actif : deux positions, aucune ne remplace l'autre.
vider_etat()
envoyer(radar("Setup ICT"))
envoyer(macd("MACD RSI MA200"))
assert set(server.open_positions) == {"US100", CLE_MACD}, list(server.open_positions)
assert not any(r.get("status") == "REPLACED" for r in server.journal_log), "le MACD ne doit pas remplacer le Radar"
assert server.open_positions["US100"]["strategy"] == "RADAR"
assert server.open_positions[CLE_MACD]["strategy"] == MACD
assert server.open_positions[CLE_MACD]["config"] == "AUTO US100 SHORT Z0:ON SL1.8 TP2.2"

# 2. La carte du Radar (market_state[US100]) ne bouge pas ; l'état MACD a sa propre clé, sans carte côté site.
assert server.market_state["US100"]["symbol"] == "US100" and server.market_state["US100"]["status"] == "Setup ICT"
assert server.market_state[CLE_MACD]["symbol"] == CLE_MACD
assert CLE_MACD in server.last_alerts and "US100" in server.last_alerts

# 3. Pas de score de confluence ni d'auto-tuner pour le MACD ; le Radar garde son score.
assert server.open_positions["US100"].get("confluence_score") is not None
assert server.open_positions[CLE_MACD].get("confluence_score") is None

# 4. Mise à jour M5 du MACD : seule sa position bouge, aucune ligne de journal.
nb_lignes = len(server.journal_log)
envoyer(macd("PRICE_UPDATE", current_price="27560.00"))
assert server.open_positions[CLE_MACD]["last_price"] == "27560.00"
assert server.open_positions["US100"]["last_price"] == "27490.00"
assert len(server.journal_log) == nb_lignes

# 5. Sortie TP du MACD : ferme seulement le MACD, R = rr, ligne de journal étiquetée « strategy ».
envoyer(macd("TP_HIT", current_price="27119.00"))
assert set(server.open_positions) == {"US100"}, list(server.open_positions)
sortie = server.journal_log[-1]
assert sortie["kind"] == "exit" and sortie["status"] == "TP_HIT" and sortie["strategy"] == MACD
assert sortie["symbol"] == "US100" and abs(sortie["r_multiple"] - 2.2) < 1e-9, sortie["r_multiple"]
assert sortie["config"] == "AUTO US100 SHORT Z0:ON SL1.8 TP2.2"

# 6. Sortie Radar sans champ « strategy » (ancienne alerte) : ferme le Radar, comme avant.
envoyer(radar("SL_HIT", direction="NONE", current_price="27600.00"))
assert not server.open_positions
sortie = server.journal_log[-1]
assert sortie["strategy"] == "RADAR" and sortie["r_multiple"] == -1

# 7. Deux entrées MACD de suite sur le même actif : la seconde remplace la première, et seulement elle.
vider_etat()
envoyer(radar("Setup ICT"))
envoyer(macd("MACD RSI MA200"))
envoyer(macd("MACD RSI MA200", trade_id="MACD-US100-333", entry_price="27400.00", sl_price="27500.00", tp_price="27180.00"))
remplacees = [r for r in server.journal_log if r.get("status") == "REPLACED"]
assert len(remplacees) == 1 and remplacees[0]["strategy"] == MACD and remplacees[0]["trade_id"] == "MACD-US100-222"
assert set(server.open_positions) == {"US100", CLE_MACD}

# 8. Nom de stratégie dangereux nettoyé ; config nettoyée.
assert server._strategie_propre("macd <b>x</b>") == "MACD__B_X__B_"
assert server._strategie_propre("") == "RADAR" and server._strategie_propre(None) == "RADAR"
assert server._config_propre("MANUEL <script> L+S") == "MANUEL script L+S"
assert server._cle_position("GOLD", "RADAR") == "GOLD" and server._cle_position("GOLD", "MACD") == "GOLD|MACD"

# 9. L'amorçage de l'état des cartes (redémarrage) garde la clé comme symbole pour le MACD.
server.market_state.clear()
server._seed_market_state()
assert server.market_state["US100"]["symbol"] == "US100"
assert server.market_state[CLE_MACD]["symbol"] == CLE_MACD

# 10. L'auto-tuner ne compte pas les sorties d'une autre stratégie.
vider_etat()
for i in range(6):
    envoyer(macd("MACD RSI MA200", trade_id=f"MACD-US100-{i}"))
    envoyer(macd("SL_HIT", trade_id=f"MACD-US100-{i}", current_price="27690.00"))
regles = server._compute_autotune_rules()
assert not regles["penalized_map"], regles["penalized_map"]

print("OK : 10 contrôles du suivi multi-stratégies (Radar + MACD sur le même actif)")
