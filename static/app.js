/* TripMate Pro frontend — no build step, plain fetch + DOM. */
(function () {
    "use strict";

    const $ = (id) => document.getElementById(id);

    const state = {
        threadId: null,
        approval: null,
        selectedFlight: null,
        selectedHotel: null,
        selectedTransport: null,
        map: null,
        mapLayer: null,
        lastAnswer: "",
        busy: false,
        liveTrace: { thread_id: null, events: [] },
        maxStep: 1,
        weather: null,
    };

    const STEPPER_MESSAGES = {
        1: "Reading your request…",
        2: "Running flight, hotel and transport agents in parallel…",
        3: "Checking budget and planning retries…",
        4: "Final checks before your approval…",
    };

    const NODE_STEPS = {
        parse_request: 1,
        supervisor: 1,
        destination_agent: 2,
        flight_agent: 2,
        hotel_agent: 2,
        transport_agent: 2,
        tighten: 3,
        budget_critic: 3,
        human_review: 4,
        itinerary_agent: 4,
        final_agent: 4,
    };

    const AGENT_LABELS = {
        parse_request: "Parse request",
        supervisor: "Supervisor",
        destination_agent: "Destination agent",
        flight_agent: "Flight agent",
        hotel_agent: "Hotel agent",
        transport_agent: "Transport agent",
        budget_critic: "Budget critic",
        tighten: "Tighten caps",
        human_review: "Human review",
        itinerary_agent: "Itinerary agent",
        final_agent: "Final answer",
        weather_replan: "Weather re-planner",
    };

    /* ------------------------------------------------------------ helpers */

    function esc(value) {
        return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
            "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
        }[ch]));
    }

    function money(value, currency) {
        const amount = Number(value) || 0;
        const code = (currency || "USD").toUpperCase();
        try {
            return new Intl.NumberFormat(code === "INR" ? "en-IN" : "en-US", {
                style: "currency", currency: code, maximumFractionDigits: 0,
            }).format(amount);
        } catch (_) {
            return `${code} ${Math.round(amount).toLocaleString()}`;
        }
    }

    function stopsLabel(stops) {
        const count = Number(stops) || 0;
        if (count <= 0) return "non-stop";
        return count === 1 ? "1 stop" : `${count} stops`;
    }

    function setBusy(busy) {
        state.busy = busy;
        $("sendBtn").disabled = busy;
        $("btnLoader").classList.toggle("hidden", !busy);
        $("btnText").textContent = busy ? "Agents working…" : "Generate options";
        ["approveBtn", "cheaperBtn", "recheckBtn", "copyBtn", "downloadBtn", "stickyApproveBtn", "replanBtn"].forEach((id) => {
            const el = $(id);
            if (el) el.disabled = busy;
        });
        document.querySelectorAll(".chip[data-prompt]").forEach((chip) => {
            chip.disabled = busy;
        });
    }

    /* ------------------------------------------------------------ stepper */

    function paintStepper(activeStep, error) {
        document.querySelectorAll("#agentStepper .step").forEach((item) => {
            const stepNo = Number(item.dataset.step);
            const done = !error && stepNo < activeStep;
            item.classList.toggle("done", done);
            item.classList.toggle("active", !error && stepNo === activeStep);
            item.classList.toggle("error", !!error && stepNo === activeStep);
            const bullet = item.querySelector(".step-bullet");
            if (bullet) bullet.textContent = done ? "✓" : String(stepNo);
        });
    }

    function startStepper(kind) {
        const section = $("stepperSection");
        if (!section) return;
        section.classList.remove("hidden");
        const status = $("stepperStatus");
        state.maxStep = kind === "approve" ? 4 : kind === "resume" ? 3 : 1;
        paintStepper(state.maxStep);
        if (kind === "approve") {
            status.textContent = "Approved · writing your day-by-day plan…";
        } else if (kind === "resume") {
            status.textContent = STEPPER_MESSAGES[3];
        } else {
            status.textContent = STEPPER_MESSAGES[1];
        }
        state.liveTrace = { thread_id: state.threadId, events: [] };
    }

    function applyNodeEvent(payload, kind) {
        const event = payload.event || null;
        if (payload.thread_id) {
            state.threadId = payload.thread_id;
            state.liveTrace.thread_id = payload.thread_id;
        }
        if (event) state.liveTrace.events.push(event);
        renderTrace({ thread_id: state.threadId, events: state.liveTrace.events });
        const step = NODE_STEPS[payload.node] || 1;
        if (kind === "approve") {
            paintStepper(4);
        } else {
            state.maxStep = Math.max(state.maxStep || 1, step);
            paintStepper(state.maxStep);
        }
        const status = $("stepperStatus");
        if (status) {
            const label = AGENT_LABELS[payload.node] || payload.node;
            if (event && event.detail) {
                status.textContent = `${label}: ${event.detail}`;
            } else {
                status.textContent = STEPPER_MESSAGES[step] || "";
            }
        }
    }

    function finishStepper(kind) {
        const status = $("stepperStatus");
        if (kind === "error") {
            const active = document.querySelector("#agentStepper .step.active")
                || document.querySelectorAll("#agentStepper .step")[0];
            if (active) paintStepper(Number(active.dataset.step), true);
            if (status) status.textContent = "Stopped. Check the message below.";
            return;
        }
        paintStepper(5);
        if (status) {
            status.textContent = kind === "approval"
                ? "All agents finished · ready for your approval"
                : "All agents finished";
        }
    }

    function hideStepper() {
        const section = $("stepperSection");
        if (section) section.classList.add("hidden");
    }

    function showError(message) {
        const box = $("errorBox");
        box.textContent = message;
        box.classList.remove("hidden");
        box.scrollIntoView({ behavior: "smooth", block: "center" });
    }

    function clearError() {
        const box = $("errorBox");
        box.classList.add("hidden");
        box.textContent = "";
    }

    async function api(path, options) {
        const response = await fetch(path, options || {});
        let data = null;
        try {
            data = await response.json();
        } catch (_) {
            data = null;
        }
        if (!response.ok || (data && data.success === false)) {
            throw new Error((data && data.error) || `Request failed (${response.status})`);
        }
        return data;
    }

    async function streamApi(path, body, onPayload) {
        const response = await fetch(path, {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
            body: JSON.stringify(body),
        });
        if (!response.ok || !response.body) {
            let data = null;
            try { data = await response.json(); } catch (_) { data = null; }
            throw new Error((data && data.error) || `Request failed (${response.status})`);
        }
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        const dispatch = (block) => {
            const dataLines = block.split("\n")
                .filter((line) => line.startsWith("data:"))
                .map((line) => line.slice(5).trim());
            if (!dataLines.length) return;
            let payload = null;
            try { payload = JSON.parse(dataLines.join("\n")); } catch (_) { return; }
            if (payload && onPayload) onPayload(payload);
        };
        try {
            while (true) {
                const { value, done } = await reader.read();
                if (done) break;
                buffer += decoder.decode(value, { stream: true });
                let index;
                while ((index = buffer.indexOf("\n\n")) >= 0) {
                    const block = buffer.slice(0, index);
                    buffer = buffer.slice(index + 2);
                    dispatch(block);
                }
            }
            if (buffer.trim()) dispatch(buffer);
        } finally {
            try { reader.releaseLock(); } catch (_) { /* ignore */ }
        }
    }

    async function runStream(path, body, stepperKind) {
        state.liveTrace = { thread_id: state.threadId, events: [] };
        let result = null;
        let streamError = null;
        await streamApi(path, body, (payload) => {
            if (payload.type === "start") {
                state.threadId = payload.thread_id || state.threadId;
            } else if (payload.type === "node") {
                applyNodeEvent(payload, stepperKind);
            } else if (payload.type === "done") {
                result = payload.result;
            } else if (payload.type === "error") {
                streamError = new Error(payload.error || "Planning failed.");
            }
        });
        if (streamError) throw streamError;
        if (!result) throw new Error("The stream ended without a result. Please try again.");
        return result;
    }

    function renderMarkdown(markdown) {
        if (window.marked && typeof window.marked.parse === "function") {
            try {
                return window.marked.parse(markdown || "");
            } catch (_) { /* fall through to plain text */ }
        }
        return `<pre class="raw-markdown">${esc(markdown || "")}</pre>`;
    }

    /* -------------------------------------------------------------- trace */

    function renderTrace(data) {
        const section = $("traceSection");
        const list = $("traceList");
        const events = data.events || [];
        if (!events.length) {
            section.classList.add("hidden");
            return;
        }
        const wasHidden = section.classList.contains("hidden");

        list.innerHTML = events.map((event) => {
            const round = Number(event.iteration) > 0
                ? `<span class="round-tag">R${Number(event.iteration) + 1}</span>`
                : "";
            const time = typeof event.duration_ms === "number" ? `${event.duration_ms} ms` : "";
            const status = esc(event.status || "done");
            return `<li class="trace-item">
                <span class="agent-name">${esc(AGENT_LABELS[event.agent] || event.agent)}${round}</span>
                <span class="trace-status ${status}">${status}</span>
                <span class="agent-detail">${esc(event.detail || "")}</span>
                <span class="agent-time">${time}</span>
            </li>`;
        }).join("");

        $("traceMeta").textContent = `Thread ${data.thread_id || "-"} · ${events.length} steps`;

        const metrics = data.metrics || {};
        const banner = $("parallelBanner");
        if (metrics.search_rounds > 0 && metrics.flight_hotel_serial_ms > 0) {
            banner.innerHTML = `
                <span class="stat">⚡ Parallel run <strong>${metrics.flight_hotel_parallel_ms} ms</strong></span>
                <span class="stat">Serial would be <strong>${metrics.flight_hotel_serial_ms} ms</strong></span>
                <span class="stat"><strong>${metrics.parallel_saving_pct}% faster</strong></span>
                <span class="stat">${metrics.search_rounds} round(s)</span>`;
            banner.classList.remove("hidden");
        } else {
            banner.classList.add("hidden");
        }
        section.classList.remove("hidden");
        if (wasHidden && window.innerWidth > 860) section.open = true;
    }

    /* ----------------------------------------------------------- approval */

    function cheapestId(items, valueFn) {
        let bestId = null;
        let best = Infinity;
        (items || []).forEach((item) => {
            const value = Number(valueFn(item));
            if (Number.isFinite(value) && value > 0 && value < best) {
                best = value;
                bestId = item.id;
            }
        });
        return bestId;
    }

    function bestHotelValueId(hotels) {
        if (!hotels || hotels.length < 2) return null;
        const cheapest = hotels.find((hotel) => hotel.id === cheapestId(hotels, (item) => item.total_price));
        if (!cheapest) return null;
        const baseCost = Number(cheapest.total_price) || 0;
        const baseRating = Number(cheapest.rating) || Number(cheapest.stars) || 3;
        let bestId = null;
        let best = 0;
        hotels.forEach((hotel) => {
            if (hotel.id === cheapest.id) return;
            const cost = Number(hotel.total_price) || 0;
            const rating = Number(hotel.rating) || Number(hotel.stars) || baseRating;
            const extraCost = cost - baseCost;
            const extraRating = rating - baseRating;
            if (extraCost <= 0 || extraRating <= 0) return;
            const score = extraRating / extraCost;
            if (score > best) {
                best = score;
                bestId = hotel.id;
            }
        });
        return bestId;
    }

    function bestTransportValueId(transports) {
        if (!transports || transports.length < 2) return null;
        const costs = transports.map((option) => Number(option.total_cost) || 0).filter((cost) => cost > 0);
        if (!costs.length) return null;
        const minCost = Math.min(...costs);
        const durations = transports
            .map((option) => Number(option.total_duration_minutes) || 0)
            .filter((minutes) => minutes > 0);
        const minDuration = durations.length ? Math.min(...durations) : 0;
        let bestId = null;
        let best = Infinity;
        transports.forEach((option) => {
            const cost = Number(option.total_cost) || 0;
            if (cost <= 0) return;
            let score = cost / minCost;
            const minutes = Number(option.total_duration_minutes) || 0;
            if (minDuration > 0 && minutes > 0) score += (minutes / minDuration) * 0.8;
            if (score < best) {
                best = score;
                bestId = option.id;
            }
        });
        return bestId;
    }

    function flightCard(option, flights) {
        const tags = [];
        if (option.id === cheapestId(flights, (item) => item.price)) {
            tags.push(`<span class="tag cheapest">Cheapest</span>`);
        }
        if (option.tier) tags.push(`<span class="tag">${esc(option.tier)}</span>`);
        if (option.refundable) tags.push(`<span class="tag">Refundable</span>`);
        tags.push(option.source !== "estimate"
            ? `<span class="tag live">live price</span>`
            : `<span class="tag estimate">estimate</span>`);
        const checked = option.id === state.selectedFlight;
        return `<label class="option-card ${checked ? "selected" : ""}">
            <input type="radio" name="flightOpt" value="${esc(option.id)}" ${checked ? "checked" : ""} />
            <div class="option-title">${esc(option.airline)} · ${esc(option.flight_number)}</div>
            <div class="option-sub">${esc(option.origin)} → ${esc(option.destination)} · ${esc(option.depart_time)}–${esc(option.arrive_time)} · ${esc(option.duration)} · ${stopsLabel(option.stops)}</div>
            <div class="option-price">${money(option.price, option.currency)} <span class="meta">round trip</span></div>
            <div class="option-tags">${tags.join("")}</div>
        </label>`;
    }

    function hotelCard(option, hotels) {
        const tags = [];
        if (option.id === cheapestId(hotels, (item) => item.total_price)) {
            tags.push(`<span class="tag cheapest">Cheapest</span>`);
        }
        if (option.id === bestHotelValueId(hotels)) {
            tags.push(`<span class="tag value">Best value</span>`);
        }
        if (option.tier) tags.push(`<span class="tag">${esc(option.tier)}</span>`);
        tags.push(option.source !== "estimate"
            ? `<span class="tag live">live price</span>`
            : `<span class="tag estimate">estimate</span>`);
        const bits = [];
        if (option.stars) bits.push(`${option.stars}-star`);
        if (option.rating) bits.push(`rating ${option.rating}/5`);
        if (option.area) bits.push(option.area);
        if (Number(option.rooms) > 1) bits.push(`${option.rooms} rooms`);
        const checked = option.id === state.selectedHotel;
        return `<label class="option-card ${checked ? "selected" : ""}">
            <input type="radio" name="hotelOpt" value="${esc(option.id)}" ${checked ? "checked" : ""} />
            <div class="option-title">${esc(option.name)}</div>
            <div class="option-sub">${esc(bits.join(" · "))}</div>
            <div class="option-price">${money(option.total_price, option.currency)} <span class="meta">for ${option.nights} nights · ${money(option.price_per_night, option.currency)}/night</span></div>
            <div class="option-tags">${tags.join("")}</div>
        </label>`;
    }

    function detailBlock(text, label) {
        if (!text) return "";
        if (String(text).length > 70) {
            return `<details class="more"><summary>${esc(label || "Details")}</summary><div class="more-body">${esc(text)}</div></details>`;
        }
        return `<div class="transport-detail">${esc(text)}</div>`;
    }

    function transportCard(option, transports) {
        const cur = (state.approval && state.approval.trip && state.approval.trip.currency) || "INR";
        const tags = [];
        if (option.cheapest) tags.push(`<span class="tag cheapest">Cheapest</span>`);
        if (option.fastest) tags.push(`<span class="tag fastest">Fastest</span>`);
        const bestValue = bestTransportValueId(transports);
        if ((bestValue && option.id === bestValue) || option.best_value) {
            tags.push(`<span class="tag value">Best value</span>`);
        }
        if (Number(option.travelers) > 1 && Number(option.per_person_cost)) {
            tags.push(`<span class="tag">${money(option.per_person_cost, cur)} / person</span>`);
        }
        const liveLeg = (option.legs || []).some((leg) => leg.live);
        if (liveLeg) tags.push(`<span class="tag live">live outbound fare</span>`);
        if ((option.legs || []).some((leg) => leg.return_estimated)) {
            tags.push(`<span class="tag estimate">return estimated from outbound</span>`);
        }
        const legs = (option.legs || []).map((leg) => {
            const via = (leg.via && leg.via.length)
                ? `<span class="transport-via">via ${esc(leg.via.join(", "))}</span>`
                : "";
            const cost = Number(leg.cost) ? `<span class="leg-cost">${money(leg.cost, cur)}</span>` : "";
            const availText = leg.availability
                ? `${leg.live ? "outbound only: " : ""}${leg.availability}`
                : "";
            const avail = availText
                ? `<span class="transport-avail ${/sold out|waitlist|regret|not available/i.test(availText) ? "warn" : ""}">${esc(availText)}</span>`
                : "";
            const meta = [];
            if (leg.duration) meta.push(`⏱ ${esc(leg.duration)}`);
            if (leg.distance_km) meta.push(`📍 ${esc(leg.distance_km)} km`);
            if (via) meta.push(via);
            return `<div class="transport-leg">
                <div class="leg-top">
                    <span class="leg-route">${esc(leg.icon || "")} ${esc(leg.from)} → ${esc(leg.to)}</span>
                    ${avail}
                    ${cost}
                </div>
                ${meta.length ? `<div class="leg-meta">${meta.join("")}</div>` : ""}
                ${detailBlock(leg.detail, "Estimate basis")}
            </div>`;
        }).join("");
        const maps = option.maps_url
            ? `<a href="${esc(option.maps_url)}" target="_blank" rel="noopener">Maps ↗</a>`
            : "";
        const note = option.note
            ? detailBlock(option.note, "Good to know")
            : "";
        const checked = option.id === state.selectedTransport;
        return `<label class="transport-card ${option.cheapest ? "cheapest" : ""} ${checked ? "selected" : ""}">
            <input class="transport-radio" type="radio" name="transportOpt" value="${esc(option.id)}" ${checked ? "checked" : ""} />
            <div class="transport-head">
                <span class="transport-title">${esc(option.icon || "")} ${esc(option.label || option.mode)}</span>
                <span class="transport-cost">${money(option.total_cost, cur)}<span class="meta">${esc(option.cost_basis || "")}</span></span>
            </div>
            <div class="option-tags">${tags.join("")}</div>
            <div class="transport-legs">${legs}</div>
            ${note}
            <div class="transport-foot"><span class="foot-note">Selected mode is used in the budget</span>${maps}</div>
        </label>`;
    }

    function syncSelectedCards(kind) {
        const selector = kind === "flight" ? 'input[name="flightOpt"]'
            : kind === "hotel" ? 'input[name="hotelOpt"]' : 'input[name="transportOpt"]';
        const cardSelector = kind === "transport" ? ".transport-card" : ".option-card";
        document.querySelectorAll(selector).forEach((input) => {
            const card = input.closest(cardSelector);
            if (card) card.classList.toggle("selected", input.checked);
        });
    }

    function hideSticky() {
        const sticky = $("stickySummary");
        if (sticky) sticky.classList.add("hidden", "tight", "over");
        document.body.classList.remove("has-sticky");
    }

    function updateTotals() {
        const approval = state.approval;
        if (!approval) return;
        const flights = approval.flights || [];
        const hotels = approval.hotels || [];
        const transports = approval.transports || [];
        const flight = flights.find((option) => option.id === state.selectedFlight) || null;
        const hotel = hotels.find((option) => option.id === state.selectedHotel) || null;
        const transport = transports.find((option) => option.id === state.selectedTransport) || null;
        const trip = approval.trip || {};
        const budget = Number(trip.budget) || 0;
        const currency = trip.currency || (flight && flight.currency) || "INR";
        const flightPrice = flight ? Number(flight.price) : 0;
        const hotelCost = hotel ? Number(hotel.total_price) : 0;
        const transportTotal = transport ? Number(transport.total_cost) || 0 : 0;
        const mode = transport ? transport.mode : "";
        const flightLegCost = transport ? (transport.legs || [])
            .filter((leg) => leg.mode === "flight")
            .reduce((sum, leg) => sum + (Number(leg.cost) || 0), 0) : 0;
        let flightInTotal = flightPrice;
        let transportInTotal = 0;
        if (transport && mode !== "flight") {
            flightInTotal = 0;
            transportInTotal = transportTotal;
        } else if (transport && mode === "flight") {
            transportInTotal = Math.max(transportTotal - flightLegCost, 0);
        }
        const total = flightInTotal + hotelCost + transportInTotal;
        const remaining = budget - total;
        const pct = budget > 0 ? (total / budget) * 100 : 0;

        let cls = "";
        let verdict = "Within budget";
        if (total > budget) {
            cls = "over";
            verdict = `Over budget by ${money(-remaining, currency)}`;
        } else if (pct > 85) {
            cls = "tight";
            verdict = `Tight · only ${money(remaining, currency)} left`;
        }
        const nights = hotel ? hotel.nights : (trip.nights || 0);
        const flightLabel = transport && mode && mode !== "flight" ? "Not used" : money(flightPrice, currency);
        const transportLabel = transport ? (transport.label || mode || "Transport") : "No mode";
        const transportMeta = transport && mode === "flight"
            ? "road transfer only"
            : (transport ? "round trip" : "not selected");

        const transportSpend = flightInTotal + transportInTotal;
        const scale = Math.max(budget, total, 1);
        const transportPct = (transportSpend / scale) * 100;
        const hotelPct = (hotelCost / scale) * 100;
        const bufferPct = total <= budget ? (Math.max(budget - total, 0) / scale) * 100 : 0;
        const overPct = total > budget ? ((total - budget) / scale) * 100 : 0;

        $("budgetSummary").innerHTML = `
            <div class="budget-cell">
                <div class="label">Budget</div>
                <div class="value">${money(budget, currency)}</div>
            </div>
            <div class="budget-cell">
                <div class="label">Flight</div>
                <div class="value">${flightLabel}</div>
            </div>
            <div class="budget-cell">
                <div class="label">Hotel · ${esc(nights)} night(s)</div>
                <div class="value">${money(hotelCost, currency)}</div>
            </div>
            <div class="budget-cell">
                <div class="label">Transport · ${esc(transportLabel)}</div>
                <div class="value">${money(transportInTotal, currency)}</div>
                <div class="meta">${esc(transportMeta)}</div>
            </div>
            <div class="budget-cell ${cls}">
                <div class="label">Total</div>
                <div class="value">${money(total, currency)}</div>
                <div class="meta">${esc(verdict)} · ${pct.toFixed(0)}% used</div>
            </div>
            <div class="budget-bar segmented ${cls}" style="grid-column: 1 / -1;" role="img" aria-label="Budget split: transport ${money(transportSpend, currency)}, hotel ${money(hotelCost, currency)}, remaining ${money(Math.max(remaining, 0), currency)}">
                ${transportPct > 0 ? `<div class="seg transport" style="width: ${transportPct.toFixed(2)}%"></div>` : ""}
                ${hotelPct > 0 ? `<div class="seg hotel" style="width: ${hotelPct.toFixed(2)}%"></div>` : ""}
                ${bufferPct > 0 ? `<div class="seg buffer" style="width: ${bufferPct.toFixed(2)}%"></div>` : ""}
                ${overPct > 0 ? `<div class="seg overflow" style="width: ${overPct.toFixed(2)}%"></div>` : ""}
            </div>
            <div class="budget-legend" style="grid-column: 1 / -1;">
                <span class="legend-item"><span class="dot transport"></span>Transport <strong>${money(transportSpend, currency)}</strong></span>
                <span class="legend-item"><span class="dot hotel"></span>Hotel <strong>${money(hotelCost, currency)}</strong></span>
                <span class="legend-item"><span class="dot buffer"></span>${total <= budget ? "Buffer for food &amp; activities" : "Buffer used"} <strong>${money(Math.max(remaining, 0), currency)}</strong></span>
                ${total > budget ? `<span class="legend-item"><span class="dot overflow"></span>Over budget <strong>${money(total - budget, currency)}</strong></span>` : ""}
            </div>`;

        const sticky = $("stickySummary");
        if (sticky) {
            const flightPick = flight && !(transport && mode && mode !== "flight")
                ? `${flight.airline} ${flight.flight_number}`
                : "";
            const picks = [
                transport ? (transport.label || mode || "Transport") : null,
                hotel ? hotel.name : null,
                flightPick || null,
            ].filter(Boolean).join(" · ");
            sticky.classList.remove("hidden", "tight", "over");
            if (cls) sticky.classList.add(cls);
            $("stickyPicks").textContent = picks || "Choose your options";
            $("stickyTotal").textContent = money(total, currency);
            $("stickyBudget").textContent = `${verdict} · of ${money(budget, currency)}`;
            document.body.classList.add("has-sticky");
        }
    }

    function renderRouteMap(option) {
        const wrap = $("routeMapWrap");
        const el = $("routeMap");
        const note = $("routeMapNote");
        if (!wrap || !el || !note) return;
        const mapData = option && option.map;
        if (!mapData || !(mapData.points || []).length) {
            wrap.classList.add("hidden");
            return;
        }
        wrap.classList.remove("hidden");
        if (!window.L) {
            el.classList.add("hidden");
            note.textContent = "Map needs internet access to load Leaflet + OpenStreetMap.";
            return;
        }
        el.classList.remove("hidden");
        note.textContent = `${option.label || option.mode} route · ${mapData.points.length} map points · OpenStreetMap`;
        if (!state.map) {
            state.map = window.L.map(el, { scrollWheelZoom: false });
            window.L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
                maxZoom: 18,
                attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
            }).addTo(state.map);
        }
        if (state.mapLayer) {
            state.map.removeLayer(state.mapLayer);
        }
        const layer = window.L.layerGroup().addTo(state.map);
        const latlngs = mapData.points.map((point) => [point[0], point[1]]);
        window.L.polyline(latlngs, { color: "#38bdf8", weight: 4, opacity: 0.85 }).addTo(layer);
        const styles = {
            origin: { color: "#6d8cff", fillColor: "#6d8cff", radius: 7 },
            destination: { color: "#35d6c4", fillColor: "#35d6c4", radius: 7 },
            stop: { color: "#f59e0b", fillColor: "#f59e0b", radius: 6 },
            railhead: { color: "#f472b6", fillColor: "#f472b6", radius: 6 },
            airport: { color: "#a78bfa", fillColor: "#a78bfa", radius: 6 },
            town: { color: "#94a3b8", fillColor: "#94a3b8", radius: 4 },
        };
        (mapData.markers || []).forEach((marker) => {
            const style = styles[marker.kind] || styles.town;
            const point = window.L.circleMarker([marker.lat, marker.lon], {
                ...style, weight: 2, opacity: 0.95, fillOpacity: 0.85,
            }).addTo(layer);
            point.bindTooltip(esc(marker.name));
            point.bindPopup(`<strong>${esc(marker.name)}</strong>`);
        });
        state.mapLayer = layer;
        state.map.fitBounds(window.L.latLngBounds(latlngs), { padding: [24, 24] });
        setTimeout(() => { if (state.map) state.map.invalidateSize(); }, 0);
    }

    function renderDestination(info) {
        const box = $("destinationBox");
        if (!box) return;
        if (!info) {
            box.classList.add("hidden");
            box.innerHTML = "";
            return;
        }
        const parts = [];
        const attractions = (info.attractions || []).map((item) => item.name).filter(Boolean);
        if (attractions.length) {
            const tags = attractions.slice(0, 8)
                .map((name) => `<span class="destination-tag">${esc(name)}</span>`).join("");
            parts.push(`<div class="destination-row"><span class="destination-label">Places to see</span><span class="destination-tags">${tags}</span></div>`);
        }
        const eventInfo = info.events || {};
        const eventItems = eventInfo.events || [];
        if (eventItems.length) {
            const text = eventItems.slice(0, 4).map((item) => {
                const when = item.date ? ` — ${item.date}` : "";
                return `${item.name}${when}`;
            }).join("; ");
            parts.push(`<div class="destination-row"><span class="destination-label">Events &amp; news</span><span>${esc(text)}</span></div>`);
        } else if (eventInfo.note) {
            parts.push(`<div class="destination-row"><span class="destination-label">Events &amp; news</span><span class="muted">${esc(eventInfo.note)}</span></div>`);
        }
        const weatherInfo = info.weather || {};
        if (weatherInfo.message) {
            parts.push(`<div class="destination-row"><span class="destination-label">Weather</span><span>${esc(weatherInfo.message)}</span></div>`);
        }
        const tips = info.tips || [];
        if (tips.length) {
            parts.push(`<div class="destination-row"><span class="destination-label">Destination tips</span><span>${esc(tips.join(" "))}</span></div>`);
        }
        if (!parts.length) {
            box.classList.add("hidden");
            box.innerHTML = "";
            return;
        }
        box.innerHTML = `<h3>Destination research</h3>${parts.join("")}`;
        box.classList.remove("hidden");
    }

    function renderApproval(data) {
        const approval = data.approval || {};
        state.approval = approval;
        const flights = approval.flights || [];
        const hotels = approval.hotels || [];
        const transports = approval.transports || [];
        const recommended = approval.recommended || {};
        state.selectedFlight = recommended.flight_id || (flights[0] && flights[0].id) || null;
        state.selectedHotel = recommended.hotel_id || (hotels[0] && hotels[0].id) || null;
        state.selectedTransport = recommended.transport_id || (transports[0] && transports[0].id) || null;

        const groupText = approval.group && approval.group.summary ? `${approval.group.summary} · ` : "";
        $("approvalMessage").textContent = `${groupText}${approval.message || ""}`;

        const pill = $("iterationPill");
        const bits = [];
        if (Number(approval.iteration) > 0) bits.push(`Budget critic rounds: ${approval.iteration}`);
        if (approval.cap_reached) bits.push("cheapest options reached");
        if (bits.length) {
            pill.textContent = bits.join(" · ");
            pill.classList.remove("hidden");
        } else {
            pill.classList.add("hidden");
        }

        const trip = approval.trip || {};
        $("budgetInput").value = trip.budget != null ? Math.round(Number(trip.budget)) : "";
        renderDestination(approval.destination);

        $("flightOptions").innerHTML = flights.length
            ? flights.map((option) => flightCard(option, flights)).join("")
            : `<p class="muted">No flight options found.</p>`;
        $("hotelOptions").innerHTML = hotels.length
            ? hotels.map((option) => hotelCard(option, hotels)).join("")
            : `<p class="muted">No hotel options found.</p>`;

        const transportBox = $("transportOptions");
        if (transportBox) {
            transportBox.innerHTML = transports.length
                ? transports.map((option) => transportCard(option, transports)).join("")
                : `<p class="muted">No transport options found.</p>`;
        }

        document.querySelectorAll('input[name="flightOpt"]').forEach((input) => {
            input.addEventListener("change", () => {
                state.selectedFlight = input.value;
                syncSelectedCards("flight");
                updateTotals();
            });
        });
        document.querySelectorAll('input[name="hotelOpt"]').forEach((input) => {
            input.addEventListener("change", () => {
                state.selectedHotel = input.value;
                syncSelectedCards("hotel");
                updateTotals();
                const chosenTransport = (state.approval.transports || [])
                    .find((option) => option.id === state.selectedTransport);
                renderRouteMap(chosenTransport);
            });
        });
        document.querySelectorAll('input[name="transportOpt"]').forEach((input) => {
            input.addEventListener("change", () => {
                state.selectedTransport = input.value;
                syncSelectedCards("transport");
                updateTotals();
                const chosen = (state.approval.transports || [])
                    .find((option) => option.id === state.selectedTransport);
                renderRouteMap(chosen);
            });
        });

        updateTotals();
        $("approvalSection").classList.remove("hidden");
        const selectedOption = transports.find((option) => option.id === state.selectedTransport)
            || transports[0];
        renderRouteMap(selectedOption);
    }

    /* ------------------------------------------------------------- result */

    function groupPlanSections(root) {
        const nodes = Array.from(root.childNodes);
        let section = null;
        const flush = () => {
            if (section && section.childNodes.length) root.appendChild(section);
            section = null;
        };
        nodes.forEach((node) => {
            const isHeading = node.nodeType === 1 && (node.tagName === "H1" || node.tagName === "H2");
            if (isHeading || !section) {
                flush();
                section = document.createElement("div");
                section.className = "plan-section";
            }
            if (node.nodeType === 3 && !node.textContent.trim()) return;
            section.appendChild(node);
        });
        if (section && section.childNodes.length) {
            if (!root.childNodes.length) section.classList.add("plan-intro");
            root.appendChild(section);
        }
    }

    function activityCard(li) {
        const clone = li.cloneNode(true);
        const strong = clone.querySelector("strong");
        let label = "";
        if (strong) {
            const strongText = strong.textContent.trim().replace(/:$/, "");
            if (/^(Morning|Afternoon|Evening|Daily spend|Route note)$/i.test(strongText)) {
                label = strongText;
                strong.remove();
            }
        }
        let html = clone.innerHTML.trim();
        if (label) {
            html = html.replace(/^\s*[:—–-]\s*/, "");
        } else {
            const plain = clone.textContent.trim().match(/^(Morning|Afternoon|Evening|Daily spend|Route note)\s*:\s*/i);
            if (plain) {
                label = plain[1];
                html = esc(clone.textContent.trim().slice(plain[0].length));
            }
        }
        if (!label) {
            return `<div class="activity-card"><div class="activity-text">${clone.innerHTML}</div></div>`;
        }
        const key = label.toLowerCase();
        let cls = key;
        let icon = "";
        let text = label;
        if (key === "morning") { icon = "🌅"; text = "Morning"; }
        else if (key === "afternoon") { icon = "☀️"; text = "Afternoon"; }
        else if (key === "evening") { icon = "🌙"; text = "Evening"; }
        else if (key === "daily spend") { cls = "spend"; icon = "💰"; text = "Daily spend"; }
        else if (key === "route note") { cls = "note"; icon = "🧭"; text = "Route note"; }
        return `<div class="activity-card">
            <span class="activity-badge ${cls}">${icon} ${esc(text)}</span>
            <div class="activity-text">${html || esc(clone.textContent.trim())}</div>
        </div>`;
    }

    function enhanceItinerary(root) {
        const section = Array.from(root.querySelectorAll(".plan-section")).find((item) => {
            const heading = item.querySelector("h2");
            return heading && /day[- ]by[- ]day|itinerary/i.test(heading.textContent || "");
        });
        if (!section) return;
        const h2 = section.querySelector("h2");
        const days = [];
        let current = null;
        Array.from(section.childNodes).forEach((node) => {
            if (node === h2) return;
            if (node.nodeType === 8) return;
            if (node.nodeType === 3 && !node.textContent.trim()) return;
            if (node.nodeType === 1 && node.tagName === "H3" && /^\s*Day\s+\d+/i.test(node.textContent || "")) {
                current = { heading: node, title: node.textContent.trim(), nodes: [] };
                days.push(current);
                return;
            }
            if (current) current.nodes.push(node);
        });
        if (!days.length) return;

        const tabs = document.createElement("div");
        tabs.className = "day-tabs";
        tabs.setAttribute("role", "tablist");
        tabs.setAttribute("aria-label", "Itinerary days");
        const panels = document.createElement("div");
        panels.className = "day-panels";

        days.forEach((day, index) => {
            if (day.heading.parentNode === section) section.removeChild(day.heading);
            day.nodes.forEach((node) => { if (node.parentNode === section) section.removeChild(node); });

            const dayNumber = (day.title.match(/^Day\s+(\d+)/i) || [null, index + 1])[1];
            const tab = document.createElement("button");
            tab.type = "button";
            tab.className = `day-tab${index === 0 ? " active" : ""}`;
            tab.id = `day-tab-${index}`;
            tab.setAttribute("role", "tab");
            tab.setAttribute("aria-selected", index === 0 ? "true" : "false");
            tab.setAttribute("aria-controls", `day-panel-${index}`);
            tab.title = day.title;
            tab.textContent = `Day ${dayNumber}`;
            tabs.appendChild(tab);

            const panel = document.createElement("article");
            panel.className = `day-panel${index === 0 ? " active" : ""}`;
            panel.id = `day-panel-${index}`;
            panel.setAttribute("role", "tabpanel");
            panel.setAttribute("aria-labelledby", tab.id);

            const heading = document.createElement("h3");
            heading.className = "day-heading";
            heading.textContent = day.title;
            panel.appendChild(heading);

            const grid = document.createElement("div");
            grid.className = "activity-grid";
            const extra = document.createElement("div");
            extra.className = "day-extra";

            day.nodes.forEach((node) => {
                if (node.nodeType === 1 && (node.tagName === "UL" || node.tagName === "OL")) {
                    Array.from(node.children).forEach((li) => {
                        if (li.tagName !== "LI") return;
                        const holder = document.createElement("div");
                        holder.innerHTML = activityCard(li);
                        while (holder.firstChild) grid.appendChild(holder.firstChild);
                    });
                } else if (node.nodeType === 1) {
                    extra.appendChild(node);
                } else if (node.nodeType === 3 && node.textContent.trim()) {
                    const p = document.createElement("p");
                    p.textContent = node.textContent;
                    extra.appendChild(p);
                }
            });
            if (grid.childNodes.length) panel.appendChild(grid);
            if (extra.childNodes.length) panel.appendChild(extra);
            panels.appendChild(panel);
        });

        const tabButtons = Array.from(tabs.querySelectorAll(".day-tab"));
        const panelNodes = Array.from(panels.querySelectorAll(".day-panel"));
        const activate = (index) => {
            tabButtons.forEach((button, i) => {
                const on = i === index;
                button.classList.toggle("active", on);
                button.setAttribute("aria-selected", on ? "true" : "false");
                button.tabIndex = on ? 0 : -1;
                panelNodes[i].classList.toggle("active", on);
            });
        };
        tabButtons.forEach((button, index) => {
            button.tabIndex = index === 0 ? 0 : -1;
            button.addEventListener("click", () => activate(index));
            button.addEventListener("keydown", (event) => {
                if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
                event.preventDefault();
                const next = (index + (event.key === "ArrowRight" ? 1 : -1) + tabButtons.length) % tabButtons.length;
                activate(next);
                tabButtons[next].focus();
            });
        });

        section.appendChild(tabs);
        section.appendChild(panels);
    }

    /* ------------------------------------------------------------- weather */

    const WEATHER_ICONS = {
        clear: "☀️", cloudy: "⛅", fog: "🌫️", drizzle: "🌦️",
        rain: "🌧️", snow: "❄️", thunderstorm: "⛈️",
    };

    function weatherIcon(condition) {
        return WEATHER_ICONS[String(condition || "").toLowerCase()] || "🌡️";
    }

    function renderWeather(data) {
        const section = $("weatherSection");
        if (!section) return;
        const forecast = data && (data.weather || data);
        const days = (forecast && forecast.days) || [];
        if (!forecast || !days.length) {
            section.classList.add("hidden");
            return;
        }
        state.weather = forecast;
        section.classList.remove("hidden");
        const sourceLabel = forecast.source === "openweathermap" ? "OpenWeatherMap"
            : forecast.source === "open-meteo" ? "Open-Meteo"
                : (forecast.source || "forecast");
        $("weatherMeta").textContent = `${forecast.place || ""} · ${sourceLabel}`;
        $("weatherDays").innerHTML = days.map((day) => {
            const temps = (day.temp_max != null && day.temp_min != null)
                ? `${Math.round(day.temp_min)}–${Math.round(day.temp_max)}°C` : "";
            return `<div class="weather-day ${day.alert ? "alert" : ""}" title="${esc(day.description || "")}">
                <span class="weather-day-name">Day ${Number(day.day_index) + 1} · ${esc(day.weekday || "")} ${esc(String(day.date || "").slice(5))}</span>
                <span class="weather-icon" aria-hidden="true">${weatherIcon(day.condition)}</span>
                <span class="weather-temp">${esc(temps)}</span>
                <span class="weather-rain">💧 ${Number(day.rain_probability) || 0}%</span>
            </div>`;
        }).join("");
        const alerts = forecast.alerts || [];
        const replan = data && data.replan;
        const bits = [];
        if (replan && replan.summary) {
            bits.push(`Updated: ${replan.summary}`);
        } else if (alerts.length) {
            bits.push(alerts.map((alert) =>
                `Day ${Number(alert.day_index) + 1}: ${alert.description || alert.condition || "rain"} (${Number(alert.rain_probability) || 0}% rain)`
            ).join(" · "));
        } else {
            bits.push(forecast.message || "No rain risk in the forecast for these dates.");
        }
        $("weatherNote").textContent = bits.join(" ");
        const btn = $("replanBtn");
        if (alerts.length) {
            const todayIso = new Date().toISOString().slice(0, 10);
            const tonight = alerts.find((alert) =>
                days.some((day) => day.day_index === alert.day_index && day.date === todayIso));
            const pick = tonight || alerts[0];
            btn.dataset.day = String(pick.day_index);
            btn.textContent = `🌧️ Update Day ${Number(pick.day_index) + 1} plan for rain`;
            btn.classList.remove("hidden");
        } else {
            btn.classList.add("hidden");
        }
    }

    async function loadWeather(data) {
        const section = $("weatherSection");
        if (section) section.classList.add("hidden");
        if (data && data.weather) {
            renderWeather(data);
            return;
        }
        if (!state.threadId) return;
        try {
            const forecast = await api(`/api/travel/${encodeURIComponent(state.threadId)}/weather`);
            renderWeather({ weather: forecast, replan: data && data.replan });
        } catch (_) {
            if (section) section.classList.add("hidden");
        }
    }

    async function replanFlow(day) {
        if (state.busy || !state.threadId) return;
        clearError();
        setBusy(true);
        const btn = $("replanBtn");
        try {
            const data = await api(`/api/travel/${encodeURIComponent(state.threadId)}/replan`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ day: Number.isFinite(day) ? day : null, reason: "rain" }),
            });
            renderTrace(data);
            renderResult(data);
            loadHistory();
        } catch (error) {
            showError(error.message || "Could not update the plan for rain.");
        } finally {
            setBusy(false);
        }
    }

    function renderResult(data) {
        state.threadId = data.thread_id || state.threadId;
        state.lastAnswer = data.answer || "";
        hideStepper();
        hideSticky();

        const box = $("resultBox");
        box.innerHTML = renderMarkdown(state.lastAnswer);
        if (!box.querySelector(".raw-markdown")) {
            try {
                groupPlanSections(box);
                enhanceItinerary(box);
            } catch (_) { /* keep flat markup */ }
        }

        const bits = [];
        if (state.threadId) bits.push(`Thread ${state.threadId}`);
        bits.push(data.writer === "llm" ? "Written by Groq LLM" : "Template writer (demo mode)");
        if (data.budget_report && data.budget_report.verdict) {
            bits.push(`${data.budget_report.verdict} budget`);
        }
        const metrics = data.metrics || {};
        if (metrics.search_rounds) bits.push(`${metrics.search_rounds} search round(s)`);
        $("resultMeta").textContent = bits.join(" · ");

        $("approvalSection").classList.add("hidden");
        $("resultSection").classList.remove("hidden");
        $("resultSection").scrollIntoView({ behavior: "smooth", block: "start" });
        loadWeather(data);
    }

    function handleResponse(data) {
        if (data.thread_id) state.threadId = data.thread_id;
        renderTrace(data);
        if (data.status === "awaiting_approval") {
            $("resultSection").classList.add("hidden");
            renderApproval(data);
            $("approvalSection").scrollIntoView({ behavior: "smooth", block: "start" });
        } else if (data.status === "completed") {
            renderResult(data);
            loadHistory();
        } else if (data.status === "error") {
            showError(data.error || "Planning failed.");
        } else {
            showError(`Unexpected status: ${data.status}`);
        }
    }

    /* -------------------------------------------------------------- actions */

    async function sendMessage() {
        if (state.busy) return;
        const message = $("userInput").value.trim();
        if (message.length < 3) {
            showError("Please describe your trip first, and include a budget.");
            return;
        }
        clearError();
        state.approval = null;
        state.selectedFlight = null;
        state.selectedHotel = null;
        state.selectedTransport = null;
        state.lastAnswer = "";
        hideSticky();
        $("approvalSection").classList.add("hidden");
        $("resultSection").classList.add("hidden");
        $("traceSection").classList.add("hidden");
        $("traceSection").open = false;
        setBusy(true);
        state.threadId = null;
        startStepper("plan");
        try {
            const data = await runStream("/api/travel/stream", { message }, "plan");
            if (data.status === "awaiting_approval") finishStepper("approval");
            else if (data.status === "completed") finishStepper("result");
            else finishStepper("error");
            handleResponse(data);
        } catch (error) {
            finishStepper("error");
            showError(error.message || "Network error. Please try again.");
        } finally {
            setBusy(false);
        }
    }

    async function resume(decision) {
        if (state.busy || !state.threadId) return;
        clearError();
        setBusy(true);
        const stepperKind = decision.action === "approve" ? "approve" : "resume";
        startStepper(stepperKind);
        try {
            const data = await runStream(
                `/api/travel/${encodeURIComponent(state.threadId)}/resume/stream`,
                decision,
                stepperKind
            );
            renderTrace(data);
            if (data.status === "awaiting_approval") {
                finishStepper("approval");
                renderApproval(data);
                $("approvalSection").scrollIntoView({ behavior: "smooth", block: "start" });
            } else {
                finishStepper(data.status === "completed" ? "result" : "error");
                handleResponse(data);
            }
        } catch (error) {
            finishStepper("error");
            showError(error.message || "Could not resume this trip.");
        } finally {
            setBusy(false);
        }
    }

    /* -------------------------------------------------------------- history */

    async function loadHistory() {
        const list = $("historyList");
        try {
            const data = await api("/api/trips");
            const trips = data.trips || [];
            if (!trips.length) {
                list.innerHTML = `<p class="muted">No saved trips yet.</p>`;
                return;
            }
            list.innerHTML = trips.map((trip) => {
                const when = trip.created_at ? new Date(trip.created_at).toLocaleString() : "";
                return `<button class="history-item" type="button" data-trip="${esc(trip.id)}">
                    <span><span class="history-main">${esc(trip.destination)} · ${esc(trip.days)} days</span><br><span class="history-sub">${esc(when)}</span></span>
                    <span class="history-total">${money(trip.total, trip.currency)} / ${money(trip.budget, trip.currency)}</span>
                </button>`;
            }).join("");
            list.querySelectorAll("[data-trip]").forEach((button) => {
                button.addEventListener("click", () => openSavedTrip(button.dataset.trip));
            });
        } catch (_) {
            list.innerHTML = `<p class="muted">Could not load saved trips.</p>`;
        }
    }

    async function openSavedTrip(tripId) {
        if (state.busy) return;
        clearError();
        setBusy(true);
        hideSticky();
        hideStepper();
        try {
            const data = await api(`/api/trips/${encodeURIComponent(tripId)}`);
            state.approval = null;
            state.selectedTransport = null;
            renderTrace(data);
            renderResult(data);
        } catch (error) {
            showError(error.message || "Could not open this trip.");
        } finally {
            setBusy(false);
        }
    }

    async function loadHealth() {
        try {
            const health = await api("/health");
            const label = $("modeText");
            if (health.llm_configured) {
                label.textContent = health.live_prices ? "Live prices + LLM" : "LLM ready";
            } else {
                label.textContent = "Demo mode";
            }
        } catch (_) { /* keep default label */ }
    }

    /* ----------------------------------------------------------------- init */

    function init() {
        $("sendBtn").addEventListener("click", sendMessage);
        $("userInput").addEventListener("keydown", (event) => {
            if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) sendMessage();
        });
        document.querySelectorAll(".chip[data-prompt]").forEach((chip) => {
            chip.addEventListener("click", () => {
                if (state.busy) return;
                $("userInput").value = chip.dataset.prompt || "";
                sendMessage();
            });
        });

        function approveSelection() {
            if (!state.approval || state.busy) return;
            if (!state.selectedFlight && !state.selectedHotel) {
                showError("Select at least one flight or hotel option to approve.");
                return;
            }
            resume({
                action: "approve",
                flight_id: state.selectedFlight,
                hotel_id: state.selectedHotel,
                transport_id: state.selectedTransport,
            });
        }

        $("approveBtn").addEventListener("click", approveSelection);
        $("stickyApproveBtn").addEventListener("click", approveSelection);

        $("replanBtn").addEventListener("click", () => {
            const raw = Number($("replanBtn").dataset.day);
            replanFlow(Number.isFinite(raw) ? raw : null);
        });

        $("cheaperBtn").addEventListener("click", () => {
            resume({ action: "cheaper" });
        });

        $("recheckBtn").addEventListener("click", () => {
            const value = Number($("budgetInput").value);
            if (!Number.isFinite(value) || value <= 0) {
                showError("Enter a budget greater than zero.");
                return;
            }
            resume({ action: "recheck", budget: value });
        });

        $("copyBtn").addEventListener("click", async () => {
            if (!state.lastAnswer) return;
            try {
                await navigator.clipboard.writeText(state.lastAnswer);
                $("copyBtn").textContent = "Copied!";
                setTimeout(() => { $("copyBtn").textContent = "Copy"; }, 1500);
            } catch (_) {
                showError("Copy failed. Select the text and copy it manually.");
            }
        });

        $("downloadBtn").addEventListener("click", () => {
            if (!state.lastAnswer) return;
            const blob = new Blob([state.lastAnswer], { type: "text/markdown;charset=utf-8" });
            const url = URL.createObjectURL(blob);
            const link = document.createElement("a");
            link.href = url;
            link.download = `tripmate-${state.threadId || "plan"}.md`;
            document.body.appendChild(link);
            link.click();
            link.remove();
            URL.revokeObjectURL(url);
        });

        $("printBtn").addEventListener("click", () => window.print());

        loadHealth();
        loadHistory();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
