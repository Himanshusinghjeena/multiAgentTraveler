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
    };

    const AGENT_LABELS = {
        parse_request: "Parse request",
        flight_agent: "Flight agent",
        hotel_agent: "Hotel agent",
        transport_agent: "Transport agent",
        budget_critic: "Budget critic",
        tighten: "Tighten caps",
        human_review: "Human review",
        itinerary_agent: "Itinerary agent",
        final_agent: "Final answer",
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
        ["approveBtn", "cheaperBtn", "recheckBtn", "copyBtn", "downloadBtn"].forEach((id) => {
            const el = $(id);
            if (el) el.disabled = busy;
        });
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
    }

    /* ----------------------------------------------------------- approval */

    function flightCard(option) {
        const tags = [];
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

    function hotelCard(option) {
        const tags = [];
        if (option.tier) tags.push(`<span class="tag">${esc(option.tier)}</span>`);
        tags.push(option.source !== "estimate"
            ? `<span class="tag live">live price</span>`
            : `<span class="tag estimate">estimate</span>`);
        const bits = [];
        if (option.stars) bits.push(`${option.stars}-star`);
        if (option.rating) bits.push(`rating ${option.rating}/5`);
        if (option.area) bits.push(option.area);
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

    function transportCard(option) {
        const cur = (state.approval && state.approval.trip && state.approval.trip.currency) || "INR";
        const tags = [];
        if (option.cheapest) tags.push(`<span class="tag live">cheapest</span>`);
        if (option.fastest) tags.push(`<span class="tag">fastest</span>`);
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
            <div class="budget-bar ${cls}" style="grid-column: 1 / -1;">
                <div style="width: ${Math.min(pct, 100).toFixed(1)}%"></div>
            </div>`;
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

        $("approvalMessage").textContent = approval.message || "";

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

        $("flightOptions").innerHTML = flights.length
            ? flights.map(flightCard).join("")
            : `<p class="muted">No flight options found.</p>`;
        $("hotelOptions").innerHTML = hotels.length
            ? hotels.map(hotelCard).join("")
            : `<p class="muted">No hotel options found.</p>`;

        const transportBox = $("transportOptions");
        if (transportBox) {
            transportBox.innerHTML = transports.length
                ? transports.map(transportCard).join("")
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

    function renderResult(data) {
        state.threadId = data.thread_id || state.threadId;
        state.lastAnswer = data.answer || "";

        const box = $("resultBox");
        box.innerHTML = renderMarkdown(state.lastAnswer);
        if (!box.querySelector(".raw-markdown")) {
            try { groupPlanSections(box); } catch (_) { /* keep flat markup */ }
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
        $("approvalSection").classList.add("hidden");
        $("resultSection").classList.add("hidden");
        $("traceSection").classList.add("hidden");
        setBusy(true);
        try {
            const data = await api("/api/travel", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ message }),
            });
            handleResponse(data);
        } catch (error) {
            showError(error.message || "Network error. Please try again.");
        } finally {
            setBusy(false);
        }
    }

    async function resume(decision) {
        if (state.busy || !state.threadId) return;
        clearError();
        setBusy(true);
        try {
            const data = await api(`/api/travel/${encodeURIComponent(state.threadId)}/resume`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(decision),
            });
            renderTrace(data);
            if (data.status === "awaiting_approval") {
                renderApproval(data);
                $("approvalSection").scrollIntoView({ behavior: "smooth", block: "start" });
            } else {
                handleResponse(data);
            }
        } catch (error) {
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
                $("userInput").value = chip.dataset.prompt || "";
                $("userInput").focus();
            });
        });

        $("approveBtn").addEventListener("click", () => {
            if (!state.approval) return;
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
