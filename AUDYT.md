# Metalbox 0.1.30.6 • audyt przed pilotażem

Punktem wyjścia był commit f67f8c9. Przegląd objął import, decyzje kierownika, publikację, podstawowe ekrany produkcji i testy automatyczne. Dane testowe trafiały do tymczasowych baz SQLite.

## Co sprawdzono

- Planista rozpoznaje układ z pustym nagłówkiem produktu pomiędzy numerem ZL i ilością, gdy pasują pozostałe kolumny i próbka danych. Pełny opis zostaje zachowany. Osobna kolumna RAL ma pierwszeństwo.
- Zmiana źródła, mapowania lub rozstrzygnięcia wymaga ponownego przygotowania wspólnego podglądu. Po aktualizacji sprawdź źródła i ponów wcześniejsze decyzje. Zmiana wersji parsera wymusza ponowne przeliczenie.
- Dwie testowe książki z trzema partiami tego samego symbolu przeszły przez akceptację i publikację do Lasera. Ponowna publikacja po rozpoczęciu sesji zachowała pozycje zlecenia.
- Raport opiera się na wpisach o dodaniu dobrych sztuk i zdarzeniach jakościowych. Sumuje operacje według czasu lokalnego stanowiska. CSV ma separator średnikowy oraz UTF-8 z BOM. Nie stanowi podstawy naliczania płac.
- Wysyłki wyliczają gotowość według ostatniej operacji wyrobu. Jednostki transportowe nie powielają ilości zleconej. Widok TV pobiera kolejki działów i zmienia stronę co wybrany interwał.

## Kolejność dalszych prac

| Priorytet | Obszar | Kryterium odbioru |
| --- | --- | --- |
| P0 | Dane i dostęp | Oddzielić dane demonstracyjne od produkcyjnych. Potwierdzić realne uprawnienia na serwerze i współbieżny zapis z dwóch stanowisk. Lokalna zmiana roli nie zabezpiecza danych. Sprawdzić odtworzenie kopii. |
| P0 | Dwa firmowe Excele | Na kopiach porównać ZL, terminy, ilości, RAL i pozycje bez symbolu z oryginałami. Dla takich pozycji identyczna nazwa w ramach ZL wymaga decyzji, warianty pisowni nadal wymagają kontroli. Przetestować zmianę kolejności partii i wycofanie wiersza w trakcie pracy. |
| P0 | Publikacja | W odrębnej bazie przejść od akceptacji do pracy dwóch działów, zerwać połączenie z udziałem, powtórzyć publikację i sprawdzić historię. Skan korzysta z rozmiaru i czasu modyfikacji, więc zmiana zachowująca oba parametry może pozostać niezauważona. |
| P1 | Hala | Uzupełnić zgłaszanie problemów, produkcję na zapas, rezerwacje i historię buforów. Ekran buforów zawiera przykładowe stany. |
| P1 | Logistyka | Podłączyć osobny arkusz wysyłek i rejestrację faktycznego wydania. Potwierdzić obsługę blokad jakościowych przed wydaniem. |
| P1 | Raportowanie | Uzgodnić reguły podziału wykonania brygady, korekty, akceptację i dostęp do stawek przed naliczaniem akordu. |
| P2 | Wdrożenie | Sprawdzić pakiet Windows, aktualizację i powrót do poprzedniej wersji. Przeprowadzić pilotaż równolegle z Excelem zgodnie z ROADMAP.md. |

## Powtórzenie testów

W środowisku z PySide6 w wersji z requirements.txt uruchomić `python -m unittest discover -s tests`. Testy interfejsu używają Qt offscreen. Odbiór stanowisk Windows i dwóch niezależnych firmowych źródeł pozostaje otwarty.
