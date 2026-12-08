"""The three rules, combining with the model, and changing rules at runtime."""
from tests.conftest import idem, txn_body


async def score(client, headers, **body):
    resp = await client.post("/v1/transactions", json=txn_body(**body), headers={**headers, **idem()})
    assert resp.status_code == 201, resp.text
    return resp.json()


def fired(data):
    return [hit["rule"] for hit in data["rules_fired"]]


async def test_amount_above_threshold_goes_to_review(client, headers):
    data = await score(client, headers, amount="5000000.01")
    assert fired(data) == ["amount_threshold"]
    assert data["decision"] == "review"
    assert data["rules_fired"][0]["params"] == {"threshold": "5000000", "currency": "NGN"}


async def test_amount_exactly_at_threshold_does_not_fire(client, headers):
    data = await score(client, headers, amount="5000000.00")
    assert fired(data) == []
    assert data["decision"] == "approve"


async def test_amount_rule_only_applies_to_its_currency(client, headers):
    data = await score(client, headers, amount="9000000", currency="USD")
    assert fired(data) == []


async def test_sixth_transaction_from_sender_in_window_goes_to_review(client, headers):
    for _ in range(5):
        assert fired(await score(client, headers)) == []
    sixth = await score(client, headers)
    assert fired(sixth) == ["sender_velocity"]
    assert sixth["decision"] == "review"
    # A different sender is not affected.
    assert fired(await score(client, headers, sender_account="5555555555")) == []


async def test_blocklisted_receiver_is_declined_even_if_model_approves(client, headers, model):
    model.decision = "approve"
    resp = await client.post("/v1/blocklist", json={"account": "9876543210", "reason": "mule"}, headers=headers)
    assert resp.status_code == 201
    data = await score(client, headers)
    assert fired(data) == ["receiver_blocklist"]
    assert data["decision"] == "decline"
    assert data["model"]["decision"] == "approve"


async def test_model_decline_beats_rules_review(client, headers, model):
    model.risk_score, model.decision = 0.95, "decline"
    data = await score(client, headers, amount="6000000")
    assert data["rules_decision"] == "review"
    assert data["decision"] == "decline"


async def test_rule_can_be_switched_off_at_runtime(client, headers):
    resp = await client.patch("/v1/rules/amount_threshold", json={"enabled": False}, headers=headers)
    assert resp.status_code == 200
    assert fired(await score(client, headers, amount="9000000")) == []


async def test_threshold_can_be_changed_at_runtime(client, headers):
    resp = await client.patch("/v1/rules/amount_threshold", json={"params": {"threshold": 100000}}, headers=headers)
    assert resp.json()["params"] == {"threshold": "100000", "currency": "NGN"}
    data = await score(client, headers, amount="250000")
    assert fired(data) == ["amount_threshold"]


async def test_rule_action_can_be_changed(client, headers):
    await client.patch("/v1/rules/sender_velocity", json={"action": "decline", "params": {"max_transactions": 1}},
                       headers=headers)
    await score(client, headers)
    assert (await score(client, headers))["decision"] == "decline"


async def test_invalid_rule_params_are_rejected(client, headers):
    resp = await client.patch("/v1/rules/sender_velocity", json={"params": {"window_minutes": -1}}, headers=headers)
    assert resp.status_code == 422
    resp = await client.patch("/v1/rules/sender_velocity", json={"params": {"bogus": 1}}, headers=headers)
    assert resp.status_code == 422
    resp = await client.patch("/v1/rules/nope", json={"enabled": False}, headers=headers)
    assert resp.status_code == 404


async def test_rules_fired_are_stored_for_later_explanation(client, headers):
    data = await score(client, headers, amount="7000000")
    # Change the rule afterwards: the stored explanation keeps the params that applied at the time.
    await client.patch("/v1/rules/amount_threshold", json={"params": {"threshold": 8000000}}, headers=headers)
    stored = (await client.get(f"/v1/transactions/{data['id']}", headers=headers)).json()
    assert stored["rules_fired"][0]["params"]["threshold"] == "5000000"
    assert "above" in stored["rules_fired"][0]["reason"]


async def test_rules_are_per_partner(client, headers):
    from tests.conftest import make_key
    other = await make_key(client)
    await client.patch("/v1/rules/amount_threshold", json={"enabled": False}, headers=headers)
    rules = (await client.get("/v1/rules", headers={"X-API-Key": other["api_key"]})).json()
    assert {r["name"]: r["enabled"] for r in rules}["amount_threshold"] is True