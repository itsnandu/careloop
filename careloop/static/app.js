// Move focus to the new pane after a swap, so keyboard and screen reader users are not lost.
document.addEventListener("htmx:afterSwap", (event) => {
  if (event.detail.target.id !== "workspace") return;
  const target = document.querySelector("#workspace [role=alert], #workspace .flash, #workspace .detail h2");
  if (target) {
    target.setAttribute("tabindex", "-1");
    target.focus({ preventScroll: true });
  }
  const current = document.querySelector(".list [aria-current]");
  if (current) current.scrollIntoView({ block: "nearest" });
});
