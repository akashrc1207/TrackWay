# TrackWay mobile app (Flutter)

The passenger and driver app for TrackWay. One app has both modes: passengers track buses and see ETAs; drivers log in, pick a bus and broadcast GPS during a trip.

## Run

```bash
flutter pub get
flutter run --dart-define=BACKEND_URL=http://127.0.0.1:8000
```

Release APK:

```bash
flutter build apk --release --dart-define=BACKEND_URL=http://<server-address>
```

`BACKEND_URL` is read in `lib/config/api_constants.dart`.

## Code layout

| Folder | Contents |
|---|---|
| `lib/config/` | API address, app settings, theme |
| `lib/models/` | Bus, GPS location, route and stop models |
| `lib/screens/` | Home, search, live tracking, driver login/sign-up, driver dashboard |
| `lib/services/` | API client, GPS broadcast, offline GPS queue, tracking engine, ETA service |
| `lib/utils/` | Bearing and time helpers |
| `test/` | Widget and unit tests (`flutter test`) |

See the [main README](../README.md) for the backend, the ETA model and the full setup.
