# Metalbox 0.1.31.0 • wersja do testów

## Start na jednym komputerze

1. Zamknij poprzednią wersję. Uruchom [MetalboxDev.exe](https://github.com/edwinkarolczyk/Metalbox/releases/download/dev-runner/MetalboxDev.exe) z dostępem do GitHuba. Runner ma własną numerację. Sprawdź w programie wersję 0.1.31.0.
2. Przy pierwszym uruchomieniu ustaw lokalne hasło i kliknij **Tryb testowy**. Dotychczasowe stanowiska lokalne zachowują bazę. Przed pierwszą migracją istniejącej bazy aplikacja tworzy kopię w `%LOCALAPPDATA%\Metalbox\dev\data\before-0.1.31.0.sqlite3`. Poprzednia wersja nie otworzy nowego schematu 20. Przy powrocie zachowaj bieżącą bazę oddzielnie i odtwórz kopię pod nazwą `metalbox-dev.sqlite3` po zamknięciu programu. Zmiany po wykonaniu kopii nie trafią do starej wersji.
3. Zacznij w profilu kierownika. Sprawdź panel testów aktualizacji. Do pilotażu używaj kopii planów i osobnych zleceń próbnych.

## Odbiór funkcji

| Ekran | Próba | Oczekiwany wynik |
| --- | --- | --- |
| Planista | Otwórz dwa pliki, sprawdź ZL i różnice, przygotuj podgląd. Dwuklik w pozycję bez symbolu pozwala ręcznie wskazać istniejącą kartę. | Przypisanie dotyczy jednej pozycji podglądu. Excel pozostaje bez zmian. Po zmianie źródła przygotuj nowy podgląd. |
| Zlecenia | Rozpocznij sesję na Laserze i powtórz publikację planu. | Rozpoczęta praca pozostaje chroniona. |
| Półprodukty | Przyjmij 100 sztuk, zarezerwuj 40 na ZL, zużyj 15, zwolnij 25. | Stan 85, wolne 85, rezerwacja 0. Historia obejmuje cztery ruchy. Rezerwacje są ręczne. |
| Dział | Zgłoś problem z pozycji. | Kierownik widzi go w Alertach i może go zamknąć. |
| Raporty → Akord | Zgłoś dobre sztuki, podziel między pracowników, wpisz stawki w groszach. Anuluj rozliczenie i wprowadź poprawne. | Jednej sztuki z tego samego zgłoszenia nie można przypisać dwa razy. CSV obejmuje całą historię. Anulowane wpisy mają zerową kwotę. |
| Wysyłki | Zaznacz ZL, wybierz pozycję po ostatniej operacji, wpisz ilość i numer WZ. Spróbuj ponowić wpis. | Zmieni się kolumna Wydano. Ten sam numer na tej pozycji zostanie odrzucony. Podgląd arkusza WYSYŁKI porównuje po kodzie całego ZL, bez automatycznego księgowania i bez dopasowania roku. |
| TV | Uruchom karuzelę, zmień interwał i wróć na pulpit. | Po zmianie ekranu odświeżanie TV się zatrzymuje. |

## Opcjonalny test LAN

Serwer jest osobnym programem uruchamianym z kodu. Wybierz zaufaną sieć testową i jeden komputer ze stałym adresem. Nie udostępniaj portu do Internetu. Rozpakuj źródła wersji na serwerze i otwórz terminal w katalogu programu. Poniższe polecenia wymagają Pythona 3.13 i przykładowego adresu zastąpionego adresem serwera.

```powershell
py -3.13 -m pip install cryptography
py -3.13 metalbox_server.py init --host 192.168.1.20 --name Kierownik
py -3.13 metalbox_server.py user --name Operator1 --role PRACOWNIK --department Laser
py -3.13 metalbox_server.py run --host 192.168.1.20
```

- Polecenia init i user wypisują osobne klucze kont. Zapisz je bezpiecznie. Serwer zakłada pustą bazę w katalogu `MetalboxServer` profilu użytkownika. Nie uruchamiaj dwóch serwerów na tej samej bazie.
- Przenieś zaufanym kanałem wyłącznie publiczny plik `server.crt` do `%LOCALAPPDATA%\Metalbox\config` na każdym kliencie. Plik `server.key` i baza kont zostają na serwerze. Dostęp do TCP 8743 ogranicz do komputerów testowych.
- W Ustawieniach wybierz **Połączenie / serwer**. Podaj ten sam adres IP i klucz, sprawdź połączenie, kliknij **Połącz LAN**. Przy zmianie ustawień uruchom klienta ponownie. Klucz wpisuje się przy starcie. Konfiguracje źródeł Excel pozostają lokalne. Podgląd i akceptację wykonuj na tym samym stanowisku kierownika.
- Załóż produkt i testowe ZL jako kierownik. W drugim kliencie wpisz wykonanie w dziale Laser. Odśwież ekran kierownika. Po utracie połączenia najpierw sprawdź historię operacji. Serwer mógł zapisać zmianę przed zerwaniem odpowiedzi.
- `py -3.13 metalbox_server.py backup` wykonuje kopię bazy operacyjnej z kontrolą integralności. Konta, certyfikat i klucz zabezpiecz osobno. `py -3.13 metalbox_server.py revoke --name Operator1` wycofuje dostęp. Ponowne utworzenie tej samej nazwy zmienia klucz.

## Granice pilotażu

Serwer ogranicza zapis pracownika do operacji jego działu. Część odczytów, w tym kolejki innych działów, jest wspólna. Lokalny test pozwala przełączać role. Nie używaj danych płacowych ani rzeczywistych danych osobowych. Przed wdrożeniem pozostają pełna izolacja uprawnień, Owner Admin z fizycznym RFID i PIN, podpisane licencje, odbiór dwóch rzeczywistych źródeł, zatwierdzenie zasad akordu i testy awarii na stanowiskach Windows. Ewidencja WZ nie wystawia dokumentu księgowego. Program nie realizuje jeszcze pełnej integracji z Warsztat-Menager.
