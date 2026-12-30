# ✈️ TripMate Pro — Multi-Agent Travel Planner (LangGraph)

A travel planner built on the [TripMate-AI](https://github.com/entbappy/TripMate-AI-A-Multi-Agent-Travel-Planner-with-LangGraph)
idea, rebuilt as a real stateful multi-agent workflow:

- **Supervisor + four worker agents**: the `supervisor` node routes the request to the `flight_agent`, `hotel_agent`, `transport_agent` and `destination_agent` (places, events, weather, visa/safety tips) in parallel (fan-out / fan-in).
- **A deterministic Budget Critic loops the graph** when the picks exceed the budget. The total includes the **selected transport mode** (flight + road transfer, train, bus or cab) plus the hotel, not just flight + hotel.
- **A human picks the transport mode, flight and hotel before the itinerary is written** (LangGraph `interrupt()`). The chosen mode is passed back into the Budget Critic.
- **All transport modes**: flight, train, bus and private cab, with the towns you pass through (OpenStreetMap roads), travel time, cost, an **embedded Leaflet/OpenStreetMap route map**, and the cheapest and fastest mode — like a Google Maps route summary. The bus engine is a deterministic hill/plain estimate. With `RAILCORE_KEY`, the train option shows the live outbound fare and seats; the experimental UpScrape bus scraper is opt-in (`LIVE_BUS_SCRAPER=1`). Live return legs are clearly labelled as estimated from the outbound fare.
- **Multi-stop routes**: e.g. `Delhi -> Rishikesh -> Mussoorie`; the road legs, map and itinerary include every stop.
- **Group-aware math**: `4 friends`, `couple`, `family of 4`, `family with 2 kids` → per-person transport, whole-cab splitting (cabs × ceil(travellers/4)), multi-room hotels, per-person budget share, and a **Best Value** transport pick.
- **In-trip live re-planner**: a forecast strip (OpenWeatherMap when a key is set, otherwise key-free Open-Meteo) with rain alerts and a one-click **Update Day N plan for rain** button that rewrites the itinerary with indoor cafés, museums and markets while keeping the approved prices.
- **Geo-clustered itinerary + pacing guardrail**: attractions are grouped into compact zones before writing (one zone per day, ≤3 stops, small day radius). If LLM text puts a stop from another day's zone on a day, the guardrail swaps in the clustered plan.
- **Real-time SSE streaming**: `POST /api/travel/stream` and `/resume/stream` stream each graph node as it finishes; the UI stepper and trace are driven by real graph events, not timers.
- **MCP-style tool registry**: tools (`flights.search`, `hotels.search`, `transport.search`, `weather.forecast`, `itinerary.geo_plan`, `places.attractions`, `events.search`) are registered with JSON schemas and served over JSON-RPC (`GET /api/tools`, `POST /api/mcp`: `initialize`, `tools/list`, `tools/call`).

It works **without any API keys** (demo mode: template writer + estimated prices), and
switches to **live Groq LLM + live SerpApi (Google Flights / Google Hotels) prices** when keys are set.

---

## UI preview

**Approval screen** — live agent progress stepper, parallel agent trace with timings, Budget Critic retry rounds, a segmented budget bar (blue transport, purple hotel, green buffer), transport/flight/hotel cards with Cheapest / Fastest / Best value pills, the embedded Leaflet/OpenStreetMap route map, a sticky summary bar with the live selected total, and one-click quick-try prompt chips (the Rishikesh & Mussoorie chip runs the multi-stop + budget-retry demo in one click). The request `Plan a 5-day trip from Delhi to Rishikesh and Mussoorie starting next Friday under ₹15,000` shows the retry loop, multi-stop route, transport mode in the budget and natural-language date parsing. These screenshots were captured in offline demo mode with `MOCK_LATENCY_MS=600` so the parallel timings are visible; the default latency is now `0`. The sticky summary bar is shown in page flow for the full-page screenshot; on the live page it stays fixed at the bottom while you pick options.

![TripMate approval screen with agent trace timings, budget critic retries, route map and transport cards](docs/screenshots/approval.jpg)

**Final itinerary** — the approved transport, flight and hotel are written into a day-by-day plan, dated from the parsed start date (Friday, 1 Jan 2027) and split across both stops. The itinerary renders as Day tabs with activity cards and Morning / Afternoon / Evening / Daily spend badges instead of one long markdown block; all days print together.

![TripMate final travel plan with parsed dates and multi-stop route](docs/screenshots/result.jpg)

---

## What changed vs. TripMate-AI

| Problem in the original | Upgrade in TripMate Pro |
| --- | --- |
| Static pipeline: `Flight → Hotel → Itinerary → Final` | **Parallel fan-out**: `parse_request → (flight_agent ‖ hotel_agent) → budget_critic`. The UI shows both agents' timings and the parallel saving. |
| No budget loop; no budget checks | **Budget Critic agent** with a **cyclic edge**: if the selected transport + hotel is over budget, it lowers price caps (`tighten`) and sends the flight and hotel agents back for cheaper options. When flight + hotel is over but a bus/train + hotel fits, the critic defaults to the cheapest viable transport mode instead of rejecting the trip. Retries are bounded (`MAX_BUDGET_RETRIES`, `MAX_TOTAL_LOOPS`) — no infinite loops. |
| No human review before the final plan | **Human-in-the-loop** via `interrupt()`: the graph pauses at `human_review`. The user can pick the **transport mode**, flight and hotel, **approve**, **ask for cheaper options**, or **change the budget**, then the itinerary is written. State survives restarts (SQLite checkpointer). |
| Flights had no prices (AviationStack status only), hotels were web-search snippets | **Priced options**: Google Flights + Google Hotels via SerpApi (live prices, optional). Offline fallback builds deterministic priced options so the graph always runs and is testable. |
| No guardrails | Input validation (budget, destination, days, origin ≠ destination, length limits), provider failure fallbacks, bounded loops, 404/409/422 API errors, LLM failure fallback to a template writer. |
| Postgres required to run | **SQLite** for checkpoints + trip history: zero setup, no server. |
| Basic page | Modern glass UI: live agent progress stepper driven by real SSE node events, one-click quick-try prompt chips, selectable transport/flight/hotel cards with Cheapest / Fastest / Best value pills and per-person shares, segmented budget bar with legend, sticky live-total summary bar, agent trace with per-step timings, Leaflet/OpenStreetMap route map, day-tab itinerary with activity badges, weather forecast strip + rain re-plan button, copy / download `.md` / print-to-PDF, and recent trips history. |
| Single-user fixed rates | **Group engine**: traveller count + persona parsed from text; flights and per-person modes scale by travellers; cab is priced per whole vehicle (ceil(travellers/4)); hotels use `ceil(travellers/2)` rooms; Budget Critic shows the per-person share and Best Value transport. |
| Static day-wise LLM text | **Geo clustering + pacing guardrail**: curated attraction coordinates are clustered into compact zones before writing; the LLM gets the zoned plan and violating text is replaced by the clustered template plan. |
| Pre-trip only | **In-trip re-planner**: weather alert on the forecast strip → one click rewrites rainy days indoors; approved flight/hotel/transport/budget stay the same. |
| Post-run trace only | **Real-time streaming**: graph node updates stream over SSE (`/api/travel/stream`, `/resume/stream`) into the UI stepper and trace. |
| Hardcoded tool wrappers | **MCP-style registry** with JSON schemas + JSON-RPC (`tools/list`, `tools/call`) at `/api/mcp`; a new tool plugs in via `ToolSpec`. |

---

## Graph architecture

```mermaid
flowchart TD
    START([START]) --> P[parse_request]
    P -->|invalid budget/destination| END([END])
    P -->|valid| S[supervisor]
    S --> F[flight_agent]
    S --> H[hotel_agent]
    S --> X[transport_agent]
    S --> D[destination_agent]
    F --> B[budget_critic]
    H --> B
    X -.->|first pass only| B
    D -.->|first pass only| B
    B -->|verdict = over & retries left| T[tighten caps]
    T -->|flight + hotel only| F
    T --> H
    B -->|within budget or retries exhausted| R[human_review · interrupt]
    R -->|approve| B
    R -->|cheaper / modify| T
    R -->|recheck new budget| B
    B -->|approved| I[itinerary_agent]
    I --> F2[final_agent]
    F2 --> END
```

### Supervisor: deterministic routing instead of an LLM supervisor

The `supervisor` node covers the Supervisor Agent box, but it is deterministic (no LLM
call). It reads the parsed trip and picks the worker list (`flight_agent`, `hotel_agent`,
`transport_agent`, `destination_agent`), and `route_after_supervisor` fans out to them
in parallel. `route_after_budget` loops on the Budget Critic verdict. Reason: fewer LLM
calls (lower latency and cost), predictable graph paths, and budget math that cannot be
changed by a model mistake. Human review with `interrupt()` is the only place where the
user changes the path.

### 1. Parallel execution

`route_after_parse` returns `["flight_agent", "hotel_agent", "transport_agent"]`, so
LangGraph runs the three nodes concurrently and joins them at `budget_critic` (each
agent writes its own state key, so no merge conflict). Each event stores `started_at` /
`finished_at` / `duration_ms`; `/api/travel` returns a `metrics` block comparing the
parallel time (`max(flight, hotel)`) with a serial sum. `MOCK_LATENCY_MS` defaults to
`0` (no fake sleep); the test `test_flight_and_hotel_agents_run_in_parallel_with_real_providers`
injects `300 ms` and checks the wall-clock overlap and saving. The README screenshots
used `600 ms` to make the timings visible.

### 2. Budget Critic agent (cyclic graph)

- Pure Python (`planning/budget.py`). The total depends on the transport mode:
  - `flight` mode: `flight.price + road transfer + hotel.total_price`.
  - `train` / `bus` / `cab` mode: `transport.total_cost + hotel.total_price`
    (the flight fare is not counted because the user is not flying).
  - No transport options: the old `flight.price + hotel.total_price` rule.
  - Verdicts: `comfortable` (≤ 85% of budget), `tight` (85–100%), `over` (> 100%).
- Default mode: flight when flight + hotel fits the budget. When flight + hotel is
  over budget, the critic picks the cheapest mode that fits with the hotel (for example
  a ₹1,200 bus on a ₹10,000 Rishikesh trip instead of a ₹9,000 flight). The user can
  change the mode on the approval screen; the chosen mode is passed back to the critic.
- When `over`, `tighten` sets new caps to 75% of the current recommended costs, loops
  back to **both** flight and hotel agents in parallel, and the critic re-checks. The
  flight cap is only lowered when the flight is in use. Example: a ₹1,00,000
  recommendation against an ₹80,000 budget becomes ₹63,000 after one round.
- `transport_agent` runs **once** on the first pass. Budget retries and "cheaper"
  rounds re-run only the flight and hotel agents; cached transport options and maps
  are reused by the critic, approval screen and final answer.
- The loop is capped by `MAX_BUDGET_RETRIES` (default 3) and `MAX_TOTAL_LOOPS`
  (default 6, includes user-requested cheaper rounds). When the cap is reached the
  graph stops looping, marks `cap_reached`, and asks the human instead.

### 3. Human-in-the-loop

`human_review` calls `interrupt(payload)` with the flight options, hotel options,
transport modes and the budget report. The API returns `status: "awaiting_approval"`
with the payload. `POST /api/travel/{thread_id}/resume` resumes the same thread with
`Command(resume=...)`:

| `action` | Effect |
| --- | --- |
| `approve` + `transport_id` / `flight_id` / `hotel_id` | Stores the selected options (unknown ids fall back to the top option), re-checks the budget with the selected transport mode, writes the itinerary, completes. |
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
  parser.py              free text -> TripRequest (budget, days, currency, route, multi-stop routes, dates)
  budget.py              deterministic budget verdicts (transport + hotel + flight) + money formatting
  writing.py             LLM prompts + template fallback writers (multi-stop aware)
tools/
  airports.py            city/country/IATA resolution (airportsdata + pycountry)
  flights.py             Google Flights offers (SerpApi) or deterministic priced estimates (group totals)
  hotels.py              Google Hotels offers (SerpApi) or deterministic priced estimates (rooms × nights)
  routes.py              flight/train/bus/cab modes, group pricing, OSRM/Nominatim roads, Leaflet map data
  live_transport.py      live train (RailCore) and optional experimental bus scraper (UpScrape) (opt-in keys)
  weather.py             day-wise forecast + rain alerts (OpenWeatherMap key or key-free Open-Meteo)
  destination.py         Destination Research: places (Google Places or curated), tips, weather/events summary
  events.py              News & Events API (Ticketmaster Discovery) with offline fallback
  clustering.py          curated attraction coordinates, geographic clusters, pacing plan + guardrail
  mcp.py                 MCP-style tool registry (JSON schemas, tools/list, tools/call)
  serpapi.py             tiny SerpApi client (urllib)
  llm.py                 Groq (langchain-groq) factory
storage.py               SQLite trip history
templates/index.html     single-page UI
static/style.css         responsive dark theme + print styles
static/app.js            fetch calls, approval cards (transport/flight/hotel), live totals, map, trace, history
tests/                   parser, budget, group, graph, API, stream, weather, clustering, MCP, routes, live transport tests (no keys, no network)
scripts/demo_flow.py     run the full graph in the terminal and print the trace
docs/screenshots/        UI screenshots used in this README (approval.jpg, result.jpg)
Dockerfile               production image (uvicorn on $PORT, health check)
render.yaml              Render Blueprint: free demo-mode Docker web service
.dockerignore            files excluded from the Docker build context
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

## Deploy (Docker / Render)

Run the demo mode in Docker:

```bash
docker build -t tripmate-pro .
docker run --rm -p 8000:8000 -e PORT=8000 tripmate-pro
```

Open <http://127.0.0.1:8000/>. The image sets `MOCK_LATENCY_MS=0`, stores
SQLite in `/app/data` (override with `TRIPMATE_DATA_DIR`) and exposes `/health`.

Deploy the free demo to Render:

1. Push this repo to GitHub.
2. In the Render dashboard choose **New → Blueprint** and pick the repo. `render.yaml`
   creates a free Docker web service named `tripmate-pro` with `MOCK_LATENCY_MS=0`,
   `ROUTE_LOOKUP_ONLINE=1`, `LIVE_BUS_SCRAPER=0`, data in `/tmp/tripmate-data` and
   health check `/health`.
3. Optionally add `GROQ_API_KEY`, `SERPAPI_KEY` and `RAILCORE_KEY` in the Render
   dashboard for live LLM/prices. Keep `LIVE_BUS_SCRAPER=0` unless you want the
   experimental paid bus scraper.

Blueprint shortcut after pushing: <https://render.com/deploy?repo=https://github.com/Himanshusinghjeena/multiAgentTraveler>.
Render free services sleep after idle time, and `/tmp` storage is ephemeral, so saved
trip history is only for the life of the instance.

### Environment variables

| Variable | Required | Purpose |
| --- | --- | --- |
| `GROQ_API_KEY` | no | Groq key for the itinerary + final agents. Free key: <https://console.groq.com/keys>. Without it the template writer is used. |
| `GROQ_MODEL` | no | Default `qwen/qwen3.8-27b`. Any chat model from your Groq account works (e.g. `openai/gpt-oss-120b`). |
| `GROQ_MAX_TOKENS` | no | Output token cap per LLM call. Default `1000`. Lower it if your Groq free tier returns 429 rate-limit errors. |
| `SERPAPI_KEY` | no | Live flight + hotel prices via Google Flights + Google Hotels. Free plan (250 searches/month, no card): <https://serpapi.com/users/sign_up> → API Key. Without it, estimated prices are generated. |
| `ROUTE_LOOKUP_ONLINE` | no | `1` (default): road distance, drive time, towns on the way and unknown Indian place names come from public OpenStreetMap routing/search (OSRM/Nominatim, no key, no quota). `0`: offline straight-line estimates and offline place matching (also turns off live train/bus lookups). |
| `RAILCORE_KEY` | no | Live Indian Railways fares and seat availability (outbound date, general quota) from RailCore: <https://railcore.tech/>. Free tier: 500 fare searches/month; seat availability needs the Starter plan. The return leg is labelled as estimated from the outbound fare. Without it, train costs are estimates. |
| `UPSCRAPE_API_KEY` | no | Key for the **experimental** live bus scraper (MakeMyTrip via UpScrape): <https://upscrape.com/>. First 100 credits free (1 credit per 10 results). Off unless `LIVE_BUS_SCRAPER=1`; the deterministic estimate is the primary bus engine. |
| `LIVE_BUS_SCRAPER` | no | `0` (default): use the deterministic hill/plain bus estimate. `1`: also try the paid third-party UpScrape bus scraper. |
| `DEFAULT_ORIGIN_IATA` | no | Used when the request has no origin. Default `DEL`. |
| `DEFAULT_CURRENCY`, `DEFAULT_DAYS` | no | Defaults when missing. `INR`, `5`. |
| `MAX_BUDGET_RETRIES`, `MAX_TOTAL_LOOPS` | no | Loop guardrails. `3`, `6`. |
| `MOCK_LATENCY_MS` | no | Optional simulated latency of the offline providers. Default `0` (off); the tests inject `300` ms to prove the parallel overlap. |
| `OPENWEATHER_API_KEY` | no | OpenWeatherMap key for the weather strip + rain re-planner (free tier, 5-day/3-hour forecast aggregated by day): <https://openweathermap.org/api>. Without it, the key-free Open-Meteo forecast API is used. |
| `WEATHER_LOOKUP_ONLINE` | no | `1` (default when `ROUTE_LOOKUP_ONLINE=1`): allow online weather lookups. `0`: hide weather and turn off the re-planner. |
| `WEATHER_RAIN_THRESHOLD` | no | Rain probability (%) that marks a day as a rain-risk alert. Default `50`. |
| `GOOGLE_PLACES_API_KEY` | no | Google Places API key for live attraction search in the Destination Research agent: <https://console.cloud.google.com/>. Without it the curated attraction list is used. |
| `TICKETMASTER_API_KEY` | no | Ticketmaster Discovery API key for live events and festivals on the trip dates: <https://developer.ticketmaster.com/>. Without it the events row shows an offline note. |
| `LANGCHAIN_TRACING_V2` | no | `true` turns on LangSmith tracing for every LangGraph node. No code change is needed. |
| `LANGCHAIN_API_KEY` | no | LangSmith API key: <https://smith.langchain.com/> → Settings → API Keys. Without it, tracing is off and the custom trace in the API/UI is still used. |
| `LANGCHAIN_PROJECT` | no | LangSmith project name. Example: `TripMate-Pro`. |
| `TRIPMATE_DATA_DIR` | no | Where SQLite files are written. Default `data/`. |

## Try it

Example requests (India first):

- `Plan a 4-day trip from Delhi to Munsiyari under ₹18,000`
- `Plan a 5-day trip from Delhi to Manali under ₹20,000`
- `Plan a 3-day weekend getaway from Delhi to Rishikesh under ₹10,000`
- `Plan a 5-day trip from Bengaluru to Munnar under ₹30,000`
- Multi-stop: `Plan a 5-day trip from Delhi to Rishikesh and Mussoorie under ₹40,000`, `Delhi -> Rishikesh -> Mussoorie`, `from Delhi to Mussoorie via Rishikesh`
- Group trips: `Plan a 4-day trip from Delhi to Manali for 4 friends under ₹60,000`, `Plan a 4-day trip from Delhi to Goa for a couple under ₹40,000`, `family of 4`, `family with 2 kids`
- International trips also work: `Plan a 5-day trip from Delhi to Tokyo under ₹80,000`

Supported input formats:

- Budget: `under ₹80,000`, `Rs 50000`, `2 lakhs`, `budget of $1200`, `1.5 crore`, `50k`
- Days: `5 days`, `3-day`, `two weeks`, `weekend` (default `DEFAULT_DAYS`)
- Route: `from Delhi to Manali`, `to Manali from Delhi`, `Munnar trip from Bengaluru`, `DEL to PGH`. Two-stop routes: `from Delhi to Rishikesh and Mussoorie`, `Delhi -> Rishikesh -> Mussoorie`, `from Delhi to Mussoorie via Rishikesh`, `Rishikesh & Mussoorie`. The final stop is the main destination (flight/hotel search); earlier stops are kept as stopovers in the road route, map and itinerary.
- Indian spots: about 180 popular Indian tourist places (hill stations, beaches, heritage towns, islands) are mapped to the nearest airport with scheduled flights. For example, `Munsiyari` and `Nainital` fly into Pantnagar (`PGH`), `Manali` into Kullu (`KUU`), `Rishikesh` into Dehradun (`DED`), `Leh` into `IXL`. Flights search the airport; hotels and the itinerary use the place name.
- Any other Indian place: with `ROUTE_LOOKUP_ONLINE=1`, an unlisted town, village or tourist spot is looked up on OpenStreetMap Nominatim and mapped to the nearest Indian airport. Old names and spellings such as `Banaras`, `Bombay` or `Kashi` also work this way; no alias table is needed. Small typos are tolerated offline for known names, and online the LLM (when `GROQ_API_KEY` is set) suggests the correct Indian place, which is then checked in the local tables or Nominatim. Unknown non-Indian names are still rejected.
- Dates: natural-language start dates work, e.g. `on 15 May`, `15th May 2027`, `May 15, 2027`, `2027-05-15`, `next Friday`, `this Friday`, `tomorrow`, `next month`, `this weekend`, `in 2 weeks`. Without a date, start = today + 30 days. End = start + nights (`days - 1`, minimum 1). A month/day without a year uses the next future occurrence (for example `15 May` asked in December means next May). Explicit past or invalid dates are rejected.

### API

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/` | Web UI |
| `POST` | `/api/travel` | Body `{ "message": "...", "thread_id"?: "..." }`. Returns `status: "awaiting_approval"` with `approval`, or `status: "completed"`. Invalid requests → `422` with `{ "success": false, "error": "..." }`. |
| `POST` | `/api/travel/stream` | Same body as `/api/travel`; Server-Sent Events: `{"type":"start"}`, `{"type":"node","node":"...","event":{...}}` for each graph node, then `{"type":"done","result":{...}}`. |
| `GET` | `/api/travel/{thread_id}` | Current state of a thread (`awaiting_approval` / `completed` / `error`). |
| `POST` | `/api/travel/{thread_id}/resume` | Body `{ "action": "approve", "transport_id": "...", "flight_id": "...", "hotel_id": "..." }` (transport/flight/hotel ids optional; unknown ids fall back to the top option). Unknown thread → `404`; not awaiting → `409`; invalid budget → `422`. |
| `POST` | `/api/travel/{thread_id}/resume/stream` | Same body as `/resume`, streamed over SSE. |
| `GET` | `/api/travel/{thread_id}/weather` | Day-wise forecast + rain alerts for the trip dates (`available: false` with a message when weather is off or the dates are beyond the forecast window). |
| `POST` | `/api/travel/{thread_id}/replan` | Body `{ "day"?: 0, "reason"?: "rain" }` on an approved plan. Rewrites the rainy day(s) with indoor stops and saves the updated plan under the same trip id. Not completed → `409`; no alert/forecast → `422`; unknown → `404`. |
| `GET` | `/api/tools` | MCP-style tool registry: names, descriptions and JSON input schemas. |
| `POST` | `/api/mcp` | JSON-RPC 2.0 (`initialize`, `ping`, `tools/list`, `tools/call`) for the registered travel tools. |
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

133 tests, no network and no API keys:

- `tests/test_parser.py` — budget/currency/day/route parsing, multi-stop routes, natural-language start dates (`next Friday`, `15 May`, `in 2 weeks`, etc.) and validation errors.
- `tests/test_budget.py` — verdict thresholds, missing options, transport-aware totals (bus replaces flight; flight mode adds only the road transfer), money formatting.
- `tests/test_graph.py` — parallel overlap + wall-clock check, automatic retry loop,
  loop caps, cheapest-viable transport default, user-selected transport mode passed to
  the critic, transport_agent running once across retries, approve / cheaper / recheck /
  unknown-id fallback, LLM injection and LLM-failure fallback, parse error short-circuit.
- `tests/test_api.py` — full HTTP flow with `TestClient`, history, 404/409/422.
- `tests/test_serpapi.py` — SerpApi client (key, params, errors), flight + hotel response parsing, cap on live prices, fallback to estimates, `/health` flag.
- `tests/test_routes.py` — all four modes, towns on the way, map points/markers, OSRM geometry parsing, multi-stop route and answer, cheapest/fastest flags, hill vs plain estimate rates, live fare merge, island/international rules, "How to Reach" section in the final answer.
- `tests/test_live_transport.py` — RailCore train fare + availability parsing, fare kept when availability fails, UpScrape bus parsing, outbound-only/return-estimated labels, bus scraper off by default, live data applied to options/markdown/summary, estimate fallback.
- `tests/test_stream.py` — SSE `/api/travel/stream` and `/resume/stream` node events, `human_review` pause event, final result, 422/404 guards.
- `tests/test_group.py` — group/persona/rooms parsing, flight × travellers, hotel rooms, bus per-person vs whole-cab split (1 cab for 4, 2 cabs for 5), Best Value flag, per-person budget share, approval group payload, solo unchanged.
- `tests/test_weather.py` — Open-Meteo aggregation + alerts (mocked HTTP), OpenWeatherMap provider with key, weather off mode, rain re-plan rewrites day 2 indoors and keeps prices, guard errors (not approved / no alert / forecast unavailable / missing thread), `/weather` and `/replan` API.
- `tests/test_clustering.py` — compact day zones (≤3 stops, small radius), multi-stop route order, unknown destination fallback, pacing validation, LLM guardrail swap to clustered plan, real attraction names in template itinerary.
- `tests/test_mcp.py` — `/api/tools` list, `initialize`/`tools/list`/`tools/call`, transport + geo tools, in-band tool errors, unknown method `-32601`, bad JSON 400.
- `tests/test_destination.py` — Destination Research agent (curated places, Google Places key + fallback), events tool (Ticketmaster + offline), supervisor routing, destination research in the final answer, LangSmith env setup.

## How to reach: transport modes

The `transport_agent` runs in parallel with the flight and hotel agents. For Indian
trips it builds four options and shows each one as route steps:

| Mode | How it is built |
| --- | --- |
| ✈️ Flight + road transfer | Fly to the nearest airport (live fare when SerpApi is set), then shared taxi/bus to the spot. |
| 🚆 Train + road transfer | Train to the nearest railhead (e.g. Kathgodam for Munsiyari, Aluva for Munnar), then shared taxi/bus. With `RAILCORE_KEY`: cheapest live train fare by class and live seat availability on the outbound date. |
| 🚌 Bus (road) | Direct bus route with the towns on the way. Primary engine: deterministic hill/plain per-km estimate. Only with `UPSCRAPE_API_KEY` **and** `LIVE_BUS_SCRAPER=1`: experimental cheapest live MakeMyTrip bus (operator, type, times), fare and seats left on the outbound date. |
| 🚗 Private cab | Door-to-door taxi, price for the whole cab (up to 4 people), round trip. |

Road distance, drive time and the towns you pass through come from OSRM
(OpenStreetMap). Railheads, per-km rates and train speed are estimates. Live train
fares/availability (RailCore) replace the estimates on the train card when the key is
set and `ROUTE_LOOKUP_ONLINE=1`. The bus scraper (UpScrape/MakeMyTrip) is off by
default and only runs with `LIVE_BUS_SCRAPER=1`; without it the deterministic
hill/plain bus estimate is used. Live fares and seats are for the **outbound date
only**; the round-trip cost shown is 2 × outbound one-way, and the UI tags it as
`return estimated from outbound` (seat counts are marked `outbound only`).

The approval screen shows all modes as selectable cards and draws the selected
mode's route on an embedded **Leaflet/OpenStreetMap map** (route points and markers
from OSRM/Nominatim; offline mode uses sampled straight-line points). The final answer
has a "How to Reach" section with the cheapest and fastest mode and Google Maps links.
The budget check uses the **selected transport mode** + hotel (flight fare is counted
only when the selected mode is flight). By default it uses the flight when flight +
hotel fits the budget, otherwise the cheapest mode that fits with the hotel; the user
can change the mode on the approval screen before approving.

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
- UpScrape (bus scraper) is experimental and off by default (`LIVE_BUS_SCRAPER=0`). One
  lookup asks for 10 results (1 credit) and picks the cheapest bus with seats left. If
  MakeMyTrip has no bus listed for the route/date, or the DOM changes, the deterministic
  estimate stays. Keep it off unless you accept the paid-credit and breakage risk.
- The Leaflet route map loads Leaflet and OSM tiles from CDNs, so the basemap needs
  internet access. Without it the map note says so; route points are still in the API.
- Multi-stop routes use the final stop for flight/hotel search; earlier stops are
  included in the road legs, map markers, cost estimate and itinerary, but hotel
  search and the flight booking are for the main destination only.
- Weather forecasts cover about 5 days (OpenWeatherMap free tier) or 16 days (Open-Meteo). Trips further ahead show no weather strip; check again closer to the trip. The re-planner only reacts to rain risk, not live transit delays (no reliable free delay feed).
- Geo clustering uses a curated attraction list with coordinates for 16 popular destinations (Rishikesh, Mussoorie, Manali, Munnar, Tokyo, Goa, Jaipur, Nainital, Shimla, Dharamshala, Udaipur, Varanasi, Agra, Delhi, Singapore, Dubai). Other destinations keep the generic template themes; the LLM prompt gets the zoned plan only when data exists.
- MCP tools are served in-process through the JSON-RPC endpoint; external MCP servers are not spawned by the app. Registering a new `ToolSpec` in `tools/mcp.py` is enough to add a tool.
- The re-planner updates the itinerary and final answer outside the checkpointed graph state and overwrites the saved trip record under the same trip id; the approved flight, hotel, transport and budget do not change.
- The UI is verified by API tests and a live server check; no browser automation is included.
