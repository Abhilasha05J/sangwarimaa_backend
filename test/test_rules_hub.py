import re, ast, types
from bpcr_rules import transport_options_complete as toc, birth_companion_done as bcd, financial_done as fd

# transport: legacy + new modes
assert toc({"government_ambulance": {"shared_with_family": True}}) == 1
assert toc({"private_ambulance": {"name": "A", "phone": "9999999999"}, "taxi_auto": {"name": "T", "phone": "8888888888"}}) == 2
assert toc({"family_neighbour_vehicle": {"owner_name": "R", "phone": ""}}) == 0
assert toc({"other": {"label": "Tractor", "phone": "7777777777"}}) == 1
# companions: new list + legacy single
assert bcd({"birth_companions": [{"who": "asha"}]}) is True
assert bcd({"birth_companions": [{"who": "other_family", "name": "S", "phone": ""}]}) is False
assert bcd({"birth_companions": [{"who": "other_family", "name": "S", "phone": "9"}, {"who": "husband"}]}) is True
assert bcd({"birth_companion": {"who": "husband"}}) is True       # legacy shape
assert bcd({}) is False
# money: bare Yes / legacy bool does not count, details do
assert fd({}, {"panch": True}) is False
assert fd({}, {"panch": {"selected": True}}) is False
assert fd({}, {"panch": {"selected": True, "name": "X", "phone": "9876543210"}}) is True
assert fd({"bank_savings": {"selected": True}}, {}) is True
assert fd({"family_saving": {"other_family": {"selected": True}}}, {}) is True
assert fd({"self_saving": True}, {}) is True
assert fd({"self_saving": False}, {}) is False

# hub helpers: pull the two pure functions out of bpcr_routes.py without importing FastAPI
src = open('bpcr_routes.py').read()
tree = ast.parse(src)
wanted = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("_dial", "_transport_contacts")]
mod = types.ModuleType("hub"); mod.re = re; mod.Optional = __import__("typing").Optional
exec(compile(ast.Module(body=wanted, type_ignores=[]), "hub", "exec"), mod.__dict__)
c = mod._transport_contacts({
  "private_ambulance": {"name": "Sharma Ambulance", "phone": "98765 43210"},
  "own_vehicle": {"type": "car", "driver_name": "Ramu", "driver_phone": "+91 98765 43210"},   # duplicate number
  "taxi_auto": {"name": "Auto Bhaiya", "phone": "12345"},                                      # too short -> skipped
  "other": {"label": "Tractor", "name": "Kalu", "phone": "7000000001"},
  "contact_person": {"name": "Sarpanch ji", "phone": "9000000002"},
})
print([ (x["kind"], x["phone"]) for x in c])
assert [x["kind"] for x in c] == ["private_ambulance", "other", "contact_person"]
assert mod._dial("+91 98765 43210") == "9876543210"
assert mod._dial("abc") is None
print("all passed")
