import os
import json
import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'trackway.settings')
django.setup()

from rest_framework.test import APIClient
from api.models import Bus, Journey, Driver, User

client = APIClient()

for bus_id in [1, 2, 3]:
    username = f"driver{bus_id}"
    if not User.objects.filter(username=username).exists():
        User.objects.create_user(username, password='password123')
    u = User.objects.get(username=username)
    client.force_authenticate(user=u)

    # Deactivate existing journeys for this bus
    Journey.objects.filter(bus_id=bus_id).update(is_active=False)

    res_start = client.post('/api/journey/start/', {'bus_id': bus_id, 'latitude': 12.0369, 'longitude': 75.3600}, format='json')
    print(f"=== BUS {bus_id} START ===", res_start.status_code, res_start.json())
    client.logout()

    # Query bus list
    res_bus = client.get('/api/buses/')
    b_data = [b for b in res_bus.json() if b['id'] == bus_id][0]
    print(f"BUS {bus_id} STATE:")
    print(f"  bus_id={b_data['id']}")
    print(f"  journey_id={b_data.get('active_journey_id')}")
    print(f"  is_active={b_data.get('active_journey')}")
    print(f"  status={b_data.get('status')}")

    # Query latest GPS
    res_gps = client.get(f'/api/gps/latest/{bus_id}/')
    g_data = res_gps.json()
    print(f"LATEST GPS:")
    print(f"  bus_id={g_data.get('bus_id')}")
    print(f"  journey_id={g_data.get('journey_id')}")
    print(f"  active_journey={g_data.get('active_journey')}")
    print(f"  status={g_data.get('status')}")

    # Query ETA
    res_eta = client.get(f'/api/buses/{bus_id}/eta/')
    e_data = res_eta.json()
    print(f"ETA:")
    print(f"  bus_id={e_data.get('bus_id')}")
    print(f"  journey_id={e_data.get('journey_id')}")
    print(f"  active_journey={e_data.get('active_journey')}")
    print(f"  status={e_data.get('status')}\n")
