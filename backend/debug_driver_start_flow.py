import os
import django
import json

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'trackway.settings')
django.setup()

from rest_framework.test import APIClient
from api.models import Bus, Journey, Driver, User, GPSLog

client = APIClient()

# 1. Login as driver1
driver1 = User.objects.get(username='driver1')
client.force_authenticate(user=driver1)

# 2. Start trip for Bus 1 (Nayana)
print("=== 1. STARTING TRIP FOR BUS 1 ===")
res_start = client.post('/api/journey/start/', {
    'bus_id': 1,
    'latitude': 12.03705,
    'longitude': 75.36034,
}, format='json')
print("START TRIP RESPONSE:", res_start.status_code, json.dumps(res_start.json(), indent=2))

client.logout()

# 3. Query passenger bus list
print("\n=== 2. PASSENGER GET /api/buses/ ===")
res_buses = client.get('/api/buses/').json()
bus1_info = [b for b in res_buses if b['id'] == 1][0]
print("BUS 1 SUMMARY:", json.dumps(bus1_info, indent=2))

# 4. Query GET /api/gps/latest/1/
print("\n=== 3. PASSENGER GET /api/gps/latest/1/ ===")
res_gps = client.get('/api/gps/latest/1/').json()
print("LATEST GPS RESPONSE:", json.dumps(res_gps, indent=2))

# 5. Query GET /api/buses/1/eta/
print("\n=== 4. PASSENGER GET /api/buses/1/eta/ ===")
res_eta = client.get('/api/buses/1/eta/').json()
print("ETA RESPONSE:", json.dumps(res_eta, indent=2))
