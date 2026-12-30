/*
 * shelly-spot-price-boiler
 * ========================
 * Heat your water during the cheapest hours of the day — ranked by the
 * ALL-IN price you actually pay, not by the spot price alone.
 *
 * A single Shelly Gen2+ script (mJS) for devices such as the Shelly Pro 2.
 * It fetches Finnish spot prices from api.spot-hinta.fi, adds your energy
 * contract margin, the day/night distribution (transfer) fee and the
 * electricity tax, then switches a relay ON during the cheapest N hours.
 *
 * The one rule this script never breaks:
 *   THE BOILER MUST NEVER STAY COLD BECAUSE AN API DIED.
 * If the price fetch fails, the last good schedule is kept. If there is no
 * good schedule for today, fixed fallback hours (default 03:00, 04:00,
 * 05:00) are used while the fetch keeps retrying with backoff.
 *
 * Author : Sajjad Taghilou (Espoo, Finland) — https://sajjadtaghilou.com
 * Background reading:
 *   https://sajjadtaghilou.com/blog/smart-home-spot-price-electricity.html
 * Licence: MIT (see LICENSE)
 *
 * SAFETY: this script switches mains voltage. Read the safety section in
 * README.md before wiring anything. Installation of fixed wiring must be
 * done by a qualified electrician, and the relay rating must cover your
 * boiler load with margin.
 *
 * mJS notes: Shelly scripts run in mJS, a small JavaScript subset. This
 * file deliberately uses only `var`, function declarations, Shelly.call,
 * Timer.set and print — no classes, arrow functions, template literals or
 * Array.map/filter — so it pastes cleanly into the Shelly Scripts UI.
 */

// ---------------------------------------------------------------------------
// CONFIG — edit this block, nothing else needs changing for a normal setup.
// All prices are in euro cents per kWh (c/kWh), INCLUDING VAT, exactly as
// they appear on your electricity bill. The spot price from the API
// (PriceWithTax) already includes VAT, so every adder below must too,
// otherwise you would be comparing apples with oranges.
// ---------------------------------------------------------------------------
var CONFIG = {
  // Which relay channel drives the boiler contactor/load. 0 = first channel.
  relayId: 0,

  // How many hours of heating per day, picked as the cheapest slots.
  hoursPerDay: 6,

  // false: pick the cheapest individual slots wherever they fall.
  // true : pick one single contiguous block of hoursPerDay (gentler on the
  //        relay and usually better for a tank that heats in one run).
  contiguousBlock: false,

  // Your spot contract margin (välityspalkkio / marginaali), c/kWh incl. VAT.
  marginCPerKwh: 0.50,

  // Distribution (siirto) fee during the day window, c/kWh incl. VAT.
  // Do NOT include the electricity tax here; it has its own line below.
  transferDayCPerKwh: 4.00,

  // Distribution fee during the night window (yösiirto), c/kWh incl. VAT.
  // If your contract has a single flat transfer fee, set both to that value.
  transferNightCPerKwh: 2.50,

  // Electricity tax (sähkövero, class I) incl. VAT, c/kWh.
  // Check the current rate on your bill; update when it changes.
  electricityTaxCPerKwh: 2.79,

  // Night-transfer window in local time: [nightStartHour, nightEndHour).
  // Typical Finnish yösiirto is 22:00-07:00. The window may wrap midnight.
  nightStartHour: 22,
  nightEndHour: 7,

  // Fixed hours (local time, full hours) used when no price data is
  // available for today. This is the never-cold guarantee: keep at least
  // enough hours here to heat your tank once.
  fallbackHours: [3, 4, 5],

  // Price source. /Today returns today's slots as JSON:
  //   [{"Rank":1,"DateTime":"2026-01-15T00:00:00+02:00",
  //     "PriceNoTax":0.0412,"PriceWithTax":0.0517}, ...]
  // Prices are EUR/kWh. Resolution is hourly or 15-minute depending on the
  // market period; this script handles both.
  priceUrl: "https://api.spot-hinta.fi/Today",

  // How often to check whether a (re)fetch is due, in minutes. A fetch is
  // due when the day rolls over or when we are running on fallback hours.
  fetchCheckMinutes: 60,

  // HTTP timeout for the price fetch, in seconds.
  httpTimeoutSeconds: 15,

  // OPTIONAL solar-surplus hook (see README). When enabled, an HTTP call to
  //   http://<shelly-ip>/script/<script-id>/solar?minutes=60
  // forces the relay ON for that many minutes (use ?off=1 to cancel), and
  // a wired input (solarForceInputId >= 0) held active also forces ON.
  // Leave disabled unless you actually wire/call it.
  solarHookEnabled: false,
  solarForceInputId: -1,

  logPrefix: "[spot-boiler] "
};

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------
var schedule = [];          // selected slots: {startMin, endMin, allInC}
var scheduleDate = "";      // "YYYY-MM-DD" the schedule belongs to
var scheduleSource = "none"; // "prices" | "fallback" | "none"
var lastApplied = null;     // true/false once the relay has been set
var fetchInFlight = false;
var retryIndex = 0;
var forceOnUntilMs = 0;     // solar hook: force ON until this timestamp
var solarInputActive = false;
var RETRY_DELAYS_SEC = [60, 300, 900, 1800]; // backoff, then capped

// ---------------------------------------------------------------------------
// Small helpers (mJS-safe)
// ---------------------------------------------------------------------------
function log(msg) {
  print(CONFIG.logPrefix + msg);
}

function pad2(n) {
  return (n < 10 ? "0" : "") + n;
}

function dateString(d) {
  return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate());
}

function minuteLabel(minOfDay) {
  return pad2(Math.floor(minOfDay / 60)) + ":" + pad2(minOfDay % 60);
}

function round2(x) {
  return Math.round(x * 100) / 100;
}

// Is this local hour inside the night-transfer window? Handles wrap-around
// (e.g. 22 -> 7) as well as plain windows (e.g. 0 -> 6).
function isNightHour(hour) {
  if (CONFIG.nightStartHour === CONFIG.nightEndHour) return false;
  if (CONFIG.nightStartHour < CONFIG.nightEndHour) {
    return hour >= CONFIG.nightStartHour && hour < CONFIG.nightEndHour;
  }
  return hour >= CONFIG.nightStartHour || hour < CONFIG.nightEndHour;
}

// THE all-in price, c/kWh. This is the whole point of the script: a slot
// with a slightly higher spot price at night can be cheaper overall than a
// low-spot slot during the day once transfer fees are added.
function allInCPerKwh(spotCPerKwh, hour) {
  var transfer = isNightHour(hour)
    ? CONFIG.transferNightCPerKwh
    : CONFIG.transferDayCPerKwh;
  return spotCPerKwh + CONFIG.marginCPerKwh + transfer + CONFIG.electricityTaxCPerKwh;
}

// Insertion sort by a numeric key. Slot counts are tiny (24 or 96), and a
// hand-rolled sort avoids depending on Array.sort support in mJS.
function sortSlots(slots, key) {
  var i, j, tmp;
  for (i = 1; i < slots.length; i++) {
    tmp = slots[i];
    j = i - 1;
    while (j >= 0 && slots[j][key] > tmp[key]) {
      slots[j + 1] = slots[j];
      j--;
    }
    slots[j + 1] = tmp;
  }
  return slots;
}

// ---------------------------------------------------------------------------
// Price parsing and slot selection
// ---------------------------------------------------------------------------

// Parse the API body into slots: {startMin, endMin, spotC, allInC}.
// Returns null if the payload is unusable, so the caller can fall back.
// DateTime is parsed by string position ("2026-01-15T03:15:00+02:00")
// instead of Date parsing, which is unreliable in mJS. The offset in the
// timestamp is ignored on purpose: slots are matched against the device's
// local clock, so set the Shelly timezone to Europe/Helsinki.
function parsePrices(body) {
  var data = null;
  try {
    data = JSON.parse(body);
  } catch (e) {
    log("price JSON did not parse: " + e);
    return null;
  }
  if (!data || typeof data.length !== "number" || data.length < 20) {
    log("price payload too small or not an array");
    return null;
  }

  // Keep only the first calendar day present (guards against endpoints
  // that return today + tomorrow).
  var firstDate = null;
  var raw = [];
  var i, entry, dt, hour, minute, spotEur;
  for (i = 0; i < data.length; i++) {
    entry = data[i];
    if (!entry || typeof entry.DateTime !== "string" || entry.DateTime.length < 16) {
      continue;
    }
    dt = entry.DateTime;
    if (firstDate === null) firstDate = dt.slice(0, 10);
    if (dt.slice(0, 10) !== firstDate) continue;

    if (typeof entry.PriceWithTax === "number") {
      spotEur = entry.PriceWithTax;
    } else if (typeof entry.PriceNoTax === "number") {
      spotEur = entry.PriceNoTax * 1.255; // Finnish VAT 25.5%
    } else {
      continue;
    }
    hour = parseInt(dt.slice(11, 13), 10);
    minute = parseInt(dt.slice(14, 16), 10);
    if (isNaN(hour) || isNaN(minute)) continue;
    raw.push({ startMin: hour * 60 + minute, spotC: spotEur * 100, hour: hour });
  }
  if (raw.length < 20) {
    log("only " + raw.length + " usable price slots");
    return null;
  }

  sortSlots(raw, "startMin");

  // Slot duration: infer from the gap between the first two slots
  // (60 for hourly, 15 for quarter-hourly), defaulting to 60.
  var duration = 60;
  if (raw.length > 1) {
    var gap = raw[1].startMin - raw[0].startMin;
    if (gap > 0 && gap <= 60) duration = gap;
  }

  var slots = [];
  for (i = 0; i < raw.length; i++) {
    slots.push({
      startMin: raw[i].startMin,
      endMin: raw[i].startMin + duration,
      spotC: raw[i].spotC,
      allInC: allInCPerKwh(raw[i].spotC, raw[i].hour)
    });
  }
  return slots;
}

// Choose the ON slots. Mirrors select_slots() in simulator.py exactly.
function selectSlots(slots) {
  if (!slots.length) return [];
  var duration = slots[0].endMin - slots[0].startMin;
  var needed = Math.ceil((CONFIG.hoursPerDay * 60) / duration);
  if (needed > slots.length) needed = slots.length;
  if (needed < 1) needed = 1;

  var selected = [];
  var i, j;
  if (CONFIG.contiguousBlock) {
    // One unbroken block: sliding window over time-ordered slots,
    // lowest total all-in price wins, earliest block breaks ties.
    var byTime = sortSlots(slots.slice(0), "startMin");
    var bestStart = 0;
    var bestSum = null;
    for (i = 0; i + needed <= byTime.length; i++) {
      var sum = 0;
      for (j = 0; j < needed; j++) sum += byTime[i + j].allInC;
      if (bestSum === null || sum < bestSum) {
        bestSum = sum;
        bestStart = i;
      }
    }
    for (i = 0; i < needed; i++) selected.push(byTime[bestStart + i]);
  } else {
    // Cheapest individual slots, wherever they fall. Ties go to the
    // earlier slot because the pre-sort by startMin is stable here
    // (insertion sort never swaps equal keys).
    var byTime2 = sortSlots(slots.slice(0), "startMin");
    var byPrice = sortSlots(byTime2, "allInC");
    for (i = 0; i < needed; i++) selected.push(byPrice[i]);
    sortSlots(selected, "startMin");
  }
  return selected;
}

function describeSchedule(slots) {
  var parts = [];
  for (var i = 0; i < slots.length; i++) {
    var label = minuteLabel(slots[i].startMin) + "-" + minuteLabel(slots[i].endMin % 1440);
    if (slots[i].allInC !== null && slots[i].allInC !== undefined) {
      label += " (" + round2(slots[i].allInC) + " c/kWh)";
    }
    parts.push(label);
  }
  return parts.join(", ");
}

function installSchedule(slots, source) {
  schedule = slots;
  scheduleDate = dateString(new Date());
  scheduleSource = source;
  log("schedule for " + scheduleDate + " [" + source + "]: " + describeSchedule(schedule));
}

// Fixed fallback hours. Installed at startup (so the tank heats even while
// the first fetch is in flight) and whenever prices are unavailable.
function installFallback(reason) {
  var slots = [];
  for (var i = 0; i < CONFIG.fallbackHours.length; i++) {
    var h = CONFIG.fallbackHours[i];
    slots.push({ startMin: h * 60, endMin: h * 60 + 60, spotC: null, allInC: null });
  }
  log("using fallback hours (" + reason + ")");
  installSchedule(slots, "fallback");
}

// ---------------------------------------------------------------------------
// Relay control
// ---------------------------------------------------------------------------
function isScheduledOn(minOfDay) {
  for (var i = 0; i < schedule.length; i++) {
    if (minOfDay >= schedule[i].startMin && minOfDay < schedule[i].endMin) {
      return true;
    }
  }
  return false;
}

function applyRelay(on, reason) {
  if (lastApplied === on) return; // only switch on change, never chatter
  Shelly.call("Switch.Set", { id: CONFIG.relayId, on: on }, function (res, err, msg) {
    if (err !== 0) {
      log("Switch.Set failed (" + err + " " + msg + "), will retry next minute");
      lastApplied = null; // force a retry on the next tick
    }
  });
  lastApplied = on;
  log("relay " + CONFIG.relayId + " -> " + (on ? "ON" : "OFF") + " (" + reason + ")");
}

// Decide the desired relay state right now and apply it if it changed.
function evaluate() {
  var now = new Date();
  var minOfDay = now.getHours() * 60 + now.getMinutes();
  var on = false;
  var reason = "outside selected slots";

  if (isScheduledOn(minOfDay)) {
    on = true;
    reason = scheduleSource === "fallback"
      ? "fallback hour"
      : "cheapest-" + CONFIG.hoursPerDay + "h slot";
  }
  if (solarInputActive) {
    on = true;
    reason = "solar surplus input active";
  }
  if (forceOnUntilMs > now.getTime()) {
    on = true;
    reason = "solar hook force-on";
  }
  applyRelay(on, reason + " at " + minuteLabel(minOfDay));
}

// Optional wired solar-surplus input: poll it, then re-evaluate.
function pollSolarInput() {
  if (CONFIG.solarForceInputId < 0) return;
  Shelly.call("Input.GetStatus", { id: CONFIG.solarForceInputId }, function (res, err) {
    if (err === 0 && res) {
      solarInputActive = res.state === true;
      evaluate();
    }
  });
}

// ---------------------------------------------------------------------------
// Fetching, with retry/backoff. Failure never clears a good schedule.
// ---------------------------------------------------------------------------
function scheduleRetry() {
  var delay = RETRY_DELAYS_SEC[Math.min(retryIndex, RETRY_DELAYS_SEC.length - 1)];
  retryIndex++;
  log("retrying price fetch in " + delay + "s");
  Timer.set(delay * 1000, false, function () {
    fetchPrices();
  });
}

function fetchFailed(reason) {
  log("price fetch failed: " + reason);
  var today = dateString(new Date());
  if (scheduleSource === "prices" && scheduleDate === today) {
    log("keeping last good schedule for today");
  } else if (scheduleDate !== today || scheduleSource === "none") {
    installFallback("no price data for today");
  }
  // If we are already on today's fallback, keep it and just retry.
  scheduleRetry();
  evaluate();
}

function fetchPrices() {
  if (fetchInFlight) return;
  fetchInFlight = true;
  log("fetching prices from " + CONFIG.priceUrl);
  Shelly.call(
    "HTTP.GET",
    { url: CONFIG.priceUrl, timeout: CONFIG.httpTimeoutSeconds },
    function (res, err, msg) {
      fetchInFlight = false;
      if (err !== 0 || !res || res.code !== 200 || !res.body) {
        fetchFailed("HTTP error " + err + " " + msg +
          (res ? " status " + res.code : ""));
        return;
      }
      var slots = parsePrices(res.body);
      if (!slots) {
        fetchFailed("unusable price payload");
        return;
      }
      retryIndex = 0;
      log("got " + slots.length + " price slots, selecting cheapest " +
        CONFIG.hoursPerDay + "h by all-in price");
      installSchedule(selectSlots(slots), "prices");
      evaluate();
    }
  );
}

// Periodic check: new day, or still on fallback -> fetch again.
function fetchCheck() {
  var today = dateString(new Date());
  if (scheduleDate !== today || scheduleSource !== "prices") {
    fetchPrices();
  }
}

// ---------------------------------------------------------------------------
// Optional solar-surplus HTTP endpoint.
//   GET http://<shelly-ip>/script/<script-id>/solar?minutes=60  -> force ON
//   GET http://<shelly-ip>/script/<script-id>/solar?off=1       -> cancel
// Guarded so firmware without HTTPServer simply skips it.
// ---------------------------------------------------------------------------
function registerSolarEndpoint() {
  if (!CONFIG.solarHookEnabled) return;
  if (typeof HTTPServer === "undefined") {
    log("solar hook enabled but HTTPServer not available on this firmware");
    return;
  }
  try {
    HTTPServer.registerEndpoint("solar", function (req, res) {
      var query = (req && req.query) ? req.query : "";
      if (query.indexOf("off") >= 0) {
        forceOnUntilMs = 0;
        log("solar hook: force-on cancelled");
      } else {
        var minutes = 60;
        var at = query.indexOf("minutes=");
        if (at >= 0) {
          var parsed = parseInt(query.slice(at + 8), 10);
          if (!isNaN(parsed) && parsed > 0) minutes = Math.min(parsed, 720);
        }
        forceOnUntilMs = new Date().getTime() + minutes * 60 * 1000;
        log("solar hook: forcing ON for " + minutes + " min");
      }
      res.code = 200;
      res.body = "ok";
      res.send();
      evaluate();
    });
    log("solar hook endpoint registered at /script/<id>/solar");
  } catch (e) {
    log("could not register solar endpoint: " + e);
  }
}

// ---------------------------------------------------------------------------
// Startup
// ---------------------------------------------------------------------------
log("starting; relay " + CONFIG.relayId + ", " + CONFIG.hoursPerDay +
  "h/day, " + (CONFIG.contiguousBlock ? "contiguous block" : "cheapest slots") +
  ", night window " + pad2(CONFIG.nightStartHour) + ":00-" +
  pad2(CONFIG.nightEndHour) + ":00");

// Never-cold first: fallback is live before the first fetch returns.
installFallback("startup, until first price fetch succeeds");
registerSolarEndpoint();
evaluate();
fetchPrices();

// Re-check the relay every minute; re-check fetch need periodically.
Timer.set(60 * 1000, true, function () {
  pollSolarInput();
  evaluate();
});
Timer.set(CONFIG.fetchCheckMinutes * 60 * 1000, true, function () {
  fetchCheck();
});
