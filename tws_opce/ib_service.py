"""
Obálka nad ib_async - spojení s TWS, výběr kontraktů, tržní data a příkazy.
Všechny metody jsou asynchronní a počítají s během ve smyčce NiceGUI.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from ib_async import (
    IB,
    BarData,
    Contract,
    ContractDetails,
    Fill,
    LimitOrder,
    MarketOrder,
    Option,
    Order,
    PriceCondition,
    OrderStatus,
    Stock,
    StopOrder,
    Ticker,
    Trade,
)

from .config import AppConfig
from .oer import OrderEfficiency

log = logging.getLogger(__name__)

# Předpona značky, kterou aplikace označuje své příkazy v poli orderRef.
# Podle ní je po restartu pozná i bez uloženého stavu.
ORDER_REF_PREFIX = "TWSOPCE"

# Typ OCA skupiny: 2 = po (i částečném) vyplnění jednoho příkazu TWS
# ostatní příkazy ve skupině úměrně zmenší, při úplném vyplnění zruší,
# a po dobu zpracování je blokuje proti přeplnění. Oproti typu 1 (zrušit
# vše) tak po částečném prodeji na PT zůstává zbytek pozice dál krytý SL.
OCA_TYPE_REDUCE_WITH_BLOCK = 2

# Jak dlouho se čeká na odpověď při měření odezvy TWS. Delší čekání už nemá
# co změřit - nedostavší se odpověď v této lhůtě znamená, že TWS nestíhá
RTT_TIMEOUT_SEC = 3.0

# Nejdelší čekání na odpověď dotazu do TWS (kontrakty, pozice, příkazy,
# souhrn účtu). ib_async u těchto dotazů čeká na závěrečnou zprávu bez
# časového limitu; když ji TWS nepošle (například při výpadku spojení
# s IBKR odpoví jen informací 2151 bez reqId), čekalo by se navždy a s tím
# by stála i monitorovací smyčka
REQUEST_TIMEOUT_SEC = 10.0

# Stavy příkazu, ve kterých má smysl posílat zrušení. ib_async 3 počítá
# mezi aktivní stavy i "PendingCancel" (zrušení se teprve potvrzuje a příkaz
# se ještě může vyplnit); opakované zrušení takového příkazu ale TWS odmítá
# hlášením, které vyskočí obchodníkovi na obrazovce
CANCELLABLE_ORDER_STATES = OrderStatus.ActiveStates - {OrderStatus.PendingCancel}

# Kódy TWS o spojení mezi TWS a servery IBKR: 1100 ztraceno, 1101 obnoveno
# se ztrátou dat, 1102 obnoveno s daty zachovanými
IBKR_LINK_LOST = 1100
IBKR_LINK_RESTORED = frozenset({1101, 1102})


# Jak dlouho se drží stažené minutové svíčky - viz IBService.minute_bars
BARS_CACHE_SEC = 30.0


def order_ref(flow_id: str, druh: str) -> str:
    """Sestaví značku příkazu, například 'TWSOPCE:AAPL-1:entry'."""
    return f"{ORDER_REF_PREFIX}:{flow_id}:{druh}"


def parse_order_ref(ref: str) -> tuple[str, str] | None:
    """
    Rozloží značku příkazu na identifikátor obchodu a druh příkazu.
    Vrací None, pokud značka nepochází z této aplikace.
    """
    if not ref or not ref.startswith(f"{ORDER_REF_PREFIX}:"):
        return None
    casti = ref.split(":")
    if len(casti) != 3:
        return None
    return casti[1], casti[2]


@dataclass
class PositionInfo:
    """Držená opční pozice na účtu."""

    conid: int
    quantity: float
    # Popis kontraktu, například 'META  260819P00545000'
    label: str
    # Ticker podkladu, podle kterého lze pozici přiřadit k obchodu
    symbol: str


def to_float(value: Any) -> float | None:
    """
    Převede číslo z ib_async na float, nebo vrátí None.

    ib_async 3 vrací ceny a množství příkazů, exekucí, pozic i svíček jako
    Decimal a nevyplněnou hodnotu jako None; tržní data (Ticker) zůstávají
    float. Aplikace počítá ve float, proto se hodnoty převádí na hranici
    se službou. Nečíselné hodnoty (None, prázdné hodnoty tržních dat,
    bool) a NaN či nekonečno vrací None.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    cislo = float(value)
    if not math.isfinite(cislo):
        return None
    return cislo


def valid_price(value: Any) -> float | None:
    """
    Ověří, že cena z TWS je použitelná, a vrátí ji jako float.
    TWS posílá u chybějících kotací -1 (dříve i NaN) a nevyplněné pole
    má hodnotu None - takové hodnoty se zahazují.
    """
    cislo = to_float(value)
    if cislo is None or cislo <= 0:
        return None
    return cislo


def filled_quantity(trade: Trade | None) -> int:
    """
    Kolik kusů příkazu TWS vyplnil.

    ib_async 3 drží v OrderStatus.filled None, dokud TWS stav příkazu
    nepošle, a pak Decimal - nevyplněný příkaz tak vrací nulu.
    """
    if trade is None:
        return 0
    return int(to_float(trade.orderStatus.filled) or 0)


def reported_filled_quantity(trade: Trade | None) -> int:
    """
    Kolik kusů příkazu TWS vyplnil, včetně příkazu načteného mezi dokončenými.

    Dokončený příkaz (reqCompletedOrders) přichází bez hlášení stavu, takže
    OrderStatus.filled zůstává prázdné; vyplněné množství nese jen samotný
    příkaz v order.filledQuantity. Bere se větší z obou údajů.
    """
    if trade is None:
        return 0
    z_prikazu = int(to_float(trade.order.filledQuantity) or 0)
    return max(filled_quantity(trade), z_prikazu)


def order_quantity(trade: Trade) -> int:
    """Celkové množství příkazu (totalQuantity, Decimal v ib_async 3) jako int."""
    return int(to_float(trade.order.totalQuantity) or 0)


def min_tick(details: ContractDetails, default: float) -> float:
    """
    Minimální tik kontraktu jako float.
    ib_async 3 ho vrací jako Decimal, případně None; pak platí default.
    """
    return to_float(details.minTick) or default


class IBService:
    """Spravuje jedno spojení na TWS a odběry tržních dat."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.ib = IB()
        self.account: str = cfg.connection.account
        # Odebírané tickery podle conId, aby se stejný kontrakt neodebíral vícekrát
        self._tickers: dict[int, Ticker] = {}
        # Počet flow, která daný kontrakt používají - odběr se ruší až při posledním
        self._subscribers: dict[int, int] = {}
        # Kontrakty, u kterých už odklad na úplné kotace proběhl. Příprava
        # zadání se volá po každé změně formuláře a bez této paměti by se
        # u opce bez kotací čekalo znovu při každém stisku klávesy.
        self._quotes_grace_done: set[int] = set()
        self._connect_lock = asyncio.Lock()
        self._chain_cache: dict[str, Any] = {}
        # Stažené minutové svíčky podle (ticker, začátek): (čas stažení, svíčky)
        self._bars_cache: dict[tuple[str, datetime], tuple[float, list[BarData]]] = {}
        # Ohlášení ztráty spojení. Nastavuje jej FlowEngine, aby si mohl zrušit
        # příznak spárování obchodů s příkazy v TWS ještě dřív, než výpadek
        # zpozoruje monitorovací smyčka.
        self.on_disconnected: Callable[[], None] | None = None
        # Poslední naměřená odezva TWS v milisekundách; None znamená, že se
        # zatím neměřilo, nebo že poslední pokus neuspěl. Drží se tady, aby
        # ji synchronní obnova hlavičky mohla jen přečíst
        self.rtt_ms: float | None = None
        # Spojení TWS se servery IBKR. Aplikace může být k TWS připojená, i
        # když TWS sám spojení s IBKR ztratil (chyba 1100) - dotazy na účet
        # pak TWS neumí zodpovědět a nemá smysl je posílat
        self.ibkr_connected: bool = True
        # Denní Order Efficiency Ratio - každé odeslání, úprava i zrušení
        # příkazu prochází place() a cancel(), kde se započítá; vyplněné
        # příkazy si počítadlo čte ze seznamu vyplnění spojení
        self.oer = OrderEfficiency(
            cfg.trading.oer_limit,
            ZoneInfo(cfg.trading.exchange_timezone),
            free_messages=cfg.trading.oer_free_messages,
            fills=self._raw_fills,
        )

        self.ib.disconnectedEvent += self._on_disconnected
        self.ib.errorEvent += self._on_error

    # ------------------------------------------------------------------
    # Spojení
    # ------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        """Stav spojení na TWS."""
        return self.ib.isConnected()

    async def connect(self) -> None:
        """
        Naváže spojení na TWS a nastaví typ tržních dat.
        Opakované volání při již navázaném spojení nic neprovede.
        """
        async with self._connect_lock:
            if self.ib.isConnected():
                return

            conn = self.cfg.connection
            log.info("Připojuji se k TWS %s:%s (clientId=%s)", conn.host, conn.port, conn.client_id)
            await self.ib.connectAsync(
                host=conn.host,
                port=conn.port,
                clientId=conn.client_id,
                timeout=conn.connect_timeout,
                readonly=conn.readonly,
                account=conn.account,
            )
            # Nové spojení vychází z funkční linky k IBKR - případný výpadek
            # TWS ohlásí znovu chybou 1100
            self.ibkr_connected = True
            # Typ tržních dat - live / frozen / delayed podle konfigurace
            self.ib.reqMarketDataType(conn.market_data_type)

            # Účet z konfigurace má přednost, jinak se použije první dostupný
            if not self.account:
                accounts = self.ib.managedAccounts()
                self.account = accounts[0] if accounts else ""

            log.info("Spojení navázáno, účet: %s", self.account or "(neurčen)")

    async def disconnect(self) -> None:
        """Ukončí spojení a zruší všechny odběry tržních dat."""
        for conid in list(self._tickers):
            self._cancel_ticker(conid)
        self._tickers.clear()
        self._subscribers.clear()
        if self.ib.isConnected():
            self.ib.disconnect()

    def _on_disconnected(self) -> None:
        """Reakce na ztrátu spojení - odběry už nejsou platné."""
        log.warning("Spojení s TWS bylo přerušeno.")
        self._tickers.clear()
        self._subscribers.clear()
        # Naměřená odezva patřila ke ztracenému spojení
        self.rtt_ms = None
        # Po novém spojení začínají tržní data od nuly - odklad se čeká znovu
        self._quotes_grace_done.clear()
        # Příkazy z mrtvého spojení se už nikdy neaktualizují, takže se obchody
        # musí po obnovení spojení znovu spárovat s TWS. Ohlásí se to rovnou:
        # výpadek a obnovení uvnitř jednoho průchodu monitorovací smyčky by jí
        # jinak unikly a flow by dál pracovala s neplatnými objekty Trade
        if self.on_disconnected:
            try:
                self.on_disconnected()
            except Exception:
                log.exception("Chyba při obsluze ztráty spojení s TWS.")

    def _on_error(self, reqId: int, errorCode: int, errorString: str, contract: Any) -> None:
        """
        Logování chyb z TWS. Kódy 2100-2199 jsou pouze informativní hlášení
        (například stav datového spojení), proto se logují jen jako info.

        Zároveň sleduje spojení TWS se servery IBKR (viz ibkr_connected).
        """
        if errorCode == IBKR_LINK_LOST:
            self.ibkr_connected = False
        elif errorCode in IBKR_LINK_RESTORED:
            self.ibkr_connected = True

        if 2100 <= errorCode < 2200:
            log.info("TWS info %s: %s", errorCode, errorString)
        else:
            local_symbol = getattr(contract, "localSymbol", "") if contract is not None else ""
            desc = f" [{local_symbol}]" if local_symbol else ""
            log.error("TWS chyba %s (reqId=%s)%s: %s", errorCode, reqId, desc, errorString)

    # ------------------------------------------------------------------
    # Kvalita spojení
    # ------------------------------------------------------------------

    async def measure_rtt(self) -> float | None:
        """
        Změří odezvu TWS v milisekundách a zapamatuje ji do self.rtt_ms.

        Dotaz na aktuální čas je nejlevnější zpráva API - jde tam a zpět bez
        tržních dat, takže měří, jak rychle TWS odpovídá. Neměří síť k IB:
        běží-li TWS na tomtéž stroji, je to odezva samotné aplikace, tedy
        ukazatel, že není zatuhlá.

        Nedostupná odpověď (odpojení, vypršení lhůty) vrací None a nic
        neloguje - je to údaj o spojení, ne chyba, a měření se opakuje.
        """
        if not self.ib.isConnected():
            self.rtt_ms = None
            return None

        start = time.perf_counter()
        try:
            await asyncio.wait_for(self.ib.reqCurrentTimeAsync(), RTT_TIMEOUT_SEC)
        except Exception:
            self.rtt_ms = None
            return None

        self.rtt_ms = (time.perf_counter() - start) * 1000
        return self.rtt_ms

    def quotes_age(self) -> float | None:
        """
        Stáří tržních dat v sekundách - kolik uplynulo od nejčerstvější
        kotace napříč všemi odebíranými kontrakty.

        Odpovídá na otázku „teče proud dat?". Bere se nejnovější čas, ne
        nejstarší: jednotlivá nelikvidní opce se aktualizuje zřídka i při
        zcela zdravém spojení, kdežto stojící maximum znamená, že nepřichází
        nic. Mimo obchodní hodiny proto hodnota přirozeně roste.

        None znamená, že se nic neodebírá nebo že žádný ticker zatím čas
        nemá - tedy že se není z čeho ptát.
        """
        casy = [t.time for t in self._tickers.values() if t.time is not None]
        if not casy:
            return None

        nejnovejsi = max(casy)
        # ib_async dodává časy v UTC s časovou zónou; testovací náhrady je
        # mívají bez ní, proto se „teď" bere ve stejné podobě jako kotace
        ted = datetime.now(nejnovejsi.tzinfo)
        # Hodiny TWS mohou být napřed - záporné stáří by mátlo víc než nula
        return max(0.0, (ted - nejnovejsi).total_seconds())

    # ------------------------------------------------------------------
    # Účet
    # ------------------------------------------------------------------

    async def _request(self, request: Awaitable[Any], popis: str) -> Any | None:
        """
        Počká na odpověď dotazu do TWS nejvýš REQUEST_TIMEOUT_SEC.

        request - čekatelný dotaz ib_async (například reqPositionsAsync())
        popis   - co se načítá, pro hlášku v logu ("Pozice", ...)

        Vrací odpověď dotazu (seznam, i prázdný), nebo None, pokud nedorazila;
        chybu i vypršení lhůty zaloguje.
        """
        try:
            return await asyncio.wait_for(request, REQUEST_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            log.warning("%s: TWS neodpověděl do %g s.", popis, REQUEST_TIMEOUT_SEC)
        except Exception:
            log.exception("%s se nepodařilo z TWS načíst.", popis)
        return None

    async def _required(self, request: Awaitable[Any], popis: str) -> Any:
        """
        Jako _request, ale bez odpovědi nelze pokračovat: vypršení lhůty
        vyhodí TimeoutError se srozumitelným textem (volající hlášky
        zobrazují obchodníkovi) a ostatní chyby projdou beze změny.
        """
        try:
            return await asyncio.wait_for(request, REQUEST_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            raise TimeoutError(f"{popis}: TWS neodpověděl do {REQUEST_TIMEOUT_SEC:g} s.") from None

    async def net_liquidation(self) -> float | None:
        """Vrátí aktuální NetLiquidation účtu z TWS, nebo None při nedostupnosti."""
        # Bez spojení s IBKR by TWS souhrn účtu nevydal a dotaz by jen čekal
        if not self.connected or not self.ibkr_connected:
            return None
        values = await self._request(self.ib.accountSummaryAsync(self.account), "Souhrn účtu")
        if values is None:
            return None

        for v in values:
            if v.tag == "NetLiquidation":
                try:
                    return float(v.value)
                except ValueError:
                    return None
        return None

    # ------------------------------------------------------------------
    # Kontrakty
    # ------------------------------------------------------------------

    async def qualify_stock(self, symbol: str) -> Contract:
        """Doplní identifikátory akciového kontraktu podle tickeru."""
        stock = Stock(symbol.upper().strip(), self.cfg.trading.exchange, self.cfg.trading.currency)
        qualified = await self._required(
            self.ib.qualifyContractsAsync(stock), f"Ověření tickeru {symbol}"
        )
        if not qualified or qualified[0] is None:
            raise ValueError(f"Ticker '{symbol}' se nepodařilo najít v TWS.")
        return qualified[0]

    async def option_chain(self, underlying: Contract) -> Any:
        """
        Načte parametry opčního řetězce pro podklad (expirace a strike ceny).
        Výsledek se kešuje, protože se v průběhu dne nemění.
        """
        cache_key = f"{underlying.symbol}:{underlying.conId}"
        if cache_key in self._chain_cache:
            return self._chain_cache[cache_key]

        chains = await self._required(
            self.ib.reqSecDefOptParamsAsync(
                underlying.symbol, "", underlying.secType, underlying.conId
            ),
            f"Opční řetězec {underlying.symbol}",
        )
        if not chains:
            raise ValueError(f"Pro ticker '{underlying.symbol}' nejsou dostupné opce.")

        # Preferuje se řetězec na SMART s obchodní třídou shodnou s tickerem (standardní opce)
        preferred = [c for c in chains if c.exchange == "SMART" and c.tradingClass == underlying.symbol]
        if not preferred:
            preferred = [c for c in chains if c.exchange == "SMART"]
        if not preferred:
            preferred = chains

        chain = max(preferred, key=lambda c: len(c.expirations))
        self._chain_cache[cache_key] = chain
        return chain

    async def qualify_option(
        self, symbol: str, expiration: str, strike: float, right: str, trading_class: str = ""
    ) -> tuple[Contract, ContractDetails]:
        """
        Sestaví a ověří opční kontrakt, vrátí kontrakt včetně detailů
        (kvůli minimálnímu tiku pro zaokrouhlování limitních cen).
        """
        option = Option(
            symbol=symbol,
            lastTradeDateOrContractMonth=expiration,
            strike=strike,
            right=right,
            exchange=self.cfg.trading.exchange,
            currency=self.cfg.trading.currency,
        )
        if trading_class:
            option.tradingClass = trading_class

        details = await self._required(
            self.ib.reqContractDetailsAsync(option), f"Ověření opce {symbol}"
        )
        if not details:
            raise ValueError(
                f"Opční kontrakt {symbol} {expiration} {right} {strike:g} není v TWS dostupný."
            )
        # Při více variantách se vybírá ta s nejmenším multiplikátorem (standardní kontrakt)
        detail = min(details, key=lambda d: float(d.contract.multiplier or 100))
        return detail.contract, detail

    # ------------------------------------------------------------------
    # Tržní data
    # ------------------------------------------------------------------

    def subscribe(self, contract: Contract) -> Ticker:
        """
        Zahájí (nebo znovu použije) odběr tržních dat kontraktu.
        Počítadlo odběratelů zajišťuje, že se data zruší až po posledním flow.
        """
        conid = contract.conId
        if conid in self._tickers:
            self._subscribers[conid] = self._subscribers.get(conid, 0) + 1
            return self._tickers[conid]

        ticker = self.ib.reqMktData(contract, "", False, False)
        self._tickers[conid] = ticker
        self._subscribers[conid] = 1
        return ticker

    def unsubscribe(self, contract: Contract | None) -> None:
        """Sníží počet odběratelů kontraktu a při nule zruší odběr dat."""
        if contract is None:
            return
        conid = contract.conId
        if conid not in self._subscribers:
            return

        self._subscribers[conid] -= 1
        if self._subscribers[conid] <= 0:
            self._cancel_ticker(conid)

    def _cancel_ticker(self, conid: int) -> None:
        """Zruší odběr tržních dat daného kontraktu."""
        ticker = self._tickers.pop(conid, None)
        self._subscribers.pop(conid, None)
        if ticker is None or not self.ib.isConnected():
            return
        try:
            self.ib.cancelMktData(ticker.contract)
        except Exception:
            log.exception("Nepodařilo se zrušit odběr tržních dat conId=%s.", conid)

    def ticker(self, contract: Contract | None) -> Ticker | None:
        """Vrátí odebíranou strukturu s cenami daného kontraktu."""
        if contract is None:
            return None
        return self._tickers.get(contract.conId)

    def underlying_price(self, contract: Contract | None) -> float | None:
        """
        Aktuální cena podkladu.
        Přednost má poslední obchod, následuje střed trhu a nakonec závěrečná cena.
        """
        ticker = self.ticker(contract)
        if ticker is None:
            return None

        # midpoint() a marketPrice() jsou metody, markPrice je datové pole
        for candidate in (ticker.last, ticker.midpoint(), ticker.markPrice, ticker.close):
            price = valid_price(candidate)
            if price is not None:
                return price
        return None

    async def minute_bars(self, contract: Contract, since: datetime) -> list[BarData]:
        """
        Minutové svíčky (TRADES) kontraktu od zadaného okamžiku do teď,
        včetně obchodů mimo běžné obchodní hodiny - tedy overnight seance
        i pre-marketu. Slouží kontrole, zda podklad už překročil vstup.

        Okamžik `since` musí mít časovou zónu. Výsledek se pro dvojici
        (ticker, začátek) krátce drží v paměti (BARS_CACHE_SEC): dávka
        z dialogu se na tentýž podklad ptá několikrát za sebou a TWS shodné
        historické dotazy do 15 s odmítá jako porušení pacingu. Prošlý
        záznam se při dalším dotazu nahradí, paměť tak neroste.
        """
        klic = (contract.symbol, since)
        ulozeno = self._bars_cache.get(klic)
        if ulozeno is not None and time.monotonic() - ulozeno[0] < BARS_CACHE_SEC:
            return ulozeno[1]
        self._bars_cache.pop(klic, None)
        bars = await self._request_minute_bars(contract, since)
        self._bars_cache[klic] = (time.monotonic(), bars)
        return bars

    async def _request_minute_bars(self, contract: Contract, since: datetime) -> list[BarData]:
        """
        Vlastní dotaz do TWS na minutové svíčky od `since` do teď.

        Délka dotazu se zadává v sekundách a TWS ji pro minutové svíčky
        přijme nejvýš jeden den; starší začátek se proto ořízne na 24 hodin.
        Svíčky před `since` (TWS vrací celé minuty a dotaz se zaokrouhluje
        nahoru) se odfiltrují; časy svíček přicházejí s UTC zónou.
        """
        ted = datetime.now(since.tzinfo)
        sekund = int((ted - since).total_seconds())
        # Aspoň jedna minuta, nejvýš den - jinak TWS dotaz odmítne
        sekund = max(60, min(sekund + 60, 86400))
        bars = await self.ib.reqHistoricalDataAsync(
            contract,
            endDateTime="",
            durationStr=f"{sekund} S",
            barSizeSetting="1 min",
            whatToShow="TRADES",
            useRTH=False,
            # 2 = časy svíček jako epocha, ib_async je vrací s UTC zónou
            formatDate=2,
        )
        return [bar for bar in bars or [] if bar.date >= since]

    def option_quotes(self, contract: Contract | None) -> tuple[float | None, float | None, float | None]:
        """Vrátí trojici (bid, ask, delta) opčního kontraktu z odebíraných dat."""
        ticker = self.ticker(contract)
        if ticker is None:
            return None, None, None

        bid = valid_price(ticker.bid)
        ask = valid_price(ticker.ask)

        # Delta z modelu TWS, při nedostupnosti z posledního obchodu nebo kotací
        delta = None
        for greeks in (ticker.modelGreeks, ticker.lastGreeks, ticker.bidGreeks, ticker.askGreeks):
            if greeks is not None and greeks.delta is not None and math.isfinite(greeks.delta):
                delta = float(greeks.delta)
                break

        return bid, ask, delta

    def option_price(self, contract: Contract | None) -> tuple[float | None, str]:
        """
        Nejlepší dostupná cena opce pro model (implikovaná volatilita) a její zdroj.

        Pořadí: střed BID/ASK, jedna strana kotace, poslední obchod (last),
        závěrečná cena (close). Last a close mohou být staré, ale pořád jde
        o cenu této konkrétní opce - model z ní zachová tvar (gamma, časovou
        hodnotu), zatímco lineární odhad přes deltu ho ignoruje. Bez jakékoliv
        ceny vrací (None, "").
        """
        ticker = self.ticker(contract)
        if ticker is None:
            return None, ""

        bid = valid_price(ticker.bid)
        ask = valid_price(ticker.ask)
        if bid is not None and ask is not None:
            return (bid + ask) / 2.0, "BID/ASK"
        if ask is not None:
            return ask, "ASK"
        if bid is not None:
            return bid, "BID"

        last = valid_price(ticker.last)
        if last is not None:
            return last, "last"
        close = valid_price(ticker.close)
        if close is not None:
            return close, "close"
        return None, ""

    async def wait_for_quotes(
        self, contract: Contract, timeout: float, quotes_grace: float = 0.0
    ) -> None:
        """
        Počká, než TWS pošle první použitelná data kontraktu.

        Vrací ihned, jakmile jsou k dispozici obě strany kotace (BID i ASK).
        Dorazí-li nejdřív jen jiná cena (jedna strana kotace, poslední obchod,
        typicky závěrečná cena), čeká se ještě quotes_grace sekund, aby úplné
        kotace dostaly šanci - bez toho by se model počítal ze závěrečné ceny
        jen proto, že se četlo o zlomek sekundy dřív.
        Po vypršení časového limitu se pokračuje i bez dat. Odklad se u téhož
        kontraktu čeká jen jednou - TWS úplné kotace buď posílá, nebo neposílá,
        a opakovaná příprava zadání by jinak čekala pokaždé znovu.
        """
        conid = getattr(contract, "conId", 0)
        if conid in self._quotes_grace_done:
            quotes_grace = 0.0

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        prvni_cena: float | None = None
        while loop.time() < deadline:
            ticker = self.ticker(contract)
            if ticker is not None:
                if valid_price(ticker.bid) is not None and valid_price(ticker.ask) is not None:
                    return
                # Jakákoliv jiná použitelná cena - čeká se ještě odklad na úplné kotace
                if any(
                    valid_price(v) is not None
                    for v in (ticker.bid, ticker.ask, ticker.last, ticker.close)
                ):
                    if prvni_cena is None:
                        prvni_cena = loop.time()
                    if loop.time() - prvni_cena >= quotes_grace:
                        if conid:
                            self._quotes_grace_done.add(conid)
                        return
            await asyncio.sleep(0.2)

    # ------------------------------------------------------------------
    # Příkazy
    # ------------------------------------------------------------------

    def price_condition(self, conid: int, is_more: bool, price: float) -> PriceCondition:
        """
        Sestaví cenovou podmínku na podkladovém aktivu.
        is_more = True znamená 'cena podkladu je vyšší nebo rovna zadané hodnotě'.
        """
        return PriceCondition(
            conId=conid,
            exch=self.cfg.trading.exchange,
            isMore=is_more,
            price=price,
            triggerMethod=self.cfg.trading.trigger_method,
        )

    def build_entry_order(
        self,
        quantity: int,
        limit_price: float | None,
        conditions: list[PriceCondition],
        ref: str = "",
    ) -> Order:
        """
        Sestaví nákupní příkaz s cenovou podmínkou na podkladu.
        Bez limitní ceny vznikne tržní příkaz, jinak limitní.
        """
        trading = self.cfg.trading
        if limit_price is None:
            order = MarketOrder("BUY", quantity)
        else:
            order = LimitOrder("BUY", quantity, limit_price)

        order.tif = trading.tif
        order.outsideRth = trading.outside_rth
        order.conditions = list(conditions)
        # False = podmínky spouští odeslání příkazu (nikoliv jeho zrušení)
        order.conditionsCancelOrder = False
        order.conditionsIgnoreRth = trading.outside_rth
        if ref:
            order.orderRef = ref
        if self.account:
            order.account = self.account
        return order

    def _finish_sell_order(self, order: Order, ref: str, oca_group: str) -> Order:
        """
        Doplní prodejnímu příkazu společné atributy: platnost, účet, značku
        a případnou OCA skupinu. Příkazy ve stejné OCA skupině TWS sama
        váže dohromady - vyplnění jednoho zmenší či zruší ostatní, a to
        i kdyby aplikace zrovna neběžela.
        """
        trading = self.cfg.trading
        order.tif = trading.tif
        order.outsideRth = trading.outside_rth
        if ref:
            order.orderRef = ref
        if oca_group:
            order.ocaGroup = oca_group
            order.ocaType = OCA_TYPE_REDUCE_WITH_BLOCK
        if self.account:
            order.account = self.account
        return order

    def build_exit_order(
        self,
        quantity: int,
        limit_price: float | None,
        conditions: list[PriceCondition],
        ref: str = "",
        oca_group: str = "",
    ) -> Order:
        """
        Sestaví prodejní příkaz s cenovými podmínkami na podkladu.
        S oběma podmínkami (PT i SL) jde o jediný příkaz pokrývající celý
        výstup; s jedinou podmínkou o jednu ze dvou částí výstupu, kdy
        druhou hlídá příkaz přímo na cenu opce.
        Podmínky jsou spojeny logickým OR - stačí splnit jednu z nich.
        """
        trading = self.cfg.trading
        if trading.exit_order_type == "MKT" or limit_price is None:
            order = MarketOrder("SELL", quantity)
        else:
            order = LimitOrder("SELL", quantity, limit_price)

        order.conditions = self.prepare_conditions(conditions)
        order.conditionsCancelOrder = False
        order.conditionsIgnoreRth = trading.outside_rth
        return self._finish_sell_order(order, ref, oca_group)

    @staticmethod
    def prepare_conditions(conditions: list[PriceCondition]) -> list[PriceCondition]:
        """
        Nastaví spojky podmínek tak, aby stačilo splnit kteroukoliv z nich.

        Spojka uložená v podmínce ji váže k NÁSLEDUJÍCÍ podmínce, nikoliv
        k předchozí. Proto nesou všechny kromě poslední 'o' (OR); u poslední
        se spojka již neuplatní. Ověřeno proti TWS: opačné pořadí vede
        k AND a příkaz se nikdy nespustí.
        """
        prepared: list[PriceCondition] = []
        posledni = len(conditions) - 1
        for index, cond in enumerate(conditions):
            cond.conjunction = "a" if index == posledni else "o"
            prepared.append(cond)
        return prepared

    def build_limit_sell_order(
        self, quantity: int, limit_price: float, ref: str = "", oca_group: str = ""
    ) -> Order:
        """
        Limitní prodejní příkaz přímo na cenu opce - realizuje PT zadané
        ziskem v USD na kontrakt. Bez podmínek na podkladu.
        """
        order = LimitOrder("SELL", quantity, limit_price)
        return self._finish_sell_order(order, ref, oca_group)

    def build_stop_sell_order(
        self, quantity: int, stop_price: float, ref: str = "", oca_group: str = ""
    ) -> Order:
        """
        Stop-market prodejní příkaz přímo na cenu opce - realizuje SL zadaný
        ztrátou v USD na kontrakt. Po dosažení stop ceny se prodá trhem.
        """
        order = StopOrder("SELL", quantity, stop_price)
        return self._finish_sell_order(order, ref, oca_group)

    async def app_trades(self) -> dict[str, Trade] | None:
        """
        Vrátí příkazy založené touto aplikací, klíčované značkou z orderRef.
        Používá se po restartu k dohledání příkazů, které v TWS zůstaly.

        Načítají se i dokončené příkazy - podle vyplněného nákupu aplikace pozná,
        že jí patří otevřená pozice, ke které se má doplnit zajištění.

        None znamená, že TWS příkazy nevydal. Neúplný seznam by obnova
        vyložila jako chybějící příkazy, proto se nevrací ani jeho část.
        """
        # Oba seznamy mají v ib_async vlastní klíč požadavku, takže se mohou
        # stahovat souběžně. apiOnly=False vrací i příkazy zadané ručně
        # v TWS; filtruje se dále podle značky
        otevrene, dokoncene = await asyncio.gather(
            self._request(self.ib.reqAllOpenOrdersAsync(), "Otevřené příkazy"),
            self._request(self.ib.reqCompletedOrdersAsync(False), "Dokončené příkazy"),
        )
        if otevrene is None or dokoncene is None:
            return None

        nalezene: dict[str, Trade] = {}
        for trade in self.ib.trades():
            ref = trade.order.orderRef or ""
            if parse_order_ref(ref) is None:
                continue
            # Pod jednou značkou může být více záznamů; přednost má vyplněný příkaz
            drivejsi = nalezene.get(ref)
            if drivejsi is not None and reported_filled_quantity(
                drivejsi
            ) >= reported_filled_quantity(trade):
                continue
            nalezene[ref] = trade
        return nalezene

    def _raw_fills(self) -> list[Fill]:
        """
        Vyplnění příkazů, o kterých spojení ví.

        Po navázání spojení si ib_async vyžádá exekuce celého obchodního dne,
        takže seznam obsahuje i vyplnění z doby před startem aplikace.
        Vyčleněno do vlastní metody kvůli testům, které TWS nahrazují.
        """
        return list(self.ib.fills())

    def commissions(self) -> dict[str, dict[str, tuple[str, float]]]:
        """
        Provize skutečně účtované TWS, roztříděné podle obchodů aplikace.

        Vrací identifikátor obchodu -> {execId: (druh příkazu, provize v USD)}.
        Druh je poslední část značky orderRef ('entry', 'exit', 'runner', ...),
        podle níž se odliší provize za nákup od provizí za prodeje. Klíčem je
        identifikátor exekuce, takže opakované načtení téhož vyplnění hodnotu
        jen přepíše. Cizí příkazy se přeskakují.

        Zpráva o provizi dorazí z TWS až krátce po vyplnění; do té doby je
        v reportu nula a záznam se sem nedostane.
        """
        nalezene: dict[str, dict[str, tuple[str, float]]] = {}
        for fill in self._raw_fills():
            rozklad = parse_order_ref(fill.execution.orderRef or "")
            if rozklad is None:
                continue
            # Provize i poplatky (ib_async 3 je vede jako commissionAndFees,
            # Decimal). Před doručením zprávy o provizi je hodnota None, resp.
            # nulová, a neznámá provize nemá hodnotu - vše se zahazuje
            castka = to_float(fill.commissionReport.commissionAndFees)
            if not castka:
                continue
            flow_id, druh = rozklad
            nalezene.setdefault(flow_id, {})[fill.execution.execId] = (druh, castka)
        return nalezene

    async def positions(self) -> dict[int, PositionInfo] | None:
        """
        Vrátí držené opční pozice podle conId kontraktu.

        None znamená, že pozice nejsou známé - TWS nemá spojení s IBKR,
        neodpověděl včas, nebo dotaz selhal. Prázdný slovník by naopak
        tvrdil, že účet nic nedrží.
        """
        # Bez spojení s IBKR TWS pozice nevydá (odpoví jen informací 2151)
        if not self.ibkr_connected:
            return None
        if await self._request(self.ib.reqPositionsAsync(), "Pozice") is None:
            return None
        # Velikost pozice přichází jako Decimal (nevyplněná jako None),
        # aplikace s ní počítá ve float; nulové a neznámé pozice se vynechají
        return {
            p.contract.conId: PositionInfo(
                conid=p.contract.conId,
                quantity=velikost,
                label=p.contract.localSymbol or p.contract.symbol,
                symbol=p.contract.symbol,
            )
            for p in self.ib.positions()
            if p.contract.secType == "OPT" and (velikost := to_float(p.position))
        }

    def market_sell_order(self, quantity: int, ref: str = "") -> Order:
        """Prodejní příkaz bez podmínek - okamžité uzavření pozice."""
        order = MarketOrder("SELL", quantity)
        # Tržní příkaz má projít okamžitě, GTC z konfigurace u něj nemá smysl.
        # TWS (přinejmenším demo) navíc GTC MKT drží ve stavu PreSubmitted
        # a nevyplní ho; s platností DAY se provádí ihned.
        order.tif = "DAY"
        order.outsideRth = self.cfg.trading.outside_rth
        if ref:
            order.orderRef = ref
        if self.account:
            order.account = self.account
        return order

    def place(self, contract: Contract, order: Order) -> Trade:
        """
        Odešle příkaz do TWS a vrátí objekt sledující jeho stav.
        Nový příkaz i úprava (odeslání se stejným orderId) jsou pro IBKR
        jedna zpráva a obojí se započte do Order Efficiency Ratio.
        """
        trade = self._submit(contract, order)
        self.oer.record_message()
        return trade

    def _submit(self, contract: Contract, order: Order) -> Trade:
        """Vlastní odeslání příkazu do TWS - vyčleněno kvůli testům."""
        return self.ib.placeOrder(contract, order)

    def cancel(self, trade: Trade | None) -> None:
        """Zruší dříve zadaný příkaz, pokud je ještě aktivní."""
        if trade is None or not self.connected:
            return
        # Ruší se jen příkaz, který je v TWS stále aktivní. Vyplněný, již zrušený
        # i rušený příkaz TWS odmítá hlášením, které vyskočí uživateli na obrazovku.
        if trade.orderStatus.status not in CANCELLABLE_ORDER_STATES:
            return
        try:
            self._submit_cancel(trade)
        except Exception:
            log.exception("Příkaz orderId=%s se nepodařilo zrušit.", trade.order.orderId)
            return
        # Zrušení je pro IBKR další zpráva, započte se do OER
        self.oer.record_message()

    def _submit_cancel(self, trade: Trade) -> None:
        """Vlastní odeslání zrušení do TWS - vyčleněno kvůli testům."""
        self.ib.cancelOrder(trade.order)
