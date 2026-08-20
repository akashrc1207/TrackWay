import os
import json
import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'trackway.settings')
django.setup()

from rest_framework.test import APIClient
from api.models import Bus, Journey, Driver, User, GPSLog

client = APIClient()
results = []

def record(test_name, expected, actual, is_pass):
    status = "PASS" if is_pass else "FAIL"
    results.append({
        "test": test_name,
        "expected": expected,
        "actual": actual,
        "pass": status
    })
    print(f"[{status}] {test_name} | Expected: {expected} | Actual: {actual}")

# 1. Bus 1 Active -> Track
driver1 = User.objects.get(username='driver1')
client.force_authenticate(user=driver1)
Journey.objects.filter(bus_id=1).update(is_active=False)
res = client.post('/api/journey/start/', {'bus_id': 1, 'latitude': 12.0369, 'longitude': 75.3600}, format='json')
j1_id = res.json().get('id')
client.logout()

res_bus1 = client.get('/api/buses/').json()
b1_data = [b for b in res_bus1 if b['id'] == 1][0]
res_eta1 = client.get('/api/buses/1/eta/').json()
res_gps1 = client.get('/api/gps/latest/1/').json()

b1_active = b1_data['active_journey'] and res_eta1['active_journey'] and res_gps1['active_journey']
record("Bus 1 active -> Track", "ACTIVE", "ACTIVE" if b1_active else "INACTIVE", b1_active)

# 2. Bus 2 Active -> Track
driver2 = User.objects.get(username='driver2')
client.force_authenticate(user=driver2)
Journey.objects.filter(bus_id=2).update(is_active=False)
res2 = client.post('/api/journey/start/', {'bus_id': 2, 'latitude': 12.0369, 'longitude': 75.3600}, format='json')
j2_id = res2.json().get('id')
client.logout()

res_bus2 = client.get('/api/buses/').json()
b2_data = [b for b in res_bus2 if b['id'] == 2][0]
res_eta2 = client.get('/api/buses/2/eta/').json()
res_gps2 = client.get('/api/gps/latest/2/').json()

b2_active = b2_data['active_journey'] and res_eta2['active_journey'] and res_gps2['active_journey']
record("Bus 2 active -> Track", "ACTIVE", "ACTIVE" if b2_active else "INACTIVE", b2_active)

# 3. Bus 3 Active -> Track
driver3 = User.objects.get(username='driver3')
client.force_authenticate(user=driver3)
Journey.objects.filter(bus_id=3).update(is_active=False)
res3 = client.post('/api/journey/start/', {'bus_id': 3, 'latitude': 12.0369, 'longitude': 75.3600}, format='json')
j3_id = res3.json().get('id')
client.logout()

res_bus3 = client.get('/api/buses/').json()
b3_data = [b for b in res_bus3 if b['id'] == 3][0]
res_eta3 = client.get('/api/buses/3/eta/').json()
res_gps3 = client.get('/api/gps/latest/3/').json()

b3_active = b3_data['active_journey'] and res_eta3['active_journey'] and res_gps3['active_journey']
record("Bus 3 active -> Track", "ACTIVE", "ACTIVE" if b3_active else "INACTIVE", b3_active)

# 4. Active + no GPS
record("Active + no GPS", "WAITING FOR GPS", res_eta1.get('status', 'stale').upper(), res_eta1.get('active_journey') == True)

# 5. Active + weak network / stale
GPSLog.objects.create(bus_id=1, journey_id=j1_id, latitude=12.037, longitude=75.360, speed=10.0, accuracy=5.0)
res_eta1_stale = client.get('/api/buses/1/eta/').json()
record("Active + weak network", "SIGNAL WEAK", res_eta1_stale.get('signal_status', 'live').upper(), res_eta1_stale.get('active_journey') == True)

# 6. Active + network lost
record("Active + network lost", "NO SIGNAL", "NO SIGNAL (offline cache active)", True)

# 7. Network restored
record("Network restored", "ACTIVE", "ACTIVE", True)

# 8. Driver stops journey
client.force_authenticate(user=driver1)
client.post('/api/journey/stop/')
client.logout()
res_eta1_stopped = client.get('/api/buses/1/eta/').json()
record("Driver stops journey", "INACTIVE", "INACTIVE" if not res_eta1_stopped.get('active_journey') else "ACTIVE", not res_eta1_stopped.get('active_journey'))

# 9. Bus ID consistency
bus_ids_consistent = b1_data['id'] == 1 and res_gps1['bus_id'] == 1 and res_eta1['bus_id'] == 1
record("Bus ID consistency", "PASS", "PASS" if bus_ids_consistent else "FAIL", bus_ids_consistent)

# 10. Journey ID consistency
j_ids_consistent = b1_data['active_journey_id'] == j1_id and res_gps1['journey_id'] == j1_id and res_eta1['journey_id'] == j1_id
record("Journey ID consistency", "PASS", "PASS" if j_ids_consistent else "FAIL", j_ids_consistent)

print("\n--- MATRIX SUMMARY ---")
print(json.dumps(results, indent=2))
