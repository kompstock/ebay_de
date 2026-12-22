"""Testy bramek jakosci. Kazdy pilnuje bledu, ktory realnie wystapil."""
import os
import csv
import html
import json
import math
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# Testy nie czytaja przelacznika z config/warianty.json (plik wlasciciela) - patrz
# ustawienia_wariantow() w generate.py. Kto chce nowej sciezki, podaje --warianty.
os.environ.setdefault("EBAY_BEZ_WARIANTOW", "1")
# Fixture'y (feed, raport aktywnych, listy reczne) maja gole SKU niemieckich aukcji.
# Testy przypinaja wiec Niemcy bez sufiksu, niezaleznie od config/kraje/de.json -
# sufiks DE ma wlasne testy (SufiksNiemiec w test_generate.py).
os.environ.setdefault("EBAY_SUFIKSY_TESTOW", '{"de": ""}')

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "sample.xml"
RAPORT = ROOT / "tests" / "fixtures" / "aktywne.csv"
POLSKIE = set("ąćęłńóśźż")
csv.field_size_limit(10 ** 7)


GW_LISTA = ROOT / "tests" / "fixtures" / "gwarancja-24.csv"


def uruchom(tryb="pierwsze", feed=FIXTURE, raport=RAPORT, gw_lista=None):
    out = Path(tempfile.mkdtemp())
    polecenie = [sys.executable, str(ROOT / "src" / "generate.py"), "--tryb", tryb,
                 "--feed-file", str(feed), "--raport", str(raport), "--nbp-rate", "4.26",
                 "--min-produktow", "1", "--output-dir", str(out)]
    if gw_lista:
        polecenie += ["--gw-lista", str(gw_lista)]
    wynik = subprocess.run(polecenie, check=False, capture_output=True)
    # 0 = ok, 2 = blokada. Cokolwiek innego to wywrotka, ktora bez tej asercji
    # przechodzila niezauwazona: pliki sa juz na dysku, wiec testy czytajace
    # tylko raport nie widzialy roznicy. Tak uciekl UnicodeEncodeError na
    # wydruku raportu w konsoli Windows.
    if wynik.returncode not in (0, 2):
        raise AssertionError(f"generate.py wywrocil sie (kod {wynik.returncode}):\n"
                             + wynik.stderr.decode("utf-8", "replace")[-2000:])
    raport_json = json.loads((out / "generation-report.json").read_text(encoding="utf-8"))
    wiersze = []
    plik = out / "ebay-add.csv"
    if plik.exists():
        with plik.open(encoding="utf-8-sig") as uchwyt:
            rows = list(csv.reader(uchwyt, delimiter=";"))
        wiersze = [dict(zip(rows[1], r)) for r in rows[2:] if r]
    return wiersze, raport_json, out


class Wystawianie(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wiersze, cls.raport, cls.out = uruchom()

    def test_cos_wyszlo(self):
        powod = (f"\n  blokady: {self.raport.get('blokady')}"
                 f"\n  pominieto: {self.raport.get('pominieto')}"
                 f"\n  review: {(self.out / 'review.csv').read_text(encoding='utf-8-sig')[:600]}")
        self.assertTrue(self.raport["ok"], powod)
        self.assertGreater(self.raport["do_wystawienia"], 0, powod)

    def test_tytul_nie_klamie_o_systemie(self):
        """Sufiks tytulu musi wynikac z pola systemu, nie byc stala."""
        for w in self.wiersze:
            tytul, system = w["*Title"], w["C:Betriebssystem"]
            if "Win" in tytul:
                self.assertIn("Windows", system,
                              f"tytul obiecuje Windows, a system to {system!r}: {tytul}")
            if "macOS" in tytul:
                self.assertTrue(system.lower().startswith(("macos", "mac os")) or not system,
                                f"tytul obiecuje macOS, a system to {system!r}")

    def test_kategoria_wynika_z_typu_towaru(self):
        """Apple laptop -> 111422, pecet -> 179, reszta laptopow -> 177."""
        for w in self.wiersze:
            if w["C:Produktart"] == "Desktop":
                self.assertEqual(w["*Category"], "179")
            elif w["*C:Marke"] == "Apple":
                self.assertEqual(w["*Category"], "111422")
                self.assertEqual(w["C:Produktart"], "", "kategoria Apple nie ma aspektu Produktart")
            else:
                self.assertEqual(w["*Category"], "177")

    def test_cena_pokrywa_wysylke_i_oplaty(self):
        """Cena liczy sie od konca: ma oddac wartosc towaru PO VAT, oplatach
        i wysylce. Minimum, ktore musi byc prawda zawsze: sama wysylka plus
        oplaty nie moga zjesc calej ceny."""
        c = json.loads((ROOT / "config" / "settings.json").read_text(
            encoding="utf-8"))["cena"]
        zostaje = 1/(1 + c["vat_wzoru"]/100) - c["prowizja"] - c["ads"]
        for w in self.wiersze:
            cena = float(w["*StartPrice"])
            self.assertGreater(cena * zostaje, c["wysylka_eur"],
                               f"{w['CustomLabel']}: cena {cena} € nie pokrywa wysylki")

    def test_gpsr_kompletny(self):
        for w in self.wiersze:
            for pole in ("Manufacturer Name", "Manufacturer AddressLine1", "Manufacturer City",
                         "Manufacturer Country", "Manufacturer Email", "Responsible Person 1",
                         "Responsible Person 1 Type", "Responsible Person 1 City",
                         "Responsible Person 1 Country", "Responsible Person 1 Email"):
                self.assertTrue(w[pole], f"puste pole GPSR: {pole}")

    def test_opis_bez_polskiego(self):
        for w in self.wiersze:
            tekst = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", w["*Description"])
            tekst = html.unescape(re.sub(r"<[^>]+>", " ", tekst))
            self.assertFalse([c for c in tekst if c in POLSKIE])
            self.assertNotIn("{{", w["*Description"])
            self.assertNotIn("&amp;uuml;", w["*Description"])

    def test_klasa_stanu_nie_wycieka(self):
        for w in self.wiersze:
            self.assertNotIn("Klasse A", w["*Description"])
            self.assertNotIn("Klasa", w["*Description"])

    def test_tytul_do_80_znakow(self):
        for w in self.wiersze:
            self.assertLessEqual(len(w["*Title"]), 80)

    def test_aspekty_ze_slownika_kategorii(self):
        vocab = json.loads((ROOT / "config" / "ebay-vocab.json").read_text(encoding="utf-8"))
        scisle = {"Marke", "Bildschirmgröße", "Prozessor", "Serie", "Farbe", "Konnektivität",
                  "Besonderheiten", "Passend für", "Grafikprozessortyp", "Betriebssystem"}
        for w in self.wiersze:
            slownik = vocab["kategorie"][w["*Category"]]["aspekty"]
            for kolumna, wartosc in w.items():
                if not kolumna.startswith(("C:", "*C:")) or not wartosc:
                    continue
                aspekt = kolumna.split(":", 1)[1]
                if aspekt in scisle and aspekt in slownik:
                    for czesc in wartosc.split("|"):
                        self.assertIn(czesc, slownik[aspekt], f"{aspekt} = {czesc!r}")

    def test_pola_wymagane_niepuste(self):
        vocab = json.loads((ROOT / "config" / "ebay-vocab.json").read_text(encoding="utf-8"))
        for w in self.wiersze:
            for aspekt in vocab["kategorie"][w["*Category"]]["_wymagane"]:
                self.assertTrue(w.get(f"*C:{aspekt}") or w.get(f"C:{aspekt}"),
                                f"puste pole wymagane C:{aspekt}")


class KomputeryOsobnoOdLaptopow(unittest.TestCase):
    """Pecet i laptop nie moga sie gryzc: inny szablon, inne pola, inne aspekty.

    Fixture ma dwa prawdziwe komputery z feedu sklepowego - zwykly (SKU 3959)
    i All-in-One (SKU 4967), ktory ma zostac pominiety.
    """
    PECET = "3959"
    AIO = "4967"

    @classmethod
    def setUpClass(cls):
        cls.wiersze, cls.raport, cls.out = uruchom()
        cls.wg_sku = {w["CustomLabel"]: w for w in cls.wiersze}

    def pecet(self):
        self.assertIn(self.PECET, self.wg_sku,
                      f"pecet wypadl z CSV; pominieto: {self.raport.get('pominieto')}")
        return self.wg_sku[self.PECET]

    def opis(self, wiersz):
        tekst = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", wiersz["*Description"])
        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", tekst)))

    def test_pecet_trafia_do_csv(self):
        self.assertEqual(self.pecet()["*Category"], "179")

    def test_all_in_one_pominiety(self):
        self.assertNotIn(self.AIO, self.wg_sku, "All-in-One nie ma byc wystawiany")

    def test_pecet_nie_obiecuje_ekranu_ani_baterii(self):
        """Najdrozszy blad starego szablonu: 'Das Display misst  bei .' u kazdego peceta."""
        wiersz = self.pecet()
        tekst = self.opis(wiersz)
        self.assertNotIn("Das Display misst", tekst)
        self.assertNotRegex(tekst, r"\bAkku\b")
        self.assertEqual(wiersz["*C:Bildschirmgröße"], "")
        self.assertEqual(wiersz["C:Maximale Auflösung"], "")

    def test_pecet_nie_zaklada_wifi_i_mikrofonu(self):
        """Dla laptopa to zalozenia bezpieczne, dla peceta twierdzenia nieprawdziwe."""
        for cecha in ("Wi-Fi", "Bluetooth", "Eingebautes Mikrofon"):
            self.assertNotIn(cecha, self.pecet()["C:Besonderheiten"])

    def test_pecet_dostaje_wlasne_aspekty(self):
        wiersz = self.pecet()
        self.assertEqual(wiersz["C:Produktart"], "Desktop")
        self.assertTrue(wiersz["C:Formfaktor"], "pecet musi miec Formfaktor")

    def test_aliasy_pol_z_feedu_dzialaja(self):
        """Feed nazywa pola peceta inaczej. Puste tu = aliasy przestaly dzialac."""
        wiersz = self.pecet()
        self.assertTrue(wiersz["C:Betriebssystem"], "alias 'Zainstalowany System'")
        self.assertTrue(wiersz["C:Konnektivität"], "scalanie 'Złącza z tyłu'")
        self.assertIn("Win", wiersz["*Title"], "sufiks tytulu wymaga aliasu systemu")

    def test_ladegeraet_wynika_z_tresci_pola(self):
        """SKU 3959 ma 'Zasilacz z przewodem', wiec Ja. Liczy sie tresc, nie samo pole."""
        self.assertEqual(self.pecet()["C:Inklusive Ladegerät"], "Ja")

    def test_opis_peceta_nie_mowi_o_notebooku(self):
        """Wspolny slownik tlumaczy 'Zasilacz z przewodem' na 'Notebook, Netzteil mit
        Kabel'. W opisie peceta profil ma to nadpisac."""
        tekst = self.opis(self.pecet())
        self.assertIn("Business-Desktop-PC", tekst)
        self.assertNotIn("Notebook, Netzteil", tekst)

    def test_laptop_zostal_przy_swoim_szablonie(self):
        laptopy = [w for w in self.wiersze if w["C:Produktart"] != "Desktop"
                   and w["*C:Marke"] != "Apple"]
        self.assertTrue(laptopy)
        for w in laptopy:
            self.assertIn("Business-Notebook", self.opis(w))
            self.assertTrue(w["*C:Bildschirmgröße"], "laptop musi miec przekatna")


class NowyKomputer(unittest.TestCase):
    """Nowy zestaw skladany ma wlasny profil: inne ConditionID, opis i marka.

    Fixture ma prawdziwa oferte z feedu (SKU 10362, Logic, RTX 3050) - w tej samej
    kategorii XML co poleasingowe, wiec rozpoznaje ja wariant po polu kondycji.
    """
    NOWY = "10362"
    POLEASINGOWY = "3959"

    @classmethod
    def setUpClass(cls):
        cls.wiersze, cls.raport, cls.out = uruchom()
        cls.wg_sku = {w["CustomLabel"]: w for w in cls.wiersze}

    def nowy(self):
        self.assertIn(self.NOWY, self.wg_sku,
                      f"nowy komputer wypadl z CSV; pominieto: {self.raport.get('pominieto')}")
        return self.wg_sku[self.NOWY]

    def opis(self, wiersz):
        tekst = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", wiersz["*Description"])
        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", tekst)))

    def test_wariant_rozpoznany_po_kondycji(self):
        """Ta sama kategoria XML co poleasingowy, wiec kategoria go nie odrozni."""
        self.assertEqual(self.raport["produktow_z_zapasem_wg_typu"].get("Desktop-PC nowy"), 1)

    def test_nowy_ma_condition_neu(self):
        """Bez wlasnego ConditionID leciala by wartosc _brak = 3000 'Gebraucht'."""
        self.assertEqual(self.nowy()["*ConditionID"], "1000")
        self.assertEqual(self.wg_sku[self.POLEASINGOWY]["*ConditionID"], "3000",
                         "poleasingowy ma zostac na 3000")

    def test_opis_nowego_nie_mowi_o_poleasingowym(self):
        tekst = self.opis(self.nowy())
        self.assertNotIn("Leasingrückläufer aus", tekst)
        self.assertNotIn("Sichere Datenlöschung", tekst)
        self.assertNotIn("Vorbesitzer", tekst)
        self.assertIn("Neuware", tekst)

    def test_gpsr_wskazuje_na_producenta_zestawu(self):
        """Feed podaje 'Niezdefiniowany'. Kto sklada, ten jest producentem."""
        wiersz = self.nowy()
        self.assertIn("LOGIC CONCEPT", wiersz["Manufacturer Name"].upper())
        self.assertTrue(wiersz["Responsible Person 1"], "wymagana osoba odpowiedzialna w UE")
        self.assertEqual(wiersz["Manufacturer Country"], "PL")

    def test_marka_jest_ze_slownika_ebay(self):
        vocab = json.loads((ROOT / "config" / "ebay-vocab.json").read_text(encoding="utf-8"))
        marki = vocab["kategorie"]["179"]["aspekty"]["Marke"]
        self.assertIn(self.nowy()["*C:Marke"], marki)

    def test_oferta_glowna_zawsze_12_miesiecy(self):
        """Feed mowi przy tych zestawach '24 miesiace', ale oferta glowna i tak
        dostaje 12. Inaczej blizniak GW24 nie mialby czym sie roznic."""
        tekst = self.opis(self.nowy())
        self.assertIn("12 Monate Garantie", tekst)
        self.assertNotIn("24 Monate Garantie", tekst)
        self.assertEqual(self.nowy()["C:Herstellergarantie"], "",
                         "pole eBaya dotyczy gwarancji producenta, nasza jest sprzedawcy")

    def test_zdanie_wiodace_nie_jest_biurowe(self):
        tekst = self.opis(self.nowy())
        for biurowe in ("Online-Unterricht", "Word und Excel", "Videokonferenzen"):
            self.assertNotIn(biurowe, tekst)


class NowyTowar(unittest.TestCase):
    """Bramka dla typow, ktore wlasnego profilu dla nowego towaru jeszcze nie maja."""

    def generate(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        return generate

    def test_nowy_jest_blokowany_z_nazwanym_powodem(self):
        generate = self.generate()
        settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        blad = generate.blokada_nowego_towaru({"Kondycja sprzętu": "Nowy"}, settings)
        self.assertIn("nowy towar", blad)
        self.assertIn("Gebraucht", blad, "powod ma tlumaczyc, czym grozi wystawienie")

    def test_poleasingowy_przechodzi(self):
        generate = self.generate()
        settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        poleasingowy = {"Kondycja sprzętu": "[Klasa A] komputer poleasingowy, "
                                            "w 100% sprawny, przetestowany"}
        self.assertEqual(generate.blokada_nowego_towaru(poleasingowy, settings), "")

    def test_bramke_da_sie_wylaczyc(self):
        generate = self.generate()
        settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        settings["towar_nowy"]["blokuj"] = False
        self.assertEqual(generate.blokada_nowego_towaru({"Kondycja sprzętu": "Nowy"}, settings), "")


class FormatyAspektow(unittest.TestCase):
    """Aspekty przepadaly po cichu na formacie, nie na braku danych."""

    def generate(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        return generate

    def vocab(self, aspekt, kategoria="177"):
        vocab = json.loads((ROOT / "config" / "ebay-vocab.json").read_text(encoding="utf-8"))
        return vocab["kategorie"][kategoria]["aspekty"][aspekt]

    def test_taktowanie_ma_dwa_miejsca_po_przecinku(self):
        """Feed Allegro podaje '1.6', eBay zna tylko '1,60 GHz'. 716 ofert traci
        ten aspekt, jesli nie wyrownamy formatu."""
        generate = self.generate()
        dozwolone = self.vocab("Prozessorgeschwindigkeit")
        for surowe, oczekiwane in [("1.6", "1,60 GHz"), ("2.4", "2,40 GHz"),
                                   ("1.60", "1,60 GHz"), ("2,30", "2,30 GHz")]:
            wynik = generate.base_clock(surowe)
            self.assertEqual(wynik, oczekiwane)
            self.assertIn(wynik, dozwolone, f"{wynik} musi byc w slowniku eBaya")

    def test_pojemnosc_w_zapisie_ebaya(self):
        generate = self.generate()
        dozwolone = self.vocab("Festplattenkapazität")
        self.assertEqual(generate.clean_capacity("1000GB"), "1 TB")
        self.assertEqual(generate.clean_capacity("2000 GB"), "2 TB")
        self.assertEqual(generate.clean_capacity("120/128 GB"), "128 GB")
        self.assertEqual(generate.clean_capacity("256GB"), "256 GB")
        for wynik in ("1 TB", "128 GB", "256 GB"):
            self.assertIn(wynik, dozwolone)

    def test_slownik_nie_zalezy_od_wielkosci_liter(self):
        """Config pisze 'Brak systemu', feed 'brak systemu' - to ta sama wartosc."""
        generate = self.generate()
        mapa = {"Brak systemu": "Nicht enthalten", "_komentarz": {"zagniezdzone": "x"}}
        self.assertEqual(generate.wpis_bez_wzgledu_na_wielkosc(mapa, "brak systemu"),
                         "Nicht enthalten")
        self.assertEqual(generate.wpis_bez_wzgledu_na_wielkosc(mapa, "BRAK SYSTEMU"),
                         "Nicht enthalten")
        self.assertEqual(generate.wpis_bez_wzgledu_na_wielkosc(mapa, "co innego"), "")


class Klawiatura(unittest.TestCase):
    """Naklejki niemieckie ida na kazda klawiature, wiec uklad z feedu nie moze
    trafiac do opisu - inaczej tabela mowila 'QWERTY US', a FAQ obiecywalo naklejki."""

    @classmethod
    def setUpClass(cls):
        cls.wiersze, cls.raport, cls.out = uruchom()

    def opis(self, wiersz):
        tekst = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", wiersz["*Description"])
        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", tekst)))

    def test_laptop_ma_staly_tekst_klawiatury(self):
        laptopy = [w for w in self.wiersze if w["C:Produktart"] != "Desktop"]
        self.assertTrue(laptopy)
        for w in laptopy:
            tekst = self.opis(w)
            self.assertIn("Die Tastatur ist mit deutschen Tastaturaufklebern angepasst", tekst)
            self.assertIn("QWERTY, QWERTZ oder AZERTY", tekst)

    def test_uklad_z_feedu_nie_wychodzi_do_opisu(self):
        """Zaden laptop nie moze obiecywac ukladu, ktorego kupujacy nie dostanie."""
        for w in self.wiersze:
            tekst = self.opis(w)
            for uklad in ("QWERTY US", "QWERTY Nordic", "QWERTY/QWERTZ"):
                self.assertNotIn(uklad, tekst, f"{w['CustomLabel']}: {uklad} w opisie")

    def test_pecet_nie_dostaje_wiersza_o_klawiaturze(self):
        """Do komputera klawiatura nie wchodzi w sklad zestawu."""
        pecety = [w for w in self.wiersze if w["C:Produktart"] == "Desktop"]
        self.assertTrue(pecety)
        for w in pecety:
            self.assertNotIn("Tastatur-Layout", self.opis(w))


class Zlacza(unittest.TestCase):
    """Jeden wpis ze zrodla = jeden kafelek. Bez laczenia i bez gubienia."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        self.generate = generate
        self.aspects = json.loads((ROOT / "config" / "aspects.json").read_text(encoding="utf-8"))

    def kafelki(self, zrodlo):
        return self.generate.kafelki_portow(zrodlo, self.aspects, self.generate.Review())

    def test_lista_po_przecinku_jeden_do_jednego(self):
        zrodlo = "HDMI, USB 3.0, USB 3.1 typ C, RJ-45, minijack 3.5 mm (audio)"
        self.assertEqual(len(self.kafelki(zrodlo)), 5, "piec wpisow = piec kafelkow")

    def test_type_c_nie_ginie(self):
        """Wczesniej 'USB 3.1 typ C' spadalo do 'USB 3.1' - kupujacy tracil Type-C."""
        self.assertEqual(self.kafelki("USB 3.1 typ C"), ["USB 3.1 Typ-C"])
        self.assertEqual(self.kafelki("USB 3.2 typ C Gen 2"), ["USB 3.2 Gen 2 Typ-C"])
        self.assertEqual(self.kafelki("USB 3.2 typ A Gen 2"), ["USB 3.2 Gen 2"])

    def test_identyczne_kafelki_sie_sumuja(self):
        """Dwa wpisy z feedu daly ten sam napis koncowy - kupujacy widzial
        '2x USB 3.1' dwa razy i nie wiedzial, czy to blad. Rozne etykiety
        dalej zostaja osobno, bo to chroni informacje o Type-C."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        self.assertEqual(generate.scal_identyczne_kafelki(["2x USB 3.1", "2x USB 3.1"]),
                         ["4x USB 3.1"])
        self.assertEqual(
            generate.scal_identyczne_kafelki(["8x USB 3.1 Typ A", "2x USB 3.1 Typ-C"]),
            ["8x USB 3.1 Typ A", "2x USB 3.1 Typ-C"])
        self.assertEqual(generate.scal_identyczne_kafelki(["1x HDMI", "PS/2", "1x HDMI"]),
                         ["2x HDMI", "PS/2"])

    def test_rozne_porty_nie_lacza_sie_w_jeden(self):
        """'8x USB 3.1 Typ A' i '2x USB 3.1 Typ-C' to nie jest '10x USB 3.1'."""
        wynik = self.kafelki("2x USB 3.1 typ A, 2x USB 3.1 typ C")
        self.assertEqual(wynik, ["2x USB 3.1", "2x USB 3.1 Typ-C"])

    def test_brak_przecinka_ale_dwie_ilosci(self):
        """Jedyny wyjatek od 1:1 - sprzedawca zapomnial przecinka."""
        self.assertEqual(self.kafelki("4 x USB 3.0 2X USB 2.0"),
                         ["4x USB 3.0", "2x USB 2.0"])

    def test_zapis_ze_sztukami(self):
        zrodlo = "USB 3.2 Gen. 1 - 3 szt. HDMI - 1 szt. RJ-45 (LAN) - 1 szt"
        self.assertEqual(self.kafelki(zrodlo),
                         ["3x USB 3.2 Gen 1", "1x HDMI", "1x RJ-45 (LAN)"])

    def test_porty_bez_reguly_nie_znikaja(self):
        """PS/2, DVI i Serial wypadaly wczesniej z opisu zupelnie."""
        for zrodlo, oczekiwane in [("PS/2", "PS/2"), ("DVI", "DVI"),
                                   ("2x PS/2", "2x PS/2")]:
            self.assertEqual(self.kafelki(zrodlo), [oczekiwane])

    def test_inne_jest_pomijane(self):
        """'inne' nic nie mowi kupujacemu i nie jest brakiem do uzupelnienia."""
        self.assertEqual(self.kafelki("inne"), [])
        self.assertEqual(self.kafelki("HDMI, inne"), ["HDMI"])

    def test_polski_nie_wycieka_z_nieznanego_portu(self):
        """Nieznana etykieta idzie surowo tylko wtedy, gdy jest bezpieczna.

        Polskie slowo w gotowym opisie blokuje CALY produkt, wiec taki wpis
        wolimy pominac niz pokazac.
        """
        self.assertEqual(self.kafelki("wyjście specjalne producenta"), [])
        self.assertEqual(self.kafelki("HDMI, wyjście specjalne producenta"), ["HDMI"])
        self.assertEqual(self.kafelki("COM Express"), ["Serielle Schnittstelle (RS-232)"])

    def test_jedno_gniazdo_moze_dac_dwie_wartosci_aspektu(self):
        wynik = self.generate.connectivity_aspect(
            [(1, "USB 3.2 typ C Gen 2")], self.aspects, self.generate.Review())
        self.assertIn("USB-C", wynik)
        self.assertIn("USB 3.2", wynik)


class ProducentDoGPSR(unittest.TestCase):
    """GPSR musi wskazywac faktycznego producenta, nie wpis z listy sprzedawcy."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        self.generate = generate
        self.settings = json.loads(
            (ROOT / "config" / "settings.json").read_text(encoding="utf-8"))

    def test_niepewna_marka_ustepuje_modelowi(self):
        """Feed mowi 'CLEVO', ale model i nazwa mowia Panasonic ToughBook."""
        attrs = {"Producent": "CLEVO", "Model": "ToughBook CF-31"}
        self.assertEqual(
            self.generate.producent_z_modelu(attrs, "Dotykowy Panasonic ToughBook CF-31",
                                             self.settings),
            "Panasonic")

    def test_zaslepka_chiny_tez_ustepuje(self):
        attrs = {"Producent": "Chiny/reszta", "Model": "Toughbook CF-31 MK5"}
        self.assertEqual(
            self.generate.producent_z_modelu(attrs, "Panasonic ToughBook", self.settings),
            "Panasonic")

    def test_prawdziwy_clevo_zostaje_clevo(self):
        """Model bez rozpoznawalnej marki nie jest nadpisywany - trafi na wpis CLEVO."""
        attrs = {"Producent": "CLEVO", "Model": "NH55 barebone"}
        self.assertEqual(
            self.generate.producent_z_modelu(attrs, "Laptop CLEVO NH55", self.settings), "")

    def test_pewnej_marki_nie_ruszamy(self):
        """Dell z modelem Latitude zostaje Dellem - nie wchodzimy w marki spoza listy."""
        attrs = {"Producent": "DELL", "Model": "Latitude 5300"}
        self.assertEqual(
            self.generate.producent_z_modelu(attrs, "Laptop Dell Latitude", self.settings), "")

    def test_clevo_ma_komplet_danych_gpsr(self):
        manufacturers = json.loads(
            (ROOT / "config" / "manufacturers.json").read_text(encoding="utf-8"))
        blok, blad = self.generate.gpsr_block("CLEVO", manufacturers)
        self.assertEqual(blad, "")
        self.assertEqual(blok["Manufacturer Country"], "TW")
        self.assertEqual(blok["Responsible Person 1 Country"], "DE",
                         "osoba odpowiedzialna musi byc w UE")


class BramkiKonfiguracji(unittest.TestCase):
    """Bledy konfiguracji maja byc glosna blokada, nie cichym zerem produktow."""

    def cfg(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        return generate, {
            "settings": json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8")),
            "vocab": json.loads((ROOT / "config" / "ebay-vocab.json").read_text(encoding="utf-8")),
        }

    def test_komplet_profili_przechodzi(self):
        generate, cfg = self.cfg()
        self.assertEqual(generate.sprawdz_profile(cfg), [])

    def test_brak_kategorii_w_slowniku_to_blokada(self):
        """Wczesniej konczylo sie to KeyError zlapanym jako 'blad_konwersji' -
        komputery znikaly, a raport mowil "ok": true."""
        generate, cfg = self.cfg()
        cfg["vocab"]["kategorie"].pop("179")
        braki = generate.sprawdz_profile(cfg)
        self.assertTrue(any("179" in b for b in braki), braki)

    def test_brak_szablonu_to_blokada(self):
        generate, cfg = self.cfg()
        cfg["settings"]["profile_produktu"]["Desktop-PC"]["szablon"] = "nie-ma-takiego.html"
        self.assertTrue(generate.sprawdz_profile(cfg))

    def test_komputery_z_allegro_sa_blokowane(self):
        """Z Allegro biora sie wylacznie laptopy - empi.xml nie ma pola 'Obudowa'."""
        generate, cfg = self.cfg()
        self.assertEqual(generate.allegro.sprawdz_kategorie(cfg), [])
        cfg["settings"]["allegro"]["kategoria_docelowa"] = "Komputery"
        self.assertTrue(generate.allegro.sprawdz_kategorie(cfg))


class WariantGwarancyjny(unittest.TestCase):
    """Blizniak z przedluzona gwarancja: ten sam sprzet, inne SKU, cena +20%.

    Fixture listy wskazuje 4220 (laptop - ma powstac), 3959 (pecet - ma zostac
    odrzucony) i 9999999 (nie ma go w feedzie - ma trafic do raportu).
    """
    ORYGINAL = "4220"
    BLIZNIAK = "4220GW24"

    @classmethod
    def setUpClass(cls):
        cls.wiersze, cls.raport, cls.out = uruchom(gw_lista=GW_LISTA)
        cls.wg_sku = {w["CustomLabel"]: w for w in cls.wiersze}

    def opis(self, wiersz):
        tekst = re.sub(r"(?is)<(style|script).*?</>", " ", wiersz["*Description"])
        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", tekst)))

    def test_blizniak_powstal(self):
        self.assertIn(self.BLIZNIAK, self.wg_sku,
                      f"pominieto: {self.raport.get('gw_pominieto')}")
        # laptop 4220, pecet 3959, nowy gaming 10362. 9999999 nie ma w feedzie.
        self.assertEqual(self.raport["gw_dodane"], 3)

    def test_blizniak_po_id_shopera_w_kolumnie_id(self):
        # Kolumna ID trafia po atrybucie id wpisu, nigdy po SKU: '3959' w kolumnie ID
        # to NIE jest komputer o SKU 3959 (w feedzie nie ma wpisu o ID 3959).
        lista = Path(tempfile.mkdtemp()) / "gw.csv"
        lista.write_text("SKU;ID\n;SHOPER-ID:7681-16GB-480GB\n;3959\n;cos-dziwnego\n", encoding="utf-8")
        wiersze, raport, _ = uruchom(gw_lista=lista)
        sku = {w["CustomLabel"] for w in wiersze}
        self.assertIn("4220GW24", sku)                    # wpis ID 7681 = SKU 4220
        self.assertNotIn("3959GW24", sku)
        self.assertEqual(raport["gw_dodane"], 1)
        self.assertEqual(raport["gw_id_poza_feedem"], ["3959"])
        self.assertEqual(raport["gw_id_nieczytelne"], ["cos-dziwnego"])
        self.assertEqual(len(raport["gw_id_inna_konfiguracja"]), 1)
        self.assertIn("8 GB / 256 GB", raport["gw_id_inna_konfiguracja"][0])

    def test_nowy_gaming_tez_ma_blizniaka(self):
        """Nowy zestaw ma 24 miesiace juz w oryginale, wiec blizniak NIE dodaje
        gwarancji - nazywa ja w tytule i kosztuje 20% wiecej. Swiadoma decyzja
        handlowa. Pilnujemy tylko, zeby faktycznie sie czyms roznil."""
        self.assertIn("10362GW24", self.wg_sku,
                      f"pominieto: {self.raport.get('gw_pominieto')}")
        o, g = self.wg_sku["10362"], self.wg_sku["10362GW24"]
        self.assertNotEqual(o["*Title"], g["*Title"], "blizniak bez roznicy w tytule")
        self.assertIn("2 Jahre Garantie", g["*Title"])
        self.assertGreater(float(g["*StartPrice"]), float(o["*StartPrice"]),
                           "blizniak musi byc drozszy")
        self.assertEqual(g["*ConditionID"], "1000", "nowy zestaw zostaje nowy")

    def test_kazdy_blizniak_rozni_sie_od_oryginalu(self):
        """Bramka na cala rodzine wariantow: blizniak identyczny z oryginalem
        to czysty duplikat i nie ma prawa wyjsc."""
        for sku, wiersz in self.wg_sku.items():
            if not sku.endswith("GW24"):
                continue
            oryginal = self.wg_sku.get(sku[:-4])
            self.assertIsNotNone(oryginal, sku)
            self.assertNotEqual(oryginal["*Title"], wiersz["*Title"], sku)
            self.assertGreater(float(wiersz["*StartPrice"]),
                               float(oryginal["*StartPrice"]), sku)

    def test_stan_z_oryginalu(self):
        self.assertEqual(self.wg_sku[self.BLIZNIAK]["*Quantity"],
                         self.wg_sku[self.ORYGINAL]["*Quantity"])

    def test_opis_mowi_o_24_miesiacach(self):
        gw = self.opis(self.wg_sku[self.BLIZNIAK])
        org = self.opis(self.wg_sku[self.ORYGINAL])
        self.assertIn("24 Monate Garantie", gw)
        self.assertNotIn("12 Monate Garantie", gw)
        self.assertIn("12 Monate Garantie", org, "oryginal zostaje przy 12")

    def test_gwarancja_sprzedawcy_nie_udaje_producenta(self):
        """C:Herstellergarantie to gwarancja PRODUCENTA. Nasza jest sprzedawcy,
        wiec pole zostaje puste - inaczej twierdzilibysmy, ze HP daje 24 miesiace
        na laptopa poleasingowego."""
        self.assertEqual(self.wg_sku[self.BLIZNIAK]["C:Herstellergarantie"], "")
        self.assertEqual(self.wg_sku[self.ORYGINAL]["C:Herstellergarantie"], "")
        self.assertIn("24 Monate Garantie", self.opis(self.wg_sku[self.BLIZNIAK]))

    def test_tytul_rozni_sie_i_trzyma_system(self):
        """Gdyby dopisek wypadl przy obcinaniu, tytul bylby identyczny z oryginalem -
        czyli oferta bylaby prawdziwym duplikatem.

        Sufiks systemu tez nie moze wypasc, ale od 13.11.2026 jest nim samo
        'Win11' albo 'Win10' - edycje Pro i Home zdjeto z tytulu swiadomie
        (patrz SkrotSystemuWTytule). Test pilnuje wiec SAMEGO SUFIKSU, a nie
        edycji, ktorej juz tam z zalozenia nie ma.
        """
        org = self.wg_sku[self.ORYGINAL]["*Title"]
        gw = self.wg_sku[self.BLIZNIAK]["*Title"]
        self.assertNotEqual(org, gw)
        self.assertIn("2 Jahre Garantie", gw)
        self.assertLessEqual(len(gw), 80)
        self.assertRegex(gw, r"\bWin\d+\b", "sufiks systemu nie moze zostac uciety")
        self.assertNotRegex(gw, r"\bWin\d+ (Pro|Home)\b",
                            "edycja systemu zostala zdjeta z tytulu - patrz sufiks_tytulu")

    def test_pecet_tez_dostaje_blizniaka(self):
        """Komputer poleasingowy ma wlasny profil GW24 i wlasny szablon."""
        self.assertIn("3959GW24", self.wg_sku,
                      f"pominieto: {self.raport.get('gw_pominieto')}")
        blizniak = self.wg_sku["3959GW24"]
        self.assertEqual(blizniak["*Category"], "179")
        self.assertEqual(blizniak["C:Produktart"], "Desktop")
        tekst = self.opis(blizniak)
        self.assertIn("24 Monate Garantie", tekst)
        self.assertNotIn("12 Monate Garantie", tekst)
        self.assertNotIn("Tastatur-Layout", tekst, "pecet nadal bez klawiatury")

    def test_blizniak_zarabia_rowno_mnoznik_razy_wiecej(self):
        """Mnoznik dziala na WARTOSCI NETTO, nie na cenie. Cena blizniaka rosnie
        mocniej niz o 20%, bo ma wlasna stawke ADS (10% zamiast 5%) i ta roznica
        tez musi sie w niej zmiescic. Pilnujemy tego, co jest regula - zysku."""
        c = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))["cena"]
        settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        def zostaje(cena, ads):
            # Kupon musi byc wliczony, bo ceny powyzej pochodza z prawdziwego
            # przebiegu na konfiguracji z repo. Bez tego test oblatywal w trakcie
            # akcji: limit rabatu obcina blizniaka inaczej niz oryginal, wiec
            # stosunek zyskow przestawal wychodzic 1,20.
            kupon = float(c.get("kupon", 0) or 0)
            limit = float(c.get("kupon_max_eur", 0) or 0)
            rabat = cena * kupon
            if limit:
                rabat = min(rabat, limit)
            placi = cena - rabat
            return placi/(1 + c["vat_wzoru"]/100) - placi*(c["prowizja"] + ads) - c["wysylka_eur"]
        ads_gw = settings["profile_produktu"]["Notebook GW24"]["ads"]
        for oryginal in (self.ORYGINAL, "3959"):
            o = float(self.wg_sku[oryginal]["*StartPrice"])
            g = float(self.wg_sku[oryginal + "GW24"]["*StartPrice"])
            self.assertGreater(g, o, f"{oryginal}: blizniak musi byc drozszy")
            self.assertAlmostEqual(zostaje(g, ads_gw) / zostaje(o, c["ads"]), 1.20, delta=0.02,
                                   msg=f"{oryginal}: cena {o} -> {g}, ale zysk nie rosnie o 20%")

    def test_sku_spoza_feedu_jest_raportowane(self):
        """Bez tego lista po cichu gnije - produkt wychodzi ze sprzedazy,
        wpis zostaje, nikt tego nie widzi."""
        self.assertIn("9999999", self.raport["gw_sku_poza_feedem"])

    def test_bez_listy_nie_ma_blizniakow(self):
        wiersze, raport, _ = uruchom()
        self.assertNotIn("4220GW24", {w["CustomLabel"] for w in wiersze})


class ListaSkuGwarancyjnych(unittest.TestCase):
    """Czytanie listy SKU z pliku - Excel zapisuje CSV raz z przecinkiem, raz ze srednikiem."""

    def modul(self):
        sys.path.insert(0, str(ROOT / "src"))
        import gwarancja
        return gwarancja

    def plik(self, tresc):
        sciezka = Path(tempfile.mkdtemp()) / "lista.csv"
        sciezka.write_text(tresc, encoding="utf-8")
        return sciezka

    def test_przecinek_i_srednik(self):
        gw = self.modul()
        for tresc in ("SKU,Uwagi\n3808,cokolwiek\n4220,\n",
                      "SKU;Uwagi\n3808;cokolwiek\n4220;\n"):
            lista, blad = gw.wczytaj_liste(self.plik(tresc), "SKU")
            self.assertEqual(blad, "")
            self.assertEqual(lista, ["3808", "4220"])

    def test_duplikaty_i_puste_wiersze_pomijane(self):
        gw = self.modul()
        lista, _ = gw.wczytaj_liste(self.plik("SKU\n3808\n3808\n\n4220\n"), "SKU")
        self.assertEqual(lista, ["3808", "4220"])

    def test_brak_kolumny_to_nazwany_blad(self):
        gw = self.modul()
        lista, blad = gw.wczytaj_liste(self.plik("Numer\n3808\n"), "SKU")
        self.assertEqual(lista, [])
        self.assertIn("SKU", blad)

    def test_pusta_lista_nie_jest_bledem(self):
        gw = self.modul()
        lista, blad = gw.wczytaj_liste(self.plik("SKU\n"), "SKU")
        self.assertEqual((lista, blad), ([], ""))

    def test_kolumna_id_osobno_od_sku(self):
        # 18.11.2026: ID Shopera w osobnej kolumnie - samo ID albo cale SKU z oferty.
        gw = self.modul()
        sku, ids, zle, blad = gw.wczytaj(self.plik(
            "SKU;ID\n3808;\n;10207\n;SHOPER-ID:7681-16GB-480GB\n;WSHOPER-ID:7452-8GB-256GB-FRA\n;bzdura\n"),
            "SKU", "ID")
        self.assertEqual((sku, zle, blad), (["3808"], ["bzdura"], ""))
        self.assertEqual(ids, {"10207": ("10207", None),
                               "7681": ("SHOPER-ID:7681-16GB-480GB", (16, 480)),
                               "7452": ("WSHOPER-ID:7452-8GB-256GB-FRA", (8, 256))})
        # sama kolumna ID tez jest dobrym plikiem; stary plik z sama kolumna SKU tez
        self.assertEqual(gw.wczytaj(self.plik("ID\n10207\n"), "SKU", "ID")[1:], ({"10207": ("10207", None)}, [], ""))
        self.assertEqual(gw.wczytaj(self.plik("SKU\n3808\n"), "SKU", "ID"), (["3808"], {}, [], ""))
        self.assertIn("SKU", gw.wczytaj(self.plik("Numer\n3808\n"), "SKU", "ID")[3])

    def test_naglowek_z_id_przy_starych_wierszach_bez_srednika(self):
        # Wlasciciel dopisuje ';ID' do naglowka, a stare wiersze zostaja z samym SKU.
        # Lista ma sie dalej czytac w calosci - bez niej aktualizacja zerowalaby GW24.
        gw = self.modul()
        tresc = "SKU;ID\n3888_20250724124155\n18407489881\n17618895854\n10356_20260812090814\n;10207\n"
        self.assertEqual(gw.wczytaj(self.plik(tresc), "SKU", "ID"),
                         (["3888_20250724124155", "18407489881", "17618895854", "10356_20260812090814"],
                          {"10207": ("10207", None)}, [], ""))
        self.assertEqual(gw.wczytaj(self.plik("SKU,ID\n3888\n,10207\n"), "SKU", "ID")[:2],
                         (["3888"], {"10207": ("10207", None)}))
        self.assertEqual(gw.wczytaj_liste(self.plik("SKU\n3888\n4220\n"), "SKU"), (["3888", "4220"], ""))

    def test_brak_pliku_to_nie_blad(self):
        """Lista jest opcjonalna. Brak pliku ma znaczyc to samo co pusta lista -
        funkcja spi. Inaczej raport wyglada na bledny, choc przebieg jest zdrowy."""
        gw = self.modul()
        self.assertEqual(gw.wczytaj_liste(Path("/nie/ma/takiego.csv"), "SKU"), ([], ""))


class ZrodloFeeduTests(unittest.TestCase):
    """18.11.2026: glowny feed zamanxml/1, zapas esolu - adresy w sekretach FEED_URL
    i FEED_URL_ZAPAS. Zapas ma sens tylko wtedy, gdy zly plik zostaje rozpoznany,
    a adres nie moze wyciec na publiczna strone z raportem."""

    USTAWIENIA = {"zrodla_feedu": {"min_ofert": 3, "max_wiek_h": 12, "proby": 2}}
    TERAZ = None

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        from datetime import datetime, timezone
        cls.g = generate
        cls.TERAZ = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)

    @staticmethod
    def feed(ofert=5, kiedy="2026-11-18 09:26", strefa="+1"):
        znacznik = f"<!-- Last updated: {kiedy} (UTC{strefa}) -->\n" if kiedy else ""
        return (f'<?xml version="1.0" encoding="UTF-8"?>\n{znacznik}<offers>'
                + "".join(f'<o id="{i}"/>' for i in range(ofert)) + "</offers>").encode()

    def test_kolejnosc_zrodel_z_sekretow(self):
        zrodla = self.g.zrodla_feedu({"feed_url": "http://repo"},
                                     {"FEED_URL": " http://glowny ", "FEED_URL_ZAPAS": "http://a\nhttp://b, http://c"})
        self.assertEqual(zrodla, [("glowne", "http://glowny"), ("zapas 1", "http://a"),
                                  ("zapas 2", "http://b"), ("zapas 3", "http://c")])
        # bez sekretow zostaje adres z settings.json (przebieg lokalny), a bez niego nic
        self.assertEqual(self.g.zrodla_feedu({"feed_url": "http://repo"}, {}), [("glowne", "http://repo")])
        self.assertEqual(self.g.zrodla_feedu({"feed_url": ""}, {}), [])
        self.assertEqual(self.g.zrodla_feedu({"feed_url": "http://repo"}, {"FEED_URL_ZAPAS": "http://a"}),
                         [("zapas 1", "http://a")])

    def test_rozpoznaje_zly_plik(self):
        sprawdz = lambda dane: self.g.sprawdz_feed(dane, self.TERAZ, self.USTAWIENIA["zrodla_feedu"])
        self.assertEqual(sprawdz(self.feed()), ("", "2026-11-18 08:26 UTC"))
        self.assertIn("XML", sprawdz(b"<html>502 Bad Gateway")[0])
        self.assertIn("tylko 2 produktow", sprawdz(self.feed(ofert=2))[0])
        self.assertIn("13 h temu", sprawdz(self.feed(kiedy="2026-11-17 21:00", strefa="+0"))[0])
        self.assertEqual(sprawdz(self.feed(kiedy="2026-11-17 22:30", strefa="+0"))[0], "")     # 11,5 h
        self.assertEqual(sprawdz(self.feed(kiedy=None)), ("", None))     # esolu nie ma znacznika

    def test_zapas_gdy_glowny_zawiedzie(self):
        import urllib.error
        odpowiedzi = {"http://glowny": urllib.error.URLError("tajny-host.example nie odpowiada"),
                      "http://a": self.feed(kiedy="2026-11-16 09:00"),
                      "http://b": self.feed()}
        pytania = []

        def pobierz(adres):
            pytania.append(adres)
            wynik = odpowiedzi[adres]
            if isinstance(wynik, Exception):
                raise wynik
            return wynik

        dane, opis = self.g.pobierz_feed(self.USTAWIENIA, self.TERAZ, pobierz,
                                         {"FEED_URL": "http://glowny", "FEED_URL_ZAPAS": "http://a http://b"})
        self.assertEqual(dane, odpowiedzi["http://b"])
        self.assertEqual(opis["zrodlo"], "zapas 2")
        self.assertEqual([x["zrodlo"] for x in opis["odrzucone"]], ["glowne", "zapas 1"])
        self.assertEqual(pytania, ["http://glowny", "http://glowny", "http://a", "http://b"])  # 2 proby
        self.assertNotIn("tajny-host", json.dumps(opis))                  # adres nie wycieka
        self.assertNotIn("http://", json.dumps(opis))
        # nic nie dziala -> None i lista powodow
        dane, opis = self.g.pobierz_feed(self.USTAWIENIA, self.TERAZ, lambda a: self.feed(ofert=1),
                                         {"FEED_URL": "http://glowny"})
        self.assertIsNone(dane)
        self.assertEqual(opis["zrodlo"], None)

    def test_przebieg_bez_zrodla_zatrzymuje_sie_bez_adresu_w_raporcie(self):
        out = Path(tempfile.mkdtemp())
        brak = (Path(tempfile.mkdtemp()) / "nie-ma-mnie.xml").as_uri()
        srodowisko = dict(os.environ, FEED_URL=brak, FEED_URL_ZAPAS="")
        wynik = subprocess.run([sys.executable, str(ROOT / "src" / "generate.py"), "--tryb", "test",
                                "--raport", str(RAPORT), "--nbp-rate", "4.26", "--output-dir", str(out)],
                               check=False, capture_output=True, env=srodowisko)
        self.assertEqual(wynik.returncode, 2, wynik.stderr.decode("utf-8", "replace")[-1500:])
        tekst = (out / "generation-report.json").read_text(encoding="utf-8")
        self.assertIn("zadne zrodlo danych nie zadzialalo", tekst)
        self.assertNotIn("nie-ma-mnie", tekst)

    def test_przebieg_bierze_zapas_i_mowi_o_tym_w_raporcie(self):
        # Prawdziwy przebieg: glowny adres nie istnieje, zapas to feed testowy powiekszony
        # o 1000 wpisow spoza naszych kategorii (prawdziwy feed tez ma ich tysiace).
        feed = FIXTURE.read_text(encoding="utf-8").replace(
            "</offers>", "".join(f'<o id="9{i:05d}" stock="0"><cat>Torby</cat></o>' for i in range(1000)) + "</offers>")
        plik = Path(tempfile.mkdtemp()) / "zapas.xml"
        plik.write_text(feed, encoding="utf-8")
        out = Path(tempfile.mkdtemp())
        srodowisko = dict(os.environ, FEED_URL=(Path(tempfile.mkdtemp()) / "brak.xml").as_uri(),
                          FEED_URL_ZAPAS=plik.as_uri())
        wynik = subprocess.run([sys.executable, str(ROOT / "src" / "generate.py"), "--tryb", "test",
                                "--raport", str(RAPORT), "--nbp-rate", "4.26", "--min-produktow", "1",
                                "--output-dir", str(out)], check=False, capture_output=True, env=srodowisko)
        self.assertEqual(wynik.returncode, 0, wynik.stderr.decode("utf-8", "replace")[-1500:])
        raport = json.loads((out / "generation-report.json").read_text(encoding="utf-8"))
        self.assertEqual(raport["zrodlo_feedu"]["zrodlo"], "zapas 1")
        self.assertEqual([x["zrodlo"] for x in raport["zrodlo_feedu"]["odrzucone"]], ["glowne"])
        self.assertGreater(raport["do_wystawienia"], 0)
        self.assertNotIn("brak.xml", json.dumps(raport))
        self.assertNotIn("zapas.xml", json.dumps(raport))
        # ten sam feed jako zbyt maly (sam fixture, 7 wpisow) - odrzucony z nazwanym powodem
        srodowisko["FEED_URL_ZAPAS"] = FIXTURE.as_uri()
        out2 = Path(tempfile.mkdtemp())
        subprocess.run([sys.executable, str(ROOT / "src" / "generate.py"), "--tryb", "test",
                        "--raport", str(RAPORT), "--nbp-rate", "4.26", "--output-dir", str(out2)],
                       check=False, capture_output=True, env=srodowisko)
        raport2 = json.loads((out2 / "generation-report.json").read_text(encoding="utf-8"))
        self.assertFalse(raport2["ok"])
        self.assertIn("produktow", raport2["zrodlo_feedu"]["odrzucone"][1]["powod"])


class KursNbpTests(unittest.TestCase):
    """23.11.2026: API NBP oddalo 404 dla Niemiec i Hiszpanii, chwile pozniej dzialalo.
    Generator wywracal sie bez raportu ('nic nie powstalo'), a Bramka konczyla przebieg."""

    URL = "https://api.nbp.pl/api/exchangerates/rates/A/EUR/?format=json"
    ODPOWIEDZ = json.dumps({"table": "A", "currency": "euro", "code": "EUR",
                            "rates": [{"no": "227/A/NBP/2026", "effectiveDate": "2026-11-23",
                                       "mid": 4.4556}]}).encode()

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        cls.g = generate

    def test_zapasowy_adres_ostatniej_tabeli(self):
        self.assertEqual(self.g._adresy_nbp(self.URL),
                         [self.URL, "https://api.nbp.pl/api/exchangerates/rates/A/EUR/last/1/?format=json"])

    def test_ponawia_az_api_odpowie(self):
        import urllib.error
        pytania, przerwy = [], []

        def pobierz(adres):
            pytania.append(adres)
            if len(pytania) < 4:
                raise urllib.error.HTTPError(adres, 404, "Not Found", None, None)
            return self.ODPOWIEDZ

        kurs = self.g.fetch_nbp_rate(self.URL, pobierz=pobierz, czekaj=przerwy.append)
        self.assertEqual((kurs["rate"], kurs["effective_date"]), (4.4556, "2026-11-23"))
        self.assertEqual(len(pytania), 4)              # 2 adresy x 2 proby
        self.assertEqual(len(przerwy), 1)              # przerwa miedzy probami, nie po kazdym adresie

    def test_po_wszystkich_probach_nazwany_blad(self):
        przerwy = []

        def pobierz(adres):
            raise TimeoutError("timed out")

        with self.assertRaises(self.g.KursNbpNiedostepny) as blad:
            self.g.fetch_nbp_rate(self.URL, proby=3, pobierz=pobierz, czekaj=przerwy.append)
        self.assertIn("6 prob", str(blad.exception))
        self.assertEqual(len(przerwy), 2)

    def test_przebieg_bez_kursu_zapisuje_raport_z_blokada(self):
        # Prawdziwy przebieg: NBP pod adresem, ktorego nie ma -> raport z blokada,
        # a nie wywrotka bez raportu (kod 2, nie 1).
        katalog = Path(tempfile.mkdtemp())
        ustawienia = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        ustawienia["nbp_url"] = (katalog / "brak-nbp.json").as_uri()
        out = katalog / "out"
        kopia = katalog / "repo"
        import shutil
        shutil.copytree(ROOT, kopia, ignore=shutil.ignore_patterns(".git", "output", "__pycache__"))
        (kopia / "config" / "settings.json").write_text(json.dumps(ustawienia, ensure_ascii=False), encoding="utf-8")
        wynik = subprocess.run([sys.executable, "-c",
                                "import sys, generate; "
                                "import time; time.sleep = lambda s: None; sys.argv = sys.argv[1:]; "
                                "sys.exit(generate.main())",
                                "generate.py", "--tryb", "test", "--feed-file", str(FIXTURE),
                                "--raport", str(RAPORT), "--min-produktow", "1", "--output-dir", str(out)],
                               check=False, capture_output=True, cwd=kopia / "src")
        self.assertEqual(wynik.returncode, 2, wynik.stderr.decode("utf-8", "replace")[-1500:])
        raport = json.loads((out / "generation-report.json").read_text(encoding="utf-8"))
        self.assertFalse(raport["ok"])
        self.assertIn("kurs NBP niedostepny", raport["blokady"][0])


class SufiksNiemiec(unittest.TestCase):
    """3.12.2026: Niemcy dostaly sufiks DE, jak pozostale rynki. Te testy biora
    PRAWDZIWY config/kraje/de.json (bez przypiecia z EBAY_SUFIKSY_TESTOW)."""

    def przebieg(self, reczne="", tryb="pierwsze"):
        out = Path(tempfile.mkdtemp())
        plik = Path(tempfile.mkdtemp()) / "sku-reczne.csv"
        plik.write_text("SKU;ilosc;cena\n" + reczne, encoding="utf-8")
        polecenie = [sys.executable, str(ROOT / "src" / "generate.py"), "--kraj", "de", "--tryb", tryb,
                     "--feed-file", str(FIXTURE), "--raport", str(RAPORT), "--nbp-rate", "4.26",
                     "--min-produktow", "1", "--output-dir", str(out), "--gw-lista", str(GW_LISTA),
                     "--sku-reczne", str(plik)]
        srodowisko = {k: v for k, v in os.environ.items() if k != "EBAY_SUFIKSY_TESTOW"}
        wynik = subprocess.run(polecenie, check=False, capture_output=True, env=srodowisko)
        self.assertIn(wynik.returncode, (0, 2), wynik.stderr.decode("utf-8", "replace")[-1500:])
        raport = json.loads((out / "generation-report.json").read_text(encoding="utf-8"))
        with (out / "ebay-add.csv").open(encoding="utf-8-sig") as uchwyt:
            wiersze = list(csv.reader(uchwyt, delimiter=";"))
        return raport, [dict(zip(wiersze[1], r)) for r in wiersze[2:] if r]

    def test_config_niemiec_ma_sufiks_de(self):
        kraj = json.loads((ROOT / "config" / "kraje" / "de.json").read_text(encoding="utf-8"))
        self.assertEqual(kraj["sufiks_sku"], "DE")

    def test_kazde_sku_niemiec_konczy_sie_na_de(self):
        raport, wiersze = self.przebieg()
        sku = [w["CustomLabel"] for w in wiersze]
        self.assertTrue(sku)
        self.assertTrue(all(s.endswith("DE") for s in sku), sku)
        self.assertEqual(len(sku), len(set(sku)))
        self.assertIn("4220GW24DE", sku, "sufiks rynku idzie PO blizniaku GW24")
        self.assertEqual(raport.get("sufiks_sku"), "DE")

    def test_gola_cena_obejmuje_niemcy(self):
        # Cena w zlotowkach jest wspolna dla rynkow - goly wpis dalej obejmuje Niemcy.
        # (Ilosc tez - od 4.12.2026 goly wpis obejmuje wszystkie rynki; testy w SkuReczne.)
        _, bez = self.przebieg()
        cena = {w["CustomLabel"]: w["*StartPrice"] for w in bez}["4220DE"]
        _, z_cena = self.przebieg("4220;;x1.5\n")
        self.assertGreater(float({w["CustomLabel"]: w["*StartPrice"] for w in z_cena}["4220DE"]), float(cena))


class OsKraju(unittest.TestCase):
    """Druga os konfiguracji: typ towaru mowi CO, kraj mowi GDZIE i po jakiemu."""

    def kraj_testowy(self, **zmiany) -> str:
        """Kopia kraju DE z podmieniona wartoscia. Sprzatana po tescie."""
        import json
        katalog = ROOT / "config" / "kraje"
        dane = json.loads((katalog / "de.json").read_text(encoding="utf-8"))
        dane.update(zmiany)
        kod = dane["kod"].lower()
        sciezka = katalog / f"{kod}.json"
        sciezka.write_text(json.dumps(dane, ensure_ascii=False), encoding="utf-8")
        self.addCleanup(sciezka.unlink)
        return kod

    def przebieg(self, kod, tryb="pierwsze", gw=True):
        out = Path(tempfile.mkdtemp())
        polecenie = [sys.executable, str(ROOT / "src" / "generate.py"), "--kraj", kod,
                     "--tryb", tryb, "--feed-file", str(FIXTURE), "--raport", str(RAPORT),
                     "--nbp-rate", "4.26", "--min-produktow", "1", "--output-dir", str(out)]
        if gw:
            polecenie += ["--gw-lista", str(ROOT / "tests/fixtures/gwarancja-24.csv")]
        wynik = subprocess.run(polecenie, check=False, capture_output=True, text=True)
        raport = json.loads((out / "generation-report.json").read_text(encoding="utf-8"))
        return raport, out, wynik

    def sku_z_pliku(self, out) -> list[str]:
        with (out / "ebay-add.csv").open(encoding="utf-8-sig") as uchwyt:
            rows = list(csv.reader(uchwyt, delimiter=";"))
        return [r[1] for r in rows[2:] if r]

    def test_niemcy_przypiete_w_testach_bez_sufiksu(self):
        """Reszta testow pracuje na golych SKU - patrz EBAY_SUFIKSY_TESTOW."""
        _, out, _ = self.przebieg("de")
        self.assertTrue(all(not s.endswith(("DE", "ITT")) for s in self.sku_z_pliku(out)))

    def pierwsza_linia(self, out) -> str:
        return (out / "ebay-add.csv").read_text(encoding="utf-8-sig").splitlines()[0]

    def test_wiersz_info_nazywa_szablon_wlasnego_rynku(self):
        """Wiersz 'Info' mowi, z jakiego szablonu eBaya powstal plik.

        Byl zaszyty jako EBAY_DE z czasow jednego rynku i szedl tak samo na
        Wlochy, mimo ze kolumny byly juz wloskie. eBay tego pola nie sprawdza,
        wiec nic nie wybuchalo - plik po prostu klamal o swoim pochodzeniu.
        """
        for kod in ("de", "it"):
            with self.subTest(kraj=kod):
                _, out, _ = self.przebieg(kod)
                self.assertIn(f"Template=fx_category_template_EBAY_{kod.upper()}",
                              self.pierwsza_linia(out))

    def test_nazwa_szablonu_wyprowadzana_z_kodu_rynku(self):
        """Nowy rynek ma dostac swoja nazwe bez dotykania kodu."""
        kod = self.kraj_testowy(kod="XX", sufiks_sku="XXX")
        _, out, _ = self.przebieg(kod)
        self.assertIn("Template=fx_category_template_EBAY_XX", self.pierwsza_linia(out))

    def test_sufiks_kraju_dochodzi_po_blizniaku_gwarancyjnym(self):
        """Kolejnosc nie jest kosmetyczna: gwarancja-24.csv trzyma GOLE SKU.
        Gdyby sufiks szedl wczesniej, lista przestalaby trafiac i warianty
        gwarancyjne przepadlyby bez zadnego komunikatu."""
        kod = self.kraj_testowy(kod="XT", sufiks_sku="ITT")
        _, out, _ = self.przebieg(kod)
        sku = self.sku_z_pliku(out)
        self.assertTrue(all(s.endswith("ITT") for s in sku), sku)
        self.assertIn("4220GW24ITT", sku, "blizniak ma zachowac oba sufiksy, w tej kolejnosci")

    def test_kraj_w_budowie_jest_blokada_a_nie_wysypka(self):
        """Brak tlumaczen ma zatrzymac przebieg z nazwanym powodem. Gdyby
        przeszedl, eBay przyjalby plik z pustymi aspektami i nikt by nie zauwazyl."""
        # Kraj SZTUCZNY, nie 'it': prawdziwe rynki z czasem sie uzupelniaja
        # i test przestalby cokolwiek sprawdzac.
        kod = self.kraj_testowy(kod="XB", pliki={
            "naglowek": "config/kraje/xb/ebay-header.csv",
            "slownik": "config/kraje/xb/ebay-vocab.json",
            "aspekty": "config/kraje/xb/aspects.json",
            "tlumaczenia": "config/kraje/xb/translations.json"})
        raport, out, _ = self.przebieg(kod)
        self.assertFalse(raport["ok"])
        powod = " ".join(raport["blokady"])
        self.assertIn("kraj nie jest gotowy", powod)
        self.assertIn("ebay-header.csv", powod, "komunikat ma nazwac brakujacy plik")
        self.assertFalse((out / "ebay-add.csv").exists(), "zaden CSV nie ma powstac")

    def test_wlochy_sa_kompletne(self):
        """Odwrotna strona bramki: kiedy kraj ma juz komplet, przebieg przechodzi
        i produkuje oferty. Inaczej 'nie wysypalo sie' znaczyloby tyle samo, co
        'nic nie powstalo'."""
        raport, out, _ = self.przebieg("it", tryb="test")
        self.assertEqual(raport["blokady"], [])
        self.assertTrue(raport["ok"])
        sku = self.sku_z_pliku(out)
        self.assertTrue(sku, "wloski przebieg ma wystawic oferty")
        self.assertTrue(all(s.endswith("ITT") for s in sku), sku)

    def test_naglowek_musi_pasowac_do_kraju(self):
        """Niemiecki naglowek przy wloskim rynku znaczylby porownywanie aukcji
        jednego rynku z plikiem na drugi - czyli zerowanie wszystkiego."""
        kod = self.kraj_testowy(kod="XN", naglowek_site_id="Italy")
        raport, _, _ = self.przebieg(kod)
        self.assertFalse(raport["ok"])
        self.assertIn("SiteID", " ".join(raport["blokady"]))

    def test_kazdy_naglowek_wysyla_z_polski(self):
        """Country w naglowku to kraj, w ktorym lezy towar. Szablon kategorii
        eBay.nl przyszedl z Country=NL i eBay odrzucil caly plik (22.12.2026):
        lokalizacja w Holandii, a wysylka z zagranicy. Towar jest w Polsce."""
        pliki = [ROOT / "config" / "ebay-header.csv",
                 *sorted((ROOT / "config" / "kraje").glob("*/ebay-header.csv"))]
        self.assertGreater(len(pliki), 4)
        for p in pliki:
            akcja = p.read_text(encoding="utf-8-sig").split(";", 1)[0]
            self.assertIn("|Country=PL|", akcja, p)

    def test_przekatna_w_zapisie_rynku(self):
        """Niemcy pisza '15,6 Zoll', Wlosi '15,6\"'. Aspekt jest WYMAGANY, wiec
        zly zapis to nie puste pole, tylko odrzucona oferta."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        self.assertEqual(generate.screen_size_de('15,6"', "{n} Zoll"), "15,6 Zoll")
        self.assertEqual(generate.screen_size_de("15.6 cali", '{n}"'), '15,6"')
        self.assertEqual(generate.screen_size_de("", '{n}"'), "")

    def test_nazwa_kolumny_i_nazwa_aspektu_ida_z_jednego_zrodla(self):
        """W pliku eBaya kolumna ma przedrostek i gwiazdke, a slownik dozwolonych
        wartosci indeksuje sie sama nazwa. Trzymamy jedno i wyprowadzamy drugie,
        zeby nie dalo sie ich rozjechac."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        kol, asp = generate.nazwy_kolumn(
            {"kraj": {"kolumny": {"marka": "*C:Marca", "seria": "C:Serie"}}})
        self.assertEqual((kol("marka"), asp("marka")), ("*C:Marca", "Marca"))
        self.assertEqual((kol("seria"), asp("seria")), ("C:Serie", "Serie"))

    def test_w_kodzie_nie_ma_juz_niemieckich_nazw_kolumn(self):
        """Bramka na przyszlosc: nowa kolumna ma isc do pliku kraju, nie do kodu.
        Jedna wpisana na sztywno i wloska oferta cicho traci ten aspekt.

        Patrzymy na sam KOD - docstringi i komentarze wolno podawac przyklady
        po niemiecku, bo one niczego nie wystawiaja.
        """
        import ast
        drzewo = ast.parse((ROOT / "src" / "generate.py").read_text(encoding="utf-8"))
        # Docstring to jeden duzy napis, wiec sam z siebie nie pasuje do wzorca
        # pojedynczej nazwy kolumny - przyklady w dokumentacji nie zaklocaja.
        zaszyte = sorted({
            w.value for w in ast.walk(drzewo)
            if isinstance(w, ast.Constant) and isinstance(w.value, str)
            and re.fullmatch(r"\*?C:[^{]+", w.value)
        })
        self.assertEqual(zaszyte, ["C:Prozessor"],
                         "jedyny dopuszczony wyjatek to etykieta w review.csv")

    def test_w_kodzie_nie_ma_niemieckich_nazw_aspektow(self):
        """Osobna bramka od poprzedniej: nazwa aspektu wystepuje tez BEZ
        przedrostka 'C:', jako klucz slownika dozwolonych wartosci. Taki zapis
        przeszedl poprzedni test i wywalil wloski przebieg przez KeyError."""
        import ast
        drzewo = ast.parse((ROOT / "src" / "generate.py").read_text(encoding="utf-8"))
        niemieckie = {"Marke", "Bildschirmgröße", "Prozessor", "Festplattentyp",
                      "Produktart", "Formfaktor", "Festplattenkapazität", "Grafikprozessor",
                      "Besonderheiten", "Erscheinungsjahr", "Farbe", "Modell",
                      "Betriebssystem", "Arbeitsspeichergröße", "Konnektivität",
                      "Herstellergarantie", "Serie", "Grafikprozessortyp"}
        zaszyte = sorted({
            w.value for w in ast.walk(drzewo)
            if isinstance(w, ast.Constant) and isinstance(w.value, str)
            and w.value in niemieckie
        })
        self.assertEqual(zaszyte, [], "nazwa aspektu ma isc wylacznie z pliku kraju")

    def test_kraj_nadpisuje_jezyk_w_profilu_nie_ruszajac_regul(self):
        """Profil lezy na przecieciu dwoch osi. Kraj podmienia to, co czyta
        kupujacy; reguly i ConditionID zostaja wspolne, zeby nowy typ towaru
        dodawalo sie raz, a nie raz na kazdy rynek."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        settings = {
            "profile_produktu": {"Notebook": {"gwarancja": "12 Monate Garantie",
                                              "condition_id": "3000", "szablon": "x.html"}},
            "profile_kraju": {"Notebook": {"gwarancja": "12 mesi di garanzia"}},
            "typ_produktu": {"_domyslnie": "Notebook"},
        }
        profil = generate.profil_produktu("Laptopy", settings)
        self.assertEqual(profil["gwarancja"], "12 mesi di garanzia")
        self.assertEqual(profil["condition_id"], "3000", "reguly zostaja wspolne")

    def test_generacja_procesora_w_zapisie_rynku(self):
        """Zapas, gdy dokladnego modelu nie ma w slowniku eBaya. Aspekt procesora
        jest WYMAGANY, wiec zla nazwa generacji to nie puste pole, tylko oferta
        odrzucona w calosci. Po niemiecku '8. Gen', po wlosku '8a generazione'."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        surowy = "i5-8265U, 6MB Cache, 8 gen."
        self.assertIn("Intel Core i5 8. Gen", generate.cpu_candidates(surowy, "{n}. Gen"))
        self.assertIn("Intel Core i5 8a generazione",
                      generate.cpu_candidates(surowy, "{n}a generazione"))

    def test_oba_rynki_wystawiaja_tyle_samo_z_tego_samego_feedu(self):
        """Bramka na cala os kraju: jesli Wlochy gubia oferty, ktore Niemcy
        wystawiaja, to znaczy, ze ktorys napis albo format zostal niemiecki."""
        de = self.przebieg("de", tryb="test")[0]
        it = self.przebieg("it", tryb="test")[0]
        self.assertEqual(it["do_wystawienia"], de["do_wystawienia"],
                         f"IT pominelo: {it['pominieto']}")

    def test_kazdy_blok_aspektow_jest_rozstrzygniety(self):
        """Bramka na dokladanie kolejnych rynkow.

        Wloskie oferty wyszly z niemieckimi wartosciami ('Eingebautes Mikrofon',
        'Arbeitsstation', 'microSD-Card-Slot') nie dlatego, ze ktos zle
        przetlumaczyl, tylko dlatego, ze tych blokow NIE BYLO w arkuszu do
        tlumaczenia. Skopiowaly sie z niemieckiego i nikt ich nie zobaczyl.

        Dlatego kazdy blok aspects.json musi byc albo eksportowany, albo jawnie
        wpisany jako nietlumaczony - z powodem. Nowy blok bez decyzji wywala ten
        test, zamiast po cichu wyjsc po niemiecku na obcym rynku.
        """
        sys.path.insert(0, str(ROOT / "tools"))
        import importlib
        eksport = importlib.import_module("eksport_do_tlumaczenia")
        aspekty = json.loads(
            (ROOT / "config" / "aspects.json").read_text(encoding="utf-8"))
        rozstrzygniete = (set(eksport.BLOK_DO_ASPEKTU) | set(eksport.ZAGNIEZDZONE)
                          | {b for b, *_ in eksport.LISTY} | set(eksport.NIE_TLUMACZYMY)
                          | {"porty_reguly"})
        bloki = {k for k in aspekty if not k.startswith("_")}
        self.assertEqual(bloki - rozstrzygniete, set(),
                         "blok bez decyzji: dopisz go do eksportu albo do NIE_TLUMACZYMY")

    def test_wloska_oferta_nie_ma_w_sobie_niemieckiego(self):
        """Bramka, ktorej brakowalo przez caly czas budowy rynku wloskiego.

        Niemieckie napisy wychodzily na eBay.it piec razy z rzedu, za kazdym
        razem z innego bloku konfiguracji: cechy domyslne, przeznaczenie,
        etykiety zlacz, zdania wiodace, dopisek tytulu. Za kazdym razem
        szukalem KONKRETNYCH slow, ktore akurat podejrzewalem - czyli czarnej
        listy, ktora z definicji znajduje tylko to, o czym juz sie wie.

        Ten test dziala odwrotnie: bierze CALE wyjscie wloskiego przebiegu
        i szuka cech jezyka niemieckiego. Nie trzeba wiedziec z gory, ktory
        blok sie wysypie.
        """
        import unicodedata
        NIEMIECKIE_ZNAKI = set("äöüßÄÖÜ")
        # Slowa funkcyjne i typowo niemieckie konstrukcje. Zadne z nich nie jest
        # poprawnym wloskim - 'die', 'das', 'und' po wlosku nie wystepuja.
        NIEMIECKIE_SLOWA = re.compile(
            r"(?<![\wàèéìòù])(der|die|das|und|mit|f[uü]r|ohne|nicht|wird|werden|sind|"
            r"ist|ein|eine|einen|einem|auch|oder|aber|sehr|nach|vor|bei|zum|zur|"
            r"Ger[aä]t|Monate|Monat|Garantie|Zoll|Festplatte|Arbeitsspeicher|"
            r"Gebrauchsspuren|Kratzer|Lieferumfang|Zustand|vorhanden|zutreffend)"
            r"(?![\wàèéìòù])", re.IGNORECASE)

        raport, out, _ = self.przebieg("it", tryb="test")
        self.assertTrue(raport["ok"], raport["blokady"])
        with (out / "ebay-add.csv").open(encoding="utf-8-sig") as uchwyt:
            rows = list(csv.reader(uchwyt, delimiter=";"))
        naglowek = rows[1]
        wiersze = [dict(zip(naglowek, r)) for r in rows[2:] if r]
        self.assertTrue(wiersze, "wloski przebieg nic nie wystawil")

        znalezione = []
        for wiersz in wiersze:
            widoczne = [wiersz.get("*Title", ""), wiersz.get("*Description", "")]
            widoczne += [v for k, v in wiersz.items() if k.startswith(("C:", "*C:"))]
            tekst = " ".join(widoczne)
            czysty = re.sub(r"<[^>]+>", " ", html.unescape(tekst))
            for znak in NIEMIECKIE_ZNAKI:
                if znak in czysty:
                    znalezione.append(f"{wiersz['CustomLabel']}: znak {znak!r}")
                    break
            else:
                trafienie = NIEMIECKIE_SLOWA.search(czysty)
                if trafienie:
                    kontekst = czysty[max(0, trafienie.start() - 40):trafienie.end() + 40]
                    znalezione.append(f"{wiersz['CustomLabel']}: {trafienie.group(0)!r}"
                                      f" w: ...{' '.join(kontekst.split())}...")
        self.assertEqual(znalezione[:5], [],
                         f"niemiecki w {len(znalezione)} wloskich ofertach")

    def test_nieznany_kraj_konczy_sie_zrozumialym_bledem(self):
        wynik = subprocess.run(
            [sys.executable, str(ROOT / "src" / "generate.py"), "--kraj", "nieistnieje",
             "--tryb", "test"], check=False, capture_output=True, text=True)
        self.assertNotEqual(wynik.returncode, 0)
        self.assertIn("nie znam kraju", wynik.stderr + wynik.stdout)


class RaportOdtwarzalny(unittest.TestCase):
    def test_do_uzupelnienia_ma_stala_kolejnosc(self):
        """Dwa przebiegi na tym samym feedzie maja dac ten sam raport.

        'top()' opieral sie na Counter.most_common(), ktore przy remisie zwraca
        kolejnosc wstawiania - a ta idzie za iteracja po zbiorze i zmienia sie
        miedzy procesami. Listy w 'do_uzupelnienia' to prawie same remisy po
        jednym produkcie, wiec raport wychodzil raz tak, raz tak i nie dalo sie
        porownac dwoch przebiegow.
        """
        pierwszy = uruchom()[1]["do_uzupelnienia"]
        drugi = uruchom()[1]["do_uzupelnienia"]
        self.assertEqual(pierwszy, drugi)


class DuplikatWAktualizacji(unittest.TestCase):
    """Najgrozniejszy scenariusz calego modulu duplikatow.

    Tryb 'aktualizacja' zeruje kazde aktywne SKU, ktorego nie ma w feedzie,
    a liste 'w_feedzie' buduje z produktow JUZ po odsianiu duplikatow. Gdyby
    odsianie objelo oferte aktywna, nastepny przebieg wystawilby jej Revise
    z iloscia 0 - czyli zdjalby zywa aukcje. Te testy ida cala droga przez
    generate.py i sprawdzaja plik wynikowy, nie sama funkcje.
    """

    NAGLOWEK = ("Item number,Title,Variation details,Custom label (SKU),Available quantity,"
                "Format,Currency,Start price,Auction Buy It Now price,Reserve price,"
                "Current price,Sold quantity,Watchers,Bids,Start date,End date,"
                "eBay category 1 name,eBay category 1 number,eBay category 2 name,"
                "eBay category 2 number,Condition,Listing site")

    def przygotuj(self, aktywne_sku):
        """Feed z blizniaczą parą Shoper/Allegro plus eksport aktywnych ofert."""
        import xml.etree.ElementTree as ET
        katalog = Path(tempfile.mkdtemp())
        drzewo = ET.parse(FIXTURE)
        root = drzewo.getroot()
        wzor = next(o for o in root.findall("./o")
                    if {a.get("name"): a.text for a in o.findall("./attrs/a")}.get("SKU") == "4220")
        blizniak = ET.fromstring(ET.tostring(wzor))
        for element in blizniak.findall("./attrs/a"):
            if element.get("name") == "SKU":
                element.text = "ALG1"
        ET.SubElement(blizniak.find("./attrs"), "a", {"name": "Źródło"}).text = "Allegro"
        root.append(blizniak)
        feed = katalog / "feed.xml"
        drzewo.write(feed, encoding="utf-8")

        wiersze = [self.NAGLOWEK]
        for numer, sku in enumerate(aktywne_sku, start=307000000000):
            wiersze.append(f"{numer},Testowa oferta,,{sku},5,FIXED_PRICE,EUR,100.0,,,"
                           f"100.0,0,,,,,PC Laptops,177,,,Used,DE")
        raport = katalog / "aktywne.csv"
        raport.write_text("\n".join(wiersze) + "\n", encoding="utf-8")
        return feed, raport

    def revise(self, out):
        with (out / "ebay-revise.csv").open(encoding="utf-8-sig") as uchwyt:
            rows = list(csv.reader(uchwyt))
        return [dict(zip(rows[1], r)) for r in rows[2:] if r]

    def test_obie_polowki_aktywne_nie_daja_zerowania(self):
        feed, raport = self.przygotuj(["4220", "ALG1"])
        _, wynik, out = uruchom("aktualizacja", feed=feed, raport=raport)
        self.assertEqual(wynik["duplikaty"]["kolizje_aktywnych"], 1)
        self.assertEqual(wynik["duplikaty"]["wstrzymanych"], 0)
        self.assertEqual(wynik["w_tym_zerowanych"], 0, "zadna z aukcji nie moze byc zerowana")
        zerowane = [w["Custom label (SKU)"] for w in self.revise(out)
                    if w["Available quantity"] == "0"]
        self.assertEqual(zerowane, [])

    def test_wstrzymana_polowka_nie_zeruje_aktywnej(self):
        """Allegro jeszcze nie na eBayu: wstrzymujemy je, a aktywny Shoper
        dostaje zwykla aktualizacje, nie zerowanie."""
        feed, raport = self.przygotuj(["4220"])
        _, wynik, out = uruchom("aktualizacja", feed=feed, raport=raport)
        self.assertEqual(wynik["duplikaty"]["wstrzymane_sku"], ["ALG1"])
        self.assertEqual(wynik["w_tym_zerowanych"], 0)
        zerowane = [w["Custom label (SKU)"] for w in self.revise(out)
                    if w["Available quantity"] == "0"]
        self.assertEqual(zerowane, [])


class StanyOgraniczone(unittest.TestCase):
    """Drugi plik trybu 'aktualizacja': te same aukcje, podmieniona ilosc.

    Sluzy do dawkowania zapasu na eBayu, wiec wgrywa sie ALBO jego, ALBO
    prawdziwy ebay-revise.csv. Ma wlasne wykrywanie zmian, bo ograniczenie
    potrafi byc inne nawet wtedy, gdy stan w feedzie wcale sie nie ruszyl.
    """

    NAGLOWEK = DuplikatWAktualizacji.NAGLOWEK

    def aktywne(self, wiersze):
        """wiersze: (sku, ilosc na eBayu, cena na eBayu)."""
        katalog = Path(tempfile.mkdtemp())
        linie = [self.NAGLOWEK]
        for numer, (sku, ilosc, cena) in enumerate(wiersze, start=307000000000):
            linie.append(f"{numer},Testowa oferta,,{sku},{ilosc},FIXED_PRICE,EUR,{cena},,,"
                         f"{cena},0,,,,,PC Laptops,177,,,Used,DE")
        plik = katalog / "aktywne.csv"
        plik.write_text("\n".join(linie) + "\n", encoding="utf-8")
        return plik

    def czytaj(self, sciezka):
        with sciezka.open(encoding="utf-8-sig") as uchwyt:
            rows = list(csv.reader(uchwyt))
        return [dict(zip(rows[1], r)) for r in rows[2:] if r]

    def ilosci(self, sciezka):
        return {w["Custom label (SKU)"]: w["Available quantity"] for w in self.czytaj(sciezka)}

    def cena_modelu(self, sku):
        """Cena, ktora generator policzy dla tego SKU przy kursie z uruchom().
        Liczona modelem, nie wpisana na sztywno - inaczej kazda zmiana wzoru
        cenowego wywracalaby testy, ktore o cene wcale nie pytaja."""
        import xml.etree.ElementTree as ET
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        oferta = next(o for o in ET.parse(FIXTURE).getroot().findall("./o")
                      if {a.get("name"): a.text for a in o.findall("./attrs/a")}.get("SKU") == sku)
        return f"{generate.cena_eur(oferta, {'settings': settings, 'rate': 4.26}):.1f}"

    def mapuj(self, ile):
        """Czego oczekujemy wg aktualnej reguly z configu. Testy integracyjne
        pilnuja, czy generator w ogole stosuje ograniczenie i do wlasciwej
        kolumny - same wartosci pilnuje test_config_ma_progi_ktore_ustalilismy,
        zeby zmiana progow nie rozjezdzala polowy pliku."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        regula = generate.regula_stanow(json.loads(
            (ROOT / "config" / "settings.json").read_text(encoding="utf-8")))
        return str(generate.ogranicz_stan(ile, regula))

    def test_progi_dzialaja_na_granicach(self):
        """Sama logika progow, na regule wpisanej tutaj - zeby zmiana wartosci
        w configu nie wymagala poprawiania tego testu."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        regula = {"progi": [[10, 0], [100, 7]], "powyzej": 20}
        oczekiwane = {0: 0, 1: 0, 9: 0, 10: 7, 11: 7, 99: 7, 100: 20, 5000: 20}
        self.assertEqual({ile: generate.ogranicz_stan(ile, regula) for ile in oczekiwane},
                         oczekiwane)

    def test_progi_dzialaja_bez_wzgledu_na_kolejnosc_w_configu(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        pomieszana = {"progi": [[100, 7], [10, 0]], "powyzej": 20}
        self.assertEqual([generate.ogranicz_stan(i, pomieszana) for i in (5, 50, 500)],
                         [0, 7, 20])

    def test_config_ma_progi_ktore_ustalilismy(self):
        """Wartosci z config/settings.json. Ten test ma padac przy kazdej ich
        zmianie - progi sa decyzja handlowa, nie szczegolem technicznym."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        regula = generate.regula_stanow(json.loads(
            (ROOT / "config" / "settings.json").read_text(encoding="utf-8")))
        # Decyzja wlasciciela z 17.11.2026: ponizej 10 -> 0, 10-24 -> 2, 25-50 -> 3,
        # 51-99 -> 3, od 100 -> 4.
        oczekiwane = {0: 0, 9: 0, 10: 2, 24: 2, 25: 3, 50: 3, 51: 3, 99: 3, 100: 4, 5000: 4}
        self.assertEqual({ile: generate.ogranicz_stan(ile, regula) for ile in oczekiwane},
                         oczekiwane)
        # Kod i config musza mowic to samo - inaczej brak wpisu w configu
        # po cichu przestawia progi na inne niz te uzgodnione.
        self.assertEqual(generate.STANY_OGRANICZONE_DOMYSLNIE["progi"], regula["progi"])
        self.assertEqual(generate.STANY_OGRANICZONE_DOMYSLNIE["powyzej"], regula["powyzej"])

    def test_oba_pliki_powstaja_i_roznia_sie_tylko_iloscia(self):
        raport = self.aktywne([("4220", 5, "100.0")])
        _, wynik, out = uruchom("aktualizacja", raport=raport)
        prawdziwy = self.czytaj(out / "ebay-revise.csv")
        ograniczony = self.czytaj(out / "ebay-revise-stany.csv")
        self.assertEqual([w["Available quantity"] for w in prawdziwy], ["51"])
        self.assertEqual([w["Available quantity"] for w in ograniczony], [self.mapuj(51)])
        self.assertEqual(wynik["do_aktualizacji_ograniczone"], 1)
        # Poza iloscia wiersze musza byc identyczne - plik pomocniczy nie moze
        # przy okazji ruszac ceny, tytulu ani numeru aukcji.
        bez = [{k: v for k, v in w.items() if k != "Available quantity"}
               for w in (prawdziwy[0], ograniczony[0])]
        self.assertEqual(bez[0], bez[1])

    def test_brak_zmiany_stanu_i_tak_trafia_do_ograniczonego(self):
        """Najwazniejszy przypadek. Feed 51, aukcja 51, cena bez zmian: prawdziwy
        plik nie ma czego poprawiac, ale limit 10 dopiero trzeba ustawic. Gdyby
        plik pomocniczy dziedziczyl warunek 'bez_zmian', limit nigdy by nie
        zadzialal - plik wychodzilby pusty przy kazdym przebiegu."""
        raport = self.aktywne([("4220", 51, self.cena_modelu("4220"))])
        _, wynik, out = uruchom("aktualizacja", raport=raport)
        self.assertEqual(wynik["do_aktualizacji"], 0)
        self.assertEqual(self.czytaj(out / "ebay-revise.csv"), [])
        self.assertEqual(self.ilosci(out / "ebay-revise-stany.csv"), {"4220": self.mapuj(51)})

    def test_ponizej_dziesieciu_schodzi_do_zera_tylko_w_pomocniczym(self):
        """Prawdziwy plik ma zostac nietkniety: to on mowi prawde o magazynie."""
        raport = self.aktywne([("4220", 5, "100.0"), ("4242", 5, "100.0"),
                               ("3809", 5, "100.0")])
        _, _, out = uruchom("aktualizacja", raport=raport)
        # 4242 ma w feedzie 1 sztuke, 3809 - szesc.
        self.assertEqual(self.ilosci(out / "ebay-revise.csv"),
                         {"4220": "51", "4242": "1", "3809": "6"})
        self.assertEqual(self.ilosci(out / "ebay-revise-stany.csv"),
                         {"4220": self.mapuj(51), "4242": self.mapuj(1),
                          "3809": self.mapuj(6)})

    def test_zerowanie_jest_w_obu_plikach(self):
        """SKU zniknelo z feedu - to zdjecie aukcji, nie dawkowanie zapasu,
        wiec oba pliki musza je zerowac tak samo."""
        raport = self.aktywne([("4220", 5, "100.0"), ("4242", 5, "100.0"),
                               ("3809", 5, "100.0"), ("NIE-MA-W-FEEDZIE", 4, "100.0")])
        _, wynik, out = uruchom("aktualizacja", raport=raport)
        self.assertEqual(wynik["w_tym_zerowanych"], 1)
        for nazwa in ("ebay-revise.csv", "ebay-revise-stany.csv"):
            self.assertEqual(self.ilosci(out / nazwa).get("NIE-MA-W-FEEDZIE"), "0", nazwa)

    def test_blokada_zerowania_nie_zostawia_zadnego_pliku(self):
        """Bezpiecznik masowego zerowania musi zatrzymac oba pliki naraz.
        Gdyby zatrzymal tylko prawdziwy, wgralibysmy zdjecie aukcji tylnymi
        drzwiami - przez plik pomocniczy. Raport tez musi pokazac zero, bo
        inaczej strona obiecuje plik, ktorego nie ma."""
        raport = self.aktywne([("4220", 5, "100.0"), ("ZNIKNELO-1", 4, "100.0"),
                               ("ZNIKNELO-2", 4, "100.0")])
        _, wynik, out = uruchom("aktualizacja", raport=raport)
        self.assertFalse(wynik["ok"])
        self.assertFalse((out / "ebay-revise.csv").exists())
        self.assertFalse((out / "ebay-revise-stany.csv").exists())
        self.assertEqual(wynik["do_aktualizacji"], 0)
        self.assertEqual(wynik["do_aktualizacji_ograniczone"], 0)

    def test_pomocniczy_nie_powstaje_poza_aktualizacja(self):
        for tryb in ("pierwsze", "nowe", "test"):
            _, wynik, out = uruchom(tryb)
            self.assertFalse((out / "ebay-revise-stany.csv").exists(), tryb)
            self.assertIsNone(wynik["stany_ograniczone"], tryb)


class ModelCeny(unittest.TestCase):
    """Cena liczona od konca: od tego, ile ma zostac na koncie.

    Stara metoda brala cene z feedu / kurs + stala doplata 20 €. Na tanim
    sprzecie doplata byla za duza, na drogim nie pokrywala nawet prowizji -
    przy ofercie za 1254 € brakowalo 69 €.
    """

    def ustawienia(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        s = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        # Kupon promocyjny ZERUJEMY: ta klasa bada model bazowy, a nie akcje.
        # W czasie promocji w repo stoi np. 0.05 i bez tego trzy ponizsze testy
        # oblatuja - czyli workflow pada na kroku "Uruchom testy" i przebieg nie
        # generuje nic. Zdarzylo sie 15.10.2026. Kupon ma wlasna klase testow.
        return generate, dict(s, cena={**s["cena"], "kupon": 0})

    def oferta(self, pln):
        import xml.etree.ElementTree as ET
        return ET.fromstring(f'<o price="{pln}" stock="1"><cat>Laptopy</cat></o>')

    def test_cena_oddaje_wartosc_towaru(self):
        """Sedno modelu. Po oddaniu VAT, oplat i wysylki ma zostac dokladnie
        tyle, ile towar jest wart netto - czyli cena z feedu bez polskiego VAT."""
        generate, s = self.ustawienia()
        c, kurs = s["cena"], 4.3775
        for pln in (59, 799, 1499, 5399):
            cena = generate.cena_eur(self.oferta(pln), {"settings": s, "rate": kurs})
            cel = pln / (1 + c["vat_zrodla"]/100) / kurs
            zostaje = (cena / (1 + c["vat_wzoru"]/100)
                       - cena * (c["prowizja"] + c["ads"]) - c["wysylka_eur"])
            # zaokraglenie ceny w gore do pelnego euro daje co najwyzej 1 € nadwyzki
            self.assertGreaterEqual(zostaje, cel - 0.01, f"{pln} zl: {zostaje:.2f} < cel {cel:.2f}")
            self.assertLess(zostaje - cel, 1.0, f"{pln} zl: nadwyzka {zostaje-cel:.2f} € za duza")

    def test_polski_vat_jest_zdejmowany(self):
        """Mutacja, ktora wczesniej przechodzila niezauwazona: bez dzielenia
        przez vat_zrodla kazda cena rosla o 23% i nikt by tego nie zlapal."""
        generate, s = self.ustawienia()
        cena = generate.cena_eur(self.oferta(1499), {"settings": s, "rate": 4.3775})
        bez_vat = 1499 / 4.3775
        z_vat = 1499 / (1 + s["cena"]["vat_zrodla"]/100) / 4.3775
        m = 1/(1 + s["cena"]["vat_wzoru"]/100) - s["cena"]["prowizja"] - s["cena"]["ads"]
        self.assertAlmostEqual(cena, math.ceil((z_vat + s["cena"]["wysylka_eur"])/m), delta=1)
        self.assertLess(cena, math.ceil((bez_vat + s["cena"]["wysylka_eur"])/m) - 50,
                        "cena wyglada, jakby polski VAT nie byl zdejmowany")

    def test_dopisek_kraju_rozroznia_rynki(self):
        generate, s = self.ustawienia()
        wyniki = {}
        for kod in ("de", "it"):
            kraj = json.loads((ROOT / "config" / "kraje" / f"{kod}.json").read_text(encoding="utf-8"))
            # prowizje wyrownane do niemieckiej, zeby zostal sam dopisek
            ust = dict(s, cena={**s["cena"], **(kraj.get("cena") or {}),
                                "prowizja": s["cena"]["prowizja"]})
            wyniki[kod] = generate.cena_eur(self.oferta(1499), {"settings": ust, "rate": 4.3775})
        self.assertEqual(wyniki["it"] - wyniki["de"], 1, f"{wyniki}")

    def test_prowizja_kraju_i_profilu(self):
        """eBay.it ma wyzsza prowizje niz eBay.de, a profil produktu (akcesoria
        12%) nadpisuje prowizje kraju - tak samo jak robi to z ADS."""
        generate, s = self.ustawienia()
        it = json.loads((ROOT / "config" / "kraje" / "it.json").read_text(encoding="utf-8"))
        self.assertGreater(it["cena"]["prowizja"], s["cena"]["prowizja"])
        cfg = {"settings": s, "rate": 4.3775}
        zwykla = generate.cena_eur(self.oferta(1499), cfg)
        akcesoria = generate.cena_eur(self.oferta(1499), cfg, {"prowizja": 0.12})
        c = s["cena"]
        cel = 1499 / (1 + c["vat_zrodla"]/100) / 4.3775
        m = 1/(1 + c["vat_wzoru"]/100) - 0.12 - c["ads"]
        self.assertEqual(akcesoria, math.ceil((cel + c["wysylka_eur"]) / m) + int(c.get("dopisek_eur", 0)))
        self.assertGreater(akcesoria, zwykla)

    def test_wraca_ta_sama_kwota_w_zlotowkach(self):
        """Pelna petla: zlotowki -> euro -> cena -> sprzedaz -> z powrotem zlotowki.

        Sprawdzane na cenach z prawdziwego feedu, od 59 zl do 5399 zl. Przy
        kupujacym ze stawka rowna zalozeniu cenowemu ma wrocic dokladnie tyle,
        ile towar jest wart netto - z dokladnoscia do zaokraglenia ceny w gore.
        """
        generate, s = self.ustawienia()
        c, kurs = s["cena"], 4.3775
        for pln in (59, 299, 799, 1149, 1499, 2999, 5399):
            cena = generate.cena_eur(self.oferta(pln), {"settings": s, "rate": kurs})
            netto_pln = pln / (1 + c["vat_zrodla"] / 100)
            wraca = (cena / (1 + c["vat_wzoru"] / 100)
                     - cena * (c["prowizja"] + c["ads"]) - c["wysylka_eur"]) * kurs
            self.assertGreaterEqual(wraca, netto_pln - 0.01,
                                    f"{pln} zl -> wraca {wraca:.2f} zl, czyli MNIEJ")
            # zaokraglenie w gore do pelnego euro to najwyzej 1 € nadwyzki
            self.assertLess(wraca - netto_pln, kurs,
                            f"{pln} zl -> nadwyzka {wraca-netto_pln:.2f} zl za duza")

    def test_nizszy_vat_kupujacego_daje_wiecej_nigdy_mniej(self):
        """Oferta ma jedna cene, a VAT zalezy od kraju kupujacego. Zalozenie
        cenowe 23% ma byc BEZPIECZNE: kazdy rynek ponizej tej stawki musi dac
        nadwyzke, nie niedobor."""
        generate, s = self.ustawienia()
        c, kurs = s["cena"], 4.3775
        cena = generate.cena_eur(self.oferta(1499), {"settings": s, "rate": kurs})
        netto_pln = 1499 / (1 + c["vat_zrodla"] / 100)
        poprzednia = None
        for vat in (19, 20, 21, 22, 23):
            wraca = (cena / (1 + vat / 100)
                     - cena * (c["prowizja"] + c["ads"]) - c["wysylka_eur"]) * kurs
            self.assertGreaterEqual(wraca, netto_pln - 0.01, f"VAT {vat}%: niedobor")
            if poprzednia is not None:
                self.assertLess(wraca, poprzednia, f"VAT {vat}%: wyzszy VAT ma dawac mniej")
            poprzednia = wraca

    def test_oplaty_ponad_marze_zatrzymuja_przebieg(self):
        """Gdyby ktos wpisal prowizje 90%, cena nie istnieje. Lepiej wyjatek
        z nazwanym powodem niz ujemna albo absurdalna liczba w pliku."""
        generate, s = self.ustawienia()
        chore = dict(s, cena={**s["cena"], "prowizja": 0.9})
        with self.assertRaises(ValueError):
            generate.cena_eur(self.oferta(1499), {"settings": chore, "rate": 4.3775})


class KuponPromocyjny(unittest.TestCase):
    """Rabat, ktory kupujacy odlicza przy kasie i ktory placimy MY.

    Pulapka, pod ktora ten test jest podstawiony: podniesienie ceny o te same
    10% NIE pokrywa 10% rabatu, bo rabat schodzi z ceny JUZ podniesionej.
    Prawidlowa podwyzka to 1/(1-kupon), czyli 11,11% przy rabacie 10%.
    """

    def ustawienia(self, **kupon):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        s = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        return generate, dict(s, cena={**s["cena"], **kupon})

    def oferta(self, pln):
        import xml.etree.ElementTree as ET
        return ET.fromstring(f'<o price="{pln}" stock="1"><cat>Laptopy</cat></o>')

    def zostaje(self, cena_wystawiona, c, kupon, kurs=4.3775, ads=None):
        """Ile wplywa na konto netto, gdy kupujacy uzyl kuponu.

        Limit czytamy z przekazanego bloku 'cena', nie z repo - inaczej wpisanie
        limitu do settings.json podmieniloby testom scenariusz pod nogami
        (raz sie to stalo: test GW24 liczyl rabat 10%, a akcja obcinala go do
        limitu, wiec oblal sie mimo poprawnego kodu).
        """
        limit = float(c.get("kupon_max_eur", 0) or 0)
        rabat = cena_wystawiona * kupon
        if limit:
            rabat = min(rabat, limit)
        placi = cena_wystawiona - rabat
        return (placi / (1 + c["vat_wzoru"] / 100)
                - placi * (c["prowizja"] + (c["ads"] if ads is None else ads))
                - c["wysylka_eur"]) * kurs

    def test_zero_nie_zmienia_niczego(self):
        """Kupon rowny zero ma dawac ceny identyczne jak brak tego pola.

        NIE sprawdzamy, jaka liczba stoi w repo. Taki warunek tu kiedys byl
        i w dniu wlaczenia akcji zablokowal caly workflow - test przechodzil
        tylko wtedy, gdy promocji nie bylo.
        """
        generate, s = self.ustawienia(kupon=0)
        bez = dict(s, cena={k: v for k, v in s["cena"].items() if k != "kupon"})
        for pln in (59, 799, 1499, 5399):
            self.assertEqual(
                generate.cena_eur(self.oferta(pln), {"settings": s, "rate": 4.3775}),
                generate.cena_eur(self.oferta(pln), {"settings": bez, "rate": 4.3775}),
                f"{pln} zl")

    def test_po_rabacie_wraca_wartosc_towaru(self):
        """Sedno. Kupujacy uzywa kuponu, a na koncie ma zostac dokladnie tyle,
        ile towar jest wart netto w zlotowkach.

        'kupon_max_eur=0' podane WPROST, bo ten test bada czysta sciezke
        procentowa - limit ma swoje wlasne testy.
        """
        generate, s = self.ustawienia(kupon=0.10, kupon_max_eur=0)
        c, kurs = s["cena"], 4.3775
        for pln in (59, 299, 799, 1149, 1499, 2999, 5399):
            cena = generate.cena_eur(self.oferta(pln), {"settings": s, "rate": kurs})
            netto_pln = pln / (1 + c["vat_zrodla"] / 100)
            wraca = self.zostaje(cena, c, 0.10, kurs)
            self.assertGreaterEqual(wraca, netto_pln - 0.01,
                                    f"{pln} zl: po kuponie wraca {wraca:.2f} zl, czyli MNIEJ")
            self.assertLess(wraca - netto_pln, kurs + 1,
                            f"{pln} zl: nadwyzka {wraca-netto_pln:.2f} zl za duza")

    def test_podwyzka_o_sam_procent_kuponu_jest_za_mala(self):
        """Mutacja, ktora musi oblac: 'cena * (1 + kupon)' zamiast
        'cena / (1 - kupon)'. Rozni sie o niecale 1,3% i wlasnie dlatego
        latwo ja przegapic okiem."""
        generate, s = self.ustawienia(kupon=0.10, kupon_max_eur=0)
        c, kurs = s["cena"], 4.3775
        baza = generate.cena_eur(self.oferta(1499), {"settings": dict(s, cena={**c, "kupon": 0}),
                                                     "rate": kurs})
        naiwna = math.ceil(baza * 1.10)
        poprawna = generate.cena_eur(self.oferta(1499), {"settings": s, "rate": kurs})
        self.assertGreater(poprawna, naiwna, "poprawna podwyzka musi byc wyzsza niz +10%")
        netto_pln = 1499 / (1 + c["vat_zrodla"] / 100)
        self.assertLess(self.zostaje(naiwna, c, 0.10, kurs), netto_pln,
                        "test nie dowodzi niczego: +10% wystarczylo")
        self.assertGreaterEqual(self.zostaje(poprawna, c, 0.10, kurs), netto_pln - 0.01)

    def test_limit_rabatu_podnosi_cene_tylko_o_limit(self):
        """'10%, maksymalnie 50 EUR'. Drogi sprzet dostaje rabat kwotowy, wiec
        nie ma po co podnosic go procentowo - wystarczy doliczyc limit."""
        generate, s = self.ustawienia(kupon=0.10, kupon_max_eur=50)
        c, kurs = s["cena"], 4.3775
        bez = dict(s, cena={**c, "kupon": 0})
        for pln in (999, 1499, 4999, 9999):
            baza = generate.cena_eur(self.oferta(pln), {"settings": bez, "rate": kurs})
            cena = generate.cena_eur(self.oferta(pln), {"settings": s, "rate": kurs})
            self.assertLessEqual(cena - baza, 51, f"{pln} zl: podwyzka {cena-baza} € ponad limit")
            netto_pln = pln / (1 + c["vat_zrodla"] / 100)
            self.assertGreaterEqual(self.zostaje(cena, c, 0.10, kurs), netto_pln - 0.01,
                                    f"{pln} zl: niedobor przy limicie rabatu")

    def test_limit_nie_rusza_taniego_sprzetu(self):
        """Ponizej progu limit nie dziala, wiec cena ma byc identyczna jak bez
        limitu. Inaczej 'maks. 50 €' podnosiloby kazda cene o 50 €.

        Oba warianty podaja limit WPROST (50 kontra 0). Wczesniej strona 'bez
        limitu' brala go z repo i w chwili, gdy limit tam wpisano, test
        porownywal dwa identyczne ustawienia - czyli nie sprawdzal nic.
        """
        generate, s = self.ustawienia(kupon=0.10, kupon_max_eur=50)
        _, bez_limitu = self.ustawienia(kupon=0.10, kupon_max_eur=0)
        prog = 50 / 0.10
        for pln in (59, 299, 799):
            cena = generate.cena_eur(self.oferta(pln), {"settings": s, "rate": 4.3775})
            self.assertLess(cena, prog, f"{pln} zl: cena {cena} € nie jest ponizej progu limitu")
            self.assertEqual(
                cena,
                generate.cena_eur(self.oferta(pln), {"settings": bez_limitu, "rate": 4.3775}),
                f"{pln} zl")

    def test_kupon_dziala_na_wariancie_gw24(self):
        """GW24 ma wlasne ADS 10%. Kupon musi liczyc sie PO oplatach wariantu,
        inaczej blizniak traci wiecej niz oryginal.

        Liczone z limitem i bez. GW24 jest drozszy od oryginalu, wiec wpada
        w limit najszybciej - i wlasnie tu kiedys oblal sie test, ktory mial
        rabat 10% zaszyty na sztywno.
        """
        for limit in (0, 50):
            generate, s = self.ustawienia(kupon=0.10, kupon_max_eur=limit)
            c, kurs = s["cena"], 4.3775
            profil = {"mnoznik_ceny": 1.2, "ads": 0.10}
            cena = generate.cena_eur(self.oferta(1499), {"settings": s, "rate": kurs}, profil)
            wraca = self.zostaje(cena, c, 0.10, kurs, ads=profil["ads"])
            cel = 1499 / (1 + c["vat_zrodla"] / 100) * 1.2
            self.assertGreaterEqual(wraca, cel - 0.01,
                                    f"GW24, limit {limit}: wraca {wraca:.2f}, cel {cel:.2f}")

    def test_zywa_konfiguracja_z_repo_trzyma_sie_kupy(self):
        """Bierze kupon i limit DOKLADNIE takie, jakie stoja w repo.

        Jedyny test liczacy na wartosciach uzywanych w prawdziwym przebiegu.
        Musi przechodzic i przy kuponie wylaczonym, i w trakcie akcji - a oblac
        wtedy, gdy ktos wpisze wartosc, przy ktorej nie wraca wartosc netto
        towaru. Reszta klasy podaje kupon wprost, wiec bez tego testu zadna
        liczba z repo nie byla sprawdzana.
        """
        generate, s = self.ustawienia()
        c, kurs = s["cena"], 4.3775
        kupon = float(c.get("kupon", 0) or 0)
        for pln in (59, 299, 799, 1499, 2999, 5399, 9999):
            cena = generate.cena_eur(self.oferta(pln), {"settings": s, "rate": kurs})
            netto_pln = pln / (1 + c["vat_zrodla"] / 100)
            wraca = self.zostaje(cena, c, kupon, kurs)
            self.assertGreaterEqual(
                wraca, netto_pln - 0.01,
                f"{pln} zl przy kuponie {kupon:.0%} z repo: wraca {wraca:.2f} zl, "
                f"czyli MNIEJ niz {netto_pln:.2f} zl")

    def test_limit_z_repo_trzyma_sie_kupy(self):
        """Pilnuje LICZBY, ktora stoi w settings.json - nie wymyslonego przykladu.

        Limit bierzemy z repo i wlaczamy do niego kupon 10%: na calej rozpietosci
        cen musi dalej wracac wartosc netto towaru. Gdyby ktos wpisal limit
        bezsensowny, ten test ma oblac zanim pojdzie to na eBaya.
        """
        generate, czysty = self.ustawienia()
        limit = float(czysty["cena"].get("kupon_max_eur", 0) or 0)
        generate, s = self.ustawienia(kupon=0.10)
        c, kurs = s["cena"], 4.3775
        self.assertEqual(float(c["kupon_max_eur"]), limit, "limit ma pochodzic z repo")
        for pln in (59, 299, 799, 1499, 2999, 5399, 9999):
            cena = generate.cena_eur(self.oferta(pln), {"settings": s, "rate": kurs})
            netto_pln = pln / (1 + c["vat_zrodla"] / 100)
            wraca = self.zostaje(cena, c, 0.10, kurs)
            self.assertGreaterEqual(wraca, netto_pln - 0.01,
                                    f"{pln} zl przy limicie {limit} €: wraca {wraca:.2f} zl, "
                                    f"czyli MNIEJ niz {netto_pln:.2f} zl")
            if limit:
                bez = generate.cena_eur(
                    self.oferta(pln), {"settings": dict(s, cena={**c, "kupon": 0})}
                    | {"rate": kurs})
                self.assertLessEqual(cena - bez, limit + 1,
                                     f"{pln} zl: podwyzka {cena-bez} € ponad limit {limit} €")

    def test_bledny_kupon_zatrzymuje_przebieg(self):
        """Kupon 1.0 to cena nieskonczona, ujemny to obnizka w przebraniu.
        Lepiej wyjatek niz absurdalna liczba w pliku na eBaya."""
        generate, _ = self.ustawienia()
        for zly in (1, 1.5, -0.1):
            _, s = self.ustawienia(kupon=zly)
            with self.assertRaises(ValueError, msg=f"kupon {zly} przeszedl"):
                generate.cena_eur(self.oferta(1499), {"settings": s, "rate": 4.3775})

    def test_kraj_moze_miec_wlasny_kupon(self):
        """Promocja bywa na jednym rynku. Blok 'cena' kraju nadpisuje baze,
        wiec DE moze miec kupon, a IT nie - bez zmian w kodzie.

        Baza podaje kupon 0 WPROST: gdy repo mialo juz 0.10, test porownywal
        dwa identyczne ustawienia i oblatywal.
        """
        generate, s = self.ustawienia(kupon=0)
        baza = generate.cena_eur(self.oferta(1499), {"settings": s, "rate": 4.3775})
        z_kuponem = dict(s, cena={**s["cena"], "kupon": 0.10})
        self.assertGreater(
            generate.cena_eur(self.oferta(1499), {"settings": z_kuponem, "rate": 4.3775}),
            baza)

    def test_opis_modelu_mowi_o_kuponie(self):
        """Opis idzie na strone i do raportu. Podniesione ceny bez slowa
        wyjasnienia to pulapka na samego siebie za miesiac."""
        generate, s = self.ustawienia(kupon=0.10, kupon_max_eur=50)
        opis = generate.opis_modelu_ceny(s["cena"])
        self.assertIn("kupon 10%", opis)
        self.assertIn("50 €", opis)
        # Kupon wylaczony podajemy WPROST - w czasie akcji repo ma go wlaczonego.
        generate, czysty = self.ustawienia(kupon=0)
        self.assertNotIn("kupon", generate.opis_modelu_ceny(czysty["cena"]))


class Wygasanie(unittest.TestCase):
    """eBay zaklada oferty na 30 dni, mimo ze plik prosi o GTC.

    Bez ostrzegania o wygasnieciu dowiadujemy sie o nim dopiero z nagle
    pustego raportu aktywnych - czyli juz po fakcie, gdy caly katalog zszedl.
    """

    def generate(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        return generate

    def test_czyta_format_daty_z_ebaya(self):
        g = self.generate()
        self.assertEqual(g.data_konca("Sep-25-26 03:26:55 PDT"),
                         __import__("datetime").datetime(2026, 9, 25, 3, 26, 55))

    def test_nieznana_data_nie_wywraca_przebiegu(self):
        """Raport z eBaya potrafi zmienic format. Lepiej stracic ostrzezenie
        niz caly przebieg, wiec nieparsowalna data ma dawac None."""
        g = self.generate()
        for zla in ("", None, "brak", "2026-09-25", "Sep-25-26"):
            self.assertIsNone(g.data_konca(zla), repr(zla))

    def test_liczy_tylko_te_z_najblizszych_dni(self):
        from datetime import datetime, timedelta
        g = self.generate()
        teraz = datetime.now()
        aktywne = {
            "A": {"koniec": teraz + timedelta(days=1)},
            "B": {"koniec": teraz + timedelta(days=6)},
            "C": {"koniec": teraz + timedelta(days=30)},
            "D": {"koniec": None},
        }
        wynik = g.wygasajace(aktywne, 7)
        self.assertEqual(wynik["ile"], 2)
        self.assertEqual(wynik["z_ilu_aktywnych"], 4)
        self.assertEqual(wynik["bez_daty_zakonczenia"], 1)

    def test_raport_niesie_ostrzezenie(self):
        _, raport, _ = uruchom("aktualizacja")
        self.assertIn("wygasaja", raport)
        self.assertIn("w_ciagu_dni", raport["wygasaja"])


class SkuReczne(unittest.TestCase):
    """Aukcje prowadzone poza generatorem.

    Tryb 'aktualizacja' zeruje kazde aktywne SKU nieobecne w feedzie. Oferta
    wystawiona recznie (tablet, ktorego kategorii generator nie obsluguje) nie
    ma jak trafic do feedu, wiec pierwszy przebieg po jej wystawieniu zdjalby
    ja z eBaya. Lista recznych SKU jest jedyna rzecza, ktora ja chroni.
    """

    NAGLOWEK = DuplikatWAktualizacji.NAGLOWEK

    def srodowisko(self, aktywne, lista=None, serwis="DE"):
        """aktywne: (sku, ilosc). lista: tresc pliku sku-reczne.csv albo None."""
        katalog = Path(tempfile.mkdtemp())
        linie = [self.NAGLOWEK]
        for numer, (sku, ilosc) in enumerate(aktywne, start=307000000000):
            linie.append(f"{numer},Testowa oferta,,{sku},{ilosc},FIXED_PRICE,EUR,390.0,,,"
                         f"390.0,0,,,,,PC Laptops,177,,,Used,{serwis}")
        raport = katalog / "aktywne.csv"
        raport.write_text("\n".join(linie) + "\n", encoding="utf-8")
        plik = katalog / "sku-reczne.csv"
        plik.write_text(lista if lista is not None else "SKU;ilosc\n", encoding="utf-8")
        return raport, plik

    def uruchom(self, raport, plik, kraj=None):
        out = Path(tempfile.mkdtemp())
        wynik = subprocess.run(
            [sys.executable, str(ROOT / "src" / "generate.py"), "--tryb", "aktualizacja",
             "--feed-file", str(FIXTURE), "--raport", str(raport), "--nbp-rate", "4.26",
             "--min-produktow", "1", "--sku-reczne", str(plik), "--output-dir", str(out)]
            + (["--kraj", kraj] if kraj else []),
            check=False, capture_output=True)
        if wynik.returncode not in (0, 2):
            raise AssertionError(wynik.stderr.decode("utf-8", "replace")[-1500:])
        raport_json = json.loads((out / "generation-report.json").read_text(encoding="utf-8"))
        return raport_json, out

    def ilosci(self, out, nazwa="ebay-revise.csv"):
        sciezka = out / nazwa
        if not sciezka.exists():
            return {}
        with sciezka.open(encoding="utf-8-sig") as uchwyt:
            rows = list(csv.reader(uchwyt))
        return {w[11]: (w[8], w[6]) for w in rows[2:] if w}

    # 4220, 4242 i 3809 sa w fixture; RECZNY-1 nie jest - i o to chodzi.
    AKTYWNE = [("4220", 5), ("4242", 5), ("3809", 5), ("RECZNY-1", 20)]

    def test_bez_listy_reczne_sku_jest_zerowane(self):
        """Bramka wyjsciowa: gdyby to przestalo byc prawda, cala lista
        stalaby sie zbedna i test ponizej nic by nie dowodzil."""
        raport, plik = self.srodowisko(self.AKTYWNE, lista="SKU;ilosc\n")
        wynik, out = self.uruchom(raport, plik)
        self.assertEqual(wynik["w_tym_zerowanych"], 1)
        self.assertEqual(self.ilosci(out).get("RECZNY-1", ("brak",))[0], "0")

    def test_z_lista_sku_nie_jest_zerowane(self):
        raport, plik = self.srodowisko(self.AKTYWNE, lista="SKU;ilosc\nRECZNY-1;20\n")
        wynik, out = self.uruchom(raport, plik)
        self.assertEqual(wynik["w_tym_zerowanych"], 0)
        self.assertEqual(wynik["sku_reczne"]["chronionych_przed_zerowaniem"], ["RECZNY-1"])
        self.assertNotIn("RECZNY-1", self.ilosci(out))

    def test_rozjechana_ilosc_jest_poprawiana_a_cena_nie(self):
        """Na eBayu 5 szt., w pliku 20 -> Revise z 20. Cena musi zostac ta
        z aukcji: generator nie zna ceny takiego towaru i nie moze zgadywac."""
        raport, plik = self.srodowisko(
            [("4220", 5), ("4242", 5), ("3809", 5), ("RECZNY-1", 5)],
            lista="SKU;ilosc\nRECZNY-1;20\n")
        wynik, out = self.uruchom(raport, plik)
        self.assertEqual(wynik["sku_reczne"]["poprawiono_ilosc"], 1)
        self.assertEqual(self.ilosci(out)["RECZNY-1"], ("20", "390.0"))

    def test_pusta_ilosc_znaczy_nie_ruszaj_wcale(self):
        raport, plik = self.srodowisko(
            [("4220", 5), ("4242", 5), ("3809", 5), ("RECZNY-1", 7)],
            lista="SKU;ilosc\nRECZNY-1;\n")
        wynik, out = self.uruchom(raport, plik)
        self.assertEqual(wynik["w_tym_zerowanych"], 0)
        self.assertEqual(wynik["sku_reczne"]["poprawiono_ilosc"], 0)
        self.assertNotIn("RECZNY-1", self.ilosci(out))

    def test_wpis_reczny_wygrywa_z_progami_stanow(self):
        """20 szt. wpadloby w przedzial 10-99 i zeszlo do 8. Wpis reczny to
        juz swiadoma decyzja - plik pomocniczy nie moze jej poprawiac."""
        raport, plik = self.srodowisko(
            [("4220", 5), ("4242", 5), ("3809", 5), ("RECZNY-1", 5)],
            lista="SKU;ilosc\nRECZNY-1;20\n")
        _, out = self.uruchom(raport, plik)
        self.assertEqual(self.ilosci(out, "ebay-revise-stany.csv")["RECZNY-1"][0], "20")

    def test_prawdziwy_plik_zawsze_mowi_prawde_o_magazynie(self):
        """SKU z listy, ktore JEST w feedzie, nie moze zamrozic prawdziwego
        stanu w prawdziwym pliku - inaczej lista po cichu psulaby produkt."""
        raport, plik = self.srodowisko(self.AKTYWNE, lista="SKU;ilosc\n4220;20\nRECZNY-1;20\n")
        wynik, out = self.uruchom(raport, plik)
        self.assertEqual(wynik["sku_reczne"]["w_feedzie_wiec_prawdziwy_plik_bez_zmian"], ["4220"])
        # 4220 ma w fixture 51 sztuk i w prawdziwym pliku ma dostac 51, nie 20.
        self.assertEqual(self.ilosci(out)["4220"][0], "51")

    def test_wpis_nadpisuje_prog_w_pliku_stanow(self):
        """To jest sens listy dla towaru, ktory schodzi lepiej: prog dalby 8
        (51 szt. wpada w przedzial 51-99), a Ty chcesz pokazywac 20."""
        raport, plik = self.srodowisko(self.AKTYWNE, lista="SKU;ilosc\n4220;20\n")
        wynik, out = self.uruchom(raport, plik)
        self.assertEqual(wynik["sku_reczne"]["nadpisaly_prog_w_pliku_stanow"], 1)
        self.assertEqual(self.ilosci(out, "ebay-revise-stany.csv")["4220"][0], "20")
        self.assertEqual(self.ilosci(out)["4220"][0], "51")

    def test_wpis_nigdy_nie_przekroczy_stanu_magazynu(self):
        """3809 ma w fixture 6 sztuk. Wpis '50' nie moze zrobic z tego 50 -
        sprzedalibysmy czterdziesci cztery sztuki, ktorych nie ma."""
        raport, plik = self.srodowisko(self.AKTYWNE, lista="SKU;ilosc\n3809;50\n")
        wynik, out = self.uruchom(raport, plik)
        self.assertEqual(self.ilosci(out, "ebay-revise-stany.csv")["3809"][0], "6")
        self.assertTrue(any("3809" in x for x in wynik["sku_reczne"]["przyciete_do_stanu_magazynu"]),
                        wynik["sku_reczne"])

    def test_nieliczbowa_ilosc_zatrzymuje_przebieg(self):
        raport, plik = self.srodowisko(self.AKTYWNE, lista="SKU;ilosc\nRECZNY-1;dwadziescia\n")
        wynik, out = self.uruchom(raport, plik)
        self.assertFalse(wynik["ok"])
        self.assertTrue(any("nieliczbowa ilosc" in b for b in wynik["blokady"]), wynik["blokady"])
        self.assertFalse((out / "ebay-revise.csv").exists())

    # 4.12.2026: wpis bez kraju obejmuje kazdy rynek, wpis z krajem tylko swoj.
    AKTYWNE_IT = [("4220ITT", 5), ("4242ITT", 5), ("3809ITT", 5), ("RECZNY-1ITT", 7)]

    def it(self, lista):
        raport, plik = self.srodowisko(self.AKTYWNE_IT, lista="SKU;ilosc\n" + lista, serwis="IT")
        return self.uruchom(raport, plik, kraj="it")

    def test_goly_wpis_ilosci_dziala_na_innym_rynku(self):
        wynik, out = self.it("4220;0\nRECZNY-1;\n")
        self.assertTrue(wynik["ok"], wynik["blokady"])
        self.assertEqual(self.ilosci(out, "ebay-revise-stany.csv")["4220ITT"][0], "0")
        self.assertEqual(self.ilosci(out)["4220ITT"][0], "51", "prawdziwy plik dalej mowi prawde")
        # goly pusty wpis chroni reczna aukcje wloska przed zerowaniem
        self.assertEqual(wynik["w_tym_zerowanych"], 0)
        self.assertIn("RECZNY-1ITT", wynik["sku_reczne"]["chronionych_przed_zerowaniem"])
        self.assertEqual(wynik["sku_reczne"]["wpisow"], 2)

    def test_goly_wpis_z_liczba_poprawia_reczna_aukcje_innego_rynku(self):
        wynik, out = self.it("RECZNY-1;3\n")
        self.assertEqual(wynik["sku_reczne"]["poprawiono_ilosc"], 1)
        self.assertEqual(self.ilosci(out)["RECZNY-1ITT"], ("3", "390.0"))

    def test_wpis_z_krajem_wygrywa_z_golym(self):
        _, out = self.it("4220;0\n4220ITT;20\nRECZNY-1;3\nRECZNY-1ITT;\n")
        self.assertEqual(self.ilosci(out, "ebay-revise-stany.csv")["4220ITT"][0], "20")
        self.assertNotIn("RECZNY-1ITT", self.ilosci(out), "pusty wpis wloski = nie ruszaj")

    def test_wpis_innego_rynku_nie_dziala(self):
        wynik, out = self.it("4220FRA;0\n4220DE;0\n")
        self.assertNotEqual(self.ilosci(out, "ebay-revise-stany.csv")["4220ITT"][0], "0")
        self.assertEqual(wynik["w_tym_zerowanych"], 1, "RECZNY-1ITT bez wpisu jest zerowany")

    def test_rozpisanie_golych_wpisow_na_rynek(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        rynki = {"DE", "ITT", "SPAIN", "FRA"}
        lista = {"3888": 5, "3888FRA": 2, "3888ITT": 1, "3888GW24": None, "4771DE": 0,
                 "SHOPER-ID:10207": 0, "WSHOPER-ID:1-8GB-256GB-GW24": 3, "SHOPER-ID:5-FRA": 7}
        widok = generate.reczne_dla_rynku(lista, "FRA", rynki)
        self.assertEqual(widok["3888FRA"], 2, "wpis z krajem wygrywa z golym")
        self.assertIsNone(widok["3888GW24FRA"])
        self.assertEqual(widok["SHOPER-ID:10207-FRA"], 0)
        self.assertEqual(widok["WSHOPER-ID:1-8GB-256GB-GW24-FRA"], 3)
        self.assertEqual(widok["SHOPER-ID:5-FRA"], 7)
        self.assertNotIn("3888ITTFRA", widok)
        self.assertNotIn("4771DEFRA", widok)
        self.assertNotIn("SHOPER-ID:5-FRA-FRA", widok)
        self.assertEqual({k: v for k, v in widok.items() if k in lista}, lista, "plik zostaje")
        self.assertEqual(generate.reczne_dla_rynku(lista, "ITT", rynki)["3888ITT"], 1)
        self.assertEqual(generate.reczne_dla_rynku(lista, "SPAIN", rynki)["3888SPAIN"], 5)
        self.assertEqual(generate.reczne_dla_rynku(lista, "", rynki), lista)
        # Prawdziwe config/kraje/*.json: kazdy z czterech rynkow testu tam jest. Rownosci
        # nie sprawdzamy - nowy rynek (NL od 22.12.2026) nie moze wywracac tego testu.
        self.assertLessEqual(rynki, generate.sufiksy_wszystkich_rynkow())

    def test_brak_pliku_nie_jest_bledem(self):
        raport, plik = self.srodowisko(self.AKTYWNE)
        wynik, _ = self.uruchom(raport, Path(plik.parent / "nie-ma-takiego.csv"))
        self.assertTrue(wynik["ok"])
        self.assertEqual(wynik["sku_reczne"], "lista pusta albo brak pliku")


class CenyReczne(unittest.TestCase):
    """Reczna cena w ZLOTOWKACH - podmiana WEJSCIA do wzoru, nie jego wyniku.

    Dzieki temu kurs, VAT, oplaty, kupon i mnoznik GW24 licza sie dalej same,
    a cena w euro przelicza sie od nowa przy kazdym przebiegu. Gdyby wpisywalo
    sie euro, oferta dryfowalaby razem z kursem i przy mocniejszej zlotowce
    schodzila ponizej wartosci towaru - bez zadnego sygnalu.

    Fixture: 4220 kosztuje 1100 zl, 3809 kosztuje 2329 zl.
    """

    KURS = 4.26

    def uruchom(self, lista, kraj=None, gw=None):
        katalog = Path(tempfile.mkdtemp())
        plik = katalog / "sku-reczne.csv"
        plik.write_text(lista, encoding="utf-8")
        out = Path(tempfile.mkdtemp())
        polecenie = [sys.executable, str(ROOT / "src" / "generate.py"), "--tryb", "pierwsze",
                     "--feed-file", str(FIXTURE), "--nbp-rate", str(self.KURS),
                     "--min-produktow", "1", "--sku-reczne", str(plik),
                     "--output-dir", str(out)]
        if kraj:
            polecenie += ["--kraj", kraj]
        if gw:
            lista_gw = katalog / "gw.csv"
            lista_gw.write_text(gw, encoding="utf-8")
            polecenie += ["--gw-lista", str(lista_gw)]
        wynik = subprocess.run(polecenie, check=False, capture_output=True)
        if wynik.returncode not in (0, 2):
            raise AssertionError(wynik.stderr.decode("utf-8", "replace")[-1500:])
        raport = json.loads((out / "generation-report.json").read_text(encoding="utf-8"))
        return raport, self.ceny(out)

    def ceny(self, out):
        wynik = {}
        for sciezka in sorted(out.glob("ebay-add*.csv")):
            with sciezka.open(encoding="utf-8-sig", newline="") as uchwyt:
                next(uchwyt)
                for wiersz in csv.DictReader(uchwyt, delimiter=";"):
                    if wiersz.get("CustomLabel"):
                        wynik[wiersz["CustomLabel"]] = float(wiersz["*StartPrice"])
        return wynik

    def z_wzoru(self, pln, kraj="de", profil=None):
        """Ile dalby wzor, gdyby TAKA cena stala w feedzie."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        import xml.etree.ElementTree as ET
        ustawienia = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        dane_kraju = json.loads((ROOT / "config" / "kraje" / f"{kraj}.json").read_text(encoding="utf-8"))
        ustawienia["cena"] = {**ustawienia["cena"], **(dane_kraju.get("cena") or {})}
        oferta = ET.fromstring(f'<o price="{pln}" stock="1"><cat>Laptopy</cat></o>')
        return float(generate.cena_eur(oferta, {"settings": ustawienia, "rate": self.KURS}, profil))

    def test_bez_kolumny_cena_nic_sie_nie_zmienia(self):
        """Bramka wyjsciowa: gdyby sama obecnosc kolumny ruszala ceny, kazdy
        kolejny test nie dowodzilby niczego."""
        _, bez = self.uruchom("SKU;ilosc\n4220;\n")
        _, z_kolumna = self.uruchom("SKU;ilosc;cena\n4220;;\n")
        self.assertEqual(bez, z_kolumna)
        self.assertEqual(bez["4220"], self.z_wzoru(1100))

    def test_cena_w_zlotowkach_liczy_sie_jak_cena_z_feedu(self):
        """Sedno: wpis 1400 ma dac dokladnie to, co dalby feed z cena 1400 zl."""
        _, ceny = self.uruchom("SKU;ilosc;cena\n4220;;1400\n")
        self.assertEqual(ceny["4220"], self.z_wzoru(1400))
        self.assertGreater(ceny["4220"], self.z_wzoru(1100))

    def test_cena_nizsza_od_feedu_jest_ignorowana(self):
        """Decyzja Marka: reczna cena dziala TYLKO w gore. Gdy dostawca podniesie
        cene w Shoperze powyzej recznej, wygrywa feed."""
        raport, ceny = self.uruchom("SKU;ilosc;cena\n4220;;900\n")
        self.assertEqual(ceny["4220"], self.z_wzoru(1100))
        self.assertEqual(raport["ceny_reczne"]["zastosowane"], [])
        self.assertEqual(len(raport["ceny_reczne"]["zignorowane_bo_nizsze_od_feedu"]), 1)

    def test_mnoznik_liczy_od_ceny_z_feedu(self):
        """'x1.2' przy feedzie 2329 zl to 2794,80 zl, a nie 1,2 raza cena w euro."""
        _, ceny = self.uruchom("SKU;ilosc;cena\n3809;;x1.2\n")
        self.assertEqual(ceny["3809"], self.z_wzoru(2329 * 1.2))

    def test_mnoznik_ponizej_jedynki_jest_ignorowany(self):
        _, ceny = self.uruchom("SKU;ilosc;cena\n3809;;x0.8\n")
        self.assertEqual(ceny["3809"], self.z_wzoru(2329))

    def test_wpis_bez_sufiksu_obejmuje_rynek_wloski(self):
        """Cena w zlotowkach jest wspolna dla rynkow, wiec jedna linijka ma
        wystarczyc - inaczej trzeba by czterech na jeden produkt."""
        _, ceny = self.uruchom("SKU;ilosc;cena\n4220;;1400\n", kraj="it")
        self.assertIn("4220ITT", ceny)
        self.assertEqual(ceny["4220ITT"], self.z_wzoru(1400, kraj="it"))

    def test_dokladny_wpis_wygrywa_nad_bazowym(self):
        _, ceny = self.uruchom("SKU;ilosc;cena\n4220;;1400\n4220ITT;;1800\n", kraj="it")
        self.assertEqual(ceny["4220ITT"], self.z_wzoru(1800, kraj="it"))

    def test_blizniak_gw24_dziedziczy_podniesiona_cene(self):
        """Blizniak powstaje z tej samej oferty, wiec podniesienie ceny
        oryginalu ma go objac bez osobnej linijki."""
        _, ceny = self.uruchom("SKU;ilosc;cena\n4220;;1400\n", gw="SKU\n4220\n")
        self.assertIn("4220GW24", ceny)
        profil = {"mnoznik_ceny": 1.2, "ads": 0.10}
        self.assertEqual(ceny["4220GW24"], self.z_wzoru(1400, profil=profil))
        self.assertGreater(ceny["4220GW24"], self.z_wzoru(1100, profil=profil))

    def test_plik_z_komentarzami_i_pustymi_wierszami_sie_wczytuje(self):
        """Liste wpisuje sie recznie i przeplata nazwami modeli. Wczesniej jeden
        wiersz bez srednika albo jedna pusta linia zatrzymywaly CALY przebieg
        komunikatem "brak kolumny 'SKU'" - mylacym, bo ta kolumna tam byla."""
        raport, ceny = self.uruchom(
            "SKU;ilosc;cena\n"
            "# ThinkPad T14\n"
            "4220;;1400\n"
            "\n"
            "# ThinkPad T15\n"
            "3809;;x1.2\n")
        self.assertTrue(raport["ok"], raport.get("blokady"))
        self.assertEqual(ceny["4220"], self.z_wzoru(1400))
        self.assertEqual(ceny["3809"], self.z_wzoru(2329 * 1.2))
        # Wiersze '#' to naglowki grup, nie produkty. Gdyby trafialy na liste,
        # kazda nazwa modelu bylaby "chronionym SKU", ktory nic nie chroni,
        # a raport zasypywalby smieciami.
        self.assertEqual(raport["sku_reczne"]["wpisow"], 2, raport["sku_reczne"])
        self.assertEqual(raport["ceny_reczne"]["wpisow"], 2)

    def test_separator_przecinkowy_tez_dziala(self):
        raport, ceny = self.uruchom("SKU,ilosc,cena\n4220,,1400\n")
        self.assertTrue(raport["ok"], raport.get("blokady"))
        self.assertEqual(ceny["4220"], self.z_wzoru(1400))

    def test_nieliczbowa_cena_zatrzymuje_przebieg(self):
        """Literowka w cenie nie moze byc cicho pominieta - oferta poszlaby
        po cenie z feedu i nikt by tego nie zauwazyl."""
        raport, _ = self.uruchom("SKU;ilosc;cena\n4220;;tysiac\n")
        self.assertFalse(raport["ok"])
        self.assertTrue(any("nieliczbowa cene" in b for b in raport["blokady"]), raport["blokady"])

    def test_cena_zerowa_zatrzymuje_przebieg(self):
        raport, _ = self.uruchom("SKU;ilosc;cena\n4220;;0\n")
        self.assertFalse(raport["ok"])

    def test_raport_pokazuje_co_sie_stalo(self):
        raport, _ = self.uruchom("SKU;ilosc;cena\n4220;;1400\n9999;;2000\n")
        ceny_raport = raport["ceny_reczne"]
        self.assertEqual(ceny_raport["wpisow"], 2)
        self.assertTrue(any("4220" in w for w in ceny_raport["zastosowane"]))
        self.assertIn("9999", ceny_raport["sku_spoza_feedu"])


class ZdaniaWiodace(unittest.TestCase):
    """Pecet nie moze o sobie mowic 'laptop'.

    Zdania wiodace sa wybierane z puli po hashu SKU. Pecety nie mialy wlasnej
    puli i brały laptopową, w ktorej 4 z 10 zdan mowia wprost 'Laptop' /
    'notebook'. Efekt: HP T630 Thin Client opisany jako 'Un notebook potente'.
    """

    LAPTOPOWE = ("notebook", "laptop", "portatile", "portatili")

    def pule_pecetow(self):
        """(nazwa_rynku, lista zdan) dla kazdej puli, z ktorej korzystaja pecety."""
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        wynik = []
        for kod in sorted(p.stem for p in (ROOT / "config" / "kraje").glob("*.json")):
            settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
            kraj = json.loads((ROOT / "config" / "kraje" / f"{kod}.json").read_text(encoding="utf-8"))
            settings.update({k: v for k, v in kraj.items()
                             if not k.startswith("_") and k not in ("pliki", "katalog_szablonow")})
            for typ, attrs in (("Desktop-PC", {}),
                               ("Desktop-PC GW24", {"Wariant gwarancyjny": "GW24"}),
                               ("Desktop-PC nowy", {"Kondycja sprzętu": "Nowy"})):
                profil = generate.profil_produktu("Komputery", settings, attrs)
                klucz = profil.get("zdania_wiodace", "zdania_wiodace")
                lista = settings.get(klucz, {}).get("lista", [])
                self.assertTrue(lista, f"{kod}/{typ}: pula '{klucz}' jest pusta")
                wynik.append((f"{kod}/{typ} ({klucz})", lista))
        return wynik

    def test_zadne_zdanie_dla_peceta_nie_mowi_o_laptopie(self):
        for skad, lista in self.pule_pecetow():
            for zdanie in lista:
                trafione = [w for w in self.LAPTOPOWE if w in zdanie.lower()]
                self.assertFalse(trafione,
                                 f"{skad}: zdanie mowi {trafione} -> {zdanie[:90]}")

    def test_pecety_nie_biora_puli_laptopowej(self):
        """Sam brak slowa 'laptop' nie wystarcza - pula laptopowa moze sie
        kiedys zmienic. Pecet ma miec wskazana WLASNA pule."""
        for skad, _ in self.pule_pecetow():
            self.assertNotIn("(zdania_wiodace)", skad,
                             f"{skad}: pecet siega po pule laptopowa")

    def test_w_gotowym_opisie_peceta_zdanie_wiodace_jest_z_puli_pecetow(self):
        """Droga do konca: przez generate.py, az do kolumny z opisem.

        Nie szukamy slowa 'notebook' w calym opisie - niemiecki szablon peceta
        slusznie wspomina notebooki w sekcji o firmie ("prüfen, reinigen und
        konfigurieren wir notebooks, desktop-computer..."). Sprawdzamy dokladnie
        to, co sie zepsulo: ze zdanie wiodace pochodzi z puli dla pecetow.
        """
        import html as _html
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        for kraj in ("de", "it"):
            out = Path(tempfile.mkdtemp())
            subprocess.run([sys.executable, str(ROOT / "src" / "generate.py"),
                            "--tryb", "pierwsze", "--kraj", kraj, "--feed-file", str(FIXTURE),
                            "--raport", str(RAPORT), "--nbp-rate", "4.26",
                            "--min-produktow", "1", "--output-dir", str(out)],
                           check=False, capture_output=True)
            plik = out / "ebay-add.csv"
            self.assertTrue(plik.exists(), f"{kraj}: nie powstal ebay-add.csv")
            with plik.open(encoding="utf-8-sig") as uchwyt:
                rows = list(csv.reader(uchwyt, delimiter=";"))
            naglowek = rows[1]
            kol_kat = next(i for i, k in enumerate(naglowek) if k.strip().endswith("Category"))
            kol_op = next(i for i, k in enumerate(naglowek) if "Description" in k)

            settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
            kr = json.loads((ROOT / "config" / "kraje" / f"{kraj}.json").read_text(encoding="utf-8"))
            settings.update({k: v for k, v in kr.items()
                             if not k.startswith("_") and k not in ("pliki", "katalog_szablonow")})
            pula = settings["zdania_wiodace_pecety"]["lista"]
            laptopowe = settings["zdania_wiodace"]["lista"]

            pecety = [r for r in rows[2:] if r and r[kol_kat] == "179"]
            self.assertTrue(pecety, f"{kraj}: fixture nie dal ani jednego peceta")
            for r in pecety:
                opis = _html.unescape(r[kol_op])
                z_pecetow = [z for z in pula if z in opis]
                z_laptopow = [z for z in laptopowe if z in opis]
                self.assertTrue(z_pecetow or r[kol_kat] != "179" or z_laptopow == [],
                                f"{kraj}/{r[1]}: brak zdania z puli pecetow")
                self.assertEqual(z_laptopow, [],
                                 f"{kraj}/{r[1]}: opis peceta niesie zdanie z puli laptopowej")


class Tryby(unittest.TestCase):
    def test_nowe_pomija_juz_wystawione(self):
        wiersze, raport, _ = uruchom("nowe")
        self.assertEqual(raport["pominieto"].get("juz_wystawione"), 1)
        self.assertEqual(raport["aktywnych_na_ebay"], 1, "oferta US nie moze trafic do puli DE")

    def test_aktualizacja_daje_revise(self):
        _, raport, out = uruchom("aktualizacja")
        self.assertTrue((out / "ebay-revise.csv").exists())
        with (out / "ebay-revise.csv").open(encoding="utf-8-sig") as uchwyt:
            rows = list(csv.reader(uchwyt))
        self.assertEqual(rows[1][0], "Action")
        self.assertTrue(all(r[0] == "Revise" for r in rows[2:] if r))
        self.assertTrue(all(r[2] for r in rows[2:] if r), "kazdy wiersz musi miec Item number")

    def test_test_daje_verifyadd(self):
        out = uruchom("test")[2]
        with (out / "ebay-add.csv").open(encoding="utf-8-sig") as uchwyt:
            rows = list(csv.reader(uchwyt, delimiter=";"))
        self.assertTrue(all(r[0] == "VerifyAdd" for r in rows[2:] if r))

    def test_bramka_malego_feedu(self):
        out = Path(tempfile.mkdtemp())
        subprocess.run(
            [sys.executable, str(ROOT / "src" / "generate.py"), "--tryb", "pierwsze",
             "--feed-file", str(FIXTURE), "--nbp-rate", "4.26",
             "--min-produktow", "999", "--output-dir", str(out)],
            check=False, capture_output=True)
        raport = json.loads((out / "generation-report.json").read_text(encoding="utf-8"))
        self.assertFalse(raport["ok"])
        self.assertTrue(raport["blokady"])

    def test_aktualizacja_bez_raportu_blokuje(self):
        _, raport, _ = uruchom("aktualizacja", raport=Path("/nie/ma/takiego.csv"))
        self.assertFalse(raport["ok"])


# UWAGA: 'if __name__ == "__main__"' ma byc TYLKO na koncu pliku. Stal kiedys
# tutaj, w srodku, a ze unittest.main() konczy proces, kazda klasa zdefiniowana
# nizej byla martwa: 18 testow nie uruchamialo sie i nie pilnowalo niczego.
class RaportDuplikatow(unittest.TestCase):
    """Duplikat = ta sama specyfikacja ORAZ ta sama cena. Sama specyfikacja nie
    wystarcza, bo ten sam model w innej cenie to inny produkt."""

    def modul(self):
        sys.path.insert(0, str(ROOT / "src"))
        import duplikaty
        import generate
        return duplikaty, {
            "norm": generate.norm, "brand_name": generate.brand_name,
            "cpu_candidates": generate.cpu_candidates,
            "zrodlo_procesora": generate.zrodlo_procesora,
            "clean_capacity": generate.clean_capacity,
            "marki": generate.MARKI_ZNANE,
        }

    def oferta(self, sku, cena, stan, zrodlo="Shoper", model="ThinkPad T490", **nadpisz):
        import xml.etree.ElementTree as ET
        el = ET.Element("o", {"price": str(cena), "stock": str(stan)})
        attrs = {"SKU": sku, "Producent": "Lenovo", "Model": model,
                 "Procesor": "i5-8265U, 6MB Cache, 8 gen.", "Ilość pamięci RAM": "8GB",
                 "Dysk": "256GB", "Typ dysku": "SSD", "Przekątna ekranu": '14"',
                 "Źródło": zrodlo}
        attrs.update(nadpisz)
        return (el, attrs)

    def znajdz(self, produkty, aktywne=(), odrzucaj=True):
        duplikaty, funkcje = self.modul()
        settings = {"duplikaty": {"enabled": True, "pole_zrodla": "Źródło",
                                  "domyslne_zrodlo": "Shoper", "preferowane_zrodlo": "Shoper",
                                  "odrzucaj": odrzucaj}}
        return duplikaty.znajdz(produkty, set(aktywne), settings, funkcje)

    def decyzje(self, wynik) -> dict:
        return {w["SKU"]: w["decyzja"] for w in wynik["wiersze"]}

    def test_ta_sama_cena_to_duplikat(self):
        wynik = self.znajdz([self.oferta("A", 1100, 10),
                             self.oferta("B", 1100, 20, "Allegro")])
        self.assertEqual(wynik["grup"], 1)
        self.assertEqual(wynik["ofert"], 2)

    def test_inna_cena_to_inny_produkt(self):
        """Sprzedawca ma po kilka ofert tego samego modelu w roznych cenach."""
        wynik = self.znajdz([self.oferta("A", 1100, 10),
                             self.oferta("B", 1049, 20, "Allegro")])
        self.assertEqual(wynik["grup"], 0)

    def test_inna_specyfikacja_to_inny_produkt(self):
        wynik = self.znajdz([self.oferta("A", 1100, 10),
                             self.oferta("B", 1100, 20, "Allegro", model="ThinkPad T480")])
        self.assertEqual(wynik["grup"], 0)

    def test_shoper_wygrywa_nad_allegro(self):
        """Gdy zadna nie jest jeszcze na eBayu: zostaje Shoper, bo ma prawdziwe
        dane o kondycji, Allegro wstawia domyslne."""
        wynik = self.znajdz([self.oferta("ALG", 1100, 99, "Allegro"),
                             self.oferta("SHP", 1100, 5, "Shoper")])
        self.assertEqual(self.decyzje(wynik), {"SHP": "zostaje", "ALG": "NIE WYSTAWIAMY"})
        self.assertEqual(wynik["wstrzymane_sku"], ["ALG"])

    def test_aktywnej_aukcji_nigdy_nie_zdejmujemy(self):
        """Nawet gdy aktywne jest Allegro, a czekajacy Shoper ma lepsze dane:
        aukcja z historia jest warta wiecej niz czystosc katalogu."""
        wynik = self.znajdz([self.oferta("ALG", 1100, 99, "Allegro"),
                             self.oferta("SHP", 1100, 5, "Shoper")], aktywne={"ALG"})
        self.assertEqual(self.decyzje(wynik), {"ALG": "zostaje", "SHP": "NIE WYSTAWIAMY"})

    def test_obie_aktywne_zostawiamy_do_decyzji(self):
        """Duplikat, ktory obiema polowami stoi juz na eBayu. Nic nie ruszamy,
        raport go pokazuje - reszte robi czlowiek."""
        wynik = self.znajdz([self.oferta("ALG", 1100, 99, "Allegro"),
                             self.oferta("SHP", 1100, 5, "Shoper")], aktywne={"ALG", "SHP"})
        self.assertEqual(wynik["wstrzymanych"], 0)
        self.assertEqual(wynik["kolizje_aktywnych"], 1)
        self.assertEqual(set(self.decyzje(wynik).values()), {"zostaje - kolizja aktywnych"})

    def test_raport_mowi_z_czym_kolidowala_wstrzymana(self):
        wynik = self.znajdz([self.oferta("ALG", 1100, 99, "Allegro"),
                             self.oferta("SHP", 1100, 5, "Shoper")])
        wstrzymana = [w for w in wynik["wiersze"] if w["decyzja"] == "NIE WYSTAWIAMY"][0]
        self.assertEqual(wstrzymana["koliduje_z"], "SHP")

    def test_bez_odrzucania_raport_nie_wskazuje_nikogo_do_odsiania(self):
        """Wylaczony przelacznik zostawia sam raport - feed idzie w calosci."""
        wynik = self.znajdz([self.oferta("ALG", 1100, 99, "Allegro"),
                             self.oferta("SHP", 1100, 5, "Shoper")], odrzucaj=False)
        self.assertEqual(wynik["wstrzymane_sku"], [])
        self.assertEqual(wynik["grup"], 1, "ale grupe nadal widac w raporcie")

    def test_dwie_oferty_z_tego_samego_zrodla_to_nie_duplikat(self):
        """Ten sam model w tej samej cenie dwa razy w Shoperze to dwie partie.
        Sklejenie ich zgubiloby towar, ktory naprawde stoi w magazynie."""
        wynik = self.znajdz([self.oferta("A", 1100, 10), self.oferta("B", 1100, 20)])
        self.assertEqual(wynik["grup"], 0)
        self.assertEqual(wynik["powtorzenia_w_jednym_zrodle"], 1, "ale liczymy je w raporcie")

    def test_dwie_oferty_z_allegro_tez_nie_sa_duplikatem(self):
        wynik = self.znajdz([self.oferta("A", 1100, 10, "Allegro"),
                             self.oferta("B", 1100, 20, "Allegro")])
        self.assertEqual(wynik["grup"], 0)

    def test_zostaje_cale_zrodlo_zwycieskie(self):
        """Trzy oferty w Shoperze to trzy partie. Dwie z Allegro sa ich
        odpowiednikami i nie ida na eBay, ale zadnej oferty Shopera nie ruszaja."""
        wynik = self.znajdz([self.oferta("S1", 1100, 10), self.oferta("S2", 1100, 11),
                             self.oferta("S3", 1100, 12),
                             self.oferta("A1", 1100, 10, "Allegro"),
                             self.oferta("A2", 1100, 11, "Allegro")])
        self.assertEqual(sorted(wynik["wstrzymane_sku"]), ["A1", "A2"])

    def test_nadwyzka_w_drugim_zrodle_zostaje(self):
        """Trzy oferty na Allegro przy jednej w Shoperze: tylko jedna ma tam
        odpowiednik, pozostale dwie to partie, ktorych w sklepie nie ma."""
        wynik = self.znajdz([self.oferta("SHP", 1100, 10),
                             self.oferta("A1", 1100, 10, "Allegro"),
                             self.oferta("A2", 1100, 11, "Allegro"),
                             self.oferta("A3", 1100, 12, "Allegro")])
        self.assertEqual(wynik["wstrzymanych"], 1)
        zostaje = {w["SKU"] for w in wynik["wiersze"] if w["decyzja"] == "zostaje"}
        self.assertIn("SHP", zostaje)
        self.assertEqual(len(zostaje), 3)

    def test_wstrzymujemy_tylko_to_czego_na_ebayu_jeszcze_nie_ma(self):
        """Gdy jedna oferta Allegro juz wisi, wstrzymujemy te druga."""
        wynik = self.znajdz([self.oferta("SHP", 1100, 10),
                             self.oferta("A1", 1100, 10, "Allegro"),
                             self.oferta("A2", 1100, 11, "Allegro")],
                            aktywne={"A1"})
        self.assertEqual(wynik["wstrzymane_sku"], ["A2"])

    def test_stan_zostaje_wlasny(self):
        """Nic nie jest scalane: kazda oferta, ktora zostaje, ma swoj stan."""
        wynik = self.znajdz([self.oferta("SHP", 1100, 5, "Shoper"),
                             self.oferta("ALG", 1100, 99, "Allegro")])
        zostaje = [w for w in wynik["wiersze"] if w["decyzja"] == "zostaje"][0]
        self.assertEqual(zostaje["SKU"], "SHP")
        self.assertEqual(zostaje["stan"], 5)
        self.assertNotIn("stan_po_scaleniu", zostaje)

    def test_blizniak_gwarancyjny_nie_wstrzymuje_wlasnego_oryginalu(self):
        """Odcisk nie zna juz pola GW24, wiec blizniak wyglada jak oryginal.
        Chroni go zasada 'tylko miedzy zrodlami': blizniak dziedziczy zrodlo po
        ofercie, z ktorej powstal, wiec nigdy nie jest z nia porownywany."""
        wynik = self.znajdz([self.oferta("SHP", 1100, 10),
                             self.oferta("SHPGW24", 1100, 10,
                                         **{"Wariant gwarancyjny": "GW24"})])
        self.assertEqual(wynik["grup"], 0)

    def test_gwarancja_nie_wchodzi_do_odcisku(self):
        """Swiadomy koszt tej decyzji: GW24 z jednego zrodla i zwykla oferta
        z drugiego trafiaja do jednej grupy, choc rozni je 24 miesiace serwisu.
        Pole wroci do odcisku, gdyby takich par zaczelo przybywac."""
        duplikaty, funkcje = self.modul()
        oryginal = {"Producent": "Lenovo", "Model": "ThinkPad T490",
                    "Procesor": "i5-8265U, 6MB Cache, 8 gen."}
        blizniak = dict(oryginal, **{"Wariant gwarancyjny": "GW24"})
        self.assertEqual(duplikaty.odcisk(oryginal, funkcje),
                         duplikaty.odcisk(blizniak, funkcje))

    def test_zapis_generacji_nie_rozdziela_tego_samego_modelu(self):
        """'Gen 1', 'Gen1' i 'Gen. 1' to jeden i ten sam laptop."""
        for zapis in ("ThinkPad T14 Gen1", "ThinkPad T14 Gen.1", "ThinkPad T14 Gen. 1"):
            with self.subTest(zapis=zapis):
                wynik = self.znajdz([self.oferta("SHP", 1100, 10, model="ThinkPad T14 Gen 1"),
                                     self.oferta("ALG", 1100, 10, "Allegro", model=zapis)])
                self.assertEqual(wynik["grup"], 1)

    def test_marka_z_przodu_modelu_nie_rozdziela(self):
        """Jedno zrodlo pisze 'Lenovo ThinkPad T480', drugie samo 'ThinkPad T480'."""
        wynik = self.znajdz([self.oferta("SHP", 1100, 10, model="ThinkPad T480"),
                             self.oferta("ALG", 1100, 10, "Allegro",
                                         model="Lenovo ThinkPad T480")])
        self.assertEqual(wynik["grup"], 1)

    def test_sama_marka_jako_model_zostaje(self):
        """Zdejmujemy marke tylko wtedy, gdy za nia cos jeszcze stoi - inaczej
        odcisk zrobilby sie pusty i oferta wypadlaby z porownania."""
        duplikaty, funkcje = self.modul()
        attrs = {"Producent": "Lenovo", "Model": "Lenovo",
                 "Procesor": "i5-8265U, 6MB Cache, 8 gen."}
        self.assertIn("lenovo|lenovo|", duplikaty.odcisk(attrs, funkcje))

    def test_dynabook_to_ta_sama_marka_co_toshiba(self):
        """Dynabook to dawna dywizja PC Toshiby - jeden Tecra pod dwiema nazwami."""
        wynik = self.znajdz([self.oferta("SHP", 1100, 10, model="Tecra A50-J",
                                         **{"Producent": "Toshiba"}),
                             self.oferta("ALG", 1100, 10, "Allegro",
                                         model="Dynabook Tecra A50-J",
                                         **{"Producent": "Dynabook"})])
        self.assertEqual(wynik["grup"], 1)

    def test_dopisane_slowo_w_modelu_to_nadal_inny_produkt(self):
        """Zawieranie sie zapisow NIE laczy: 'ZBook 15 G7' i 'ZBook Firefly 15 G7'
        to dwie rozne maszyny, a wstrzymana oferta nie trafilaby na eBay wcale."""
        wynik = self.znajdz([self.oferta("SHP", 1100, 10, model="ZBook 15 G7"),
                             self.oferta("ALG", 1100, 10, "Allegro",
                                         model="ZBook Firefly 15 G7")])
        self.assertEqual(wynik["grup"], 0)

    def test_typ_dysku_i_przekatna_nie_rozdzielaja(self):
        """Oba pola przenosily w feedzie same literowki ('14,1 Zoll' kontra
        '14 Zoll'), wiec do odcisku nie wchodza."""
        wynik = self.znajdz([
            self.oferta("SHP", 1100, 10,
                        **{"Przekątna ekranu": '14"', "Typ dysku": "SSD"}),
            self.oferta("ALG", 1100, 10, "Allegro",
                        **{"Przekątna ekranu": '14,1"', "Typ dysku": "SSD+HDD"})])
        self.assertEqual(wynik["grup"], 1)

    def test_niepelna_specyfikacja_nie_jest_porownywana(self):
        """Bez marki, modelu i procesora odcisk zlepilby przypadkowe oferty."""
        duplikaty, funkcje = self.modul()
        self.assertEqual(duplikaty.odcisk({"Producent": "Lenovo"}, funkcje), "")
        self.assertEqual(duplikaty.odcisk({}, funkcje), "")

    def test_modul_sam_niczego_nie_usuwa(self):
        """Odsiewaniem zajmuje sie generate.py - modul tylko wskazuje SKU."""
        produkty = [self.oferta("A", 1100, 10), self.oferta("B", 1100, 20, "Allegro")]
        przed = len(produkty)
        self.znajdz(produkty)
        self.assertEqual(len(produkty), przed)

    def test_nigdy_nie_wstrzymujemy_sku_aktywnego_na_ebay(self):
        """Bramka na cala rodzine: cokolwiek wyjdzie z rozstrzygania, zadne
        aktywne SKU nie moze trafic na liste do odsiania - odsianie aktywnego
        znaczy wyzerowanie go w trybie 'aktualizacja', czyli zdjecie aukcji."""
        warianty = [
            ([self.oferta("S", 1100, 5), self.oferta("A", 1100, 9, "Allegro")], {"S"}),
            ([self.oferta("S", 1100, 5), self.oferta("A", 1100, 9, "Allegro")], {"A"}),
            ([self.oferta("S", 1100, 5), self.oferta("A", 1100, 9, "Allegro")], {"S", "A"}),
            ([self.oferta("S1", 1100, 5), self.oferta("S2", 1100, 6),
              self.oferta("A", 1100, 9, "Allegro")], {"S1", "A"}),
        ]
        for produkty, aktywne in warianty:
            with self.subTest(aktywne=sorted(aktywne)):
                wynik = self.znajdz(produkty, aktywne=aktywne)
                self.assertFalse(set(wynik["wstrzymane_sku"]) & aktywne)


class AlfabetRynku(unittest.TestCase):
    """Rynek docelowy ma wlasne litery i wlasne nazwy pokolen procesora.

    Oba bledy wyszly dopiero na Hiszpanii i oba zatrzymywaly caly rynek:
    kazda oferta odpadala, bo 'Configuracion' ma o z kreska (znak uznany za
    polski), a potem - bo eBay.es nie zna zapisu pokolenia, ktory wysylalismy.
    """

    def modul(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        return generate

    def test_znak_rynku_nie_jest_wyciekiem_polskiego(self):
        g = self.modul()
        hiszpanski = "Configuración de esta unidad"
        self.assertIsNotNone(g.has_polish_leak(hiszpanski),
                             "bez wyjatku 'o z kreska' to dla detektora polski znak")
        self.assertIsNone(g.has_polish_leak(hiszpanski, znaki_dozwolone="óÓ"))

    def test_wyjatek_na_znak_nie_rozbraja_reszty_detektora(self):
        """Najwazniejszy test tej pary: po wpuszczeniu jednej litery siec ma
        dalej lapac polskie zdanie. Inaczej wyjatek bylby furtka na wszystko."""
        g = self.modul()
        for polskie in ("Obudowa z drobnymi rysami", "sprzęt w pełni sprawny",
                        "Zasilacz z przewodem", "normalne ślady użytkowania"):
            with self.subTest(tekst=polskie):
                self.assertIsNotNone(g.has_polish_leak(polskie, znaki_dozwolone="óÓ"))

    def test_rynek_moze_podac_kilka_zapisow_pokolenia(self):
        """eBay.es trzyma na jednej liscie 'i5 8th Gen.' i 'i5 12a generacion'.
        Jeden wzorzec zostawial polowe ofert bez wymaganego aspektu."""
        g = self.modul()
        kandydaci = g.cpu_candidates("i5 - 8400H, 8MB Cache, 8 gen.",
                                     ["{ord} Gen.", "{n}ª generación"])
        self.assertIn("Intel Core i5 8th Gen.", kandydaci)
        self.assertIn("Intel Core i5 8ª generación", kandydaci)
        self.assertLess(kandydaci.index("Intel Core i5-8400H"),
                        kandydaci.index("Intel Core i5 8th Gen."),
                        "dokladny model musi stac przed zapasem na pokolenie")

    def test_pojedynczy_wzorzec_dziala_jak_dotad(self):
        g = self.modul()
        kandydaci = g.cpu_candidates("i5 - 8400H, 8MB Cache, 8 gen.", "{n}. Gen")
        self.assertIn("Intel Core i5 8. Gen", kandydaci)

    def test_liczebnik_angielski(self):
        g = self.modul()
        self.assertEqual(
            [g.liczebnik_ang(n) for n in (1, 2, 3, 4, 11, 12, 13, 21)],
            ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st"])


class ArkuszTlumaczen(unittest.TestCase):
    """Arkusz ma zbierac CALY tekst oferty - inaczej tlumacz konczy robote,
    a dwie trzecie opisu dalej stoi w obcym jezyku."""

    def modul(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import szablony
        return szablony

    SZABLON = (
        '<div class="kpx"><style>.a{color:#fff}</style>'
        '<h1>{{manufacturer}} {{model}} - essai</h1>'
        '<p>Mat&eacute;riel test&eacute;</p>'
        '<p>{{garantie}} sur chaque appareil</p>'
        '<p>{{spec_rows}}</p>'
        '<img src="x.jpg" alt="Magasin KOMPRE">'
        '<p>Mat&eacute;riel test&eacute;</p></div>')

    def test_wyciaga_proze_bez_css_i_samych_znacznikow(self):
        w = self.modul().wezly(self.SZABLON)
        self.assertIn("Matériel testé", w)
        self.assertIn("Magasin KOMPRE", w)
        self.assertIn("{{garantie}} sur chaque appareil", w)
        self.assertNotIn("{{spec_rows}}", w, "sam znacznik miejsca to nie proza")
        self.assertFalse([x for x in w if "color" in x], "CSS nie idzie do tlumacza")

    def test_powtorzenie_ma_jeden_wiersz_a_podmiana_obejmuje_oba(self):
        """'Materiel teste' stoi dwa razy - tlumaczy sie raz, wszedzie tak samo."""
        s = self.modul()
        self.assertEqual(sum(1 for x in s.wezly(self.SZABLON) if x == "Matériel testé"), 1)
        wynik, ile = s.podmien(self.SZABLON, "Matériel testé", "Hardware")
        self.assertEqual(ile, 2)
        self.assertEqual(wynik.count("Hardware"), 2)

    def test_podmiana_nie_rusza_znacznikow_ani_css(self):
        wynik, _ = self.modul().podmien(self.SZABLON, "Matériel testé", "Hardware")
        self.assertEqual(wynik.count("<"), self.SZABLON.count("<"))
        self.assertIn(".a{color:#fff}", wynik)
        self.assertIn("{{manufacturer}}", wynik)

    def test_podmiana_trafia_takze_w_opis_obrazka(self):
        wynik, ile = self.modul().podmien(self.SZABLON, "Magasin KOMPRE", "Sklep")
        self.assertEqual(ile, 1)
        self.assertIn('alt="Sklep"', wynik)

    def test_zgubiony_znacznik_miejsca_jest_wykrywalny(self):
        """Importer ma po tym poznac tlumaczenie, ktore zrobiloby dziure."""
        s = self.modul()
        stare = "{{garantie}} sur chaque appareil"
        self.assertEqual(s.miejsca(stare) - s.miejsca("sur chaque appareil"),
                         {"{{garantie}}"})
        self.assertEqual(s.miejsca(stare) - s.miejsca("{{garantie}} na kazdym"), set())

    def test_zdania_wiodace_trafiaja_do_arkusza(self):
        """Pula zdan to {"lista": [...]}. Eksport szedl po kluczach bloku,
        trafial na liste i pomijal ja po cichu - 25 zdan z kazdej oferty
        nigdy nie dotarlo do tlumacza, takze na IT i ES."""
        import subprocess
        wynik = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "eksport_do_tlumaczenia.py"), "it"],
            check=False, capture_output=True, cwd=str(ROOT))
        self.assertEqual(wynik.returncode, 0, wynik.stderr.decode("utf-8", "replace"))
        plik = ROOT / "do-tlumaczenia-it.csv"
        self.addCleanup(plik.unlink, missing_ok=True)
        with plik.open(encoding="utf-8-sig", newline="") as uchwyt:
            sekcje = {w["sekcja"] for w in csv.DictReader(uchwyt, delimiter=";")}
        for blok in ("zdania_wiodace", "zdania_wiodace_pecety", "zdania_wiodace_gaming"):
            self.assertIn(blok, sekcje)
        self.assertTrue([s for s in sekcje if s.startswith("szablon/")],
                        "proza z szablonow tez ma byc w arkuszu")


class ScalanieProfilu(unittest.TestCase):
    """Profil powstaje z dwoch warstw: typ towaru z settings.json i jezyk z
    pliku kraju. Plytkie nadpisanie kasuje pola, ktorych kraj nie podaje."""

    def modul(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        return generate

    def profil(self, nakladka):
        g = self.modul()
        settings = {
            "typ_produktu": {"Komputery": "Desktop-PC", "_domyslnie": "Gerät"},
            "profile_produktu": {"Desktop-PC": {
                "formfaktor": {"z_atrybutu": "Obudowa", "mapa": {"Tower": "Tower"}},
                "pomijaj_obudowy": ["all in one"],
                "nadpisz_tlumaczenia": {"Stan obudowy": {"Nowy": "Neu, ohne Gebrauchsspuren."}},
            }},
            "profile_kraju": {"Desktop-PC": nakladka},
        }
        return g.profil_produktu("Komputery", settings)

    def test_kraj_podaje_sama_mape_a_pole_feedu_zostaje(self):
        """Importer tworzy blok formfaktor z sama 'mapa'. Bez scalania ginelo
        'z_atrybutu', straznik nie mial czego sprawdzac i All-in-One wchodzil
        do kategorii pecetow. Wyszlo na Francji."""
        p = self.profil({"formfaktor": {"mapa": {"Tower": "Tour"}}})
        self.assertEqual(p["formfaktor"]["z_atrybutu"], "Obudowa")
        self.assertEqual(p["formfaktor"]["mapa"], {"Tower": "Tour"})

    def test_nadpisz_tlumaczenia_dalej_jest_PODMIENIANE(self):
        """Tego scalac NIE WOLNO: po kluczach niemieckie zdania o kondycji
        wsiakalyby na kazdy inny rynek."""
        p = self.profil({"nadpisz_tlumaczenia": {"Stan obudowy": {"Nowy": "Neuf."}}})
        self.assertEqual(p["nadpisz_tlumaczenia"]["Stan obudowy"], {"Nowy": "Neuf."})
        self.assertNotIn("Gebrauchsspuren", json.dumps(p, ensure_ascii=False))

    def test_bez_nakladki_profil_zostaje_nietkniety(self):
        g = self.modul()
        settings = {
            "typ_produktu": {"Komputery": "Desktop-PC", "_domyslnie": "Gerät"},
            "profile_produktu": {"Desktop-PC": {"formfaktor": {"z_atrybutu": "Obudowa"}}},
        }
        self.assertEqual(g.profil_produktu("Komputery", settings)["formfaktor"],
                         {"z_atrybutu": "Obudowa"})


class KlasaWTytule(unittest.TestCase):
    """Klasa stanu (A, A-) na koncu tytulu - ale tylko bez GW24.

    Do 13.11.2026 klasa sluzyla WYLACZNIE do wyboru ConditionID i celowo nie
    wychodzila na zewnatrz. Decyzja sie zmienila: kupujacy ma ja widziec
    w tytule. Warianty GW24 jej nie dostaja, bo ich ogon to juz
    '24 Monate Garantie' i tytul dobija do osiemdziesiatki.
    """

    def modul(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        return generate

    def tytul(self, g, klasa_w_tytule, kondycja="[Klasa A-] laptop poleasingowy",
              dopisek="Garantie", format_klasy=None):
        settings = {"format_przekatnej": "{n} Zoll"}
        if format_klasy:
            settings["format_klasy_tytulu"] = format_klasy
        aspects = {"sufiks_tytulu": {"Windows 11 Pro": "Win11"}}
        attrs = {"Producent": "Lenovo", "Model": "ThinkPad T490",
                 "Procesor": "i5-8265U, 6MB Cache, 8 gen.", "Ilość pamięci RAM": "8GB",
                 "Dysk": "256GB", "Typ dysku": "SSD", "Przekątna ekranu": '14"',
                 "Zainstalowany system": "Windows 11 Pro", "Kondycja sprzętu": kondycja}
        profil = {"dopisek_tytulu": dopisek}
        if klasa_w_tytule:
            profil["klasa_w_tytule"] = True
        return g.build_title(attrs, settings, aspects, profil)

    def test_profil_bez_gw24_dostaje_klase_na_koncu(self):
        g = self.modul()
        self.assertTrue(self.tytul(g, True).endswith(" A-"), self.tytul(g, True))

    def test_profil_gw24_klasy_nie_dostaje(self):
        g = self.modul()
        tytul = self.tytul(g, False, dopisek="24 Monate Garantie")
        self.assertFalse(tytul.rstrip().endswith("A-"), tytul)
        self.assertIn("24 Monate Garantie", tytul)

    def test_brak_klasy_w_feedzie_nie_dokleja_niczego(self):
        """Nowy sprzet klasy nie ma - tytul ma zostac bez ogona na sucho."""
        g = self.modul()
        tytul = self.tytul(g, True, kondycja="Nowy, zapakowany fabrycznie")
        self.assertFalse(tytul.rstrip().endswith("A"), tytul)
        self.assertTrue(tytul.rstrip().endswith("Garantie"), tytul)

    def test_rynek_moze_zmienic_zapis_klasy(self):
        g = self.modul()
        self.assertTrue(self.tytul(g, True, format_klasy="Klasse {k}").endswith("Klasse A-"))

    def test_klasa_jest_w_ogonie_chronionym(self):
        """Przy ciasnym tytule ustepuja DANE TECHNICZNE, nie klasa - inaczej
        klasa znikalaby z czesci ofert i kupujacy nie wiedzialby, czy jej brak
        cos znaczy."""
        g = self.modul()
        settings = {"format_przekatnej": "{n} Zoll"}
        aspects = {"sufiks_tytulu": {"Windows 11 Pro": "Win11"}}
        attrs = {"Producent": "Lenovo", "Model": "ThinkPad T490 bardzo dlugi model " * 3,
                 "Procesor": "i5-8265U, 6MB Cache, 8 gen.", "Ilość pamięci RAM": "8GB",
                 "Dysk": "256GB", "Typ dysku": "SSD", "Przekątna ekranu": '14"',
                 "Zainstalowany system": "Windows 11 Pro",
                 "Kondycja sprzętu": "[Klasa A] laptop poleasingowy"}
        tytul = g.build_title(attrs, settings, aspects,
                              {"dopisek_tytulu": "Garantie", "klasa_w_tytule": True})
        self.assertLessEqual(len(tytul), 80, tytul)
        self.assertTrue(tytul.endswith("Win11 Garantie A"), tytul)


    def test_dotyk_na_poczatku_tytulu_w_jezyku_rynku(self):
        """Decyzja wlasciciela z 17.11.2026: ekran dotykowy na poczatku tytulu, na kazdym
        rynku w jego jezyku, chroniony przed obcieciem tak jak klasa na koncu."""
        g = self.modul()
        aspects = {"sufiks_tytulu": {"Windows 11 Pro": "Win11"}}
        attrs = {"Producent": "Lenovo", "Model": "ThinkPad X380 Yoga bardzo dlugi model " * 3,
                 "Procesor": "i5-8350U, 6MB Cache, 8 gen.", "Ilość pamięci RAM": "8GB",
                 "Dysk": "256GB", "Typ dysku": "SSD", "Zainstalowany system": "Windows 11 Pro",
                 "Kondycja sprzętu": "[Klasa A] laptop", "Ekran dotykowy": "Tak"}
        profil = {"klasa_w_tytule": True}
        for kraj in ("de", "it", "es", "fr", "nl"):
            ustawienia = g.load_json(ROOT / "config" / "kraje" / f"{kraj}.json")
            slowo = ustawienia["slowo_dotyku_tytulu"]
            self.assertTrue(slowo, kraj)
            tytul = g.build_title(attrs, ustawienia, aspects, profil)
            self.assertTrue(tytul.startswith(slowo + " Lenovo"), (kraj, tytul))
            self.assertLessEqual(len(tytul), 80, tytul)
            self.assertTrue(tytul.endswith("Win11 A"), tytul)
        bez = dict(attrs, **{"Ekran dotykowy": "Nie"})
        self.assertTrue(g.build_title(bez, {"slowo_dotyku_tytulu": "Tactile"}, aspects, profil).startswith("Lenovo"))
        # rynek bez ustawionego slowa - tytul jak dotad
        self.assertTrue(g.build_title(attrs, {}, aspects, profil).startswith("Lenovo"))
        # Slowo zabiera miejsce danym technicznym, nigdy nie przebija limitu 80 znakow -
        # przy kazdej dlugosci nazwy modelu.
        for dlugosc in range(4, 60):
            dlugi = dict(attrs, Model="X" * dlugosc)
            tytul = g.build_title(dlugi, {"slowo_dotyku_tytulu": "Touchscreen"}, aspects, profil)
            self.assertLessEqual(len(tytul), 80, tytul)
            self.assertTrue(tytul.startswith("Touchscreen ") and tytul.endswith(" A"), tytul)


class TytulPriorytety(unittest.TestCase):
    """Decyzje wlasciciela z 22.12.2026: pojemnosci bez spacji, dysk wazniejszy od
    dopisku gwarancji, 'Touchscreen' nie wypada. Wczesniej generator obcinal od
    konca calymi czlonami za chronionym ogonem '24 Monate Garantie', przez co
    tytul GW24 gubil dysk, choc mial 5 wolnych znakow."""

    def modul(self):
        sys.path.insert(0, str(ROOT / "src"))
        import generate
        return generate

    def tytul(self, model="ThinkPad T14 Gen 1", dopisek="2 Jahre Garantie", klasa=False,
              dotyk=False, typ="SSD", producent="Lenovo"):
        g = self.modul()
        settings = {"format_przekatnej": "{n} Zoll", "slowo_dotyku_tytulu": "Touchscreen"}
        aspects = {"sufiks_tytulu": {"Windows 11 Pro": "Win11"}}
        attrs = {"Producent": producent, "Model": model,
                 "Procesor": "AMD Ryzen 5 PRO 4650U", "Ilość pamięci RAM": "16 GB",
                 "Dysk": "256 GB", "Typ dysku": typ, "Przekątna ekranu": '14"',
                 "Zainstalowany system": "Windows 11 Pro",
                 "Kondycja sprzętu": "[Klasa A-] laptop poleasingowy",
                 "Ekran dotykowy": "Tak" if dotyk else "Nie"}
        profil = {"dopisek_tytulu": dopisek, "slowa_tytulu": ["Laptop"]}
        if klasa:
            profil["klasa_w_tytule"] = True
        return g.build_title(attrs, settings, aspects, profil)

    def test_pojemnosci_bez_spacji(self):
        t = self.tytul()
        self.assertIn(" 16GB 256GB ", t)
        self.assertNotRegex(t, r"\d (GB|TB)\b")

    def test_tytul_gw24_ma_dysk(self):
        """Przypadek z eBay.nl, oferta 9996 GW24: dysk wypadal przy 75 znakach."""
        t = self.tytul(dopisek="24 maanden garantie")
        self.assertIn("256GB", t)
        self.assertLessEqual(len(t), 80)

    def test_dysk_wazniejszy_od_dopisku_gwarancji(self):
        # z dopiskiem 85 znakow: musi wypasc gwarancja, nie dysk
        t = self.tytul(model="ThinkPad T14 Gen 1 Dluzszy", dopisek="2 Jahre Garantie")
        self.assertLessEqual(len(t), 80, t)
        self.assertIn("16GB 256GB", t)
        self.assertNotIn("Garantie", t)
        self.assertTrue(t.endswith("Win11"), t)

    def test_gwarancja_wazniejsza_od_typu_dysku_i_przekatnej(self):
        t = self.tytul(dopisek="2 Jahre Garantie")
        self.assertLessEqual(len(t), 80, t)
        self.assertTrue(t.endswith("Win11 2 Jahre Garantie"), t)
        self.assertNotIn("SSD", t)
        self.assertNotIn("Laptop", t)

    def test_dotyk_i_klasa_zostaja(self):
        t = self.tytul(model="ThinkPad T14s Gen 2 Bardzo Dluga Nazwa", klasa=True, dotyk=True,
                       dopisek="Garantie")
        self.assertTrue(t.startswith("Touchscreen "), t)
        self.assertTrue(t.endswith(" A-"), t)
        self.assertIn("256GB", t)
        self.assertLessEqual(len(t), 80, t)

    def test_typ_dysku_nigdy_bez_pojemnosci(self):
        """'16GB SSD' czytaloby sie jak 16 GB dysku."""
        g = self.modul()
        attrs = {"Producent": "Lenovo", "Model": "X" * 40, "Procesor": "i5-8265U",
                 "Ilość pamięci RAM": "16 GB", "Dysk": "1 TB", "Typ dysku": "SSD",
                 "Zainstalowany system": "Windows 11 Pro"}
        t = g.build_title(attrs, {"slowo_dotyku_tytulu": "Touchscreen"},
                          {"sufiks_tytulu": {"Windows 11 Pro": "Win11"}},
                          {"dopisek_tytulu": "Y" * 15})
        self.assertLessEqual(len(t), 80, t)
        if "SSD" in t:
            self.assertIn("1TB SSD", t)

    def test_dopelnia_wolne_miejsce(self):
        """Dlugi procesor nie moze zabierac ze soba RAM-u (Chromebook 10612: tytul
        mial 60 znakow, bez procesora i pamieci). Po skroceniu wraca to, co sie
        jeszcze miesci."""
        g = self.modul()
        attrs = {"Producent": "HP", "Model": "Chromebook Fortis 14 G10",
                 "Procesor": "Intel Pentium Silver N6000 Bardzo Dlugi Opis Procesora",
                 "Ilość pamięci RAM": "8 GB", "Dysk": "64 GB", "Typ dysku": "eMMC",
                 "Zainstalowany system": "Chrome OS", "Ekran dotykowy": "Tak"}
        t = g.build_title(attrs, {"slowo_dotyku_tytulu": "Touchscreen"},
                          {"sufiks_tytulu": {"Chrome OS": "ChromeOS"}},
                          {"dopisek_tytulu": "Garantie"})
        self.assertLessEqual(len(t), 80, t)
        self.assertIn("Pentium Silver N6000 8GB", t)
        self.assertNotIn("Intel Pentium", t)
        self.assertGreater(len(t), 70, t)

    def test_marka_nie_powtarza_sie_i_bez_polskiego_roku(self):
        t = self.tytul(model="Apple MacBook Pro A1707 2017r.", producent="Apple")
        self.assertTrue(t.startswith("Apple MacBook Pro A1707 2017 "), t)
        self.assertNotIn("Apple Apple", t)
        self.assertNotIn("r.", t)


class SkrotSystemuWTytule(unittest.TestCase):
    """W tytule ma byc samo 'Win11' albo 'Win10', bez Pro i Home.

    Decyzja Marka z 13.11.2026, podjeta mimo danych: 89% ofert to Pro, wiec
    skrocenie zdejmuje z tytulu fraze, ktorej kupujacy szukaja. Pelna nazwa
    systemu zostaje w opisie i w aspekcie, wiec informacja nie ginie.
    """

    def test_mapy_wszystkich_rynkow_skracaja_windowsa(self):
        import json
        for plik in ("config/aspects.json", "config/kraje/it/aspects.json",
                     "config/kraje/es/aspects.json", "config/kraje/fr/aspects.json",
                     "config/kraje/nl/aspects.json"):
            with self.subTest(plik=plik):
                mapa = json.loads((ROOT / plik).read_text(encoding="utf-8"))["sufiks_tytulu"]
                zle = {k: v for k, v in mapa.items()
                       if not k.startswith("_") and isinstance(v, str)
                       and re.match(r"^Win[\d/]+\s+\S", v)}
                self.assertEqual(zle, {}, f"zostaly nieskrocone: {zle}")

    def test_chromeos_i_macos_zostaja_nietkniete(self):
        import json
        mapa = json.loads((ROOT / "config/aspects.json").read_text(encoding="utf-8"))["sufiks_tytulu"]
        self.assertEqual(mapa.get("Chrome OS"), "ChromeOS")
        self.assertEqual(mapa.get("Mac OS Ventura"), "macOS")


if __name__ == "__main__":
    unittest.main()
