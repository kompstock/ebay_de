#!/usr/bin/env python3
"""Generuje CSV eBay DE z feedu XML KOMPRE.
Zasady egzekwowane twardo:
  1. Brak kompletnych danych GPSR (producent + osoba odpowiedzialna w UE)
     -> produkt NIE trafia do CSV.
  2. Wartosc opisowa bez dokladnego tlumaczenia w slowniku
     -> produkt NIE trafia do CSV, laduje w kolejce review.
  3. Wartosc aspektu spoza zamknietego slownika
     -> pole zostaje puste, wartosc laduje w kolejce review.
  4. Polskie slowo lub znak diakrytyczny w gotowym opisie
     -> produkt NIE trafia do CSV.
  5. Klasa stanu ([Klasa A-]) nie pojawia sie w OPISIE.
     Wybiera ConditionID, a od 13.11.2026 idzie takze na koniec TYTULU -
     ale tylko w profilach bez GW24 ('klasa_w_tytule' w settings.json).

Laptopy i komputery sa rozdzielone przez PROFIL PRODUKTU
(settings["profile_produktu"], wybierany przez typ_produktu() z kategorii XML).
Profil trzyma wszystko, co zalezy od typu towaru: szablon opisu, nazwy pol
w feedzie, pola wymagane, kategorie eBay, cechy zakladane z gory. Dzieki temu
w tym pliku nie ma juz ani jednego "if kategoria == Komputery" - nowy typ
towaru dodaje sie w settings.json, nie w kodzie.

Dlaczego to wazne akurat tutaj: feed nazywa te same pola inaczej dla laptopa
i dla peceta ("Kondycja" vs "Kondycja sprzetu", "Zlacza z tylu" vs "Zlacza
zewnetrzne"). Sprowadzamy je do jednej nazwy raz, w zbierz_produkty(), zeby
reszta pipeline'u nie musiala znac tej roznicy.
"""
from __future__ import annotations
import argparse
import csv
import html
import json
import hashlib
import math
import os
import re
import sys
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
import allegro
import duplikaty
import gwarancja
import oferty_wariantowe
import warianty
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
ROOT = Path(__file__).resolve().parents[1]
# Pola kondycji, ktore w ogole tlumaczymy. KTORE Z NICH BLOKUJA produkt, decyduje
# profil ("wymagane_tlumaczenia") - desktop nie ma ekranu ani baterii, wiec nie
# moze na nich polec, ale jesli feed cos tam poda, ma to wyjsc po niemiecku.
REQUIRED_TRANSLATIONS = (
    "Kondycja sprzętu", "Stan obudowy", "Stan ekranu", "Bateria", "W zestawie",
)
# Kolumny, po ktorych poznajemy eksport aktywnych ofert z eBaya. Zly plik
# wrzucony do katalogu ma sie skonczyc blokada, nie cichym brakiem zmian.
KOLUMNY_RAPORTU = (
    "Item number", "Custom label (SKU)", "Available quantity",
    "Start price", "Currency", "Listing site",
)
# Wartosci, ktore w feedzie znacza "nie wiemy". Traktujemy je jak puste pole,
# inaczej wygrywaja nad prawdziwymi danymi i wyciekaja do niemieckiego opisu.
BRAK_DANYCH = {"brak", "brak danych", "nie dotyczy", "-", "n/a"}
POLISH_CHARS = set("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ")
# Slowa, po ktorych poznajemy, ze do opisu wyciekl polski z feedu.
POLSKIE_SLOWA = (
    "i", "oraz", "lub", "albo", "we", "ze", "na", "do", "dla", "od", "po", "przy",
    "jest", "są", "może", "możliwy", "możliwe", "brak", "bez", "nowy", "nowa",
    "używany", "używana", "sprawny", "klawiatura", "obudowa", "zasilacz", "sprzęt",
    "typu", "złącze", "gniazdo", "czytnik", "ilość",
)
# Granica slowa liczona razem z literami akcentowanymi calej Latin-1/Latin Extended-A.
# Samo \w nie wystarcza: bez tego "Gerät" czy "perché" rozpadaja sie na kawalki
# i lista trafia w srodek niemieckiego albo wloskiego wyrazu.
GRANICA = r"[\wÀ-ſ]"


def wzorzec_polskiego(wyjatki=()) -> re.Pattern:
    """Detektor polszczyzny dla danego rynku.

    Czesc polskich slow to zwyczajne slowa jezyka docelowego - wloskie "i" to
    rodzajnik i wystepuje w kazdym opisie. Gdyby lista byla wspolna, Wlochy
    odpadalyby w calosci na falszywym alarmie. Rynek moze wiec wskazac wyjatki.
    """
    pomijane = {w.lower() for w in wyjatki}
    slowa = [w for w in POLSKIE_SLOWA if w.lower() not in pomijane]
    return re.compile(rf"(?<!{GRANICA})({'|'.join(slowa)})(?!{GRANICA})", re.IGNORECASE)


POLISH_WORDS = wzorzec_polskiego()
WYMAGANE_KLUCZE = {
    "settings": ["zdania_wiodace", "typ_produktu", "cena.vat_zrodla", "cena.vat_wzoru",
                 "cena.wysylka_eur", "cena.prowizja", "cena.ads", "kategorie",
                 "sekcja_business_notebook", "min_produktow_w_feedzie", "company_since",
                 "profile_produktu"],
    "aspects": ["konnektivitaet.etykieta_na_aspekt", "porty_reguly", "klawiatura_czesci",
                "sufiks_tytulu", "betriebssystem", "condition_id"],
    "translations": ["values"],
    "manufacturers": ["producenci", "aliasy"],
}
def sprawdz_konfiguracje(cfg: dict) -> list[str]:
    """Wychwytuje rozjazd wersji: nowy kod ze starym plikiem konfiguracyjnym.
    Bez tego brakujacy klucz konczy sie zerem produktow i komunikatem,
    z ktorego nic nie wynika.
    """
    braki = []
    for plik, klucze in WYMAGANE_KLUCZE.items():
        dane = cfg.get(plik, {})
        for klucz in klucze:
            biezacy = dane
            for czesc in klucz.split("."):
                if not isinstance(biezacy, dict) or czesc not in biezacy:
                    braki.append(f"config/{plik}.json: brak '{klucz}'")
                    break
                biezacy = biezacy[czesc]
    return braki
def sprawdz_profile(cfg: dict) -> list[str]:
    """Kazda kategoria XML musi miec kompletny profil: typ, szablon i slownik eBaya.

    Bez tego brak kategorii w ebay-vocab.json konczyl sie KeyError zlapanym jako
    'blad_konwersji' - produkty cicho znikaly, a raport mowil "ok": true.
    Tutaj to samo jest twarda blokada z nazwa pliku do naprawienia.
    """
    settings = cfg["settings"]
    braki: list[str] = []
    # Typy osiagalne z kategorii XML plus warianty (np. nowy komputer, ktory
    # siedzi w tej samej kategorii co poleasingowy).
    typy: dict[str, str] = {}
    for kategoria in settings.get("xml_categories", []):
        typy.setdefault(typ_produktu(kategoria, settings), kategoria)
    # Typy osiagalne przez lancuch regul - powtarzamy, az nic nowego nie przybedzie.
    warianty = settings.get("typ_produktu_warianty", {})
    for _ in range(len(warianty) + 1):
        przed = len(typy)
        for bazowy, wariant in warianty.items():
            if bazowy not in typy:
                continue
            for regula in (wariant if isinstance(wariant, list) else [wariant]):
                if not isinstance(regula, dict):
                    continue
                for docelowy in regula.get("gdy", {}):
                    typy.setdefault(docelowy, f"{typy[bazowy]} / wariant '{docelowy}'")
        if len(typy) == przed:
            break
    for typ, kategoria in typy.items():
        profil = settings.get("profile_produktu", {}).get(typ)
        if not profil:
            braki.append(f"config/settings.json: kategoria XML '{kategoria}' ma typ "
                         f"'{typ}', ale nie ma bloku profile_produktu['{typ}']")
            continue
        katalog = cfg.get("kraj", {}).get("katalog_szablonow", "templates")
        szablon = profil.get("szablon", "")
        if not szablon or not (ROOT / katalog / szablon).is_file():
            braki.append(f"{katalog}/{szablon or '(brak wpisu)'}: profil '{typ}' wskazuje "
                         f"na szablon opisu, ktorego nie ma")
        if not profil.get("gwarancja"):
            braki.append(f"config/settings.json: profil '{typ}' nie podaje 'gwarancja' "
                         f"- opis wyszedlby bez okresu gwarancji")
        for klucz in ("kategoria_ebay", "kategoria_ebay_apple"):
            nazwa = profil.get(klucz)
            if not nazwa:
                continue
            numer = settings.get("kategorie", {}).get(nazwa)
            if not numer:
                braki.append(f"config/settings.json: profil '{typ}' wskazuje na "
                             f"kategorie '{nazwa}', ktorej nie ma w 'kategorie'")
            elif numer not in cfg["vocab"]["kategorie"]:
                braki.append(f"config/ebay-vocab.json: brak slownika dla kategorii eBay "
                             f"{numer} (typ '{typ}') - przebuduj plik przez "
                             f"tools/build_vocab.py")
    return braki
def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
def fetch_bytes(url: str, timeout: int = 120) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "kompre-ebay-csv/2.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


# --------------------------------------------------------------------------- #
# zrodlo danych: glowny feed + zapasowe, adresy w sekretach GitHuba
# --------------------------------------------------------------------------- #
# Decyzja wlasciciela z 18.11.2026: dane bierzemy z zamanxml/1 (1.xml), a esolu
# zostaje jako zapas. ADRESY NIE STOJA W REPO: sa w sekretach FEED_URL (glowny)
# i FEED_URL_ZAPAS (kolejne adresy, po jednym w linii albo po przecinku).
# Do raportu, logow i na strone trafia tylko etykieta ('glowne', 'zapas 1'),
# nigdy adres - strona z plikami jest publiczna.
_ZNACZNIK_AKTUALIZACJI = re.compile(
    rb"<!--\s*Last updated:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*\(UTC([+-]\d{1,2})\)\s*-->")


def zrodla_feedu(settings: dict, srodowisko=None) -> list[tuple[str, str]]:
    """[(etykieta, adres)] w kolejnosci prob. Bez sekretow (np. przebieg lokalny)
    zostaje 'feed_url' z settings.json, jesli ktos go tam wpisze."""
    srodowisko = os.environ if srodowisko is None else srodowisko
    glowny = (srodowisko.get("FEED_URL") or "").strip()
    zapas = [a for a in re.split(r"[\s,;]+", srodowisko.get("FEED_URL_ZAPAS") or "") if a]
    if not glowny and not zapas:
        glowny = (settings.get("feed_url") or "").strip()
    zrodla = [("glowne", glowny)] if glowny else []
    return zrodla + [(f"zapas {i}", adres) for i, adres in enumerate(zapas, start=1)]


def sprawdz_feed(dane: bytes, teraz: datetime, ustawienia: dict) -> tuple[str, str | None]:
    """('' gdy plik nadaje sie do uzycia, inaczej powod; czas aktualizacji z pliku albo None).

    Zapas ma sens tylko wtedy, gdy umiemy rozpoznac ZLY plik, a nie tylko brak pliku:
    pusta odpowiedz, strona bledu zamiast XML-a, ucieta lista albo plik, ktorego
    nikt od dawna nie odswiezal (1.xml ma w drugiej linii 'Last updated')."""
    try:
        korzen = ET.fromstring(dane)
    except ET.ParseError as exc:
        return f"to nie jest poprawny XML ({exc})", None
    min_ofert = int(ustawienia.get("min_ofert", 0) or 0)
    ofert = len(korzen.findall("./o"))
    if ofert < min_ofert:
        return f"tylko {ofert} produktow (minimum {min_ofert})", None
    trafienie = _ZNACZNIK_AKTUALIZACJI.search(dane[:1000])
    if not trafienie:
        return "", None
    strefa = timezone(timedelta(hours=int(trafienie[2])))
    kiedy = datetime.strptime(trafienie[1].decode(), "%Y-%m-%d %H:%M").replace(tzinfo=strefa)
    kiedy_utc = kiedy.astimezone(timezone.utc)
    wiek_h = (teraz - kiedy_utc).total_seconds() / 3600
    max_wiek = float(ustawienia.get("max_wiek_h", 0) or 0)
    if max_wiek and wiek_h > max_wiek:
        return (f"nieaktualny - ostatnia aktualizacja {wiek_h:.0f} h temu (limit {max_wiek:.0f} h)",
                kiedy_utc.strftime("%Y-%m-%d %H:%M UTC"))
    return "", kiedy_utc.strftime("%Y-%m-%d %H:%M UTC")


def _opis_bledu(exc: Exception) -> str:
    """Opis bledu pobierania BEZ adresu (URLError potrafi go zawierac)."""
    kod = getattr(exc, "code", None)
    return f"{type(exc).__name__} {kod}" if kod else type(exc).__name__


def pobierz_feed(settings: dict, teraz: datetime | None = None, pobierz=None,
                 srodowisko=None) -> tuple[bytes | None, dict]:
    """Pierwszy dobry feed z listy zrodel: (dane albo None, opis do raportu)."""
    pobierz = pobierz or fetch_bytes
    teraz = teraz or datetime.now(timezone.utc)
    ustawienia = settings.get("zrodla_feedu") or {}
    proby_na_zrodlo = max(1, int(ustawienia.get("proby", 2) or 1))
    odrzucone = []
    zrodla = zrodla_feedu(settings, srodowisko)
    for etykieta, adres in zrodla:
        powod, kiedy, dane = "", None, None
        for _ in range(proby_na_zrodlo):
            try:
                dane = pobierz(adres)
                break
            except Exception as exc:              # noqa: BLE001 - kazdy blad sieci = nastepne zrodlo
                powod = "nie pobrano: " + _opis_bledu(exc)
        if dane is not None:
            powod, kiedy = sprawdz_feed(dane, teraz, ustawienia)
        if powod:
            odrzucone.append({"zrodlo": etykieta, "powod": powod})
            continue
        return dane, {"zrodlo": etykieta, "aktualizacja_pliku": kiedy, "zrodel": len(zrodla),
                      "odrzucone": odrzucone}
    return None, {"zrodlo": None, "zrodel": len(zrodla), "odrzucone": odrzucone}
def _adresy_nbp(url: str) -> list[str]:
    """Adres z configu i ten sam kurs innym zapytaniem ('/last/1/' = ostatnia tabela)."""
    zapasowy = re.sub(r"/rates/A/([A-Z]{3})/(\?|$)", r"/rates/A/\1/last/1/\2", url)
    return [url] + ([zapasowy] if zapasowy != url else [])


def fetch_nbp_rate(url: str, proby: int = 4, przerwa_s: float = 10.0, pobierz=None, czekaj=None) -> dict[str, Any]:
    """Kurs sredni EUR z NBP. 23.11.2026 API dwa razy z rzedu oddalo 404 (rano, Niemcy
    i Hiszpania), a kilka sekund pozniej dzialalo dla Francji i Wloch - stad kilka
    prob z przerwa i drugi adres. Gdy nic nie zadziala: KursNbpNiedostepny, a main()
    zapisuje raport z blokada zamiast wywracac sie bez raportu."""
    import time
    pobierz = pobierz or fetch_bytes
    czekaj = czekaj or time.sleep
    bledy = []
    for proba in range(proby):
        for adres in _adresy_nbp(url):
            try:
                payload = json.loads(pobierz(adres).decode("utf-8"))
                rate = payload["rates"][0]
                return {"currency": payload["currency"], "code": payload["code"],
                        "table": payload["table"], "number": rate["no"],
                        "effective_date": rate["effectiveDate"], "rate": float(rate["mid"])}
            except Exception as exc:              # noqa: BLE001 - kazdy blad = nastepna proba
                bledy.append(_opis_bledu(exc))
        if proba < proby - 1:
            czekaj(przerwa_s)
    raise KursNbpNiedostepny(f"{len(bledy)} prob, ostatni blad: {bledy[-1] if bledy else '?'}")


class KursNbpNiedostepny(RuntimeError):
    pass
def norm(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(c for c in value if not unicodedata.combining(c))
    value = value.replace("ł", "l").replace("Ł", "l")
    value = re.sub(r"\s*,\s*", ", ", value)   # "a,b" i "a, b" to ten sam klucz
    return re.sub(r"\s+", " ", value).strip().lower()
def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()
def e(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)
def text(node: ET.Element | None) -> str:
    return (node.text or "").strip() if node is not None else ""
def offer_attrs(offer: ET.Element) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in offer.findall("./attrs/a"):
        name = (item.get("name") or "").strip()
        if name:
            out[name] = normalize_space(text(item))
    return out
def zastosuj_aliasy(attrs: dict[str, str], profil: dict) -> dict[str, str]:
    """Sprowadza nazwy pol z feedu do jednej, kanonicznej postaci.

    Feed opisuje laptopa i peceta innymi nazwami tych samych pol ("Kondycja"
    kontra "Kondycja sprzetu"). Tlumaczymy je RAZ, tutaj, zeby reszta kodu
    widziala tylko nazwy laptopowe i nie musiala wiedziec, co czyta.

    'aliasy_atrybutow': wygrywa pierwsza niepusta nazwa z listy.
    'scal_atrybuty':    wszystkie niepuste sklejamy przecinkiem (zlacza peceta
                        sa w feedzie rozbite na "z tylu" i "z boku").
    Klucze zaczynajace sie od '_' to komentarze w JSON-ie, nie pola.
    """
    out = dict(attrs)
    for docelowe, zrodla in profil.get("aliasy_atrybutow", {}).items():
        if docelowe.startswith("_"):
            continue
        for kandydat in ([zrodla] if isinstance(zrodla, str) else zrodla):
            if out.get(kandydat):
                out[docelowe] = out[kandydat]
                break
    for docelowe, zrodla in profil.get("scal_atrybuty", {}).items():
        if docelowe.startswith("_"):
            continue
        czesci = [out[k] for k in zrodla if out.get(k)]
        if czesci:
            out[docelowe] = ", ".join(dict.fromkeys(czesci))
    return out
class Review:
    def __init__(self) -> None:
        self.items: set[tuple[str, str, str]] = set()
    def add(self, kind: str, field: str, value: str) -> None:
        self.items.add((kind, field, value))
    def rows(self) -> list[tuple[str, str, str]]:
        return sorted(self.items)
    def top(self, kind: str, by: str = "value", limit: int = 20):
        idx = 1 if by == "field" else 2
        counter = Counter(item[idx] for item in self.items if item[0] == kind)
        # Sortujemy po liczbie, a remisy alfabetycznie. Samo most_common() daje
        # przy remisie kolejnosc wstawiania do Countera, czyli kolejnosc iteracji
        # po zbiorze 'items' - a ta zmienia sie miedzy procesami. Raport dla tego
        # samego feedu wychodzil raz tak, raz tak i nie dalo sie porownac dwoch
        # przebiegow. Wiekszosc tych list to same remisy po 1 produkcie.
        wg_liczby = sorted(counter.items(), key=lambda para: (-para[1], para[0]))
        return [{"wartosc": v, "produktow": n} for v, n in wg_liczby[:limit]]
def suggest_translation(value: str, translations: dict) -> str:
    out = value
    for source, target in sorted(
        translations.get("_podpowiedzi", {}).items(), key=lambda i: len(i[0]), reverse=True
    ):
        out = re.sub(re.escape(source), target, out, flags=re.IGNORECASE)
    return normalize_space(out)
def nadpisane_tlumaczenie(field: str, value: str, nadpisania: dict) -> str:
    """Tlumaczenie specyficzne dla typu towaru, wazniejsze niz wspolny slownik.

    translations.json jest jeden na caly sklep i pisany pod laptopa: pod
    "Zasilacz z przewodem" siedzi tam "Notebook, Netzteil mit Kabel". W opisie
    peceta to po prostu nieprawda, wiec profil moze podmienic takie wartosci.
    """
    for klucz, niemiecki in (nadpisania or {}).get(field, {}).items():
        if not klucz.startswith("_") and norm(klucz) == norm(value):
            return niemiecki
    return ""
def translate_value(field: str, value: str, translations: dict, review: Review,
                    nadpisania: dict | None = None) -> str | None:
    if not value:
        return ""
    wlasne = nadpisane_tlumaczenie(field, value, nadpisania or {})
    if wlasne:
        return wlasne
    hit = translations["values"].get(norm(value))
    if hit:
        return hit
    review.add("tlumaczenie", field,
               f"{value}  ->  [propozycja] {suggest_translation(value, translations)}")
    return None
def has_polish_leak(text_value: str, wyjatki=(), znaki_dozwolone=()) -> str | None:
    """Sprawdza tylko tekst widoczny dla kupujacego.
    CSS musi wypasc PRZED sprawdzeniem - selektor '.kpx-key i{...}' zawiera
    samotne 'i' i bez tego wywala falszywy alarm na kazdym produkcie.

    'znaki_dozwolone' to litery, ktore rynek docelowy ma we wlasnym alfabecie.
    Hiszpanski pisze "Configuracion" przez 'o' z kreska, czyli dokladnie ten sam
    znak, co polskie "ktory" - bez tego wyjatku KAZDA hiszpanska oferta odpadala
    na falszywym alarmie. Wloski nie potrzebuje nic: jego akcenty to a e i o u
    z innymi kreskami, ktore z polskim zbiorem nie maja czesci wspolnej.
    Siec na slowa dziala dalej w calosci, wiec polskie zdanie nadal sie lapie.
    """
    szukane = POLISH_CHARS - set(znaki_dozwolone)
    plain = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", text_value)
    plain = re.sub(r"(?s)<!--.*?-->", " ", plain)
    plain = html.unescape(re.sub(r"<[^>]+>", " ", plain))
    for i, char in enumerate(plain):
        if char in szukane:
            kontekst = normalize_space(plain[max(0, i - 45):i + 45])
            return f"znak {char!r} w: ...{kontekst}..."
    match = (wzorzec_polskiego(wyjatki) if wyjatki else POLISH_WORDS).search(plain)
    if match:
        kontekst = normalize_space(plain[max(0, match.start() - 45):match.end() + 45])
        return f"slowo {match.group(0)!r} w: ...{kontekst}..."
    return None
def wpis_bez_wzgledu_na_wielkosc(mapa: dict, klucz: str, domyslnie: str = "") -> str:
    """Slowniki w configu sa spisane 'ladnie' ('Brak systemu'), a feed pisze jak
    popadnie ('brak systemu'). Dopasowanie znak w znak gubilo takie wpisy po cichu.
    Wartosci nie-tekstowe pomijamy - w aspects.json siedza tam zagniezdzone bloki.
    """
    if not klucz:
        return domyslnie
    trafienie = mapa.get(klucz)
    if isinstance(trafienie, str):
        return trafienie
    szukany = norm(klucz)
    for nazwa, wartosc in mapa.items():
        if isinstance(wartosc, str) and not nazwa.startswith("_") and norm(nazwa) == szukany:
            return wartosc
    return domyslnie
# Stala, a nie slownik w srodku brand_name(), bo ta sama lista sluzy duplikatom
# do zdejmowania nazwy producenta z poczatku modelu ("Lenovo ThinkPad T480").
MARKI_ZNANE = {"lenovo": "Lenovo", "dell": "Dell", "hp": "HP", "fujitsu": "Fujitsu",
               "apple": "Apple", "acer": "Acer", "asus": "ASUS", "toshiba": "Toshiba",
               "microsoft": "Microsoft", "panasonic": "Panasonic", "samsung": "Samsung",
               "dynabook": "Dynabook"}
def brand_name(value: str) -> str:
    return MARKI_ZNANE.get(norm(value), value.title())
def clean_capacity(value: str, jednostki: dict | None = None) -> str:
    """Pojemnosc w zapisie eBaya.

    Feed pisze '1000 GB' i '2000 GB', a slownik eBaya zna tylko '1 TB' i '2 TB'.
    Zapis z ukosnikiem ('120/128 GB') to widelki sprzedawcy - bierzemy wieksza
    wartosc, bo to ta, ktora kupujacy dostanie co najmniej.
    """
    v = normalize_space(re.sub(r"(?i)(\d)\s*(GB|TB|MB)\b", r"\1 \2", value or ""))
    widelki = re.match(r"^(\d+)\s*/\s*(\d+)\s*(GB|TB)$", v, re.I)
    if widelki:
        v = f"{max(int(widelki.group(1)), int(widelki.group(2)))} {widelki.group(3).upper()}"
    pelne_tb = re.match(r"^(\d+)000\s*GB$", v, re.I)
    if pelne_tb:
        v = f"{pelne_tb.group(1)} TB"
    return zamien_jednostke(v, jednostki)


def zamien_jednostke(wartosc: str, jednostki: dict | None) -> str:
    """'256 GB' -> '256 Go' na rynkach, ktore pisza pojemnosc po swojemu.

    To NIE jest kosmetyka. Francuska lista dozwolonych wartosci zna wylacznie
    'Go' i 'To' - ani jednego 'GB'. Bez tej podmiany kazda francuska oferta
    szla z pojemnoscia spoza slownika: RAM, dysk i SSD naraz. Rynek, ktory
    mapy nie poda, dostaje zapis angielski, czyli to co dotad.
    """
    if not jednostki or not wartosc:
        return wartosc
    return re.sub(r"\b(GB|TB|MB)\b",
                  lambda m: jednostki.get(m.group(1), m.group(1)), wartosc)
def screen_size_de(value: str, format_rynku: str = "{n} Zoll") -> str:
    """Przekatna w zapisie danego rynku: '15,6 Zoll' po niemiecku, '15,6"' po wlosku.

    Format bierze sie z konfiguracji kraju. Aspekt jest WYMAGANY, wiec zly zapis
    nie konczy sie pustym polem, tylko odrzuceniem calej oferty przez eBay.
    Domyslna wartosc jest niemiecka, bo tak wygladalo to zanim powstaly kraje.
    """
    number = re.search(r"\d+(?:[.,]\d+)?", value or "")
    return format_rynku.format(n=number.group(0).replace(".", ",")) if number else ""
def taktowanie_opis(value: str) -> str:
    """Pelny zakres taktowania do OPISU: '2.50 - 3.10 GHz' -> '2,50 - 3,10 GHz'.

    Aspekt eBaya przyjmuje jedna liczbe, wiec tam idzie base_clock() z dolna
    wartoscia. Ale w opisie sama dolna wprowadza w blad: kupujacy widzi
    '1,60 GHz' przy procesorze, ktory w turbo osiaga ponad dwa razy tyle.
    Feed podaje zakres w 1638 z 2071 pozycji - szkoda go gubic.
    """
    surowy = normalize_space(value or "")
    zakres = re.match(r"^\s*(\d+[.,]\d+)\s*[-–]\s*(\d+[.,]\d+)\s*GHz\s*$", surowy, re.I)
    if zakres:
        return f"{zakres.group(1).replace('.', ',')} - {zakres.group(2).replace('.', ',')} GHz"
    return base_clock(value)
def base_clock(value: str) -> str:
    """Taktowanie w formacie eBaya: ZAWSZE dwa miejsca po przecinku.

    Slownik eBaya zna "1,60 GHz", nie zna "1,6 GHz". Feed Allegro podaje jedno
    miejsce, feed sklepowy dwa - bez wyrownania 726 ofert traci ten aspekt.
    """
    match = re.search(r"(\d+)[.,](\d+)", value or "")
    if not match:
        return ""
    return f"{match.group(1)},{match.group(2)[:2].ljust(2, '0')} GHz"
def zrodlo_procesora(attrs: dict) -> str:
    """Feed podaje procesor w czterech miejscach. Bierzemy pierwsze uzyteczne.
    1. pole 'Procesor'
    2. 'Informacje dodatkowe' z etykieta - 'Model procesora: i5-8300H, 8 gen.'
    3. 'Informacje dodatkowe' bez etykiety - kategoria Komputery wpisuje tam goly
       ciag producenta ('Intel(R) Core(TM) i5-8500T Processor 9M Cache'). Bierzemy
       je TYLKO gdy cpu_candidates() cos z nich wyciaga, zeby do tytulu nie trafilo
       przypadkowe zdanie o braku podstawki.
    4. 'Seria procesora' - zgrubnie, ale dla Celerona czy Xeona eBay to akceptuje

    'Brak' traktujemy jak puste pole. Inaczej wygrywalo nad prawdziwymi danymi
    z 'Informacje dodatkowe', a do opisu wyciekalo polskie slowo.
    """
    procesor = attrs.get("Procesor", "")
    if procesor and norm(procesor) not in BRAK_DANYCH:
        return procesor
    dodatkowe = attrs.get("Informacje dodatkowe", "")
    for wzorzec in (r"Model procesora\s*:\s*(.+?)(?:$|\|)", r"Procesor\s*:\s*(.+?)(?:;|\||$)"):
        m = re.search(wzorzec, dodatkowe, re.I)
        if m and m.group(1).strip():
            return m.group(1).strip()
    if dodatkowe and cpu_candidates(dodatkowe):
        return dodatkowe
    seria = attrs.get("Seria procesora", "")
    return "" if norm(seria) in BRAK_DANYCH else seria
def procesor_opis(raw: str, opis_generacji: str = "{n}. Generation",
                  opis_cache: str = "{n} MB Cache") -> str:
    """'i5 - 8400H, 8MB Cache, 8 gen.' -> 'Intel Core i5-8400H (8. Generation, 8 MB Cache)'.

    Surowy zapis z feedu jest polski i skrocony - w ofercie wyglada obco. Slowa
    w nawiasie ida WPROST do tytulu opisu i do tabelki, wiec musza byc w jezyku
    rynku: po wlosku '8a generazione, 6 MB di cache'. Domyslne wartosci sa
    niemieckie, bo tak dzialalo, zanim powstaly kraje.
    """
    kandydaci = cpu_candidates(raw)
    nazwa = kandydaci[0] if kandydaci else normalize_space(raw)
    dodatki = []
    gen = re.search(r"(\d{1,2})\s*gen", raw or "", re.I)
    if gen:
        dodatki.append(opis_generacji.format(n=int(gen.group(1))))
    cache = re.search(r"(\d+)\s*MB\s*Cache", raw or "", re.I)
    if cache:
        dodatki.append(opis_cache.format(n=cache.group(1)))
    return f"{nazwa} ({', '.join(dodatki)})" if dodatki else nazwa
def liczebnik_ang(n: int) -> str:
    """1 -> '1st', 2 -> '2nd', 11 -> '11th'. Potrzebne tam, gdzie eBay zostawil
    na lokalnej liscie angielskie nazwy pokolen."""
    if 11 <= n % 100 <= 13:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def formaty_generacji(format_generacji) -> list[str]:
    """Rynek moze podac jeden zapis pokolenia albo kilka.

    eBay.es ma liste NIESPOJNA: 'Intel Core i5 8th Gen.' po angielsku, ale
    'Intel Core i5 12a generacion' po hiszpansku. Jeden wzorzec nie obsluzy
    obu, a aspekt procesora jest wymagany - oferta ze starszym procesorem
    odpadala w calosci. Podajemy wiec wszystkie zapisy; ten, ktory faktycznie
    jest w slowniku rynku, wybierze sie sam przy dopasowaniu kandydatow.
    """
    return [format_generacji] if isinstance(format_generacji, str) else list(format_generacji)


def cpu_candidates(processor: str, format_generacji="{n}. Gen") -> list[str]:
    """Zwraca kandydatow od najbardziej do najmniej precyzyjnego.
    Feed uzywa formatu 'i5 - 1135G7, 8MB Cache, 11 gen.' albo 'Ryzen 5 PRO 4650U'.
    """
    # (R), (TM) i symbole handlowe rozdzielaja nazwe od modelu w feedzie komputerow
    # ("Intel(R) Xeon(R) Processor E5-1620 v3") - bez tego zaden wzorzec nie trafia.
    p = normalize_space(re.sub(r"[®™©]|\((?:R|TM|C)\)", " ", (processor or "").upper()))
    out: list[str] = []
    ultra = re.search(r"ULTRA\s*([3579])\s*-?\s*(\d{3}[A-Z]*)", p)
    if ultra:
        out.append(f"Intel Core Ultra {ultra.group(1)} {ultra.group(2)}")
        return out
    if "XEON" in p:
        # eBay ma w slowniku tylko "Intel Xeon" i "Intel Xeon W" plus kilka modeli
        # mobilnych - dokladna nazwa E5-1620 v3 i tak nie przejdzie, wiec zaraz po
        # niej podajemy rodzine.
        model = re.search(r"XEON\s*(?:PROCESSOR\s*)?([EW])\s*-?\s*(\d{3,5}[A-Z]*)"
                          r"(?:\s*V\s*(\d))?", p)
        if model:
            dokladny = f"Intel Xeon {model.group(1)}-{model.group(2)}"
            out.append(f"{dokladny} v{model.group(3)}" if model.group(3) else dokladny)
            if model.group(1) == "W":
                out.append("Intel Xeon W")
        out.append("Intel Xeon")
        return out
    ryzen = re.search(r"RYZEN\s*([3579])\s*(PRO)?\s*(\d{4}[A-Z]*)", p)
    if ryzen:
        pro = " PRO" if ryzen.group(2) else ""
        out.append(f"AMD Ryzen {ryzen.group(1)}{pro} {ryzen.group(3)}")
        out.append(f"AMD Ryzen {ryzen.group(1)}{pro} {ryzen.group(3)[0]}000 Series")
        out.append(f"AMD Ryzen {ryzen.group(1)}{pro}")
        if pro:                                   # eBay nie ma wszystkich wariantow PRO
            out.append(f"AMD Ryzen {ryzen.group(1)} {ryzen.group(3)[0]}000 Series")
            out.append(f"AMD Ryzen {ryzen.group(1)}")
        return out
    core = re.search(r"\bI([3579])\s*-?\s*(\d{4,5}[A-Z]{0,2}\d?)", p)
    if core:
        rodzina, model = core.group(1), core.group(2)
        out.append(f"Intel Core i{rodzina}-{model}")
        cyfry = re.match(r"\d+", model).group(0)
        gen = re.search(r"(\d{1,2})\s*GEN", p)
        if gen:
            numer = int(gen.group(1))
        elif len(cyfry) == 5:
            numer = int(cyfry[:2])
        elif cyfry.startswith("1") and len(cyfry) == 4:
            numer = int(cyfry[:2])          # 1135G7 -> 11, 1235U -> 12
        else:
            numer = int(cyfry[0])           # 8365U -> 8
        # Zapas na wypadek, gdy dokladnego modelu nie ma w slowniku eBaya.
        # Nazwa generacji jest inna na kazdym rynku - po niemiecku "8. Gen",
        # po wlosku "8a generazione". Zaszyta na sztywno kosztowala kazda oferte,
        # ktorej procesora nie ma na liscie wprost: aspekt jest WYMAGANY.
        for wzor in formaty_generacji(format_generacji):
            out.append(f"Intel Core i{rodzina} "
                       f"{wzor.format(n=numer, ord=liczebnik_ang(numer))}")
        out.append(f"Intel Core i{rodzina}")
        return out
    celeron = re.search(r"CELERON\s*([A-Z]?\d{4}[A-Z]*)", p)
    if celeron:
        out += [f"Intel Celeron {celeron.group(1)}", "Intel Celeron"]
        return out
    silver = re.search(r"SILVER\s*([A-Z]?\d{4}[A-Z]*)", p)
    if silver:
        out += [f"Intel Pentium Silver {silver.group(1)}", "Intel Pentium Silver", "Intel Pentium"]
        return out
    # sama nazwa rodziny - feed podaje ja w polu "Seria procesora"
    if "CELERON" in p:
        out.append("Intel Celeron")
    if "PENTIUM" in p:
        out.append("Intel Pentium")
    if "ATOM" in p:
        out.append("Intel Atom")
    rodzina = re.search(r"RYZEN\s*([3579])", p)
    if rodzina:
        out.append(f"AMD Ryzen {rodzina.group(1)}")
    return out
def processor_aspect(processor: str, series: str, review: Review) -> str:
    p = (processor or "").upper()
    for label, pattern in (("AMD Ryzen 3 PRO", r"RYZEN 3 PRO"), ("AMD Ryzen 5 PRO", r"RYZEN 5 PRO"),
                           ("AMD Ryzen 7 PRO", r"RYZEN 7 PRO"), ("AMD Ryzen 9 PRO", r"RYZEN 9 PRO"),
                           ("AMD Ryzen 3", r"RYZEN 3"), ("AMD Ryzen 5", r"RYZEN 5"),
                           ("AMD Ryzen 7", r"RYZEN 7"), ("AMD Ryzen 9", r"RYZEN 9")):
        if re.search(pattern, p):
            digits = re.search(r"\b([2-9])\d{3}", p)
            return f"{label} {digits.group(1)}000 Series" if digits else label
    intel = re.search(r"\bI([3579])[- ]?(\d{4,5})([A-Z]*)", p)
    if intel:
        exact = f"Intel Core i{intel.group(1)}-{intel.group(2)}{intel.group(3)}"
        num = intel.group(2)
        gen = num[:2] if len(num) == 5 else num[0]
        return f"{exact}|{int(gen)}. Gen"
    if "CELERON" in p:
        return "Intel Celeron"
    if "PENTIUM" in p:
        return "Intel Pentium"
    review.add("aspekt", "C:Prozessor", processor)
    return series or processor
def _rozbij_fragment(fragment: str) -> list[tuple[int, str]]:
    """Fragment listy zlacz -> pary (ilosc, etykieta)."""
    fragment = fragment.strip(" ,;.")
    if not fragment:
        return []
    if len(re.findall(r"\d+\s*x\s", fragment, re.I)) > 1:      # "1 x HDMI 2 x USB"
        # re.I jest tu konieczne: feed pisze raz "2x", raz "2X", a bez tego
        # drugi port zostawal doklejony do etykiety pierwszego.
        return [(int(c), l.strip(" ,;."))
                for c, l in re.findall(r"(\d+)\s*x\s*(.+?)(?=\s*\d+\s*x\s|$)",
                                       fragment, re.I)]
    m = re.match(r"^(\d+)\s*x\s*(.+)$", fragment, re.I)          # "2x USB 3.0"
    if m:
        return [(int(m.group(1)), m.group(2).strip(" ,;."))]
    m = re.match(r"^(.+?)\s*x\s*(\d+)$", fragment, re.I)          # "LAN x 1"
    if m:
        return [(int(m.group(2)), m.group(1).strip(" ,;."))]
    return [(1, fragment)]                                        # sama nazwa
def parse_ports_raw(value: str) -> list[tuple[int, str]]:
    """Feed zapisuje zlacza na trzy sposoby, czesto mieszajac je w jednym polu."""
    v = normalize_space(value or "")
    if not v:
        return []
    v = v.replace("×", "x")                    # feed miesza 'x' i '×'
    v = re.sub(r"(\d),(\d)", r"\1.\2", v)          # '3,5 mm' nie moze sie rozpasc na przecinku
    out: list[tuple[int, str]] = []
    if re.search(r"szt\.?", v, re.I):                             # "HDMI - 1 szt."
        for chunk in re.split(r"szt\.?", v, flags=re.I):
            m = re.match(r"^\s*(.*?)\s*-\s*(\d+)\s*$", chunk)
            if m and m.group(1).strip():
                out.append((int(m.group(2)), m.group(1).strip(" ,;.")))
        if out:
            return out
    for fragment in re.split(r"[,;]", v):                         # reszta: po przecinkach
        out += _rozbij_fragment(fragment)
    return out
def port_label(label: str, aspects: dict, review: Review) -> str:
    """Etykieta portu po niemiecku. Brak reguly -> pusty string (port pomijany)."""
    czysty = re.sub(r"\s*\([^)]*\)", "", label).strip(" ,;.")
    # Wpisy typu "inne" nic nie znacza dla kupujacego i nie sa bledem do zgloszenia.
    if norm(czysty) in {norm(w) for w in aspects["porty_reguly"].get("pomijaj", [])}:
        return ""
    hit = aspects["konnektivitaet"]["opis_etykiety"].get(norm(czysty))
    if hit:
        return hit
    # najpierw pelna etykieta - inaczej "USB Type-C (Thunderbolt 3)" gubi Thunderbolt
    for kandydat in (label, czysty):
        for wzorzec, niemiecki in aspects["porty_reguly"]["reguly"]:
            if re.search(wzorzec, norm(kandydat)) or re.search(wzorzec, kandydat):
                return niemiecki
    review.add("port", "opis", label)
    return ""
def connectivity_aspect(ports, aspects: dict, review: Review) -> str:
    """Jedno zrodlo prawdy: etykieta z regul, potem mapa na wartosc aspektu eBay."""
    cfg = aspects["konnektivitaet"]
    mapa, dozwolone = cfg["etykieta_na_aspekt"], cfg["_dozwolone"]
    znalezione: list[str] = []
    for _, surowa in ports:
        etykieta = port_label(surowa, aspects, review)
        # Jedno zlacze moze odpowiadac kilku wartosciom aspektu: gniazdo
        # "USB 3.2 Gen 2 Typ-C" to dla kupujacego i USB-C, i USB 3.2.
        wartosci = mapa.get(etykieta) or []
        for wartosc in ([wartosci] if isinstance(wartosci, str) else wartosci):
            if wartosc in dozwolone and wartosc not in znalezione:
                znalezione.append(wartosc)
    return "|".join(sorted(znalezione))
def features_aspect(attrs: dict, ports, aspects: dict, podswietlenie: bool | None = None,
                    profil: dict | None = None, review=None) -> str:
    """Cechy zakladane z gory bierzemy z profilu ('cechy_domyslne').

    Dla laptopa Bluetooth, Wi-Fi i mikrofon to zalozenia bezpieczne. Dla peceta
    nieprawdziwe, wiec jego profil ma tu pusta liste i licza sie wylacznie cechy
    wynikajace z feedu.
    """
    out: list[str] = list((profil or {}).get("cechy_domyslne", []))
    if attrs.get("Ekran dotykowy") == "Tak":
        out.append(aspects["besonderheiten"]["_touchscreen"])
    if norm(attrs.get("Kamera", "")).startswith("tak"):
        out.append(aspects["besonderheiten"]["_webcam"])
    if podswietlenie:
        out.append(aspects["besonderheiten"]["_podswietlenie"])
    allowed = aspects["besonderheiten"]["_dozwolone"]
    # Wartosc spoza listy znikala BEZ SLADU. Tak wlasnie przepadaly wloskie
    # 'Webcam integrata' i 'Tastiera retroilluminata', gdy lista byla jeszcze
    # niemiecka - oferta wychodzila ubozsza i nikt sie nie dowiadywal.
    for v in out:
        if v not in allowed and review is not None:
            review.add("cecha odrzucona", v, "nie ma jej na liscie dozwolonych tego rynku")
    return "|".join(v for v in out if v in allowed)
def gpu_clean(value: str) -> list[str]:  # noqa: C901
    """Feed: 'Grafika Intel HD 630 + Radeon Pro 460 4GB' -> kandydaci dla eBaya."""
    v = normalize_space(value or "")
    segmenty = re.split(r"\s*[+/]\s*", v)
    v = segmenty[0]                                          # uklad podstawowy
    # Sprzedawca dokleja na poczatku polskie okreslenia ("Grafika GTX 1650",
    # "NOWA GeForce RTX 3050"). Bez obciecia trafiaja do niemieckiego opisu
    # i produkt leci na bramce polskich slow.
    v = re.sub(r"(?i)^((grafika|nowa|nowy|nowe)\s+)+", "", v)
    v = re.sub(r"(?i)\s*(dla procesor\w*|for)\s+.*$", "", v)
    v = re.sub(r"(?i)\s*\d+\s*GB.*$", "", v).strip()
    if re.match(r"(?i)^UHD\s+Intel", v):
        v = re.sub(r"(?i)^UHD\s+Intel\s*", "Intel UHD ", v)
    out = [v]
    if v.upper().startswith("RADEON"):
        out.insert(0, "AMD " + v)
    # eBay pisze karty NVIDII zawsze z prefiksem producenta (72 wpisy zaczynaja sie
    # od "NVIDIA", zaden od samego "GeForce"), a feed podaje je bez niego.
    if v.upper().startswith(("GEFORCE", "QUADRO", "TITAN")):
        out.insert(0, "NVIDIA " + v)
    # eBay nazywa uklady Vega bez "RX" (wyjatek: Vega 10)
    bez_rx = re.sub(r"(?i)\bRX\s+(Vega\s+(?!10\b)\d+)", r"\1", out[0])
    if bez_rx != out[0]:
        out.insert(0, bez_rx)
    # "Intel UHD 620" -> "Intel UHD Graphics 620"
    for kandydat in list(out):
        if re.match(r"(?i)^Intel (UHD|HD)\b", kandydat) and "Graphics" not in kandydat:
            out.append(re.sub(r"(?i)^Intel (UHD|HD)\s*", lambda m: f"Intel {m.group(1).upper()} Graphics ", kandydat).strip())
        if re.match(r"(?i)^Intel Iris Xe$", kandydat.strip()):
            out.append("Intel Iris Xe Graphics")
    # ostatnia deska ratunku: sama rodzina
    u = out[0].upper()
    if u.startswith("INTEL UHD"):
        out.append("Intel UHD Graphics")
    elif u.startswith("INTEL HD"):
        out.append("Intel HD Graphics")
    elif "IRIS XE" in u:
        out.append("Intel Iris Xe Graphics")
    elif "RADEON" in u and "VEGA" not in u:
        out.append("AMD Radeon Graphics")
    return [x for x in dict.fromkeys(out) if x]
def nazwa_modelu(attrs: dict) -> str:
    """Marka + model, ale bez powtorzenia gdy feed juz ja w modelu zawiera.
    Feed miesza zapisy: raz 'ThinkPad T14', raz 'Apple MacBook Pro A1707'.
    """
    marka = brand_name(attrs.get("Producent", ""))
    model = normalize_space(attrs.get("Model", ""))
    if norm(model).startswith(norm(marka)):
        return model
    return normalize_space(f"{marka} {model}")
def series_aspect(model: str, aspects: dict) -> str:
    key = norm(model)
    for pattern, value in sorted(aspects["serie"]["wzorce"].items(), key=lambda i: -len(i[0])):
        if pattern in key:
            return value
    return ""
def year_aspect(model: str, aspects: dict) -> str:
    return aspects["erscheinungsjahr"]["modele"].get(norm(model), "")
def colour_aspect(model: str, aspects: dict) -> str:
    key = norm(model)
    for pattern, value in aspects["farbe"]["z_modelu"].items():
        if pattern in key:
            return value
    return aspects["farbe"]["domyslnie"]
def keyboard_parts(value: str, aspects: dict, review: Review) -> tuple[str, bool | None]:
    """Zwraca (opis po niemiecku, czy podswietlana). None = brak informacji."""
    cfg = aspects["klawiatura_czesci"]
    czesci, podswietlenie = [], None
    fragmenty: list[str] = []
    for kawalek in re.split(r"[,;]", value or ""):
        w_nawiasie = re.findall(r"\(([^)]*)\)", kawalek)
        fragmenty.append(re.sub(r"\([^)]*\)", " ", kawalek))
        fragmenty += w_nawiasie
    if True:
        for fragment in fragmenty:
            fragment = (fragment or "").strip(" ()")
            if not fragment:
                continue
            klucz = norm(fragment)
            if klucz in cfg["podswietlenie_nie"]:
                podswietlenie = False
            elif klucz in cfg["podswietlenie_tak"]:
                podswietlenie = True
            if klucz not in cfg["czesci"]:
                review.add("klawiatura", "Klawiatura (ISO lub ANSI)", fragment)
                return "", podswietlenie
            niemiecki = cfg["czesci"][klucz]
            if niemiecki:                      # pusty wpis = czlon swiadomie pomijany
                czesci.append(niemiecki)
    return ", ".join(dict.fromkeys(czesci)), podswietlenie
def tekst_wiodacy(attrs: dict, settings: dict, klucz: str = "zdania_wiodace") -> str:
    """Zdanie pod kafelkami, wybierane z puli na podstawie SKU.
    Wybor jest STALY, a nie losowy - ten sam produkt zawsze dostaje to samo zdanie.
    Inaczej kazde przegenerowanie opisu zmienialoby tresc wszystkich ofert.

    Profil moze wskazac wlasna pule ('zdania_wiodace' w profilu). Biurowe zdania
    o Wordzie i lekcjach online brzmia falszywie na komputerze do gier.
    """
    lista = settings.get(klucz, {}).get("lista", [])
    if not lista:
        return ""
    klucz = attrs.get("SKU") or attrs.get("Model", "")
    indeks = int(hashlib.md5(klucz.encode("utf-8")).hexdigest(), 16) % len(lista)
    return lista[indeks]
def typ_produktu(kategoria_xml: str, settings: dict, attrs: dict | None = None) -> str:
    """Rzeczownik do opisu i klucz profilu. Nowy typ = wpis w settings, zero zmian w kodzie.

    Kategoria XML nie zawsze wystarczy: nowy komputer do gier siedzi w tej samej
    kategorii "Komputery" co poleasingowy, a rozni go tylko wartosc pola kondycji.
    Dlatego po kategorii moze przyjsc wariant - patrz 'typ_produktu_warianty'.
    Wywolanie bez attrs zwraca typ bazowy (tak liczymy statystyki po kategoriach).
    """
    mapa = settings["typ_produktu"]
    typ = mapa.get(kategoria_xml, mapa["_domyslnie"])
    if attrs is None:
        return typ
    # Reguly sie LANCUCHUJA: po dopasowaniu szukamy dalej, juz dla nowego typu.
    # Pecet ma dwa niezalezne wymiary - nowy/poleasingowy ORAZ gwarancja - wiec
    # nowy zestaw z blizniakiem musi przejsc obie reguly po kolei.
    warianty = settings.get("typ_produktu_warianty", {})
    for _ in range(len(warianty) + 1):        # straznik przed petla w konfiguracji
        nastepny = _wariant_typu(typ, warianty, attrs)
        if nastepny is None:
            break
        typ = nastepny
    return typ
def _wariant_typu(typ: str, warianty: dict, attrs: dict) -> str | None:
    """Pierwsza pasujaca regula dla tego typu albo None. Kolejnosc regul
    w konfiguracji ustala pierwszenstwo."""
    wariant = warianty.get(typ)
    if not wariant:
        return None
    for regula in (wariant if isinstance(wariant, list) else [wariant]):
        if not isinstance(regula, dict):
            continue
        wartosc = norm(attrs.get(regula["pole"], ""))
        for docelowy, wartosci in regula["gdy"].items():
            if wartosc in {norm(w) for w in wartosci}:
                return docelowy
    return None
def profil_produktu(kategoria_xml: str, settings: dict, attrs: dict | None = None) -> dict:
    """Profil typu towaru - jedyne miejsce, ktore decyduje 'laptop, pecet czy nowy'.

    Kompletnosc profili sprawdza sprawdz_profile() zanim ruszy generowanie,
    wiec tutaj brak wpisu byloby bledem konfiguracji, nie stanem do obsluzenia.

    Profil lezy na przecieciu dwoch osi: typ towaru mowi CO wystawiamy, a kraj
    dokleja jezyk. Dlatego na wspolny blok nakladamy 'profile_kraju' z pliku
    rynku - tam siedzi okres gwarancji slowami, rodzaj produktu ze slownika
    eBaya i zdanie o klawiaturze. Dzieki temu nowy typ towaru dodaje sie raz,
    a nie raz na kazdy kraj.
    """
    typ = typ_produktu(kategoria_xml, settings, attrs)
    bazowy = settings["profile_produktu"][typ]
    nakladka = (settings.get("profile_kraju") or {}).get(typ)
    if not nakladka:
        return bazowy
    scalony = {**bazowy, **nakladka}
    # 'formfaktor' scalamy PO KLUCZACH, bo kraj podaje w nim tylko 'mapa' -
    # przetlumaczone nazwy obudow. Plytkie nadpisanie kasowalo 'z_atrybutu',
    # czyli nazwe pola feedu, z ktorego obudowa sie bierze. Bez niej straznik
    # 'pomijaj_obudowy' nie mial czego sprawdzac i All-in-One wchodzilo do
    # kategorii pecetow. Wyszlo na Francji, bo jej blok powstal z importu
    # arkusza; Wlochy i Hiszpania mialy pliki pisane recznie, z kompletem pol.
    #
    # NIE robimy z tego ogolnej reguly dla calego profilu. 'nadpisz_tlumaczenia'
    # MUSI byc podmieniane w calosci: scalanie po kluczach wpuscilo by niemieckie
    # zdania o kondycji na kazdy inny rynek.
    if isinstance(bazowy.get("formfaktor"), dict) and isinstance(nakladka.get("formfaktor"), dict):
        scalony["formfaktor"] = {**bazowy["formfaktor"], **nakladka["formfaktor"]}
    return scalony
def typ_z_feedu(kategoria_xml: str, settings: dict, attrs_surowe: dict) -> str:
    """Typ towaru dla oferty prosto z feedu, jeszcze przed zbierz_produkty().

    Najpierw aliasy, dopiero potem wariant - feed nazywa pole kondycji peceta
    'Kondycja', a regula wariantu patrzy na kanoniczne 'Kondycja sprzetu'.
    Bez tego kroku nowy komputer do gier wygladalby jak zwykly poleasingowy.
    """
    bazowy = profil_produktu(kategoria_xml, settings)
    return typ_produktu(kategoria_xml, settings, zastosuj_aliasy(attrs_surowe, bazowy))
def podstaw_dane_profilu(attrs: dict[str, str], profil: dict) -> dict[str, str]:
    """Uzupelnia pola, ktorych feed nie podaje dla danego typu towaru.

    Zestawy skladane maja w feedzie Producent="Niezdefiniowany" i bezuzyteczne
    'Model' (raz pusty, raz nazwa obudowy). Podstawiamy je RAZ, tutaj, zeby tytul,
    GPSR i aspekty widzialy juz spojne dane.
    """
    out = dict(attrs)
    zastepczy = profil.get("producent_zastepczy", {})
    if zastepczy.get("nazwa"):
        puste = {norm(w) for w in zastepczy.get("gdy", [])} | {""}
        if norm(out.get("Producent", "")) in puste:
            out["Producent"] = zastepczy["nazwa"]
    if profil.get("model_staly"):
        out["Model"] = profil["model_staly"]
    return out
def producent_z_modelu(attrs: dict, nazwa_oferty: str, settings: dict) -> str:
    """Prawdziwy producent wyczytany z modelu, gdy pole 'Producent' jest niewiarygodne.

    Feed Allegro ma tam wartosc wybrana z listy sprzedawcy i czesto nietrafiona:
    11 ofert Panasonic ToughBook / ToughPad ma wpisane 'CLEVO' albo 'Chiny/reszta'.
    GPSR musi wskazywac faktycznego producenta towaru, wiec gdy zadeklarowana marka
    jest na liscie niepewnych, a model albo nazwa oferty jednoznacznie mowia co innego,
    wygrywa to drugie. Marka spoza listy 'niepewne' nigdy nie jest nadpisywana.
    """
    cfg = settings.get("producent_z_modelu", {})
    niepewne = {norm(w) for w in cfg.get("niepewne", [])}
    if norm(attrs.get("Producent", "")) not in niepewne:
        return ""
    gdzie = f"{norm(attrs.get('Model', ''))} {norm(nazwa_oferty)}"
    for wzorzec, marka in cfg.get("wzorce", {}).items():
        if not wzorzec.startswith("_") and norm(wzorzec) in gdzie:
            return marka
    return ""
def kategoria_produktu(producent: str, profil: dict, settings: dict) -> str:
    """Kategoria eBay z profilu. Apple ma wlasna tylko tam, gdzie profil ja wskazuje
    (laptopy) - Apple desktop odpada wczesniej przez 'pomijaj_producentow'."""
    if norm(producent) == "apple" and profil.get("kategoria_ebay_apple"):
        return settings["kategorie"][profil["kategoria_ebay_apple"]]
    return settings["kategorie"][profil["kategoria_ebay"]]
def sufiks_tytulu(system: str, aspects: dict) -> str:
    """Sufiks MUSI wynikac z pola systemu. Nieznana wartosc = brak sufiksu."""
    return wpis_bez_wzgledu_na_wielkosc(aspects["sufiks_tytulu"], system)
def condition_class(value: str) -> str:
    match = re.search(r"\[klasa\s*([a-c][+\-]?)\]", norm(value))
    return match.group(1).upper() if match else ""
def blokada_nowego_towaru(attrs: dict, settings: dict, profil: dict | None = None) -> str:
    """Nowy towar nie moze przejsc sciezka dla poleasingowego.

    Profil oznaczony 'towar_nowy: true' ma wlasny szablon i wlasne ConditionID,
    wiec jego ta bramka nie dotyczy. Zostaje jako siatka bezpieczenstwa dla
    typow, ktore takiego profilu jeszcze nie maja (np. nowy laptop).

    Bez tej bramki nowy komputer do gier wyszedlby z ConditionID 3000
    ("Gebraucht", bo 'Nowy' nie pasuje do wzorca [Klasa X]) i z opisem
    mowiacym o Leasingrucklauf oraz kasowaniu danych po poprzednim wlascicielu.
    Oba twierdzenia sa nieprawdziwe, wiec lepiej nie wystawic wcale.
    """
    if (profil or {}).get("towar_nowy"):
        return ""
    cfg = settings.get("towar_nowy", {})
    if not cfg.get("blokuj"):
        return ""
    nowe = {norm(w) for w in cfg.get("wartosci", [])}
    for pole in ("Kondycja sprzętu", "Stan obudowy"):
        if norm(attrs.get(pole, "")) in nowe:
            return ("nowy towar: pipeline jest pod sprzet poleasingowy "
                    f"(pole '{pole}' = '{attrs.get(pole)}') - ConditionID wyszedlby "
                    "jako 'Gebraucht', a opis mowilby o Leasingrucklauf. "
                    "Potrzebny osobny profil produktu.")
    return ""
def gpsr_block(producent: str, manufacturers: dict) -> tuple[dict[str, str], str]:
    key = norm(producent)
    key = manufacturers["aliasy"].get(key, key)
    entry = manufacturers["producenci"].get(key)
    if not entry:
        return {}, f"gpsr: brak wpisu dla '{producent}'"
    if not entry.get("responsible_person"):
        return {}, f"gpsr: brak osoby odpowiedzialnej w UE dla '{producent}'"
    m, r = entry["manufacturer"], entry["responsible_person"]
    return {
        "Manufacturer Name": m["name"],
        "Manufacturer AddressLine1": m["address1"],
        "Manufacturer AddressLine2": m.get("address2", ""),
        "Manufacturer City": m["city"],
        "Manufacturer Country": m["country"],
        "Manufacturer PostalCode": m["postal"],
        "Manufacturer StateOrProvince": m.get("state", ""),
        "Manufacturer Phone": m.get("phone", ""),
        "Manufacturer Email": m["email"],
        "Manufacturer ContactURL": m.get("url", ""),
        "Responsible Person 1": r["name"],
        "Responsible Person 1 Type": r["type"],
        "Responsible Person 1 AddressLine1": r["address1"],
        "Responsible Person 1 AddressLine2": r.get("address2", ""),
        "Responsible Person 1 City": r["city"],
        "Responsible Person 1 Country": r["country"],
        "Responsible Person 1 PostalCode": r["postal"],
        "Responsible Person 1 StateOrProvince": r.get("state", ""),
        "Responsible Person 1 Phone": r.get("phone", ""),
        "Responsible Person 1 Email": r["email"],
        "Responsible Person 1 ContactURL": r.get("url", ""),
    }, ""
def vocab_match(aspect: str, value: str, slownik: dict, review: Review,
                prefix: str = "", strict: bool = True) -> str:
    """Dopasowuje wartosc do slownika eBaya.
    strict=True  -> brak dopasowania daje puste pole (pola z zamknieta lista).
    strict=False -> brak dopasowania przepuszcza wartosc surowa (modele, pojemnosci),
                    bo eBay przyjmuje tam tekst dowolny.
    """
    allowed = slownik["aspekty"].get(aspect)
    if not allowed or not value:
        return value
    if value in allowed:
        return value
    by_norm = {norm(a): a for a in allowed}
    if norm(value) in by_norm:
        return by_norm[norm(value)]
    target = norm(f"{prefix} {value}".strip())
    best = ""
    for candidate in allowed:
        nc = norm(candidate)
        if (target == nc or target.startswith(nc + " ")) and len(nc) > len(norm(best)):
            best = candidate
    if best:
        return best
    bez_spacji = re.sub(r"(\d)\s+(GB|TB|MB)\b", r"\1\2", value)   # "240 GB" vs "240GB"
    if bez_spacji != value and bez_spacji in allowed:
        return bez_spacji
    review.add("aspekt", f"C:{aspect}", value)
    return value if not strict else ""
def podziel_zrodlo_zlacz(value: str) -> list[str]:
    """Fragmenty dokladnie tak, jak zapisal je sprzedawca.

    Dzielimy WYLACZNIE po przecinku i sredniku - to jedyne separatory, ktore
    w feedzie faktycznie oddzielaja porty. Zadnego domyslania sie reszty.
    """
    v = normalize_space(value or "").replace("×", "x")
    v = re.sub(r"(\d),(\d)", r"\1.\2", v)          # '3,5 mm' nie moze sie rozpasc
    # Drugi zapis stosowany w feedzie: "HDMI - 1 szt. RJ-45 (LAN) - 1 szt."
    # To tez separator sprzedawcy, tylko inny niz przecinek.
    if re.search(r"szt\.?", v, re.I):
        kawalki = []
        for chunk in re.split(r"szt\.?", v, flags=re.I):
            m = re.match(r"^\s*(.*?)\s*-\s*(\d+)\s*$", chunk)
            if m and m.group(1).strip():
                kawalki.append(f"{m.group(2)}x {m.group(1).strip(' ,;.')}")
        if kawalki:
            return kawalki
    return [f.strip(" ,;.") for f in re.split(r"[,;]", v) if f.strip(" ,;.")]
def kafelek_portu(fragment: str, aspects: dict, review: Review) -> str:
    """Jeden fragment zrodla -> jeden kafelek. Pusty string = nie da sie pokazac."""
    ile, etykieta = "", fragment
    m = re.match(r"^(\d+)\s*x\s*(.+)$", fragment, re.I)          # "2x USB 3.0"
    if m:
        ile, etykieta = m.group(1), m.group(2).strip()
    else:
        m = re.match(r"^(.+?)\s*x\s*(\d+)$", fragment, re.I)      # "LAN x 1"
        if m:
            ile, etykieta = m.group(2), m.group(1).strip()
    # "inne" i podobne nic nie wnosza - pomijamy je swiadomie, nie pokazujemy surowo.
    if norm(etykieta) in {norm(w) for w in aspects["porty_reguly"].get("pomijaj", [])}:
        return ""
    niemiecka = port_label(etykieta, aspects, review)
    if not niemiecka:
        # Brak reguly: pokazujemy tak, jak podal sprzedawca - ale tylko gdy to
        # bezpieczne. Polskie slowo w niemieckiej ofercie blokuje caly produkt.
        czysta = etykieta.strip(" -")
        if not czysta or has_polish_leak(czysta) or len(czysta) > 40:
            return ""
        niemiecka = czysta
    return f"{ile}x {niemiecka}" if ile else niemiecka
def kafelki_portow(value: str, aspects: dict, review: Review) -> list[str]:
    """Lista kafelkow 1:1 ze zrodlem - bez laczenia roznych portow w jeden wpis.

    Wczesniej '8x USB 3.1 Typ A' i '2x USB 3.1 Typ-C' scalaly sie w '10x USB 3.1',
    czyli kupujacy tracil informacje o Type-C, a porty bez reguly (PS/2, DVI,
    Serial) znikaly z opisu zupelnie. Teraz kazdy wpis ze zrodla ma swoj kafelek.
    """
    out: list[str] = []
    for fragment in podziel_zrodlo_zlacz(value):
        # Jedyny wyjatek od 1:1: sprzedawca upchnal kilka portow w jeden wpis,
        # bo zapomnial przecinka ("4 x USB 3.0 2X USB 2.0"). Poznajemy to po
        # drugiej grupie "Nx" i dopiero wtedy wolno taki wpis rozbic.
        if len(re.findall(r"\d+\s*x\s", fragment, re.I)) > 1:
            rozbite = [kafelek_portu(f"{liczba}x {etykieta}", aspects, review)
                       for liczba, etykieta in _rozbij_fragment(fragment)]
            rozbite = [k for k in rozbite if k]
            if rozbite:
                out += rozbite
                continue
        kafelek = kafelek_portu(fragment, aspects, review)
        if kafelek:
            out.append(kafelek)
    return scal_identyczne_kafelki(out)
def scal_identyczne_kafelki(kafelki: list[str]) -> list[str]:
    """Sumuje kafelki o IDENTYCZNEJ etykiecie: '2x USB 3.1' + '2x USB 3.1' -> '4x USB 3.1'.

    Zasada 1:1 ze zrodlem chroni przed sklejeniem roznych portow ('USB 3.1 Typ A'
    z 'USB 3.1 Typ-C'). Ale gdy dwa wpisy z feedu daja ten sam napis koncowy,
    nie ma juz czego rozrozniac - kupujacy widzi dwa razy to samo i nie wie,
    czy to blad, czy dwie grupy zlacz. Kolejnosc pierwszego wystapienia zostaje.
    """
    suma: dict[str, int] = {}
    bez_liczby: list[str] = []
    for kafelek in kafelki:
        m = re.match(r"^(\d+)x\s+(.+)$", kafelek)
        if m:
            suma[m.group(2)] = suma.get(m.group(2), 0) + int(m.group(1))
        elif kafelek not in bez_liczby:
            bez_liczby.append(kafelek)
    out, widziane = [], set()
    for kafelek in kafelki:
        m = re.match(r"^(\d+)x\s+(.+)$", kafelek)
        etykieta = m.group(2) if m else kafelek
        if etykieta in widziane:
            continue
        widziane.add(etykieta)
        out.append(f"{suma[etykieta]}x {etykieta}" if m else kafelek)
    return out
def spec_row(label: str, value: str) -> str:
    return f"<tr><th>{e(label)}</th><td>{e(value)}</td></tr>" if value else ""
def garantie_de(profil: dict) -> str:
    """Okres gwarancji z PROFILU, nigdy z feedu.

    Zasada jest jedna dla calego asortymentu: oferta glowna ma 12 miesiecy,
    blizniak gwarancyjny 24 - niezaleznie od tego, co sklep wpisal w polu
    'Gwarancja' i jaki to sprzet. Feed potrafi podac 24 miesiace przy nowym
    zestawie, ale wtedy blizniak nie mialby czym sie roznic od oryginalu.
    """
    return profil.get("gwarancja", "")
def formfaktor_de(attrs: dict, profil: dict) -> str:
    """Bauform peceta wg profilu. Laptop ma tu pusty blok i dostaje pusty string."""
    cfg = profil.get("formfaktor", {})
    if not cfg.get("z_atrybutu"):
        return ""
    return cfg.get("mapa", {}).get(attrs.get(cfg["z_atrybutu"], ""), cfg.get("_domyslnie", ""))
def render_description(szablony, attrs, images, translations, aspects, settings, review,
                       kategoria_xml: str = "", pamiec: dict | None = None):
    typ = typ_produktu(kategoria_xml, settings, attrs)
    profil = profil_produktu(kategoria_xml, settings, attrs)
    format_przekatnej = settings.get("format_przekatnej", "{n} Zoll")
    etykieta = settings["etykiety_opisu"]
    opis_cpu = (settings.get("opis_generacji_cpu", "{n}. Generation"),
                settings.get("opis_cache_cpu", "{n} MB Cache"))
    slowa = settings["slowa"]
    template = szablony[typ]
    wymagane_pola = profil["wymagane_tlumaczenia"]
    nadpisania = profil.get("nadpisz_tlumaczenia", {})
    de: dict[str, str] = {}
    for field in REQUIRED_TRANSLATIONS:
        raw = attrs.get(field, "")
        if not raw:
            if field in wymagane_pola:
                return "", f"opis: brak pola {field}"
            de[field] = ""
            continue
        value = translate_value(field, raw, translations, review, nadpisania)
        if value is None:
            if field in wymagane_pola:
                return "", f"opis: brak tlumaczenia {field}"
            value = ""
        de[field] = value
    extra = attrs.get("Informacje dodatkowe", "")
    extra_de = (translate_value("Informacje dodatkowe", extra, translations, review, nadpisania)
                if extra else "")
    if extra_de is None:
        extra_de = ""
    ports = parse_ports_raw(attrs.get("Złącza zewnętrzne", ""))
    manufacturer = brand_name(attrs.get("Producent", ""))
    model = attrs.get("Model", "")
    jedn = settings.get("jednostki_pojemnosci")
    # 'pamiec' podaje oferta wariantowa: w jej opisie maja stac wszystkie opcje do
    # wyboru ("8 / 16 / 32 GB"), a nie konfiguracja jednej sztuki - inaczej opis
    # twierdzilby cos, co jest prawda tylko dla jednego wariantu.
    ram = (pamiec or {}).get("ram") or clean_capacity(attrs.get("Ilość pamięci RAM", ""), jedn)
    disk = (pamiec or {}).get("disk") or clean_capacity(attrs.get("Dysk", ""), jedn)
    finish = translations["screen_finish"].get(attrs.get("Powłoka matrycy", ""), "")
    gpu_type = translations["gpu_type"].get(attrs.get("Rodzaj karty graficznej", ""), "")
    operating_system = wpis_bez_wzgledu_na_wielkosc(
        aspects["betriebssystem"], attrs.get("Zainstalowany system", ""),
        attrs.get("Zainstalowany system", ""))
    specs = [
        (etykieta["producent"], manufacturer),
        (etykieta["model"], model),
        (etykieta["procesor"], procesor_opis(zrodlo_procesora(attrs), *opis_cpu)),
        (etykieta["rdzenie"], (attrs.get("Ilość rdzeni", "")
                               if attrs.get("Ilość rdzeni", "").isdigit() else "")),
        (etykieta["taktowanie"], taktowanie_opis(attrs.get("Taktowanie", ""))),
        (etykieta["ram"], normalize_space(f"{ram} {attrs.get('Typ pamięci RAM', '')}")),
        (etykieta["dysk"], normalize_space(f"{disk} {attrs.get('Typ dysku', '')}")),
        (etykieta["ekran"], ", ".join(x for x in [
            screen_size_de(attrs.get("Przekątna ekranu", ""), format_przekatnej),
            attrs.get("Rozdzielczość ekranu", ""), finish] if x)),
        (etykieta["grafika"], ", ".join(x for x in [
            (gpu_clean(attrs.get("Model karty graficznej", "")) or [""])[0], gpu_type] if x)),
        (etykieta["dotyk"], slowa["brak"] if attrs.get("Ekran dotykowy") == "Nie"
         else slowa["jest"] if attrs.get("Ekran dotykowy") == "Tak" else ""),
        (etykieta["naped"], translations["drive"].get(attrs.get("Napęd", ""), "")),
        (etykieta["system"], operating_system),
        # Stala z profilu, nie z feedu: naklejki niemieckie idą na kazda klawiature,
        # wiec oryginalny uklad (QWERTY US, Nordic) nie jest tym, co dostaje kupujacy.
        # eBay nie ma aspektu klawiatury w tych kategoriach, wiec nic nie tracimy.
        (etykieta["klawiatura"], profil.get("tastatur_layout", "")),
        (etykieta["kamera"], translations["yes_no"].get(attrs.get("Kamera", ""), "")),
        (etykieta["bateria"], de["Bateria"]),
        (etykieta["zestaw"], de["W zestawie"]),
    ]
    system_raw = attrs.get("Zainstalowany system", "")
    # Blok FAQ o aktywacji Windowsa - tresc siedzi w pliku kraju, bo trafia
    # wprost do opisu i musi byc w jezyku kupujacego.
    faq_system = (settings.get("faq_windows", "")
                  if system_raw.lower().startswith("windows") else "")
    values = {
        # Rzeczownik widoczny w opisie. NIE bierzemy go z typ_produktu, bo ta
        # sama wartosc jest kluczem profilu ('Notebook', 'Desktop-PC') i wybiera
        # szablon - przetlumaczenie jej zerwaloby wybor profilu na wszystkich
        # rynkach naraz. Rynek dokleda wiec slowo osobno, w profile_kraju:
        # po hiszpansku 'un Notebook' brzmi jak obcy wtret, ma byc 'un portatil'.
        "typ": profil.get("rzeczownik") or typ,
        "processor": procesor_opis(zrodlo_procesora(attrs), *opis_cpu),
        "ram": ram, "ram_type": attrs.get("Typ pamięci RAM", ""),
        "disk": disk, "disk_type": attrs.get("Typ dysku", ""),
        "screen_size": screen_size_de(attrs.get("Przekątna ekranu", ""), format_przekatnej),
        "screen_finish": finish,
        "resolution": attrs.get("Rozdzielczość ekranu", ""),
        "operating_system": operating_system,
        "manufacturer": manufacturer, "model": model,
        "condition_summary": de["Kondycja sprzętu"],
        "case_condition": de["Stan obudowy"],
        "screen_condition": de["Stan ekranu"],
        "battery": de["Bateria"],
        "included": de["W zestawie"],
        "formfaktor": formfaktor_de(attrs, profil),
        "gpu": ", ".join(x for x in [
            (gpu_clean(attrs.get("Model karty graficznej", "")) or [""])[0], gpu_type] if x),
        "garantie": garantie_de(profil),
        "company_since": settings["company_since"],
    }
    sekcja_business = settings.get(profil.get("sekcja_opisu", ""), "")
    raw = {
        "sekcja_business": sekcja_business,
        "lead": tekst_wiodacy(attrs, settings,
                              profil.get("zdania_wiodace", "zdania_wiodace")),
        "spec_rows": "".join(spec_row(l, v) for l, v in specs),
        "port_items": "".join(
            f"<li>{e(kafelek)}</li>"
            for kafelek in kafelki_portow(attrs.get("Złącza zewnętrzne", ""), aspects, review)),
        "faq_system": faq_system,
        "hinweis_row": (f"<tr><th>{e(etykieta['uwaga'])}</th><td>{e(extra_de)}</td></tr>"
                        if extra_de else ""),
        "main_image_block": (
            f'<div class="kpx-media"><img src="{e(images[0])}" '
            f'alt="{e(manufacturer)} {e(model)}"></div>' if images else ""),
    }
    out = template
    for key, value in {**values, **raw}.items():
        out = out.replace("{{" + key + "}}", value if key in raw else e(value))
    out = normalize_space(out)
    leak = has_polish_leak(out, settings.get("wyjatki_polskiego", ()),
                           settings.get("znaki_dozwolone", ()))
    return ("", f"opis: niedotlumaczony ({leak})") if leak else (out, "")
def pojemnosc_tytulu(wartosc: str) -> str:
    """'16 GB' -> '16GB', '256 GB-2 TB' -> '256GB-2TB' - tylko w tytule.

    Decyzja wlasciciela z 22.12.2026: zapis bez spacji na wszystkich rynkach. Kazda
    spacja to znak, a tytul ma ich 80. Aspekty i opis zostaja przy zapisie ze slownika
    eBaya ('16 GB'), bo tam liczy sie zgodnosc z lista dozwolonych wartosci."""
    return re.sub(r"(\d)\s+(GB|TB|MB|Go|To|Mo)\b", r"\1\2", wartosc or "")


def model_bez_powtorzen(marka: str, model: str) -> str:
    """Model bez marki na poczatku i bez polskiego 'r.' przy roku.

    Shoper potrafi wpisac model 'Apple MacBook Pro A1707 2017r.', co dawalo tytul
    'Apple Apple MacBook...' z polskim skrotem w srodku obcojezycznego tytulu."""
    model = re.sub(r"\b((?:19|20)\d{2})\s*r\.?(?=\s|$)", r"\1", model or "")
    if marka and norm(model).startswith(norm(marka) + " "):
        model = model[len(marka):].strip()
    return normalize_space(model)


# Priorytety czlonow tytulu (22.12.2026, decyzja wlasciciela). Gdy tytul nie miesci
# sie w 80 znakach, wypada czlon o NAJNIZSZYM priorytecie, a potem probujemy wlozyc
# z powrotem to, co sie jeszcze zmiesci. Kolejnosc wyswietlania zostaje stala.
#   - 'Touchscreen' na poczatku, system (Win11 Pro kontra Home) i klasa stanu - nigdy
#     nie wypadaja,
#   - marka, model, procesor, RAM, pojemnosc dysku - przed dopiskiem gwarancji
#     ("dysk priorytetem kosztem GW"),
#   - dopisek gwarancji ('Garantie', '2 Jahre Garantie'),
#   - typ dysku, przekatna, skrot rozdzielczosci, slowa pod wyszukiwarke - na koncu.
# Typ dysku bez pojemnosci nie wchodzi: '16GB SSD' czytaloby sie jak 16 GB dysku.
PRIORYTET_TYTULU = {"marka": 100, "model": 99, "cpu": 90, "ram": 80, "dysk": 70,
                    "gwarancja": 60, "typ_dysku": 50, "przekatna": 40,
                    "rozdzielczosc": 30, "slowa": 20}


def build_title(attrs: dict, settings: dict, aspects: dict,
                profil: dict | None = None, pamiec: dict | None = None) -> str:
    kandydaci = cpu_candidates(zrodlo_procesora(attrs),
                               settings.get("format_generacji_cpu", "{n}. Gen"))
    cpu = kandydaci[0] if kandydaci else ""
    jedn = settings.get("jednostki_pojemnosci")
    marka = brand_name(attrs.get("Producent", ""))
    # Klasa stanu: Warianty GW24 jej nie dostaja (profil bez 'klasa_w_tytule'), wiec
    # ich tytul rozni sie od oryginalu nawet wtedy, gdy dopisek gwarancji wypadnie.
    klasa = ""
    if (profil or {}).get("klasa_w_tytule"):
        stopien = condition_class(attrs.get("Kondycja sprzętu", ""))
        if stopien:
            klasa = settings.get("format_klasy_tytulu", "{k}").format(k=stopien)
    # (klucz, tekst). Oferta wariantowa podaje zakres ("8-32GB RAM", "256GB-2TB")
    # zamiast jednej konfiguracji - patrz 'pamiec' w render_description().
    czlony = [
        ("glowa", normalize_space(settings.get("slowo_dotyku_tytulu", ""))
         if normalize_space(attrs.get("Ekran dotykowy", "")) == "Tak" else ""),
        ("marka", marka),
        ("model", model_bez_powtorzen(marka, attrs.get("Model", ""))),
        # 'Intel ' przed Pentium/Celeron/Xeon to 6 znakow, ktore przy Chromebookach
        # zabieraly z tytulu RAM ('Pentium Silver N6000' nikt nie pomyli z AMD).
        ("cpu", re.sub(r"^Intel ", "", cpu.replace("Intel Core ", "").replace("AMD ", ""))),
        ("ram", pojemnosc_tytulu((pamiec or {}).get("ram_tytul")
                                 or clean_capacity(attrs.get("Ilość pamięci RAM", ""), jedn))),
        ("dysk", pojemnosc_tytulu((pamiec or {}).get("dysk_tytul")
                                  or clean_capacity(attrs.get("Dysk", ""), jedn))),
        ("typ_dysku", attrs.get("Typ dysku", "")),
        ("przekatna", screen_size_de(attrs.get("Przekątna ekranu", ""),
                                     settings.get("format_przekatnej", "{n} Zoll"))),
        ("rozdzielczosc", wpis_bez_wzgledu_na_wielkosc(
            settings.get("skroty_rozdzielczosci") or {},
            normalize_space(attrs.get("Rozdzielczość ekranu", "")))),
        *(("slowa", s) for s in ((profil or {}).get("slowa_tytulu") or [])),
        ("system", sufiks_tytulu(attrs.get("Zainstalowany system", ""), aspects)),
        ("gwarancja", normalize_space((profil or {}).get("dopisek_tytulu", ""))),
        ("klasa", klasa),
    ]
    czlony = [(k, normalize_space(t)) for k, t in czlony if normalize_space(t)]

    def sklej(indeksy):
        return " ".join(czlony[i][1] for i in sorted(indeksy))

    def dozwolony(indeksy, i):
        # typ dysku tylko razem z pojemnoscia dysku
        if czlony[i][0] == "typ_dysku":
            return any(czlony[j][0] == "dysk" for j in indeksy)
        return True

    wszystkie = set(range(len(czlony)))
    ruchome = sorted((i for i in wszystkie if czlony[i][0] in PRIORYTET_TYTULU),
                     key=lambda i: (PRIORYTET_TYTULU[czlony[i][0]], -i))
    wybrane = set(wszystkie)
    for i in ruchome:
        if len(sklej(wybrane)) <= 80:
            break
        wybrane.discard(i)
    for i in list(wybrane):
        if not dozwolony(wybrane, i):
            wybrane.discard(i)
    # Dopelnienie: co wypadlo, a jeszcze sie miesci - od najwazniejszego.
    for i in reversed(ruchome):
        if i in wybrane:
            continue
        proba = wybrane | {i}
        if len(sklej(proba)) <= 80 and dozwolony(proba, i):
            wybrane = proba
    tytul = sklej(wybrane)
    # Ostatnia deska: sama glowa i ogon nie mieszcza sie (nie zdarzylo sie dotad).
    return tytul if len(tytul) <= 80 else tytul[:80].rstrip()
def build_row(offer, attrs, cfg, headers, review, pamiec: dict | None = None):
    settings, translations = cfg["settings"], cfg["translations"]
    aspects, manufacturers = cfg["aspects"], cfg["manufacturers"]
    kol, asp = nazwy_kolumn(cfg)
    slowa = cfg["kraj"]["slowa"]
    kategoria_xml = text(offer.find("./cat"))
    profil = profil_produktu(kategoria_xml, settings, attrs)
    if blad := blokada_nowego_towaru(attrs, settings, profil):
        review.add("nowy towar", attrs.get("SKU", ""), blad)
        return None, blad
    gpsr, gpsr_error = gpsr_block(attrs.get("Producent", ""), manufacturers)
    if gpsr_error:
        review.add("gpsr", attrs.get("Producent", ""), gpsr_error)
        return None, gpsr_error
    images: list[str] = []
    for node in offer.findall("./imgs/*"):
        url = (node.get("url") or "").strip()
        if url and url not in images:
            images.append(url)
    images = images[: int(settings["max_images"])]
    description, desc_error = render_description(
        cfg["szablony"], attrs, images, translations, aspects, settings, review,
        kategoria_xml, pamiec)
    if desc_error:
        return None, desc_error
    ports = parse_ports_raw(attrs.get("Złącza zewnętrzne", ""))
    jedn = settings.get("jednostki_pojemnosci")
    disk = clean_capacity(attrs.get("Dysk", ""), jedn)
    ram = clean_capacity(attrs.get("Ilość pamięci RAM", ""), jedn)
    model = attrs.get("Model", "")
    grade = condition_class(attrs.get("Kondycja sprzętu", ""))
    cond_map = aspects["condition_id"][aspects["condition_id"]["_tryb"]]
    kategoria = kategoria_produktu(attrs.get("Producent", ""), profil, settings)
    slownik = cfg["vocab"]["kategorie"][kategoria]
    vocab = slownik
    cpu_aspect = ""
    dozwolone_cpu = {norm(x): x for x in vocab["aspekty"][asp("procesor")]}
    for option in cpu_candidates(zrodlo_procesora(attrs),
                                 settings.get("format_generacji_cpu", "{n}. Gen")):
        if norm(option) in dozwolone_cpu:
            cpu_aspect = dozwolone_cpu[norm(option)]
            break
    if not cpu_aspect:
        review.add("aspekt", kol("procesor"), zrodlo_procesora(attrs) or "(brak danych)")
    gpu_raw = attrs.get("Model karty graficznej", "")
    gpu_aspect = aspects["grafikprozessor_alias"].get(norm(gpu_raw), "")
    if not gpu_aspect:
        dozwolone_gpu = {norm(x): x for x in vocab["aspekty"][asp("gpu")]}
        for option in gpu_clean(gpu_raw):
            if norm(option) in dozwolone_gpu:
                gpu_aspect = dozwolone_gpu[norm(option)]
                break
    if gpu_raw and not gpu_aspect:
        review.add("aspekt", kol("gpu"), gpu_raw)
    quantity = int(float(offer.get("stock", "0") or 0))
    cap = int(settings.get("max_quantity", 0) or 0)
    if cap:
        quantity = min(quantity, cap)
    price_eur = cena_eur(offer, cfg, profil)
    # Produktart / Formfaktor / Ladegerät - wszystkie trzy z profilu.
    # Kategoria Apple nie ma aspektu Produktart, stad sprawdzenie w slowniku.
    produktart = (profil.get("produktart", "")
                  if asp("rodzaj_produktu") in slownik["aspekty"] else "")
    formfaktor = formfaktor_de(attrs, profil)
    ladegeraet_cfg = profil.get("ladegeraet", {})
    if ladegeraet_cfg.get("tryb") == "lista":
        # Dla peceta liczy sie TRESC pola "W zestawie", nie samo jego istnienie -
        # najczestsza wartosc w feedzie to "Brak okablowania".
        ladegerat = (slowa["tak"] if attrs.get("W zestawie", "") in ladegeraet_cfg.get("tak", [])
                     else slowa["nie"])
    else:
        # Zachowanie historyczne laptopow: niepuste pole znaczy Ja.
        ladegerat = slowa["tak"] if attrs.get("W zestawie") else ""
    values_condition = profil.get("condition_id") or cond_map.get(grade, cond_map["_brak"])
    values: dict[str, str] = {
        headers[0]: "Add",
        "CustomLabel": attrs.get("SKU", ""),
        "*Category": kategoria,
        "*Title": build_title(attrs, settings, aspects, profil, pamiec),
        # Nowy towar ma ConditionID wprost z profilu - klasa [Klasa X] dotyczy
        # wylacznie sprzetu poleasingowego i dla nowego zawsze byla by pusta.
        "*ConditionID": values_condition,
        "VAT%": settings["vat_percent"],
        # Zestawy skladane nie maja marki w slowniku eBaya - profil podaje wartosc,
        # ktora ten slownik zna ("Custom, Whitebox").
        kol("marka"): (profil.get("marke_aspekt", {}).get("wartosc")
                     or brand_name(attrs.get("Producent", ""))),
        kol("przekatna"): vocab_match(
            asp("przekatna"),
            screen_size_de(attrs.get("Przekątna ekranu", ""),
                           settings.get("format_przekatnej", "{n} Zoll")),
            vocab, review, ""),
        kol("procesor"): cpu_aspect,
        kol("typ_dysku"): aspects["festplattentyp"].get(attrs.get("Typ dysku", ""), ""),
        kol("rodzaj_produktu"): produktart,
        kol("formfaktor"): formfaktor,
        kol("pojemnosc_dysku"): vocab_match(asp("pojemnosc_dysku"), disk, vocab, review, "", strict=False),
        kol("cechy"): features_aspect(
            attrs, ports, aspects,
            # Uklad klawiatury nie idzie juz do opisu, ale nadal wynika z niego
            # podswietlenie - dlatego zgloszenia trafiaja tu do prawdziwego review.
            keyboard_parts(attrs.get("Klawiatura (ISO lub ANSI)", ""), aspects, review)[1],
            profil=profil, review=review),
        kol("pojemnosc_ssd"): (vocab_match(asp("pojemnosc_ssd"), disk, vocab, review, "", strict=False) if attrs.get("Typ dysku") == "SSD" else ""),
        kol("gpu"): gpu_aspect,
        kol("rok"): vocab_match(asp("rok"), year_aspect(model, aspects), vocab, review),
        kol("kolor"): vocab_match(asp("kolor"), colour_aspect(model, aspects), vocab, review),
        kol("taktowanie"): vocab_match(asp("taktowanie"), base_clock(attrs.get("Taktowanie", "")), vocab, review, ""),
        kol("rozdzielczosc"): vocab_match(asp("rozdzielczosc"), attrs.get("Rozdzielczość ekranu", ""), vocab, review, "", strict=False),
        kol("numer_producenta"): slowa["nie_dotyczy"],
        # eBay wymaga identyfikatora produktu przy niektorych stanach towaru.
        # Zestawy skladane u nas nie maja EAN-u fabrycznego i wymyslic go nie
        # wolno - jedyna prawdziwa odpowiedz to "nie dotyczy". Sprawdzone na
        # VerifyAdd: kolumna nazywa sie 'Product:EAN', nie 'C:EAN', a wartosc
        # musi byc w jezyku rynku ('Does not apply' zostalo odrzucone).
        "Product:EAN": (slowa["nie_dotyczy"]
                        if str(values_condition) in settings.get("ean_dla_stanow", []) else ""),
        kol("model"): vocab_match(asp("model"), nazwa_modelu(attrs), vocab, review, "", strict=False),
        kol("system"): vocab_match(
            asp("system"),
            wpis_bez_wzgledu_na_wielkosc(
                aspects["betriebssystem"], attrs.get("Zainstalowany system", "")),
            slownik, review),
        kol("liczba_sztuk"): slowa["jedna_sztuka"],
        kol("jednostka_miary"): slowa["jednostka"],
        kol("ladowarka"): ladegerat,
        kol("ram"): vocab_match(asp("ram"), ram, vocab, review, "", strict=False),
        kol("typ_gpu"): aspects["grafikprozessortyp"].get(
            attrs.get("Rodzaj karty graficznej", ""), ""),
        kol("zlacza"): connectivity_aspect(ports, aspects, review),
        # Pole eBaya dotyczy gwarancji PRODUCENTA. Nasza jest gwarancja sprzedawcy,
        # wiec zostaje puste, chyba ze profil jawnie co innego wskaze.
        kol("gwarancja_producenta"): vocab_match(
            asp("gwarancja_producenta"),
            profil.get("herstellergarantie", aspects["herstellergarantie"]["wartosc"]),
            vocab, review),
        kol("seria"): vocab_match(asp("seria"), series_aspect(model, aspects), vocab, review),
        kol("przeznaczenie"): "|".join(aspects["passend_fuer"]["wartosci"]),
        "PicURL": "|".join(images),
        "GalleryType": settings["gallery_type"],
        "*Description": description,
        "*Format": settings["format"],
        "*Duration": settings["duration"],
        "*StartPrice": f"{price_eur:.2f}",
        "*Quantity": str(quantity),
        "*Location": settings["location"],
        "ShippingProfileName": settings["shipping_profile_name"],
        "ReturnProfileName": settings["return_profile_name"],
        "PaymentProfileName": settings["payment_profile_name"],
        "Product Safety Pictograms": settings["product_safety_pictograms"],
        **gpsr,
    }
    # Wartosc spoza listy eBaya nie wywala pliku - eBay ja przyjmie, tylko nie
    # podepnie pod filtr wyszukiwania. Efekt: oferta jest, ale kupujacy jej nie
    # znajdzie po parametrze. Tak wlasnie niemieckie "Eingebautes Mikrofon"
    # przeszlo na wloski rynek i widac je bylo dopiero w gotowej ofercie.
    for klucz, kolumna in cfg["kraj"]["kolumny"].items():
        dozwolone = slownik["aspekty"].get(asp(klucz))
        if not dozwolone:
            continue                        # aspekt bez zamknietej listy
        znane = {norm(x) for x in dozwolone}
        for wartosc in (values.get(kolumna) or "").split("|"):
            if wartosc.strip() and norm(wartosc) not in znane:
                review.add("poza slownikiem", kolumna, wartosc.strip())
    for aspect in slownik["_wymagane"]:
        for column in (f"*C:{aspect}", f"C:{aspect}"):
            if column in values and not values[column]:
                # Wpis do review robi generate() na podstawie zwroconego powodu.
                # Dopisywanie go rowniez tutaj dawalo ten sam produkt dwa razy.
                return None, f"aspekt: puste wymagane C:{aspect}"
    return {h: values.get(h, "") for h in headers}, ""
def wskaz_raport(settings: dict, arg_raport: Path | None) -> tuple[Path | None, str]:
    """Raport aktywnych ofert: wskazany plik albo najnowszy CSV z katalogu.
    Plik z eBaya mozna wrzucic pod jego wlasna nazwa - nie trzeba go
    przemianowywac na aktywne.csv. Sortujemy po (mtime, nazwa), bo w GitHub
    Actions checkout ustawia wszystkim ten sam mtime i wtedy decyduje nazwa.
    """
    if arg_raport:
        return arg_raport, f"{arg_raport} (--raport)"
    katalog = ROOT / settings.get("raport_katalog", "input/ebay")
    if katalog.is_dir():
        pliki = sorted(katalog.glob(settings.get("raport_wzorzec", "*.csv")),
                       key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        if pliki:
            gdzie = f"{katalog.name}/{pliki[0].name}"
            if len(pliki) > 1:
                gdzie += f" (najnowszy z {len(pliki)} plikow w katalogu)"
            return pliki[0], gdzie
    stary = ROOT / "input" / "aktywne.csv"
    if stary.is_file():
        return stary, "input/aktywne.csv"
    # Zwracamy katalog, zeby komunikat blokady pokazal, gdzie wrzucic plik.
    return katalog, f"brak pliku - wrzuc eksport z eBaya do {katalog.name}/"
def brakujace_kolumny_raportu(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        naglowek = next(csv.reader(handle), [])
    return [k for k in KOLUMNY_RAPORTU if k not in naglowek]
def data_konca(surowa: str | None) -> datetime | None:
    """'Sep-25-26 03:26:55 PDT' -> datetime. Nieznany format = None, bez wyjatku.

    Strefy nie tlumaczymy: przy ostrzeganiu z wyprzedzeniem kilku dni kilka
    godzin roznicy nie ma znaczenia, a doklejanie pytz byloby zaleznoscia,
    ktora GitHub Actions musialby instalowac.
    """
    czesci = (surowa or "").split()
    if len(czesci) < 2:
        return None
    try:
        return datetime.strptime(f"{czesci[0]} {czesci[1]}", "%b-%d-%y %H:%M:%S")
    except ValueError:
        return None
def wygasajace(aktywne: dict, dni: int) -> dict:
    """Ile aktywnych aukcji konczy sie w najblizszych 'dni' dniach.

    Po co: eBay zaklada oferty na 30 dni, mimo ze plik prosi o GTC. Bez tego
    o wygasnieciu calego katalogu dowiadujemy sie dopiero z pustego raportu.
    """
    teraz = datetime.now()
    granica = teraz + timedelta(days=dni)
    daty = [d["koniec"] for d in aktywne.values() if d.get("koniec")]
    wkrotce = [d for d in daty if d <= granica]
    return {
        "w_ciagu_dni": dni,
        "ile": len(wkrotce),
        "z_ilu_aktywnych": len(aktywne),
        "najblizsza": min(daty).date().isoformat() if daty else None,
        "bez_daty_zakonczenia": len(aktywne) - len(daty),
    }
def wczytaj_raport(path: Path, site: str,
                   wariantowe: dict | None = None) -> tuple[dict[str, dict], list[str]]:
    """Raport aktywnych ofert z eBaya = nasza pamiec o tym, co juz wystawione.
    Zwraca (mapa SKU -> dane, lista SKU zdublowanych).
    Zdublowany SKU jest pomijany - nie zgadujemy, ktora aukcje ruszyc.

    Oferty WARIANTOWE (jedna aukcja, w niej wybor RAM-u i dysku) pomijamy w calosci.
    eBay wypisuje taka oferte jako wiersz oferty i po jednym wierszu na wariant -
    wszystkie z tym samym numerem i z wypelniona kolumna 'Variation details', ktora
    przy zwyklej aukcji jest pusta. Ta sciezka zna tylko uklad "jedna aukcja = jeden
    SKU": wiersze wariantow wzielaby za osobne aukcje i, nie znajdujac ich SKU
    w feedzie, kazala je wyzerowac. Sprawdzone na raporcie z 15.11.2026: dla jednej
    oferty wariantowej powstalo 9 wierszy Revise z iloscia 0. Takie oferty prowadzi
    modul warianty.py. 'wariantowe', jesli podane, dostaje {numer oferty: [SKU
    pominietych wierszy]} - do raportu, zeby pominiecie bylo widac.

    Zwykla aukcja konfiguracji podstawowej moze stac OBOK oferty wariantowej tego
    samego laptopa - tak zdecydowal wlasciciel (16.11.2026). Dlatego wiersze
    wariantowe nie blokuja wystawienia zwyklej aukcji: po prostu ich tu nie ma.
    """
    mapa: dict[str, dict] = {}
    sku_zdublowane: set[str] = set()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for wiersz in csv.DictReader(handle):
            if (wiersz.get("Listing site") or "").strip().upper() != site.upper():
                continue
            if (wiersz.get("Variation details") or "").strip():
                if wariantowe is not None:
                    numer = (wiersz.get("Item number") or "").strip()
                    wariantowe.setdefault(numer, []).append(
                        (wiersz.get("Custom label (SKU)") or "").strip())
                continue
            sku = (wiersz.get("Custom label (SKU)") or "").strip()
            if not sku:
                continue
            if sku in mapa:
                sku_zdublowane.add(sku)
                continue
            mapa[sku] = {
                "item": (wiersz.get("Item number") or "").strip(),
                "tytul": (wiersz.get("Title") or "").strip(),
                "ilosc": int(float(wiersz.get("Available quantity") or 0)),
                "cena": float((wiersz.get("Start price") or "0").replace(",", ".")),
                "waluta": (wiersz.get("Currency") or "EUR").strip(),
                "koniec": data_konca(wiersz.get("End date")),
            }
    for sku in sku_zdublowane:
        mapa.pop(sku, None)
    return mapa, sorted(sku_zdublowane)
def cena_eur(offer, cfg, profil: dict | None = None) -> int:
    """Cena na eBayu wyliczona z tego, ile ma zostac na koncie.

    Odwrotnie niz dawniej. Stara metoda brala cene z feedu, dzielila przez kurs
    i doklejala stala doplate 20 EUR - przez co na tanim sprzecie doplata byla
    za duza, a na drogim nie pokrywala nawet prowizji (przy 1254 EUR brakowalo
    69 EUR). Teraz zaczynamy od wartosci towaru i pytamy, jaka cena da nam ja
    z powrotem po oddaniu VAT-u, oplat eBaya i kosztu wysylki:

        cel  = cena z feedu / (1 + vat_zrodla) / kurs      <- tyle ma zostac
        cena = (cel * mnoznik + wysylka) / (1/(1+vat_wzoru) - oplaty)

    'vat_wzoru' to zalozenie cenowe, a nie stawka na fakturze. Oferta ma jedna
    cene, a VAT zalezy od kraju kupujacego (19% do 27%), wiec przyjmujemy 23% -
    pokrywa to okolo 90% zamowien. Deklaracja dla eBaya zostaje bez zmian,
    w 'vat_percent' kraju.

    Mnoznik wariantu dziala na WARTOSCI NETTO, nie na cenie koncowej: GW24 ma
    zarobic 1,2 raza tyle co oryginal, a o ile przez to podrozeje, wynika juz
    z jego wlasnej stawki ADS.

    'kupon' to rabat, ktory kupujacy odliczy sobie przy kasie i ktory placimy MY.
    Podniesienie ceny o te same 10% NIE wystarcza: rabat schodzi z ceny
    podniesionej, wiec 10% rabatu zjada wiecej niz 10% podwyzki. Prawidlowy
    mnoznik to 1/(1 - kupon), czyli dla 10% rabatu +11,11%. Dzieli sie przez to
    'zostaje_z_euro', bo z kazdego wystawionego euro na konto wplywa tylko
    (1 - kupon) euro - dokladnie tak samo jak przy oplacie procentowej.

    'kupon_max_eur' to gorny limit rabatu ("10%, maksymalnie 50 EUR"). Powyzej
    progu rabat przestaje rosnac, wiec cene wystarczy podniesc o sam limit:
    (P - limit) * zostaje = cel + wysylka, czyli P = cena_bez_kuponu + limit.
    Obie galezie sa tym samym minimum, bo przecinaja sie wlasnie tam, gdzie
    procent rabatu dobija do limitu.
    """
    c = cfg["settings"]["cena"]
    pln = float((offer.get("price") or "0").replace(",", "."))
    cel = pln / (1 + float(c["vat_zrodla"]) / 100) / cfg["rate"]
    cel *= float((profil or {}).get("mnoznik_ceny", 1))
    oplaty = (float((profil or {}).get("prowizja", c["prowizja"]))
              + float((profil or {}).get("ads", c["ads"])))
    zostaje_z_euro = 1 / (1 + float(c["vat_wzoru"]) / 100) - oplaty
    if zostaje_z_euro <= 0:
        raise ValueError(f"oplaty {oplaty:.0%} zjadaja cala cene przy VAT "
                         f"{c['vat_wzoru']}% - cena nie istnieje")
    bez_kuponu = (cel + float(c["wysylka_eur"])) / zostaje_z_euro
    kupon = float(c.get("kupon", 0) or 0)
    if not 0 <= kupon < 1:
        raise ValueError(f"kupon {kupon} poza zakresem - musi byc >= 0 i < 1")
    cena = bez_kuponu
    if kupon:
        cena = bez_kuponu / (1 - kupon)
        limit = float(c.get("kupon_max_eur", 0) or 0)
        if limit:
            cena = min(cena, bez_kuponu + limit)
    # Dopisek kraju zostaje POZA kuponem swiadomie: to kosmetyczna roznica miedzy
    # rynkami, a nie koszt do odzyskania, wiec nie ma go po co podnosic.
    return math.ceil(cena) + int(c.get("dopisek_eur", 0))
def wczytaj_szablony(settings: dict, katalog: Path | None = None) -> dict[str, str]:
    """Jeden szablon opisu na typ towaru, z doklejonym wspolnym CSS.

    CSS siedzi osobno w _style.html, bo jest identyczny dla laptopa i peceta -
    inaczej kazda poprawka stylu wymagalaby dwoch edycji i predzej czy pozniej
    szablony rozjechalyby sie wygladem.

    'katalog' wskazuje jezyk: kazdy kraj ma wlasny komplet opisow. Domyslnie
    templates/, czyli dotychczasowe - niemieckie.
    """
    katalog = katalog or (ROOT / "templates")
    styl = (katalog / "_style.html").read_text(encoding="utf-8")
    out: dict[str, str] = {}
    for typ, profil in settings["profile_produktu"].items():
        if not isinstance(profil, dict) or not profil.get("szablon"):
            continue                        # klucze '_about' i im podobne
        sciezka = katalog / profil["szablon"]
        if sciezka.is_file():               # brak pliku zglasza sprawdz_profile()
            out[typ] = styl + sciezka.read_text(encoding="utf-8")
    return out
def nazwy_kolumn(cfg: dict):
    """(kol, asp) dla rynku: nazwa kolumny w pliku eBaya i nazwa aspektu w slowniku.

    Kolumna to napis z ebay-header.csv razem z gwiazdka wymagalnosci ("*C:Marke"),
    a slownik dozwolonych wartosci indeksuje sie ta sama nazwa bez przedrostka
    ("Marke"). Trzymamy w konfiguracji jedno i wyprowadzamy drugie, zeby nie dalo
    sie ich rozjechac.
    """
    mapa = cfg["kraj"]["kolumny"]

    def kol(klucz: str) -> str:
        return mapa[klucz]

    def asp(klucz: str) -> str:
        return mapa[klucz].lstrip("*").removeprefix("C:")

    return kol, asp
def read_headers(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.reader(handle, delimiter=";"):
            if row and row[0].startswith("*Action("):
                return row
    raise ValueError(f"brak wiersza naglowka w {path}")
def wczytaj_kraj(kod: str) -> dict:
    """Konfiguracja rynku z config/kraje/<kod>.json.

    Druga os konfiguracji obok 'profile_produktu': typ towaru mowi CO wystawiamy,
    kraj mowi GDZIE i w jakim jezyku. Wartosci stad nadpisuja settings.json, wiec
    reszta kodu dalej czyta settings[...] i nie musi wiedziec, ze kraje istnieja.
    """
    sciezka = ROOT / "config" / "kraje" / f"{kod.lower()}.json"
    if not sciezka.is_file():
        dostepne = sorted(p.stem for p in (ROOT / "config" / "kraje").glob("*.json"))
        raise SystemExit(f"nie znam kraju '{kod}' - brak {sciezka.relative_to(ROOT)}. "
                         f"Dostepne: {', '.join(dostepne) or '(zadnego)'}")
    kraj = load_json(sciezka)
    # Testy przypinaja sufiks SKU rynku (np. '{"de": ""}'), zeby zmiana w configu
    # wlasciciela nie wywracala testow pisanych na golych SKU z fixture'ow - tak samo
    # jak EBAY_BEZ_WARIANTOW. W prawdziwym przebiegu zmiennej nie ma.
    if os.environ.get("EBAY_SUFIKSY_TESTOW"):
        przypiete = json.loads(os.environ["EBAY_SUFIKSY_TESTOW"])
        if kod.lower() in przypiete:
            kraj["sufiks_sku"] = przypiete[kod.lower()]
    return kraj
def sprawdz_kraj(kraj: dict, cfg: dict) -> list[str]:
    """Czy kraj ma komplet tego, czego potrzebuje, zanim cokolwiek powstanie.

    Brak tlumaczenia albo literowka w nazwie kolumny nie daje bledu - daje puste
    pole w ofercie, ktorego nikt nie zauwazy, bo eBay plik przyjmie. Dlatego
    sprawdzamy to z gory i przerywamy przebieg z nazwanym powodem.
    """
    braki = []
    for klucz in ("kod", "listing_site", "naglowek_site_id", "vat_percent",
                  "shipping_profile_name", "return_profile_name", "payment_profile_name"):
        if not kraj.get(klucz):
            braki.append(f"config/kraje/{kraj.get('kod', '?').lower()}.json: brak '{klucz}'")
    for nazwa, wzgledna in (kraj.get("pliki") or {}).items():
        if not (ROOT / wzgledna).is_file():
            braki.append(f"kraj {kraj.get('kod')}: brak pliku '{wzgledna}' ({nazwa})")
    katalog = ROOT / kraj.get("katalog_szablonow", "templates")
    if not (katalog / "_style.html").is_file():
        braki.append(f"kraj {kraj.get('kod')}: brak {katalog.name}/_style.html")
    # Nagłówek niesie w sobie rynek: "*Action(SiteID=Germany|...)". Gdyby sie
    # rozjechal z 'listing_site', przebieg porownywalby aukcje jednego rynku
    # z plikiem na drugi - i wyzerowalby wszystko, czego "nie ma w feedzie".
    naglowek = (cfg.get("headers") or [""])[0]
    oczekiwane = f"SiteID={kraj.get('naglowek_site_id')}"
    if naglowek and oczekiwane not in naglowek:
        braki.append(f"kraj {kraj.get('kod')}: naglowek mowi '{naglowek.split('|')[0]}', "
                     f"a kraj deklaruje '{oczekiwane}'")
    return braki
def dopnij_sufiks_sku(feed_bytes: bytes, sufiks: str) -> bytes:
    """Dokleja sufiks rynku do kazdego SKU w feedzie.

    OSTATNI krok budowania feedu - po scaleniu Allegro i po bliznakach GW24.
    Kolejnosc nie jest kosmetyczna: gwarancja-24.csv trzyma GOLE SKU oryginalow,
    wiec gdyby sufiks szedl wczesniej, lista przestalaby trafiac i warianty
    przepadlyby bez slowa. Tak samo jak GW24 robimy to na FEEDZIE, a nie przy
    zapisie CSV - inaczej SKU nie byloby w 'w_feedzie' i pierwsza 'aktualizacja'
    wyzerowalaby cala oferte rynku.
    """
    if not sufiks:
        return feed_bytes
    root = ET.fromstring(feed_bytes)
    for element in root.findall("./o/attrs/a"):
        if element.get("name") == "SKU":
            element.text = f"{(element.text or '').strip()}{sufiks}"
    return ET.tostring(root, encoding="utf-8")
def zbierz_produkty(root, cfg, review, skipped):
    """Produkty z naszych kategorii, z zapasem, z kompletem pol wymaganych.

    Co jest wymagane i co pomijamy, wynika z profilu typu towaru - kod nie zna
    slowa "Komputery". Tu tez raz na zawsze ujednolicamy nazwy pol z feedu,
    wiec wszystko dalej (build_row, tryb aktualizacji) dostaje juz kanoniczne
    nazwy laptopowe.
    """
    out = []
    settings = cfg["settings"]
    for offer in root.findall("./o"):
        kategoria_xml = text(offer.find("./cat"))
        if kategoria_xml not in settings["xml_categories"]:
            continue
        skipped["w_kategorii"] += 1
        if int(float(offer.get("stock", "0") or 0)) <= 0:
            skipped["stock_zero"] += 1
            continue
        # Aliasy bierzemy z profilu bazowego (kategoria), bo dopiero po nich pole
        # kondycji ma kanoniczna nazwe i da sie rozpoznac wariant nowego towaru.
        attrs = zastosuj_aliasy(offer_attrs(offer), profil_produktu(kategoria_xml, settings))
        typ = typ_produktu(kategoria_xml, settings, attrs)
        profil = profil_produktu(kategoria_xml, settings, attrs)
        attrs = podstaw_dane_profilu(attrs, profil)
        prawdziwa_marka = producent_z_modelu(attrs, text(offer.find("./name")), settings)
        if prawdziwa_marka:
            attrs["Producent"] = prawdziwa_marka
        pole_obudowy = profil.get("formfaktor", {}).get("z_atrybutu", "")
        obudowa = norm(attrs.get(pole_obudowy, "")) if pole_obudowy else ""
        if obudowa and any(w in obudowa for w in profil.get("pomijaj_obudowy", [])):
            skipped[f"{typ}: obudowa poza zakresem"] += 1
            continue
        pomijani = {norm(p) for p in profil.get("pomijaj_producentow", [])}
        if norm(attrs.get("Producent", "")) in pomijani:
            skipped[f"{typ}: producent poza zakresem"] += 1
            continue
        brakuje = [f for f in profil["wymagane_xml"] if not attrs.get(f)]
        if not zrodlo_procesora(attrs):
            brakuje.append("Procesor / Seria procesora")
        if brakuje:
            skipped["brak_pol_xml"] += 1
            review.add("feed", attrs.get("SKU", offer.get("id", "")), ", ".join(brakuje))
            continue
        out.append((offer, attrs))
    return out
def licz_wg_typu(produkty, settings: dict) -> dict[str, int]:
    """Ile ofert z zapasem przypada na typ towaru. Bez tego "1071 produktow"
    nie mowi, czy komputery w ogole doszly do generowania."""
    licznik: Counter = Counter(
        typ_produktu(text(offer.find("./cat")), settings, attrs)
        for offer, attrs in produkty)
    return dict(sorted(licznik.items()))
def licz_wg_kategorii(wiersze: list[dict], settings: dict) -> dict[str, int]:
    """Ile gotowych wierszy poszlo do ktorej kategorii eBay - zero przy 179 znaczy,
    ze komputery odpadly po drodze, nawet gdy raport mowi 'ok'."""
    nazwy = settings.get("kategorie_nazwy", {})
    licznik: Counter = Counter(
        nazwy.get(w.get("*Category", ""), w.get("*Category") or "(brak)") for w in wiersze)
    return dict(sorted(licznik.items()))
WARIANTY_DOMYSLNIE = "config/warianty.json"
WARIANTY_LIMITY_DOMYSLNIE = "config/warianty-limity.csv"
def ustawienia_wariantow(settings: dict) -> tuple[dict | None, list, list[str]]:
    """(cennik, lista ograniczen, bledy) dla sciezki ofert wariantowych albo (None, [], []).

    Przelacznik to 'wlaczone' w config/warianty.json. Brak pliku albo 'wlaczone': false
    znaczy, ze generator dziala co do znaku jak dotad. Blad w pliku wlaczonej sciezki
    wraca jako komunikat - generate() robi z niego blokade z czytelnym powodem.

    'wlaczone' moze byc tez lista rynkow, np. ["FR"]: nowa sciezka dziala wtedy tylko
    na wymienionych rynkach, a pozostale ida po staremu. Tak wlasciciel przechodzi
    na nowy system rynek po rynku, zaczynajac od tego, gdzie moze usunac stare oferty.
    """
    # Testy generatora uruchamiaja go na danych wzorcowych i nie moga zalezec od tego,
    # jak wlasciciel ustawil przelacznik w swoim pliku - inaczej wlaczenie nowej sciezki
    # zatrzymaloby krok "Uruchom testy", a z nim caly codzienny przebieg. Zmienna
    # EBAY_BEZ_WARIANTOW wylacza wiec odczyt domyslnego pliku; plik podany wprost
    # (--warianty) dziala zawsze.
    if os.environ.get("EBAY_BEZ_WARIANTOW") and "warianty_plik" not in settings:
        return None, [], []
    sciezka = ROOT / settings.get("warianty_plik", WARIANTY_DOMYSLNIE)
    if not sciezka.is_file():
        return None, [], []
    try:
        cennik = load_json(sciezka)
    except ValueError as exc:
        return None, [], [f"{sciezka.name}: plik nie jest poprawnym JSON-em ({exc})"]
    rynek = str(settings.get("kod", "")).strip().upper()

    def na_tym_rynku(przelacznik) -> bool:
        if isinstance(przelacznik, (list, tuple)):
            return bool(rynek) and rynek in {str(x).strip().upper() for x in przelacznik}
        return bool(przelacznik)

    if not na_tym_rynku(cennik.get("wlaczone")):
        return None, [], []
    # Komputery stacjonarne maja osobny przelacznik w tym samym zapisie (10.12.2026):
    # przejscie wymaga usuniecia ich starych ofert, wiec rynek po rynku, jak laptopy.
    cennik = dict(cennik, **{oferty_wariantowe.KOMPUTERY_NA_RYNKU:
                             na_tym_rynku(cennik.get("komputery_wlaczone", False))})
    limity, bledy = warianty.wczytaj_limity(
        ROOT / (cennik.get("limity_plik") or WARIANTY_LIMITY_DOMYSLNIE))
    return cennik, limity, warianty.sprawdz_cennik(cennik) + bledy
def zapisz_add(sciezka: Path, headers: list[str], wiersze: list[dict], akcja: str,
               kod_rynku: str = "DE") -> None:
    """Zapisuje plik Add/VerifyAdd razem z wierszem 'Info' szablonu eBaya.

    Nazwa szablonu w tym wierszu byla zaszyta jako EBAY_DE z czasow, gdy
    rynek byl jeden - i szla tak samo na Wlochy. eBay tego pola nie sprawdza
    (wloskie oferty chodza z nim od tygodni), ale plik klamal o tym, z jakiego
    szablonu powstal, a jego kolumny sa juz hiszpanskie albo wloskie.
    """
    with sciezka.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";", quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
        writer.writerow(["Info", "Version=1.0.0",
                         f"Template=fx_category_template_EBAY_{kod_rynku.upper()}"])
        writer.writerow(headers)
        for wiersz in wiersze:
            # Wiersz wariantu oferty wariantowej MUSI miec pusta akcje: z wpisana eBay
            # czyta go jako osobna oferte (sprawdzone 15.11.2026).
            wiersz[headers[0]] = "" if wiersz.get("Relationship") == "Variation" else akcja
            writer.writerow([wiersz[h] for h in headers])
KOLUMNY_REVISE = ["Action", "Category name", "Item number", "Title", "Listing site", "Currency",
                  "Start price", "Buy It Now price", "Available quantity", "Relationship",
                  "Relationship details", "Custom label (SKU)"]
SKU_RECZNE_DOMYSLNIE = "config/sku-reczne.csv"
def wczytaj_sku_reczne(sciezka: Path) -> tuple[dict, dict, str]:
    """Lista recznych SKU: zwraca (ilosci, ceny, blad).

    Po co to istnieje: tryb 'aktualizacja' zeruje kazde aktywne SKU, ktorego
    nie ma w feedzie. Oferta wystawiona recznie (np. tablet, ktorego kategorii
    generator jeszcze nie obsluguje) nie ma jak sie w feedzie znalezc, wiec
    pierwszy przebieg po jej wystawieniu zdjalby ja z eBaya.

    Kolumna 'ilosc': pusta = "nie ruszaj tej aukcji wcale", czyli samo
    zabezpieczenie przed zerowaniem. Liczba = pilnuj, zeby aukcja pokazywala
    wlasnie tyle.

    Kolumna 'cena': ZLOTOWKI BRUTTO, czyli to samo, co stoi w feedzie - nie
    cena w euro. Podmieniamy WEJSCIE do wzoru, nie jego wynik, wiec kurs, VAT,
    oplaty, kupon i mnoznik GW24 licza sie dalej same. '1699' znaczy "licz tak,
    jakby w feedzie bylo 1699 zl", 'x1.15' znaczy "o 15% wiecej niz w feedzie".
    Brak pliku = funkcja uspiona, tak samo jak przy liscie GW24.

    Plik czytamy ODPORNIE, bo wpisuje sie go recznie i przeplata nazwami
    modeli: separator bierzemy z linii naglowka zamiast zgadywac go z calego
    pliku, a puste wiersze i wiersze zaczynajace sie od '#' pomijamy. Wczesniej
    jeden wiersz bez srednika albo jedna pusta linia sprawialy, ze csv.Sniffer
    wybieral przecinek, caly naglowek stawal sie jedna kolumna i przebieg padal
    z komunikatem "brak kolumny 'SKU'" - mylacym, bo ta kolumna tam byla.
    """
    if not sciezka.is_file():
        return {}, {}, ""
    tekst = sciezka.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    linie = [l for l in tekst.split("\n") if l.strip()]
    if not linie:
        return {}, {}, ""
    # Naglowek moze byc poprzedzony blokiem opisu, bo opis wkleja sie na gore
    # pliku. Bez tego jedna linia '#' nad naglowkiem chowala go przed parserem
    # i wczytywalo sie ZERO wpisow zamiast stu kilkudziesieciu - przy czym
    # przebieg nie wychodzil pusty, tylko padal na mylacym komunikacie.
    i_naglowka = next((i for i, l in enumerate(linie) if not l.lstrip().startswith("#")), None)
    if i_naglowka is None:
        return {}, {}, ""
    naglowek_linia = linie[i_naglowka]
    sep = max(";,\t", key=naglowek_linia.count)
    if naglowek_linia.count(sep) == 0:
        sep = ";"
    kolumny = [k.strip().lower() for k in next(csv.reader([naglowek_linia], delimiter=sep))]
    if "sku" not in kolumny:
        # Najczestsza przyczyna: ktos wkleil opis i zakomentowal nim naglowek,
        # wiec pierwsza linia z danymi udaje naglowek. Mowimy to wprost, bo
        # samo "brak kolumny SKU" wygladalo na blad pliku, a nie na brak linii.
        return {}, {}, (f"{sciezka.name}: brak linii naglowka 'SKU;ilosc;cena'. "
                        f"Za naglowek wzielismy '{naglowek_linia.strip()[:60]}', "
                        f"a to nie wyglada na naglowek - czy nie zostal zakomentowany?")
    i_sku = kolumny.index("sku")
    i_ilosc = next((kolumny.index(n) for n in ("ilosc", "ilość") if n in kolumny), None)
    i_cena = next((kolumny.index(n) for n in ("cena", "cena pln", "cena_pln") if n in kolumny), None)
    ilosci: dict = {}
    ceny: dict = {}
    for wiersz in csv.reader(linie[i_naglowka + 1:], delimiter=sep):
        def pole(i):
            return (wiersz[i].strip() if i is not None and i < len(wiersz) else "")
        sku = pole(i_sku)
        # Pusty SKU albo '#' na poczatku to wiersz-naglowek grupy ("# ThinkPad T14"),
        # a nie produkt. Pomijamy, zeby dalo sie trzymac liste poukladana.
        if not sku or sku.startswith("#"):
            continue
        surowa = pole(i_ilosc)
        if not surowa:
            ilosci[sku] = None
        else:
            try:
                ilosci[sku] = max(0, int(float(surowa.replace(",", "."))))
            except ValueError:
                # Twarda blokada, nie ciche pominiecie: literowka w ilosci znaczylaby
                # "nie ruszaj", a wtedy aukcja po cichu zostawalaby ze starym stanem.
                return {}, {}, f"{sciezka.name}: SKU {sku} ma nieliczbowa ilosc '{surowa}'"
        surowa_cena = pole(i_cena)
        if surowa_cena:
            tryb_ceny = "mnoznik" if surowa_cena[0] in "xX*" else "pln"
            liczba = surowa_cena.lstrip("xX*").replace(",", ".").replace(" ", "")
            try:
                wartosc = float(liczba)
            except ValueError:
                return {}, {}, f"{sciezka.name}: SKU {sku} ma nieliczbowa cene '{surowa_cena}'"
            if wartosc <= 0:
                return {}, {}, f"{sciezka.name}: SKU {sku} ma cene '{surowa_cena}' - musi byc dodatnia"
            ceny[sku] = (tryb_ceny, wartosc)
    return ilosci, ceny, ""
def warianty_sku(sku: str, sufiks_kraju: str, sufiks_gw: str) -> list[str]:
    """Po czym szukac wpisu w liscie recznej, od najbardziej szczegolowego.

    Jeden produkt ma na eBayu do czterech SKU: 3888, 3888ITT, 3888GW24
    i 3888GW24ITT. Cena w zlotowkach jest dla nich wspolna, wiec zamiast
    czterech identycznych linijek wystarczy jedna na numer magazynowy.
    Dokladne trafienie zawsze wygrywa, wiec '3888ITT' nadal moze miec
    wlasna cene. Kolejnosc obcinania jak w config: najpierw rynek, potem GW24.
    """
    kandydaci = [sku]
    reszta = sku
    if sufiks_kraju and reszta.endswith(sufiks_kraju):
        reszta = reszta[:-len(sufiks_kraju)]
        kandydaci.append(reszta)
    if sufiks_gw and reszta.endswith(sufiks_gw):
        reszta = reszta[:-len(sufiks_gw)]
        kandydaci.append(reszta)
    return kandydaci


def sufiksy_wszystkich_rynkow() -> set:
    """Sufiksy SKU wszystkich rynkow z config/kraje/*.json (DE, ITT, SPAIN, FRA).

    Potrzebne, zeby odroznic wpis GOLY (wszystkie rynki) od wpisu z krajem:
    '3888ITT' to wpis dla Wloch, a nie goly numer, ktory trzeba dopiac Francji.
    """
    wynik = set()
    for sciezka in sorted((ROOT / "config" / "kraje").glob("*.json")):
        try:
            sufiks = str(load_json(sciezka).get("sufiks_sku", "") or "")
        except (OSError, ValueError, AttributeError):
            continue
        if sufiks:
            wynik.add(sufiks)
    return wynik


def reczne_dla_rynku(reczne: dict, sufiks_kraju: str, sufiksy_rynkow: set) -> dict:
    """Lista reczna widziana z jednego rynku: goly wpis obejmuje kazdy rynek.

    Decyzja wlasciciela z 4.12.2026: wpis bez kraju ('9944;0', '3888;5', '3888;')
    dziala na WSZYSTKICH rynkach, tak jak od dawna dziala cena. Wpis z krajem
    ('3888FRA;5', 'WSHOPER-ID:10207-8GB-256GB-FRA;3') nadpisuje go na tym jednym
    rynku. Dopisujemy wiec do slownika forme rynkowa kazdego golego wpisu - dalej
    caly kod dopasowuje dokladnie, jak dotad. Wpisy innych rynkow zostaja, ale
    niczego tu nie trafia (raport aktywnych jest juz przefiltrowany po serwisie).

    GW24 to osobna oferta: '3888;0' nie obejmuje '3888GW24' - tak jak dotad.
    Nowa sciezka dopina rynek po myslniku ('SHOPER-ID:10207' -> 'SHOPER-ID:10207-FRA'),
    stara bez ('3888' -> '3888FRA'), tak jak buduje sie SKU na eBayu.
    """
    if not sufiks_kraju:
        return dict(reczne)
    wszystkie = set(sufiksy_rynkow) | {sufiks_kraju}
    widok = dict(reczne)
    for sku, ilosc in reczne.items():
        if any(sku.endswith(s) for s in wszystkie):
            continue
        na_rynek = (f"{sku}-{sufiks_kraju}" if sku.startswith(warianty.PRZEDROSTKI_SKU)
                    else f"{sku}{sufiks_kraju}")
        if na_rynek not in reczne:          # wpis z krajem zawsze wygrywa z golym
            widok[na_rynek] = ilosc
    return widok
def nadpisz_ceny_reczne(feed_bytes: bytes, ceny: dict, sufiks_kraju: str,
                        sufiks_gw: str) -> tuple[bytes, dict]:
    """Podmienia cene w feedzie na reczna - ale TYLKO gdy jest wyzsza.

    Robimy to na feedzie, tak samo jak sufiks rynku i bliznaki GW24, wiec
    cena_eur() nie musi o niczym wiedziec, a bliznak GW24 (powstaly wczesniej,
    z ta sama cena) dostaje podniesiona wartosc razem z oryginalem.

    "Tylko w gore" to decyzja Marka: gdy dostawca podniesie cene w Shoperze
    powyzej recznej, wygrywa feed - inaczej sprzedawaloby sie ponizej biezacej
    wartosci towaru. Wpisy nizsze od feedu nie znikaja po cichu, tylko wracaja
    w raporcie jako 'zignorowane'.
    """
    if not ceny:
        return feed_bytes, {"zastosowane": [], "zignorowane": [], "poza_feedem": sorted(ceny)}
    root = ET.fromstring(feed_bytes)
    zastosowane, zignorowane, trafione = [], [], set()
    for oferta in root.findall("./o"):
        sku = ""
        for element in oferta.findall("./attrs/a"):
            if element.get("name") == "SKU":
                sku = (element.text or "").strip()
                break
        if not sku:
            continue
        wpis = klucz = None
        for kandydat in warianty_sku(sku, sufiks_kraju, sufiks_gw):
            if kandydat in ceny:
                wpis, klucz = ceny[kandydat], kandydat
                break
        if wpis is None:
            continue
        trafione.add(klucz)
        try:
            z_feedu = float((oferta.get("price") or "0").replace(",", "."))
        except ValueError:
            continue
        tryb_ceny, wartosc = wpis
        reczna = z_feedu * wartosc if tryb_ceny == "mnoznik" else wartosc
        opis = f"{sku}: feed {z_feedu:.2f} zl, recznie {reczna:.2f} zl (wpis {klucz})"
        if reczna > z_feedu:
            oferta.set("price", f"{reczna:.2f}")
            zastosowane.append(opis)
        else:
            zignorowane.append(opis + " - nie wyzsza, zostaje cena z feedu")
    return ET.tostring(root, encoding="utf-8"), {
        "zastosowane": sorted(zastosowane),
        "zignorowane": sorted(zignorowane),
        "poza_feedem": sorted(set(ceny) - trafione)}
STANY_OGRANICZONE_DOMYSLNIE = {
    "plik": "ebay-revise-stany.csv",
    # [granica, wartosc] - ilosc mniejsza niz granica schodzi do wartosci.
    "progi": [[10, 0], [25, 2], [51, 3], [100, 3]],
    "powyzej": 4,
}
def opis_modelu_ceny(c: dict) -> str:
    """Model cenowy slowami. Idzie do raportu i na strone, zeby nie trzeba bylo
    go odtwarzac z configu."""
    oplaty = float(c["prowizja"]) + float(c["ads"])
    dop = int(c.get("dopisek_eur", 0))
    kupon = float(c.get("kupon", 0) or 0)
    limit = float(c.get("kupon_max_eur", 0) or 0)
    return (f"cel netto = cena z feedu / {1 + float(c['vat_zrodla'])/100:.2f} / kurs; "
            f"cena = (cel + {c['wysylka_eur']} € wysyłki) / "
            f"(1/{1 + float(c['vat_wzoru'])/100:.2f} − {oplaty:.0%} opłat)"
            + (f" / {1 - kupon:.2f} (kupon {kupon:.0%}"
               + (f", maks. {limit:g} €)" if limit else ")") if kupon else "")
            + (f" + {dop} €" if dop else ""))
def regula_stanow(settings: dict) -> dict:
    """Regula drugiego pliku aktualizacji. Brak wpisu w configu = wartosci domyslne,
    zeby stary plik konfiguracyjny nie zatrzymywal przebiegu."""
    regula = dict(STANY_OGRANICZONE_DOMYSLNIE)
    regula.update(settings.get("stany_ograniczone") or {})
    return regula
def ogranicz_stan(ilosc: int, regula: dict) -> int:
    """Prawdziwy stan magazynowy -> stan pokazywany na eBayu w pliku pomocniczym.

    Progi dzialaja na zasadzie "mniej niz granica", od najnizszej w gore.
    Domyslnie (decyzja wlasciciela z 17.11.2026): ponizej 10 sztuk aukcja schodzi
    do zera, 10-24 pokazuje 2, 25-50 pokazuje 3, 51-99 pokazuje 3, od 100 w gore 4.
    """
    for granica, wartosc in sorted(regula["progi"], key=lambda para: int(para[0])):
        if ilosc < int(granica):
            return int(wartosc)
    return int(regula["powyzej"])
def opis_reguly_stanow(regula: dict) -> str:
    """Regula slowami. Idzie do raportu i prosto na strone z pobieraniem,
    wiec jako jedyny komunikat w tym pliku jest po polsku z ogonkami."""
    czesci, poprzednia = [], None
    for granica, wartosc in sorted(regula["progi"], key=lambda para: int(para[0])):
        zakres = f"{poprzednia}–{int(granica) - 1}" if poprzednia is not None \
            else f"poniżej {int(granica)}"
        czesci.append(f"{zakres} szt. → {int(wartosc)}")
        poprzednia = int(granica)
    czesci.append(f"od {poprzednia} szt. → {int(regula['powyzej'])}")
    return ", ".join(czesci)
def zapisz_revise(sciezka: Path, wiersze: list[dict]) -> None:
    with sciezka.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
        writer.writerow(["#INFO", "Version=1.0.0",
                         "Template= eBay-active-revise-price-quantity-download_PL"] + [""] * 9)
        writer.writerow(KOLUMNY_REVISE)
        for w in wiersze:
            writer.writerow([w.get(k, "") for k in KOLUMNY_REVISE])
def generate(feed_bytes, nbp, cfg, output_dir: Path, tryb: str, raport: Path | None,
             extra: dict | None = None):
    headers = cfg["headers"]
    cfg["rate"] = nbp["rate"]
    settings = cfg["settings"]
    review = Review()
    skipped: Counter = Counter()
    blokady: list[str] = []
    # Liste reczna wczytujemy PRZED sparsowaniem feedu, bo reczne ceny podmieniaja
    # feed, a nie wynik liczenia. Dzieki temu cena_eur() zostaje nietknieta,
    # a bliznaki GW24 (juz w feedzie) dostaja podniesiona cene razem z oryginalem.
    reczne, reczne_ceny, blad_recznych = wczytaj_sku_reczne(
        ROOT / settings.get("sku_reczne_plik", SKU_RECZNE_DOMYSLNIE))
    if blad_recznych:
        blokady.append("lista recznych SKU: " + blad_recznych)
        reczne, reczne_ceny = {}, {}
    SUFIKS_KRAJU = (cfg.get("kraj") or {}).get("sufiks_sku", "")
    SUFIKS_GW = (settings.get("gwarancja_rozszerzona") or {}).get("sufiks_sku", "")
    # Goly wpis ilosci obejmuje wszystkie rynki (od 4.12.2026) - dalej dopasowujemy
    # dokladnie, ale do slownika, w ktorym goly wpis ma juz forme tego rynku.
    reczne_wpisow_w_pliku = len(reczne)
    reczne = reczne_dla_rynku(reczne, SUFIKS_KRAJU, sufiksy_wszystkich_rynkow())
    feed_bytes, raport_cen = nadpisz_ceny_reczne(
        feed_bytes, reczne_ceny, SUFIKS_KRAJU, SUFIKS_GW)
    root = ET.fromstring(feed_bytes)
    braki_konfiguracji = sprawdz_konfiguracje(cfg)
    if braki_konfiguracji:
        blokady.append("pliki konfiguracyjne sa starsze niz kod - " +
                       "; ".join(braki_konfiguracji) +
                       ". Wgraj komplet plikow z ostatniej paczki.")
    braki_profili = sprawdz_profile(cfg) if not braki_konfiguracji else []
    braki_profili += allegro.sprawdz_kategorie(cfg) if not braki_konfiguracji else []
    # Rynek zadeklarowany w kraju kontra rynek zaszyty w naglowku pliku eBaya.
    braki_profili += sprawdz_kraj(cfg.get("kraj", {}), cfg) if cfg.get("kraj") else []
    if braki_profili:
        blokady.append("niekompletny profil produktu - " + "; ".join(braki_profili))
    if blokady:                       # bez profili nie ma jak czytac ofert
        produkty = []
    else:
        produkty = zbierz_produkty(root, cfg, review, skipped)
    if not blokady and len(produkty) < int(settings["min_produktow_w_feedzie"]):
        blokady.append(f"feed ma tylko {len(produkty)} produktow z zapasem, "
                       f"minimum to {settings['min_produktow_w_feedzie']} - "
                       "wyglada na niepelne pobranie, przerywam")
    aktywne: dict[str, dict] = {}
    sku_zdublowane: list[str] = []
    wariantowe: dict[str, list[str]] = {}
    if tryb in ("nowe", "aktualizacja"):
        if not raport or not raport.is_file():
            blokady.append(f"tryb '{tryb}' wymaga eksportu aktywnych ofert z eBaya - "
                           f"wrzuc plik CSV do {raport}")
        elif brakujace_kolumny_raportu(raport):
            blokady.append(f"plik {raport.name} nie wyglada na eksport aktywnych ofert "
                           f"z eBaya - brak kolumn: "
                           f"{', '.join(brakujace_kolumny_raportu(raport))}")
        else:
            aktywne, sku_zdublowane = wczytaj_raport(raport, settings["listing_site"], wariantowe)
            # Rynek, na ktorym stoja same oferty wariantowe, nie jest "zlym eksportem".
            if not aktywne and not wariantowe:
                blokady.append(f"plik {raport.name} nie ma ani jednej oferty dla serwisu "
                               f"'{settings['listing_site']}' - zly eksport albo zly serwis")
            for sku in sku_zdublowane:
                review.add("konflikt", sku, "ten sam SKU ma kilka aktywnych aukcji - pomijam")
    # Oferty wariantowe (config/warianty.json, 'wlaczone'): laptopy przechodza na nowa
    # sciezke. Wpis bazowy rodziny dostaje SKU 'WSHOPER-ID:<ID>-<RAM>-<dysk>' i idzie dalej jak kazdy
    # produkt, wpisy z poczekalni znikaja z listy. Wylaczone = nic sie tu nie dzieje.
    plan_wariantow = None
    ten_modul = sys.modules[__name__]
    cennik_wariantow, limity_wariantow, bledy_wariantow = cfg.get("warianty") or (None, [], [])
    if bledy_wariantow:
        blokady.append("oferty wariantowe: " + "; ".join(bledy_wariantow))
    elif cennik_wariantow and not blokady:
        plan_wariantow = oferty_wariantowe.przygotuj(
            produkty, cfg, ten_modul, cennik_wariantow, limity_wariantow,
            sku_na_ebay=list(aktywne) + [s for lista in wariantowe.values() for s in lista],
            sufiks_gw=SUFIKS_GW)
        produkty = plan_wariantow["produkty"]
        skipped["laptop w poczekalni"] += len(plan_wariantow["poczekalnia"])
        # Reczne ilosci (sku-reczne.csv) przepisane na oferty SHOPER-ID - takze wpisy
        # po starym SKU Shopera. Ustawia tez ilosc wariantow tej rodziny.
        plan_wariantow["reczne"] = oferty_wariantowe.reczne_ilosci(plan_wariantow, reczne)
    reczne_bazy = plan_wariantow["reczne"] if plan_wariantow else {}
    # Stare SKU, ktore przepisalismy na nowe oferty: nie chronia juz starej aukcji
    # przed zerowaniem - ten laptop stoi teraz pod SKU 'WSHOPER-ID'.
    reczne_przepisane = {x["wpis"] for x in reczne_bazy.values()}
    # Duplikaty rozstrzygamy TU, przed budowaniem wierszy: wstrzymana oferta
    # ma w ogole nie trafic na eBay. Krok nie zabiera zadnej aukcji - modul
    # nigdy nie wstrzymuje SKU aktywnego, a nieaktywne nie podlega zerowaniu
    # w trybie 'aktualizacja'. Warunek na aktywnosc pilnujemy jeszcze raz tutaj,
    # bo koszt bledu to zdjeta aukcja.
    dupl = duplikaty.znajdz(produkty, set(aktywne), settings, {
        "norm": norm, "brand_name": brand_name, "cpu_candidates": cpu_candidates,
        "zrodlo_procesora": zrodlo_procesora,
            # Odcisk palca duplikatu zostaje w zapisie angielskim: porownujemy
            # produkty miedzy soba w jednym przebiegu, wiec liczy sie spojnosc,
            # a nie jezyk rynku.
            "clean_capacity": clean_capacity,
        "marki": MARKI_ZNANE,
    })
    wstrzymane = {s for s in (dupl.get("wstrzymane_sku") or []) if s not in aktywne}
    if wstrzymane:
        produkty = [(o, a) for o, a in produkty if a.get("SKU", "") not in wstrzymane]
        # Do review.csv tego nie wpisujemy: tam sa braki do uzupelnienia
        # w kartotece, a komplet duplikatow stoi w osobnym duplikaty.csv.
        skipped["duplikat: nie wystawiamy"] += len(wstrzymane)
    output_dir.mkdir(parents=True, exist_ok=True)
    if plan_wariantow:
        # Poczekalnia w kazdym przebiegu rynku z nowa sciezka, takze pusta - strona
        # z plikami linkuje do niej na stale, wiec link nie moze prowadzic donikad.
        oferty_wariantowe.zapisz_poczekalnie(
            output_dir, plan_wariantow["poczekalnia"], (cfg.get("kraj") or {}).get("kod", ""),
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    wiersze_add: list[dict] = []
    wiersze_revise: list[dict] = []
    wiersze_ograniczone: list[dict] = []
    regula = regula_stanow(settings)
    zerowane = 0
    reczne_poprawione = 0
    reczne_z_feedu = 0
    reczne_przyciete: list[str] = []
    # Zbior widoczny takze w raporcie, poza galezia 'aktualizacja'.
    w_feedzie_all: set = set()
    pliki_add: dict[str, list[dict]] = {}
    if not blokady and tryb in ("pierwsze", "nowe", "test"):
        # Rozdzial na pliki jest opcjonalny: domyslnie wszystko idzie do jednego
        # ebay-add.csv, a rozdziel_pliki_add=true daje osobny plik na typ towaru.
        rozdziel = bool(settings.get("rozdziel_pliki_add"))
        if rozdziel:
            for profil in settings["profile_produktu"].values():
                if isinstance(profil, dict) and profil.get("plik_add"):
                    pliki_add.setdefault(profil["plik_add"], [])
        else:
            pliki_add["ebay-add.csv"] = []
        for offer, attrs in produkty:
            if tryb == "nowe" and attrs.get("SKU", "") in aktywne:
                skipped["juz_wystawione"] += 1
                continue
            try:
                wiersz, blad = build_row(offer, attrs, cfg, headers, review)
            except (ValueError, TypeError, KeyError) as exc:
                skipped[f"blad_konwersji: {type(exc).__name__} {exc}"] += 1
                review.add("blad", attrs.get("SKU", ""), f"{type(exc).__name__}: {exc}")
                continue
            if blad:
                skipped[blad.split(":")[0]] += 1
                review.add("blokada", attrs.get("SKU", ""), blad)
                continue
            if plan_wariantow:
                # Na rynku z nowa sciezka oferta wchodzi na eBay od razu z iloscia, ktora
                # i tak dostalaby nazajutrz z pliku stanow - pelny stan w pliku Add
                # (np. 923 sztuki) zjadlby limit sprzedazy jedna oferta. Zwykla oferta
                # wpisu bazowego ('WSHOPER-ID:<ID>-...') liczy sie jak warianty: od progu
                # stanu bazy, stala liczba sztuk - takze GW24 i komputery w nowym zapisie.
                # Reszta (stare SKU) - wedlug progow stanow starej sciezki. Ilosc 0 = nie
                # wystawiamy, eBay jej nie przyjmie.
                stan_w_magazynie = int(wiersz["*Quantity"])
                if attrs.get("SKU", "") in reczne_bazy:
                    ilosc_startowa = min(reczne_bazy[attrs["SKU"]]["ilosc"], stan_w_magazynie)
                    powod_pominiecia = "reczna ilosc 0"
                elif attrs.get("SKU", "").startswith(warianty.PRZEDROSTKI_SKU):
                    ilosc_startowa = warianty.ilosc_na_ebay(stan_w_magazynie, cennik_wariantow)
                    powod_pominiecia = "baza ponizej progu stanu"
                else:
                    ilosc_startowa = ogranicz_stan(stan_w_magazynie, regula)
                    powod_pominiecia = "ponizej progu stanu"
                if ilosc_startowa <= 0:
                    skipped[powod_pominiecia] += 1
                    continue
                wiersz["*Quantity"] = str(ilosc_startowa)
            wiersze_add.append(wiersz)
            nazwa = "ebay-add.csv"
            if rozdziel:
                profil = profil_produktu(text(offer.find("./cat")), settings, attrs)
                nazwa = profil.get("plik_add", "ebay-add.csv")
            pliki_add.setdefault(nazwa, []).append(wiersz)
        if plan_wariantow:
            juz_wariantowe = (oferty_wariantowe.przypiete_z_raportu(raport, settings["listing_site"])
                              if tryb == "nowe" else {})
            # Budzet: laczna wartosc ofert wariantowych na tym rynku (cena x ilosc kazdego
            # wariantu, w zlotowkach) - to, co juz stoi, plus to, co wchodzi do pliku.
            # Limit sprzedazy eBaya liczy wlasnie tak, a komplet ofert go przekracza.
            # Kolejnosc: od najwiekszego stanu bazy. 0 albo brak = bez ograniczenia.
            budzet_pln = float(cennik_wariantow.get("budzet_pln") or 0)
            zajete_pln = 0.0
            if budzet_pln and tryb == "nowe":
                zajete_pln = cfg["rate"] * sum(
                    v["cena"] * v["ilosc"]
                    for o in oferty_wariantowe.oferty_z_raportu(raport, settings["listing_site"]).values()
                    for v in o["warianty"])
            plan_wariantow["budzet_pln"] = budzet_pln or None
            for rodzina in sorted(plan_wariantow["rodziny"], key=lambda r: -r["baza"]["stan"]):
                if rodzina["id_bazy"] in juz_wariantowe:
                    skipped["wariantowa: juz wystawiona"] += 1
                    continue
                try:
                    wiersze_oferty, powod = oferty_wariantowe.zbuduj_oferte(
                        rodzina, cfg, headers, ten_modul, review, plan_wariantow["dopiski"])
                except (ValueError, TypeError, KeyError) as exc:
                    wiersze_oferty, powod = None, f"blad {type(exc).__name__} {exc}"
                if not wiersze_oferty:
                    skipped["wariantowa: " + powod.split(":")[0]] += 1
                    continue
                koszt_pln = oferty_wariantowe.wartosc_oferty(wiersze_oferty) * cfg["rate"]
                if budzet_pln and zajete_pln + koszt_pln > budzet_pln:
                    skipped["wariantowa: nie miesci sie w budzecie"] += 1
                    continue
                zajete_pln += koszt_pln
                plan_wariantow["wartosc_pln"] = round(zajete_pln, 2)
                plan_wariantow["ofert_w_pliku"] += 1
                wiersze_add.append(wiersze_oferty[0])
                nazwa = "ebay-add.csv"
                if rozdziel:
                    profil = profil_produktu(text(rodzina["baza"]["offer"].find("./cat")), settings,
                                             rodzina["baza"]["attrs"])
                    nazwa = profil.get("plik_add", "ebay-add.csv")
                pliki_add.setdefault(nazwa, []).extend(wiersze_oferty)
        for nazwa, wiersze in sorted(pliki_add.items()):
            zapisz_add(output_dir / nazwa, headers,
                       wiersze, "VerifyAdd" if tryb == "test" else "Add",
                       (cfg.get("kraj") or {}).get("kod", "DE"))
    if not blokady and tryb == "aktualizacja":
        nazwy = settings["kategorie_nazwy"]
        w_feedzie = w_feedzie_all
        for offer, attrs in produkty:
            sku = attrs.get("SKU", "")
            w_feedzie.add(sku)
            biezaca = aktywne.get(sku)
            if not biezaca:
                skipped["nie_wystawione"] += 1
                continue
            # Profil MUSI byc policzony PRZED cena: wariant gwarancyjny ma wlasny
            # mnoznik. Bez tego blizniak dostawalby w aktualizacji cene oryginalu
            # i kazdy przebieg cofalby mu podwyzke.
            profil = profil_produktu(text(offer.find("./cat")), settings, attrs)
            nowa_cena = cena_eur(offer, cfg, profil)
            nowa_ilosc = int(float(offer.get("stock", "0") or 0))
            cap = int(settings.get("max_quantity", 0) or 0)
            if cap:
                nowa_ilosc = min(nowa_ilosc, cap)
            zmiana_ceny = abs(nowa_cena - biezaca["cena"]) >= float(settings["prog_zmiany_ceny_eur"])
            zmiana_ilosci = nowa_ilosc != biezaca["ilosc"]
            # Plik ze stanami ograniczonymi ma wlasne wykrywanie zmian. Przy tym
            # samym stanie w feedzie i na eBayu ograniczenie i tak bywa inne
            # (np. feed 50, aukcja 50, pokazujemy 10) - bez osobnego warunku taki
            # wiersz nigdy by do pliku nie trafil i limit nigdy by nie zadzialal.
            # SKU z listy recznej, ktore JEST w feedzie: Twoja liczba zastepuje
            # prog - ale tylko w pliku pomocniczym. Prawdziwy plik dalej mowi
            # prawde o magazynie, wiec nic sie nie zamraza.
            # ILOSC dopasowujemy dokladnie, ale 'reczne' ma juz goly wpis w formie tego
            # rynku (reczne_dla_rynku): od 4.12.2026 '3888;0' zeruje 3888 na kazdym
            # rynku, a '3888FRA;5' nadpisuje to tylko we Francji. Wczesniej (21.10.2026)
            # goly wpis znaczyl "tylko Niemcy", bo Niemcy nie mialy sufiksu.
            wpisana = reczne_bazy[sku]["ilosc"] if sku in reczne_bazy else reczne.get(sku)
            if plan_wariantow and sku.startswith(warianty.PRZEDROSTKI_SKU) and sku not in reczne_bazy:
                # Zwykla oferta wpisu bazowego w nowej sciezce: ta sama zasada co warianty.
                ilosc_ograniczona = warianty.ilosc_na_ebay(nowa_ilosc, cennik_wariantow)
            elif wpisana is None:
                ilosc_ograniczona = ogranicz_stan(nowa_ilosc, regula)
            else:
                # Nigdy wiecej, niz naprawde lezy w magazynie. Wpis "20" przy
                # trzech sztukach na stanie sprzedalby siedemnascie nieistniejacych.
                ilosc_ograniczona = min(wpisana, nowa_ilosc)
                reczne_z_feedu += 1
                if wpisana > nowa_ilosc:
                    reczne_przyciete.append(f"{sku}: wpisane {wpisana}, w magazynie {nowa_ilosc}")
            zmiana_ograniczona = ilosc_ograniczona != biezaca["ilosc"]
            if not (zmiana_ceny or zmiana_ilosci):
                skipped["bez_zmian"] += 1
                if not zmiana_ograniczona:
                    continue
            kat = kategoria_produktu(attrs.get("Producent", ""), profil, settings)
            wiersz = {
                "Action": "Revise", "Category name": nazwy.get(kat, ""),
                "Item number": biezaca["item"], "Title": biezaca["tytul"],
                "Listing site": settings["listing_site"], "Currency": biezaca["waluta"],
                "Start price": f"{nowa_cena if zmiana_ceny else biezaca['cena']:.1f}",
                "Buy It Now price": "", "Available quantity": str(nowa_ilosc),
                "Relationship": "", "Relationship details": "",
                "Custom label (SKU)": sku}
            if zmiana_ceny or zmiana_ilosci:
                wiersze_revise.append(wiersz)
            if zmiana_ceny or zmiana_ograniczona:
                wiersze_ograniczone.append(
                    dict(wiersz, **{"Available quantity": str(ilosc_ograniczona)}))
        # Aukcje z listy recznej: generator nie zna ich z feedu, wiec pilnuje
        # tylko ilosci. Ceny NIE rusza - nie ma skad znac ceny takiego towaru,
        # a nadpisanie jej byloby zgadywaniem. Bierzemy te, ktora jest na aukcji.
        for sku, ilosc in sorted(reczne.items()):
            if sku in w_feedzie or ilosc is None or sku in reczne_przepisane:
                continue
            biezaca = aktywne.get(sku)
            if not biezaca or biezaca["ilosc"] == ilosc:
                continue
            reczne_poprawione += 1
            wiersz = {
                "Action": "Revise", "Category name": "", "Item number": biezaca["item"],
                "Title": biezaca["tytul"], "Listing site": settings["listing_site"],
                "Currency": biezaca["waluta"], "Start price": f"{biezaca['cena']:.1f}",
                "Buy It Now price": "", "Available quantity": str(ilosc),
                "Relationship": "", "Relationship details": "", "Custom label (SKU)": sku}
            # Ta sama liczba w obu plikach: wpis reczny to juz swiadoma decyzja,
            # progi 0/8/15 nie maja jej po raz drugi poprawiac.
            wiersze_revise.append(wiersz)
            wiersze_ograniczone.append(dict(wiersz))
        for sku, biezaca in aktywne.items():
            if sku in w_feedzie or biezaca["ilosc"] == 0 or (sku in reczne and sku not in reczne_przepisane):
                continue
            zerowane += 1
            wiersz = {
                "Action": "Revise", "Category name": "", "Item number": biezaca["item"],
                "Title": biezaca["tytul"], "Listing site": settings["listing_site"],
                "Currency": biezaca["waluta"], "Start price": f"{biezaca['cena']:.1f}",
                "Buy It Now price": "", "Available quantity": "0",
                "Relationship": "", "Relationship details": "", "Custom label (SKU)": sku}
            # Zerowanie wyglada tak samo w obu plikach: towaru nie ma w feedzie.
            wiersze_revise.append(wiersz)
            wiersze_ograniczone.append(dict(wiersz))
        if plan_wariantow:
            # Warianty ida w tym samym pliku co zwykle aukcje: jeden wiersz na wariant,
            # w ktorym zmienila sie cena albo ilosc (uklad sprawdzony 16.11.2026).
            wiersze_wariantow, plan_wariantow["aktualizacja"] = oferty_wariantowe.wiersze_aktualizacji(
                plan_wariantow["rodziny"],
                oferty_wariantowe.oferty_z_raportu(raport, settings["listing_site"]),
                cfg, headers, ten_modul, review, plan_wariantow["dopiski"])
            # Grupy wariantow ida NA KONCU pliku, kazda w calosci (wiersz oferty + jej
            # warianty): eBay doczepia wiersz wariantu do najblizszego wiersza oferty nad nim.
            wiersze_revise.extend(wiersze_wariantow)
            wiersze_ograniczone.extend(dict(w) for w in wiersze_wariantow)
        if wiersze_revise and any(w.get("Relationship") == "Variation" for w in wiersze_revise):
            # Kontrola ukladu przed zapisem: kazdy wiersz wariantu musi stac pod wierszem
            # SWOJEJ oferty. Zly uklad to nie odrzucony wiersz, tylko warianty doczepione
            # do cudzej aukcji (17.11.2026) - wiec zatrzymujemy przebieg.
            for lista in (wiersze_revise, wiersze_ograniczone):
                zly = oferty_wariantowe.sprawdz_uklad_revise(lista)
                if zly:
                    blokady.append("plik aktualizacji: " + zly)
                    break
        if aktywne and zerowane / len(aktywne) > float(settings["max_udzial_zerowanych"]):
            blokady.append(f"zerowanie objelo by {zerowane} z {len(aktywne)} aukcji "
                           f"({zerowane / len(aktywne):.0%}) - to wyglada na blad feedu, przerywam")
            wiersze_revise = []
            wiersze_ograniczone = []
        else:
            zapisz_revise(output_dir / "ebay-revise.csv", wiersze_revise)
            zapisz_revise(output_dir / regula["plik"], wiersze_ograniczone)
    # Raport duplikatow powstal wyzej, przed budowaniem wierszy. Tu tylko zapis:
    # co poszlo na eBay, co wstrzymalismy i z czym kolidowalo.
    if dupl:
        with (output_dir / "duplikaty.csv").open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=duplikaty.KOLUMNY,
                                    delimiter=";", lineterminator="\n")
            writer.writeheader()
            writer.writerows(dupl.pop("wiersze"))
    with (output_dir / "review.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";", lineterminator="\n")
        writer.writerow(["Rodzaj", "Pole / SKU", "Wartość"])
        writer.writerows(review.rows())
    raport_json = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "tryb": tryb,
        "ok": not blokady,
        "blokady": blokady,
        "produktow_w_kategorii": skipped["w_kategorii"],
        "produktow_z_zapasem": len(produkty),
        "aktywnych_na_ebay": len(aktywne),
        # Oferty z wariantami RAM/dysk: ta sciezka ich nie rusza (patrz wczytaj_raport).
        "oferty_wariantowe_pominiete": {"ofert": len(wariantowe),
                                        "wierszy_raportu": sum(len(x) for x in wariantowe.values()),
                                        "numery": sorted(wariantowe)[:50]},
        "warianty": ({"wlaczone": True, "rodzin": len(plan_wariantow["rodziny"]),
                      "w_poczekalni": len(plan_wariantow["poczekalnia"]),
                      "gw24_po_id_shopera": len(plan_wariantow.get("gw24") or {}),
                      "komputery": bool(plan_wariantow.get("komputery")),
                      "pojedyncze_po_id_shopera": len(plan_wariantow.get("pojedyncze") or {}),
                      "bez_rodziny": (plan_wariantow.get("bez_rodziny") or [])[:40],
                      "poczekalnia_wg_powodu": oferty_wariantowe.poczekalnia_wg_powodu(
                          plan_wariantow["poczekalnia"]),
                      "poczekalnia_duble": [
                          {"opis": p["opis"], "id_wystawionego": p["id_wystawionego"], "id": p["id"],
                           "sku": p["sku"], "cena_xml": float(p["cena_xml"]),
                           "cena_wystawionego": float(p["cena_wystawionego"]), "roznic": len(p["roznice"]),
                           "pola": [x["pole"] for x in p["roznice"]][:6]}
                          for p in plan_wariantow["poczekalnia"]
                          if p["powod"] == warianty.POWOD_DUBEL][:40],
                      "poczekalnia_pliki": [oferty_wariantowe.PLIK_POCZEKALNI_HTML,
                                            oferty_wariantowe.PLIK_POCZEKALNI_CSV],
                      "ofert_wariantowych_w_pliku": plan_wariantow["ofert_w_pliku"],
                      "budzet_pln": plan_wariantow.get("budzet_pln"),
                      "wartosc_ofert_wariantowych_pln": plan_wariantow.get("wartosc_pln"),
                      "aktualizacja": plan_wariantow["aktualizacja"]}
                     if plan_wariantow else {"wlaczone": False}),
        "wygasaja": wygasajace(aktywne, int(settings.get("ostrzegaj_o_wygasaniu_dni", 7))),
        "sku_zdublowane": sku_zdublowane,
        "do_wystawienia": len(wiersze_add),
        "produktow_z_zapasem_wg_typu": licz_wg_typu(produkty, settings),
        "do_wystawienia_wg_kategorii": licz_wg_kategorii(wiersze_add, settings),
        "pliki_add": {nazwa: len(w) for nazwa, w in sorted(pliki_add.items())},
        "do_aktualizacji": len(wiersze_revise),
        "w_tym_zerowanych": zerowane,
        "do_aktualizacji_ograniczone": len(wiersze_ograniczone),
        "sku_reczne": ({
            "plik": settings.get("sku_reczne_plik", SKU_RECZNE_DOMYSLNIE),
            "wpisow": reczne_wpisow_w_pliku,
            "wpisow_po_rozpisaniu_golych_na_rynek": len(reczne),
            "chronionych_przed_zerowaniem": sorted(s for s in reczne if s in aktywne),
            "poprawiono_ilosc": reczne_poprawione,
            "nadpisaly_prog_w_pliku_stanow": reczne_z_feedu,
            "przyciete_do_stanu_magazynu": reczne_przyciete[:20],
            "przepisane_na_oferty_shoper_id": {k: v["wpis"] for k, v in sorted(reczne_bazy.items())},
            # Feed ma pierwszenstwo - inaczej lista po cichu zamrazalaby stan
            # prawdziwego produktu, gdyby jego kategoria kiedys doszla do feedu.
            "w_feedzie_wiec_prawdziwy_plik_bez_zmian": sorted(s for s in reczne if s in w_feedzie_all),
            "nie_ma_ich_wsrod_aktywnych": sorted(s for s in reczne if s not in aktywne),
        } if reczne else "lista pusta albo brak pliku"),
        # Ceny reczne dzialaja TYLKO w gore. Wpis nizszy od feedu nie znika po
        # cichu - stoi tutaj jako 'zignorowane_bo_nizsze_od_feedu'.
        "ceny_reczne": ({
            "wpisow": len(reczne_ceny),
            "zastosowane": raport_cen["zastosowane"][:30],
            "zignorowane_bo_nizsze_od_feedu": raport_cen["zignorowane"][:30],
            "sku_spoza_feedu": raport_cen["poza_feedem"][:30],
        } if reczne_ceny else "brak recznych cen"),
        "stany_ograniczone": (dict(regula, opis=opis_reguly_stanow(regula))
                              if tryb == "aktualizacja" else None),
        "pominieto": dict(skipped),
        "review_items": len(review.rows()),
        "duplikaty": dupl or "wylaczone",
        "nbp": nbp,
        "model_ceny": dict(settings["cena"], opis=opis_modelu_ceny(settings["cena"])),
        "do_uzupelnienia": {
            "marki_bez_gpsr": review.top("gpsr", by="field"),
            "brakujace_tlumaczenia": review.top("tlumaczenie"),
            "wartosci_aspektow": review.top("aspekt"),
            "etykiety_portow": review.top("port"),
            "klawiatury": review.top("klawiatura"),
        },
    }
    raport_json.update(extra or {})
    (output_dir / "generation-report.json").write_text(
        json.dumps(raport_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return raport_json
def main() -> int:
    # Konsola Windows chodzi w cp1250 i przewraca sie na kazdym znaku spoza niej
    # (strzalka w opisie progow, emoji w komunikacie). Raport w pliku i tak jest
    # w utf-8 - to dotyczy wylacznie wydruku, ktory inaczej konczy przebieg
    # UnicodeEncodeError juz PO zapisaniu wszystkich plikow.
    for strumien in (sys.stdout, sys.stderr):
        if hasattr(strumien, "reconfigure"):
            strumien.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--min-produktow", type=int)
    parser.add_argument("--tryb", default="pierwsze",
                        choices=["pierwsze", "nowe", "aktualizacja", "test"])
    parser.add_argument("--raport", type=Path)
    parser.add_argument("--feed-file", type=Path)
    parser.add_argument("--allegro-file", type=Path)
    parser.add_argument("--gw-lista", type=Path,
                        help="lista SKU do wariantu gwarancyjnego; wlacza funkcje")
    parser.add_argument("--sku-reczne", type=Path,
                        help="lista SKU aukcji prowadzonych poza generatorem; nadpisuje settings.sku_reczne_plik")
    parser.add_argument("--nbp-rate", type=float)
    parser.add_argument("--warianty", type=Path,
                        help="plik ustawien ofert wariantowych; nadpisuje config/warianty.json")
    parser.add_argument("--kraj", default="de",
                        help="rynek docelowy; plik config/kraje/<kod>.json")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    settings = load_json(ROOT / "config" / "settings.json")
    kraj = wczytaj_kraj(args.kraj)
    # Kraj nadpisuje settings, a nie odwrotnie: to rynek decyduje o VAT, profilach
    # handlowych i serwisie. Klucze zaczynajace sie od '_' to komentarze.
    bazowa_cena = dict(settings.get("cena") or {})
    settings.update({k: v for k, v in kraj.items()
                     if not k.startswith("_") and k not in ("pliki", "katalog_szablonow")})
    # 'cena' scalamy po kluczach: kraj zwykle nadpisuje jedna pozycje (dopisek,
    # wysylke), a plytkie update() skasowaloby mu cala reszte bloku.
    settings["cena"] = {**bazowa_cena, **(kraj.get("cena") or {})}
    if args.sku_reczne:
        settings["sku_reczne_plik"] = str(args.sku_reczne)
    if args.min_produktow is not None:
        settings["min_produktow_w_feedzie"] = args.min_produktow
    if args.warianty:
        settings["warianty_plik"] = str(args.warianty)
    pliki = kraj.get("pliki") or {}
    output_dir = args.output_dir or (ROOT / "output" / kraj["kod"].lower())
    # Kraj w budowie sprawdzamy ZANIM cokolwiek wczytamy - inaczej zamiast
    # zrozumialego powodu dostalibysmy FileNotFoundError ze srodka loadera.
    # Raport powstaje mimo to, bo bramka w Actions czyta wlasnie jego.
    braki_kraju = sprawdz_kraj(kraj, {})
    if braki_kraju:
        output_dir.mkdir(parents=True, exist_ok=True)
        raport_blad = {"generated_at_utc": datetime.now(timezone.utc).isoformat(),
                       "tryb": args.tryb, "kraj": kraj.get("kod"), "ok": False,
                       "blokady": ["kraj nie jest gotowy - " + "; ".join(braki_kraju)]}
        (output_dir / "generation-report.json").write_text(
            json.dumps(raport_blad, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(raport_blad, ensure_ascii=False, indent=2))
        return 2
    cfg = {
        "settings": settings,
        "kraj": kraj,
        "translations": load_json(ROOT / pliki["tlumaczenia"]),
        "aspects": load_json(ROOT / pliki["aspekty"]),
        "manufacturers": load_json(ROOT / "config" / "manufacturers.json"),
        "szablony": wczytaj_szablony(settings, ROOT / kraj.get("katalog_szablonow", "templates")),
        "headers": read_headers(ROOT / pliki["naglowek"]),
        "vocab": load_json(ROOT / pliki["slownik"]),
    }
    cfg["warianty"] = ustawienia_wariantow(settings)
    if args.feed_file:
        feed, zrodlo_feedu = args.feed_file.read_bytes(), {"zrodlo": "plik lokalny", "odrzucone": []}
    else:
        feed, zrodlo_feedu = pobierz_feed(settings)
    if feed is None:
        output_dir.mkdir(parents=True, exist_ok=True)
        powody = "; ".join(f"{x['zrodlo']}: {x['powod']}" for x in zrodlo_feedu["odrzucone"]) \
            or "brak adresow - ustaw sekret FEED_URL (i FEED_URL_ZAPAS) w repo"
        raport_blad = {"generated_at_utc": datetime.now(timezone.utc).isoformat(),
                       "tryb": args.tryb, "kraj": kraj.get("kod"), "ok": False,
                       "zrodlo_feedu": zrodlo_feedu,
                       "blokady": ["zadne zrodlo danych nie zadzialalo - " + powody]}
        (output_dir / "generation-report.json").write_text(
            json.dumps(raport_blad, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(raport_blad, ensure_ascii=False, indent=2))
        return 2
    raport, zrodlo_raportu = wskaz_raport(settings, args.raport)
    extra: dict = {"zrodlo_raportu": zrodlo_raportu, "zrodlo_feedu": zrodlo_feedu}
    # --feed-file znaczy "dane podaje ja" - tak jak --nbp-rate. Bez --allegro-file
    # nie schodzimy po nic do sieci, zeby testy szly offline i szybko.
    offline = bool(args.feed_file) and not args.allegro_file
    # Wlaczone oferty wariantowe zastepuja feed Allegro: warianty RAM/dysk liczymy
    # sami, wiec ofert Allegro nie dociagamy i nie scalamy.
    if settings.get("allegro", {}).get("enabled") and not offline and not cfg["warianty"][0]:
        surowy, zrodlo = allegro.wybierz_zrodlo(settings["allegro"], ROOT, args.allegro_file)
        feed, raport_allegro = allegro.scal(feed, surowy, cfg)
        extra.update(raport_allegro)
        extra["zrodlo_allegro"] = zrodlo
    if args.gw_lista:
        settings.setdefault("gwarancja_rozszerzona", {})["lista_sku"] = str(args.gw_lista)
        settings["gwarancja_rozszerzona"]["enabled"] = True
    feed, raport_gw = gwarancja.dopnij(feed, cfg, ROOT, typ_z_feedu)
    extra.update(raport_gw)
    # Sufiks rynku na samym koncu - po Allegro i po GW24. Patrz dopnij_sufiks_sku().
    feed = dopnij_sufiks_sku(feed, kraj.get("sufiks_sku", ""))
    extra["kraj"] = kraj["kod"]
    if kraj.get("sufiks_sku"):
        extra["sufiks_sku"] = kraj["sufiks_sku"]
    try:
        nbp = ({"currency": "euro", "code": "EUR", "table": "A", "number": "TEST",
                "effective_date": "TEST", "rate": args.nbp_rate}
               if args.nbp_rate else fetch_nbp_rate(settings["nbp_url"]))
    except KursNbpNiedostepny as exc:
        output_dir.mkdir(parents=True, exist_ok=True)
        raport_blad = {"generated_at_utc": datetime.now(timezone.utc).isoformat(),
                       "tryb": args.tryb, "kraj": kraj.get("kod"), "ok": False,
                       "zrodlo_feedu": zrodlo_feedu,
                       "blokady": [f"kurs NBP niedostepny ({exc}) - uruchom przebieg jeszcze raz"]}
        (output_dir / "generation-report.json").write_text(
            json.dumps(raport_blad, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(raport_blad, ensure_ascii=False, indent=2))
        return 2
    report = generate(feed, nbp, cfg, output_dir, args.tryb, raport, extra)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 2
if __name__ == "__main__":
    sys.exit(main())
