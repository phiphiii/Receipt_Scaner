# Skaner paragonów

Prototyp skanera paragonów na Raspberry Pi 4. Urządzenie samo wciąga wsunięty paragon,
fotografuje go fragmentami, skleja zdjęcia w jeden obraz, odczytuje tekst programem Tesseract
(OCR) i zapisuje pozycje zakupu w plikach CSV. Wyniki przegląda się i poprawia na stronie
internetowej urządzenia, która pokazuje też zestawienie wydatków według miesięcy i kategorii.
Wszystkie dane zostają lokalnie na karcie pamięci Raspberry Pi.

## Spis treści

- [Struktura repozytorium](#struktura-repozytorium)
- [Sprzęt](#sprzęt)
- [Wymagane oprogramowanie](#wymagane-oprogramowanie)
- [Przygotowanie Raspberry Pi i kamery](#przygotowanie-raspberry-pi-i-kamery)
- [Instalacja i uruchomienie](#instalacja-i-uruchomienie)
- [Praca na komputerze bez urządzenia](#praca-na-komputerze-bez-urządzenia)
- [Kalibracja](#kalibracja)
- [Zasady przy zmianach w kodzie](#zasady-przy-zmianach-w-kodzie)
- [Instrukcja użytkowania (skrócona)](#instrukcja-użytkowania-skrócona)

## Struktura repozytorium

| Ścieżka | Zawartość |
|---|---|
| `scanner.py` | program sterujący skanowaniem: czujnik IR, silnik krokowy, oświetlenie LED i kamera; po sesji uruchamia sklejanie i OCR |
| `stitch.py` | sklejanie klatek sesji w jeden obraz paragonu |
| `preprocess.py` | oczyszczanie pojedynczych klatek (kadrowanie papieru, wyrównanie jasności, binaryzacja, usuwanie przebitek) |
| `ocr.py` | odczyt sklejonego paragonu programem Tesseract (model `pol`) i zapis do CSV |
| `webapp.py` | strona internetowa urządzenia (Flask, port 8000) |
| `templates/`, `static/` | szablony HTML podstron i arkusz stylów |
| `receipt-web.service`, `install_web_service.sh` | usługa `systemd` uruchamiająca stronę przy starcie RPi i skrypt instalujący ją |
| `test_ocr.py` | test poprawności i czasu odczytu na zeskanowanych paragonach |
| `CamCali.py` | seria zdjęć z oświetleniem dla różnych położeń soczewki (dobór ostrości) |
| `FocusTest.py` | test autofocusa i zdjęcie w pełnej rozdzielczości sensora (16 MP) |
| `test.py` | wypisuje właściwości, kontrolki i tryby pracy kamery |
| `requirements.txt` | biblioteki Pythona |

Wszystkie programy leżą w głównym katalogu, bo importują się nawzajem (`scanner.py` po sesji
wywołuje `stitch.py` i `ocr.py`, a strona uruchamia `scanner.py`).

## Sprzęt

| Element | Podłączenie (numeracja BCM) |
|---|---|
| Silnik krokowy 28BYJ-48 + sterownik ULN2003 | zasilanie 5 V; IN1 = 17, IN2 = 27, IN3 = 22, IN4 = 23; 4096 półkroków na obrót wału |
| Odbiciowy czujnik IR (TCRT5000) | zasilanie **3,3 V** (przy 5 V wyjście czujnika mogłoby uszkodzić GPIO); sygnał na 24, stan wysoki = paragon |
| Pasek LED COB 5 V | plus z pinu 5 V RPi, masa przełączana modułem MOSFET (klucz po stronie masy) sterowanym z pinu 18 |
| Kamera z sensorem IMX519 | złącze CSI, obsługa przez `picamera2`; ostrość ustawiana ręcznie (ok. 6 cm od paragonu) |

Numery pinów są stałymi `STEPPER_PINS`, `IR_PIN` i `LED_PIN` na początku `scanner.py`.
Czułość czujnika IR ustawia się potencjometrem na jego module.

## Wymagane oprogramowanie

Na Raspberry Pi:

- Raspberry Pi OS z biblioteką `libcamera`,
- Git,
- Python 3 z bibliotekami z pakietów systemowych:
  ```bash
  sudo apt install python3-opencv python3-numpy python3-pil python3-picamera2 python3-rpi.gpio python3-flask
  ```
  `picamera2` i `RPi.GPIO` instaluj tylko z `apt`: wersje z `pip` nie współpracują
  z systemowymi sterownikami kamery i GPIO,
- Tesseract z modelem polskim (bez niego skaner zapisuje i skleja zdjęcia, ale ich nie odczytuje):
  ```bash
  sudo apt install tesseract-ocr tesseract-ocr-pol
  ```

Na komputerze (do pracy nad sklejaniem, OCR i stroną): Python 3,
`pip install -r requirements.txt` oraz Tesseract z modelem polskim
(macOS: `brew install tesseract tesseract-lang`).

## Przygotowanie Raspberry Pi i kamery

Kamera IMX519 nie jest wykrywana automatycznie. W pliku `/boot/firmware/config.txt` ustaw:

```ini
camera_auto_detect=0
dtoverlay=imx519
```

Po ponownym uruchomieniu RPi sprawdź kamerę poleceniem `python3 test.py`. Jeśli kamera nie
zostanie znaleziona, sprawdź orientację i osadzenie taśmy w złączu.

## Instalacja i uruchomienie

```bash
git clone https://github.com/phiphiii/Receipt_Scaner.git
cd Receipt_Scaner
./install_web_service.sh          # strona jako usługa systemd, startuje z systemem
```

Skrypt wypisze adres strony, `http://<adres RPi>:8000`. Logi strony:
`journalctl -u receipt-web.service -f`.

Skaner uruchamia się ze strony (zakładka **Skanowanie**) albo z konsoli:

```bash
python3 scanner.py                       # pętla: każdy wsunięty paragon to osobna sesja
python3 scanner.py --once                # jeden paragon i koniec programu
python3 scanner.py --once --wait-timeout 120   # czekaj na paragon najwyżej 120 s
```

Kody wyjścia: 0 OK, 2 brak paragonu, 3 paragon nie dojechał do kamery, 4 przerwano (SIGTERM).

Dane trafiają do `~/receipt_scanner/captures/session_RRRRMMDD_GGMMSS/`:

| Plik | Zawartość |
|---|---|
| `frame_NNNN.jpg` | kolejne zdjęcia paragonu |
| `czasy.csv` | czasy etapów sesji i liczba zdjęć |
| `stitched/receipt_gray.png`, `stitched/receipt_clean.png` | sklejony paragon (szary i czarno-biały) |
| `ocr/receipt.csv`, `ocr/receipt_summary.csv` | pozycje oraz nagłówek i sumy (średnik, przecinek dziesiętny, otwiera się w polskim Excelu) |
| `ocr/receipt_ocr.txt` | surowy tekst z Tesseracta |
| `ocr/wzorzec.csv`, `ocr/wzorzec_summary.csv` | wzorzec sprawdzony ręcznie na stronie (dla `test_ocr.py`) |
| `czytelnosc.txt` | ocena czytelności wydruku zapisana na stronie |

Katalog danych strony zmienia zmienna `RECEIPTS_DIR`, port zmienna `RECEIPTS_PORT`.

Aktualizacja kodu na RPi:

```bash
git pull
sudo systemctl restart receipt-web.service
```

Po zmianie w `ocr.py` nie trzeba skanować od nowa: przycisk **Odczytaj paragon ponownie** na
podstronie paragonu odczytuje zapisany obraz nową wersją programu.

## Praca na komputerze bez urządzenia

`stitch.py`, `ocr.py`, `preprocess.py`, `test_ocr.py` i `webapp.py` nie używają GPIO ani kamery,
więc działają na zwykłym komputerze z kopią katalogu sesji z RPi:

```bash
python3 stitch.py <katalog sesji> --debug                  # sklejanie + mapa pochodzenia fragmentów
python3 ocr.py <katalog sesji> -o <katalog wyniku> --text   # odczyt + surowy tekst wszystkich wariantów
RECEIPTS_DIR=<kopia captures> python3 webapp.py             # strona na http://localhost:8000
python3 test_ocr.py <kopia captures> --szczegoly            # test OCR względem wzorców
```

Skanowanie ze strony na komputerze nie zadziała (brak czujnika, silnika i kamery), reszta strony
działa jak na RPi.

`test_ocr.py` odczytuje ponownie paragony oznaczone na stronie jako sprawdzone i porównuje wynik
ze wzorcem (raport w `test_ocr_raport.csv`). Uruchom go przed zmianą w `ocr.py` i po niej:
gorszy wynik na którymkolwiek paragonie oznacza, że poprawka psuje inny układ paragonu.
Nie uruchamiaj kilku odczytów naraz: Tesseract zajmuje wszystkie rdzenie i kolejne odczyty
przekraczają limit czasu.

## Kalibracja

Parametry zależne od egzemplarza są stałymi na początku `scanner.py`, oznaczonymi komentarzem
`TO CALIBRATE`:

| Parametr | Jak dobrać |
|---|---|
| `LENS_POSITION` | `python3 CamCali.py` robi serię zdjęć dla różnych położeń soczewki w `~/receipt_scanner/focus_test/`; wpisz wartość z najostrzejszym tekstem (dla ok. 6 cm to ok. 16,7 dioptrii) |
| `EXPOSURE_TIME_US`, `ANALOGUE_GAIN` | papier jasny, nadruk nieprześwietlony |
| `PAPER_BRIGHTNESS_MIN` | próg między jasnością papieru a tłem za paragonem |
| `INITIAL_FEED_STEPS` | odległość od czujnika IR do kadru kamery |
| `STEPS_PER_CHUNK` | przesuw między zdjęciami; mniejszy niż wysokość kadru, żeby klatki się nakładały |
| `TAIL_CHUNKS_AFTER_LOSS` | ok. `INITIAL_FEED_STEPS / STEPS_PER_CHUNK` |
| `EJECT_STEPS` | paragon po sesji ma w całości opuścić prowadnicę |

`STEP_DELAY` nie schodzi poniżej ok. 0,001 s, bo silnik gubi kroki.

## Zasady przy zmianach w kodzie

- **Sterowanie sekwencyjne:** silnik nigdy nie pracuje jednocześnie z LED i kamerą. Równoczesna
  praca powodowała spadki napięcia (*Low voltage warning*) i nagrzewanie RPi, a zdjęcie w ruchu
  jest rozmyte.
- Kamera jest konfigurowana raz na starcie i przy każdym zdjęciu tylko włączana i wyłączana
  (nie twórz `Picamera2()` od nowa dla każdej klatki).
- Bloki `finally` zawsze wyłączają cewki silnika i LED, także po Ctrl+C i przerwaniu ze strony.
- `scanner.py` nie uruchomi się poza RPi; po zmianach sprawdź przynajmniej składnię
  (`python3 -m py_compile scanner.py`), a działanie przetestuj na urządzeniu.
- Docstringi i komentarze w kodzie po angielsku, komunikaty `print` po polsku, parametry jako
  stałe WIELKIMI LITERAMI na początku pliku z komentarzem i jednostką.

## Instrukcja użytkowania (skrócona)

1. Podłącz zasilanie RPi. Strona startuje sama; otwórz `http://<adres RPi>:8000` na komputerze
   lub telefonie w tej samej sieci lokalnej.
2. W zakładce **Skanowanie** kliknij **Skanuj paragon** i w ciągu 120 s wsuń paragon
   (szerokość do 80 mm, płaski, bez zagnieceń) **nadrukiem w dół**. Puść go, gdy rolki zaczną
   go wciągać, a po wysunięciu wyjmij go z drugiej strony.
3. Po sklejeniu i odczycie (zwykle kilkadziesiąt sekund) strona sama przejdzie do podstrony
   paragonu. Porównaj wynik z papierowym paragonem: najpierw wiersze podświetlone (najmniej pewny
   odczyt) i znacznik **do sprawdzenia** (suma pozycji różna od sumy z paragonu). Popraw pola,
   przypisz kategorie, wybierz czytelność druku i kliknij **Zapisz**.
4. Zestawienie wydatków według miesięcy i kategorii jest w zakładce **Paragony**.
5. Paragony usuwa się do zakładki **Kosz**, skąd można je przywrócić albo usunąć na stałe
   (tego nie da się cofnąć).

| Komunikat | Co zrobić |
|---|---|
| Nie wykryto paragonu w ciągu 120 s | włóż paragon i kliknij **Skanuj paragon** ponownie |
| Paragon nie dojechał do kamery | paragon się zaciął lub rolki się ślizgają; wyjmij go, wyprostuj i zeskanuj ponownie |
| Zdjęcia zapisane, ale sklejanie lub OCR się nie udały | szczegóły w logu skanowania na stronie |
| Skaner zajęty | `scanner.py` działa już poza stroną (np. z konsoli); poczekaj na jego koniec |
| Skanowanie przerwane | paragon, który został w podajniku, wyjmij ręcznie |

**Bezpieczeństwo:** nie wkładaj palców ani innych przedmiotów do szczeliny w trakcie
skanowania, nie wyciągaj paragonu na siłę (najpierw **Przerwij skanowanie**) i nie odłączaj
zasilania w trakcie skanowania i odczytu.
