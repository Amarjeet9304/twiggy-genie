import json
import time
import requests

BASE = "http://127.0.0.1:5000"

with open("intents.json", "r", encoding="utf-8") as f:
    intents = json.load(f)[:25]

token = requests.post(f"{BASE}/api/eval/token", json={
    "diet": "veg",
    "allergens": ["peanut"],
    "city": "",
    "budget": 500
}).json()["token"]

headers = {"Authorization": f"Bearer {token}"}
latencies = []
passed = 0
total_tools = 0

for idx, item in enumerate(intents, 1):
    query = item.get("prompt") or item.get("intent") or item.get("text") or "spicy veg under 300"
    t0 = time.time()
    r = requests.post(f"{BASE}/api/chat", json={"message": query}, headers=headers)
    dt = (time.time() - t0) * 1000
    latencies.append(dt)
    data = r.json()
    tools = data.get("tool_calls", [])
    total_tools += len(tools)
    if r.status_code == 200 and data.get("reply"):
        passed += 1
    print(f"[{idx}/{len(intents)}] {dt:.1f}ms | tools={len(tools)} | {query[:45]}")

print("\n--- EVAL SUMMARY ---")
print(f"Task Success: {passed}/{len(intents)} ({passed/len(intents)*100:.1f}%)")
print(f"Avg Tool Calls: {total_tools/len(intents):.2f}")
print(f"Avg Latency: {sum(latencies)/len(latencies):.1f} ms")
