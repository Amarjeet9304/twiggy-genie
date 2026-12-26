import csv
import json

with open('restaurants.json', 'r', encoding='utf-8') as f:
  restaurants = json.load(f)

with open('dishes.csv', 'r', encoding='utf-8') as f:
  reader = csv.DictReader(f)
  dishes = list(reader)

restaurant_dishes = {}
for dish in dishes:
  r_id = dish['restaurant_id']
  if r_id not in restaurant_dishes:
    restaurant_dishes[r_id] = []
  restaurant_dishes[r_id].append(dish)

print(f'Loaded {len(restaurants)} restaurants and {len(dishes)} dishes.')
print(restaurant_dishes)