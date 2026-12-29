# ✈️ TripMate Pro — Multi-Agent Travel Planner (LangGraph)

A travel planner built on the [TripMate-AI](https://github.com/entbappy/TripMate-AI-A-Multi-Agent-Travel-Planner-with-LangGraph)
idea, rebuilt as a real stateful multi-agent workflow:

- **Flight + hotel + transport agents run in parallel** (fan-out / fan-in).
- **A deterministic Budget Critic loops the graph** when the picks exceed the budget.
- **A human approves the flight and hotel before the itinerary is written** (LangGraph `interrupt()`).
- **All transport modes**: flight, train, bus and private cab, with the towns you pass through (OpenStreetMap roads), travel time, cost, and the cheapest and fastest mode — like a Google Maps route summary. With `RAILCORE_KEY` / `UPSCRAPE_API_KEY`, train and bus options show **live fares and seat availability** for the outbound date.

It works **without any API keys** (demo mode: template writer + estimated prices), and
switches to **live Groq LLM + live SerpApi (Google Flights / Google Hotels) prices** when keys are set.

---

## UI preview

**Approval screen** — parallel agent trace with timings, Budget Critic retry rounds, flight/hotel cards and all transport modes. The request `Plan a 5-day trip from Delhi to Manali starting next Friday under ₹20,000` shows both the retry loop and natural-language date parsing.

![TripMate approval screen with agent trace timings, budget critic retries and transport cards](docs/screenshots/approval.png)

**Final itinerary** — the approved picks are written into a day-by-day plan, dated from the parsed start date (Friday, 1 Jan 2027).

![TripMate final travel plan with parsed dates](docs/screenshots/result.png)

---

## What changed vs. TripMate-AI

| Problem in the original | Upgrade in TripMate Pro |
| --- | --- |
| Static pipeline: `Flight → Hotel → Itinerary → Final` | **Parallel fan-out**: `parse_request → (flight_agent ‖ hotel_agent) → budget_critic`. The UI shows both agents' timings and the parallel saving. |
| No budget loop; no budget checks | **Budget Critic agent** with a **cyclic edge**: if `flight + hotel > budget`, it lowers price caps (`tighten`) and sends both agents back to search for cheaper options. Retries are bounded (`MAX_BUDGET_RETRIES`, `MAX_TOTAL_LOOPS`) — no infinite loops. |
| No human review before the final plan | **Human-in-the-loop** via `interrupt()`: the graph pauses at `human_review`. The user can **approve** selected options, **ask for cheaper options**, or **change the budget**, then the itinerary is written. State survives restarts (SQLite checkpointer). |
| Flights had no prices (AviationStack status only), hotels were web-search snippets | **Priced options**: Google Flights + Google Hotels via SerpApi (live prices, optional). Offline fallback builds deterministic priced options so the graph always runs and is testable. |
| No guardrails | Input validation (budget, destination, days, origin ≠ destination, length limits), provider failure fallbacks, bounded loops, 404/409/422 API errors, LLM failure fallback to a template writer. |
| Postgres required to run | **SQLite** for checkpoints + trip history: zero setup, no server. |
| Basic page | Approval UI with selectable flight/hotel cards, live budget total + meter, agent trace with per-step timings, markdown rendering, copy / download `.md` / print-to-PDF, recent trips history. |

---

## Graph architecture

```mermaid
flowchart TD
    START([START]) --> P[parse_request]
    P -->|invalid budget/destination| END([END])
    P -->|valid| F[flight_agent]
    P -->|valid| H[hotel_agent]
    P -->|valid| X[transport_agent]
    F --> B[budget_critic]
    H --> B
    X --> B
    B -->|verdict = over & retries left| T[tighten caps]
    T --> F
    T --> H
    B -->|within budget or retries exhausted| R[human_review · interrupt]
    R -->|approve| B
    R -->|cheaper / modify| T
    R -->|recheck new budget| B
    B -->|approved| I[itinerary_agent]
    I --> F2[final_agent]
    F2 --> END
```

### 1. Parallel execution

`route_after_parse` returns `["flight_agent", "hotel_agent"]`, so LangGraph runs both
nodes concurrently and joins them at `budget_critic` (each agent writes its own state
key, so no merge conflict). Each event stores `started_at` / `finished_at` /
`duration_ms`; `/api/travel` returns a `metrics` block comparing the parallel time
(`max(flight, hotel)`) with a serial sum. With the offline providers (`MOCK_LATENCY_MS=600`)
the flight + hotel stage takes ~0.6 s instead of ~1.2 s.

### 2. Budget Critic agent (cyclic graph)

- Pure Python (`planning/budget.py`): `total = flight.price + hotel.total_price`,
  verdict `comfortable` (≤ 85% of budget), `tight` (85–100%), `over` (> 100%).
- When `over`, `tighten` sets new caps to 75% of the current recommended costs, loops
  back to **both** agents in parallel, and the critic re-checks. Example: a ₹1,00,000
  recommendation against an ₹80,000 budget becomes ₹63,000 after one round.
- The loop is capped by `MAX_BUDGET_RETRIES` (default 3) and `MAX_TOTAL_LOOPS`
  (default 6, includes user-requested cheaper rounds). When the cap is reached the
  graph stops looping, marks `cap_reached`, and asks the human instead.

### 3. Human-in-the-loop

`human_review` calls `interrupt(payload)` with the flight options, hotel options and
the budget report. The API returns `status: "awaiting_approval"` with the payload.
`POST /api/travel/{thread_id}/resume` resumes the same thread with `Command(resume=...)`:

| `action` | Effect |
| --- | --- |
| `approve` + `flight_id` / `hotel_id` | Stores the selected options (unknown ids fall back to the top option), re-checks the budget on that exact pair, writes the itinerary, completes. |
| `cheaper` (alias `modify`) | Lowers the price caps from the current picks and loops back through the critic, then pauses for approval again. |
| `recheck` + `budget` | Changes the trip budget, resets the retry counter, re-runs the critic (and automatic retries if it is over). |

The paused thread is checkpointed in SQLite (`data/checkpoints.sqlite`), so approval
can happen after a restart.

---

## Project structure

```
app.py                   FastAPI app: routes, validation, error handling
backend.py               LangGraph state, nodes, conditional edges, checkpointer, run/resume helpers
config.py                env-driven configuration
planning/
  parser.py              free text -> TripRequest (budget, days, currency, route, dates)
  budget.py              deterministic budget verdicts + money formatting
  writing.py             LLM prompts + template fallback writers
tools/
  airports.py            city/country/IATA resolution (airportsdata + pycountry)
  flights.py             Google Flights offers (SerpApi) or deterministic priced estimates
  hotels.py              Google Hotels offers (SerpApi) or deterministic priced estimates
  routes.py              flight/train/bus/cab modes with road routes via OSRM + Nominatim (offline fallback)
  live_transport.py      live train (RailCore) and bus (UpScrape/MakeMyTrip) fares + seat availability (optional keys)
  serpapi.py             tiny SerpApi client (urllib)
  llm.py                 Groq (langchain-groq) factory
storage.py               SQLite trip history
templates/index.html     single-page UI
static/style.css         responsive dark theme + print styles
static/app.js            fetch calls, approval cards, live totals, trace, history
tests/                   parser, budget, graph, API tests (no keys, no network)
scripts/demo_flow.py     run the full graph in the terminal and print the trace
docs/screenshots/        UI screenshots used in this README
```

## Setup

```bash
cd multiAgentTraveler
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env               # optional: add keys, otherwise demo mode
uvicorn app:app --reload           # or: python app.py
```

Open <http://127.0.0.1:8000/>.

### Environment variables

| Variable | Required | Purpose |
| --- | --- | --- |
| `GROQ_API_KEY` | no | Groq key for the itinerary + final agents. Free key: <https://console.groq.com/keys>. Without it the template writer is used. |
| `GROQ_MODEL` | no | Default `qwen/qwen3.8-27b`. Any chat model from your Groq account works (e.g. `openai/gpt-oss-120b`). |
| `GROQ_MAX_TOKENS` | no | Output token cap per LLM call. Default `1000`. Lower it if your Groq free tier returns 429 rate-limit errors. |
| `SERPAPI_KEY` | no | Live flight + hotel prices via Google Flights + Google Hotels. Free plan (250 searches/month, no card): <https://serpapi.com/users/sign_up> → API Key. Without it, estimated prices are generated. |
| `ROUTE_LOOKUP_ONLINE` | no | `1` (default): road distance, drive time, towns on the way and unknown Indian place names come from public OpenStreetMap routing/search (OSRM/Nominatim, no key, no quota). `0`: offline straight-line estimates and offline place matching (also turns off live train/bus lookups). |
| `RAILCORE_KEY` | no | Live Indian Railways fares and seat availability (outbound date, general quota) from RailCore: <https://railcore.tech/>. Free tier: 500 fare searches/month; seat availability needs the Starter plan. Without it, train costs are estimates. |
| `UPSCRAPE_API_KEY` | no | Live bus fares and seats left from MakeMyTrip via UpScrape: <https://upscrape.com/>. First 100 credits free (1 credit per 10 results). Without it, bus costs are estimates. |
| `DEFAULT_ORIGIN_IATA` | no | Used when the request has no origin. Default `DEL`. |
| `DEFAULT_CURRENCY`, `DEFAULT_DAYS` | no | Defaults when missing. `INR`, `5`. |
| `MAX_BUDGET_RETRIES`, `MAX_TOTAL_LOOPS` | no | Loop guardrails. `3`, `6`. |
| `MOCK_LATENCY_MS` | no | Simulated latency of the offline providers (default `600`), so the parallel speed-up is visible. |
| `TRIPMATE_DATA_DIR` | no | Where SQLite files are written. Default `data/`. |

## Try it

Example requests (India first):

- `Plan a 4-day trip from Delhi to Munsiyari under ₹18,000`
- `Plan a 5-day trip from Delhi to Manali under ₹20,000`
- `Plan a 3-day weekend getaway from Delhi to Rishikesh under ₹10,000`
- `Plan a 5-day trip from Bengaluru to Munnar under ₹30,000`
- International trips also work: `Plan a 5-day trip from Delhi to Tokyo under ₹80,000`

Supported input formats:

- Budget: `under ₹80,000`, `Rs 50000`, `2 lakhs`, `budget of $1200`, `1.5 crore`, `50k`
- Days: `5 days`, `3-day`, `two weeks`, `weekend` (default `DEFAULT_DAYS`)
- Route: `from Delhi to Manali`, `to Manali from Delhi`, `Munnar trip from Bengaluru`, `DEL to PGH`
- Indian spots: about 180 popular Indian tourist places (hill stations, beaches, heritage towns, islands) are mapped to the nearest airport with scheduled flights. For example, `Munsiyari` and `Nainital` fly into Pantnagar (`PGH`), `Manali` into Kullu (`KUU`), `Rishikesh` into Dehradun (`DED`), `Leh` into `IXL`. Flights search the airport; hotels and the itinerary use the place name.
- Any other Indian place: with `ROUTE_LOOKUP_ONLINE=1`, an unlisted town, village or tourist spot is looked up on OpenStreetMap Nominatim and mapped to the nearest Indian airport. Old names and spellings such as `Banaras`, `Bombay` or `Kashi` also work this way; no alias table is needed. Small typos are tolerated offline for known names, and online the LLM (when `GROQ_API_KEY` is set) suggests the correct Indian place, which is then checked in the local tables or Nominatim. Unknown non-Indian names are still rejected.
- Dates: natural-language start dates work, e.g. `on 15 May`, `15th May 2027`, `May 15, 2027`, `2027-05-15`, `next Friday`, `this Friday`, `tomorrow`, `next month`, `this weekend`, `in 2 weeks`. Without a date, start = today + 30 days. End = start + nights (`days - 1`, minimum 1). A month/day without a year uses the next future occurrence (for example `15 May` asked in December means next May). Explicit past or invalid dates are rejected.

### API

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/` | Web UI |
| `POST` | `/api/travel` | Body `{ "message": "...", "thread_id"?: "..." }`. Returns `status: "awaiting_approval"` with `approval`, or `status: "completed"`. Invalid requests → `422` with `{ "success": false, "error": "..." }`. |
| `GET` | `/api/travel/{thread_id}` | Current state of a thread (`awaiting_approval` / `completed` / `error`). |
| `POST` | `/api/travel/{thread_id}/resume` | Body `{ "action": "approve", "flight_id": "...", "hotel_id": "..." }`. Unknown thread → `404`; not awaiting → `409`; invalid budget → `422`. |
| `GET` | `/api/trips` | Saved completed trips. |
| `GET` | `/api/trips/{id}` | One saved trip with full answer + trace. |
| `GET` | `/health` | Mode check (`llm_configured`, `live_prices`). |

## Demo without keys

```bash
python scripts/demo_flow.py "Plan a 5-day trip from Delhi to Tokyo under ₹1,50,000"
```

Prints each graph step with timings, the parallel speed-up numbers, the approval
payload, and the final Markdown answer.

## Tests

```bash
python -m pytest -q
```

89 tests, no network and no API keys:

- `tests/test_parser.py` — budget/currency/day/route parsing, natural-language start dates (`next Friday`, `15 May`, `in 2 weeks`, etc.) and validation errors.
- `tests/test_budget.py` — verdict thresholds, missing options, money formatting.
- `tests/test_graph.py` — parallel overlap + wall-clock check, automatic retry loop,
  loop caps, approve / cheaper / recheck / unknown-id fallback, LLM injection and
  LLM-failure fallback, parse error short-circuit.
- `tests/test_api.py` — full HTTP flow with `TestClient`, history, 404/409/422.
- `tests/test_serpapi.py` — SerpApi client (key, params, errors), flight + hotel response parsing, cap on live prices, fallback to estimates, `/health` flag.
- `tests/test_routes.py` — all four modes, towns on the way, cheapest/fastest flags, hill vs plain estimate rates, live fare merge, island/international rules, "How to Reach" section in the final answer.
- `tests/test_live_transport.py` — RailCore train fare + availability parsing, fare kept when availability fails, UpScrape bus parsing, live data applied to options/markdown/summary, estimate fallback.

## How to reach: transport modes

The `transport_agent` runs in parallel with the flight and hotel agents. For Indian
trips it builds four options and shows each one as route steps:

| Mode | How it is built |
| --- | --- |
| ✈️ Flight + road transfer | Fly to the nearest airport (live fare when SerpApi is set), then shared taxi/bus to the spot. |
| 🚆 Train + road transfer | Train to the nearest railhead (e.g. Kathgodam for Munsiyari, Aluva for Munnar), then shared taxi/bus. With `RAILCORE_KEY`: cheapest live train fare by class and live seat availability on the outbound date. |
| 🚌 Bus (road) | Direct bus route with the towns on the way. With `UPSCRAPE_API_KEY`: cheapest live MakeMyTrip bus (operator, type, times), fare and seats left on the outbound date. |
| 🚗 Private cab | Door-to-door taxi, price for the whole cab (up to 4 people), round trip. |

Road distance, drive time and the towns you pass through come from OSRM
(OpenStreetMap). Railheads, per-km rates and train speed are estimates. Live train
fares/availability (RailCore) and bus fares/availability (MakeMyTrip via UpScrape)
replace the estimates on the train and bus cards when their keys are set and
`ROUTE_LOOKUP_ONLINE=1`. Live fares are one-way for the outbound date; the round-trip
cost shown is 2 × one-way (the return train/bus is not checked). The approval screen
shows all modes as cards; the final answer has a "How to Reach" section with the
cheapest and fastest mode and Google Maps links. The budget check still uses
flight + hotel (the flight you select).

When no live bus or taxi fare is available (small towns, hill spots that MakeMyTrip
does not list), the estimate uses different rates for hills and plains. A road leg is
"hills" when its origin or destination is a hill place (`HILL_PLACES` in
`tools/routes.py`), otherwise "plains". Rates come from 2025-26 published fares and
are rounded averages:

| Estimate | Plains | Hills | Basis |
| --- | --- | --- | --- |
| 🚌 Bus (per person) | ₹3.40/km round trip (₹1.70 one way) | ₹5.40/km round trip (₹2.70 one way) | Plains: UPSRTC ordinary ₹1.30/km, MSRTC ordinary ~₹1.90/km, private AC ₹2.0-2.9/km. Hills: HP hill ordinary max ₹2.50/km, deluxe ₹3.10/km (May 2025 notification). |
| 🚕 Shared transfer (per person) | ₹4.00/km round trip (₹2.00 one way) | ₹9.00/km round trip (₹4.50 one way) | Local bus or shared jeep. Examples: NJP-Darjeeling shared jeep ₹450 for 72 km; Dehradun-Mussoorie shared ₹100-250. |
| 🚗 Private cab (whole cab) | ₹25/km of one-way distance (₹12.50/km both ways) | ₹34/km of one-way distance (₹17/km both ways) | Plains outstation sedan ₹10-15/km one way. Hill sedan ₹14-18/km one way (Uttarakhand 14-16, Himachal 15-18). Hill taxis often add a 250 km/day minimum, driver allowance and permits; those extras are not in the estimate. |

Examples with offline straight-line distance and no live data: Delhi to Agra (about
220 km) — bus about ₹760 round trip per person, whole cab about ₹5,600 (plain rates).
Delhi to Munsiyari (about 430 km straight line) — bus about ₹2,300 per person, whole cab
about ₹14,700 (hill rates). With OSRM road distance (longer than straight line) the
totals are higher; 2 × one-way for round trips.

Hill/plain is a fixed list (`HILL_PLACES`), so a small hill town not in the list gets
plain rates. The rates are rounded averages for planning, not quotes.

## Notes and limits

- Estimated prices in demo mode come from a deterministic formula (distance for flights,
  destination cost factor for hotels); they are labelled **estimate** in the UI and in
  the final answer. Add a `SERPAPI_KEY` for live Google Flights / Google Hotels prices.
- SerpApi free plan has 250 searches per month. One trip uses up to 2 searches
  (1 flight + 1 hotel) per search round. If the quota runs out, the app falls back
  to estimates.
- RailCore: one train lookup uses up to 4 requests (2 station searches, cached per
  process; 1 fare search; 1 availability check). Seat availability is available from
  the Starter plan; on the free tier the live fare still shows and the card says that
  availability needs Starter. RailCore is an independent API, not IRCTC.
- UpScrape: one bus lookup asks for 10 results (1 credit) and picks the cheapest bus
  with seats left. If MakeMyTrip has no bus listed for the route/date, the estimate stays.
- The UI is verified by API tests and a live server check; no browser automation is included.
