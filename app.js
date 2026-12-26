const API = "https://lolkastats-bot.onrender.com";
const $ = (s) => document.querySelector(s);
const metricEls = [...document.querySelectorAll(".metrics article strong")];
let current = "all";
let loading = false;

const number = (v) => Number(v || 0).toLocaleString("ru-RU");
const escapeHtml = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({
  "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
}[c]));

async function api(path) {
  const response = await fetch(API + path, { cache: "no-store" });
  if (!response.ok) throw new Error(path + " — HTTP " + response.status);
  return response.json();
}

function setMetrics(values) {
  values.forEach((value, i) => {
    if (metricEls[i]) metricEls[i].textContent = number(value);
  });
}

function drawChart(rows) {
  const canvas = $("#chart");
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(rect.width * ratio);
  canvas.height = Math.round(rect.height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  const w = rect.width, h = rect.height;
  const values = rows.map(x => Number(x.count || 0));
  const max = Math.max(...values, 1);
  ctx.strokeStyle = "#292930";
  ctx.lineWidth = 1;
  for (let i = 0; i < 4; i++) {
    const y = 10 + (h - 20) * i / 3;
    ctx.beginPath(); ctx.moveTo(4, y); ctx.lineTo(w - 4, y); ctx.stroke();
  }
  if (!values.length) return;
  ctx.beginPath();
  values.forEach((v, i) => {
    const x = 4 + (w - 8) * i / Math.max(values.length - 1, 1);
    const y = h - 10 - (h - 20) * v / max;
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = "#ef4655"; ctx.lineWidth = 2.5; ctx.stroke();
}

function renderTop(rows) {
  const body = $("#members");
  if (!body) return;
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="4">Пока недостаточно данных для рейтинга. Статистика будет накапливаться по мере активности.</td></tr>';
    return;
  }
  rows.sort((a, b) => Number(b.messages || 0) - Number(a.messages || 0));
  const max = Math.max(Number(rows[0].messages || 0), 1);
  body.innerHTML = rows.slice(0, 10).map((x, i) =>
    '<tr><td><div class="person"><i>' + (i + 1) + '</i><b>' + escapeHtml(x.name || "Участник") +
    '</b></div></td><td>' + number(x.messages) +
    '</td><td><div class="bar"><i style="width:' + Math.max(4, Math.min(100, Number(x.messages || 0) / max * 100)) +
    '%"></i></div></td><td class="online">● TRACKED</td></tr>'
  ).join("");
}

function setNotice(message, error = false) {
  const notice = $(".notice span");
  if (notice) notice.innerHTML = message;
  $("#liveStatus").textContent = error ? "● API ERROR" : "● LIVE";
  $("#liveStatus").style.color = error ? "#ef4655" : "#67d69b";
}

async function loadServers() {
  const data = await api("/api/servers");
  const select = $("#serverSelect");
  const servers = data.servers || [];
  select.innerHTML = '<option value="all">Вся сеть (' + servers.length + ')</option>' +
    servers.map(s => '<option value="' + encodeURIComponent(s.id) + '">' + escapeHtml(s.name) + '</option>').join("");
  select.value = current;
  return servers;
}

async function load() {
  if (loading) return;
  loading = true;
  try {
    const [overview, servers] = await Promise.all([api("/api/overview"), loadServers()]);
    const tracked = Number(overview.tracked_servers || 0);
    const members = Number(overview.known_members_total || 0);
    const messages = Number(overview.messages_7d || 0);
    const online = (overview.servers || []).reduce((sum, s) => sum + Number(s.online_approx || 0), 0);
    setMetrics([tracked, members, messages, online]);
    $("#networkServers").textContent = number(tracked);
    $("#networkMembers").textContent = number(members);
    $("#networkMessages").textContent = number(messages);
    $("#networkCoverage").textContent = "частичное";
    $("#liveStatus").textContent = "● LIVE · " + tracked + " SERVER" + (tracked === 1 ? "" : "S");
    $("#liveStatus").style.color = "#67d69b";
    setNotice("<strong>Живые данные.</strong> Показаны только серверы, где установлен LOLKASTATS. Сейчас подключено: " + tracked + ".");

    let selectedServers = current === "all" ? servers : servers.filter(s => String(s.id) === decodeURIComponent(current));
    if (current !== "all" && !selectedServers.length) throw new Error("Выбранный сервер не найден в API");

    const stats = await Promise.all(selectedServers.map(async s => {
      try { return { server: s, data: await api("/api/stats?guild_id=" + encodeURIComponent(s.id)) }; }
      catch (e) { return { server: s, data: null }; }
    }));

    const leaderboard = [];
    const daily = {};
    for (const item of stats) {
      if (!item.data) continue;
      (item.data.top_members || []).forEach(m => leaderboard.push({
        ...m, name: m.name, messages: Number(m.messages || 0), server: item.server.name
      }));
      (item.data.daily_messages || []).forEach(d => {
        daily[d.day] = (daily[d.day] || 0) + Number(d.count || 0);
      });
    }
    const combined = Object.values(leaderboard.reduce((acc, m) => {
      const key = String(m.id || m.name);
      if (!acc[key]) acc[key] = { ...m };
      else acc[key].messages += m.messages;
      return acc;
    }, {}));
    renderTop(combined);
    drawChart(Object.keys(daily).sort().map(day => ({ day, count: daily[day] })));

    const activityTitle = $(".charts .panel:first-child .panel-head h2");
    const communityTitle = $(".charts .panel:nth-child(2) .panel-head h2");
    const leaderboardTitle = $(".leaderboard .panel-head h2");
    if (activityTitle) activityTitle.textContent = current === "all" ? "Активность сети" : "Активность сервера";
    if (communityTitle) communityTitle.textContent = current === "all" ? "Охват сети" : "Сервер";
    if (leaderboardTitle) leaderboardTitle.textContent = "Самые активные участники";
  } catch (error) {
    setNotice("<strong>Не удалось загрузить статистику.</strong> " + escapeHtml(error.message) + ". Проверьте доступность Render API.", true);
  } finally {
    loading = false;
  }
}

$("#serverSelect").addEventListener("change", e => {
  current = e.target.value;
  load();
});

document.querySelectorAll("[data-page]").forEach(button => button.addEventListener("click", () => {
  const page = button.dataset.page;
  const titles = { overview: "Обзор LOLKA", members: "Участники", activity: "Активность", insights: "Аналитика" };
  const crumbs = { overview: "Обзор", members: "Участники", activity: "Активность", insights: "Аналитика" };
  $("#title").innerHTML = (titles[page] || titles.overview) + '<span class="red">.</span>';
  $("#crumb").textContent = crumbs[page] || crumbs.overview;
  document.querySelectorAll("[data-page]").forEach(x => x.classList.toggle("active", x === button));
  $("#sidebar").classList.remove("open");
}));

$("#menu").addEventListener("click", () => $("#sidebar").classList.toggle("open"));
window.addEventListener("resize", drawChart);
load();
setInterval(load, 60000);
