"""
Testy obnovy obchodů po restartu aplikace.

Ověřuje se, že se stav odvodí od skutečnosti v TWS (příkazy a pozice),
nikoliv od zápisu v uloženém souboru.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
import logging
import sys
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.fake_ib import OPTION_CONID
from tests.zaklad import ZakladSeStavem
from tws_opce import calc, store
from tws_opce.engine import FlowEngine
from tws_opce.ib_service import PositionInfo, order_ref
from tws_opce.models import FlowRequest, FlowState


class ZakladObnovy(ZakladSeStavem):
    """Engine s dočasným souborem stavu a vzorový restart."""

    async def zaloz_a_restartuj(self, priprav=None) -> FlowEngine:
        """
        Založí obchod, volitelně nad ním provede úpravy simulující běh,
        a vrátí nový engine, který stav obnovil ze souboru.
        """
        self.ib.price_underlying = 230.0
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0, quantity=2)
        )
        if priprav:
            await priprav(flow)

        # Nový engine sdílí náhradu TWS, takže vidí stejné příkazy i pozice
        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        return novy


class TestUlozeniStavu(ZakladObnovy):
    """Zápis stavu na disk."""

    async def test_zalozeny_obchod_se_ulozi(self):
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        ulozene = store.load(self.cfg.state.file)
        self.assertEqual(len(ulozene), 1)
        self.assertEqual(ulozene[0].symbol, "AAPL")
        self.assertEqual(ulozene[0].state, FlowState.ARMED)

    async def test_vypnute_ukladani_nic_nezapisuje(self):
        self.cfg.state.enabled = False
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.assertFalse(Path(self.cfg.state.file).exists())

    async def test_prikazy_nesou_znacku_aplikace(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.assertEqual(self.ib.placed[0].order.orderRef, order_ref(flow.id, "entry"))


class TestVyjimkySpreaduPoObnove(ZakladObnovy):
    """Výjimka z limitu spreadu pro levné opce se neukládá, bere se z konfigurace."""

    async def test_obnoveny_obchod_prevezme_vyjimku_z_konfigurace(self):
        # Mezi uložením a restartem se konfigurace změní - platit má ta nová
        async def zmen_konfiguraci(flow):
            self.cfg.trading.cheap_option_max_price = 0.50
            self.cfg.trading.cheap_option_max_spread_usd = 0.03

        novy = await self.zaloz_a_restartuj(zmen_konfiguraci)
        obnoveny = next(iter(novy.flows.values()))

        self.assertEqual(obnoveny.cheap_rule, calc.CheapOptionRule(0.50, 0.03))
        self.assertNotIn("cheap_rule", store.SAVED_FIELDS)


class TestUklidPriSelhaniZapisu(ZakladObnovy):
    """Neúspěšný zápis stavu nesmí zanechat rozepsaný dočasný soubor."""

    async def test_neserializovatelna_hodnota_neuklada_smeti(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        adresar = Path(self.cfg.state.file).parent
        puvodni = set(adresar.iterdir())

        # Hodnota, kterou json.dump neumí zapsat - výjimka padne uprostřed
        # zápisu, kdy dočasný soubor už na disku je
        flow.entry_commissions = {object(): 1.0}
        store.save([flow], self.cfg.state.file)

        # Zápis selhal, ale v adresáři nesmí zůstat nic navíc; funkce se
        # volá každý průchod smyčky, takže by se smetí rychle hromadilo
        self.assertEqual(set(adresar.iterdir()), puvodni)


class TestOchranaUlozenehoStavu(ZakladObnovy):
    """Uložený stav se nesmí ztratit dříve, než je načten."""

    async def test_udalost_pred_obnovou_stav_neprepise(self):
        # Obchod z předchozího běhu
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.assertEqual(len(store.load(self.cfg.state.file)), 1)

        # Nový běh aplikace zaloguje událost ještě před obnovou stavu
        novy = FlowEngine(self.cfg, self.ib)
        novy.log_event("Aplikace spuštěna, spojení s TWS navázáno.")

        # Uložený obchod musí zůstat na disku, jinak by se po restartu ztratil
        self.assertEqual(len(store.load(self.cfg.state.file)), 1)

        await novy.restore()
        self.assertEqual(len(novy.flows), 1)

    async def test_zmena_pred_obnovou_se_neuklada(self):
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        novy = FlowEngine(self.cfg, self.ib)
        # Průchod smyčkou před obnovou nesmí uložený stav přepsat
        await novy._tick()
        self.assertEqual(len(store.load(self.cfg.state.file)), 1)


class TestZnovupripojeni(ZakladObnovy):
    """Obnova při odpojení a opětovném připojení za běhu aplikace."""

    async def test_zadrzeny_obchod_po_restartu_dal_ceka_na_otevreni(self):
        # Obchod zadaný deset minut před otevřením burzy příkaz v TWS nemá
        pred_otevrenim = datetime(2026, 8, 19, 9, 20, tzinfo=ZoneInfo("America/New_York"))
        self.engine._exchange_now = lambda: pred_otevrenim
        self.ib.price_underlying = 230.0
        await self.engine.start_flow(
            FlowRequest(
                symbol="AAPL", entry_price=232.0, profit_target=235.0,
                refresh_after_open_sec=60,
            )
        )
        self.assertEqual(self.ib.placed, [])

        # Restart ho nesmí poslat do trhu jako ztracený příkaz - dál čeká
        novy = FlowEngine(self.cfg, self.ib)
        novy._exchange_now = lambda: pred_otevrenim
        await novy.restore()
        obnoveny = next(iter(novy.flows.values()))
        self.assertEqual(obnoveny.state, FlowState.WAITING_OPEN)
        self.assertTrue(obnoveny.hold_entry)
        self.assertIn("Obnoveno: Příkaz se zadá 60 s po otevření", obnoveny.message)
        await novy._tick()
        self.assertEqual(self.ib.placed, [])

    async def test_smazany_prikaz_se_po_pripojeni_zada_znovu(self):
        # Obchod běží, uživatel se odpojí a příkaz v TWS ručně smaže
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.assertEqual(flow.state, FlowState.ARMED)

        self.engine._synced = False          # simulace odpojení
        self.ib.cancel(flow.entry_trade)
        self.ib.placed.clear()

        # Po opětovném připojení se stav srovná se skutečností v TWS
        await self.engine.restore()
        self.assertEqual(flow.state, FlowState.NO_QUOTES)
        self.assertIn("bude zadán znovu", flow.message)

        # A smyčka příkaz vrátí do trhu
        await self.engine._tick()
        self.assertEqual(flow.state, FlowState.ARMED)
        self.assertEqual(self.ib.placed[-1].order.action, "BUY")

    async def test_ztrata_spojeni_shodi_priznak_sparovani(self):
        # Bez automatického připojování zůstane příznak shozený až do ruční obnovy
        self.cfg.connection.auto_reconnect = False
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.assertTrue(self.engine._synced)

        self.ib.connected_flag = False
        await self.engine._tick()
        self.assertFalse(self.engine._synced)

        # Ruční připojení tlačítkem v rozhraní pak obchody znovu spáruje
        self.ib.connected_flag = True
        await self.engine.restore()
        self.assertTrue(self.engine._synced)

    async def test_automaticke_pripojeni_obchody_sparuje(self):
        # Smyčka po obnovení spojení sama zajistí nové spárování
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.ib.connected_flag = False
        await self.engine._tick()

        self.assertTrue(self.engine._synced)
        self.assertEqual(flow.state, FlowState.ARMED)
        udalosti = " ".join(zprava for _, zprava in self.engine.events)
        self.assertIn("ověřuji stav obchodů v TWS", udalosti)

    async def test_opakovane_pripojeni_neduplikuje_obchody(self):
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        pocet = len(self.engine.flows)

        for _ in range(3):
            self.engine._synced = False
            await self.engine.restore()

        self.assertEqual(len(self.engine.flows), pocet)

    async def test_uzavirani_pozice_pokracuje_po_pripojeni(self):
        # Probíhající uzavírání se nesmí přepsat stavem odvozeným z TWS
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.ib.fill(flow.entry_trade, 1, 3.00)
        await self.engine._tick()
        await self.engine._tick()
        self.ib.held_positions[OPTION_CONID] = 1

        await self.engine.cancel_flow(flow.id, close_position=True)
        self.assertEqual(flow.state, FlowState.CLOSING)

        self.engine._synced = False
        await self.engine.restore()
        self.assertEqual(flow.state, FlowState.CLOSING)


class TestSoubehObnovy(ZakladObnovy):
    """Obnova a monitorovací smyčka si nesmí lézt do cesty."""

    async def test_behem_obnovy_se_nemonitoruje(self):
        # Smyčka pracující s příkazy z minulého spojení by stav rozhodila
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        pocet_pred = len(self.ib.placed)

        await self.engine._restore_lock.acquire()
        try:
            await self.engine._tick()
        finally:
            self.engine._restore_lock.release()

        # Průchod se přeskočil, nic se nezadalo ani nezrušilo
        self.assertEqual(len(self.ib.placed), pocet_pred)
        self.assertEqual(self.ib.cancelled, [])

    async def test_selhani_obnovy_je_videt_v_prubehu(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )

        # Ověření kontraktu v TWS selže
        async def selze(*args, **kwargs):
            raise RuntimeError("kontrakt se nepodařilo ověřit")

        self.ib.qualify_option = selze
        self.engine._synced = False
        await self.engine.restore()

        self.assertEqual(flow.state, FlowState.ERROR)
        udalosti = " ".join(zprava for _, zprava in self.engine.events)
        self.assertIn("obnova selhala", udalosti)
        self.assertIn(flow.id, udalosti)

    async def test_soubezne_volani_obnovy_probehne_jednou(self):
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.engine._synced = False

        # Dvě souběžná volání (tlačítko v rozhraní a smyčka) nesmí obnovu zdvojit
        await asyncio.gather(self.engine.restore(), self.engine.restore())

        obnoveni = sum(1 for _, z in self.engine.events if "obnoveno" in z)
        self.assertEqual(obnoveni, 1)


class TestPrevzetiPrikazu(ZakladObnovy):
    """Dohledání příkazů podle značky, když uložený stav chybí."""

    async def test_prikaz_bez_ulozeneho_stavu_se_prevezme(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0, quantity=2)
        )
        # Soubor se stavem se ztratil, příkaz v TWS zůstal
        Path(self.cfg.state.file).unlink()

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()

        self.assertEqual(len(novy.flows), 1)
        prevzaty = list(novy.flows.values())[0]
        self.assertEqual(prevzaty.id, flow.id)
        self.assertEqual(prevzaty.symbol, "AAPL")
        self.assertEqual(prevzaty.quantity, 2)
        # Vstupní cena se odvodí z cenové podmínky příkazu
        self.assertAlmostEqual(prevzaty.entry_price, 232.0)
        self.assertEqual(prevzaty.state, FlowState.ARMED)
        self.assertIn("dopočítané", prevzaty.message)

    async def test_prevzeti_pouzije_pt_a_sl_z_prodejniho_prikazu(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0, quantity=1)
        )
        # Obchod se nakoupil a má zadané zajištění
        self.ib.fill(flow.entry_trade, 1, 3.10)
        await self.engine._tick()
        await self.engine._tick()
        self.ib.held_positions[OPTION_CONID] = 1
        Path(self.cfg.state.file).unlink()

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()

        prevzaty = list(novy.flows.values())[0]
        # PT a SL se přečtou z podmínek prodejního příkazu, nedopočítávají se
        self.assertAlmostEqual(prevzaty.profit_target, 235.0)
        self.assertAlmostEqual(prevzaty.stop_loss, 229.0)
        self.assertNotIn("dopočítané", prevzaty.message)
        self.assertEqual(prevzaty.state, FlowState.EXIT_ARMED)

    async def test_pozice_bez_zajisteni_se_prevezme(self):
        # Nákup se vyplnil, aplikace spadla před zadáním zajištění a stav se ztratil
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0, quantity=2)
        )
        self.ib.fill(flow.entry_trade, 2, 3.10)
        self.ib.held_positions[OPTION_CONID] = 2
        Path(self.cfg.state.file).unlink()

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()

        self.assertEqual(len(novy.flows), 1)
        prevzaty = list(novy.flows.values())[0]
        self.assertEqual(prevzaty.state, FlowState.FILLED)
        self.assertEqual(prevzaty.filled_quantity, 2)

        # Zajištění se doplní hned v dalším průchodu smyčkou
        await novy._tick()
        self.assertEqual(prevzaty.state, FlowState.EXIT_ARMED)
        self.assertEqual(self.ib.placed[-1].order.action, "SELL")
        self.assertEqual(int(self.ib.placed[-1].order.totalQuantity), 2)

    async def test_pozice_bez_obchodu_vyvola_upozorneni(self):
        # Na účtu je opční pozice, ke které aplikace nemá obchod ani příkaz
        self.ib.held_positions[999999] = 3

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()

        udalosti = " ".join(zprava for _, zprava in novy.events)
        self.assertIn("POZOR", udalosti)
        self.assertIn("999999", udalosti)
        # Aplikace k cizí pozici sama nic nezadává
        self.assertEqual(novy.flows, {})

    async def test_rizena_pozice_upozorneni_nevyvola(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.ib.fill(flow.entry_trade, 1, 3.10)
        await self.engine._tick()
        await self.engine._tick()
        self.ib.held_positions[OPTION_CONID] = 1

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()

        udalosti = " ".join(zprava for _, zprava in novy.events)
        self.assertNotIn("POZOR", udalosti)

    async def test_pozice_bez_dozoru_se_hlida_prubezne(self):
        # Kontrola běží i za chodu, ne jen při startu
        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        self.assertEqual(novy.unmanaged, {})

        # Na účtu se objeví cizí pozice
        self.ib.held_positions[555555] = 2
        await novy._tick()

        self.assertIn(555555, novy.unmanaged)
        udalosti = " ".join(zprava for _, zprava in novy.events)
        self.assertIn("POZOR", udalosti)

    async def test_upozorneni_zmizi_po_uzavreni_pozice(self):
        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        self.ib.held_positions[555555] = 2
        await novy._tick()
        self.assertIn(555555, novy.unmanaged)

        # Pozice byla uzavřena, upozornění se přestane hlásit
        self.ib.held_positions.clear()
        novy._unmanaged_checked = 0.0
        await novy._tick()
        self.assertEqual(novy.unmanaged, {})

    async def test_rizena_pozice_se_nehlasi(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.ib.fill(flow.entry_trade, 1, 3.10)
        await self.engine._tick()
        await self.engine._tick()
        self.ib.held_positions[OPTION_CONID] = 1

        self.engine._unmanaged_checked = 0.0
        await self.engine._tick()
        self.assertEqual(self.engine.unmanaged, {})

    async def test_upozorneni_vysvetli_jiny_kontrakt_stejneho_tickeru(self):
        # Na tickeru běží obchod, ale pozice je na jiném strike - text to musí uvést
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        # Pozice na jiném kontraktu téhož tickeru (jiný conId, stejný symbol)
        self.ib.held_positions[OPTION_CONID + 1] = 1

        self.engine._unmanaged_checked = 0.0
        await self.engine._tick()

        udalosti = " ".join(zprava for _, zprava in self.engine.events)
        self.assertIn("POZOR", udalosti)
        self.assertIn("bez zajištění", udalosti)

    async def test_text_upozorneni_uvede_dotceny_obchod(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        info = PositionInfo(conid=123, quantity=1, label="AAPL 260819C00240000", symbol="AAPL")

        text = self.engine.unmanaged_text(info)
        self.assertIn("bez zajištění", text)
        self.assertIn(flow.id, text)
        self.assertIn("jiného kontraktu", text)

    async def test_text_upozorneni_bez_souvisejiciho_obchodu(self):
        info = PositionInfo(conid=123, quantity=2, label="TSLA 260819P00200000", symbol="TSLA")
        text = self.engine.unmanaged_text(info)
        self.assertIn("bez zajištění", text)
        self.assertNotIn("jiného kontraktu", text)

    async def test_cizi_prikazy_se_neprebiraji(self):
        # Příkaz bez značky aplikace (zadaný ručně v TWS) se ignoruje
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.ib.placed[0].order.orderRef = "rucni prikaz obchodnika"
        Path(self.cfg.state.file).unlink()

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        self.assertEqual(novy.flows, {})

    async def test_zruseny_prikaz_se_neprebira(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        self.ib.cancel(flow.entry_trade)
        Path(self.cfg.state.file).unlink()

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        self.assertEqual(novy.flows, {})


class TestZakladuCile(ZakladObnovy):
    """Původní cíl musí přežít restart, jinak se násobky řetězí."""

    async def test_puvodni_cil_se_uklada(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        await self.engine.change_profit_target(flow.id, 238.0)

        ulozeny = store.load(self.cfg.state.file)[0]
        # Uložený stav si pamatuje zadání, ne posunutý cíl
        self.assertAlmostEqual(ulozeny.original_profit_target, 235.0)
        self.assertAlmostEqual(ulozeny.profit_target, 238.0)

    async def test_nasobky_se_po_restartu_neretezi(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        await self.engine.change_profit_target(flow.id, 238.0)

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        obnoveny = novy.flows[flow.id]

        # Po obnově musí dvojnásobek dál znamenat 238, ne 244
        self.assertAlmostEqual(obnoveny.original_profit_target, 235.0)
        self.assertAlmostEqual(obnoveny.pt_multiple, 2.0)

        zaklad = obnoveny.original_profit_target
        dvojnasobek = obnoveny.entry_price + (zaklad - obnoveny.entry_price) * 2
        self.assertAlmostEqual(dvojnasobek, 238.0)

    async def test_stav_bez_puvodniho_cile_se_doplni(self):
        # Stav uložený starší verzí pole nezná
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        import json

        cesta = Path(self.cfg.state.file)
        obsah = json.loads(cesta.read_text(encoding="utf-8"))
        del obsah["flows"][0]["original_profit_target"]
        cesta.write_text(json.dumps(obsah), encoding="utf-8")

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        obnoveny = novy.flows[flow.id]

        self.assertAlmostEqual(obnoveny.original_profit_target, 235.0)
        self.assertAlmostEqual(obnoveny.pt_multiple, 1.0)

    async def test_obchod_s_poskozenymi_urovnemi_se_oznaci_za_chybny(self):
        # Stav uložený dřívější verzí mohl obsahovat cíl vyšplhaný do milionů
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        import json

        cesta = Path(self.cfg.state.file)
        obsah = json.loads(cesta.read_text(encoding="utf-8"))
        obsah["flows"][0]["profit_target"] = 51_898_915.0
        obsah["flows"][0]["original_profit_target"] = 51_898_915.0
        cesta.write_text(json.dumps(obsah), encoding="utf-8")

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        obnoveny = novy.flows[flow.id]

        self.assertEqual(obnoveny.state, FlowState.ERROR)
        self.assertIn("nesmyslné úrovně", obnoveny.message)

    async def test_nesmyslny_cil_se_odmitne(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        with self.assertRaises(ValueError) as ctx:
            await self.engine.change_profit_target(flow.id, 51_898_915.0)
        self.assertIn("nesmyslně daleko", str(ctx.exception))
        self.assertAlmostEqual(flow.profit_target, 235.0)


class TestObnovyRunneru(ZakladObnovy):
    """Runner musí přežít restart aplikace."""

    async def priprav_runner(self):
        """Založí nakoupený obchod se zapnutým runnerem."""
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0, quantity=3)
        )
        self.ib.fill(flow.entry_trade, 3, 3.00)
        await self.engine._tick()
        await self.engine._tick()
        await self.engine.set_runner(flow.id, 2.0)
        self.ib.held_positions[OPTION_CONID] = 3
        return flow

    async def test_runner_se_uklada_a_obnovi(self):
        flow = await self.priprav_runner()

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        obnoveny = novy.flows[flow.id]

        self.assertTrue(obnoveny.runner_active)
        self.assertAlmostEqual(obnoveny.runner_profit_target, 238.0)
        self.assertEqual(obnoveny.runner_quantity, 1)
        # Oba příkazy se dohledaly podle značek
        self.assertIsNotNone(obnoveny.exit_trade)
        self.assertIsNotNone(obnoveny.runner_trade)
        self.assertEqual(obnoveny.state, FlowState.EXIT_ARMED)

    async def test_obnoveny_runner_lze_zrusit(self):
        flow = await self.priprav_runner()

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        await novy.cancel_runner(flow.id)

        obnoveny = novy.flows[flow.id]
        self.assertFalse(obnoveny.runner_active)
        self.assertEqual(int(obnoveny.exit_trade.order.totalQuantity), 3)


class TestObnovaStavu(ZakladObnovy):
    """Odvození stavu obchodu ze skutečnosti v TWS."""

    async def test_cekajici_nakupni_prikaz(self):
        novy = await self.zaloz_a_restartuj()

        obnovene = list(novy.flows.values())[0]
        self.assertEqual(obnovene.state, FlowState.ARMED)
        self.assertIn("čeká v trhu", obnovene.message)
        self.assertIsNotNone(obnovene.entry_trade)

    async def test_drzena_pozice_se_zajistenim(self):
        async def priprav(flow):
            # Nákup se vyplnil a prodejní příkaz byl zadán
            self.ib.fill(flow.entry_trade, 2, 3.10)
            await self.engine._tick()
            await self.engine._tick()
            self.ib.held_positions[OPTION_CONID] = 2

        novy = await self.zaloz_a_restartuj(priprav)

        obnovene = list(novy.flows.values())[0]
        self.assertEqual(obnovene.state, FlowState.EXIT_ARMED)
        self.assertEqual(obnovene.filled_quantity, 2)
        self.assertIsNotNone(obnovene.exit_trade)

    async def test_pozice_bez_zajisteni_se_doplni(self):
        async def priprav(flow):
            # Nákup se vyplnil, ale prodejní příkaz zadán nebyl (pád aplikace)
            self.ib.fill(flow.entry_trade, 2, 3.10)
            self.ib.held_positions[OPTION_CONID] = 2

        novy = await self.zaloz_a_restartuj(priprav)
        obnovene = list(novy.flows.values())[0]

        self.assertEqual(obnovene.state, FlowState.FILLED)
        self.assertIn("zajištění se doplní", obnovene.message)

        # Monitorovací smyčka zajištění skutečně doplní
        pocet_pred = len(self.ib.placed)
        await novy._tick()
        self.assertEqual(obnovene.state, FlowState.EXIT_ARMED)
        self.assertEqual(len(self.ib.placed), pocet_pred + 1)
        self.assertEqual(self.ib.placed[-1].order.action, "SELL")

    async def test_pozice_uzavrena_behem_vypadku(self):
        async def priprav(flow):
            self.ib.fill(flow.entry_trade, 2, 3.00)
            await self.engine._tick()
            await self.engine._tick()
            # Prodej proběhl, pozice na účtu už není
            self.ib.fill(flow.exit_trade, 2, 4.00)

        novy = await self.zaloz_a_restartuj(priprav)
        obnovene = list(novy.flows.values())[0]

        self.assertEqual(obnovene.state, FlowState.CLOSED)
        self.assertIn("uzavřena během výpadku", obnovene.message)
        self.assertAlmostEqual(obnovene.exit_fill_price, 4.00)

    async def test_zmizely_nakupni_prikaz_se_zada_znovu(self):
        async def priprav(flow):
            # Příkaz byl mezitím z TWS pryč (například zrušen ručně)
            self.ib.cancel(flow.entry_trade)
            self.ib.placed.clear()

        novy = await self.zaloz_a_restartuj(priprav)
        obnovene = list(novy.flows.values())[0]

        self.assertEqual(obnovene.state, FlowState.NO_QUOTES)
        self.assertIn("bude zadán znovu", obnovene.message)

        # Smyčka příkaz vrátí do trhu
        await novy._tick()
        self.assertEqual(obnovene.state, FlowState.ARMED)
        self.assertEqual(self.ib.placed[-1].order.action, "BUY")

    async def test_nakoupeno_ale_bez_pozice_i_prikazu(self):
        async def priprav(flow):
            self.ib.fill(flow.entry_trade, 2, 3.10)
            await self.engine._tick()
            await self.engine._tick()
            # Pozice ani příkazy v TWS nejsou a prodej nebyl vyplněn
            self.ib.placed.clear()

        novy = await self.zaloz_a_restartuj(priprav)
        obnovene = list(novy.flows.values())[0]

        self.assertEqual(obnovene.state, FlowState.ERROR)
        self.assertIn("Zkontrolujte účet ručně", obnovene.message)

    async def test_ukoncene_obchody_zustavaji_v_prehledu(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0)
        )
        await self.engine.cancel_flow(flow.id)

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()

        obnovene = list(novy.flows.values())[0]
        self.assertEqual(obnovene.state, FlowState.CANCELLED)

    async def test_cislovani_pokracuje_po_obnove(self):
        novy = await self.zaloz_a_restartuj()
        puvodni_id = list(novy.flows.keys())[0]

        dalsi = await novy.start_flow(
            FlowRequest(symbol="MSFT", entry_price=232.0, profit_target=235.0)
        )
        self.assertNotEqual(dalsi.id, puvodni_id)
        self.assertEqual(dalsi.id, "MSFT-2")

    async def test_obnova_probehne_jen_jednou(self):
        novy = await self.zaloz_a_restartuj()
        pocet = len(novy.flows)
        await novy.restore()
        self.assertEqual(len(novy.flows), pocet)

    async def test_poskozeny_soubor_neshodi_aplikaci(self):
        Path(self.cfg.state.file).write_text("{tohle není platný JSON", encoding="utf-8")
        novy = FlowEngine(self.cfg, self.ib)
        # Chyba čtení se pouze zaloguje, proto se výpis pro přehlednost potlačuje
        logging.disable(logging.CRITICAL)
        try:
            await novy.restore()
        finally:
            logging.disable(logging.NOTSET)
        self.assertEqual(novy.flows, {})



class TestVlastnichKusu(ZakladObnovy):
    """Obnovený obchod si z pozice na účtu bere jen kusy, které sám koupil."""

    async def nakup(self, flow, kusy: int = 2) -> None:
        """Vyplní nákup obchodu a nechá smyčku zadat zajištění."""
        self.ib.fill(flow.entry_trade, kusy, 3.10)
        await self.engine._tick()
        await self.engine._tick()

    async def test_rucne_dokoupene_kusy_se_obchodu_nepripoctou(self):
        async def priprav(flow):
            await self.nakup(flow)
            # Obchodník dokoupil v TWS ručně 3 ks téhož kontraktu
            self.ib.held_positions[OPTION_CONID] = 5

        novy = await self.zaloz_a_restartuj(priprav)
        obnovene = list(novy.flows.values())[0]

        self.assertEqual(obnovene.state, FlowState.EXIT_ARMED)
        self.assertEqual(obnovene.filled_quantity, 2)
        # Ruční kusy se hlásí jako neřízené - jen ty navíc
        self.assertEqual(novy.unmanaged[OPTION_CONID].quantity, 3)
        udalosti = " ".join(zprava for _, zprava in novy.events)
        self.assertIn("3 ks navíc", udalosti)
        self.assertIn(obnovene.id, udalosti)

    async def test_prodej_behem_vypadku_snizi_drzene_mnozstvi(self):
        async def priprav(flow):
            await self.nakup(flow)
            # Během výpadku se jeden kus prodal ručně v TWS
            self.ib.held_positions[OPTION_CONID] = 1

        novy = await self.zaloz_a_restartuj(priprav)
        obnovene = list(novy.flows.values())[0]

        self.assertEqual(obnovene.filled_quantity, 1)
        self.assertEqual(novy.unmanaged, {})

    async def test_cekajici_nakup_si_cizi_pozici_neprivlastni(self):
        async def priprav(flow):
            # Nákup čeká v trhu, obchodník mezitím ručně koupil stejný kontrakt
            self.ib.held_positions[OPTION_CONID] = 2

        novy = await self.zaloz_a_restartuj(priprav)
        obnovene = list(novy.flows.values())[0]

        self.assertEqual(obnovene.state, FlowState.ARMED)
        self.assertEqual(obnovene.filled_quantity, 0)
        self.assertEqual(self.ib.cancelled, [])

    async def test_dokonceny_nakup_bez_stavu_vyplneni_se_pozna(self):
        async def priprav(flow):
            # Nákup se vyplnil během výpadku; TWS ho vrátí mezi dokončenými
            # příkazy, které nesou vyplněné množství jen v order.filledQuantity
            flow.entry_trade.orderStatus.status = "Filled"
            flow.entry_trade.order.filledQuantity = Decimal(2)
            self.ib.held_positions[OPTION_CONID] = 3

        novy = await self.zaloz_a_restartuj(priprav)
        obnovene = list(novy.flows.values())[0]

        self.assertEqual(obnovene.filled_quantity, 2)
        self.assertEqual(novy.unmanaged[OPTION_CONID].quantity, 1)

    async def test_dva_obchody_na_stejnem_kontraktu_si_pozici_rozdeli(self):
        prvni = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0, quantity=2)
        )
        druhy = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0, quantity=1)
        )
        self.ib.fill(prvni.entry_trade, 2, 3.10)
        self.ib.fill(druhy.entry_trade, 1, 3.10)
        await self.engine._tick()
        await self.engine._tick()
        self.ib.held_positions[OPTION_CONID] = 3

        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()

        self.assertEqual(novy.flows[prvni.id].filled_quantity, 2)
        self.assertEqual(novy.flows[druhy.id].filled_quantity, 1)
        self.assertEqual(novy.unmanaged, {})

    async def test_kusy_navic_se_hlidaji_prubezne(self):
        flow = await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0, quantity=2)
        )
        await self.nakup(flow)
        self.ib.held_positions[OPTION_CONID] = 2
        self.engine._unmanaged_checked = 0.0
        await self.engine._tick()
        self.assertEqual(self.engine.unmanaged, {})

        # Obchodník za běhu ručně dokoupí jeden kus téhož kontraktu
        self.ib.held_positions[OPTION_CONID] = 3
        self.engine._unmanaged_checked = 0.0
        await self.engine._tick()
        self.assertEqual(self.engine.unmanaged[OPTION_CONID].quantity, 1)

    async def test_vyplneni_nakupu_pred_zpracovanim_nehlasi_kusy_navic(self):
        # TWS zvýší pozici dřív, než aplikace vyplnění nákupu zpracuje
        await self.engine.start_flow(
            FlowRequest(symbol="AAPL", entry_price=232.0, profit_target=235.0, quantity=2)
        )
        self.ib.held_positions[OPTION_CONID] = 2
        pozice = await self.ib.positions()
        self.assertEqual(self.engine._unmanaged_positions(pozice), {})


class TestNedostupnychPozic(ZakladObnovy):
    """
    TWS pozice nevydá (výpadek spojení s IBKR, vypršení lhůty). Z chybějící
    odpovědi se nesmí vyvozovat, že účet nic nedrží.
    """

    async def test_obnova_bez_pozic_se_odlozi_a_zopakuje(self):
        async def priprav(flow):
            # Nakoupená a zajištěná pozice, restart ale přijde během výpadku
            self.ib.fill(flow.entry_trade, 2, 3.00)
            await self.engine._tick()
            await self.engine._tick()
            self.ib.held_positions[OPTION_CONID] = 2
            self.ib.positions_unavailable = True

        # Obnova nesmí obchod prohlásit za uzavřený - neobnoví nic
        novy = await self.zaloz_a_restartuj(priprav)
        self.assertEqual(novy.flows, {})
        self.assertFalse(novy._synced)

        # Smyčka obnovu zkouší znovu a do té doby obchody nemonitoruje;
        # neúspěch se do průběhu hlásí jen jednou
        self.assertFalse(await novy._tick())
        hlaseni = [z for _, z in novy.events if "obnova obchodů se zopakuje" in z]
        self.assertEqual(len(hlaseni), 1)

        # Pozice jsou zpět - smyčka obnovu dokončí sama
        self.ib.positions_unavailable = False
        self.assertTrue(await novy._tick())
        self.assertTrue(novy._synced)
        self.assertEqual(list(novy.flows.values())[0].state, FlowState.EXIT_ARMED)

    async def test_nedostupne_pozice_nezrusi_upozorneni(self):
        novy = FlowEngine(self.cfg, self.ib)
        await novy.restore()
        self.ib.held_positions[555555] = 2
        await novy._tick()
        self.assertIn(555555, novy.unmanaged)

        # Neznámé pozice nejsou důkaz, že cizí pozice zmizela
        self.ib.positions_unavailable = True
        novy._unmanaged_checked = 0.0
        await novy._tick()
        self.assertIn(555555, novy.unmanaged)


if __name__ == "__main__":
    unittest.main(verbosity=2)
