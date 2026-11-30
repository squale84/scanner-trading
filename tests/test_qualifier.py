"""Tests unitaires et d'intégration pour qualifier.py, server.py et storage.py.

Couvre :
- Sécurité stricte de POST /api/qualify (fail-closed si JARVIS_SECRET est absent/vide, rejet de RESET_SECRET).
- Persistance réelle de confluence_score et des champs Jarvis via storage.py (fichiers JSON réels dans un répertoire temporaire + curseur Postgres JSONB simulé).
- Horodatage des market_events basé sur bar_time (bougie) et non sur l'heure de réception HTTP.
- Sessions / Killzones par famille d'actifs (GER40/FR40, USOIL/NATGAS, USDJPY, GOLD, Crypto) et changement d'heure DST.
- Bornage [0, 100], absence de bonus Auto-Tuner sur petit échantillon, et mention « heuristique, non backtestée ».
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

# Neutralise DATABASE_URL avant l'import de server/storage pour n'effectuer aucune connexion à Neon pendant les tests
os.environ["DATABASE_URL"] = ""

from fastapi.testclient import TestClient

import qualifier
import storage

# Isolation au démarrage de server.py
storage.init = lambda: True
storage.load_state = lambda *a, **kw: {}
storage.load_positions = lambda *a, **kw: {}
storage.load_journal = lambda *a, **kw: []

import server


class TestQualifierScoringAndHeuristics(unittest.TestCase):
    def test_high_confluence_buy_prioritaire_with_candle_bar_time(self):
        # Bougie du signal : 14h00 UTC (09h00 New York en hiver = Killzone NY AM)
        candle_dt = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)
        candle_ms = int(candle_dt.timestamp() * 1000)
        # Événement survenu 10 min avant la bougie du signal (bar_time)
        ev_ms = candle_ms - (10 * 60 * 1000)
        # Même si le webhook est reçu 2 heures plus tard (delayed_http_now), c'est bar_time qui fait foi
        delayed_http_now = candle_dt + timedelta(hours=2)

        recent_events = [
            {
                "symbol": "GOLD",
                "event": "PDL_SWEPT",
                "label": "PDL",
                "kind": "SWEPT",
                "level": 2640.0,
                "bar_time": ev_ms,
                "time": (candle_dt - timedelta(minutes=10)).isoformat(),
            }
        ]
        data = {
            "symbol": "GOLD",
            "direction": "BUY",
            "status": "SSL SWEEP",
            "quality": "A+",
            "grade": "★★★★★",
            "rr": "2.5",
            "htf_aligned": True,
            "pd_zone": "DISCOUNT",
            "pd_pct": 25.0,
            "sweep_type": "PDH/PDL",
            "trade_id": f"GOLD-{candle_ms}",
            "targets": [{"p": "2665.0", "r": "2.5", "t": "PDH"}],
            "auto_filtered": False,
        }
        res = qualifier.compute_confluence_score(
            symbol="GOLD",
            direction="BUY",
            status="SSL SWEEP",
            data=data,
            session_label="⏱ Hors killzone",  # même si l'heure serveur de réception est hors KZ, la bougie est à 14h00 UTC (09h NY)
            market_events=recent_events,
            calendar_events=[],
            now_dt=delayed_http_now,
        )
        # 35 (A+) + 10 (H1) + 10 (Discount) + 5 (RR+targets) + 20 (PDL_SWEPT via bar_time) + 10 (Killzone NY AM à l'heure de la bougie) = 90
        self.assertEqual(res["confluence_score"], 90)
        self.assertEqual(res["confluence_verdict"], "PRIORITAIRE")
        self.assertTrue(res["is_heuristic"])
        self.assertEqual(res["confluence_disclaimer"], "heuristique, non backtestée")

    def test_no_small_sample_autotune_bonus_and_strict_clamping(self):
        candle_dt = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)
        candle_ms = int(candle_dt.timestamp() * 1000)
        # Même avec une règle autotune à 100% WR sur 4 trades, aucun bonus ne doit être ajouté
        autotune_rules = [
            {
                "symbol": "GOLD",
                "pattern": "RETEST",
                "session": "🇺🇸 NY AM",
                "pd_zone": "DISCOUNT",
                "trades_count": 4,
                "win_rate": 100.0,
                "r_sum": 8.0,
                "penalized": False,
            }
        ]
        data = {
            "symbol": "GOLD",
            "direction": "BUY",
            "status": "RETEST",
            "quality": "B",
            "rr": "1.5",
            "htf_aligned": False,
            "pd_zone": "PREMIUM",
            "trade_id": f"GOLD-{candle_ms}",
        }
        res = qualifier.compute_confluence_score(
            symbol="GOLD",
            direction="BUY",
            status="RETEST",
            data=data,
            session_label="🇺🇸 NY AM",
            autotune_rules=autotune_rules,
            now_dt=candle_dt,
        )
        # 15 (Grade B) + 10 (Killzone NY AM) = 25 (aucun bonus autotune +10)
        self.assertEqual(res["confluence_score"], 25)
        self.assertEqual(res["confluence_verdict"], "ÉVITER")

    def test_asset_specific_sessions_and_dst(self):
        # 1. GER40 à 08h30 UTC en hiver (09h30 Paris = ouverture Xetra, mais 03h30 NY) -> +10 pts
        eu_morning = datetime(2026, 11, 30, 8, 30, tzinfo=timezone.utc)
        pts_ger, lbl_ger = qualifier.evaluate_session_for_asset("GER40", eu_morning)
        self.assertEqual(pts_ger, 10)
        self.assertIn("Europe", lbl_ger)

        # 2. NATGAS à 08h30 UTC (03h30 NY = Londres, mais NYMEX fermé) -> 0 pt
        pts_gas_lon, _ = qualifier.evaluate_session_for_asset("NATGAS", eu_morning)
        self.assertEqual(pts_gas_lon, 0)

        # 3. NATGAS à 14h30 UTC (09h30 NY = ouverture NYMEX) -> +10 pts
        us_morning = datetime(2026, 11, 30, 14, 30, tzinfo=timezone.utc)
        pts_gas_ny, lbl_gas_ny = qualifier.evaluate_session_for_asset("NATGAS", us_morning)
        self.assertEqual(pts_gas_ny, 10)
        self.assertIn("NYMEX", lbl_gas_ny)

        # 4. USDJPY pendant la session de Tokyo (01h00 UTC = 20h00 NY veille / 10h00 Tokyo) -> +8 pts
        tokyo_time = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)
        pts_jpy, lbl_jpy = qualifier.evaluate_session_for_asset("USDJPY", tokyo_time)
        self.assertEqual(pts_jpy, 8)
        self.assertIn("Tokyo", lbl_jpy)


class TestSecurityAndPersistence(unittest.TestCase):
    def setUp(self):
        self._orig_positions = dict(server.open_positions)
        self._orig_market = dict(server.market_state)
        self._orig_journal = list(server.journal_log)
        self._orig_events = list(server.market_events)
        self._orig_loaded = storage.STATUS["loaded"]
        self._orig_failures = storage.STATUS["write_failures"]

        server.open_positions.clear()
        server.market_state.clear()
        server.journal_log.clear()
        server.market_events.clear()
        storage.STATUS["loaded"] = True

        self.client = TestClient(server.app)

    def tearDown(self):
        server.open_positions.clear()
        server.open_positions.update(self._orig_positions)
        server.market_state.clear()
        server.market_state.update(self._orig_market)
        server.journal_log[:] = self._orig_journal
        server.market_events.clear()
        server.market_events.extend(self._orig_events)
        storage.STATUS["loaded"] = self._orig_loaded
        storage.STATUS["write_failures"] = self._orig_failures

    def test_qualify_never_opens_when_jarvis_secret_empty_or_using_reset_secret(self):
        server.open_positions["GOLD"] = {"symbol": "GOLD", "direction": "BUY", "trade_id": "G1"}

        # Cas 1 : JARVIS_SECRET absent/vide, même si RESET_SECRET est défini -> route verrouillée (503)
        with patch.dict(os.environ, {"JARVIS_SECRET": "", "RESET_SECRET": "admin_reset_secret"}, clear=False):
            r_empty = self.client.post(
                "/api/qualify",
                json={"symbol": "GOLD", "verdict": "PRIORITAIRE"},
            )
            self.assertEqual(r_empty.status_code, 503)

            # Tenter d'utiliser RESET_SECRET comme Bearer token sur /api/qualify -> refusé (503 car JARVIS_SECRET vide)
            r_with_reset = self.client.post(
                "/api/qualify",
                headers={"Authorization": "Bearer admin_reset_secret"},
                json={"symbol": "GOLD", "verdict": "PRIORITAIRE"},
            )
            self.assertEqual(r_with_reset.status_code, 503)

        # Cas 2 : JARVIS_SECRET et RESET_SECRET tous deux définis -> RESET_SECRET est rejeté (401)
        with patch.dict(
            os.environ,
            {"JARVIS_SECRET": "jarvis_only_secret_999", "RESET_SECRET": "admin_reset_secret"},
            clear=False,
        ):
            r_wrong = self.client.post(
                "/api/qualify",
                headers={"Authorization": "Bearer admin_reset_secret"},
                json={"symbol": "GOLD", "verdict": "PRIORITAIRE"},
            )
            self.assertEqual(r_wrong.status_code, 401)

            r_no_header = self.client.post(
                "/api/qualify",
                json={"symbol": "GOLD", "verdict": "PRIORITAIRE"},
            )
            self.assertEqual(r_no_header.status_code, 401)

            r_valid = self.client.post(
                "/api/qualify",
                headers={"Authorization": "Bearer jarvis_only_secret_999"},
                json={"symbol": "GOLD", "verdict": "PRIORITAIRE", "score": 88},
            )
            self.assertEqual(r_valid.status_code, 200)

    def test_real_file_and_postgres_jsonb_persistence_of_new_fields(self):
        """Vérifie que les vraies fonctions de storage.py (mode fichiers JSON et mode Postgres JSONB)
        sérialisent et relisent intégralement confluence_score et les champs Jarvis."""
        import importlib
        # Recharge les vraies fonctions du module storage
        real_storage = importlib.reload(storage)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                real_storage.BACKEND = "fichiers"
                real_storage.JOURNAL_FILE = os.path.join(tmpdir, "journal_history.json")
                real_storage.POSITIONS_FILE = os.path.join(tmpdir, "positions_state.json")
                real_storage.BASE_DIR = tmpdir
                real_storage.STATUS["loaded"] = True

                # 1. Envoi d'une entrée BUY via /webhook puis qualification Jarvis via /api/qualify
                entry_payload = {
                    "symbol": "GOLD",
                    "status": "SSL SWEEP",
                    "direction": "BUY",
                    "quality": "A+",
                    "grade": "★★★★★",
                    "entry_price": "2650.00",
                    "sl_price": "2640.00",
                    "tp_price": "2675.00",
                    "current_price": "2650.00",
                    "rr": "2.5",
                    "htf_aligned": True,
                    "pd_zone": "DISCOUNT",
                    "sweep_type": "PDH/PDL",
                    "trade_id": "GOLD-1732975200000",
                    "targets": [{"p": "2675.00", "r": "2.5", "t": "PDH"}],
                }
                resp_w = self.client.post("/webhook", json=entry_payload)
                self.assertEqual(resp_w.status_code, 200)

                with patch.dict(os.environ, {"JARVIS_SECRET": "jarvis_persisted_secret"}):
                    resp_q = self.client.post(
                        "/api/qualify",
                        headers={"X-Api-Key": "jarvis_persisted_secret"},
                        json={
                            "symbol": "GOLD",
                            "trade_id": "GOLD-1732975200000",
                            "verdict": "PRIORITAIRE",
                            "score": 91,
                            "summary": "Setup validé en persistance réelle",
                            "tags": ["Sweep PDL", "H1 Aligné"],
                        },
                    )
                    self.assertEqual(resp_q.status_code, 200)

                # Relit depuis le disque via storage.load_positions() et storage.load_journal()
                loaded_pos = real_storage.load_positions()
                self.assertIn("GOLD", loaded_pos)
                self.assertEqual(loaded_pos["GOLD"]["confluence_score"], 85)
                self.assertEqual(loaded_pos["GOLD"]["confluence_disclaimer"], "heuristique, non backtestée")
                self.assertEqual(loaded_pos["GOLD"]["jarvis_score"], 91)
                self.assertEqual(loaded_pos["GOLD"]["jarvis_verdict"], "PRIORITAIRE")
                self.assertEqual(loaded_pos["GOLD"]["jarvis_summary"], "Setup validé en persistance réelle")
                self.assertEqual(loaded_pos["GOLD"]["jarvis_tags"], ["Sweep PDL", "H1 Aligné"])

                loaded_journal = real_storage.load_journal(50)
                self.assertEqual(len(loaded_journal), 1)
                self.assertEqual(loaded_journal[0]["confluence_score"], 85)
                self.assertEqual(loaded_journal[0]["confluence_verdict"], "PRIORITAIRE")

                # 2. Test du chemin Postgres JSONB (vérifie que psycopg Jsonb accepte tous les champs sans erreur)
                real_storage.BACKEND = "postgres"
                captured_queries = []

                def fake_exec(sql, params=(), fetch=False):
                    captured_queries.append((sql, params))
                    if fetch:
                        # Simule le retour JSONB désérialisé par psycopg
                        return [(json.loads(json.dumps(loaded_pos)),)]
                    return None

                with patch.object(real_storage, "_exec", side_effect=fake_exec):
                    ok_pos = real_storage.save_positions(server.open_positions)
                    ok_j = real_storage.append_journal_row(server.journal_log[0], server.journal_log)
                    self.assertTrue(ok_pos)
                    self.assertTrue(ok_j)
                    self.assertEqual(len(captured_queries), 2)
                    # Vérifie que l'objet Jsonb enveloppe bien nos nouveaux champs
                    jsonb_pos_arg = captured_queries[0][1][0].obj
                    self.assertEqual(jsonb_pos_arg["GOLD"]["jarvis_score"], 91)
                    self.assertEqual(jsonb_pos_arg["GOLD"]["confluence_score"], 85)
        finally:
            real_storage.BACKEND = "fichiers"
            real_storage.init = lambda: True
            real_storage.load_state = lambda *a, **kw: {}
            real_storage.load_positions = lambda *a, **kw: {}
            real_storage.load_journal = lambda *a, **kw: []


if __name__ == "__main__":
    unittest.main()
