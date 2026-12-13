const role = document.getElementById("employee-role");
const phoneField = document.getElementById("courier-phone-field");
const phone = document.getElementById("courier-phone");

if (role && phoneField && phone) {
  function updateEmployeeRole() {
    const isCourier = role.value === "courier";
    phoneField.hidden = !isCourier;
    phone.required = isCourier;
    if (!isCourier) phone.value = "";
  }

  role.addEventListener("change", updateEmployeeRole);
  updateEmployeeRole();
}
