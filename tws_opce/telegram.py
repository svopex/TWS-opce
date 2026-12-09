"""
Odesílání hlášení do Telegramu přes Bot API.

Modul jen doručuje text - o tom, kdy a co hlásit, rozhoduje engine.
Odeslání běží ve vlákně mimo smyčku asyncio, takže pomalá nebo nedostupná
služba Telegramu nezdrží monitoring obchodů.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from .config import TelegramConfig

log = logging.getLogger(__name__)

# Adresa metody sendMessage; token bota je součástí cesty
SEND_MESSAGE_URL = "https://api.telegram.org/bot{token}/sendMessage"
# Jak dlouho nejvýš čekat na odpověď Telegramu
SEND_TIMEOUT_SEC = 10.0


class TelegramNotifier:
    """
    Posílá textové zprávy do jednoho chatu Telegramu.

    cfg      - sekce telegram z konfigurace (token bota, id chatu, zapnutí)
    on_error - volitelné zpětné volání s popisem chyby, kterým engine
               nepovedené odeslání promítne do provozního logu
    """

    def __init__(self, cfg: TelegramConfig, on_error: Callable[[str], None] | None = None) -> None:
        self.cfg = cfg
        self.on_error = on_error
        # Rozeslané úlohy se drží, dokud nedoběhnou - asyncio na úlohy drží
        # jen slabý odkaz a nedokončenou by jinak mohl uklidit garbage collector
        self._tasks: set[asyncio.Task] = set()

    @property
    def configured(self) -> bool:
        """Token bota i id chatu jsou vyplněné - zprávu je kam poslat."""
        return bool(self.cfg.token and self.cfg.chat_id)

    @property
    def enabled(self) -> bool:
        """Hlášení se posílají - publikace je zapnutá a známe bota i chat."""
        return bool(self.cfg.publish_to_telegram and self.configured)

    def send(self, text: str) -> None:
        """
        Odešle zprávu na pozadí a hned se vrátí (fire and forget).

        Při vypnutém Telegramu nedělá nic. Výsledek odeslání se jen loguje,
        volající na něj nečeká.
        """
        if not self.enabled:
            return
        task = asyncio.get_running_loop().create_task(self._send_logged(text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send_logged(self, text: str) -> None:
        """Doručí zprávu; chybu zaloguje a předá zpětnému volání on_error."""
        chyba = await self.deliver(text)
        if chyba is None:
            return
        popis = f"Telegram: zprávu se nepodařilo odeslat ({chyba})."
        log.warning(popis)
        if self.on_error is not None:
            self.on_error(popis)

    def status_text(self) -> str:
        """Stav napojení podle konfigurace - pro rozhraní i testovací zprávu."""
        if not self.configured:
            return "Nenastaveno - v config.yaml chybí telegram.bot_token nebo telegram.telegram_chat_id."
        if self.enabled:
            return f"Hlášení se posílají do chatu {self.cfg.chat_id}."
        return f"Hlášení jsou VYPNUTÁ (publish_to_telegram: false), chat {self.cfg.chat_id}."

    async def send_test(self) -> str | None:
        """
        Pošle testovací zprávu bez ohledu na publish_to_telegram.

        Slouží k ověření tokenu a id chatu ještě před zapnutím hlášení.
        Vrací None při úspěchu, jinak popis chyby pro rozhraní.
        """
        if not self.configured:
            return self.status_text()
        return await self.deliver(
            f"🔔 TWS opce: testovací zpráva - napojení na Telegram funguje.\n{self.status_text()}"
        )

    async def deliver(self, text: str) -> str | None:
        """
        Doručí zprávu bez ohledu na vypínač. Vrací None, nebo popis chyby.

        Chyby se nevyhazují - výpadek Telegramu nesmí shodit volajícího.
        """
        try:
            # Blokující HTTP požadavek běží ve vlákně, smyčka asyncio jede dál
            await asyncio.to_thread(self._post, text)
            return None
        except Exception as exc:
            return self._describe(exc)

    def _post(self, text: str) -> None:
        """
        Vlastní volání metody sendMessage - vyčleněno kvůli testům.

        Telegram odpovídá JSONem s klíčem "ok"; cokoliv jiného než ok=true
        se hlásí jako chyba i s popisem, který Telegram vrátil.
        """
        url = SEND_MESSAGE_URL.format(token=self.cfg.token)
        # Prostý text bez parse_mode - zprávy pak nevyžadují escapování znaků
        # jako _ nebo *, které se v názvech kontraktů běžně vyskytují
        data = urllib.parse.urlencode(
            {"chat_id": self.cfg.chat_id, "text": text}
        ).encode("utf-8")
        with urllib.request.urlopen(url, data=data, timeout=SEND_TIMEOUT_SEC) as odpoved:
            vysledek = json.loads(odpoved.read().decode("utf-8"))
        if not vysledek.get("ok"):
            raise RuntimeError(vysledek.get("description") or "Telegram odmítl zprávu")

    @staticmethod
    def _describe(exc: Exception) -> str:
        """
        Čitelný popis chyby odeslání bez tokenu bota.

        HTTP chyba nese v těle odpověď Telegramu s důvodem (např. "chat not
        found", "Unauthorized"), proto se z ní vytáhne. Text výjimky se
        nevypisuje celý - u chyb spojení by mohl obsahovat URL i s tokenem.
        """
        if isinstance(exc, urllib.error.HTTPError):
            try:
                telo = json.loads(exc.read().decode("utf-8"))
                return f"HTTP {exc.code}: {telo.get('description', exc.reason)}"
            except Exception:
                return f"HTTP {exc.code}: {exc.reason}"
        if isinstance(exc, urllib.error.URLError):
            return f"spojení selhalo: {exc.reason}"
        return str(exc) or type(exc).__name__
