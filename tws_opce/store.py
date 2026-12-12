"""
Ukládání a načítání stavu obchodů na disk.

Stav se zapisuje po každé změně, aby po restartu nebo pádu aplikace nezůstaly
obchody bez dozoru. Uložený soubor slouží pouze jako vodítko - skutečný stav
příkazů a pozic se vždy ověřuje proti TWS.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import Flow, FlowState

log = logging.getLogger(__name__)

# Verze formátu souboru - při nekompatibilní změně se uložený stav ignoruje
FORMAT_VERSION = 1

# Pole flow, která se ukládají. Tržní data (kotace, delta) se neukládají,
# protože se po startu načtou znovu z TWS.
SAVED_FIELDS = (
    "id",
    "symbol",
    "entry_price",
    "profit_target",
    "original_profit_target",
    "stop_loss",
    "original_stop_loss",
    "quantity",
    "max_spread_pct",
    "right",
    "pt_on_underlying",
    "sl_on_underlying",
    "sl_spread_compensated",
    "sl_spread_usd",
    "sl_spread_capped",
    # Základ stropu odhadu spreadu - po restartu musí přehled počítat
    # ztrátu na SL ze stejného odhadu nákupní ceny jako před ním
    "expected_fill_price",
    "pt_in_premium",
    "sl_in_premium",
    "premium_base",
    # Přepočet po otevření burzy - po restartu se musí vědět, zda ještě čeká
    "refresh_after_open_sec",
    "refresh_after_open_done",
    "hold_entry",
    # Průběžný přepočet a automatický runner - po restartu musí čekající
    # obchod dál přepočítávat a runner rozdávat podle téže volby
    "refresh_interval_sec",
    "auto_runner_multiple",
    "auto_runner_min_quantity",
    "runner_quantity_pct",
    "primary_level",
    "sl_to_pt_ratio",
    "expiration",
    "strike",
    # Posun strike kvůli riziku a tvrdé dodržení rizika - přepočet po
    # restartu musí čekající obchod posuzovat stejně jako před ním
    "original_strike",
    "enforce_risk",
    "option_conid",
    "underlying_conid",
    "min_tick",
    "message",
    "entry_limit",
    "entry_order_id",
    "exit_order_id",
    "exit_sl_order_id",
    "fill_price",
    "filled_quantity",
    "exit_fill_price",
    "exit_reason",
    "main_sold_quantity",
    "main_sold_value",
    "main_counted_quantity",
    "main_counted_value",
    "runner_profit_target",
    "runner_quantity",
    "runner_stop_loss",
    "runner_order_id",
    "runner_sl_order_id",
    "runner_fill_price",
    "runner_sold_quantity",
    "runner_realized_pnl",
    "runner_counted_quantity",
    "runner_counted_value",
    # Provize účtované TWS - po restartu je TWS pošle jen za dnešní den,
    # u starších obchodů by se tedy bez uložení ztratily
    "entry_commissions",
    "exit_commissions",
    "main_close_requested",
    "runner_close_requested",
    "entry_cancel_requested",
    # Počet odstranění z trhu kvůli spreadu - restart nesmí vrátit prodlevu
    # před návratem do trhu na začátek a znovu rozjet časté rušení a zadávání
    "spread_breaches",
)

# Pole s časovým údajem se ukládají v textovém tvaru ISO
TIME_FIELDS = ("created_at", "updated_at", "fill_time", "blocked_since", "last_refresh_at")


def flow_to_dict(flow: Flow) -> dict[str, Any]:
    """Převede flow na slovník vhodný k uložení."""
    data: dict[str, Any] = {name: getattr(flow, name) for name in SAVED_FIELDS}
    data["state"] = flow.state.value
    for name in TIME_FIELDS:
        hodnota = getattr(flow, name)
        data[name] = hodnota.isoformat() if isinstance(hodnota, datetime) else None
    return data


def dict_to_flow(data: dict[str, Any]) -> Flow:
    """Sestaví flow z uloženého slovníku."""
    kwargs = {name: data.get(name) for name in SAVED_FIELDS if data.get(name) is not None}
    flow = Flow(**kwargs)

    # Stav se obnoví z uloženého zápisu, neznámý stav se považuje za chybový
    try:
        flow.state = FlowState(data.get("state", ""))
    except ValueError:
        flow.state = FlowState.ERROR
        flow.message = "Uložený stav obchodu nebylo možné rozpoznat."

    # Starší uložený stav pole nezná; bez něj by se násobky cíle počítaly
    # z už posunuté hodnoty a při každém kliknutí by se řetězily
    if not flow.original_profit_target:
        flow.original_profit_target = flow.profit_target

    # Totéž pro počáteční SL - tlačítko "Počáteční SL" se bez něj nemá kam vracet.
    # Nula je přitom platná hodnota (break even u SL na opci), takže se doplňuje
    # jen chybějící údaj, resp. nesmyslná nula u SL na podkladu
    if not flow.original_sl_known:
        flow.original_stop_loss = flow.stop_loss

    # Obchod uložený starší verzí volbu runneru nezná - přepočet množství by
    # zapnutý runner nechal bez cíle na nových úrovních. Volba se odvodí
    # z násobku běžícího runneru; obchod bez runneru zůstává bez volby
    if flow.auto_runner_multiple is None and flow.runner_active:
        flow.auto_runner_multiple = flow.runner_multiple

    for name in TIME_FIELDS:
        hodnota = data.get(name)
        if hodnota:
            try:
                setattr(flow, name, datetime.fromisoformat(hodnota))
            except ValueError:
                pass

    return flow


def save(
    flows: list[Flow], path: str | Path, order_stats: dict[str, Any] | None = None
) -> None:
    """
    Uloží stav obchodů do souboru.
    Zápis probíhá přes dočasný soubor a přejmenování, aby při pádu aplikace
    nezůstal soubor rozepsaný.

    order_stats - dnešní počítadlo zpráv Order Efficiency Ratio (viz oer.py);
    bez uložení by ho restart během dne vynuloval a aplikace by rozpočet
    zpráv přečerpala
    """
    obsah: dict[str, Any] = {
        "version": FORMAT_VERSION,
        "saved_at": datetime.now().isoformat(),
        "flows": [flow_to_dict(f) for f in flows],
    }
    if order_stats is not None:
        obsah["order_stats"] = order_stats
    save_json(obsah, path)


def save_json(obsah: Any, path: str | Path) -> None:
    """
    Zapíše data jako JSON. Zápis probíhá přes dočasný soubor a přejmenování,
    aby při pádu aplikace nezůstal soubor rozepsaný; chyba se jen zaloguje.

    obsah - data k uložení (serializovatelná do JSON)
    path - cílový soubor
    """
    cesta = Path(path)
    docasny: str | None = None
    try:
        cesta.parent.mkdir(parents=True, exist_ok=True)
        # Dočasný soubor musí ležet ve stejném adresáři, aby šlo přejmenovat atomicky
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=cesta.parent, prefix=cesta.name, suffix=".tmp", delete=False
        ) as fh:
            # Název se zapamatuje hned - selže-li až zápis (neserializovatelná
            # hodnota), musí se rozepsaný soubor uklidit; jinak by se
            # v adresáři se stavem hromadil při každém průchodu smyčky
            docasny = fh.name
            json.dump(obsah, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(docasny, cesta)
        docasny = None
    except Exception:
        log.exception("Stav se nepodařilo uložit do %s.", cesta)
    finally:
        # Po úspěšném přejmenování už dočasný soubor neexistuje; zbyde jen
        # tehdy, když zápis nebo přejmenování selhalo
        if docasny is not None:
            try:
                os.unlink(docasny)
            except OSError:
                log.warning("Dočasný soubor %s se nepodařilo odstranit.", docasny)


def load_json(path: str | Path, verze: int) -> dict[str, Any] | None:
    """
    Načte uložený stav zapsaný přes save_json. Chybějící, poškozený nebo
    jinou verzí formátu zapsaný soubor vrací None - stav se pak ignoruje.

    path - soubor se stavem
    verze - očekávaná hodnota klíče "version"
    """
    cesta = Path(path)
    if not cesta.exists():
        return None
    try:
        with cesta.open("r", encoding="utf-8") as fh:
            obsah = json.load(fh)
    except Exception:
        log.exception("Uložený stav v %s se nepodařilo načíst.", cesta)
        return None
    if not isinstance(obsah, dict) or obsah.get("version") != verze:
        log.warning("Uložený stav v %s má neznámou verzi formátu - ignoruji jej.", cesta)
        return None
    return obsah


def load_state(path: str | Path) -> tuple[list[Flow], Any]:
    """
    Načte uložený stav jedním čtením souboru: obchody a počítadlo zpráv
    Order Efficiency Ratio (neověřené - kontroluje ho OrderEfficiency.load).
    Chybějící, poškozený nebo neznámou verzí zapsaný soubor vrací prázdný
    seznam a None.
    """
    obsah = load_json(path, FORMAT_VERSION)
    if obsah is None:
        return [], None

    flows: list[Flow] = []
    for zaznam in obsah.get("flows", []):
        try:
            flows.append(dict_to_flow(zaznam))
        except Exception:
            log.exception("Záznam obchodu se nepodařilo obnovit: %s", zaznam)
    return flows, obsah.get("order_stats")


def load(path: str | Path) -> list[Flow]:
    """Načte uložené obchody (viz load_state)."""
    return load_state(path)[0]
