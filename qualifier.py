"""Module de qualification et de scoring de confluence ICT (0-100) + validation Jarvis.

AVERTISSEMENT : Ce score est une HEURISTIQUE multi-critères d'aide au tri visuel
(non backtestée et non calibrée statistiquement).
Ce module fonctionne 100 % en mémoire, sans appel réseau ni blocage, afin que
`POST /webhook` reste instantané (< 1 ms).
"""
import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

HEURISTIC_DISCLAIMER = "heuristique, non backtestée"

# Devises associées aux actifs suivis pour la détection des annonces économiques (High Impact)
ASSET_CURRENCIES: Dict[str, List[str]] = {
    "GOLD": ["USD"],
    "XAUUSD": ["USD"],
    "US100": ["USD"],
    "NAS100": ["USD"],
    "SPX500": ["USD"],
    "US500": ["USD"],
    "US30": ["USD"],
    "GER40": ["EUR"],
    "DAX": ["EUR"],
    "FR40": ["EUR"],
    "USOIL": ["USD"],
    "NATGAS": ["USD"],
    "EURUSD": ["EUR", "USD"],
    "GBPUSD": ["GBP", "USD"],
    "USDJPY": ["USD", "JPY"],
    "AUDUSD": ["AUD", "USD"],
    "USDCAD": ["USD", "CAD"],
    "USDCHF": ["USD", "CHF"],
    "NZDUSD": ["NZD", "USD"],
    "BTCUSD": ["USD"],
    "BTC": ["USD"],
    "ETHUSD": ["USD"],
    "ETH": ["USD"],
    "SOLUSD": ["USD"],
    "ADAUSDT": ["USD"],
    "DOGEUSDT": ["USD"],
    "AVAXUSDT": ["USD"],
    "BCHUSD": ["USD"],
    "LTCUSDT": ["USD"],
    "TRUMPU": ["USD"],
}

# Familles d'actifs pour la pertinence des sessions / Killzones (avec gestion DST via ZoneInfo)
CRYPTO_SYMBOLS = {
    "BTCUSD", "BTC", "ETHUSD", "ETH", "SOLUSD",
    "ADAUSDT", "DOGEUSDT", "AVAXUSDT", "BCHUSD", "LTCUSDT", "TRUMPU",
}
EU_INDEX_SYMBOLS = {"GER40", "DAX", "FR40"}
US_INDEX_SYMBOLS = {"US100", "NAS100", "SPX500", "US500", "US30"}
US_COMMODITY_SYMBOLS = {"USOIL", "NATGAS"}
ASIA_FX_SYMBOLS = {"USDJPY", "AUDUSD", "NZDUSD"}

VALID_VERDICTS = ("PRIORITAIRE", "SURVEILLANCE", "ÉVITER")
VERDICT_TO_TIER = {
    "PRIORITAIRE": "TOP",
    "SURVEILLANCE": "WATCH",
    "ÉVITER": "LOW",
}


def _parse_num(val: Any) -> Optional[float]:
    try:
        if isinstance(val, bool):
            return None
        n = float(val)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def _parse_iso_utc(ts_str: Any) -> Optional[datetime]:
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        s = ts_str.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def extract_signal_time_ms(data: dict, fallback_dt: datetime) -> int:
    """Extrait l'horodatage de la bougie du signal en millisecondes epoch UTC.
    1. Champ explicite `bar_time` (int/float en ms ou s) s'il est fourni.
    2. Suffixe numérique de `trade_id` (ex: `GOLD-1732975200000` généré par `asset_name + "-" + str.tostring(time)` dans Pine).
    3. Champ ISO `time` s'il est présent.
    4. Repli sur `fallback_dt`."""
    bt = _parse_num(data.get("bar_time"))
    if bt is not None and bt > 0:
        return int(bt * 1000) if bt < 1e11 else int(bt)

    trade_id = str(data.get("trade_id") or "").strip()
    m = re.search(r"(\d{10,15})$", trade_id)
    if m:
        val = int(m.group(1))
        return val * 1000 if val < 100_000_000_000 else val

    iso_dt = _parse_iso_utc(data.get("time"))
    if iso_dt is not None:
        return int(iso_dt.timestamp() * 1000)

    return int(fallback_dt.timestamp() * 1000)


def extract_event_time_ms(ev: dict) -> Optional[int]:
    """Extrait l'horodatage de la bougie d'un événement de marché (`bar_time` Pine en ms),
    avec repli sur le champ ISO `time` uniquement si `bar_time` est absent."""
    bt = _parse_num(ev.get("bar_time"))
    if bt is not None and bt > 0:
        return int(bt * 1000) if bt < 1e11 else int(bt)
    ev_dt = _parse_iso_utc(ev.get("time"))
    if ev_dt is not None:
        return int(ev_dt.timestamp() * 1000)
    return None


def check_imminent_high_impact_news(
    symbol: str,
    calendar_events: Optional[List[dict]],
    ref_dt: Optional[datetime] = None,
) -> Optional[str]:
    """Vérifie dans `_calendar_cache['data']` si une annonce `High` touche la devise de `symbol`
    dans la fenêtre [-5 min, +30 min] autour de `ref_dt`."""
    if not calendar_events or not isinstance(calendar_events, list):
        return None
    currencies = ASSET_CURRENCIES.get((symbol or "").upper(), ["USD"])
    now = ref_dt or datetime.now(timezone.utc)
    closest_msg = None
    closest_abs_min = 9999.0

    for ev in calendar_events:
        if not isinstance(ev, dict):
            continue
        if ev.get("impact") != "High":
            continue
        country = ev.get("country")
        if country not in currencies:
            continue
        ev_dt = _parse_iso_utc(ev.get("date"))
        if ev_dt is None:
            continue
        mins = (ev_dt - now).total_seconds() / 60.0
        if -5.0 <= mins <= 30.0:
            abs_m = abs(mins)
            if abs_m < closest_abs_min:
                closest_abs_min = abs_m
                title = str(ev.get("title") or "Annonce majeure").strip()[:60]
                if mins <= 0:
                    closest_msg = f"News {country} en cours ({title})"
                else:
                    closest_msg = f"News {country} dans {int(math.ceil(mins))} min ({title})"
    return closest_msg


def _evaluate_recent_events(
    symbol: str,
    direction: str,
    market_events: Optional[Iterable[dict]],
    signal_time_ms: int,
) -> Tuple[int, Optional[str]]:
    """Analyse les événements de marché récents (fenêtre [-5 min, +30 min]) par rapport à
    l'heure de la bougie du signal (`signal_time_ms`), et non l'heure d'arrivée HTTP."""
    if not market_events:
        return 0, None

    sym = (symbol or "").upper()
    is_buy = (direction or "").upper() == "BUY"
    bullish_events = {
        "ASIA_LOW_SWEPT", "LONDON_LOW_SWEPT", "PDL_SWEPT", "FVG_BULL_REVERSAL",
    }
    bearish_events = {
        "ASIA_HIGH_SWEPT", "LONDON_HIGH_SWEPT", "PDH_SWEPT", "FVG_BEAR_REVERSAL",
    }
    adverse_break_buy = {"ASIA_LOW_BROKEN", "LONDON_LOW_BROKEN", "PDL_BROKEN"}
    adverse_break_sell = {"ASIA_HIGH_BROKEN", "LONDON_HIGH_BROKEN", "PDH_BROKEN"}

    best_bonus = 0
    best_label = None

    for ev in reversed(list(market_events)):
        if not isinstance(ev, dict) or (ev.get("symbol") or "").upper() != sym:
            continue
        ev_ms = extract_event_time_ms(ev)
        if ev_ms is not None:
            age_min = (signal_time_ms - ev_ms) / 60000.0
            if age_min > 30.0 or age_min < -5.0:
                continue
        ev_code = str(ev.get("event") or "")
        label = str(ev.get("label") or ev_code)
        if is_buy and ev_code in bullish_events:
            return 20, f"Confluence liquidité : {label} (+20)"
        if not is_buy and ev_code in bearish_events:
            return 20, f"Confluence liquidité : {label} (+20)"
        if is_buy and ev_code in adverse_break_buy and best_bonus == 0:
            best_bonus = -10
            best_label = f"Cassure basse récente : {label} (-10)"
        elif not is_buy and ev_code in adverse_break_sell and best_bonus == 0:
            best_bonus = -10
            best_label = f"Cassure haute récente : {label} (-10)"

    return best_bonus, best_label


def evaluate_session_for_asset(symbol: str, ref_dt: datetime, fallback_session_label: str = "") -> Tuple[int, str]:
    """Évalue la pertinence horaire (0 à 10 pts) selon la famille d'actifs et les vrais fuseaux
    (`America/New_York` et `Europe/Paris`), prenant automatiquement en compte les changements
    d'heure été/hiver (DST), y compris la période de décalage Europe/US en mars et novembre."""
    sym = (symbol or "").upper()

    if sym in CRYPTO_SYMBOLS:
        return 5, "Marché Crypto 24/7 (+5)"

    ny_dt = ref_dt.astimezone(ZoneInfo("America/New_York"))
    paris_dt = ref_dt.astimezone(ZoneInfo("Europe/Paris"))
    ny_dec = ny_dt.hour + ny_dt.minute / 60.0
    paris_dec = paris_dt.hour + paris_dt.minute / 60.0

    in_ny_kz = 8.0 <= ny_dec < 12.0
    in_london_kz = 2.0 <= ny_dec < 5.0
    in_eu_cash = 8.0 <= paris_dec < 12.5      # Ouverture Francfort/Paris (Xetra/Euronext 09h00-12h30)
    in_eu_us_overlap = 14.5 <= paris_dec < 17.5
    in_tokyo = (19.0 <= ny_dec <= 24.0) or (0.0 <= ny_dec < 2.0)

    # 1. Indices européens (GER40, FR40) : gouvernés par l'ouverture Europe et l'overlap US
    if sym in EU_INDEX_SYMBOLS:
        if in_eu_cash or in_london_kz:
            return 10, "Session Europe / Londres active (+10)"
        if in_eu_us_overlap or in_ny_kz:
            return 8, "Overlap Europe / NY AM (+8)"
        return 0, "Hors session européenne (0)"

    # 2. Matières premières énergétiques US (USOIL, NATGAS) : gouvernées par NYMEX / NY AM
    if sym in US_COMMODITY_SYMBOLS:
        if in_ny_kz:
            return 10, "Killzone NY AM / NYMEX (+10)"
        if in_london_kz and sym == "USOIL":
            return 6, "Session Londres (Brent/WTI) (+6)"
        return 0, f"Hors session NYMEX pour {sym} (0)"

    # 3. Indices US (US100, SPX500, US30) : gouvernés par NY AM (Cash open 09h30 NY)
    if sym in US_INDEX_SYMBOLS:
        if in_ny_kz:
            return 10, "Killzone NY AM (+10)"
        if in_london_kz:
            return 6, "Killzone Londres (pré-marché US) (+6)"
        return 0, "Hors Killzone US (0)"

    # 4. Paires Asie / Yen (USDJPY, AUDUSD, NZDUSD) : Londres, NY AM et Tokyo
    if sym in ASIA_FX_SYMBOLS:
        if in_ny_kz:
            return 10, "Killzone NY AM (+10)"
        if in_london_kz:
            return 10, "Killzone Londres (+10)"
        if in_tokyo:
            return 8, "Session Tokyo / Asie (+8)"
        return 0, "Hors Killzone (0)"

    # 5. Forex majeur & Or (GOLD, EURUSD, GBPUSD, etc.)
    if in_ny_kz:
        return 10, "Killzone NY AM (+10)"
    if in_london_kz:
        return 10, "Killzone Londres (+10)"
    if "Londres" in fallback_session_label or "NY AM" in fallback_session_label:
        return 10, f"Killzone active ({fallback_session_label}) (+10)"
    return 0, "Hors Killzone (0)"


def _extract_grade(data: dict) -> str:
    """Extrait la lettre de grade ('A+', 'A', 'B') depuis `quality` ou `grade`."""
    q = str(data.get("quality") or "").strip().upper()
    g = str(data.get("grade") or "").strip().upper()
    for candidate in (q, g):
        if candidate in ("A+", "A", "B"):
            return candidate
    if "★★★★★" in g:
        return "A+"
    if "★★★★" in g:
        return "A"
    return "B" if ("★★★" in g) else ""


def compute_confluence_score(
    symbol: str,
    direction: str,
    status: str,
    data: dict,
    *,
    session_label: str = "",
    market_events: Optional[Iterable[dict]] = None,
    calendar_events: Optional[List[dict]] = None,
    autotune_rules: Optional[List[dict]] = None,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Calcule le score heuristique de confluence sur 100 (borné [0, 100]) pour une entrée BUY/SELL."""
    fallback_now = now_dt or datetime.now(timezone.utc)
    signal_time_ms = extract_signal_time_ms(data, fallback_now)
    signal_dt = datetime.fromtimestamp(signal_time_ms / 1000.0, tz=timezone.utc)

    sym = (symbol or "").upper()
    dir_up = (direction or "").upper()
    is_buy = dir_up == "BUY"

    score = 0
    reasons: List[str] = []

    # 1. Grade & Qualité Pine (0 à 35 pts)
    grade_letter = _extract_grade(data)
    if grade_letter == "A+":
        score += 35
        reasons.append("Grade A+ (+35)")
    elif grade_letter == "A":
        score += 25
        reasons.append("Grade A (+25)")
    elif grade_letter == "B":
        score += 15
        reasons.append("Grade B (+15)")
    else:
        score += 10
        reasons.append("Grade standard (+10)")

    # 2. Structure ICT : Alignement H1, Zone P/D, Cibles/RR (0 à 25 pts)
    htf_aligned = data.get("htf_aligned")
    if htf_aligned is True:
        score += 10
        reasons.append("Flux H1 aligné (+10)")
    elif htf_aligned is False:
        reasons.append("Contre-flux H1 (0)")

    pd_zone = str(data.get("pd_zone") or "").strip().upper()
    pd_pct = _parse_num(data.get("pd_pct"))
    pd_coherent = (
        (is_buy and (pd_zone == "DISCOUNT" or (pd_pct is not None and pd_pct < 50.0)))
        or (not is_buy and (pd_zone == "PREMIUM" or (pd_pct is not None and pd_pct >= 50.0)))
    )
    if pd_coherent:
        score += 10
        zone_lbl = "Discount" if is_buy else "Premium"
        reasons.append(f"Zone {zone_lbl} conforme (+10)")

    rr_val = _parse_num(data.get("rr")) or 0.0
    targets = data.get("targets")
    has_targets = isinstance(targets, list) and len(targets) > 0
    if rr_val >= 2.0 and has_targets:
        score += 5
        reasons.append(f"R:R {rr_val:.1f} avec cibles (+5)")
    elif rr_val >= 2.0:
        score += 3
        reasons.append(f"R:R {rr_val:.1f} (+3)")

    # 3. Confluence liquidité basée sur l'horodatage de la bougie (-10 à +20 pts)
    ev_pts, ev_reason = _evaluate_recent_events(sym, dir_up, market_events, signal_time_ms)
    sweep_type = str(data.get("sweep_type") or "").strip().upper()
    if ev_pts > 0 and ev_reason:
        score += ev_pts
        reasons.append(ev_reason)
    elif sweep_type in ("PDH/PDL", "ASIA_H/L", "LONDON_H/L", "EQH/EQL"):
        score += 15
        reasons.append(f"Sweep institutionnel {sweep_type} (+15)")
        if ev_pts < 0 and ev_reason:
            score += ev_pts
            reasons.append(ev_reason)
    elif sweep_type == "PIVOT_M5":
        score += 8
        reasons.append("Sweep pivot M5 (+8)")
        if ev_pts < 0 and ev_reason:
            score += ev_pts
            reasons.append(ev_reason)
    elif ev_pts < 0 and ev_reason:
        score += ev_pts
        reasons.append(ev_reason)

    # 4. Timing Session / Killzone adapté par actif et fuseau DST (0 à 10 pts)
    sess_pts, sess_reason = evaluate_session_for_asset(sym, signal_dt, session_label)
    score += sess_pts
    reasons.append(sess_reason)

    # 5. Pénalités de protection : Auto-Tuner (>= 5 trades perdants) & News High Impact (-55 à 0 pts)
    # Note : aucun bonus sur petit échantillon n'est attribué pour éviter le sur-ajustement statistique.
    auto_filtered = bool(data.get("auto_filtered"))
    if auto_filtered:
        score -= 30
        reasons.append("Pénalité Auto-Tuner (-30)")

    news_warning = check_imminent_high_impact_news(sym, calendar_events, signal_dt)
    if news_warning:
        score -= 25
        reasons.append(f"{news_warning} (-25)")

    # Bornage strict entre 0 et 100
    final_score = max(0, min(100, int(round(score))))

    if auto_filtered or final_score < 50:
        verdict = "ÉVITER"
        tier = "LOW"
    elif final_score >= 75 and not news_warning:
        verdict = "PRIORITAIRE"
        tier = "TOP"
    else:
        verdict = "SURVEILLANCE"
        tier = "WATCH"

    return {
        "confluence_score": final_score,
        "confluence_tier": tier,
        "confluence_verdict": verdict,
        "confluence_reasons": reasons,
        "confluence_disclaimer": HEURISTIC_DISCLAIMER,
        "is_heuristic": True,
        "news_warning": news_warning,
        "jarvis_verdict": data.get("jarvis_verdict"),
        "jarvis_score": data.get("jarvis_score"),
        "jarvis_summary": data.get("jarvis_summary"),
        "jarvis_tags": data.get("jarvis_tags") if isinstance(data.get("jarvis_tags"), list) else [],
        "jarvis_updated_at": data.get("jarvis_updated_at"),
    }


def sanitize_jarvis_payload(payload: dict) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Valide et nettoie le JSON envoyé par Jarvis sur `POST /api/qualify`.
    Renvoie `(cleaned_dict, None)` ou `(None, message_erreur)`."""
    if not isinstance(payload, dict):
        return None, "Objet JSON attendu"

    raw_symbol = str(payload.get("symbol") or "").strip().upper()
    if not raw_symbol or not re.fullmatch(r"[A-Z0-9._:-]{1,20}", raw_symbol):
        return None, "Le champ 'symbol' est requis et doit être un symbole valide"

    verdict = payload.get("verdict")
    if verdict is not None:
        verdict = str(verdict).strip().upper()
        if verdict == "EVITER":
            verdict = "ÉVITER"
        if verdict not in VALID_VERDICTS:
            return None, f"Verdict invalide (attendu : {', '.join(VALID_VERDICTS)})"

    score_val = payload.get("score")
    clean_score: Optional[int] = None
    if score_val is not None:
        parsed = _parse_num(score_val)
        if parsed is None or parsed < 0 or parsed > 100:
            return None, "Le champ 'score' doit être compris entre 0 et 100"
        clean_score = max(0, min(100, int(round(parsed))))

    summary_val = payload.get("summary")
    clean_summary: Optional[str] = None
    if summary_val is not None:
        s = str(summary_val).strip()
        clean_summary = s[:280] if s else None

    tags_val = payload.get("tags")
    clean_tags: List[str] = []
    if tags_val is not None:
        if not isinstance(tags_val, list):
            return None, "Le champ 'tags' doit être une liste de chaînes"
        for t in tags_val[:8]:
            t_str = str(t).strip()[:40]
            if t_str:
                clean_tags.append(t_str)

    trade_id = payload.get("trade_id")
    clean_trade_id = str(trade_id).strip() if trade_id is not None and str(trade_id).strip() else None

    if verdict is None and clean_score is None and clean_summary is None and not clean_tags:
        return None, "Au moins un champ de qualification (verdict, score, summary, tags) est requis"

    if verdict is None and clean_score is not None:
        if clean_score >= 75:
            verdict = "PRIORITAIRE"
        elif clean_score >= 50:
            verdict = "SURVEILLANCE"
        else:
            verdict = "ÉVITER"

    return {
        "symbol": raw_symbol,
        "trade_id": clean_trade_id,
        "jarvis_verdict": verdict,
        "jarvis_score": clean_score,
        "jarvis_summary": clean_summary,
        "jarvis_tags": clean_tags,
        "jarvis_updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", ""),
    }, None
