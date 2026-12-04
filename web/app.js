// The API. For local tests, the page accepts ?api=http://localhost:PORT.
// Only localhost is accepted, so a link cannot send e-mail addresses to
// another server.
var API_BASE = "https://avymail.fly.dev";
(function () {
  var api = new URLSearchParams(window.location.search).get("api");
  if (api && /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(api)) {
    API_BASE = api;
  }
})();

var zones = {};

// The colors of the North American Public Avalanche Danger Scale, as in the
// e-mails. 0 is "No Rating".
var DANGER_LEVELS = {
  0: { name: "No Rating", color: "#d9d9d9" },
  1: { name: "Low", color: "#50b848" },
  2: { name: "Moderate", color: "#fff200" },
  3: { name: "Considerable", color: "#f7941e" },
  4: { name: "High", color: "#ed1c24" },
  5: { name: "Extreme", color: "#231f20" },
};

function selectedCenter() {
  return zones[$("#nac-center option:selected").text()];
}

function isDynamic(center) {
  return Boolean(center && center["dynamic"]);
}

function setZones() {
  var center = selectedCenter();
  if (!center) {
    return;
  }
  var dynamic = isDynamic(center);
  $("#zone-row").toggle(!dynamic);
  $("#point-help-row, #point-map-row, #point-label-row").toggle(dynamic);

  if (dynamic) {
    showPointMap(center["center_id"]);
    return;
  }

  $("#nac-zone").empty();
  center["zones"].map((e) =>
    $("#nac-zone").append(new Option(e["name"], e["id"]))
  );
}

$("#nac-center").change(setZones);

fetch(API_BASE + "/zones")
  .then((response) => response.json())
  .then((data) => {
    $("#nac-center").empty();
    zones = data;
    Object.entries(data).map((e) =>
      $("#nac-center").append(new Option(e[0], e[1]["center_id"]))
    );
    setZones();
  });

// The map for centers with dynamic forecast areas (Colorado and Canada).
var pointMap = null;
var areaLayer = null;
var pointMarker = null;
var selectedPoint = null;
var areasByCenter = {};

// The MapTiler API key for the basemap. The key is public, because the
// browser sends it. In the MapTiler account, the key accepts requests only
// from the avy.email and localhost origins. Thus each tile request must send
// the page's origin: crossOrigin sends the Origin header, and referrerPolicy
// sends the origin in the Referer header. With no key, the map uses
// OpenStreetMap tiles.
var MAPTILER_KEY = "Jr6mz4QtB1Lx7nbn46T1";

var OSM_ATTRIBUTION =
  '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank">OpenStreetMap contributors</a>';

function basemapLayer() {
  if (MAPTILER_KEY) {
    return L.tileLayer(
      "https://api.maptiler.com/maps/outdoor-v4/256/{z}/{x}/{y}@2x.png?key=" +
        encodeURIComponent(MAPTILER_KEY),
      {
        maxZoom: 14,
        tileSize: 256,
        crossOrigin: true,
        referrerPolicy: "strict-origin-when-cross-origin",
        attribution:
          '<a href="https://www.maptiler.com/copyright/" target="_blank">&copy; MapTiler</a> ' +
          OSM_ATTRIBUTION,
      }
    );
  }
  return L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 14,
    attribution: OSM_ATTRIBUTION,
  });
}

function initPointMap() {
  pointMap = L.map("point-map");
  basemapLayer().addTo(pointMap);
  // A click that is not on a forecast area.
  pointMap.on("click", () => {
    var text =
      "That location is not in a forecast area. Click in a colored area.";
    if (selectedPoint) {
      text += " Your pin did not move.";
    }
    setPointInfo(text);
  });
}

function setPointInfo(text) {
  $("#point-info").text(text);
}

function clearPoint() {
  selectedPoint = null;
  if (pointMarker) {
    pointMap.removeLayer(pointMarker);
    pointMarker = null;
  }
  setPointInfo("");
}

function areaStyle(feature) {
  var p = feature.properties;
  var level = DANGER_LEVELS[p["max_danger"]] || DANGER_LEVELS[0];
  return {
    color: "#444444",
    weight: 1,
    dashArray: p["rated"] ? null : "4",
    fillColor: level.color,
    fillOpacity: 0.45,
  };
}

function describeArea(p) {
  var text = "";
  if (p["names"] && p["names"].length > 0) {
    text += "Forecast area today: " + p["names"].join(", ") + ". ";
  }
  if (p["rated"] && p["danger"]) {
    var d = p["danger"];
    text +=
      "Today's danger: above treeline " +
      DANGER_LEVELS[d["alp"]].name +
      ", treeline " +
      DANGER_LEVELS[d["tln"]].name +
      ", below treeline " +
      DANGER_LEVELS[d["btl"]].name +
      ".";
  } else {
    text += "This area has no danger ratings today.";
  }
  return text;
}

function selectPoint(latlng, feature) {
  selectedPoint = { lat: latlng.lat, lon: latlng.lng };
  if (pointMarker) {
    pointMarker.setLatLng(latlng);
  } else {
    // The pin does not catch clicks, so a click on or near the pin moves it.
    pointMarker = L.marker(latlng, { interactive: false }).addTo(pointMap);
  }
  setPointInfo(describeArea(feature.properties));
}

function drawAreas(geojson) {
  if (areaLayer) {
    pointMap.removeLayer(areaLayer);
  }
  areaLayer = L.geoJSON(geojson, {
    style: areaStyle,
    onEachFeature: (feature, layer) => {
      layer.on("click", (e) => {
        L.DomEvent.stopPropagation(e);
        selectPoint(e.latlng, feature);
      });
    },
  }).addTo(pointMap);
  pointMap.fitBounds(areaLayer.getBounds());
}

function showPointMap(centerId) {
  if (!pointMap) {
    initPointMap();
  }
  // The map was hidden, so it must measure its size again.
  pointMap.invalidateSize();
  clearPoint();

  if (areasByCenter[centerId]) {
    drawAreas(areasByCenter[centerId]);
    return;
  }
  setPointInfo("Loading today's forecast areas...");
  fetch(API_BASE + "/areas/" + encodeURIComponent(centerId))
    .then((res) => (res.ok ? res.json() : Promise.reject(res)))
    .then((geojson) => {
      areasByCenter[centerId] = geojson;
      // The user can select another center while the areas load.
      if (selectedCenter()["center_id"] === centerId) {
        drawAreas(geojson);
        setPointInfo("");
      }
    })
    .catch(() => {
      setPointInfo("Could not load the forecast areas. Try again later.");
    });
}

function subscribe() {
  var center = selectedCenter();
  var center_id = $("#nac-center option:selected").val();
  var email = $("#email").val();
  var body = {
    email: email,
    center_id: center_id,
  };

  if (isDynamic(center)) {
    var label = $("#point-label").val().trim();
    if (!selectedPoint) {
      $("#postsub-message").text("Errors: Click the map to select a location.");
      return;
    }
    if (!label) {
      $("#postsub-message").text("Errors: Give a name for the location.");
      return;
    }
    body.lat = selectedPoint.lat;
    body.lon = selectedPoint.lon;
    body.label = label;
  } else {
    body.zone_id = $("#nac-zone option:selected").val();
  }

  fetch(API_BASE + "/add", {
    method: "POST",
    headers: {
      "content-type": "application/json",
    },
    body: JSON.stringify(body),
  })
    .then((res) => {
      if (res.ok) {
        return res.json();
      }
      return Promise.reject(res);
    })
    .then((data) => {
      $("#postsub-message").text(
        "Success. You'll receive your first e-mail within the next 30 minutes with today's forecast."
      );
    })
    .catch((r) => {
      r.json().then((json) => {
        $("#postsub-message").text("Errors: ");
        if (json["detail"].constructor === Array) {
          $("#postsub-message").append(
            document.createTextNode(
              json["detail"].map((e) => e["msg"]).join(", ")
            )
          );
        } else {
          $("#postsub-message").append(document.createTextNode(json["detail"]));
        }
      });
    });
}

function centerName(center_id) {
  for (const [center_name, center_val] of Object.entries(zones)) {
    if (center_val["center_id"] == center_id) {
      return center_name;
    }
  }
  return center_id;
}

function lookupZoneName(center_id, zone_id) {
  for (const [center_name, center_val] of Object.entries(zones)) {
    if (center_val["center_id"] == center_id) {
      for (const zone of center_val["zones"]) {
        if (zone["id"] == zone_id) {
          return zone["name"] + " " + "(" + center_name + ")";
        }
      }
    }
  }
}

// The name of a subscription in the list. A point subscription has a label.
function subscriptionName(s) {
  if (s["label"]) {
    return s["label"] + " (" + centerName(s["center_id"]) + ")";
  }
  return lookupZoneName(s["center_id"], s["zone_id"]);
}

function lookupEmail() {
  var email = $("#email-lookup").val();
  $("#subs").empty();
  fetch(
    API_BASE +
      "/subs?" +
      new URLSearchParams({
        email: email,
      })
  )
    .then((res) => {
      if (res.ok) {
        return res.json();
      }
      return Promise.reject(res);
    })
    .then((data) => {
      if (data.length == 0) {
        $("#subs").text("No subscriptions found.");
      }
      $("#subs").append(
        data.map((s) => {
          var unsub_url =
            API_BASE +
            "/remove?" +
            new URLSearchParams({
              email: email,
              center_id: s["center_id"],
              zone_id: s["zone_id"],
            });
          return $("<tr>").append([
            $("<td>").text(subscriptionName(s)),
            $('<td style="text-align: right">').append(
              $("<a>").attr("href", unsub_url).text("Unsubscribe")
            ),
          ]);
        })
      );
    });
}

$("#start-lookup").click(lookupEmail);
$("#subscribe").click(subscribe);
