const orderSearchInput = document.getElementById("order-search");
const orderCards = Array.from(
  document.querySelectorAll("[data-order-search]")
);

if (orderSearchInput) {
  orderSearchInput.addEventListener("input", () => {
    const query = orderSearchInput.value.trim().toLocaleLowerCase("ru");
    for (const card of orderCards) {
      const content = card.dataset.orderSearch.toLocaleLowerCase("ru");
      card.hidden = !content.includes(query);
    }
  });
}
