const addressButton = document.getElementById("resolve-address");
const addressInput = document.getElementById("street-address");
const zoneSelect = document.getElementById("order-zone-id");
const addressStatus = document.getElementById("address-resolution-status");
const orderForm = document.getElementById("create-order-form");

if (addressButton && addressInput && zoneSelect && orderForm) {
  const csrfToken =
    document.querySelector('meta[name="csrf-token"]')?.content ?? "";
  const latitudeField = orderForm.elements.namedItem("latitude");
  const longitudeField = orderForm.elements.namedItem("longitude");
  const sourceField = orderForm.elements.namedItem("zone_source");
  const detectionStatusField = orderForm.elements.namedItem(
    "zone_detection_status"
  );

  function clearAddressResolution() {
    latitudeField.value = "";
    longitudeField.value = "";
    sourceField.value = "";
    detectionStatusField.value = "unavailable";
    zoneSelect.value = "";
  }

  addressInput.addEventListener("input", clearAddressResolution);
  zoneSelect.addEventListener("change", () => {
    if (zoneSelect.value) {
      sourceField.value = "manual";
      detectionStatusField.value = "manual";
    } else if (sourceField.value === "manual") {
      sourceField.value = "";
      detectionStatusField.value = "unassigned";
    }
  });

  addressButton.addEventListener("click", async () => {
    addressButton.disabled = true;
    addressStatus.textContent = "Проверка адреса…";
    try {
      const response = await fetch("/api/address/resolve", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken,
        },
        body: JSON.stringify({ address: addressInput.value }),
      });
      const result = await response.json();
      if (!response.ok) {
        throw new Error(result.error || "Не удалось проверить адрес.");
      }
      if (result.address) addressInput.value = result.address;
      latitudeField.value = result.latitude ?? "";
      longitudeField.value = result.longitude ?? "";
      sourceField.value = result.zone_source ?? "";
      detectionStatusField.value = result.zone_detection_status;
      zoneSelect.value = result.zone_id ?? "";
      addressStatus.textContent = result.zone_name
        ? `Зона определена: ${result.zone_name}`
        : "Адрес проверен; зона автоматически не определена.";
    } catch (error) {
      addressStatus.textContent = error.message;
    } finally {
      addressButton.disabled = false;
    }
  });
}
