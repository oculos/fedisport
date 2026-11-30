// The Join form's check: solve the puzzle in a worker while the person types, then put
// the answer in the form and let it be sent.
(function () {
  const form = document.querySelector("form[data-pow]");
  if (!form) return;
  const puzzle = JSON.parse(form.dataset.pow);
  const button = form.querySelector("button[type=submit]");
  const status = form.querySelector("[data-pow-status]");
  const box = form.querySelector("[data-pow-box]");
  const answer = form.querySelector("input[name=pow_number]");
  let ready = false;
  button.disabled = true;
  const say = (t) => { if (status) status.textContent = t; };
  say("Checking that you're not a bot… a few seconds, nothing to click");
  if (box) box.classList.add("working");
  const worker = new Worker(form.dataset.powWorker);
  worker.onmessage = (e) => {
    if (e.data.progress !== undefined) {
      say(`Checking that you're not a bot… ${Math.min(99, Math.round(e.data.progress * 100))}%`);
      return;
    }
    if (e.data.number === null) { say("The check failed: reload the page to try again."); return; }
    answer.value = String(e.data.number);
    ready = true;
    button.disabled = false;
    say("You're not a bot ✓");
    if (box) { box.classList.remove("working"); box.classList.add("done"); }
  };
  worker.postMessage(puzzle);
  form.addEventListener("submit", (e) => { if (!ready) e.preventDefault(); });
})();
