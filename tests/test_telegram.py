"""Testy hlášení do Telegramu - stav účtu po rušení čekajících obchodů a kontrola uzavření."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.test_engine import ZakladTestu
from tws_opce.config import AppConfig, TelegramConfig, validate_config
from tws_opce.ib_service import PositionInfo
from tws_opce.models import FlowState
from tws_opce.telegram import TelegramNotifier


class ZakladTelegramu(ZakladTestu):
    """
    Engine se zapnutými hlášeními do Telegramu. Zprávy se místo odeslání
    jen sbírají do seznamu self.zpravy.
    """

    def setUp(self) -> None:
        super().setUp()
        self.cfg.telegram.bot_token = "123:ABC"
        self.cfg.telegram.telegram_chat_id = "42"
        self.cfg.telegram.publish_to_telegram = True
        self.zpravy: list[str] = []
        self.engine.telegram.send = self.zpravy.append

    async def otevrena_pozice(self):
        """Obchod s nakoupenou a zajištěnou pozicí, založený dopoledne."""
        self.podvrhni_cas_burzy(11, 0)
        flow = await self.zaloz_a_vypln()
        await self.engine._tick()
        self.assertFalse(flow.state.is_before_entry)
        self.assertTrue(flow.state.is_active)
        return flow


class TestBezOtevrenychOpci(ZakladTelegramu):
    """Hlášení po čase rušení čekajících obchodů, zda účet nedrží opce."""

    async def test_pred_casem_ruseni_se_nehlasi(self):
        self.podvrhni_cas_burzy(11, 59)
        await self.engine._tick()
        self.assertEqual(self.zpravy, [])

    async def test_bez_obchodu_hlasi_hned_a_jen_jednou(self):
        self.podvrhni_cas_burzy(12, 0)
        await self.engine._tick()
        await self.engine._tick()

        self.assertEqual(len(self.zpravy), 1)
        self.assertIn("bez otevřených opcí", self.zpravy[0])
        self.assertIn("Dnes žádný obchod nenakoupil", self.zpravy[0])

    async def test_v_patek_plati_patecni_cas(self):
        # 21. 8. 2026 je pátek, výchozí páteční čas rušení je 10:00
        self.podvrhni_cas_burzy(10, 5, den=21)
        await self.engine._tick()
        self.assertEqual(len(self.zpravy), 1)

    async def test_o_vikendu_se_nehlasi(self):
        # 22. 8. 2026 je sobota
        self.podvrhni_cas_burzy(12, 30, den=22)
        await self.engine._tick()
        self.assertEqual(self.zpravy, [])

    async def test_bezici_obchod_ohlasi_a_pocka_na_uzavreni(self):
        flow = await self.otevrena_pozice()

        self.podvrhni_cas_burzy(12, 0)
        await self.engine._tick()
        await self.engine._tick()
        # Zpráva o běžících obchodech odejde jen jednou
        self.assertEqual(len(self.zpravy), 1)
        self.assertIn("stále drží otevřené opce", self.zpravy[0])
        self.assertIn(flow.id, self.zpravy[0])

        flow.set_state(FlowState.CLOSED, "Uzavřeno na PT.")
        await self.engine._tick()
        self.assertEqual(len(self.zpravy), 2)
        self.assertIn("poslední obchod uzavřen", self.zpravy[1])

    async def test_pozice_mimo_aplikaci_brani_hlaseni(self):
        # Pozice mimo aplikaci se podvrhují přímo, kontrola účtu je vypnutá
        self.cfg.engine.unmanaged_check_sec = 0
        self.engine.unmanaged = {
            7: PositionInfo(conid=7, quantity=2, label="AAPL 260918C00240000", symbol="AAPL")
        }
        self.podvrhni_cas_burzy(12, 0)
        await self.engine._tick()
        self.assertIn("mimo aplikaci", self.zpravy[0])

        self.engine.unmanaged = {}
        await self.engine._tick()
        self.assertIn("poslední obchod uzavřen", self.zpravy[1])

    async def test_vypnuty_telegram_nehlasi(self):
        self.cfg.telegram.publish_to_telegram = False
        self.podvrhni_cas_burzy(12, 0)
        await self.engine._tick()
        self.assertEqual(self.zpravy, [])


class TestKontrolaUzavreni(ZakladTelegramu):
    """Kontrola před zavřením burzy, že automatické uzavření stihlo vše."""

    def setUp(self) -> None:
        super().setUp()
        self.engine.auto_close_on = True

    async def test_vse_uzavreno_posle_potvrzeni(self):
        self.podvrhni_cas_burzy(15, 55)
        self.engine._check_close_alarm()
        self.engine._check_close_alarm()

        self.assertEqual(len(self.zpravy), 1)
        self.assertIn("všechny pozice jsou uzavřené", self.zpravy[0])

    async def test_neuzavrena_pozice_hlasi_problem(self):
        flow = await self.otevrena_pozice()

        self.podvrhni_cas_burzy(15, 55)
        self.engine._check_close_alarm()

        self.assertEqual(len(self.zpravy), 1)
        self.assertIn("POZOR, PROBLÉM", self.zpravy[0])
        self.assertIn(flow.id, self.zpravy[0])

    async def test_bez_spojeni_hlasi_problem(self):
        self.engine._synced = False
        self.podvrhni_cas_burzy(15, 55)
        self.engine._check_close_alarm()
        self.assertIn("NEMÁ spojení s TWS", self.zpravy[0])

    async def test_pred_okamzikem_kontroly_ani_po_okne_nehlasi(self):
        self.podvrhni_cas_burzy(15, 54)
        self.engine._check_close_alarm()
        # Aplikace spuštěná až po zavření uzavírání nehlídala
        self.podvrhni_cas_burzy(16, 30)
        self.engine._check_close_alarm()
        self.assertEqual(self.zpravy, [])

    async def test_vypnute_uzavirani_se_nekontroluje(self):
        self.engine.auto_close_on = False
        self.podvrhni_cas_burzy(15, 55)
        self.engine._check_close_alarm()
        self.assertEqual(self.zpravy, [])


class TestTelegramNotifier(unittest.IsolatedAsyncioTestCase):
    """Doručení zpráv a hlášení chyb bez skutečného spojení s Telegramem."""

    def notifier(self, **zmeny) -> TelegramNotifier:
        """Notifikátor se zapnutou publikací; zmeny přepíší konfiguraci."""
        cfg = TelegramConfig(bot_token="123:ABC", telegram_chat_id=42, publish_to_telegram=True)
        for klic, hodnota in zmeny.items():
            setattr(cfg, klic, hodnota)
        self.chyby: list[str] = []
        return TelegramNotifier(cfg, on_error=self.chyby.append)

    async def test_test_bez_konfigurace_vrati_chybu(self):
        chyba = await self.notifier(bot_token="").send_test()
        self.assertIn("bot_token", chyba)

    async def test_test_funguje_i_s_vypnutou_publikaci(self):
        notifier = self.notifier(publish_to_telegram=False)
        odeslane: list[str] = []
        notifier._post = odeslane.append
        self.assertIsNone(await notifier.send_test())
        self.assertIn("VYPNUTÁ", odeslane[0])

    async def test_chyba_odeslani_se_ohlasi(self):
        notifier = self.notifier()

        def selhani(text: str) -> None:
            raise RuntimeError("chat not found")

        notifier._post = selhani
        await notifier._send_logged("ahoj")
        self.assertIn("chat not found", self.chyby[0])

    async def test_vypnuta_publikace_nic_neposila(self):
        notifier = self.notifier(publish_to_telegram=False)
        notifier._post = lambda text: self.fail("nemělo se posílat")
        notifier.send("ahoj")
        self.assertEqual(notifier._tasks, set())


class TestKonfiguraceTelegramu(unittest.TestCase):
    """Validace sekce telegram."""

    def test_zapnuta_publikace_vyzaduje_token_a_chat(self):
        cfg = AppConfig()
        cfg.telegram.publish_to_telegram = True
        with self.assertRaises(ValueError) as kontext:
            validate_config(cfg)
        self.assertIn("telegram.bot_token", str(kontext.exception))
        self.assertIn("telegram.telegram_chat_id", str(kontext.exception))

    def test_kontrola_musi_padnout_do_uzaviraciho_okna(self):
        cfg = AppConfig()
        cfg.telegram.bot_token = "123:ABC"
        cfg.telegram.telegram_chat_id = "42"
        cfg.telegram.publish_to_telegram = True
        cfg.telegram.close_alert_minutes_before = cfg.trading.auto_close_minutes_before
        with self.assertRaises(ValueError):
            validate_config(cfg)

        cfg.telegram.close_alert_minutes_before = 5
        validate_config(cfg)


if __name__ == "__main__":
    unittest.main()
