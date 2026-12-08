# TrackWay: deployment guide (v1.1)

Three double-click steps on the dev PC take you from "code on my PC" to
"live on the server + APK on phones".

| Step | What | How |
|---|---|---|
| 1 | Check everything | double-click **`verify_all.bat`** → wait → must say **ALL PASSED** |
| 2 | Update the server | double-click **`deploy_to_server.bat`** |
| 3 | Install the app | copy `trackway_app\build\app\outputs\flutter-apk\app-release.apk` to phones |

## 1. `verify_all.bat` (on the dev PC)

It runs, and writes the full output to `verify_report.txt`:

1. installs numpy / pandas / scikit-learn into `backend\venv` if missing (so
   the retraining tests can run; about 100 MB, only the first time)
2. `manage.py check` and `makemigrations --check`
3. `manage.py test api`: the API tests plus the retraining and ETA-range tests
4. `flutter pub get`, `flutter analyze`, `flutter test`
5. `flutter build apk --release`

If a step fails, open `verify_report.txt` and search for `[FAILED]`.

## 2. `deploy_to_server.bat`

It packs `backend\` **without** the database, venv, logs or model registry,
uploads it with your GCE SSH key, and runs `scripts/update_server.sh` on the
server. That script:

* finds the Python used by `trackway.service`
* `pip install -r requirements.txt` (installs only missing packages; Django
  is allowed to stay on 6.x)
* `migrate`, `collectstatic`, `check`
* `eta_model selftest`: runs every TensorFlow step of the weekly retraining
  on one simulated trip and changes nothing
* installs the weekly cron job (Sunday 02:00 IST) for the backend's owner
* restarts `trackway.service` and checks that the API answers

Server details are at the top of the `.bat` (key, `akash@34.14.132.119`,
`/home/akashchandranakd/TrackWay/backend`). Change them there if they differ.

Manual equivalent:

```bash
ssh -i C:\Users\akash\.ssh\google_compute_engine akash@34.14.132.119
cd /home/akashchandranakd/TrackWay/backend      # after copying new code in
sudo bash scripts/update_server.sh
```

### Optional server settings (environment variables)

Add these to the `[Service]` section of `trackway.service`
(`sudo systemctl edit trackway.service`), then restart:

```
Environment=DJANGO_SECRET_KEY=<long random string>
Environment=DJANGO_ALLOWED_HOSTS=34.14.132.119,34-14-132-119.sslip.io
```

Without them the old values are used, so nothing breaks. Driver logins use
DRF tokens stored in the database, so changing the secret key does not log
drivers out.

## 3. The APK

* A release build **hides the "Quick Demo Accounts" chips** (they show test
  passwords). Debug builds (`flutter run`) still show them.
* The Server Settings (gear) button stays, so you can point the app at another
  server during a demo.
* To build for another server without the gear:
  `flutter build apk --release --dart-define=BACKEND_URL=http://<ip>`

### Play Store signing (only if you publish)

The APK is signed with the debug key by default, which is fine for
installing directly on phones. To use your own key:

```
keytool -genkey -v -keystore D:\TrackWay\trackway-upload.jks -keyalg RSA -keysize 2048 -validity 10000 -alias upload
```

Then create `trackway_app\android\key.properties` (git-ignored):

```
storePassword=<password>
keyPassword=<password>
keyAlias=upload
storeFile=D:\\TrackWay\\trackway-upload.jks
```

For the Play Store you also need to change `applicationId` in
`android/app/build.gradle.kts` from `com.example.trackway_app` to something
of your own, e.g. `in.trackway.app`. Phones with the old build then install
it as a separate app.

## New drivers: sign-up and staying logged in

* On the Driver Login screen, **"New driver? Create an account"** opens the
  sign-up form: full name (optional), username, phone (optional), password,
  and a **driver code**.
* The driver code stops strangers from signing up as drivers and sending fake
  bus locations. Default: `TRACKWAY-DRIVER-2026` (not case-sensitive).
  **Change it** on the server by adding this to the `[Service]` section
  (`sudo systemctl edit trackway.service`), then
  `sudo systemctl restart trackway.service`:

  ```
  Environment=TRACKWAY_DRIVER_SIGNUP_CODE=YOUR-SECRET-CODE
  ```

  Set it to an empty value to turn sign-up off.
* Passwords must be at least 8 characters and not too simple (Django's normal
  password rules). There is a limit of 10 sign-up attempts per hour per network.
* **Keep me logged in** (on by default): the app remembers the driver's login
  token, not the password, and opens straight to bus selection, or to the
  running trip, until he taps **Log Out**.

## After deployment: weekly retraining and ETA ranges

* `python manage.py eta_model status` shows the active model and past runs.
* The first weekly run needs at least 3 new real trips in the week (with
  correct timestamps). Until then the current model simply stays.
* The first successful run also calibrates the **honest ETA ranges**. The app
  then shows e.g. "ETA 5–8 min" and "90% sure" on the next stop, instead of a
  single number. Before that, the app shows the single ETA as before.
* Demo without real data: see `backend/ML_RETRAINING.md` →
  `simulate_gps_journeys`.

## Not verified by Claude (needs your PC or the server)

The cloud workspace couldn't install Django, TensorFlow or Flutter, so these
were checked by careful reading and by the pure-Python tests only:

* the Django views/settings changes, and the Flutter/Gradle changes → covered
  by `verify_all.bat`
* the Keras training code → covered by `eta_model selftest` (it runs
  automatically during `deploy_to_server.bat`)
* the road test with the GPX route in both directions through Alakode
  (from the 2026-09-23 tracking fixes) → do it on the emulator
