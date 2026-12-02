const zoneApiUrl = "/api/admin/zones";
const zoneCsrfToken =
  document.querySelector('meta[name="csrf-token"]')?.content ?? "";
const zoneStatus = document.getElementById("status");
const zoneNameInput = document.getElementById("zone-name");
const zoneMap = L.map("map").setView([58.6036, 49.668], 12);

L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19,
  attribution:
    '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
}).addTo(zoneMap);

const zoneLayers = L.featureGroup().addTo(zoneMap);
new L.Control.Draw({
  position: "topright",
  draw: false,
  edit: { featureGroup: zoneLayers, edit: true, remove: true },
}).addTo(zoneMap);

function setZoneStatus(message, isError = false) {
  zoneStatus.textContent = message;
  zoneStatus.style.color = isError ? "#a1332d" : "#617267";
}

function addZone(zone) {
  const feature = {
    type: "Feature",
    properties: { id: zone.id ?? null, name: zone.name },
    geometry: zone.geometry,
  };
  L.geoJSON(feature, {
    style: { color: "#3d654d", fillColor: "#83b78f", fillOpacity: 0.28 },
    onEachFeature: (item, layer) => {
      layer.feature = item;
      layer.bindTooltip(item.properties.name, { permanent: true });
    },
  }).eachLayer((layer) => zoneLayers.addLayer(layer));
}

function renderZoneList() {
  const list = document.getElementById("zone-list");
  list.replaceChildren();
  zoneLayers.eachLayer((layer) => {
    const row = document.createElement("div");
    row.className = "zone";
    const name = document.createElement("input");
    name.maxLength = 80;
    name.value = layer.feature.properties.name;
    name.setAttribute("aria-label", "Название зоны");
    name.addEventListener("change", () => {
      layer.feature.properties.name = name.value.trim();
      layer.unbindTooltip();
      layer.bindTooltip(layer.feature.properties.name, { permanent: true });
    });
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "×";
    remove.title = "Удалить зону";
    remove.setAttribute("aria-label", `Удалить зону ${name.value}`);
    remove.addEventListener("click", () => {
      zoneLayers.removeLayer(layer);
      renderZoneList();
    });
    row.append(name, remove);
    list.append(row);
  });
}

async function loadZones() {
  const response = await fetch(zoneApiUrl, {
    headers: { Accept: "application/json" },
  });
  const result = await response.json();
  if (!response.ok) {
    throw new Error(result.error || "Не удалось загрузить зоны.");
  }
  result.zones.forEach(addZone);
  renderZoneList();
  if (zoneLayers.getLayers().length) {
    zoneMap.fitBounds(zoneLayers.getBounds(), { padding: [20, 20] });
  }
  setZoneStatus(`Зон загружено: ${zoneLayers.getLayers().length}`);
}

document.getElementById("draw-zone").addEventListener("click", () => {
  const name = zoneNameInput.value.trim();
  if (!name) {
    setZoneStatus("Сначала укажите название зоны.", true);
    zoneNameInput.focus();
    return;
  }
  new L.Draw.Polygon(zoneMap, {
    allowIntersection: false,
    showArea: true,
    shapeOptions: {
      color: "#3d654d",
      fillColor: "#83b78f",
      fillOpacity: 0.28,
    },
  }).enable();
  setZoneStatus("Отметьте точки границы и завершите контур двойным щелчком.");
});

zoneMap.on(L.Draw.Event.CREATED, (event) => {
  const name = zoneNameInput.value.trim();
  if (!name) {
    setZoneStatus("Зона не создана: укажите её название.", true);
    return;
  }
  const feature = event.layer.toGeoJSON();
  feature.properties = { id: null, name };
  event.layer.feature = feature;
  event.layer.bindTooltip(name, { permanent: true });
  zoneLayers.addLayer(event.layer);
  renderZoneList();
  zoneNameInput.value = "";
  setZoneStatus("Контур добавлен. Сохраните изменения.");
});

zoneMap.on(L.Draw.Event.EDITED, renderZoneList);
zoneMap.on(L.Draw.Event.DELETED, renderZoneList);
document.getElementById("save-zones").addEventListener("click", async () => {
  const zones = [];
  zoneLayers.eachLayer((layer) => {
    const feature = layer.toGeoJSON();
    zones.push({
      id: layer.feature.properties.id,
      name: layer.feature.properties.name.trim(),
      geometry: feature.geometry,
    });
  });
  setZoneStatus("Сохранение…");
  try {
    const response = await fetch(zoneApiUrl, {
      method: "PUT",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": zoneCsrfToken,
      },
      body: JSON.stringify({ zones }),
    });
    const result = await response.json();
    if (!response.ok) {
      throw new Error(result.error || "Не удалось сохранить зоны.");
    }
    zoneLayers.clearLayers();
    result.zones.forEach(addZone);
    renderZoneList();
    setZoneStatus(`Сохранено зон: ${result.zones.length}`);
  } catch (error) {
    setZoneStatus(error.message, true);
  }
});

loadZones().catch((error) => setZoneStatus(error.message, true));
