"""Regression checks for route parsing and the A2A integration."""

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient, ConnectError, MockTransport

import orchestrator
from agent_a2a import create_app
from agent_result import AgentResult, Status
from orchestrator_config import get_client
from subagent_client import LocalFunctionClient
from ui.agent_seam import FAILED, REAL, SeamClient
from ui.request_parse import complete_flight_request, parse_request


class TravelOrchestratorTests(unittest.IsolatedAsyncioTestCase):
    async def test_airport_code_shorthand_routes_directly_to_flights(self):
        for query in ("BOS to HKG", "Find flights BOS to HKG", "BOS→HKG"):
            with self.subTest(query=query):
                parsed = parse_request(query)
                self.assertEqual((parsed["_origin_place"], parsed["_destination_place"]), ("BOS", "HKG"))
                self.assertEqual((parsed["origin_country"], parsed["destination_country"]), ("USA", "Hong Kong"))
                with patch.object(orchestrator, "get_client", return_value=LocalFunctionClient(lambda task: task)) as factory:
                    result = await orchestrator.plan_trip(query)
                factory.assert_called_once_with("flights")
                self.assertEqual(result, f"=== Flights ===\n{query}")
        self.assertEqual(orchestrator.request_intent("USD to HKD"), "money_customs")

    async def test_destination_and_tipping_only_call_the_two_requested_agents(self):
        for query in ("Tell me about Cancun and give me the local tipping etiquette", "介绍一下坎昆和当地小费"):
            with self.subTest(query=query):
                with patch.object(orchestrator, "get_client", side_effect=lambda slot: LocalFunctionClient(lambda _: slot)) as factory:
                    result = await orchestrator.plan_trip(query)
                self.assertCountEqual([call.args[0] for call in factory.call_args_list], ["destination", "money_customs"])
                self.assertIn("=== Destination ===", result)
                self.assertIn("=== Money & Customs ===", result)
                trace = orchestrator.describe_route(query, parse_request(query), orchestrator.TripProgress())
                self.assertIn("**Planned agents**: Destination, Money & Customs", trace)
        self.assertEqual(orchestrator.request_intent("Tell me about tipping in Cancun"), "money_customs")

    async def test_chinese_itinerary_separates_places_from_duration(self):
        query = "帮我安排从波士顿到东京的五天行程"
        parsed = parse_request(query)
        self.assertEqual(
            (parsed["_origin_place"], parsed["_destination_place"], parsed["origin_country"], parsed["destination_country"]),
            ("波士顿", "东京", "USA", "Japan"),
        )
        requests = {}

        def client(slot):
            def answer(task):
                requests[slot] = task
                return f"Result for {slot}"

            return LocalFunctionClient(answer)

        settings = {"TRAVEL_UI_ENABLED_AGENTS": "destination,flights,money_customs", "TRAVEL_UI_ORCHESTRATOR": "deterministic"}
        with patch.dict(os.environ, settings), patch.object(orchestrator, "get_client", side_effect=client):
            await orchestrator.plan_trip(query)
        self.assertEqual(set(requests), {"destination", "money_customs", "flights"})
        self.assertIn("from USA to Japan", requests["money_customs"])
        self.assertEqual(requests["flights"], query)

    async def test_greetings_do_not_call_travel_agents(self):
        for query in ("Hello", "你好！"):
            with self.subTest(query=query), patch.object(orchestrator, "get_client") as factory:
                result = await orchestrator.plan_trip(query)
                factory.assert_not_called()
                self.assertNotIn("===", result)

    def test_resolves_route_in_either_order(self):
        cases = (
            "I want to fly from Boston to Cancún!",
            "Plan a week in Cancún from Boston in September.",
        )
        for text in cases:
            with self.subTest(text=text):
                parsed = parse_request(text)
                self.assertEqual(parsed["_origin_place"], "Boston")
                self.assertEqual(parsed["origin_country"], "USA")
                self.assertEqual(parsed["destination_country"], "Mexico")

    async def test_flights_receive_original_route_and_introductions_skip_money(self):
        calls = {}

        def recording_client(slot):
            async def answer(task):
                calls[slot] = task
                return f"Result for {slot}"

            return LocalFunctionClient(answer)

        trip = "Plan a trip from Boston to Cancun."
        with patch.object(orchestrator, "get_client", side_effect=recording_client):
            await orchestrator._plan_trip_fixed(trip, "USA", "Mexico")
            self.assertEqual(calls["flights"], trip)
            self.assertIn("from USA to Mexico", calls["money_customs"])
            calls.clear()
            await orchestrator.plan_trip("Tell me about Cancun", "USA", "Mexico")
            self.assertEqual(set(calls), {"destination"})

    async def test_destination_recommendations_stop_after_destination(self):
        for query in (
            "Recommend a warm beach city for a diving vacation.",
            "推荐一个适合潜水的海边城市",
        ):
            with self.subTest(query=query):
                reply = "Recommended Destination: Cancún"
                with patch.object(orchestrator, "get_client", return_value=LocalFunctionClient(lambda _: reply)) as factory:
                    answer = await orchestrator.plan_trip(query)
                factory.assert_called_once_with("destination")
                self.assertEqual(answer, f"=== Destination ===\n{reply}")
                trace = orchestrator.describe_route(query, parse_request(query), orchestrator.TripProgress())
                self.assertIn("Destination only", trace)
                self.assertNotIn("Flights", trace)

    async def test_manual_selection_overrides_automatic_intent(self):
        text = "Plan a trip from Boston to Cancun"
        for route in ("destination", "flights", "money_customs"):
            with self.subTest(route=route):
                client = LocalFunctionClient(lambda _: f"Result for {route}")
                with patch.object(orchestrator, "get_client", return_value=client) as factory:
                    result = await orchestrator.plan_trip(text, selected_route=route)
                factory.assert_called_once_with(route)
                self.assertIn(f"Result for {route}", result)

    async def test_manual_flights_interprets_a_bare_destination_and_resumes(self):
        route = "flights"
        original = orchestrator.prepare_request("Cancún", route)
        parsed = parse_request(original)
        self.assertEqual(parsed["_destination_place"], "Cancún")
        trace = orchestrator.describe_route(original, parsed, orchestrator.TripProgress(), selected_route=route)
        self.assertIn("Selected mode**: Flights", trace)
        self.assertIn("Flights after you provide the origin city", trace)
        progress = orchestrator.TripProgress()
        with patch.object(orchestrator, "get_client") as factory:
            result = await orchestrator.plan_trip(original, selected_route=route, progress=progress)
            self.assertEqual(result, "Which city or airport are you flying from?")
            self.assertEqual(result.status, Status.NEEDS_INPUT)
            factory.assert_not_called()
        completed = complete_flight_request(original, progress.missing_place, "Boston")
        with patch.object(orchestrator, "get_client", return_value=LocalFunctionClient(lambda task: task)) as factory:
            result = await orchestrator.plan_trip(completed, selected_route=route)
        factory.assert_called_once_with("flights")
        self.assertIn("Flying to Cancún", result)
        self.assertIn("Departing from Boston", result)

    async def test_manual_itinerary_overrides_destination_only_route(self):
        text = "Tell me about Cancun from Boston"
        settings = {
            "TRAVEL_UI_ENABLED_AGENTS": "destination,flights,money_customs",
            "TRAVEL_UI_ORCHESTRATOR": "agent",
        }
        with patch.dict(os.environ, settings):
            with patch.object(orchestrator, "get_client", return_value=LocalFunctionClient(lambda _: "Destination: Cancun")) as factory:
                await orchestrator.plan_trip(text, selected_route="itinerary")
        self.assertCountEqual([call.args[0] for call in factory.call_args_list], ["destination", "flights", "money_customs"])

    async def test_incomplete_itinerary_resumes_without_repeating_destination(self):
        settings = {
            "TRAVEL_UI_ENABLED_AGENTS": "destination,flights,money_customs",
            "TRAVEL_UI_ORCHESTRATOR": "deterministic",
        }
        requests = {}

        def client(slot):
            async def answer(task):
                requests.setdefault(slot, []).append(task)
                return "Recommended Destination: Cancún" if slot == "destination" else f"Result for {slot}"
            return LocalFunctionClient(answer)

        query = "帮我规划一个潜水旅行"
        progress = orchestrator.TripProgress()
        with patch.dict(os.environ, settings):
            with patch.object(orchestrator, "get_client", side_effect=client):
                first = await orchestrator.plan_trip(query, progress=progress)
                self.assertEqual(set(requests), {"destination"})
                self.assertEqual(progress.missing_place, "origin")
                self.assertIn("你从哪个城市或机场出发？", first)
                self.assertIn("after you provide a departure city", orchestrator.describe_route(query, parse_request(query), orchestrator.TripProgress()))

                completed = complete_flight_request(query, "origin", "Boston")
                resumed = orchestrator.TripProgress(destination_reply=progress.destination_reply)
                trace = orchestrator.describe_route(completed, parse_request(completed), resumed)
                self.assertIn("Money & Customs, Flights", trace)
                self.assertNotIn("Destination", trace)
                final = await orchestrator.plan_trip(completed, progress=resumed)
        self.assertEqual(len(requests["destination"]), 1)
        self.assertIn("Resolved destination: Cancún", requests["flights"][0])
        self.assertIn("from USA to Mexico", requests["money_customs"][0])
        self.assertIn("=== Destination ===\nRecommended Destination: Cancún", final)
        self.assertEqual(resumed.missing_place, "")

    async def test_flight_wording_routes_only_to_flights_in_either_mode(self):
        for mode in ("deterministic", "agent"):
            for query in ("Flights from Boston to Cancun", "Find flights from Boston to Cancun", "查从波士顿到坎昆的机票"):
                with self.subTest(mode=mode, query=query):
                    with patch.dict(os.environ, {"TRAVEL_UI_ORCHESTRATOR": mode}):
                        with patch.object(orchestrator, "get_client", return_value=LocalFunctionClient(lambda _: "Found a flight")) as factory:
                            result = await orchestrator.plan_trip(query)
                    factory.assert_called_once_with("flights")
                    self.assertEqual(result, "=== Flights ===\nFound a flight")

    async def test_missing_origin_can_be_completed_with_a_short_reply(self):
        query = "查去 Cancún 的航班"
        with patch.object(orchestrator, "get_client") as factory:
            self.assertEqual(await orchestrator.plan_trip(query), "你从哪个城市或机场出发？")
            factory.assert_not_called()

        merged = complete_flight_request(query, "origin", "波士顿")
        parsed = parse_request(merged)
        self.assertEqual(parsed["_origin_place"], "波士顿")
        self.assertEqual(parsed["_destination_place"], "Cancún")
        self.assertEqual(orchestrator.missing_flight_place(merged), "")
        self.assertEqual(complete_flight_request(query, "origin", "Tell me about Tokyo"), "")
        both = complete_flight_request("Find flights", "origin", "from Boston to Cancun")
        self.assertEqual(orchestrator.missing_flight_place(both), "")

    async def test_recommended_destination_reaches_downstream_agents(self):
        calls = {}

        def client(slot):
            async def answer(task):
                calls[slot] = task
                return {
                    "destination": "**Recommended Destination:** Cancún\nAlternatives Considered: Aruba",
                    "flights": "Cached fare: USD 350 per person.",
                }.get(slot, f"Result for {slot}")

            return LocalFunctionClient(answer)

        query = "Plan a trip from Boston to somewhere warm with a beach."
        with patch.dict(os.environ, {"TRAVEL_UI_ORCHESTRATOR": "deterministic", "TRAVEL_STANDALONE": "0"}):
            with patch.object(orchestrator, "get_client", side_effect=client):
                await orchestrator.plan_trip(query)
        for slot in ("flights", "restaurants", "activities", "budget"):
            self.assertIn("Resolved destination: Cancún", calls[slot])
        self.assertIn("from USA to Mexico", calls["money_customs"])

    async def test_unresolved_destination_does_not_trigger_other_agents(self):
        destination = "Retrieval Note: No strong match.\n**Question:** Which preference matters most?"
        client = LocalFunctionClient(lambda _: destination)
        with patch.dict(os.environ, {"TRAVEL_UI_ORCHESTRATOR": "deterministic"}):
            with patch.object(orchestrator, "get_client", return_value=client) as factory:
                result = await orchestrator.plan_trip("Plan a beach vacation somewhere warm")
        factory.assert_called_once_with("destination")
        self.assertEqual(result, f"=== Destination ===\n{destination}")

    async def test_missing_fare_preserves_results_without_a_budget_total(self):
        for flights in ("Not connected -- Flights did not run.", "No cached flight data found.", "Flights listed without prices."):
            with self.subTest(flights=flights):
                def client(slot):
                    return LocalFunctionClient(lambda _: flights if slot == "flights" else f"Result for {slot}")

                with patch.dict(os.environ, {"TRAVEL_UI_ORCHESTRATOR": "deterministic"}):
                    with patch.object(orchestrator, "get_client", side_effect=client) as factory:
                        result = await orchestrator.plan_trip("Plan a trip from Boston to Cancun")
                self.assertNotIn(unittest.mock.call("budget"), factory.call_args_list)
                self.assertIn("Incomplete: no airfare quote was available", result)
                self.assertIn(flights, result)
                self.assertIn("Result for destination", result)
                self.assertIn("Result for money_customs", result)

    async def test_reduced_local_profile_calls_and_shows_only_enabled_agents(self):
        def client(slot):
            return LocalFunctionClient(lambda _: f"Result for {slot}")

        settings = {
            "TRAVEL_UI_ENABLED_AGENTS": "destination,flights,money_customs",
            "TRAVEL_UI_ORCHESTRATOR": "deterministic",
        }
        with patch.dict(os.environ, settings):
            with patch.object(orchestrator, "get_client", side_effect=client) as factory:
                result = await orchestrator.plan_trip("Plan a trip from Boston to Cancun")
                self.assertCountEqual(
                    [call.args[0] for call in factory.call_args_list],
                    ["destination", "money_customs", "flights"],
                )
                for excluded in ("Restaurants", "Activities", "Budget"):
                    self.assertNotIn(f"=== {excluded} ===", result)
                factory.reset_mock()
                result = await orchestrator.plan_trip("What is the tipping etiquette for restaurant meals in France?")
                factory.assert_called_once_with("money_customs")
                self.assertEqual(result, "=== Money & Customs ===\nResult for money_customs")

    async def test_enabled_agents_route_through_their_own_agent_card_and_jsonrpc(self):
        for slot in ("flights", "destination", "money_customs"):
            with self.subTest(slot=slot):
                url = f"http://{slot.replace('_', '-')}.test/"
                app = create_app(slot, url, LocalFunctionClient(lambda task: f"{slot}: {task}"))
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url=url) as http:
                    card = await http.get("/.well-known/agent-card.json")
                self.assertEqual(card.json()["skills"][0]["id"], slot)
                with patch.dict(os.environ, {f"TRAVEL_{slot.upper()}_A2A_URL": url}):
                    with patch("httpx.AsyncClient", side_effect=lambda **kw: AsyncClient(transport=transport, **kw)):
                        result = await get_client(slot).call("Boston to Cancun")
                self.assertEqual(result, f"{slot}: Boston to Cancun")

    async def test_unreachable_a2a_surfaces_in_the_ui(self):
        async def unreachable(request):
            raise ConnectError("service unavailable", request=request)

        results = []

        async def on_done(slot, mode, task, reply, elapsed):
            results.append(mode)

        seam = SeamClient("flights", REAL, after=on_done)
        transport = MockTransport(unreachable)
        with patch.dict(os.environ, {"TRAVEL_FLIGHTS_A2A_URL": "http://flights.test/"}):
            with patch("httpx.AsyncClient", side_effect=lambda **kw: AsyncClient(transport=transport, **kw)):
                result = await seam.call("Boston to Cancun")
        self.assertEqual(results, [FAILED])
        self.assertIn("Not connected", result)
        self.assertEqual(result.status, Status.UNAVAILABLE)

    async def test_a2a_preserves_provider_failure_distinct_from_disconnection(self):
        url = "http://flights.test/"
        failure = AgentResult("Travelpayouts rejected the credentials (HTTP 401).", Status.AUTH_ERROR)
        transport = ASGITransport(app=create_app("flights", url, LocalFunctionClient(lambda _: failure)))
        with patch.dict(os.environ, {"TRAVEL_FLIGHTS_A2A_URL": url}):
            with patch("httpx.AsyncClient", side_effect=lambda **kw: AsyncClient(transport=transport, **kw)):
                result = await SeamClient("flights", REAL).call("Boston to Hong Kong")
        self.assertEqual(result.status, Status.AUTH_ERROR)
        self.assertEqual(result, failure)
        self.assertNotIn("Not connected", result)

    def test_fares_distinguish_empty_success_auth_error_and_verified_price(self):
        from requests import Response
        with patch.dict(os.environ, {}):
            import flights_agent as flights

        response = Response()
        response.url = "https://example.test/fares"
        with patch.object(flights, "TP_TOKEN", "placeholder"):
            with patch.object(flights.requests, "get", return_value=response) as get:
                response.status_code = 401
                reply = flights.search_flights("BOS", "HKG", "2026-12-20")
                self.assertEqual(reply.status, Status.AUTH_ERROR)
                self.assertNotIn("another date", reply)
                get.assert_called_once()
                response.status_code = 200
                with patch.object(response, "json", return_value={"success": True, "data": []}):
                    reply = flights.search_flights("BOS", "HKG", "2026-12")
                self.assertEqual(reply.status, Status.NO_DATA)
                self.assertIn("2026-12", reply)
                quoted = {"price": 410, "airline": "AA", "destination_airport": "HKG"}
                with patch.object(response, "json", return_value={"success": True, "data": [quoted]}):
                    reply = flights.search_flights("BOS", "HKG", "2026-12")
                result = flights._format_flight_result({"messages": [
                    SimpleNamespace(name="search_flights", content=str(reply), artifact=reply.metadata()),
                    SimpleNamespace(name=None, content="I think the fare is USD 99."),
                ]})
                self.assertEqual(result.fields["fares"], Status.OK)
                self.assertIn("USD 410", result)
                self.assertNotIn("USD 99", result)

    def test_money_preserves_verified_rate_when_customs_are_missing(self):
        money_path = Path(__file__).with_name("money&customs_agent")
        with patch.dict(os.environ, {"TRAVEL_LLM_PROVIDER": "local"}), patch.object(sys, "path", [str(money_path), *sys.path]):
            from money_customs_agent import _format_money_result

        result = _format_money_result("Exchange rate and tipping in Hong Kong", [
            {"tool": "get_exchange_rate", "output": {"found": True, "from": "USD", "to": "HKD", "rate": 7.8, "date": "2026-11-23"}},
            {"tool": "search_money_customs", "output": {"found": False, "country": "Hong Kong"}},
        ])
        self.assertEqual(result.status, Status.PARTIAL)
        self.assertEqual(result.fields, {"exchange_rate": Status.OK, "local_customs": Status.NO_DATA})
        self.assertIn("1 USD = 7.8 HKD", result)
        self.assertIn("No verified tipping", result)

    def test_destination_uses_verified_fields_and_limits_alternatives(self):
        with patch.dict(os.environ, {"TRAVEL_LLM_PROVIDER": "local"}):
            from destination_agent.destination_agent import _format_destination_result

        result = _format_destination_result({"messages": [
            SimpleNamespace(name="search_destinations", content={"candidates": [
                {"name": "Cancún", "travel_features": ["beaches"]}, {"name": "Aruba"},
                {"name": "Havana"}, {"name": "Prague"},
            ]}),
            SimpleNamespace(name="get_destination_info", content="Destination: Cancún\nBest Months: February\nPublic Holidays: unavailable."),
            SimpleNamespace(name=None, content="I think the user wants beaches.\nRecommended Destination: Cancún\nPublic Holidays: Invented holiday."),
        ]})
        self.assertEqual(result.status, Status.PARTIAL)
        self.assertEqual(result.fields["public_holidays"], Status.NO_DATA)
        self.assertIn("Alternatives Considered: Aruba, Havana", result)
        self.assertNotIn("I think", result)
        self.assertNotIn("Invented holiday", result)
