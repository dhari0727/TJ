/* JourneyAI — Explore: one input -> instant complete trip. */
(function () {
  var form = document.getElementById('smartForm');
  var input = document.getElementById('smartInput');
  var out = document.getElementById('smartResults');
  var geoNote = document.getElementById('geoNote');
  if (!form) return;

  var myLocation = null; // filled if user allows geolocation for "near me"

  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }
  function inr(n) { return '₹' + Number(n || 0).toLocaleString('en-IN'); }
  function maps(lat, lon) { return 'https://www.google.com/maps/search/?api=1&query=' + lat + ',' + lon; }

  var ICONS = { star: 'M12 2l3 7 7 .5-5.5 4.5 2 7L12 17l-6.5 4 2-7L2 9.5 9 9z', home: 'M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z', pin: 'M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z', compass: 'M12 2a10 10 0 100 20 10 10 0 000-20zM16 8l-6 2-2 6 6-2z', heart: 'M20.8 4.6a5.5 5.5 0 00-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 00-7.8 7.8L12 21l8.8-8.6a5.5 5.5 0 000-7.8z' };
  function svg(n) { return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="' + (ICONS[n] || ICONS.pin) + '"/></svg>'; }

  function loading() {
    out.innerHTML = '<p class="dz-hint" role="status">Working out your plan. Places and routes can take a few seconds to look up.</p>' +
      '<div class="dz-grid" aria-hidden="true">' + [1, 2, 3].map(function () { return '<div class="dz-skel"><i class="a"></i><i class="b"></i><i class="c"></i><i class="d"></i></div>'; }).join('') + '</div>';
    out.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  function failed(msg) {
    out.innerHTML = '<div class="dz-error" role="alert"><h3>That did not work</h3><p>' + esc(msg) + '</p><button type="button" class="ja-btn ja-btn-ghost" id="smartRetry">Try again</button></div>';
    var r = document.getElementById('smartRetry'); if (r) r.addEventListener('click', function () { run(input.value); });
  }

  function placeCard(p) {
    var link = p.approx_location ? 'https://www.google.com/maps/search/?api=1&query=' + encodeURIComponent(p.name) : maps(p.lat, p.lon);
    var img = p.image ? '<div class="ja-pc-img" style="background-image:url(\'' + esc(p.image) + '\')"></div>' : '<div class="ja-pc-img noimg">' + svg('pin') + '</div>';
    return '<a class="ja-place-card" href="' + link + '" target="_blank" rel="noopener">' + img +
      '<div class="ja-pc-body"><div class="ja-pc-name">' + esc(p.name) + '</div>' +
      '<div class="ja-pc-meta">' + (p.approx_location ? 'location not mapped' : esc(p.dist_km) + ' km') + ' · ' + esc(p.category) + '</div></div></a>';
  }

  function dur(m) { m = Math.round(m); return m < 60 ? m + ' min' : Math.floor(m / 60) + ' h' + (m % 60 ? ' ' + (m % 60) + ' min' : ''); }

  // one card per stop with its clock times; day headings and the drive home come from the day plan
  function stopsHtml(list, plans, endName) {
    var html = '', day = 0, many = plans && plans.length > 1;
    function endOfDay(n) {
      var p = (plans || [])[n - 1];
      if (!p) return '';
      return '<p class="dz-dayend">' + (endName ? 'Arrive in ' + esc(endName) : 'Back home') + ' about <strong>' + esc(p.end_time) + '</strong>, last drive ' +
        dur(p.return_min) + ' (' + esc(p.return_km) + ' km). <a href="' + esc(p.maps_url) + '" target="_blank" rel="noopener">Check live traffic in Google Maps</a></p>';
    }
    list.forEach(function (s, i) {
      if (s.day && s.day !== day) {
        if (day) html += endOfDay(day);
        day = s.day;
        if (many) html += '<h3 class="dz-dayhead">Day ' + day + '</h3>';
      }
      var img = s.image ? '<div class="ja-rs-img" style="background-image:url(\'' + esc(s.image) + '\')"></div>' : '';
      var eats = (s.eats || []).slice(0, 2).map(function (e) { return '<span class="ja-eat-chip">' + esc(e.name) + '</span>'; }).join('');
      var when = s.arrive ? '<div class="dz-time"><strong>' + esc(s.arrive) + ' to ' + esc(s.leave) + '</strong> after ' + dur(s.leg_min) + ' drive (' + esc(s.leg_km) + ' km)</div>' : '';
      html += '<div class="ja-rs"><div class="ja-rs-num">' + (i + 1) + '</div>' + img +
        '<div class="ja-rs-body"><div class="ja-rs-name">' + esc(s.name) + '</div>' + when +
        '<div class="ja-rs-do">' + svg('compass') + ' ' + esc(s.do || '') + '</div>' +
        (eats ? '<div class="ja-rs-eat">' + svg('heart') + ' ' + eats + '</div>' : '') +
        '<a class="ja-rs-map" target="_blank" rel="noopener" href="' + maps(s.lat, s.lon) + '">Google Maps</a></div></div>';
    });
    if (day) html += endOfDay(day);
    return html;
  }

  function timingNotes(r) {
    var html = '';
    if (r.skipped && r.skipped.length) {
      html += '<p class="dz-hint">Left out because they do not fit comfortably: ' + r.skipped.map(function (x) {
        return esc(x.name) + (x.drive_min ? ' (' + dur(x.drive_min) + (r.destination ? ' extra driving)' : ' drive each way)') : (x.km ? ' (' + esc(x.km) + ' km away)' : ''));
      }).join(', ') + '.</p>';
    }
    if (r.timing) html += '<p class="dz-hint">' + esc(r.timing.note) + ' Source: ' + esc(r.timing.source) + '.</p>';
    return html;
  }

  function routeSummary(r) {
    return r.stops + ' stops, ' + r.total_km + ' km' + (r.drive_min ? ', about ' + dur(r.drive_min) + ' driving' : '');
  }

  function renderRoute(d) {
    var r = d.route, o = r.origin;
    var routeUrl = 'trip.php?tab=route&place=' + encodeURIComponent(d.origin_text) + '&mode=' + esc(d.intent.mode) + '&interests=' + encodeURIComponent((d.interests || []).join(','));
    var toggle = (r.alternative && r.alternative.route && r.alternative.route.length)
      ? '<div class="ja-chips" id="miniToggle" style="margin-bottom:12px"><span class="ja-chip on" data-route="main">Recommended route</span><span class="ja-chip" data-route="alt">Alternative route</span></div>' : '';
    return section(svg('compass') + ' Your ' + d.days + '-day route from ' + esc(o.display.split(',')[0]),
      routeSummary(r),
      toggle +
      '<div class="ja-route-mini" id="miniStops">' + stopsHtml(r.route, r.days_plan) + '</div>' + timingNotes(r) +
      '<div id="miniMap" class="ja-mini-map" style="height:300px;border-radius:14px;overflow:hidden;margin:14px 0"></div>' +
      '<a class="ja-btn ja-btn-primary" href="' + routeUrl + '">Open full route (save, print, more detail) ' + svg('compass') + '</a>');
  }

  // Small interactive map under the route: pinned stops + switch between recommended / alternative route.
  function initMiniMap(d) {
    var el = document.getElementById('miniMap');
    if (!el || typeof L === 'undefined' || !d.route) return;
    var r = d.route, o = r.origin, map = L.map(el, { scrollWheelZoom: false }), layer = L.layerGroup().addTo(map);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 18, attribution: '&copy; OpenStreetMap contributors' }).addTo(map);
    function draw(list) {
      layer.clearLayers();
      var start = [o.lat, o.lon], end = r.destination ? [r.destination.lat, r.destination.lon] : start, all = [start, end], days = {};
      L.marker(start).addTo(layer).bindPopup('Start');
      list.forEach(function (s, i) {
        (days[s.day || 1] = days[s.day || 1] || []).push([s.lat, s.lon]); all.push([s.lat, s.lon]);
        L.marker([s.lat, s.lon]).addTo(layer).bindPopup((i + 1) + '. ' + esc(s.name));
      });
      if (r.destination) L.marker(end).addTo(layer).bindPopup('Destination');
      Object.keys(days).forEach(function (d, n) {
        L.polyline([start].concat(days[d], [end]), { color: n ? '#E63457' : '#1E7B4F', weight: 4, opacity: .8 }).addTo(layer);
      });
      map.fitBounds(all, { padding: [30, 30] });
    }
    draw(r.route);
    var tog = document.getElementById('miniToggle');
    if (tog) tog.addEventListener('click', function (e) {
      var c = e.target.closest('.ja-chip'); if (!c) return;
      tog.querySelectorAll('.ja-chip').forEach(function (x) { x.classList.remove('on'); });
      c.classList.add('on');
      var plan = (c.getAttribute('data-route') === 'alt' && r.alternative) ? r.alternative : r;
      var list = plan.route;
      document.getElementById('miniStops').innerHTML = stopsHtml(list, plan.days_plan, r.destination ? r.destination.display.split(',')[0] : '');
      draw(list);
    });
    setTimeout(function () { map.invalidateSize(); }, 200);
  }

  function renderRouteBetween(d) {
    var r = d.route, o = r.origin, dest = r.destination;
    var routeUrl = 'trip.php?tab=route&place=' + encodeURIComponent(d.origin_text) +
      '&destination=' + encodeURIComponent(dest.place) +
      '&interests=' + encodeURIComponent((d.interests || []).join(','));
    return section(svg('compass') + ' ' + esc(o.display.split(',')[0]) + ' → ' + esc(dest.display.split(',')[0]),
      r.direct_km + ' km direct, ' + routeSummary(r),
      '<div class="ja-route-mini">' + stopsHtml(r.route, r.days_plan, dest.display.split(',')[0]) + '</div>' + timingNotes(r) +
      '<a class="ja-btn ja-btn-primary" href="' + routeUrl + '">Open full route with map ' + svg('compass') + '</a>');
  }

  function renderNearby(d) {
    var cards = (d.nearby || []).map(placeCard).join('');
    return section(svg('pin') + ' Places near ' + esc(d.origin_text), (d.nearby || []).length + ' real spots',
      '<div class="ja-place-grid">' + cards + '</div>' +
      '<a class="ja-btn ja-btn-primary" href="trip.php?tab=route&place=' + encodeURIComponent(d.origin_text) + '&mode=' + esc(d.intent.mode) + '">Turn into a route ' + svg('compass') + '</a>');
  }

  function renderItinerary(d) {
    var it = d.itinerary;
    var highlights = (it.highlights || []).slice(0, 6).map(function (h) {
      return '<span class="ja-hl-chip">' + svg('pin') + ' ' + esc(h) + '</span>';
    }).join('');
    var itinUrl = 'trip.php?tab=itinerary&dest=' + encodeURIComponent(it.destination || d.origin_text) +
      '&days=' + d.days + '&style=' + esc((d.intent || {}).travel_style || 'mid-range');
    return section(svg('compass') + ' Your ' + d.days + '-day trip to ' + esc((it.city || d.origin_text)),
      inr(it.total_cost) + ' total · ' + inr(it.per_day_cost) + '/day',
      '<div class="ja-hl-strip">' + highlights + '</div>' +
      '<a class="ja-btn ja-btn-primary" href="' + itinUrl + '">Open full day-by-day itinerary ' + svg('compass') + '</a> ' +
      '<a class="ja-btn ja-btn-ghost" href="' + itinUrl + '#stays">Where to stay for ' + (d.days <= 1 ? 'a day trip' : (d.days - 1) + (d.days === 2 ? ' night' : ' nights')) + '</a>');
  }

  function renderRecos(d) {
    var cards = (d.recommendations || []).map(function (r) {
      var city = String(r.destination).split(',')[0];
      return '<li class="dz-rec-row"><div><a class="dz-rec-name" href="destination.php?d=' + encodeURIComponent(city) + '">' + esc(city) + '</a>' +
        '<p>' + esc((r.explanation || '').slice(0, 150)) + '</p></div>' +
        '<div class="dz-rec-cost">' + inr(r.predicted_cost) + '</div>' +
        '<div class="dz-rec-act"><a class="ja-btn ja-btn-ghost" href="trip.php?tab=itinerary&dest=' + encodeURIComponent(r.destination) + '&days=' + d.days + '">Build itinerary</a>' +
        '<button type="button" class="dz-compare" data-compare="' + esc(city) + '" aria-pressed="false"><span>Compare</span></button></div></li>';
    }).join('');
    return section('Best matches for your ' + d.days + '-day trip', (d.budget ? 'under ' + inr(d.budget) : 'best fit first'),
      '<ul class="dz-rec-list">' + cards + '</ul>');
  }

  function section(title, sub, body) {
    return '<section class="dz-section"><div class="dz-ss-head"><h2>' + title + '</h2><span>' + esc(sub) + '</span></div>' + body + '</section>';
  }

  // what the rough figure covers, so a day out near home is not mistaken for a hotel holiday
  function costStrip(d) {
    var x = d.est_detail, len = d.days + (d.days === 1 ? ' day' : ' days');
    var html = '<div class="dz-coststrip">Rough budget for one person, ' + len + ': <strong>' + inr(d.est_cost) + '</strong>';
    if (x) {
      html += ' <span>(likely ' + inr(x.low) + ' to ' + inr(x.high) + ')</span><small>Meals ' + inr(x.meals) + ', local rides ' + inr(x.local_transport) +
        ', entry fees ' + inr(x.entry_fees) + (x.includes_stay ? ', stay ' + inr(x.stay) + '.' : '. No hotel included.') + '</small>';
      if (x.tight_budget < d.est_cost) html += '<small>On a tight budget (cheap meals, buses): about ' + inr(x.tight_budget) + '.</small>';
      if (x.night_extra) html += '<small>If you stay out overnight instead of going home, add about ' + inr(x.night_extra) + ' a night.</small>';
      var km = d.route && d.route.total_km;
      if (km) html += '<small>Fuel or taxi fare to cover the ' + esc(km) + ' km route is not included.</small>';
    }
    if (d.est_cost_confidence === 'regional estimate') html += '<small>Regional estimate: there are no price reports for this exact place.</small>';
    return html + '</div>';
  }

  function render(d) {
    if (d.error) { failed(d.error + ' Rephrase it with a place name and a number of days, for example "3 days in Udaipur".'); return; }
    var html = '';
    if (d.kind === 'route_between' && d.route) html += renderRouteBetween(d);
    else if (d.kind === 'route' && d.route) html += renderRoute(d);
    else if (d.kind === 'nearby') html += renderNearby(d);
    else if (d.kind === 'itinerary' && d.itinerary) html += renderItinerary(d);
    else if (d.kind === 'recommend') html += renderRecos(d);
    else html += '<div class="dz-empty"><h3>We could not tell where to start</h3><p>Add a starting place and a length, for example "weekend from Surat, food and temples".</p></div>';
    // cost strip
    if (d.est_cost) html += costStrip(d);
    out.innerHTML = html;
    if ((d.kind === 'route' || d.kind === 'route_between') && d.route) initMiniMap(d);
  }

  function run(text) {
    if (!text.trim()) return;
    loading();
    // if the query mentions "near me", try to resolve location first
    var payload = { text: text, travel_style: 'mid-range' };
    fetch('smart-plan.php', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) })
      .then(function (r) { return r.json(); })
      .then(render)
      .catch(function () { failed('The planner did not answer. Check your connection and try again.'); });
  }

  form.addEventListener('submit', function (e) { e.preventDefault(); run(input.value); });
  document.querySelectorAll('[data-ex]').forEach(function (b) {
    b.addEventListener('click', function () { input.value = b.getAttribute('data-ex'); run(input.value); });
  });

  // "near me" -> resolve city via geolocation + reverse geocode, swap into input
  function resolveNearMe(cb) {
    if (!navigator.geolocation) { cb(null); return; }
    geoNote.textContent = 'Finding your location…';
    navigator.geolocation.getCurrentPosition(function (pos) {
      fetch('https://nominatim.openstreetmap.org/reverse?format=json&lat=' + pos.coords.latitude + '&lon=' + pos.coords.longitude + '&zoom=12')
        .then(function (r) { return r.json(); }).then(function (dd) {
          var a = dd.address || {};
          var city = a.city || a.town || a.village || a.suburb || a.county || a.state || '';
          geoNote.textContent = city ? 'Using your location: ' + city : '';
          cb(city || null);
        }).catch(function () { cb(null); });
    }, function () { geoNote.textContent = ''; cb(null); }, { timeout: 8000, maximumAge: 600000 });
  }

  // intercept "near me" before sending
  var origRun = run;
  run = function (text) {
    if (/near me|nearby|around me/i.test(text)) {
      resolveNearMe(function (city) {
        var t = city ? text.replace(/near me|nearby|around me/i, 'near ' + city) : text;
        origRun(t);
      });
    } else origRun(text);
  };
  form.addEventListener('submit', function (e) { e.preventDefault(); run(input.value); }, true);

  // auto-run if ?q= present
  if (input.value.trim()) run(input.value);
})();
