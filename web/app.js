const messages = document.querySelector("#messages");
const statusLine = document.querySelector("#status");
const statusText = document.querySelector("#status-text");
const summary = document.querySelector("#summary");
const optionsRow = document.querySelector("#options");
const composer = document.querySelector("#composer");
const input = document.querySelector("#message");
const sendButton = composer.querySelector("button");
const thread = document.querySelector("#thread");

function newChat() {
  const hour = new Date().getHours();
  const greeting = hour < 12 ? "Good morning" : hour < 17 ? "Good afternoon" : "Good evening";
  return {
    sessionId: null,
    entries: [{ from: "desk", text: `${greeting}, and welcome to Cedar Family Clinic. How can I help you today?` }],
    options: ["Book a visit", "What's open tomorrow?", "My appointments"],
  };
}

// sessionStorage keeps the chat through a refresh and forgets it when the tab closes.
let chat = JSON.parse(sessionStorage.getItem("chat")) ?? newChat();
let waiting = false;

function element(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  // textContent, never innerHTML: names and messages come from users.
  node.textContent = text;
  return node;
}

function bookingCard(booking) {
  // Shown in the business's timezone, whatever the visitor's own is.
  const format = (time, options, locale = "en-GB") =>
    new Date(time.slice(0, 19) + "Z").toLocaleString(locale, { timeZone: "UTC", ...options });
  const clock = (time) => format(time, { hour: "numeric", minute: "2-digit", hour12: true }, "en-US");

  const top = element("div", "card-top", "");
  top.append(
    element("span", "badge", booking.status === "confirmed" ? "Confirmed" : "Cancelled"),
    element("span", "number", `Booking #${booking.id}`),
  );
  const day = element("div", "date", "");
  day.append(
    format(booking.start, { month: "short" }),
    element("b", "", format(booking.start, { day: "numeric" })),
    format(booking.start, { weekday: "short" }),
  );
  const details = element("div", "", "");
  details.append(
    element("p", "time", `${clock(booking.start)} – ${clock(booking.end)}`),
    element("p", "when", format(booking.start, { weekday: "long", day: "numeric", month: "long" })),
    element("p", "who", booking.name),
  );
  const body = element("div", "card-body", "");
  body.append(day, details);

  const card = element("div", `card ${booking.status}`, "");
  card.append(top, body);
  return card;
}

function showSummary() {
  const latest = chat.entries.findLast((entry) => entry.booking)?.booking;
  summary.replaceChildren(latest ? bookingCard(latest) : element("p", "empty", "Your appointment will show here once it's booked."));
}

function show({ from, text, booking }) {
  const line = element("p", `message ${from}`, text);
  messages.append(line);
  if (booking) messages.append(bookingCard(booking));
  return line;
}

function setWaiting(value) {
  waiting = value;
  statusLine.classList.toggle("typing", waiting);
  statusText.textContent = waiting ? "The front desk is typing" : "";
  sendButton.disabled = waiting;

  optionsRow.replaceChildren();
  for (const option of waiting ? [] : chat.options) {
    const button = element("button", "", option);
    button.type = "button";
    button.addEventListener("click", () => send(option));
    optionsRow.append(button);
  }
  thread.scrollTop = thread.scrollHeight;
}

function openChat() {
  messages.replaceChildren();
  chat.entries.forEach(show);
  showSummary();
  setWaiting(false);
}

async function send(text) {
  if (waiting) return;
  messages.querySelector(".alert")?.remove();
  const question = { from: "mine", text };
  const line = show(question);
  setWaiting(true);

  try {
    const response = await fetch("/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: text, session_id: chat.sessionId }),
      signal: AbortSignal.timeout(45_000),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`, { cause: response.status });
    const answer = await response.json();
    const reply = { from: "desk", text: answer.reply, booking: answer.booking };
    show(reply);
    chat.sessionId = answer.session_id;
    chat.entries.push(question, reply);
    chat.options = answer.options;
    sessionStorage.setItem("chat", JSON.stringify(chat));
    showSummary();
  } catch (error) {
    console.error(error);
    line.remove();
    const notice = error.cause === 429
      ? "That's a lot of messages in a short time. Please wait a minute, then send it again."
      : "Your message was not answered. Check your connection and send it again.";
    show({ from: "alert", text: notice });
    input.value = text;
  }

  setWaiting(false);
  // On a phone, focusing would open the keyboard over the reply.
  if (matchMedia("(pointer: fine)").matches) input.focus();
}

composer.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = input.value.trim();
  if (!text || waiting) return;
  input.value = "";
  send(text);
});

document.querySelector("#restart").addEventListener("click", () => {
  if (waiting) return;
  sessionStorage.removeItem("chat");
  chat = newChat();
  openChat();
});

openChat();
