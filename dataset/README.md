# Dataset

GPS trips recorded by the team on a private bus between Thaliparamba and Cherupuzha (Kannur district, Kerala), July 2026, using a phone GPS logger. These trips were used to train and evaluate the V5 LSTM ETA model.

| File | Direction | Recorded by | Used for |
|---|---|---|---|
| `thaliparamba_to_cherupuzha_akash.csv` | Thaliparamba → Cherupuzha | Akash | training |
| `cherupuzha_to_thaliparamba_akash.csv` | Cherupuzha → Thaliparamba | Akash | training |
| `thaliparamba_to_cherupuzha_famil.csv` | Thaliparamba → Cherupuzha | Famil | training |
| `cherupuzha_to_thaliparamba_famil.csv` | Cherupuzha → Thaliparamba | Famil | validation |
| `thaliparamba_to_cherupuzha_joseph.csv` | Thaliparamba → Cherupuzha | Joseph | test |
| `cherupuzha_to_thaliparamba_joseph.csv` | Cherupuzha → Thaliparamba | Joseph | test |
| `bus_stops.txt` | | | list of stops on the route |

The stop coordinates used by the backend are in `backend/api/ml_models/bus_stops.csv`.
