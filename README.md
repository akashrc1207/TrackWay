# TrackWay

**AI-Powered Smart Bus Tracking and Intelligent ETA Prediction System**

Final-year project (Phase II), Department of CSE (AI & ML), A J Institute of Engineering and Technology, Mangalore. AY 2026-27, Team 14.

| | |
|---|---|
| Students | Akash R Chandran (4JK23CI009), Famil V (4JK23CI022), Joseph George (4JK23CI027) |
| Guide | Mr. Sharad Shandhi Ravi, Assistant Professor |
| GitHub | https://github.com/akashrc1207/TrackWay |

TrackWay shows passengers where a private bus is right now and when it will reach each stop. The driver's phone sends GPS to a Django server. An LSTM model trained on our own recorded trips predicts the arrival time at the next stops, and the passenger app shows the bus moving on the map with a stop list and ETA ranges. The pilot route is Thaliparamba to Cherupuzha (Kannur district, about 45 km, 36 stops).

---

## Features

**Passenger app**
- Live buses list, search by stop or route, nearby stops, saved routes
- Live map: bus marker on the real road, travelled part in green, remaining in grey
- Stop list that moves Next → At Stop → Departed in order
- ETA for every upcoming stop, shown as a range (for example "5–8 min") with a confidence label
- Signal status (LIVE / WEAK / LOST), speed, offline cache of the last known data

**Driver app**
- Driver sign-up (with a sign-up code) and login, "keep me logged in"
- Pick a bus, start and end a trip (a trip can only start within 150 m of a terminal)
- GPS broadcast every few seconds, with an offline queue that uploads points sent while there was no network

**Backend and AI**
- Django REST API with token login (JWT), journeys, GPS logs, routes, stops, buses
- V5 LSTM ETA model (Keras) on live GPS features, with an ExtraTrees route-level model as backup
- Journey state engine: map-matching to the route polyline, stop arrival/departure detection
- ETA ranges from split conformal calibration
- Weekly champion–challenger retraining: a new model only replaces the current one if it is clearly better on the newest trips; old versions can be rolled back

---

## Technology

| Layer | Technology |
|---|---|
| Mobile app | Flutter (Dart), flutter_map + OpenStreetMap, geolocator, dio, shared_preferences |
| Backend | Python, Django 5, Django REST Framework, SimpleJWT, SQLite (PostgreSQL in production) |
| AI / ML | TensorFlow / Keras (LSTM), scikit-learn (ExtraTrees), NumPy, pandas |
| Data | GPS trips recorded by the team on the Thaliparamba – Cherupuzha route (`dataset/`) |

---

## Project structure

```text
TrackWay/
├── backend/                     Django backend
│   ├── api/
│   │   ├── models.py            Route, Bus, BusStop, Driver, Journey, GPSLog
│   │   ├── views.py, urls.py    REST API
│   │   ├── services/            ETA service, journey state engine, ETA ranges, telemetry
│   │   ├── ml_models/           V5 LSTM, scaler, live predictor, road polyline, stops
│   │   ├── ml_pipeline/         weekly retraining (dataset, trainer, evaluation, registry)
│   │   └── management/commands/ seed_data, retrain_eta_model, eta_model, simulate_gps_journeys
│   ├── trackway/                settings and URLs
│   ├── scripts/                 server update and weekly retrain scripts
│   └── requirements.txt
├── trackway_app/                Flutter app (passenger + driver)
│   └── lib/
│       ├── config/              API URL, theme
│       ├── models/
│       ├── screens/             home, search, tracking, driver, login
│       └── services/            API, GPS broadcast, offline queue, tracking engine
├── dataset/                     recorded GPS trips (CSV) and bus stop list
├── verify_all.bat               run all checks and build the APK
└── DEPLOYMENT.md                cloud server deployment guide
```

---

## Running it

### Requirements
- Python 3.10 or newer
- Flutter SDK 3.x and Android SDK (adb)
- An Android phone (USB debugging on) and/or an Android emulator

### 1. Backend

```bash
cd backend
python -m venv venv
venv\Scripts\activate            # Windows
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_data       # buses, route and stops
python manage.py runserver 127.0.0.1:8000
```

Check it in a browser: http://127.0.0.1:8000/api/routes/

To use a phone connected by USB with a backend on the laptop, run `adb reverse tcp:8000 tcp:8000` so the phone can reach it at `127.0.0.1:8000`. For a cloud server, see `DEPLOYMENT.md`.

### 2. App

```bash
cd trackway_app
flutter pub get
flutter build apk --release --dart-define=BACKEND_URL=http://127.0.0.1:8000
adb install -r build/app/outputs/flutter-apk/app-release.apk
```

Or run it directly with `flutter run --dart-define=BACKEND_URL=http://127.0.0.1:8000`.

New driver accounts can be created from the app ("New driver? Create an account") with the sign-up code set in `TRACKWAY_DRIVER_SIGNUP_CODE`.

### Tests

```bash
cd backend && python manage.py test api
cd trackway_app && flutter analyze && flutter test
```

`verify_all.bat` runs all of these and builds the release APK.

---

## Main API endpoints

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/routes/`, `/api/routes/<id>/details/` | Routes and their stops |
| GET | `/api/buses/`, `/api/buses/available/` | Buses |
| GET | `/api/search/` | Search buses by stop / route |
| POST | `/api/auth/register/`, `/api/auth/login/` | Driver sign-up and login |
| POST | `/api/journey/start/`, `/api/journey/stop/` | Start / end a trip |
| POST | `/api/gps/update/`, `/api/gps/upload_batch/` | Send GPS points |
| GET | `/api/gps/latest/<bus_id>/` | Latest position of a bus |
| GET | `/api/buses/<bus_id>/eta/` | ETAs for the upcoming stops |
| GET | `/api/ml/model-status/` | Which ETA model is active |

---

## ETA model retraining

```bash
python manage.py retrain_eta_model --dry-run     # see what would happen
python manage.py retrain_eta_model               # train challengers, promote only if better
python manage.py eta_model status                # active version
python manage.py eta_model rollback              # go back to the previous version
```

Details: `backend/ML_RETRAINING.md`.

---

## License

MIT. See [LICENSE](LICENSE).
